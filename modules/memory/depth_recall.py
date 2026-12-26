"""
DepthRecall — 深度回忆调度模块

三步闭环：
  1. 因果图定位 + 邻域扩散（划清逻辑边界）
  2. 因果树下钻（拆解完整链路）
  3. 事件池召回 + 复合排序（精准捞取实例）

触发条件（满足其一）:
  - 用户查询含逻辑诉求词（为什么/原因/后果/规律/如果当时）
  - 浅层召回置信度低于阈值
  - 当前任务为决策/分析类
"""
import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple, TypedDict

from modules.memory.causal_graph import CausalGraph, CausalNode
from modules.memory.causal_tree import CausalTree, CausalChain
from infra.memory_lifecycle import effective_status, in_memory_scope
from modules.memory.event_store import EventStore, MemoryEvent
from modules.memory.event_retrieval import EventRetrieval

from utils.logger import get_logger
logger = get_logger(__name__)


class _RecallFilters(TypedDict, total=False):
    owner_ids: Sequence[str]
    session_id: str
    task_id: str

# ── 查询意图分类 ──
_INTENT_PATTERNS: Dict[str, List[str]] = {
    "trace":     [r"为什么", r"原因", r"root cause", r"溯源", r"起因", r"导致", r"造成"],
    "predict":   [r"后果", r"会导致", r"结果", r"predict", r"forecast", r"风险", r"影响"],
    "generalize":[r"规律", r"pattern", r"类似情况", r"归纳", r"共同点", r"总结"],
    "counterfactual": [r"如果当时", r"假如", r"what if", r"otherwise"],
    "analyze":   [r"分析", r"根因", r"诊断", r"排查", r"调试", r"debug", r"定位", r"怎么解决"],
    "optimize":  [r"优化", r"改进", r"提升", r"加速", r"性能", r"效率", r"怎么.*好"],
    "evaluate":  [r"评估", r"比较", r"对比", r"优劣", r"哪个更好"],
}

# ── 限流常量（从 settings 读取，支持运行时修改）──
from config.settings import settings as _settings

# @link:block FnModulesMemoryDepthRecallGetMaxAnchors_9b2fd8 = Structure
def _get_max_anchors() -> int:
    return getattr(_settings, "CAUSAL_MAX_ANCHORS", 3)

# @link:block FnModulesMemoryDepthRecallGetMaxNeighbors_3b2d7d = Structure
def _get_max_neighbors() -> int:
    return getattr(_settings, "CAUSAL_MAX_NEIGHBORS_PER_HOP", 10)

# @link:block FnModulesMemoryDepthRecallGetMaxTreeDepth_c4e648 = Structure
def _get_max_tree_depth() -> int:
    return getattr(_settings, "CAUSAL_MAX_TREE_DEPTH", 4)

# @link:block FnModulesMemoryDepthRecallGetMaxEventsRecall_b700d3 = Structure
def _get_max_events_recall() -> int:
    return getattr(_settings, "CAUSAL_MAX_EVENTS_RECALL", 30)

# @link:block FnModulesMemoryDepthRecallGetMinConfidence_68003d = Structure
def _get_min_confidence() -> float:
    return getattr(_settings, "CAUSAL_MIN_CONFIDENCE", 0.2)

# @link:block FnModulesMemoryDepthRecallGetHotCacheTtl_b4507f = Structure
def _get_hot_cache_ttl() -> float:
    return float(getattr(_settings, "CAUSAL_HOT_CACHE_TTL", 300))

# @link:block FnModulesMemoryDepthRecallGetConfidenceBoostDelta_5552e2 = Structure
def _get_confidence_boost_delta() -> float:
    return float(getattr(_settings, "CAUSAL_CONFIDENCE_BOOST_DELTA", 0.05))

# @link:block FnModulesMemoryDepthRecallGetConfidenceMax_3b688c = Structure
def _get_confidence_max() -> float:
    return float(getattr(_settings, "CAUSAL_CONFIDENCE_MAX", 0.99))

# @link:block FnModulesMemoryDepthRecallGetMinAnchorConfidence_246ba2 = Structure
def _get_min_anchor_confidence() -> float:
    """锚点置信度下限：低于此值视为无关查询，深度回忆回退"""
    return float(getattr(_settings, "CAUSAL_MIN_ANCHOR_CONFIDENCE", 0.50))

