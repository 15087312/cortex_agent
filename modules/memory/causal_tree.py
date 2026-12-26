"""
CausalTree — 因果树：两种推理能力

1. 图推理 (trace_up/trace_down)：沿因果边遍历，回答"为什么/导致什么"
2. 树推理 (expand_node)：展开节点的具体证据，回答"有什么依据"

因果图存抽象概念和关系，因果树提供两种查询视角。
"""
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from infra.memory_lifecycle import effective_status
from modules.memory.causal_graph import CausalGraph, CausalNode, CausalEdge

from utils.logger import get_logger
logger = get_logger(__name__)


@dataclass
class CacheEntry:
    """缓存条目（带版本号）"""
    value: Any
    version: int
    expires_at: float  # 过期时间戳


@dataclass
class CausalChain:
    """一条因果链（图推理用）"""
    nodes: List[CausalNode] = field(default_factory=list)
    edges: List[CausalEdge] = field(default_factory=list)
    confidence: float = 0.0
    direction: str = "forward"   # forward / backward

# @link:block FnModulesMemoryCausalTreeSummary_39b4d7 = Structure
    def summary(self, max_nodes: int = 5) -> str:
        labels = [n.label for n in self.nodes[:max_nodes]]
        return " → ".join(labels)


@dataclass
class EvidenceItem:
    """一条证据事件"""
    event_id: str
    fact: str
    thought: str = ""
    lesson: str = ""
    importance: float = 0.5
    event_type: str = "fact"
    keywords: List[str] = field(default_factory=list)
    time: str = ""
    # 与节点的关系
    relation: str = ""  # supports / contradicts / illustrates


@dataclass
class EvidenceTree:
    """一个节点的证据树 — 抽象↔具体的桥梁

    node: 抽象节点（概念）
    evidence: 该节点支撑的所有具体事件
    parent_chain: 从根因到该节点的因果路径
    child_chains: 从该节点到结果的因果路径
    """
    node: CausalNode
    evidence: List[EvidenceItem] = field(default_factory=list)
    parent_chain: List[CausalNode] = field(default_factory=list)
    child_chains: List[List[CausalNode]] = field(default_factory=list)
    confidence: float = 0.0

# @link:block FnModulesMemoryCausalTreeFormat_e7456c = Structure
    def format(self) -> str:
        lines = [f"【{self.node.label}】(置信度 {self.confidence:.0%})"]

        if self.parent_chain:
            labels = [n.label for n in self.parent_chain]
            lines.append(f"  原因链: {' ← '.join(labels)}")

        if self.evidence:
            lines.append(f"  证据 ({len(self.evidence)} 条):")
            for ev in self.evidence[:5]:
                lines.append(f"    · {ev.fact[:60]} (重要性 {ev.importance:.1f})")

        if self.child_chains:
            lines.append("  后果:")
            for chain in self.child_chains:
                labels = [n.label for n in chain]
                lines.append(f"    → {' → '.join(labels)}")

        return "\n".join(lines)


# 兼容旧代码的别名
CausalTreeResult = EvidenceTree


class CausalTree:
    """因果树：抽象节点 → 具体事件的桥梁"""

# @link:block FnModulesMemoryCausalTreeInit_7e0257 = Structure
    def __init__(
        self, graph: CausalGraph = None, store=None, *, owner_ids: Optional[Sequence[str]] = None,
        excluded_node_ids: frozenset[str] = frozenset(),
    ):
        self._graph = graph or CausalGraph.get_instance()
        self._store = store
        # 受限树只在本次检索内复用，绝不把别的身份或旧作用域的路径缓存带入本次查询。
        self._owner_ids = tuple(owner_ids) if owner_ids is not None else None
        self._excluded_node_ids = excluded_node_ids
        # 缓存：key → CacheEntry(value, version, expires_at)
        self._cache: Dict[str, CacheEntry] = {}
        self._cache_ttl = 300.0  # 5 分钟 TTL
        self._max_cache_size = 512

# @link:block FnModulesMemoryCausalTreeGetCacheKey_9a7a56 = Structure
    def _get_cache_key(self, method: str, **kwargs) -> str:
        """生成缓存 key"""
        parts = [method]
        for k, v in sorted(kwargs.items()):
            if isinstance(v, list):
                v = ",".join(str(x) for x in sorted(v))
            parts.append(f"{k}={v}")
        return ":".join(parts)

