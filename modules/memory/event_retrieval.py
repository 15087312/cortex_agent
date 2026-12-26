"""
EventRetrieval — 事件检索（纯向量语义检索 + 因果图扩散）

召回通路（全部候选都必须过真实语义门槛，无硬编码过关分）:
  1. FAISS 向量语义搜索（唯一主通路）
  2. 因果图扩散出的候选事件，同样用真实余弦相似度过滤

评分公式（加权和 × 内容加成）:
  raw = 0.60*semantic + 0.15*importance + 0.10*recency + 0.08*utility + 0.07*frequency
  score = raw * content_bonus

因子说明（全部严格有界于 [0, 1]）:
  semantic   - 真实余弦相似度（内积，clamp 到 0~1），低于 MIN_SEMANTIC_SIMILARITY 直接过滤
  importance - 离散等级: critical=1.0, high=0.70, medium=0.40, low=0.15, trivial=0.03
  recency    - exp(-λ * days)，以 max(event_time 或 time, last_helpful_at) 为基准，纯曝光不重置遗忘曲线
  utility    - 有界饱和函数：0.80 * max(0, h/(h+3) - 0.6*u/(u+3)) + 0.20 * e/(e+10)，曝光次数 e 以 20 为上限
               （区分“真实帮助任务成功”与“被动检索曝光”，抑制马太效应）
  frequency  - 有界饱和函数：m / (m + 5) ∈ [0, 1)
  content_bonus - 1.0 + 0.05*min(len,200)/100 + 0.10*has_lesson ∈ [1.0, 1.20]

排序与过滤:
  1. 绝对归一化（除以理论严格最大分 sum(SCORE_WEIGHTS) * MAX_CONTENT_BONUS = 1.20，保证 normalized ∈ [0, 1]）
  2. 淘汰 normalized score < threshold 的
  3. 降序排列
  4. 截取前 max_results 条并仅记录曝光（带冷却窗口，不刷新 recency）
"""
import asyncio
import math
import threading
from datetime import datetime, timezone
from typing import Any, Collection, Dict, List, Optional, Sequence, Tuple

from infra.memory_lifecycle import effective_status
from modules.memory.event_store import EventStore, MemoryEvent
from modules.memory.embedding import EmbeddingEngine, get_embedding_engine
from utils.logger import setup_logger

logger = setup_logger("event_retrieval")

# ── 类型衰减系数 ──────────────────────────────────────────────
TYPE_DECAY_LAMBDA = {
    "emotion":  0.01,     # 情绪：最快衰减
    "thought":  0.003,    # 思考：中速
    "fact":     0.0005,   # 事实：慢速
    "strategy": 0.00005,  # 策略：几乎不衰减
}

# ── 评分权重 ──────────────────────────────────────────────
# 语义相关性必须主导：importance/recency/utility/frequency 只是辅助，
# 权重过高会让"重要/最近/高频"的无关事件碾压语义相关事件（用户反馈检索无关）。
SCORE_WEIGHTS = {
    "semantic": 0.60,     # 语义相关（主导）
    "importance": 0.15,   # 重要性（LLM 离散标注）
    "recency": 0.10,      # 最近事件或有效反馈
    "utility": 0.08,      # 被检索次数
    "frequency": 0.07,    # 话题被提及次数
}

# 最小原始语义相似度：低于此值的事件视为不相关，直接过滤
# 余弦相似度 < 0.30 表示向量基本无关，防止"热门但无关"事件挤进结果
MIN_SEMANTIC_SIMILARITY = 0.30

# ── 有界强化超参（保证全因子 ∈ [0, 1]，normalized 严格 ∈ [0, 1]）──
MAX_CONTENT_BONUS = 1.20          # 1.0 + 0.05*(200/100) + 0.10*1 = 1.20
K_HELPFUL = 3.0                   # 有帮助反馈半饱和次数
K_UNHELPFUL = 3.0                 # 负向反馈半饱和次数
MAX_EXPOSURES = 20               # 此后访问不再提高分数
K_EXPOSURE = 10.0                 # 被动曝光半饱和次数
K_MENTION = 5.0                   # 话题提及半饱和次数
MAX_EXPOSURE_PRIOR = 0.20         # 纯曝光在 utility 中最高占比（硬封顶，避免自强化）
EXPOSURE_COOLDOWN_SECONDS = 60.0  # 同事件重复曝光冷却窗口