# @link:block FnModulesMemoryDepthRecallGetMinEventRelevance_d4eec2 = Structure
def _get_min_event_relevance() -> float:
    """佐证事件最低因果关联度：低于此值不入佐证、不挂链"""
    return float(getattr(_settings, "CAUSAL_MIN_EVENT_RELEVANCE", 0.35))


_intent_cache: Dict[str, Tuple[str, float]] = {}
_intent_cache_ttl: float = 60.0
_MAX_INTENT_CACHE: int = 1024


# @link:block FnModulesMemoryDepthRecallClassifyIntent_fd14cb = Structure
def classify_intent(query: str) -> str:
    """判断查询意图: trace / predict / generalize / counterfactual / shallow"""
    now = time.time()
    cached = _intent_cache.get(query)
    if cached:
        intent, ts = cached
        if now - ts < _intent_cache_ttl:
            return intent
    if len(_intent_cache) >= _MAX_INTENT_CACHE:
        expired = [k for k, (_, ts) in _intent_cache.items() if now - ts >= _intent_cache_ttl]
        for k in expired:
            _intent_cache.pop(k, None)
        while len(_intent_cache) >= _MAX_INTENT_CACHE:
            _intent_cache.pop(next(iter(_intent_cache)), None)
    q = query.lower()
    for intent, patterns in _INTENT_PATTERNS.items():
        for p in patterns:
            if re.search(p, q):
                _intent_cache[query] = (intent, now)
                return intent
    _intent_cache[query] = ("shallow", now)
    return "shallow"


# @link:block FnModulesMemoryDepthRecallShouldTriggerDeepRecall_5c7881 = Structure
def should_trigger_deep_recall(
    query: str,
    shallow_confidence: Optional[float] = None,
    task_type: str = "",
) -> Tuple[bool, str]:
    """判断是否触发深度回忆

    Returns:
        (trigger, reason)
    """
    if classify_intent(query) != "shallow":
        return True, "query_contains_logic_words"
    if shallow_confidence is not None and shallow_confidence < 0.3:
        return True, "shallow_recall_low_confidence"
    if task_type in ("decision", "analysis", "planning"):
        return True, "decision_task"
    return False, ""


@dataclass
class DeepRecallResult:
    """深度回忆输出"""

    # ── 基础信息 ──
    anchor: Optional[CausalNode] = None
    intent: str = ""
    confidence: float = 0.0

    # ── 因果结论 ──
    causal_chains: List[CausalChain] = field(default_factory=list)
    causal_conclusion: str = ""
    shared_factors: List[str] = field(default_factory=list)

    # ── 事件 ──
    supporting_events: List[MemoryEvent] = field(default_factory=list)
    counter_examples: List[MemoryEvent] = field(default_factory=list)

    # ── 状态 ──
    success: bool = False
    fallback: bool = False       # 是否回退到浅层检索
    error: str = ""

# @link:block FnModulesMemoryDepthRecallFormat_68f9e3 = Structure
    def format(self, max_events: int = 5) -> str:
        if self.fallback or not self.success:
            return ""
        lines: List[str] = []

        if self.causal_conclusion:
            lines.append(f"【因果结论】{self.causal_conclusion}")

        if self.shared_factors:
            lines.append(f"【共享因子】{'、'.join(self.shared_factors)}")

        for i, chain in enumerate(self.causal_chains, 1):
            labels = [n.label for n in chain.nodes]
            lines.append(f"  {i}. {' → '.join(labels)} (置信度 {chain.confidence:.0%})")

        if self.supporting_events:
            lines.append("【佐证事件】")
            for ev in self.supporting_events[:max_events]:
                lines.append(f"  · {ev.fact} (重要性 {ev.importance:.0%})")

        if self.counter_examples:
            lines.append("【反例 / 例外】")
            for ev in self.counter_examples[:3]:
                lines.append(f"  · {ev.fact}")

        return "\n".join(lines)


class DepthRecallScheduler:
    """深度回忆调度器"""