# @link:block FnModulesMemoryCausalTreeGetCached_e792f0 = Structure
    def _get_cached(self, key: str, node_version: int) -> Optional[Any]:
        """获取缓存（检查版本号和 TTL）"""
        entry = self._cache.get(key)
        if not entry:
            return None
        if time.time() > entry.expires_at:
            self._cache.pop(key, None)
            return None
        if entry.version < node_version:
            # 节点已更新，缓存失效
            self._cache.pop(key, None)
            return None
        return entry.value

# @link:block FnModulesMemoryCausalTreeSetCache_95cbde = Structure
    def _set_cache(self, key: str, value: Any, version: int):
        """设置缓存（带容量上限与过期清理）"""
        now = time.time()
        if len(self._cache) >= getattr(self, "_max_cache_size", 500):
            expired = [k for k, v in self._cache.items() if now > v.expires_at]
            for k in expired:
                self._cache.pop(k, None)
            while len(self._cache) >= self._max_cache_size:
                oldest = next(iter(self._cache))
                self._cache.pop(oldest, None)
        self._cache[key] = CacheEntry(
            value=value,
            version=version,
            expires_at=now + self._cache_ttl,
        )

# @link:block FnModulesMemoryCausalTreeInvalidateCache_89e218 = Structure
    def invalidate_cache(self, node_ids: Optional[Set[str]] = None):
        """使缓存失效
        
        Args:
            node_ids: 可选，指定节点 ID 列表；None 则清空所有缓存
        """
        if node_ids is None:
            self._cache.clear()
            logger.info("[CausalTree] 缓存已清空")
            return
        
        # 删除涉及指定节点的缓存条目
        to_delete = []
        for key in self._cache:
            for nid in node_ids:
                if nid in key:
                    to_delete.append(key)
                    break
        for key in to_delete:
            del self._cache[key]
        
        logger.info(f"[CausalTree] 缓存失效：{len(to_delete)} 条")

# @link:block FnModulesMemoryCausalTreeExpandNode_2f971d = Structure
    def expand_node(self, node_id: str, max_evidence: int = 10) -> EvidenceTree:
        """展开一个节点：返回该节点的证据树

        核心方法：以节点为中心，收集所有支撑它的具体事件，
        同时构建上下游因果链。
        """
        node = None if node_id in self._excluded_node_ids else self._graph.get_node(node_id)
        if not node:
            raise ValueError(f"节点 {node_id} 不存在")

        # 检查缓存（带版本校验）
        cache_key = self._get_cache_key("expand_node", node_id=node_id)
        cached = self._get_cached(cache_key, node.version)
        store = self._event_store()
        if cached and hasattr(store, "events_are_active") and store.events_are_active(
            [item.event_id for item in cached.evidence]
        ):
            logger.debug(f"[CausalTree] 命中缓存：{node_id}")
            return cached

        # 收集支撑事件
        evidence = self._collect_evidence(node_id, max_evidence)

        # 构建上游因果链（原因方向）
        parent_chain = self._trace_to_root(node_id)

        # 构建下游因果链（结果方向）
        child_chains = self._trace_to_leaves(node_id)

        # 计算证据强度
        confidence = self._compute_evidence_confidence(node, evidence, parent_chain)

        result = EvidenceTree(
            node=node,
            evidence=evidence,
            parent_chain=parent_chain,
            child_chains=child_chains,
            confidence=confidence,
        )

        # 写入缓存
        self._set_cache(cache_key, result, node.version)
        return result

    def _event_store(self):
        if self._store is not None:
            return self._store
        from modules.memory.event_store import EventStore
        return EventStore.get_instance()

# @link:block FnModulesMemoryCausalTreeCollectEvidence_22f39b = Structure
    def _collect_evidence(self, node_id: str, limit: int) -> List[EvidenceItem]:
        """按节点索引收集当前有效的具体事件。"""
        store = self._event_store()
        if hasattr(store, "list_events_by_causal_nodes"):
            all_events = store.list_events_by_causal_nodes([node_id], limit=limit, owner_ids=self._owner_ids)
        elif self._owner_ids is not None:
            return []
        else:
            all_events = store.list_events(limit=500)
        evidence = []
        for ev in all_events:
            if self._owner_ids is not None and ev.owner_id not in self._owner_ids:
                continue
            if node_id in (ev.causal_node_ids or []) and effective_status(ev) == "active":
                evidence.append(EvidenceItem(
                    event_id=ev.id,
                    fact=ev.fact,
                    thought=ev.thought,
                    lesson=ev.lesson,
                    importance=ev.importance,
                    event_type=ev.type,
                    keywords=ev.keywords,
                    time=ev.time,
                ))

        # 按重要性排序
        evidence.sort(key=lambda e: e.importance, reverse=True)
        return evidence[:limit]