SECONDS_PER_DAY = 86400.0


def _normalize_owner_ids(owner_id: Any) -> Optional[set]:
    if not owner_id:
        return None
    if isinstance(owner_id, str):
        s = owner_id.strip()
        return {s} if s else None
    out = {str(x).strip() for x in owner_id if x is not None and str(x).strip()}
    return out or None


def _scope_args(session_id: str, task_id: str, include_inactive: bool) -> dict:
    return {k: v for k, v in {
        "session_id": session_id, "task_id": task_id, "include_inactive": include_inactive,
    }.items() if v}


def _visible(event: MemoryEvent, session_id: str, task_id: str) -> bool:
    scope = getattr(event, "scope", "owner")
    return (scope == "owner" or (scope == "session" and bool(session_id) and event.session_id == session_id)
            or (scope == "task" and bool(task_id) and event.task_id == task_id))


def _matches_owner(ev_owner: Any, owner_set: set, include_shared: bool) -> bool:
    ov = str(ev_owner or "").strip()
    if ov in owner_set:
        return True
    return bool(include_shared and ov == "shared")


class EventRetrieval:
    """事件检索器"""

    _instance: Optional["EventRetrieval"] = None
    _lock = threading.Lock()

# @link:block FnModulesMemoryEventRetrievalInit_784256 = Structure
    def __init__(self, store=None, embedder=None, graph=None):
        # 允许注入独立存储/因果图（桌宠按人设隔离时使用）；默认仍走全局单例
        self._store: Optional[EventStore] = store
        self._embedder: Optional[EmbeddingEngine] = embedder
        self._graph = graph
        self.logger = logger

# @link:block FnModulesMemoryEventRetrievalGetInstance_a54922 = Structure
    @classmethod
    def get_instance(cls) -> "EventRetrieval":
        """端口优先取事件检索：接管 ``event_retrieval`` 端口 = 换掉全部调用点。

        内置单例挪进 ``_builtin_instance``，bootstrap 给这条端口的 provider 指的也是
        它 —— 指回本函数就是 端口→本函数→端口 的一调用即递归，那种接线由
        scripts/seam_catalogue.py 在生成目录时判错。
        """
        from infra.tool_manager.service_registry import get_capability

        factory = get_capability("event_retrieval")
        if factory is not None:
            return factory()
        return cls._builtin_instance()

