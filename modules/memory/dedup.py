"""记忆去重与冲突保留引擎（全文归一化哈希 + 同 owner 语义判重 + 冲突与来源追溯）。

设计约束（遵守 modules/memory/event_validation.py 事件不可变追加原则）：
1. 绝不覆盖修改既有事件的 fact 原文；
2. 精确重复或高相似同义复述 → 递增既有事件 mention_count，并向 source_refs 追加来源会话/任务/模型；
3. 同前缀/高相似但结论冲突、数值变更或 lesson 分叉 → 保留新事件独立落盘，并在 conflict_with 记录冲突目标 ID。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from modules.memory.event_store import MemoryEvent
from modules.memory.event_validation import normalize_for_match

SEMANTIC_CONFLICT_THRESHOLD: float = 0.88
SEMANTIC_MERGE_THRESHOLD: float = 0.92
LESSON_SIM_CONFLICT_THRESHOLD: float = 0.65

# 成对相反结论词（先判 neg、剔除 neg 后再判 pos，避免 "可行" 误命中 "不可行"）
_POLARITY_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("可行", "不可行"),
    ("有效", "无效"),
    ("成功", "失败"),
    ("通过", "未通过"),
    ("通过", "失败"),
    ("开启", "关闭"),
    ("启用", "禁用"),
    ("启用", "停用"),
    ("支持", "不支持"),
    ("允许", "禁止"),
    ("保留", "回滚"),
    ("上线", "回滚"),
    ("已修复", "仍存在"),
    ("修复", "未修复"),
    ("解决", "未解决"),
    ("正常", "异常"),
    ("正常", "死锁"),
    ("正常", "崩溃"),
    ("推荐", "不推荐"),
    ("稳定", "不稳定"),
    ("安全", "不安全"),
    ("采用", "放弃"),
    ("确认", "否定"),
    ("enabled", "disabled"),
    ("valid", "invalid"),
    ("passed", "failed"),
    ("works", "broken"),
    ("allow", "deny"),
    ("safe", "unsafe"),
    ("kept", "reverted"),
    ("fixed", "broken"),
)

_REVERSAL_MARKERS: Tuple[str, ...] = (
    "回滚", "撤销", "废弃", "改用", "改为", "不再", "并非", "导致死锁", "导致崩溃",
    "reverted", "deprecated", "rolled back", "do not", "no longer",
)

_NUMBER_TOKEN_RE = re.compile(r"v?\d+(?:\.\d+)?(?:%|ms|s|mb|gb|kb|万|千|亿|次|条|倍)?", re.IGNORECASE)


@dataclass(frozen=True)
class DedupDecision:
    """去重裁决结果：save（独立落盘）/ merge（合并计数与来源）/ conflict（保留冲突新事件）。"""

    action: str  # "save" | "merge" | "conflict"
    target_event_id: str = ""
    conflict_ids: Tuple[str, ...] = ()
    reason: str = ""


def compute_fact_hash(fact: str) -> str:
    """基于归一化全文计算 SHA-256 哈希（彻底替代 fact[:60] 前缀截断）。"""
    norm = normalize_for_match(fact)
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def build_source_ref(ev: MemoryEvent) -> Dict[str, str]:
    """抽取事件来源追溯记录（会话 / 任务 / 角色 / 实例 / 模型 / 时间）。"""
    ref: Dict[str, str] = {}
    for key in ("session_id", "task_id", "role_id", "instance_id", "model_name", "time"):
        val = str(getattr(ev, key, "") or "").strip()
        if val:
            ref[key] = val
    if ev.source_message_id:
        ref["message_id"] = ev.source_message_id
    return ref


def _has_pair_polarity(text: str, pos: str, neg: str) -> Tuple[bool, bool]:
    low = (text or "").lower()
    has_neg = neg in low
    stripped = low.replace(neg, " ") if has_neg else low
    has_pos = pos in stripped
    return has_pos, has_neg


def _check_polarity_conflict(text_a: str, text_b: str) -> Optional[str]:
    for pos, neg in _POLARITY_PAIRS:
        a_pos, a_neg = _has_pair_polarity(text_a, pos, neg)
        b_pos, b_neg = _has_pair_polarity(text_b, pos, neg)
        if (a_pos and not a_neg and b_neg and not b_pos) or (b_pos and not b_neg and a_neg and not a_pos):
            return f"polarity_conflict:{pos}/{neg}"
    return None


def _bigram_jaccard(text_a: str, text_b: str) -> float:
    na = normalize_for_match(text_a)
    nb = normalize_for_match(text_b)
    if not na or not nb:
        return 1.0 if na == nb else 0.0
    if na == nb:
        return 1.0
    ga: Set[str] = {na[i:i + 2] for i in range(max(1, len(na) - 1))}
    gb: Set[str] = {nb[i:i + 2] for i in range(max(1, len(nb) - 1))}
    union = ga | gb
    return len(ga & gb) / len(union) if union else 0.0


def _extract_numbers(text: str) -> Set[str]:
    return {m.group(0).lower() for m in _NUMBER_TOKEN_RE.finditer(text or "")}


def detect_conflict(
    new_ev: MemoryEvent,
    old_ev: MemoryEvent,
    *,
    sim: float = 1.0,
    lesson_sim: Optional[float] = None,
) -> Tuple[bool, str]:
    """判定两条高相似事件是否存在结论/状态/经验冲突。"""
    new_fact = str(new_ev.fact or "")
    old_fact = str(old_ev.fact or "")
    new_hash = compute_fact_hash(new_fact)
    old_hash = compute_fact_hash(old_fact)

    # 1. fact 极性反转检测
    pol = _check_polarity_conflict(new_fact, old_fact)
    if pol:
        return True, pol

    # 2. 非完全同文时：反转标记不对称 / 核心数值变化
    if new_hash != old_hash:
        low_new = new_fact.lower()
        low_old = old_fact.lower()
        for marker in _REVERSAL_MARKERS:
            if (marker in low_new) != (marker in low_old):
                return True, f"reversal_marker:{marker}"
        nums_new = _extract_numbers(new_fact)
        nums_old = _extract_numbers(old_fact)
        if nums_new and nums_old and nums_new != nums_old:
            return True, "numeric_conclusion_changed"

    # 3. lesson 极性或结论明显分叉
    new_lesson = str(new_ev.lesson or "").strip()
    old_lesson = str(old_ev.lesson or "").strip()
    if new_lesson and old_lesson:
        l_pol = _check_polarity_conflict(new_lesson, old_lesson)
        if l_pol:
            return True, f"lesson_{l_pol}"
        if lesson_sim is not None and lesson_sim < LESSON_SIM_CONFLICT_THRESHOLD:
            return True, "lesson_semantic_divergence"
        if lesson_sim is None and _bigram_jaccard(new_lesson, old_lesson) < 0.45:
            return True, "lesson_diverged"

    return False, ""


def classify_dedup_action(
    new_ev: MemoryEvent,
    semantic_candidates: Sequence[Tuple[MemoryEvent, float]],
    *,
    exact_match: Optional[MemoryEvent] = None,
    lesson_sim_fn: Optional[Callable[[str, str], Optional[float]]] = None,
) -> DedupDecision:
    """结合 L1 全文哈希精确匹配与 L2 同 owner 语义近邻，输出去重或冲突保留裁决。"""
    # L1: 全文归一化哈希精确命中
    if exact_match is not None:
        l_sim = (
            lesson_sim_fn(new_ev.lesson, exact_match.lesson)
            if lesson_sim_fn and new_ev.lesson and exact_match.lesson
            else None
        )
        is_conflict, reason = detect_conflict(new_ev, exact_match, sim=1.0, lesson_sim=l_sim)
        if is_conflict:
            return DedupDecision(
                action="conflict",
                conflict_ids=(exact_match.id,),
                reason=reason,
            )
        return DedupDecision(
            action="merge",
            target_event_id=exact_match.id,
            reason="exact_fact_hash",
        )

    # L2: 同 owner 语义近邻（先全量扫描冲突，冲突优先保留不静默吞并）
    sorted_cands = sorted(semantic_candidates, key=lambda item: item[1], reverse=True)
    conflict_ids: List[str] = []
    first_conflict_reason = ""
    for old_ev, sim in sorted_cands:
        if sim < SEMANTIC_CONFLICT_THRESHOLD:
            continue
        l_sim = (
            lesson_sim_fn(new_ev.lesson, old_ev.lesson)
            if lesson_sim_fn and new_ev.lesson and old_ev.lesson
            else None
        )
        is_conflict, reason = detect_conflict(new_ev, old_ev, sim=sim, lesson_sim=l_sim)
        if is_conflict:
            if old_ev.id and old_ev.id not in conflict_ids:
                conflict_ids.append(old_ev.id)
            if not first_conflict_reason:
                first_conflict_reason = reason

    if conflict_ids:
        return DedupDecision(
            action="conflict",
            conflict_ids=tuple(conflict_ids),
            reason=first_conflict_reason or "semantic_conflict",
        )

    # 无冲突且最高语义相似度 >= 0.92 → 同义复述合并
    for old_ev, sim in sorted_cands:
        if sim >= SEMANTIC_MERGE_THRESHOLD and old_ev.id:
            return DedupDecision(
                action="merge",
                target_event_id=old_ev.id,
                reason="semantic_duplicate",
            )

    return DedupDecision(action="save", reason="distinct")


__all__ = [
    "SEMANTIC_CONFLICT_THRESHOLD",
    "SEMANTIC_MERGE_THRESHOLD",
    "LESSON_SIM_CONFLICT_THRESHOLD",
    "DedupDecision",
    "compute_fact_hash",
    "build_source_ref",
    "detect_conflict",
    "classify_dedup_action",
]