# @link:block FnModulesMemoryCausalTreeTraceToRoot_afb24f = Structure
    def _trace_to_root(self, node_id: str, max_depth: int = 5) -> List[CausalNode]:
        """从节点向上溯源到根因"""
        path = []
        visited = set()
        current = node_id

        for _ in range(max_depth):
            if current in visited:
                break
            visited.add(current)

            predecessors = [n for n in self._graph.get_predecessors(current) if n.id not in self._excluded_node_ids]
            if not predecessors:
                break

            # 选置信度最高的前驱
            best = max(predecessors, key=lambda p: p.confidence)
            path.append(best)
            current = best.id

        path.reverse()
        return path

# @link:block FnModulesMemoryCausalTreeTraceToLeaves_a10ee7 = Structure
    def _trace_to_leaves(self, node_id: str, max_depth: int = 5) -> List[List[CausalNode]]:
        """从节点向下追踪到叶节点，返回多条因果链"""
        chains: List[List[CausalNode]] = []
        self._dfs_down(node_id, [], chains, 0, max_depth)
        # 去重：相同终点只保留最短路径
        seen: Dict[str, List[CausalNode]] = {}
        for chain in chains:
            key = chain[-1].id if chain else None
            if key and (key not in seen or len(chain) < len(seen[key])):
                seen[key] = chain
        return list(seen.values())

# @link:block FnModulesMemoryCausalTreeDfsDown_f06c21 = Structure
    def _dfs_down(self, node_id: str, path: List[CausalNode],
                  results: List[List[CausalNode]], depth: int, max_depth: int):
        """深度优先遍历下游（用 path 做环路检测，不污染兄弟分支）"""
        if depth >= max_depth:
            return

        successors = [n for n in self._graph.get_successors(node_id) if n.id not in self._excluded_node_ids]
        if not successors:
            if path:
                results.append(list(path))
            return

        for succ in successors:
            # 环路检测：只看当前路径，不看兄弟分支
            if any(n.id == succ.id for n in path):
                continue
            path.append(succ)
            self._dfs_down(succ.id, path, results, depth + 1, max_depth)
            path.pop()

# @link:block FnModulesMemoryCausalTreeComputeEvidenceConfidence_bfb33c = Structure
    def _compute_evidence_confidence(self, node: CausalNode,
                                     evidence: List[EvidenceItem],
                                     parent_chain: List[CausalNode]) -> float:
        """计算证据强度：节点置信度 × 事件数量权重 × 因果链深度"""
        base = node.confidence
        evidence_factor = min(1.0, len(evidence) / 5.0)  # 5条证据=满分
        chain_factor = min(1.0, len(parent_chain) / 3.0)  # 3层深度=满分
        return min(0.99, base * 0.4 + evidence_factor * 0.3 + chain_factor * 0.3)

    # ── 图推理：沿因果边遍历 ──

# @link:block FnModulesMemoryCausalTreeTraceUp_a9eb50 = Structure
    def trace_up(
        self,
        node_id: str,
        max_depth: int = 5,
        min_confidence: float = 0.0,
        time_window: Optional[str] = None,
    ) -> List[CausalChain]:
        """图推理溯源：从锚点沿边向根因方向遍历，返回因果链
        
        Args:
            node_id: 锚点节点 ID
            max_depth: 最大深度
            min_confidence: 最小边置信度
            time_window: 可选，时间窗口（如"30d", "7d"）— 只遍历该时间范围内的边
        """
        # 检查缓存
        cache_key = self._get_cache_key(
            "trace_up",
            node_id=node_id,
            max_depth=max_depth,
            min_confidence=min_confidence,
            time_window=time_window,
        )
        node = self._graph.get_node(node_id)
        if node:
            cached = self._get_cached(cache_key, node.version)
            if cached is not None:
                logger.debug(f"[CausalTree] 命中 trace_up 缓存：{node_id}")
                return [
                    CausalChain(nodes=list(c.nodes), edges=list(c.edges), confidence=c.confidence, direction=c.direction)
                    for c in cached
                ]

        chains: List[CausalChain] = []
        self._dfs_up(node_id, [], [], max_depth, min_confidence, chains, set(), time_window)
        
        # 写入缓存
        if node:
            self._set_cache(cache_key, chains, node.version)
        return [
            CausalChain(nodes=list(c.nodes), edges=list(c.edges), confidence=c.confidence, direction=c.direction)
            for c in chains
        ]

