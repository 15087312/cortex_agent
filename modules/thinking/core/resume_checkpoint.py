"""消息级断点续思考快照 — 结构化保存、工具配对净化与增量合并恢复。

设计要点：
1. 快照带元数据 (version=2, session_id, task_id, model_id, round_num, turn, base_len, saved_at)，
   同时向后兼容历史纯 list[dict] 快照格式。
2. 恢复时采用 **merge（合并）** 而非整表替换：保留最新 system_prompt、最新滚动摘要和最新 DB 历史，
   仅追加断点中已完成的工具调用/结果增量，避免旧 system_prompt 覆盖新工作区/执行模式/技能状态。
3. 合并前执行 sanitize_tool_pairs：裁掉尾部未配对的 assistant(tool_calls) 与孤立 tool 消息，
   避免向 OpenAI/Anthropic 发送残缺工具链触发 400。
4. 续思考提示使用固定标记 RESUME_MARKER 精确去重，多次超时重试绝不重复堆叠。
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from infra.model.base_model import ChatMessage

RESUME_CHECKPOINT_VERSION = 2
RESUME_MARKER = "[断点续思考]"
RESUME_INSTRUCTION = (
    f"{RESUME_MARKER} 上次思考被中断（超时或连接异常）。请基于以上已有的思考、推理和工具结果"
    "从中断处继续，直接继续推进未完成的部分，不要重复已完成的工具调用，尽快给出结论。"
)


def _is_resume_instruction(msg: ChatMessage) -> bool:
    if msg.role != "system":
        return False
    text = str(msg.content or "")
    return RESUME_MARKER in text or "上次思考被中断" in text


def build_checkpoint(
    messages: List[ChatMessage],
    *,
    session_id: str = "",
    task_id: str = "",
    model_id: str = "",
    delegation_id: str = "",
    round_num: int = 0,
    turn: int = 0,
    base_len: int = 0,
) -> Dict[str, Any]:
    """构建带元数据的消息级断点快照（可 JSON 序列化落库黑板）。"""
    clean_msgs = [m for m in (messages or []) if not _is_resume_instruction(m)]
    return {
        "version": RESUME_CHECKPOINT_VERSION,
        "session_id": str(session_id or ""),
        "task_id": str(task_id or ""),
        "model_id": str(model_id or ""),
        "delegation_id": str(delegation_id or ""),
        "round_num": int(round_num or 0),
        "turn": int(turn or 0),
        "base_len": max(0, int(base_len or 0)),
        "saved_at": time.time(),
        "messages": [m.to_dict() for m in clean_msgs],
    }


def extract_checkpoint_messages(
    raw_checkpoint: Any,
    *,
    session_id: str = "",
    task_id: str = "",
    model_id: str = "",
) -> Optional[Tuple[List[ChatMessage], int, bool]]:
    """解析断点快照为 (messages, base_len, is_legacy)。

    若 v2 快照的 session_id / model_id / task_id 与当前上下文冲突，返回 None 拒绝跨任务误恢复。
    """
    if not raw_checkpoint:
        return None

    if isinstance(raw_checkpoint, dict):
        cp_sid = str(raw_checkpoint.get("session_id") or "")
        cp_tid = str(raw_checkpoint.get("task_id") or "")
        cp_mid = str(raw_checkpoint.get("model_id") or "")
        if session_id and cp_sid and cp_sid != session_id:
            return None
        if model_id and cp_mid and cp_mid != model_id:
            return None
        if task_id and cp_tid and cp_tid != task_id:
            return None

        raw_msgs = raw_checkpoint.get("messages")
        if not isinstance(raw_msgs, list) or not raw_msgs:
            return None
        msgs = [ChatMessage.from_dict(m) for m in raw_msgs if isinstance(m, dict)]
        if not msgs:
            return None
        base_len = max(0, int(raw_checkpoint.get("base_len") or 0))
        return msgs, base_len, False

    if isinstance(raw_checkpoint, list):
        msgs = [ChatMessage.from_dict(m) for m in raw_checkpoint if isinstance(m, dict)]
        if not msgs:
            return None
        return msgs, 0, True

    return None


def sanitize_tool_pairs(messages: List[ChatMessage]) -> List[ChatMessage]:
    """净化消息序列，确保 assistant.tool_calls 与 tool 结果严格成对闭环。

    规则：
    - 遇到带 tool_calls 的 assistant 消息时，收集紧随其后的匹配 tool 消息；
      若所需 tool_call_id 全部齐全则整组保留，否则整组丢弃（防止残缺调用触发 API 400）。
    - 不属于任何已保留 assistant.tool_calls 的孤立 tool 消息直接丢弃。
    """
    result: List[ChatMessage] = []
    n = len(messages)
    i = 0
    while i < n:
        msg = messages[i]
        if msg.role == "assistant" and msg.tool_calls:
            expected_ids = [
                str(getattr(tc, "id", "") or getattr(tc, "name", ""))
                for tc in msg.tool_calls
            ]
            expected_set = {eid for eid in expected_ids if eid}
            j = i + 1
            paired_tools: List[ChatMessage] = []
            seen_ids = set()
            while j < n and messages[j].role == "tool":
                tmsg = messages[j]
                tid = str(tmsg.tool_call_id or tmsg.name or "")
                if not expected_set or tid in expected_set:
                    paired_tools.append(tmsg)
                    if tid:
                        seen_ids.add(tid)
                j += 1

            # 所有 tool_call 均有对应 tool 结果（或数量齐全）才保留整组
            complete = (
                bool(paired_tools)
                and (
                    (expected_set and expected_set.issubset(seen_ids))
                    or (not expected_set and len(paired_tools) >= len(msg.tool_calls))
                )
            )
            if complete:
                result.append(msg)
                result.extend(paired_tools)
            i = j
            continue

        if msg.role == "tool":
            # 孤立 tool 消息，丢弃
            i += 1
            continue

        result.append(msg)
        i += 1

    return result


def has_completed_tool_progress(raw_checkpoint: Any) -> bool:
    """判断断点中是否包含至少一条已完成的工具/推理进展。"""
    parsed = extract_checkpoint_messages(raw_checkpoint)
    if parsed is None:
        return False
    msgs, base_len, is_legacy = parsed
    tail = msgs[base_len:] if (not is_legacy and base_len > 0) else msgs
    tail = sanitize_tool_pairs([m for m in tail if not _is_resume_instruction(m)])
    return any(m.role in ("assistant", "tool") for m in tail)


def merge_resume_messages(
    fresh_messages: List[ChatMessage],
    raw_checkpoint: Any,
    *,
    session_id: str = "",
    task_id: str = "",
    model_id: str = "",
) -> Optional[List[ChatMessage]]:
    """将断点中的已完成工具/推理增量合并到最新 fresh_messages 之上。

    - 始终保留 fresh_messages 的最新 system_prompt、滚动摘要与 DB 历史。
    - v2 快照（有 base_len）：截取 messages[base_len:] 净化后追加到 fresh_messages 末尾。
    - 历史 list 快照（无 base_len）：剥离旧 system prompt，保留未重复的 user/assistant/tool 内容。
    - 末尾仅插入一次带 RESUME_MARKER 的续思考指令。
    """
    parsed = extract_checkpoint_messages(
        raw_checkpoint,
        session_id=session_id,
        task_id=task_id,
        model_id=model_id,
    )
    if parsed is None:
        return None

    cp_msgs, base_len, is_legacy = parsed
    cp_clean = [m for m in cp_msgs if not _is_resume_instruction(m)]

    if not is_legacy and base_len > 0:
        raw_delta = cp_clean[base_len:]
        delta = sanitize_tool_pairs(raw_delta)
        merged = list(fresh_messages) + delta
    else:
        # 兼容旧 list 格式或无 base_len：保留最新 system（及摘要），再拼断点非 system 消息
        fresh_systems = [m for m in fresh_messages if m.role == "system"]
        fresh_non_systems = [m for m in fresh_messages if m.role != "system"]
        cp_non_systems = sanitize_tool_pairs([m for m in cp_clean if m.role != "system"])

        # 若断点首条非 system 与 fresh 最后一条 user 文本一致，避免重复
        if (
            fresh_non_systems
            and cp_non_systems
            and cp_non_systems[0].role == "user"
            and fresh_non_systems[-1].role == "user"
            and str(cp_non_systems[0].content or "").strip() == str(fresh_non_systems[-1].content or "").strip()
        ):
            merged = list(fresh_messages) + cp_non_systems[1:]
        else:
            # 保留最新 system + 断点内的历史进度（不丢旧上下文）
            merged = fresh_systems + cp_non_systems

    # 去重插入续思考指令（至多 1 条）
    if not any(_is_resume_instruction(m) for m in merged):
        merged.append(ChatMessage(role="system", content=RESUME_INSTRUCTION))

    return merged