# @link:block FnModulesMemoryEventRetrievalBuiltinInstance_f784f1 = Structure
    @classmethod
    def _builtin_instance(cls) -> "EventRetrieval":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    # ------------------------------------------------------------------
    # 主检索方法
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_owner_filter(
        owner_id: Any,
        owner_ids: Optional[Sequence[str]],
        include_shared: bool = False,
    ) -> Optional[Tuple[str, ...]]:
        """规范化授权 owner 集合；None 表示全局不限，空元组表示无授权对象。"""
        base: Optional[List[str]] = None
        if owner_ids is not None:
            base = list(dict.fromkeys(str(o).strip() for o in owner_ids if o is not None and str(o).strip()))
            if not base:
                return ()
        else:
            norm_single = _normalize_owner_ids(owner_id)
            if norm_single:
                base = list(norm_single)
        if base is None:
            return None
        if include_shared and "shared" not in base:
            base.append("shared")
        return tuple(base)

    # @link:block MemRetrieve
    async def retrieve(
        self,
        query: str,
        max_results: int = 10,
        threshold: float = 0.06,
        min_importance: float = 0.0,
        types: Optional[List[str]] = None,
        owner_id: Any = None,
        owner_ids: Optional[Sequence[str]] = None,
        start_time: str = "",
        end_time: str = "",
        include_shared: bool = False,
        include_inactive: bool = False,
        session_id: str = "",
        task_id: str = "",
    ) -> List[MemoryEvent]:
        """根据查询检索最相关的记忆事件

        Args:
            query: 查询文本
            max_results: 最多返回条数
            threshold: 归一化分数阈值，低于此值的淘汰
            min_importance: 最低重要性过滤
            types: 可选，只返回指定类型
            owner_id: 可选，只返回指定模型所有者的记忆
                      "large_primary" / "large_coder" / "supervisor_xx" / "expert_xx"
                      本方法只接受上游权限裁决的确切范围，不按模型名推断跨身份权限。
            start_time: 可选，只返回该时间之后的事件（ISO "2026-07-01" 或完整 ISO）
            end_time: 可选，只返回该时间之前的事件（同上，含当天）
            include_inactive: 显式历史回溯，仍受 owner 和语义门槛约束

        流程:
        1. 向量语义搜索（唯一召回通路）
        2. 因果图扩散：候选事件同样过真实语义门槛
        3. 合并 + 打分 + 排序
        """
        # @link:block Mem_Embed = Retrieve
        # 0. 预解析授权范围 + 向量化查询（一次，向量搜索与因果扩散共用）
        allowed_owners = self._resolve_owner_filter(owner_id, owner_ids, include_shared=include_shared)
        if allowed_owners is not None and not allowed_owners:
            return []

        embedder = self._get_embedder()
        query_embedding = await asyncio.to_thread(lambda: embedder.embed(query))
        if query_embedding is None:
            return []

        # 0.5 授权与元条件预过滤（先限定 owner 与授权范围，再做 FAISS 检索，防他者挤爆 Top-K）
        allowed_event_ids: Optional[List[str]] = None
        store = self._get_store()
        if not callable(getattr(store, "list_event_ids_filtered", None)):
            self.logger.warning("存储端不支持授权范围预过滤，已跳过向量检索")
            return []
        allowed_event_ids = store.list_event_ids_filtered(
            owner_ids=allowed_owners,
            types=types,
            **_scope_args(session_id, task_id, include_inactive),
            min_importance=min_importance,
        )
        if not allowed_event_ids:
            return []

        # @link:block Mem_Search = Retrieve
        # 1. 授权范围内向量语义搜索（唯一主通路）
        vector_results = await self._vector_search(
            query_embedding,
            top_k=max_results * 3,
            allowed_event_ids=allowed_event_ids,
        )

        # 2. 因果图扩散：基于 SQLite 因果节点关联表索引查询（无 500 条上限），同样过真实语义门槛
        causal_events = self._causal_search(
            query,
            owner_ids=allowed_owners,
            types=types,
            min_importance=min_importance,
            include_inactive=include_inactive, session_id=session_id, task_id=task_id,
        )
        causal_results = self._compute_similarities(query_embedding, causal_events)

        # 3. 合并去重（同事件取较高语义分）
        merged: Dict[str, Tuple[MemoryEvent, float]] = {}
        for ev, semantic in list(vector_results) + causal_results:
            if ev.id not in merged or semantic > merged[ev.id][1]:
                merged[ev.id] = (ev, semantic)

        # 4. 逐条打分
        now = datetime.now(timezone.utc)
        candidates = [(ev, sim) for ev, sim in merged.values()
                      if _visible(ev, session_id, task_id) and (include_inactive or effective_status(ev, now) == "active")]
        scored = self._calculate_all_scores(candidates, now)

        # @link:block Mem_Filter = Guard
        # 5. type 过滤 + 重要性过滤 + 时间范围过滤 + 授权 owner 二次守卫
        if types:
            types_set = set(t.lower() for t in types)
            scored = [(ev, s) for ev, s in scored if ev.type in types_set]
        if min_importance > 0:
            scored = [(ev, s) for ev, s in scored if ev.importance >= min_importance]
        # 时间范围过滤
        if start_time or end_time:
            scored = [(ev, s) for ev, s in scored
                      if self._in_time_range(getattr(ev, "event_time", "") or ev.time, start_time, end_time)]

        # owner_id / owner_ids 二次守卫
        if allowed_owners is not None:
            owner_set = set(allowed_owners)
            scored = [(ev, s) for ev, s in scored if _matches_owner(ev.owner_id, owner_set, include_shared)]

        # @link:block Mem_Rank = Retrieve
        # 6. 归一化 + 阈值 + 排序 + 截断
        top_events = self._rank_and_filter(scored, threshold, max_results)

        return self._annotate(top_events, session_id, task_id)