# @link:block FnModulesMemoryCausalTreeTraceDown_ebdb44 = Structure
    def trace_down(
        self,
        node_id: str,
        max_depth: int = 5,
        min_confidence: float = 0.0,
        time_window: Optional[str] = None,
    ) -> List[CausalChain]:
        """图推理预测：从锚点沿边向结果方向遍历，返回因果链
        
        Args:
            node_id: 锚点节点 ID
            max_depth: 最大深度
            min_confidence: 最小边置信度
            time_window: 可选，时间窗口（如"30d", "7d"）— 只遍历该时间范围内的边
        """
        # 检查缓存
        cache_key = self._get_cache_key(
            "trace_down",
            node_id=node_id,
            max_depth=max_depth,
            min_confidence=min_confidence,
            time_window=time_window,
        )
        node = self._graph.get_node(node_id)
        if node:
            cached = self._get_cached(cache_key, node.version)
            if cached is not None:
                logger.debug(f"[CausalTree] 命中 trace_down 缓存：{node_id}")
                return [
                    CausalChain(nodes=list(c.nodes), edges=list(c.edges), confidence=c.confidence, direction=c.direction)
                    for c in cached
                ]

        chains: List[CausalChain] = []
        self._dfs_down_legacy(node_id, [], [], max_depth, min_confidence, chains, set(), time_window)
        
        # 写入缓存
        if node:
            self._set_cache(cache_key, chains, node.version)
        return [
            CausalChain(nodes=list(c.nodes), edges=list(c.edges), confidence=c.confidence, direction=c.direction)
            for c in chains
        ]

# @link:block FnModulesMemoryCausalTreeDfsUp_6c4b4a = Structure
    def _dfs_up(self, node_id, path_nodes, path_edges, max_depth, min_confidence, results, visited, time_window=None):
        if node_id in self._excluded_node_ids:
            return
        try:
            predecessors = self._graph.get_predecessors(node_id, min_confidence, causal_only=True)
        except TypeError:
            predecessors = self._graph.get_predecessors(node_id, min_confidence)
        predecessors = [n for n in predecessors if n.id not in self._excluded_node_ids]
        if not predecessors or len(path_nodes) >= max_depth:
            if path_nodes:
                chain = CausalChain(
                    nodes=list(reversed(path_nodes)),
                    edges=list(reversed(path_edges)),
                    direction="backward",
                )
                chain.confidence = (
                    sum(e.confidence for e in chain.edges) / max(len(chain.edges), 1)
                ) if chain.edges else 0.0
                results.append(chain)
            elif not path_nodes:
                node = self._graph.get_node(node_id)
                if node:
                    results.append(CausalChain(nodes=[node], direction="backward", confidence=node.confidence))
            return
        for pred in predecessors:
            if pred.id in visited:
                continue
            visited.add(pred.id)
            # 时间窗口过滤
            if time_window:
                import re
                match = re.match(r'(\d+)(d|h|m)', time_window)
                if match:
                    val, unit = int(match.group(1)), match.group(2)
                    seconds = val * (3600 * 24 if unit == 'd' else (3600 if unit == 'h' else 60))
                    time_cond = f" AND created_at >= datetime('now', '-{seconds} seconds')"
                else:
                    time_cond = ""
            else:
                time_cond = ""
            
            query = f"SELECT * FROM edges WHERE from_id=? AND to_id=? AND relation != 'prevents' AND edge_type != 'correlation'{time_cond}"
            edges = self._graph._get_conn().execute(query, (pred.id, node_id)).fetchall()
            edge_list = [CausalEdge.from_dict(dict(e)) for e in edges]
            path_nodes.append(pred)
            path_edges.extend(edge_list)
            self._dfs_up(pred.id, path_nodes, path_edges, max_depth, min_confidence, results, visited, time_window)
            path_nodes.pop()
            for _ in edge_list:
                path_edges.pop()
            visited.discard(pred.id)

