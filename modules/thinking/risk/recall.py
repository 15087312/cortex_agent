"""Risk 模式按 owner 隔离的记忆召回器（首轮主动 + 后续增量 + 深度回忆 + 预算裁剪）。

复用既有 EventRetrieval.retrieve(...)，不另建向量存储：
- 每个 Agent 严格按 owner_id 独立召回，禁止跨 owner 混入。
- 首轮主动召回用户目标，后续轮次按新问题增量召回并对已见事件 ID 去重。
- 支持 deep_recall ("off" | "auto" | "on") 扩展候选并降低门槛做二次检索。
- 严格拦截任何来自私聊的记忆条目，防止私聊正文进入公共记忆或公共上下文。
- 按 settings.memory_tokens 做确定性 Token 预算裁剪。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set

from modules.thinking.risk.contracts import RiskSettingsModel
from utils.logger import setup_logger

logger = setup_logger("risk_recall")

_PRIVATE_META_KEYS = ("private_thread_id", "risk_private_thread", "private_dm_id")
_PRIVATE_SOURCE_TAGS = frozenset({"risk_private", "private_dm", "supervisor_private"})


def estimate_tokens(text: str) -> int:
    """面向中英文混排的保守 token 估算。"""
    s = text or ""
    if not s:
        return 0
    return max(1, (len(s) + 1) // 2)


def is_private_memory_event(ev: Any) -> bool:
    """判断一条记忆事件是否来自私聊（一律不得进入公共召回）。"""
    if ev is None:
        return False
    source = str(getattr(ev, "source", "") or "").strip().lower()
    if source in _PRIVATE_SOURCE_TAGS or "risk_private" in source:
        return True
    vis = str(getattr(ev, "visibility", "") or "").strip().lower()
    if vis == "private":
        return True
    if bool(getattr(ev, "is_private", False)):
        return True
    meta = getattr(ev, "metadata", None)
    if isinstance(meta, dict):
        if str(meta.get("visibility", "")).lower() == "private":
            return True
        if str(meta.get("source", "")).lower() in _PRIVATE_SOURCE_TAGS:
            return True
        if any(meta.get(k) for k in _PRIVATE_META_KEYS):
            return True
    tags = getattr(ev, "tags", None)
    if isinstance(tags, (list, tuple, set)):
        lowered = {str(t).strip().lower() for t in tags}
        if lowered & _PRIVATE_SOURCE_TAGS:
            return True
    return False


def format_memory_event(ev: Any) -> str:
    """将 MemoryEvent 格式化为紧凑单条文本。"""
    ev_id = str(getattr(ev, "id", "") or "")
    ev_time = str(getattr(ev, "time", "") or "")[:10]
    ev_type = str(getattr(ev, "type", "") or "fact")
    fact = str(getattr(ev, "fact", "") or getattr(ev, "content", "") or "").strip()
    lesson = str(getattr(ev, "lesson", "") or "").strip()
    parts = []
    header = f"[{ev_type}{' ' + ev_time if ev_time else ''}{' #' + ev_id if ev_id else ''}]"
    parts.append(header)
    if fact:
        parts.append(fact)
    if lesson:
        parts.append(f"（教训：{lesson}）")
    return " ".join(parts).strip()


@dataclass
class RecallResult:
    owner_id: str
    round_no: int
    mode: str  # "initial" | "incremental"
    items: List[Dict[str, Any]] = field(default_factory=list)
    formatted_text: str = ""
    tokens_used: int = 0
    deep_triggered: bool = False
    deduped_count: int = 0
    private_filtered_count: int = 0
    timed_out: bool = False


class RiskMemoryRecaller:
    """单次 Risk 运行内的按 owner 记忆召回状态机。"""

    def __init__(
        self,
        settings: RiskSettingsModel,
        *,
        retriever: Optional[Any] = None,
        deep_recall_ok: bool = True,
    ) -> None:
        self._settings = settings
        self._retriever = retriever
        self._deep_recall_ok = deep_recall_ok
        # owner_id -> 已向该 Agent 注入过的事件 ID 集合
        self._seen_by_owner: Dict[str, Set[str]] = {}
        # owner_id -> 累计统计
        self._stats: Dict[str, Dict[str, int]] = {}

    def _get_retriever(self) -> Any:
        if self._retriever is not None:
            return self._retriever
        from modules.memory.event_retrieval import get_event_retrieval
        return get_event_retrieval()

    def _owner_stats(self, owner_id: str) -> Dict[str, int]:
        return self._stats.setdefault(
            owner_id,
            {
                "calls": 0,
                "initial_calls": 0,
                "incremental_calls": 0,
                "deep_passes": 0,
                "items_returned": 0,
                "deduped": 0,
                "private_filtered": 0,
                "tokens_used": 0,
                "timeouts": 0,
            },
        )

    async def _run_retrieve(
        self,
        *,
        query: str,
        owner_id: str,
        max_results: int,
        threshold: float,
    ) -> List[Any]:
        retriever = self._get_retriever()
        res = await asyncio.wait_for(
            retriever.retrieve(
                query=query,
                max_results=max_results,
                threshold=threshold,
                owner_id=owner_id,
            ),
            timeout=float(self._settings.recall_timeout_s),
        )
        return list(res or [])

    async def recall_for_owner(
        self,
        *,
        owner_id: str,
        query: str,
        round_no: int = 1,
        token_budget: Optional[int] = None,
        owner_aliases: Any = (),
    ) -> RecallResult:
        """为指定 owner 执行首轮主动或后续增量召回。"""
        oid = (owner_id or "").strip()
        q = (query or "").strip()
        if not oid:
            raise ValueError("owner_id 不能为空（禁止无归属的公共记忆召回）")

        # 同身份等价别名（如显示名）纳入查询与放行集合；绝不包含其他成员或 shared
        allowed_owners: List[str] = [oid]
        for alias in (owner_aliases or ()):
            a = str(alias or "").strip()
            if a and a != "shared" and a not in allowed_owners:
                allowed_owners.append(a)
        allowed_owner_set = set(allowed_owners)

        seen = self._seen_by_owner.setdefault(oid, set())
        st = self._owner_stats(oid)
        mode = "initial" if (round_no <= 1 and not seen) else "incremental"
        st["calls"] += 1
        if mode == "initial":
            st["initial_calls"] += 1
        else:
            st["incremental_calls"] += 1

        if not q:
            return RecallResult(owner_id=oid, round_no=round_no, mode=mode)

        cfg = self._settings
        budget_tokens = int(token_budget if token_budget is not None else cfg.memory_tokens)
        max_items = int(cfg.recall_items)
        candidates_k = int(cfg.recall_candidates)
        threshold = float(cfg.recall_threshold)
        deep_mode = cfg.deep_recall if self._deep_recall_ok else "off"

        deep_triggered = False
        timed_out = False
        raw_events: List[Any] = []

        try:
            first_pass: List[Any] = []
            for query_oid in allowed_owners:
                part = await self._run_retrieve(
                    query=q,
                    owner_id=query_oid,
                    max_results=max_items,
                    threshold=threshold,
                )
                first_pass.extend(part)
            raw_events.extend(first_pass)

            should_deep = (
                deep_mode == "on"
                or (deep_mode == "auto" and len(first_pass) < min(3, max_items))
            )
            if should_deep:
                deep_triggered = True
                st["deep_passes"] += 1
                for query_oid in allowed_owners:
                    second_pass = await self._run_retrieve(
                        query=q,
                        owner_id=query_oid,
                        max_results=candidates_k,
                        threshold=max(0.0, threshold * 0.6),
                    )
                    raw_events.extend(second_pass)
        except asyncio.TimeoutError:
            timed_out = True
            st["timeouts"] += 1
            logger.warning("[risk_recall] owner=%s round=%s 检索超时", oid, round_no)
        except Exception as exc:
            logger.debug("[risk_recall] owner=%s round=%s 检索失败: %s", oid, round_no, exc)

        # 过滤私聊来源 + 按 owner_id 二次核验 + 批次与跨轮去重
        private_filtered = 0
        deduped = 0
        local_seen: Set[str] = set()
        candidates: List[Dict[str, Any]] = []
        for ev in raw_events:
            if is_private_memory_event(ev):
                private_filtered += 1
                continue
            ev_owner = str(getattr(ev, "owner_id", "") or "").strip()
            if not ev_owner or ev_owner not in allowed_owner_set:
                # 严格拒绝无归属记忆及跨 owner 记忆泄漏
                private_filtered += 1 if not ev_owner else 0
                continue
            ev_id = str(getattr(ev, "id", "") or "").strip()
            if ev_id:
                if ev_id in seen or ev_id in local_seen:
                    deduped += 1
                    continue
                local_seen.add(ev_id)
            text = format_memory_event(ev)
            if not text:
                continue
            candidates.append({
                "id": ev_id,
                "owner_id": oid,
                "type": str(getattr(ev, "type", "") or "fact"),
                "time": str(getattr(ev, "time", "") or ""),
                "text": text,
                "tokens": estimate_tokens(text),
            })

        # 按 recall_items 与 memory_tokens 双重预算裁剪
        selected: List[Dict[str, Any]] = []
        used_tokens = 0
        for item in candidates:
            if len(selected) >= max_items:
                break
            cost = int(item["tokens"])
            if used_tokens + cost > budget_tokens and selected:
                break
            if cost > budget_tokens and not selected:
                # 单条超预算时截断保留头部，避免完全空白
                max_chars = max(40, budget_tokens * 2)
                truncated = dict(item)
                truncated["text"] = item["text"][:max_chars]
                truncated["tokens"] = estimate_tokens(truncated["text"])
                selected.append(truncated)
                used_tokens += truncated["tokens"]
                if truncated["id"]:
                    seen.add(truncated["id"])
                break
            selected.append(item)
            used_tokens += cost
            if item["id"]:
                seen.add(item["id"])

        formatted = "\n".join(x["text"] for x in selected)
        st["items_returned"] += len(selected)
        st["deduped"] += deduped
        st["private_filtered"] += private_filtered
        st["tokens_used"] += used_tokens

        return RecallResult(
            owner_id=oid,
            round_no=round_no,
            mode=mode,
            items=selected,
            formatted_text=formatted,
            tokens_used=used_tokens,
            deep_triggered=deep_triggered,
            deduped_count=deduped,
            private_filtered_count=private_filtered,
            timed_out=timed_out,
        )

    def stats(self) -> Dict[str, Any]:
        """返回本次运行按 owner 汇总的真实召回统计。"""
        totals = {
            "calls": 0,
            "deep_passes": 0,
            "items_returned": 0,
            "deduped": 0,
            "private_filtered": 0,
            "tokens_used": 0,
            "timeouts": 0,
        }
        for v in self._stats.values():
            for k in totals:
                totals[k] += int(v.get(k, 0))
        return {
            "totals": totals,
            "by_owner": {k: dict(v) for k, v in self._stats.items()},
        }