# @link:block FnModulesMemoryEventRetrievalAllocateQuotas_8d4a17 = Structure
    @staticmethod
    def _allocate_quotas(norm: Dict[str, float], target: int) -> Dict[str, int]:
        """按权重分配记忆槽位（最大余数法），而不是把权重乘到相关性分数上。

        权重乘分数会被统一阈值截断：10% 的主题几乎不可能过线，于是"按主题配比"
        实际变成"只有高权重主题"。这里改为按权重分配条数，每个正权重主题至少 1 条。
        """
        floors = {k: int(v * target) for k, v in norm.items()}
        leftover = target - sum(floors.values())
        # 小数部分大的优先补位；同余数按权重降序、再按主题名保证确定性
        order = sorted(
            norm,
            key=lambda k: (-(norm[k] * target - floors[k]), -norm[k], k),
        )
        for k in order[:leftover]:
            floors[k] += 1
        for k, v in norm.items():
            if v > 0 and floors[k] == 0:
                floors[k] = 1
        return floors

# @link:block FnModulesMemoryEventRetrievalRetrieveMixed_3bc9e2 = Structure
    async def retrieve_mixed(
        self,
        mix: Dict[str, float],
        max_results: int = 10,
        threshold: float = 0.06,
        types: Optional[List[str]] = None,
        owner_id: Any = None,
        owner_ids: Optional[Sequence[str]] = None,
        include_shared: bool = False,
        include_inactive: bool = False,
        session_id: str = "",
        task_id: str = "",
    ) -> List[MemoryEvent]:
        """按主题配比多路检索合并。

        配比语义（§139 修复）：权重决定每个主题分到多少条记忆槽位，而不是给
        相关性分数打折。每路独立过真实语义门槛，未入选的候选按权重补齐空位。
        """
        if not mix:
            return []

        clean: Dict[str, float] = {}
        for topic, weight in mix.items():
            name = str(topic).strip()
            if not name:
                continue
            try:
                value = float(weight)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value) or value <= 0:
                continue
            clean[name] = value
        total = sum(clean.values())
        if total <= 0:
            return []
        norm = {k: v / total for k, v in clean.items()}

        # 槽位随主题数扩展，使小权重主题也真的有位置；上限防止多主题拖垮 prompt
        target = min(12, max(max_results, 3 * len(norm)))
        quotas = self._allocate_quotas(norm, target)

        allowed_owners = self._resolve_owner_filter(owner_id, owner_ids, include_shared=include_shared)
        if allowed_owners is not None and not allowed_owners:
            return []
        store = self._get_store()
        allowed_event_ids: Optional[List[str]] = None
        if not callable(getattr(store, "list_event_ids_filtered", None)):
            self.logger.warning("存储端不支持授权范围预过滤，已跳过向量检索")
            return []
        allowed_event_ids = store.list_event_ids_filtered(
            owner_ids=allowed_owners,
            types=types,
            **_scope_args(session_id, task_id, include_inactive),
        )
        if not allowed_event_ids:
            return []

        embedder = self._get_embedder()
        per_topic: Dict[str, List[Tuple[MemoryEvent, float]]] = {}
        now = datetime.now(timezone.utc)
        raw_max = self._raw_score_max()

        for topic, weight in norm.items():
            query_embedding = embedder.embed(topic)
            if query_embedding is None:
                continue
            # 候选量对所有主题一致：先按授权范围预过滤，配额决定最终占比
            vector_results = await self._vector_search(
                query_embedding,
                top_k=max(target * 2, 6),
                allowed_event_ids=allowed_event_ids,
            )
            vector_results = [(ev, sim) for ev, sim in vector_results
                              if _visible(ev, session_id, task_id)
                              and (include_inactive or effective_status(ev, now) == "active")]
            scored = self._calculate_all_scores(vector_results, now)
            if types:
                ts = set(t.lower() for t in types)
                scored = [(ev, s) for ev, s in scored if ev.type in ts]
            if allowed_owners is not None:
                owner_set = set(allowed_owners)
                scored = [(ev, s) for ev, s in scored if _matches_owner(ev.owner_id, owner_set, include_shared)]
            # 未加权过阈值：低权重主题不能被分数缩放直接抹掉
            passed = [(ev, s) for ev, s in scored if s / raw_max >= threshold]
            passed.sort(key=lambda item: item[1], reverse=True)
            per_topic[topic] = passed

        selected: List[Tuple[MemoryEvent, float]] = []
        seen = set()
        for topic, quota in quotas.items():
            picked = 0
            for ev, score in per_topic.get(topic, []):
                if ev.id in seen:
                    continue
                seen.add(ev.id)
                selected.append((ev, score))
                picked += 1
                if picked >= quota:
                    break

        # 某主题候选不足时，用其他主题的剩余候选按权重顺序补齐
        for topic in quotas:
            for ev, score in per_topic.get(topic, []):
                if len(selected) >= target:
                    break
                if ev.id in seen:
                    continue
                seen.add(ev.id)
                selected.append((ev, score))
            if len(selected) >= target:
                break

        # 最终排序按真实相关性；配额只在"选谁"上生效，不在"怎么排"上生效
        selected.sort(key=lambda item: item[1], reverse=True)
        return self._annotate(self._rank_and_filter(selected, threshold, target), session_id, task_id)

    def _annotate(self, events: List[MemoryEvent], session_id: str, task_id: str) -> List[MemoryEvent]:
        annotate = getattr(self._get_store(), "annotate_latest", None)
        if annotate:
            for event in events:
                annotate(event, session_id=session_id, task_id=task_id)
        return events

    # ------------------------------------------------------------------
    # 评分引擎
    # ------------------------------------------------------------------

    @staticmethod
    def _raw_score_max() -> float:
        """理论严格上界：全因子取 1.0 × MAX_CONTENT_BONUS（确保归一化分恒 <= 1.0）。"""
        return sum(SCORE_WEIGHTS.values()) * MAX_CONTENT_BONUS

    @classmethod
    def normalize_score(cls, raw_score: float) -> float:
        """绝对归一化到 [0.0, 1.0]。"""
        raw_max = cls._raw_score_max()
        if raw_max <= 0:
            return 0.0
        return max(0.0, min(1.0, float(raw_score) / raw_max))

    @classmethod
    def _recency_reference_time(cls, ev: MemoryEvent) -> str:
        """计算遗忘曲线基准时间：仅创建时间与真实有效反馈时间可刷新新鲜度，纯曝光不刷新。"""
        created = str(getattr(ev, "event_time", "") or getattr(ev, "time", "") or "").strip()
        helpful_at = str(getattr(ev, "last_helpful_at", "") or "").strip()
        if created and helpful_at:
            dt_c = cls._parse_dt(created)
            dt_h = cls._parse_dt(helpful_at)
            if dt_c is not None and dt_h is not None:
                return helpful_at if dt_h >= dt_c else created
            return helpful_at
        if helpful_at:
            return helpful_at
        if created:
            return created
        return str(getattr(ev, "last_accessed", "") or "").strip()