# @link:block FnModulesMemoryDepthRecallInit_80df73 = Structure
    def __init__(
        self,
        graph: CausalGraph = None,
        tree: CausalTree = None,
        store: EventStore = None,
        retrieval: EventRetrieval = None,
    ):
        self._graph = graph or CausalGraph.get_instance()
        self._store = store or EventStore.get_instance()
        self._tree = tree or CausalTree(self._graph, store=self._store)
        self._retrieval = retrieval or EventRetrieval.get_instance()

        # 缓存热门因果树结果（带容量上限）
        self._hot_cache: Dict[str, Tuple[DeepRecallResult, float]] = {}
        self._hot_cache_ttl = _get_hot_cache_ttl()
        self._max_hot_cache = 256

        # 增量更新统计（供日志）
        self._update_stats: Dict[str, int] = {"linked": 0, "boosted": 0}

        # 边置信度提升的衰减因子：每次 recall 后每条边最多 + δ
        self._confidence_boost_delta = _get_confidence_boost_delta()
        self._confidence_max = _get_confidence_max()

    @staticmethod
    def _normalize_owner_scope(
        owner_id: Optional[str],
        owner_ids: Optional[Sequence[str]],
        allow_global: bool,
    ) -> Optional[Tuple[str, ...]]:
        """解析深度回忆的授权 owner 集合；None 表示显式全局或未限定。"""
        if allow_global:
            return None
        if owner_ids is not None:
            cleaned = tuple(dict.fromkeys(str(o).strip() for o in owner_ids if str(o).strip()))
            return cleaned
        if owner_id:
            cleaned_one = str(owner_id).strip()
            return (cleaned_one,) if cleaned_one else None
        return None

    # ── 主入口 ──