# @link:block FnModulesMemoryCausalTreeDfsDownLegacy_27fe79 = Structure
    def _dfs_down_legacy(self, node_id, path_nodes, path_edges, max_depth, min_confidence, results, visited, time_window=None):
        if node_id in self._excluded_node_ids:
            return
        try:
            successors = self._graph.get_successors(node_id, min_confidence, causal_only=True)
        except TypeError:
            successors = self._graph.get_successors(node_id, min_confidence)
        successors = [n for n in successors if n.id not in self._excluded_node_ids]
        if not successors or len(path_nodes) >= max_depth:
            if path_nodes:
                chain = CausalChain(
                    nodes=path_nodes[:], edges=path_edges[:], direction="forward",
                )
                chain.confidence = (
                    sum(e.confidence for e in chain.edges) / max(len(chain.edges), 1)
                ) if chain.edges else 0.0
                results.append(chain)
            elif not path_nodes:
                node = self._graph.get_node(node_id)
                if node:
                    results.append(CausalChain(nodes=[node], direction="forward", confidence=node.confidence))
            return
        for succ in successors:
            if succ.id in visited:
                continue
            visited.add(succ.id)
            # 时间窗口过滤
            if time_window:
                import re
                match = re.match(r'(\d+)(d|h|m)', time_window)
                if match:
                    val, unit = int(match.group(1)), match.group(2)
                    seconds = val * (3600 * 24 if unit == 'd' else (3600 if unit == 'h' else 60))
                    time_cond = f" AND created_at >= datetime('now', '-{seconds} seconds')"
                else:
                    time_cond = ""
            else:
                time_cond = ""
            
            query = f"SELECT * FROM edges WHERE from_id=? AND to_id=? AND relation != 'prevents' AND edge_type != 'correlation'{time_cond}"
            edges = self._graph._get_conn().execute(query, (node_id, succ.id)).fetchall()
            edge_list = [CausalEdge.from_dict(dict(e)) for e in edges]
            path_nodes.append(succ)
            path_edges.extend(edge_list)
            self._dfs_down_legacy(succ.id, path_nodes, path_edges, max_depth, min_confidence, results, visited, time_window)
            path_nodes.pop()
            for _ in edge_list:
                path_edges.pop()
            visited.discard(succ.id)

# @link:block FnModulesMemoryCausalTreeWhatIf_576cf4 = Structure
    def what_if(
        self,
        node_id: str,
        hypothetical_edge: Optional[CausalEdge] = None,
        max_depth: int = 5,
        min_confidence: float = 0.0,
        time_window: Optional[str] = None,
    ) -> List[CausalChain]:
        """反事实推理：假设新边存在时，从锚点向结果方向遍历
        
        Args:
            node_id: 锚点节点 ID
            hypothetical_edge: 假设的新边（None 则只遍历现有边）
            max_depth: 最大深度
            min_confidence: 最小边置信度
            time_window: 可选，时间窗口（如"30d", "7d"）
        
        Returns:
            因果链列表（包含假设边的影响）
        """
        # 检查缓存
        cache_key = self._get_cache_key(
            "what_if",
            node_id=node_id,
            hypothetical_edge=hypothetical_edge.to_dict() if hypothetical_edge else None,
            max_depth=max_depth,
            min_confidence=min_confidence,
            time_window=time_window,
        )
        node = self._graph.get_node(node_id)
        if node:
            cached = self._get_cached(cache_key, node.version)
            if cached is not None:
                logger.debug(f"[CausalTree] 命中 what_if 缓存：{node_id}")
                return [
                    CausalChain(nodes=list(c.nodes), edges=list(c.edges), confidence=c.confidence, direction=c.direction)
                    for c in cached
                ]

        chains = []
        # 先处理假设边（起点在锚点）
        if hypothetical_edge and hypothetical_edge.from_id == node_id:
            target = self._graph.get_node(hypothetical_edge.to_id)
            if target and node:
                chains.append(CausalChain(
                    nodes=[node, target],
                    edges=[hypothetical_edge],
                    direction="forward",
                    confidence=hypothetical_edge.confidence,
                ))
                # 从目标节点继续向下遍历（不原地修改子链，防止污染缓存）
                sub_chains = self.trace_down(
                    hypothetical_edge.to_id,
                    max_depth=max_depth - 1,
                    min_confidence=min_confidence,
                    time_window=time_window,
                )
                for sc in sub_chains:
                    chains.append(CausalChain(
                        nodes=[node, *sc.nodes],
                        edges=[hypothetical_edge, *sc.edges],
                        direction=sc.direction,
                        confidence=sc.confidence,
                    ))

        # 处理锚点的现有下游边
        existing = self.trace_down(
            node_id,
            max_depth=max_depth,
            min_confidence=min_confidence,
            time_window=time_window,
        )
        chains.extend(existing)

        # 按置信度排序去重
        seen = set()
        unique_chains = []
        for c in chains:
            key = tuple(n.id for n in c.nodes)
            if key not in seen:
                seen.add(key)
                unique_chains.append(c)
        unique_chains.sort(key=lambda c: c.confidence, reverse=True)

        # 写入缓存并返回去重排序后的结果
        if node:
            self._set_cache(cache_key, unique_chains, node.version)
        return [
            CausalChain(nodes=list(c.nodes), edges=list(c.edges), confidence=c.confidence, direction=c.direction)
            for c in unique_chains
        ]