# @link:block FnModulesMemoryEventRetrievalCalculateAllScores_6abf85 = Structure
    def _calculate_all_scores(
        self,
        candidates: List[Tuple[MemoryEvent, float]],
        now: datetime,
    ) -> List[Tuple[MemoryEvent, float]]:
        """逐条计算有界综合评分（各因子严格落于 [0, 1]，content_bonus 严格落于 [1.0, 1.20]）。

        candidates: 已带真实语义相似度的候选 [(event, semantic)]。
        低于 MIN_SEMANTIC_SIMILARITY 的事件直接过滤——不再有硬编码过关分。
        """
        scored = []
        for ev, raw_semantic in candidates:
            # 原始语义相似度过滤：去除无关事件
            if raw_semantic < MIN_SEMANTIC_SIMILARITY:
                continue
            semantic = max(0.0, min(1.0, float(raw_semantic)))
            importance = max(0.0, min(1.0, float(ev.importance or 0.0)))

            ref_time = self._recency_reference_time(ev)
            days = self._days_since(ref_time, now)
            λ = TYPE_DECAY_LAMBDA.get(ev.type, 0.0005)
            recency = math.exp(-λ * max(days, 0.01))

            # 有界效用因子：真实任务帮助占主体（最高 0.80），被动曝光硬封顶（最高 0.20）
            helpful_c = max(int(getattr(ev, "helpful_count", 0) or 0), 0)
            unhelpful_c = max(int(getattr(ev, "unhelpful_count", 0) or 0), 0)
            exposure_c = max(
                int(getattr(ev, "exposure_count", 0) or 0),
                int(getattr(ev, "access_count", 0) or 0),
                0,
            )
            helpful_gain = helpful_c / (helpful_c + K_HELPFUL)
            unhelpful_penalty = unhelpful_c / (unhelpful_c + K_UNHELPFUL)
            exposure_c = min(exposure_c, MAX_EXPOSURES)
            exposure_prior = MAX_EXPOSURE_PRIOR * (exposure_c / (exposure_c + K_EXPOSURE))
            utility = max(
                0.0,
                min(
                    1.0,
                    (1.0 - MAX_EXPOSURE_PRIOR) * max(0.0, helpful_gain - 0.6 * unhelpful_penalty)
                    + exposure_prior,
                ),
            )

            # 有界频次因子：饱和曲线 m / (m + K_MENTION) ∈ (0, 1)
            mc = max(int(ev.mention_count or 1), 1)
            frequency = mc / (mc + K_MENTION)

            has_lesson = 1.0 if ev.lesson else 0.0
            fact_len = len(ev.fact or "")
            content_bonus = min(
                MAX_CONTENT_BONUS,
                1.0 + 0.05 * (min(fact_len, 200) / 100.0) + 0.10 * has_lesson,
            )

            w = SCORE_WEIGHTS
            raw = (
                w["semantic"]   * semantic +
                w["importance"] * importance +
                w["recency"]    * recency +
                w["utility"]    * utility +
                w["frequency"]  * frequency
            ) * content_bonus

            scored.append((ev, raw))

        return scored