# @link:block FnModulesMemoryDepthRecallDeepRecall_55c10e = Structure
    async def deep_recall(
        self,
        query: str,
        max_results: int = 10,
        depth_level: int = 1,      # 1=标准, 2=深度
        min_confidence: Optional[float] = None,
        task_type: str = "",
        owner_id: Optional[str] = None,
        owner_ids: Optional[Sequence[str]] = None,
        allow_global: bool = False,
        session_id: str = "", task_id: str = "",
    ) -> DeepRecallResult:
        """执行深度回忆（完整的三步闭环，支持按授权 owner_ids 强隔离）"""
        # 缺省取用户配置（CAUSAL_MIN_CONFIDENCE）；显式传参保持覆盖权。
        # 此前硬编码 0.2 导致配置项存在但不生效。
        if min_confidence is None:
            min_confidence = _get_min_confidence()
        effective_owners = self._normalize_owner_scope(owner_id, owner_ids, allow_global)
        if effective_owners is not None and not effective_owners:
            return self._fallback(query, max_results, "empty_owner_scope")
        if not callable(getattr(self._store, "excluded_causal_node_ids", None)):
            return self._fallback(query, max_results, "unsupported_causal_scope")
        excluded = self._store.excluded_causal_node_ids(
            owner_ids=effective_owners, session_id=session_id, task_id=task_id,
        )
        scope_sig = "global" if effective_owners is None else "|".join(sorted(effective_owners))
        logger.info(f"[DepthRecall] query='{query}' depth={depth_level} scope={scope_sig}")

        # 身份、会话、任务和条数全部参与缓存键。结构化编码避免角色名/查询包含分隔符时碰撞。
        cache_key = f"{query}:{depth_level}:{min_confidence}"
        if effective_owners is not None or session_id or task_id or max_results != 10 or task_type:
            signature = json.dumps([effective_owners, session_id, task_id, max_results, task_type], ensure_ascii=False)
            cache_key += f":scope={signature}"
        if excluded:
            # 一个节点失去最后一条授权证据时，热缓存里的结论和共享因子也随之失效。
            graph_scope = hashlib.sha256(json.dumps(sorted(excluded)).encode()).hexdigest()
            cache_key += f":graph={graph_scope}"
        if cache_key in self._hot_cache:
            result, ts = self._hot_cache[cache_key]
            event_ids = [ev.id for ev in result.supporting_events + result.counter_examples]
            if (time.time() - ts < self._hot_cache_ttl
                    and hasattr(self._store, "events_are_active")
                    and self._store.events_are_active(event_ids, session_id=session_id, task_id=task_id)):
                logger.debug("[DepthRecall] 命中热缓存")
                return result
            self._hot_cache.pop(cache_key, None)

        result = DeepRecallResult(intent=classify_intent(query))
        hops = 2 if depth_level >= 2 else 1

        # Step 1: 因果图定位（限流：最多 _get_max_anchors() 个锚点）
        anchors = self._graph.find_anchor_nodes(query, top_k=_get_max_anchors(), excluded_node_ids=excluded)
        if not anchors:
            logger.info("[DepthRecall] 未找到锚点节点，回退到浅层检索")
            return self._fallback(query, max_results, "no_anchor_nodes")

        # 噪声守卫：锚点置信度低于下限（语义归一化假高分已修复），
        # 视为查询与因果图无关，回退浅层而非输出臆造因果链
        if anchors[0][1] < _get_min_anchor_confidence():
            logger.info(
                f"[DepthRecall] 锚点置信度不足 ({anchors[0][1]:.2f} < "
                f"{_get_min_anchor_confidence():.2f})，回退到浅层检索"
            )
            return self._fallback(query, max_results, "low_anchor_confidence")

        result.anchor = anchors[0][0]
        result.confidence = anchors[0][1]
        logger.info(f"[DepthRecall] 锚点: {result.anchor.label} (置信度 {result.confidence})")

        # 按意图定向扩散（限流：每跳最多 _get_max_neighbors()）
        intent = result.intent
        neighbor_nodes: List[CausalNode] = []
        if intent == "trace":
            neighbor_nodes = self._graph.get_predecessors(
                result.anchor.id, min_confidence,
            )
        elif intent == "predict":
            neighbor_nodes = self._graph.get_successors(
                result.anchor.id, min_confidence,
            )
        else:
            neighbors = self._graph.get_neighbors(
                result.anchor.id, hops=hops, min_confidence=min_confidence, excluded_node_ids=excluded,
            )
            neighbor_nodes = [n for n, _, _ in neighbors]

        neighbor_nodes = [n for n in neighbor_nodes if n.id not in excluded][:_get_max_neighbors()]
        all_anchor_ids = [result.anchor.id] + [n.id for n in neighbor_nodes]

        # Step 2: 因果树下钻（限流：最大深度 _get_max_tree_depth()）
        tree = CausalTree(self._graph, store=self._store, excluded_node_ids=excluded) if excluded else self._tree
        chains: List[CausalChain] = []
        if intent == "trace":
            for nid in all_anchor_ids:
                chains.extend(tree.trace_up(nid, max_depth=_get_max_tree_depth(), min_confidence=min_confidence))
        elif intent == "predict":
            for nid in all_anchor_ids:
                chains.extend(tree.trace_down(nid, max_depth=_get_max_tree_depth(), min_confidence=min_confidence))
        elif intent == "generalize":
            for nid in all_anchor_ids:
                chains.extend(tree.trace_up(nid, max_depth=_get_max_tree_depth(), min_confidence=min_confidence))
                chains.extend(tree.trace_down(nid, max_depth=_get_max_tree_depth(), min_confidence=min_confidence))
            result.shared_factors = tree.compare_lateral(
                all_anchor_ids, max_depth=_get_max_tree_depth(), min_confidence=min_confidence,
            )
        else:
            for nid in all_anchor_ids:
                chains.extend(tree.trace_up(nid, max_depth=_get_max_tree_depth(), min_confidence=min_confidence))
                chains.extend(tree.trace_down(nid, max_depth=5, min_confidence=min_confidence))

        chains.sort(key=lambda c: c.confidence, reverse=True)

        if not chains:
            logger.info("[DepthRecall] 未找到因果链，回退")
            return self._fallback(query, max_results, "no_causal_chains")

        # 补全锚点：溯源链(backward)尾部补锚点、预测链(forward)头部补锚点，
        # 复制 nodes 避免原地修改缓存中的 CausalChain
        anchor = result.anchor
        normalized_chains: List[CausalChain] = []
        for c in chains:
            nodes_copy = list(c.nodes)
            if c.direction == "forward":
                if nodes_copy and nodes_copy[0].id != anchor.id:
                    nodes_copy.insert(0, anchor)
            elif nodes_copy and nodes_copy[-1].id != anchor.id:
                nodes_copy.append(anchor)
            normalized_chains.append(CausalChain(
                nodes=nodes_copy,
                edges=list(c.edges),
                confidence=c.confidence,
                direction=c.direction,
            ))

        # 按节点序列去重（不同入口可能产出相同链路，避免重复刷屏）
        seen: set = set()
        unique_chains: List[CausalChain] = []
        for c in normalized_chains:
            key = tuple(n.id for n in c.nodes)
            if key not in seen:
                seen.add(key)
                unique_chains.append(c)

        chains = unique_chains
        result.causal_chains = chains[:6]

        # Step 3: 事件池召回（限流：最多 _get_max_events_recall() 条；严格透传授权 owner 范围）
        actual_max = min(max_results, _get_max_events_recall())
        supporting, counter = await self._recall_events(
            query, chains, neighbor_nodes, actual_max, intent,
            owner_ids=effective_owners, session_id=session_id, task_id=task_id,
        )
        # 隔离模式下若无任何授权佐证事件，回退避免把他人专属因果链暴露给无权调用者
        if effective_owners is not None and not supporting:
            logger.info("[DepthRecall] 授权范围内无佐证事件，回退浅层检索")
            return self._fallback(query, max_results, "no_authorized_supporting_events")
        result.supporting_events = supporting
        result.counter_examples = counter

        result.causal_conclusion = self._build_conclusion(chains, result.shared_factors)
        result.success = True

        # 增量更新：关联事件→节点、上调边置信度（跨多 owner 全局查询时禁止跨租户回写事件挂链）
        involved_node_ids = {result.anchor.id} | {n.id for n in neighbor_nodes}
        for chain in chains:
            for node in chain.nodes:
                involved_node_ids.add(node.id)
        self._incremental_update(
            result,
            involved_node_ids,
            # 多主体或会话/任务查询不能把窄范围节点反向挂到更广的记忆上。
            skip_cross_owner_linking=(
                effective_owners is None or len(effective_owners) != 1 or bool(session_id or task_id)
            ),
        )

        # 缓存（带容量上限）
        now_ts = time.time()
        if len(self._hot_cache) >= self._max_hot_cache:
            expired = [k for k, (_, ts) in self._hot_cache.items() if now_ts - ts >= self._hot_cache_ttl]
            for k in expired:
                self._hot_cache.pop(k, None)
            while len(self._hot_cache) >= self._max_hot_cache:
                self._hot_cache.pop(next(iter(self._hot_cache)), None)
        self._hot_cache[cache_key] = (result, now_ts)

        logger.info(
            f"[DepthRecall] 完成: {len(chains)} 因果链, {len(supporting)} 佐证事件"
            f" (+{self._update_stats.get('linked', 0)} 事件关联, "
            f"+{self._update_stats.get('boosted', 0)} 边置信度提升)"
        )
        return result

    # ── 事件召回 ──

    # ── 动态权重模板（按意图调整）──
    _WEIGHT_TEMPLATES = {
        "trace":            {"semantic": 0.20, "causal": 0.45, "importance": 0.20, "time": 0.15},
        "predict":          {"semantic": 0.20, "causal": 0.45, "importance": 0.20, "time": 0.15},
        "generalize":       {"semantic": 0.30, "causal": 0.30, "importance": 0.25, "time": 0.15},
        "counterfactual":   {"semantic": 0.25, "causal": 0.40, "importance": 0.20, "time": 0.15},
        "default":          {"semantic": 0.30, "causal": 0.35, "importance": 0.20, "time": 0.15},
    }

    # @link:block DepthRecall_RecallEvents = Retrieve · Loop(Guard)
    async def _recall_events(
        self,
        query: str,
        chains: List[CausalChain],
        neighbor_nodes: List[CausalNode],
        max_results: int,
        intent: str = "default",
        owner_ids: Optional[Sequence[str]] = None,
        session_id: str = "", task_id: str = "",
    ) -> Tuple[List[MemoryEvent], List[MemoryEvent]]:
        """用因果链约束召回事件，区分佐证与反例"""
        # 收集因果节点 ID 集合
        causal_node_ids: set = set()
        for chain in chains:
            for node in chain.nodes:
                causal_node_ids.add(node.id)
        for node in neighbor_nodes:
            causal_node_ids.add(node.id)

        if not causal_node_ids:
            return [], []

        # 通过 EventStore 按标签/关键词搜索关联事件
        node_labels = []
        for nid in causal_node_ids:
            n = self._graph.get_node(nid)
            if n:
                node_labels.extend(n.keywords)
                node_labels.append(n.label)

        filters: _RecallFilters = {}
        if session_id:
            filters["session_id"] = session_id
        if task_id:
            filters["task_id"] = task_id
        if owner_ids is not None:
            filters["owner_ids"] = owner_ids
        try:
            keyword_events = self._store.search_by_keywords(
                list(set(node_labels)), limit=max_results * 3, **filters,
            )
        except TypeError as exc:
            # 旧检索器无法执行前置过滤时跳过该通路，不能扩大到全局再截取。
            logger.warning("[DepthRecall] 关键词检索不支持授权参数 (%s)", type(exc).__name__)
            keyword_events = []

        semantic_events: List[MemoryEvent] = []
        try:
            semantic_events = await self._retrieval.retrieve(
                query, max_results=max_results * 3, threshold=0.0, **filters,
            )
        except Exception as e:
            logger.warning(f"[DepthRecall] 语义检索失败: {e}")

        def visible(ev: MemoryEvent) -> bool:
            return (owner_ids is None or ev.owner_id in owner_ids) and in_memory_scope(
                ev, session_id=session_id, task_id=task_id,
            )

        keyword_events = [ev for ev in keyword_events if visible(ev)]
        semantic_events = [ev for ev in semantic_events if visible(ev)]

        merged: Dict[str, Tuple[MemoryEvent, float, bool]] = {}
        for ev in keyword_events:
            merged[ev.id] = (ev, self._causal_relevance(ev, causal_node_ids), False)
        for ev in semantic_events:
            causal_score = self._causal_relevance(ev, causal_node_ids)
            if ev.id in merged:
                old_causal, old_is_counter = merged[ev.id][1], merged[ev.id][2]
                merged[ev.id] = (ev, max(old_causal, causal_score), old_is_counter)
            else:
                merged[ev.id] = (ev, causal_score, False)

        scored: List[Tuple[MemoryEvent, float, bool]] = []
        min_rel = _get_min_event_relevance()
        for ev_id, (ev, causal_rel, is_counter) in merged.items():
            if effective_status(ev) != "active":
                continue
            semantic = 0.0
            for se in semantic_events:
                if se.id == ev_id:
                    semantic = 0.5
                    break
            # 动态权重打分（按意图调整各维度权重）
            w = self._WEIGHT_TEMPLATES.get(intent, self._WEIGHT_TEMPLATES["default"])
            final_score = (
                w["semantic"]   * semantic +
                w["causal"]     * causal_rel +
                w["importance"] * ev.importance +
                w["time"]       * self._time_decay(ev.event_time or ev.time)
            )
            # 佐证准入门槛：因果关联不足的事件不能冒充"因果佐证"。
            # 低分者仍作反例候选，否则直接丢弃——避免跨场景的高重要度事件混入
            #（它们由浅层检索负责召回，深度回忆只输出因果相关的实例）。
            if causal_rel < min_rel:
                is_counter = (causal_rel < 0.2 and semantic < 0.2
                              and ev.importance < 0.4)
                if not is_counter:
                    continue
            scored.append((ev, final_score, is_counter))

        scored.sort(key=lambda x: x[1], reverse=True)
        supporting = [ev for ev, _, is_c in scored if not is_c][:max_results]
        counter = [ev for ev, _, is_c in scored if is_c][:3]

        return supporting, counter

