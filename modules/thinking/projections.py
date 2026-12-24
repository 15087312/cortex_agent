"""会话投影发射器（Phase 4）— 把派生状态作为整值快照推给前端。

设计见 docs/VISUALIZATION_DESIGN.md §4.3：

- 帧形状 `{"type": "session_projection", "event": "projection", "data": {key, value, seq}}`，
  `seq` 与事件日志共用每会话计数器；
- 四个 key：`todos` / `runners` / `tokenUsage` / `contextPressure`；
- 投影**不进** `session_events`（每次状态变化追加一行会撑大表），只 upsert 到
  `session_projections`，刷新时读一次即恢复；
- 所有发射函数都在思考循环里被调用，异常一律吞掉（状态显示不能中断对话）。
"""
from __future__ import annotations

from sqlalchemy.exc import SQLAlchemyError
from typing import Any, Dict, List, Optional

from utils.logger import setup_logger

logger = setup_logger("projections")

# ── 发射 ──────────────────────────────────────────────────────────────

# @link:block FnModulesThinkingProjectionsEmitProjection_624143 = Structure
def emit_projection(session_id: str, key: str, value: Any) -> Optional[Dict[str, Any]]:
    """覆盖写一个投影并推送整值快照帧；失败返回 None（不抛）。"""
    if not session_id or not key:
        return None
    try:
        from modules.database.session_projections import get_projection_repo
        frame = get_projection_repo().upsert(session_id, key, value)
    except (SQLAlchemyError, ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        # 投影落库失败会让前端状态永久与服务端不一致（纯推送失败才保持 debug）
        logger.warning(f"[Projection] 投影落库失败 key={key} session={session_id}: {e}", exc_info=True)
        return None
    _push_frame(session_id, frame)
    return frame


# @link:block FnModulesThinkingProjectionsPushFrame_fabcf2 = Structure
def _push_frame(session_id: str, frame: Dict[str, Any]) -> None:
    """推送 `session_projection` 帧（无连接时静默跳过）。"""
    try:
        from modules.thinking.api_stream import _build_event, connection_manager
        envelope = _build_event(
            session_id=session_id,
            msg_type="session_projection",
            event="projection",
            content="",
            role="system",
            data=frame,
        )
        envelope["_seq"] = int(frame.get("seq") or 0)
        connection_manager.send_json_from_thread(session_id, envelope)
    except Exception as e:
        logger.debug(f"[Projection] 推送失败: {e}")


# @link:block FnModulesThinkingProjectionsPushCurrent_39322d = Structure
def push_current(session_id: str) -> int:
    """把当前全部投影补发给该会话（WS 连上时调用），返回补发条数。"""
    sent = 0
    for frame in current_projections(session_id):
        _push_frame(session_id, frame)
        sent += 1
    return sent


# @link:block FnModulesThinkingProjectionsRefreshWindowInFrames_9f4b21 = Structure
def _refresh_window_in_frames(frames: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按当前大模型配置刷新历史投影里的窗口大小，避免旧会话一直显示过期的 128k。

    `session_projections` 里持久化的是当时写作那一刻的 `window`；用户在设置页
    改完模型上下文窗口后再切回旧会话时，应展示最新配置的窗口并重算占比。
    """
    if not frames:
        return frames
    try:
        from modules.thinking.api_stream import _resolve_context_window
        current_win = _int(_resolve_context_window("large"))
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError):
        current_win = 0
    if current_win <= 0:
        return frames

    refreshed: List[Dict[str, Any]] = []
    for frame in frames:
        key = frame.get("key")
        val = frame.get("value")
        if key == "contextPressure" and isinstance(val, dict):
            tokens = _int(val.get("tokens"))
            ratio = min(max(tokens / current_win, 0.0), 1.0)
            new_val = dict(val)
            new_val["window"] = current_win
            new_val["ratio"] = round(ratio, 4)
            refreshed.append({**frame, "value": new_val})
        elif key == "runners" and isinstance(val, dict):
            new_val = dict(val)
            new_val["context_window_size"] = current_win
            if isinstance(new_val.get("large_model"), dict):
                large = dict(new_val["large_model"])
                large["context_window_size"] = current_win
                new_val["large_model"] = large
            refreshed.append({**frame, "value": new_val})
        else:
            refreshed.append(frame)
    return refreshed


# @link:block FnModulesThinkingProjectionsCurrentProjections_6c819b = Structure
def current_projections(session_id: str) -> List[Dict[str, Any]]:
    """当前投影帧列表（按 seq 升序）；仓储不可用返回空列表。"""
    if not session_id:
        return []
    try:
        from modules.database.session_projections import get_projection_repo
        frames = get_projection_repo().list_frames(session_id)
        return _refresh_window_in_frames(frames)
    except (SQLAlchemyError, ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.debug(f"[Projection] 读取失败: {e}")
        return []


# @link:block FnModulesThinkingProjectionsSyncActiveContextWindow_6d2c19 = Structure
def sync_active_context_window() -> int:
    """模型上下文窗口配置变更后，立即同步在线 runner 缓存并向活跃会话推送最新投影。"""
    try:
        from config.settings import settings as _cfg
        from modules.thinking.api_stream import _resolve_context_window, connection_manager
    except ImportError as e:
        logger.debug(f"[Projection] 同步上下文窗口导入失败: {e}")
        return 0

    active_sessions = set(connection_manager.push_sessions())
    try:
        from modules.thinking.core.model_runner import (
            _runner_managers,
            _runner_managers_lock,
        )
        with _runner_managers_lock:
            managers = list(_runner_managers.items())
        for sid, rm in managers:
            active_sessions.add(sid)
            for runner in list(getattr(rm, "_runners", {}).values()):
                tier = getattr(runner, "tier", "") or "large"
                tier_win = _int(_cfg.get_context_length(tier))
                if tier_win <= 0:
                    continue
                identity = getattr(getattr(runner, "instance", None), "identity", None)
                if identity is not None and hasattr(identity, "context_length"):
                    identity.context_length = tier_win
                thinker = getattr(runner, "_thinker", None)
                if thinker is not None and hasattr(thinker, "_context_window_size"):
                    thinker._context_window_size = tier_win
    except Exception as e:
        logger.debug(f"[Projection] 刷新在线 runner 窗口失败: {e}")

    large_win = _int(_resolve_context_window("large"))
    if large_win <= 0:
        return 0

    updated = 0
    for sid in active_sessions:
        prev_pressure = _read_value(sid, "contextPressure")
        tokens = _int(prev_pressure.get("tokens")) if isinstance(prev_pressure, dict) else 0
        ratio = min(max(tokens / large_win, 0.0), 1.0)
        emit_projection(sid, "contextPressure", {
            "tokens": tokens,
            "window": large_win,
            "ratio": round(ratio, 4),
        })
        updated += 1
    return updated


# @link:block FnModulesThinkingProjectionsClearProjections_b086ac = Structure
def clear_projections(session_id: str) -> None:
    """会话删除时清理投影。"""
    try:
        from modules.database.session_projections import get_projection_repo
        get_projection_repo().clear(session_id)
    except (SQLAlchemyError, ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.debug(f"[Projection] 清理失败: {e}")


# ── 构建：todos ────────────────────────────────────────────────────────

# @link:block FnModulesThinkingProjectionsBuildTodos_da2d13 = Structure
def build_todos(session_id: str) -> Dict[str, Any]:
    """todo 列表整值快照（与 `/management/todos` 同源，前端不再需要额外拉取）。"""
    todos: List[Any] = []
    try:
        from infra.tool_manager.tools.todo import _load_todos
        todos = _load_todos(session_id) or []
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.debug(f"[Projection] 读取 todo 失败: {e}")
    if not isinstance(todos, list):
        todos = []
    done = sum(1 for t in todos if isinstance(t, dict) and t.get("status") == "completed")
    return {"todos": todos, "done": done, "total": len(todos)}


# ── 构建：runners / contextPressure ───────────────────────────────────

# @link:block FnModulesThinkingProjectionsBuildRunners_c87d38 = Structure
def build_runners(session_id: str) -> Dict[str, Any]:
    """在线模型状态整值快照（含每模型上下文占用）。

    形状与 `status/thinking_progress` 帧的 data 同构，前端可用同一套扁平化逻辑。
    """
    from modules.thinking.api_stream import _resolve_context_window
    large_window = _resolve_context_window("large")
    snapshot: Dict[str, Any] = {
        "large_model": None, "active_supervisors": [], "active_experts": [],
        "context_tokens": 0, "context_window_size": large_window,
    }
    try:
        from modules.thinking.core.model_runner import (
            _runner_managers,
            _runner_managers_lock,
        )
        with _runner_managers_lock:
            rm = _runner_managers.get(session_id)
        if not rm:
            return snapshot
        for info in rm.list_runners():
            tier = info.get("tier", "")
            entry = {
                "name": info.get("name") or info.get("role", ""),
                "role": info.get("role", ""),
                "model_id": info.get("model_id", ""),
                "status": info.get("status", ""),
                "status_detail": info.get("status_detail", ""),
                "round": info.get("round", 0),
                "supervisor": info.get("supervisor", ""),
                "context_tokens": info.get("context_tokens", 0),
                "context_window_size": info.get("context_window_size", 0),
            }
            if tier == "large":
                snapshot["large_model"] = entry
                if entry["context_tokens"]:
                    snapshot["context_tokens"] = entry["context_tokens"]
                    snapshot["context_window_size"] = entry["context_window_size"] or large_window
            elif tier == "supervisor":
                snapshot["active_supervisors"].append(entry)
            elif tier == "expert":
                snapshot["active_experts"].append(entry)
    except Exception as e:
        logger.debug(f"[Projection] 收集模型状态失败: {e}")
    return snapshot


# @link:block FnModulesThinkingProjectionsBuildContextPressure_1735f0 = Structure
def build_context_pressure(runners: Dict[str, Any]) -> Dict[str, Any]:
    """上下文占用投影：`{tokens, window, ratio}`，`window` 未知时 ratio 记 0。

    `ratio` 是给进度条用的 0–1 值（超窗时截到 1.0）；真实超窗情况由 `tokens > window`
    表达，前端需要时自行判断。
    """
    data = runners if isinstance(runners, dict) else {}
    tokens = _int(data.get("context_tokens"))
    window = _int(data.get("context_window_size"))
    ratio = 0.0
    if window > 0:
        ratio = min(max(tokens / window, 0.0), 1.0)
    return {"tokens": tokens, "window": window, "ratio": round(ratio, 4)}


# @link:block FnModulesThinkingProjectionsEmitRunnerState_587b11 = Structure
def emit_runner_state(
    session_id: str,
    fallback_tokens: int = 0,
    fallback_window: int = 0,
) -> Dict[str, Any]:
    """回合末发射 `runners` + `contextPressure`（一次收集，两次写入）。

    回合末 runner 可能已销毁/清空 thinker，`build_runners()` 会拿到
    `context_tokens=0`。若直接覆盖投影，前端容量条会在每次回复完成后归零，
    空闲时看到的一直是 0%（真机数据里所有活跃会话全是 0）。因此 0 视为
    “读不到”而非“占用清零”：优先用本轮心跳记录的有效值，其次沿用上一帧。
    """
    runners = build_runners(session_id)
    if not _int(runners.get("context_tokens")) and _int(fallback_tokens):
        runners["context_tokens"] = _int(fallback_tokens)
    if not _int(runners.get("context_window_size")) and _int(fallback_window):
        runners["context_window_size"] = _int(fallback_window)
    prev_runners = _read_value(session_id, "runners")
    if isinstance(prev_runners, dict):
        for key in ("context_tokens", "context_window_size"):
            if not _int(runners.get(key)) and _int(prev_runners.get(key)):
                runners[key] = _int(prev_runners.get(key))
        large = runners.get("large_model")
        prev_large = prev_runners.get("large_model")
        if isinstance(large, dict) and isinstance(prev_large, dict):
            for key in ("context_tokens", "context_window_size"):
                if not _int(large.get(key)) and _int(prev_large.get(key)):
                    large[key] = _int(prev_large.get(key))

    pressure = build_context_pressure(runners)
    prev_pressure = _read_value(session_id, "contextPressure")
    if not pressure["tokens"] and isinstance(prev_pressure, dict):
        prev_tokens = _int(prev_pressure.get("tokens"))
        if prev_tokens:
            window = pressure["window"] or _int(prev_pressure.get("window"))
            ratio = min(max(prev_tokens / window, 0.0), 1.0) if window > 0 else 0.0
            pressure = {
                "tokens": prev_tokens,
                "window": window,
                "ratio": round(ratio, 4),
            }

    emit_projection(session_id, "runners", runners)
    emit_projection(session_id, "contextPressure", pressure)
    return runners


# ── 构建：tokenUsage ──────────────────────────────────────────────────

# @link:block FnModulesThinkingProjectionsRecordTokenUsage_7fd361 = Structure
def record_token_usage(session_id: str, tier: str,
                       usage: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """累加一次模型响应的 token 用量并发射 `tokenUsage` 投影。

    读改写投影（而不是记在 runner 实例上）：主管/专家 runner 任务结束即销毁，
    计数必须落在会话级存储里才准确；并发由仓储串行写保证最终一致。
    """
    usage = usage if isinstance(usage, dict) else {}
    prompt = _int(usage.get("prompt_tokens"))
    completion = _int(usage.get("completion_tokens"))
    total = _int(usage.get("total_tokens")) or (prompt + completion)
    if not (prompt or completion or total):
        return None
    value = _usage_value(_read_value(session_id, "tokenUsage"))
    value["prompt"] += prompt
    value["completion"] += completion
    value["total"] += total
    tier_key = str(tier or "large")
    bucket = value["by_tier"].setdefault(tier_key, {"prompt": 0, "completion": 0, "total": 0})
    bucket["prompt"] += prompt
    bucket["completion"] += completion
    bucket["total"] += total
    frame = emit_projection(session_id, "tokenUsage", value)
    return frame["value"] if frame else value


# @link:block FnModulesThinkingProjectionsReadValue_f2cce1 = Structure
def _read_value(session_id: str, key: str) -> Any:
    try:
        from modules.database.session_projections import get_projection_repo
        row = get_projection_repo().get(session_id, key)
        return row.get("value") if row else None
    except (SQLAlchemyError, ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.debug(f"[Projection] 读取 {key} 失败: {e}")
        return None


# @link:block FnModulesThinkingProjectionsUsageValue_01bd04 = Structure
def _usage_value(raw: Any) -> Dict[str, Any]:
    value: Dict[str, Any] = {"prompt": 0, "completion": 0, "total": 0, "by_tier": {}}
    if not isinstance(raw, dict):
        return value
    for field in ("prompt", "completion", "total"):
        value[field] = _int(raw.get(field))
    by_tier = raw.get("by_tier")
    if isinstance(by_tier, dict):
        for tier_key, stats in by_tier.items():
            if not isinstance(stats, dict):
                continue
            value["by_tier"][str(tier_key)] = {
                "prompt": _int(stats.get("prompt")),
                "completion": _int(stats.get("completion")),
                "total": _int(stats.get("total")),
            }
    return value


# @link:block FnModulesThinkingProjectionsInt_d85447 = Structure
def _int(raw: Any) -> int:
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0