# @link:block FnModulesMemoryEventRetrievalRankAndFilter_0c0a0b = Structure
    def _rank_and_filter(
        self,
        scored: List[Tuple[MemoryEvent, float]],
        threshold: float,
        max_results: int,
    ) -> List[MemoryEvent]:
        """绝对归一化 → 阈值 → 排序 → 截断（仅记录曝光，不重置遗忘曲线）"""
        if not scored:
            return []

        # 绝对归一化：除以严格理论最大分 sum(SCORE_WEIGHTS) * MAX_CONTENT_BONUS = 1.20
        normalized = [(ev, self.normalize_score(s)) for ev, s in scored]

        qualified = [(ev, ns) for ev, ns in normalized if ns >= threshold]
        qualified.sort(key=lambda x: x[1], reverse=True)

        store = self._get_store()
        for ev, _ in qualified[:max_results]:
            if hasattr(store, "record_exposure"):
                store.record_exposure(ev.id, cooldown_seconds=EXPOSURE_COOLDOWN_SECONDS)
            else:
                store.touch_event(ev.id)

        return [ev for ev, _ in qualified[:max_results]]

    # ------------------------------------------------------------------
    # 各维度检索
    # ------------------------------------------------------------------

# @link:block FnModulesMemoryEventRetrievalVectorSearch_d09792 = Structure
    async def _vector_search(
        self,
        query_embedding: List[float],
        top_k: int = 15,
        allowed_event_ids: Optional[Collection[str]] = None,
    ) -> List[Tuple[MemoryEvent, float]]:
        """向量语义搜索（支持按授权 allowed_event_ids 在 FAISS 侧预过滤）"""
        store = self._get_store()
        if allowed_event_ids is not None:
            results = store.search_by_vector(
                query_embedding, top_k=top_k, allowed_event_ids=allowed_event_ids
            )
        else:
            results = store.search_by_vector(query_embedding, top_k=top_k)
        if not results:
            return []
        output = []
        for event_id, score in results:
            event = store.get_event(event_id)
            if event:
                output.append((event, score))
        return output