# @link:block FnModulesMemoryDepthRecallCausalRelevance_80d3d7 = Structure
    def _causal_relevance(self, event: MemoryEvent, causal_node_ids: set) -> float:
        """计算事件与因果节点集合的关联度

        基于:
        - 事件已关联的 causal_node_ids 直接命中率（最高 1.0）
        - 事件向量与节点向量的余弦相似度（向量匹配）
        - 事件文本关键词与节点 label/keywords 的匹配率（兜底）

        显式归属守卫：事件已被关联到"目标集合之外"的因果节点时，
        视为系统已确认它属于其它概念，不再采信语义/词项重叠——
        否则"同一天/共有关键词"的无关事件会被误判为因果佐证，
        且会被增量更新永久挂链、自我强化。
        """
        causal_target = set(causal_node_ids or [])
        assigned = set(event.causal_node_ids or [])

        # 直接命中：事件已显式关联到这些因果节点
        if causal_target and assigned:
            direct_hits = len(assigned & causal_target)
            if direct_hits > 0:
                return min(1.0, 0.4 + 0.6 * direct_hits / max(len(causal_target), 1))

        # 显式归属守卫：事件的所有显式关联都落在目标集合之外 → 检查图上连通性。
        # 若事件归属节点与目标集合在同一因果链（1 跳邻接），视为同链佐证（强信号）；
        # 若属完全独立的节点（如孤立的"补丁发布"），则与目标集合无因果关联。
        connected = False
        if assigned and not (assigned & causal_target):
            if not any(self._node_connected_to_set(a, causal_target) for a in assigned):
                return 0.0
            connected = True

        # 向量匹配：计算事件向量与节点向量的余弦相似度
        try:
            from modules.memory.embedding import get_embedding_engine
            eng = get_embedding_engine()
            if eng._loaded:
                event_text = f"{event.fact} {event.thought} {event.lesson}"
                event_vec = eng.embed(event_text)
                if event_vec:
                    max_sim = 0.0
                    for nid in causal_target:
                        node = self._graph.get_node(nid)
                        if node:
                            node_text = f"{node.label} {' '.join(node.keywords)}"
                            node_vec = eng.embed(node_text)
                            if node_vec:
                                # 余弦相似度（向量已归一化，直接点积）
                                sim = sum(a * b for a, b in zip(event_vec, node_vec))
                                max_sim = max(max_sim, sim)
                    if max_sim > 0:
                        # 同链关联：基础 0.4（与直接命中同档）+ 语义调节
                        return min(1.0, 0.4 + 0.6 * max_sim) if connected else min(1.0, max_sim)
        except Exception as _swallowed_err:
            logger.debug(f"[_causal_relevance] ignored Exception: {_swallowed_err}")

        # 文本关键词匹配（兜底）
        text = f"{event.fact} {event.thought} {event.lesson} {' '.join(event.keywords)}".lower()
        if not text:  # pragma: no cover  # 防御分支：f-string 恒含空格，text 永不为空串，无法触达
            return 0.0

        all_labels = set()
        for nid in causal_target:
            node = self._graph.get_node(nid)
            if node:
                all_labels.add(node.label.lower())
                all_labels.update(k.lower() for k in node.keywords)

        if not all_labels:
            return 0.0

        hits = sum(1 for label in all_labels if label in text)
        text_score = min(1.0, hits / max(len(all_labels), 1) * 2.0)
        # 同链关联：基础 0.4 + 文本匹配调节
        return min(1.0, 0.4 + 0.6 * text_score) if connected else text_score