# @link:block FnModulesMemoryCausalTreeDfsWhatIf_b5dcd5 = Structure
    def _dfs_what_if(
        self,
        node_id,
        path_nodes,
        path_edges,
        max_depth,
        min_confidence,
        results,
        visited,
        time_window=None,
        hypothetical_edge: Optional[CausalEdge] = None,
    ):
        # 首先处理假设边
        if hypothetical_edge and hypothetical_edge.from_id == node_id:
            # 如果假设边的起点是当前节点，则直接添加
            path_nodes.append(self._graph.get_node(hypothetical_edge.to_id))
            path_edges.append(hypothetical_edge)
            self._dfs_down_legacy(
                hypothetical_edge.to_id,
                path_nodes,
                path_edges,
                max_depth - 1,
                min_confidence,
                results,
                visited,
                time_window,
            )
            path_nodes.pop()
            path_edges.pop()

        # 然后处理现有边
        successors = self._graph.get_successors(node_id, min_confidence)
        if not successors or len(path_nodes) >= max_depth:
            if path_nodes:
                chain = CausalChain(
                    nodes=path_nodes[:],
                    edges=path_edges[:],
                    direction="forward",
                )
                chain.confidence = (
                    sum(e.confidence for e in chain.edges) / max(len(chain.edges), 1)
                ) if chain.edges else 0.0
                results.append(chain)
            elif not path_nodes:
                node = self._graph.get_node(node_id)
                if node:
                    results.append(CausalChain(nodes=[node], direction="forward", confidence=node.confidence))
            return
        for succ in successors:
            if succ.id in visited:
                continue
            visited.add(succ.id)
            # 时间窗口过滤
            if time_window:
                import re
                match = re.match(r'(\d+)(d|h|m)', time_window)
                if match:
                    val, unit = int(match.group(1)), match.group(2)
                    seconds = val * (3600 * 24 if unit == 'd' else (3600 if unit == 'h' else 60))
                    time_cond = f" AND created_at >= datetime('now', '-{seconds} seconds')"
                else:
                    time_cond = ""
            else:
                time_cond = ""
            
            query = f"SELECT * FROM edges WHERE from_id=? AND to_id=? AND relation != 'prevents' AND edge_type != 'correlation'{time_cond}"
            edges = self._graph._get_conn().execute(query, (node_id, succ.id)).fetchall()
            edge_list = [CausalEdge.from_dict(dict(e)) for e in edges]
            path_nodes.append(succ)
            path_edges.extend(edge_list)
            self._dfs_what_if(
                succ.id,
                path_nodes,
                path_edges,
                max_depth,
                min_confidence,
                results,
                visited,
                time_window,
                hypothetical_edge,
            )
            path_nodes.pop()
            for _ in edge_list:
                path_edges.pop()
            visited.discard(succ.id)

# @link:block FnModulesMemoryCausalTreeCompareLateral_5f2904 = Structure
    def compare_lateral(self, node_ids: List[str], max_depth: int = 3, min_confidence: float = 0.0) -> List[str]:
        """横向对比：找多条链路的共享因子（真实交集，空输入返回空列表）。"""
        if not node_ids:
            return []
        per_node_sets: List[set] = []
        for nid in node_ids:
            labels = set()
            chains = self.trace_up(nid, max_depth, min_confidence)
            for c in chains:
                for n in c.nodes:
                    labels.add(n.label)
            per_node_sets.append(labels)
        shared = set.intersection(*per_node_sets) if per_node_sets else set()
        return sorted(shared)