# @link:block FnModulesMemoryEventRetrievalComputeSimilarities_e8e651 = Structure
    def _compute_similarities(
        self, query_embedding: List[float], events: List[MemoryEvent]
    ) -> List[Tuple[MemoryEvent, float]]:
        """对候选事件计算与查询的真实余弦相似度（从 FAISS 取事件向量）

        与向量通路共用同一 0.30 语义门槛，避免因果关联事件被硬编码分带进结果。
        """
        if not events:
            return []
        store = self._get_store()
        results = []
        for ev in events:
            vec = store.get_embedding(ev.id)
            if vec is None:
                continue
            sim = sum(q * v for q, v in zip(query_embedding, vec))
            if sim >= MIN_SEMANTIC_SIMILARITY:
                results.append((ev, sim))
        return results

# @link:block FnModulesMemoryEventRetrievalCausalSearch_6755e1 = Structure
    def _causal_search(
        self,
        query: str,
        *,
        owner_ids: Optional[Sequence[str]] = None,
        types: Optional[Sequence[str]] = None,
        min_importance: float = 0.0,
        limit: int = 200,
        include_inactive: bool = False,
        session_id: str = "",
        task_id: str = "",
    ) -> List[MemoryEvent]:
        """因果关系检索：通过因果图边关系 + SQLite 因果关联索引找授权候选（无 500 条截断）"""
        try:
            graph = self._get_graph()
            store = self._get_store()

            # 关键词、向量和图扩散都必须先缩小候选集，再做 Top-K。
            if not callable(getattr(store, "excluded_causal_node_ids", None)):
                return []
            excluded = store.excluded_causal_node_ids(
                owner_ids=owner_ids, types=types, min_importance=min_importance,
                include_inactive=include_inactive, session_id=session_id, task_id=task_id,
            )
            anchors = graph.find_anchor_nodes(query, top_k=3, excluded_node_ids=excluded)
            if not anchors:
                return []

            # 收集锚点及其邻居的 ID
            node_ids = set()
            for node, score in anchors:
                node_ids.add(node.id)
                neighbors = graph.get_neighbors(node.id, hops=1, excluded_node_ids=excluded)
                for n, _, _ in neighbors:
                    node_ids.add(n.id)

            if not node_ids:
                return []

            # 优先走 SQLite event_causal_nodes 索引查询（消除 500 条上限与跨 owner 全表扫描）
            if hasattr(store, "list_events_by_causal_nodes"):
                return store.list_events_by_causal_nodes(
                    list(node_ids),
                    owner_ids=owner_ids,
                    types=types,
                    min_importance=min_importance,
                    limit=limit,
                    **_scope_args(session_id, task_id, include_inactive),
                )

            if owner_ids is not None or session_id or task_id:
                return []  # 不能让旧接口先扫描未授权记录。
            all_events = store.list_events(limit=500)
            candidates = []
            for ev in all_events:
                if ev.causal_node_ids and set(ev.causal_node_ids) & node_ids:
                    candidates.append(ev)

            return candidates
        except Exception as e:
            self.logger.debug(f"[因果检索] 失败: {e}")
            return []

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------