# @link:block FnModulesMemoryDepthRecallNodeConnectedToSet_d06a47 = Structure
    def _node_connected_to_set(self, node_id: str, target: set, depth: int = 1) -> bool:
        """判断节点是否与目标节点集合在图上有邻接关系（同一因果链）

        用于显式归属守卫：事件归属节点即便不在目标集合内，
        只要与目标集合 1 跳相连，仍视为同链相关而非跨场景噪声。
        """
        if node_id in target:
            return True
        try:
            neighbors = self._graph.get_neighbors(node_id, hops=depth)
            return any(n.id in target for n, _, _ in neighbors)
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            logger.debug("[DepthRecall] 无法确认节点关联 (%s)", type(exc).__name__)
            return False

# @link:block FnModulesMemoryDepthRecallTimeDecay_a13eb5 = Structure
    @staticmethod
    def _time_decay(iso_time: str) -> float:
        import math
        from datetime import datetime, timezone
        try:
            if not iso_time:
                return 0.5
            t = datetime.fromisoformat(iso_time.replace("Z", "+00:00"))
            days = max(0.0, (datetime.now(timezone.utc) - t).total_seconds() / 86400)
            return math.exp(-0.01 * days)
        except (ValueError, TypeError):
            return 0.5

    # ── 结论构建 ──

