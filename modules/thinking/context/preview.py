"""上下文预览 — 真实 API 请求快照 + 下一轮上下文预估。

设计原则：
- 真实请求快照（`last_request`）：由 `ReActInferenceNode`（agent 模式）、
  `risk/member_turn`（仅公开回合）与
  `chat_light/model_runner`（chatonly 模式）在真正调用 `client.chat_stream` / `chat`
  前直接捕获实际发送的 `messages` 和完整 `tools` JSON Schema，并持久化到 SQLite
  （重启不丢），做到与真实发给模型 API 的请求逐条、逐字段一致；
- 下一轮预估（`messages`）：按真实发送口径重建下一轮上下文：
  - 历史读取/摘要水位线复用 `dialog_memory`；
  - agent 模式 ratio/tokens 口径保留水位线后全部历史（由 `_maybe_summarize_context`
    在超阈值时自动总结），chatonly / messages 口径使用 `budget_trim`；
  - `assistant.name` 与 `LLM_ASSISTANT_NAME_ENABLED` 及运行模式保持一致；
  - 工具 token 统计序列化完整 JSON Schema（含 name/description/parameters），与实时
    容量条共用同一套口径；
- 本模块只做只读重建，不改对话记录、不影响正在运行的会话。
"""
from __future__ import annotations

import json
from sqlalchemy.exc import SQLAlchemyError
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from utils.logger import setup_logger

logger = setup_logger("context_preview")

# 内存缓存上限（持久化层在 SQLite context_snapshots 表，缓存未命中时自动回源）
_MAX_CACHED_SESSIONS = 64
_snapshots: Dict[str, Dict[str, Any]] = {}
_lock = threading.Lock()
_control_tools_warned = False
_compression_fallback_warned = False

_USER_PLACEHOLDER = (
    "【当前任务】\n"
    "（预览占位：下一轮用户输入将在实际发送时写入此处；"
    "任务简报、感知快照与工具结果也属于发送时动态内容。）"
)


def _resolve_control_tool_schema(name: str) -> Optional[Dict[str, Any]]:
    """将纯字符串形式的控制工具名解析为真实 JSON Schema（供 token 估算对齐 API）。"""
    try:
        from infra.security_gate import get_control_tools
        ctl = get_control_tools()
        if isinstance(ctl, dict) and name in ctl and isinstance(ctl[name], dict):
            return ctl[name]
    except Exception as _exc:
        global _control_tools_warned
        if not _control_tools_warned:
            _control_tools_warned = True
            logger.warning(
                "[context_preview] 读取控制工具定义失败 (name=%s): %s: %s",
                name,
                type(_exc).__name__,
                _exc,
            )
    return None


def serialize_tools_for_tokens(tools: Optional[List[Any]]) -> Tuple[List[str], str]:
    """将实际发送给 API 的 tools 列表归一化为 (工具名列表, 完整 JSON Schema 文本)。

    相比旧实现只拼 `fn.description`，此处序列化完整 tool 定义（含 name / description /
    parameters schema），并尝试把字符串控制工具解析为真实 schema，消除 token 严重低估。
    """
    names: List[str] = []
    serialized_parts: List[str] = []
    for tool in tools or []:
        if isinstance(tool, dict):
            fn = tool.get("function")
            if isinstance(fn, dict):
                tname = str(fn.get("name") or "").strip()
                if tname:
                    names.append(tname)
            elif tool.get("name"):
                names.append(str(tool.get("name")).strip())
            try:
                serialized_parts.append(json.dumps(tool, ensure_ascii=False, sort_keys=True))
            except (ValueError, TypeError):
                serialized_parts.append(str(tool))
        elif isinstance(tool, str) and tool.strip():
            tname = tool.strip()
            names.append(tname)
            resolved = _resolve_control_tool_schema(tname)
            if resolved is not None:
                try:
                    serialized_parts.append(json.dumps(resolved, ensure_ascii=False, sort_keys=True))
                except (ValueError, TypeError):
                    serialized_parts.append(tname)
            else:
                serialized_parts.append(tname)
        elif tool:
            s = str(tool).strip()
            if s:
                names.append(s)
                serialized_parts.append(s)
    return names, "\n".join(serialized_parts)