# @link:block FnModulesMemoryEventRetrievalParseDt_0da49f = Structure
    @staticmethod
    def _parse_dt(s: str) -> Optional[datetime]:
        """解析 ISO 时间串为 aware datetime；纯日期视为当天 00:00 UTC。"""
        if not s:
            return None
        try:
            s = s.strip()
            if len(s) == 10:  # YYYY-MM-DD
                return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
            t = datetime.fromisoformat(s)
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            return t
        except (ValueError, TypeError):
            return None

# @link:block FnModulesMemoryEventRetrievalInTimeRange_08fe2c = Structure
    @classmethod
    def _in_time_range(cls, iso_time: str, start: str, end: str) -> bool:
        """判断事件时间是否在 [start, end] 闭区间；空边界表示不限。"""
        t = cls._parse_dt(iso_time)
        if t is None:
            return True
        s = cls._parse_dt(start)
        if s and t < s:
            return False
        e = cls._parse_dt(end)
        if e:
            # 纯日期 end 视为含当天整天（次日 00:00 为界）
            if len(end.strip()) == 10:
                from datetime import timedelta
                e = e + timedelta(days=1)
            if t >= e:
                return False
        return True

# @link:block FnModulesMemoryEventRetrievalDaysSince_548eca = Structure
    @staticmethod
    def _days_since(iso_time: str, now: datetime) -> float:
        try:
            if not iso_time:
                return 0.0
            if "+" in iso_time or iso_time.endswith("Z"):
                t = datetime.fromisoformat(iso_time)  # pragma: no cover — 3.11+ fromisoformat 对 Z/+offset 均返回 aware，后两分支不可达
            else:
                t = datetime.fromisoformat(iso_time).replace(tzinfo=timezone.utc)
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)  # pragma: no cover — 见上，双分支已保证 aware
            delta = now - t
            return max(0.0, delta.total_seconds() / SECONDS_PER_DAY)
        except (ValueError, TypeError):
            return 0.0

# @link:block FnModulesMemoryEventRetrievalGetStore_e2f067 = Structure
    def _get_store(self) -> EventStore:
        if self._store is None:
            self._store = EventStore.get_instance()
        return self._store

# @link:block FnModulesMemoryEventRetrievalGetEmbedder_795e79 = Structure
    def _get_embedder(self) -> EmbeddingEngine:
        if self._embedder is None:
            self._embedder = get_embedding_engine()
        return self._embedder

# @link:block FnModulesMemoryEventRetrievalGetGraph_ba8214 = Structure
    def _get_graph(self):
        if getattr(self, "_graph", None) is None:
            from modules.memory.causal_graph import CausalGraph
            self._graph = CausalGraph.get_instance()
        return self._graph


# 模块级快捷函数
# @link:block FnModulesMemoryEventRetrievalGetEventRetrieval_5a1587 = Structure
def get_event_retrieval() -> EventRetrieval:
    """端口优先取事件检索：接管 ``event_retrieval`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_event_retrieval`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("event_retrieval")
    if factory is None:
        return _default_event_retrieval()
    return factory()


# @link:block FnModulesMemoryEventRetrievalDefaultEventRetrieval_9f7c4f = Structure
def _default_event_retrieval() -> EventRetrieval:
    """内置检索单例——就是类那份 ``_builtin_instance``。

    这里以前另有一套模块级 ``_retrieval_instance``：同一个服务两个实例，切记忆库时
    两处都要重置（漏一处就读旧库，config/settings.py 里为此写了-notes）。合并成一份
    之后只剩类单例一个入口，端口接管、重置、测试 patch 走的都是同一条路。
    """
    return EventRetrieval._builtin_instance()