# @link:block FnModulesMemoryDepthRecallBuildConclusion_957017 = Structure
    @staticmethod
    def _build_conclusion(chains: List[CausalChain], shared_factors: List[str]) -> str:
        if not chains:
            return ""
        top = chains[0]
        labels = [n.label for n in top.nodes]
        conclusion = f"发现 {len(chains)} 条因果链，核心链路: {' → '.join(labels)}"
        if shared_factors:
            conclusion += f"，共享因子: {'、'.join(shared_factors)}"
        return conclusion

    # ── 增量更新闭环 ──

    # @link:block DepthRecall_IncrementalUpdate = Loop(Guard · Write)
    def _incremental_update(
        self,
        result: DeepRecallResult,
        node_ids: set,
        *,
        skip_cross_owner_linking: bool = False,
    ):
        """每次深度回忆成功后执行增量更新

        1. 将佐证事件关联到因果节点（写 causal_node_ids）
        2. 提升召回链路上各边的置信度
        """
        self._update_stats = {"linked": 0, "boosted": 0}

        # 1. 把佐证事件挂载到因果节点（挂链守卫：因果关联不足的事件不永久污染因果图；
        #    全局跨多租户检索时跳过事件挂链，防止把总指挥的因果节点污染到其他 Agent 事件上）
        min_rel = _get_min_event_relevance()
        if not skip_cross_owner_linking:
            for ev in result.supporting_events:
                if self._causal_relevance(ev, node_ids) < min_rel:
                    continue
                current_ids = set(ev.causal_node_ids or [])
                new_ids = current_ids | node_ids
                if new_ids != current_ids:
                    if hasattr(self._store, "link_causal_nodes"):
                        if not self._store.link_causal_nodes(ev.id, new_ids):
                            continue
                        ev.causal_node_ids = sorted(new_ids)
                    else:
                        ev.causal_node_ids = sorted(new_ids)
                        self._store.save_event(ev)
                    self._update_stats["linked"] += 1

                # 同步更新节点上的 event_count，并受每日置信度上限约束（防自增固化）
                for nid in node_ids:
                    node = self._graph.get_node(nid)
                    if node:
                        has_event_already = nid in current_ids
                        if not has_event_already:
                            node.event_count += 1
                            self._graph.save_node(node)
                        self._graph.boost_confidence(nid, 0.02)

        # 2. 提升召回链路上各边的置信度
        seen_edges: set = set()
        for chain in result.causal_chains:
            for edge in chain.edges:
                if edge.id in seen_edges:
                    continue
                seen_edges.add(edge.id)
                existing = self._graph.get_edge(edge.id)
                if existing:
                    new_conf = min(
                        self._confidence_max,
                        existing.confidence + self._confidence_boost_delta,
                    )
                    if new_conf > existing.confidence:
                        existing.confidence = new_conf
                        self._graph.save_edge(existing)
                        self._update_stats["boosted"] += 1

        # 3. 提升锚点节点自身的置信度（遵守每日置信度上限）
        if result.anchor:
            self._graph.boost_confidence(result.anchor.id, 0.01)

        # 4. 如果有共享因子，尝试补全新节点（高阶：检查是否已有节点，没有则创建）
        for factor in result.shared_factors:
            existing_nodes = self._graph.find_nodes_by_label(factor)
            if not existing_nodes:
                new_node = CausalNode(
                    label=factor,
                    node_type="condition",
                    description="从深度回忆中发现的共享因果因子",
                    keywords=[factor],
                    importance=0.5,
                    confidence=0.3,
                )
                self._graph.save_node(new_node)
                logger.info(f"[DepthRecall] 自动创建新因果节点: {factor} ({new_node.id})")

    # ── 回退 ──

# @link:block FnModulesMemoryDepthRecallFallback_45906a = Structure
    def _fallback(self, query: str, max_results: int, reason: str) -> DeepRecallResult:
        result = DeepRecallResult(
            success=False, fallback=True, error=reason, intent="shallow",
        )
        logger.info(f"[DepthRecall] 回退到浅层检索: {reason}")
        return result

    # ── 工具 ──

# @link:block FnModulesMemoryDepthRecallInvalidateCache_b38c16 = Structure
    def invalidate_cache(self, query: str = None):
        if query:
            # 缓存 key 含 min_confidence 后缀，按前缀失效，避免阈值变化后漏删
            prefix = f"{query}:"
            for key in [k for k in self._hot_cache if k.startswith(prefix)]:
                self._hot_cache.pop(key, None)
        else:
            self._hot_cache.clear()
        self._tree.invalidate_cache()