def _serialize_tool_calls(tool_calls: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for tc in tool_calls or []:
        if isinstance(tc, dict):
            out.append({
                "id": str(tc.get("id") or ""),
                "name": str(tc.get("name") or (tc.get("function") or {}).get("name") or ""),
                "arguments": str(tc.get("arguments") or (tc.get("function") or {}).get("arguments") or ""),
            })
        else:
            out.append({
                "id": str(getattr(tc, "id", "") or ""),
                "name": str(getattr(tc, "name", "") or ""),
                "arguments": str(getattr(tc, "arguments", "") or ""),
            })
    return out


def _format_tool_calls_text(tool_calls: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for tc in tool_calls:
        name = tc.get("name") or "?"
        args = tc.get("arguments") or ""
        lines.append(f"[tool_call] {name}({args})")
    return "\n".join(lines)


def _serialize_sent_messages(
    messages: Optional[List[Any]],
    *,
    mode: str = "",
) -> List[Dict[str, Any]]:
    """把真正发给 client.chat_stream / chat 的 messages 序列化为可展示、可持久化的结构。"""
    if not messages:
        return []
    raw_list = list(messages)
    last_user_idx = -1
    for idx, m in enumerate(raw_list):
        r = m.get("role", "") if isinstance(m, dict) else getattr(m, "role", "")
        if str(r).lower() == "user":
            last_user_idx = idx

    out: List[Dict[str, Any]] = []
    for idx, m in enumerate(raw_list):
        if isinstance(m, dict):
            role = str(m.get("role") or "")
            name = str(m.get("name") or "")
            content = str(m.get("content") or "")
            is_summary = bool(m.get("is_context_summary", False))
            raw_tcs = m.get("tool_calls") or []
            tool_call_id = str(m.get("tool_call_id") or "")
        else:
            role = str(getattr(m, "role", "") or "")
            name = str(getattr(m, "name", "") or "")
            content = str(getattr(m, "content", "") or "")
            is_summary = bool(getattr(m, "is_context_summary", False))
            raw_tcs = getattr(m, "tool_calls", None) or []
            tool_call_id = str(getattr(m, "tool_call_id", "") or "")

        tool_calls = _serialize_tool_calls(raw_tcs)
        display_content = content
        if tool_calls:
            tc_block = _format_tool_calls_text(tool_calls)
            display_content = f"{content}\n{tc_block}".strip() if content else tc_block

        # 精准归类 source，便于前端标签区分
        if idx == 0 and role == "system":
            source = "system"
        elif role == "system" and (is_summary or content.startswith("【更早对话摘要】")):
            source = "summary"
        elif role == "system" and "历史记忆" in content[:40]:
            source = "memory"
        elif role == "system":
            source = "system"
        elif role == "tool":
            source = "tool_result"
        elif role == "assistant" and tool_calls:
            source = "tool_call"
        elif role == "user" and idx == last_user_idx and mode in ("agent", "risk"):
            source = "current_input"
        else:
            source = "history"

        entry: Dict[str, Any] = {
            "role": role,
            "name": name,
            "content": display_content,
            "source": source,
        }
        if tool_calls:
            entry["tool_calls"] = tool_calls
        if tool_call_id:
            entry["tool_call_id"] = tool_call_id
        out.append(entry)
    return out


# @link:block FnModulesThinkingContextPreviewCaptureSnapshot_0000001 = Structure
def capture_context_snapshot(
    session_id: str,
    system_prompt: str,
    tools: Optional[List[Any]] = None,
    *,
    messages: Optional[List[Any]] = None,
    mode: str = "",
    turn: int = 0,
) -> None:
    """记录一次真实请求用到的 system prompt、工具清单与实际发送的 messages（非致命）。

    Agent、Risk 公开回合和纯对话在发请求前调用。私聊与衍生核查禁止写入。
    """
    if not session_id:
        return
    names, tools_text = serialize_tools_for_tokens(tools)
    sent_messages = _serialize_sent_messages(messages, mode=mode) if messages is not None else None
    now = time.time()
    with _lock:
        if session_id not in _snapshots and len(_snapshots) >= _MAX_CACHED_SESSIONS:
            _snapshots.pop(next(iter(_snapshots)), None)
        prev = _snapshots.get(session_id) or {}
        snap: Dict[str, Any] = {
            "system_prompt": str(system_prompt or ""),
            "tool_names": names,
            "tools_text": tools_text,
            "captured_at": now,
            "capture_mode": str(mode or prev.get("capture_mode") or ""),
            "turn": int(turn or 0),
        }
        if sent_messages is not None:
            snap["last_sent_messages"] = sent_messages
        elif prev.get("last_sent_messages"):
            snap["last_sent_messages"] = prev["last_sent_messages"]
        _snapshots[session_id] = snap

    # 持久化到 SQLite（若当前 session_repo 支持）：服务重启后可恢复真实快照
    try:
        from modules.database.session_repo import get_session_repo
        repo = get_session_repo()
        if hasattr(repo, "save_context_snapshot"):
            repo.save_context_snapshot(session_id, snap)
    except (SQLAlchemyError, ImportError, OSError) as e:
        logger.warning(
            "[context_preview] 持久化上下文快照失败 (session=%s): %s: %s",
            str(session_id or "")[:8],
            type(e).__name__,
            e,
        )


# @link:block FnModulesThinkingContextPreviewClearSnapshot_0000002 = Structure
def clear_context_snapshot(session_id: str) -> None:
    """会话删除/清空时清理快照（内存 + SQLite，与投影同生命周期）。"""
    if not session_id:
        return
    with _lock:
        _snapshots.pop(session_id, None)
    try:
        from modules.database.session_repo import get_session_repo
        repo = get_session_repo()
        if hasattr(repo, "delete_context_snapshot"):
            repo.delete_context_snapshot(session_id)
    except (SQLAlchemyError, ImportError, OSError) as e:
        logger.warning(
            "[context_preview] 清理持久化上下文快照失败 (session=%s): %s: %s",
            str(session_id or "")[:8],
            type(e).__name__,
            e,
        )


def _snapshot(session_id: str) -> Dict[str, Any]:
    with _lock:
        cached = _snapshots.get(session_id)
        if cached:
            return dict(cached)
    # 缓存未命中（如后端重启后）回源 SQLite
    try:
        from modules.database.session_repo import get_session_repo
        repo = get_session_repo()
        if hasattr(repo, "get_context_snapshot"):
            persisted = repo.get_context_snapshot(session_id)
            if isinstance(persisted, dict) and persisted:
                with _lock:
                    if session_id not in _snapshots and len(_snapshots) >= _MAX_CACHED_SESSIONS:
                        _snapshots.pop(next(iter(_snapshots)), None)
                    _snapshots[session_id] = dict(persisted)
                return dict(persisted)
    except (SQLAlchemyError, ImportError, OSError) as e:
        logger.warning(
            "[context_preview] 回源持久化快照失败 (session=%s): %s: %s",
            str(session_id or "")[:8],
            type(e).__name__,
            e,
        )
    return {}


def _current_chat_mode(snap: Dict[str, Any]) -> str:
    """识别当前会话的运行模式（优先最近一次快照模式，其次全局 settings.CORTEX_MODE）。"""
    cm = str(snap.get("capture_mode") or "").strip().lower()
    if cm in ("agent", "chatonly", "risk"):
        return cm
    try:
        from modules.thinking.chat_gateway import _resolve_mode
        return _resolve_mode()
    except (ImportError, AttributeError) as e:
        logger.warning(
            "[context_preview] 读取 CORTEX_MODE 失败，降级为 agent: %s: %s",
            type(e).__name__,
            e,
        )
        return "agent"


def _assistant_name_enabled(chat_mode: str) -> bool:
    """与真实发送路径对齐的 assistant.name 开关。"""
    if chat_mode == "chatonly":
        return False
    try:
        from config.settings import settings
        return bool(getattr(settings, "LLM_ASSISTANT_NAME_ENABLED", True))
    except (ImportError, AttributeError) as e:
        logger.warning(
            "[context_preview] 读取 LLM_ASSISTANT_NAME_ENABLED 失败，默认启用: %s: %s",
            type(e).__name__,
            e,
        )
        return True


def _fallback_system_prompt(chat_mode: str = "") -> str:
    """没跑过一轮时的近似 system prompt：尊重当前 CORTEX_MODE 与激活大角色。"""
    try:
        from config.settings import settings
        mode = chat_mode or str(getattr(settings, "CORTEX_MODE", "agent") or "agent").strip().lower()
        if mode == "chatonly":
            from modules.thinking.chat_light.prompt_composer import PromptComposer as LightComposer
            return LightComposer().build_system("")
        role = "orchestrator"
        try:
            from modules.thinking.multi_model_orchestrator import resolve_active_large_role
            role = resolve_active_large_role() or "orchestrator"
        except Exception as e:
            logger.warning(
                "[context_preview] 解析激活大角色失败，降级为 orchestrator: %s: %s",
                type(e).__name__,
                e,
            )
            role = "orchestrator"
        if mode == "risk":
            from modules.thinking.risk.member_turn import identity_fields
            return identity_fields(role, {}, "large")["identity_prompt"]
        from config.prompts.composer import PromptComposer, PromptRequest
        return PromptComposer().build_system(PromptRequest(
            tier="large",
            role=role,
            mode=str(getattr(settings, "effective_execution_mode", "edit") or "edit"),
        ))
    except Exception as e:
        logger.warning(
            "[context_preview] 兜底 system prompt 构建失败: %s: %s",
            type(e).__name__,
            e,
        )
        return ""


def _resolve_window() -> int:
    try:
        from modules.thinking.api_stream import _resolve_context_window

        return int(_resolve_context_window("large") or 0)
    except Exception as e:
        logger.warning(
            "[context_preview] 解析上下文窗口大小失败，回退默认口径: %s: %s",
            type(e).__name__,
            e,
        )
        return 0


def _summary_and_rows(session_id: str, mode: str):
    """读取滚动摘要水位线，返回 (摘要文本, 水位线之后的对话行, 扫描到的总行数)。

    与 `ModelRunner._load_structured_history()` 一致：只有 ratio/tokens 口径
    才复用摘要，且有水位线才相信摘要；条数口径必须读全量。
    """
    from modules.thinking.context.dialog_memory import load_dialog_from_db

    all_rows = load_dialog_from_db(session_id)
    if mode not in ("ratio", "tokens"):
        return "", list(all_rows), len(all_rows)

    summary = ""
    after_created_at = None
    after_id = ""
    try:
        from modules.database.session_repo import get_session_repo

        state = get_session_repo().get_context_summary(session_id)
    except (SQLAlchemyError, ImportError, OSError) as e:
        logger.warning(
            "[context_preview] 读取滚动摘要失败 (非致命, session=%s): %s: %s",
            str(session_id or "")[:8],
            type(e).__name__,
            e,
        )
        state = None
    if state and str(state.get("summary") or "").strip():
        if state.get("summarized_until_created_at") or state.get("summarized_until_id"):
            summary = str(state.get("summary") or "")
            after_created_at = state.get("summarized_until_created_at") or None
            after_id = str(state.get("summarized_until_id") or "")

    if after_created_at or after_id:
        rows = load_dialog_from_db(
            session_id,
            after_created_at=after_created_at,
            after_id=after_id,
        )
        return summary, list(rows), len(all_rows)
    return "", list(all_rows), len(all_rows)


def _fallback_estimate_tokens(text: str) -> int:
    """tiktoken 不可用时的离线估算兜底（优先复用 CompressionEngine，其次字符启发式）。"""
    if not text:
        return 0
    try:
        from modules.thinking.context.compression import get_compression_engine
        return max(1, int(get_compression_engine().estimate_tokens(text)))
    except Exception as e:
        global _compression_fallback_warned
        if not _compression_fallback_warned:
            _compression_fallback_warned = True
            logger.warning(
                "[context_preview] CompressionEngine 估算不可用，降级字符启发式: %s: %s",
                type(e).__name__,
                e,
            )
        cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        other = len(text) - cjk
        return max(1, int(cjk * 1.5 + other / 4))


def _count_entries_tokens(entries: List[Dict[str, Any]], tools_text: str) -> Tuple[int, int]:
    """统一使用 ContextController 计算每条消息与工具 schema 的 token 数；不可用时降级估算而不归零。"""
    try:
        from modules.thinking.context.controller import get_context_controller
        controller = get_context_controller()
        for entry in entries:
            entry["tokens"] = controller.count_tokens(str(entry.get("content") or ""))
        msg_tokens = controller.count_messages_tokens(entries)
        tools_tokens = controller.count_tokens(tools_text) if tools_text else 0
        return int(msg_tokens), int(tools_tokens)
    except Exception as e:
        logger.warning(
            "[context_preview] ContextController 不可用，降级离线估算: %s: %s",
            type(e).__name__,
            e,
        )
        msg_tokens = 0
        for entry in entries:
            t = _fallback_estimate_tokens(str(entry.get("content") or ""))
            entry["tokens"] = t
            msg_tokens += t + 4
        tools_tokens = _fallback_estimate_tokens(tools_text) if tools_text else 0
        return int(msg_tokens), int(tools_tokens)


def _compute_summarize_threshold(window: int, cfg: Dict[str, Any]) -> int:
    """与 ModelRunner._maybe_summarize_context() 保持一致的自动摘要触发阈值。"""
    if window <= 0:
        return 0
    mode = cfg.get("mode", "ratio")
    if mode == "ratio":
        trigger = int(window * float(cfg.get("ratio") or 0.8))
    elif mode == "tokens" and int(cfg.get("max_tokens") or 0) > 0:
        trigger = int(cfg["max_tokens"])
    else:
        try:
            from config.settings import settings as _cfg
            trigger = int(getattr(_cfg, "CHAT_SUMMARY_TRIGGER_TOKENS", 0) or 0) or (window * 9 // 10)
        except (ImportError, TypeError, ValueError, AttributeError) as e:
            logger.warning(
                "[context_preview] 读取 CHAT_SUMMARY_TRIGGER_TOKENS 失败，使用默认 90%% 阈值: %s: %s",
                type(e).__name__,
                e,
            )
            trigger = window * 9 // 10
    return min(window * 9 // 10, trigger) if trigger > 0 else window * 9 // 10


# @link:block FnModulesThinkingContextPreviewBuild_0000003 = Structure
def build_context_preview(session_id: str) -> Dict[str, Any]:
    """构建上下文预览（只读、无副作用），包含下一轮预估与最近一次真实发送快照。

    返回结构：
    ```
    {
      session_id, generated_at, mode, ratio, window,
      system_source: 'captured' | 'composer',
      capture_mode: 'agent' | 'chatonly' | 'risk' | '',
      captured_at,
      estimated_tokens, tools_tokens, total_tokens,
      will_summarize,
      history_total, history_included, history_dropped,
      summary_used,
      messages: [{role, name, content, tokens, source}],
      tool_names: [...],
      last_request: {
        captured_at, capture_mode, turn,
        messages: [...],
        estimated_tokens, tools_tokens, total_tokens,
        tool_names: [...],
      } | None,
    }
    ```
    """
    preview: Dict[str, Any] = {
        "session_id": session_id or "",
        "generated_at": time.time(),
        "mode": "ratio",
        "ratio": 0.8,
        "window": 0,
        "system_source": "composer",
        "capture_mode": "",
        "captured_at": 0,
        "estimated_tokens": 0,
        "tools_tokens": 0,
        "total_tokens": 0,
        "will_summarize": False,
        "history_total": 0,
        "history_included": 0,
        "history_dropped": 0,
        "summary_used": False,
        "messages": [],
        "tool_names": [],
        "last_request": None,
    }
    if not session_id:
        return preview

    from modules.thinking.context.dialog_memory import (
        _context_window_size,
        budget_trim,
        context_config,
    )

    cfg = context_config()
    preview["mode"] = cfg["mode"]
    preview["ratio"] = cfg["ratio"]
    preview["window"] = _resolve_window() or _context_window_size()

    snap = _snapshot(session_id)
    chat_mode = _current_chat_mode(snap)
    preview["capture_mode"] = chat_mode

    summary, rows, history_total = _summary_and_rows(session_id, cfg["mode"])
    # 历史裁剪与真实发送路径对齐：
    # - chatonly 模式 / messages 条数口径：真实路径走 budget_trim；
    # - agent 模式 ratio/tokens 口径：_load_structured_history() 保留水位线后全部行，
    #   超阈值时由 _maybe_summarize_context() 总结（仅总结失败才裁剪）。
    if chat_mode == "chatonly" or cfg["mode"] == "messages":
        kept = budget_trim(
            rows,
            ratio=cfg["ratio"],
            window_size=preview["window"],
            mode=cfg["mode"],
            max_messages=cfg["max_messages"],
            max_tokens=cfg["max_tokens"],
        )
    else:
        kept = list(rows)

    preview["history_total"] = history_total
    preview["history_included"] = len(kept)
    preview["history_dropped"] = max(0, history_total - len(kept))
    preview["summary_used"] = bool(summary)

    system_text = str(snap.get("system_prompt") or "")
    if system_text:
        preview["system_source"] = "captured"
        preview["captured_at"] = float(snap.get("captured_at") or 0)
        preview["tool_names"] = list(snap.get("tool_names") or [])
        tools_text = str(snap.get("tools_text") or "")
    else:
        system_text = _fallback_system_prompt(chat_mode)
        tools_text = ""

    # 角色映射与 _generate_with_tools 一致：large/supervisor/expert 折叠成 assistant
    from modules.thinking.core.model_runner import ModelRunner
    with_assistant_name = _assistant_name_enabled(chat_mode)

    entries: List[Dict[str, Any]] = [{
        "role": "system",
        "name": "",
        "content": system_text,
        "source": "system",
    }]
    if summary:
        entries.append({
            "role": "system",
            "name": "",
            "content": f"【更早对话摘要】\n{summary}",
            "source": "summary",
        })
    for row in kept:
        role = ModelRunner._to_chat_role(row.get("role"))
        name = str(row.get("identity_name") or "") if (role == "assistant" and with_assistant_name) else ""
        entries.append({
            "role": role,
            "name": name,
            "content": str(row.get("content") or ""),
            "source": "history",
        })
    entries.append({
        "role": "user",
        "name": "",
        "content": _USER_PLACEHOLDER,
        "source": "next_input",
    })

    msg_tokens, tools_tokens = _count_entries_tokens(entries, tools_text)
    preview["estimated_tokens"] = msg_tokens
    preview["tools_tokens"] = tools_tokens
    preview["total_tokens"] = msg_tokens + tools_tokens
    preview["messages"] = entries

    if chat_mode == "agent" and cfg["mode"] in ("ratio", "tokens"):
        threshold = _compute_summarize_threshold(preview["window"], cfg)
        preview["will_summarize"] = bool(threshold > 0 and preview["total_tokens"] > threshold)

    # 最近一次真实发送给 API 的完整消息快照（逐条一致）
    raw_sent = snap.get("last_sent_messages")
    if isinstance(raw_sent, list) and raw_sent:
        sent_entries = [dict(item) for item in raw_sent if isinstance(item, dict)]
        sent_msg_tokens, sent_tools_tokens = _count_entries_tokens(sent_entries, tools_text)
        preview["last_request"] = {
            "captured_at": float(snap.get("captured_at") or 0),
            "capture_mode": str(snap.get("capture_mode") or chat_mode),
            "turn": int(snap.get("turn") or 0),
            "messages": sent_entries,
            "estimated_tokens": sent_msg_tokens,
            "tools_tokens": sent_tools_tokens,
            "total_tokens": sent_msg_tokens + sent_tools_tokens,
            "tool_names": list(snap.get("tool_names") or []),
        }

    return preview
