"""
CausalGraph — 因果图存储与邻域扩散

持久化:
- data/causal.db 中 nodes / edges 两张表
"""
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple, cast

from config.settings import settings
from utils.logger import setup_logger

logger = setup_logger("causal_graph")

CAUSAL_RELATIONS = {"causes", "prevents", "requires", "alternatives"}

NODE_TYPES = {"root", "cause", "effect", "condition", "counterfactual"}

# 锚点语义相似度门槛：无关键词命中时，绝对余弦相似度低于此值不构成有效锚点
# （与事件检索的 MIN_SEMANTIC_SIMILARITY=0.30 保持一致）
_MIN_ANCHOR_SEMANTIC_SIMILARITY = 0.30


@dataclass
class CausalNode:
    id: str = ""
    label: str = ""              # 节点名称（如"项目延期"）
    node_type: str = "cause"     # root / cause / effect / condition / counterfactual
    description: str = ""        # 详细描述
    keywords: List[str] = field(default_factory=list)
    importance: float = 0.5      # 节点重要性
    confidence: float = 0.5      # 因果置信度 0-1
    confidence_daily_count: float = 0  # 今日累计置信度增强量（用于防止膨胀）
    confidence_last_reset: str = ""  # 最后重置日期标识（ISO 格式，用于每日重置）
    event_count: int = 0         # 挂载的事件数
    version: int = 0             # 版本号（用于缓存失效）
    updated_at: str = ""         # 更新时间（ISO）

# @link:block FnModulesMemoryCausalGraphToDict_f2686d = Structure
    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "node_type": self.node_type,
            "description": self.description,
            "keywords": json.dumps(self.keywords, ensure_ascii=False),
            "importance": self.importance,
            "confidence": self.confidence,
            "confidence_daily_count": self.confidence_daily_count,
            "confidence_last_reset": self.confidence_last_reset,
            "event_count": self.event_count,
            "version": self.version,
            "updated_at": self.updated_at,
        }

# @link:block FnModulesMemoryCausalGraphFromDict_afc8ab = Structure
    @classmethod
    def from_dict(cls, d: dict) -> "CausalNode":
        return cls(
            id=d["id"],
            label=d["label"],
            node_type=d.get("node_type", "cause"),
            description=d.get("description", ""),
            keywords=json.loads(d.get("keywords", "[]")),
            importance=d.get("importance", 0.5),
            confidence=d.get("confidence", 0.5),
            confidence_daily_count=d.get("confidence_daily_count", 0),
            confidence_last_reset=d.get("confidence_last_reset", ""),
            event_count=d.get("event_count", 0),
            version=d.get("version", 0),
            updated_at=d.get("updated_at", ""),
        )


@dataclass
class CausalEdge:
    id: str = ""
    from_id: str = ""
    to_id: str = ""
    relation: str = "causes"     # causes / prevents / requires / alternatives
    edge_type: str = "causal"    # causal / correlation（因果 / 仅共现相关）
    confidence: float = 0.5      # 边置信度
    label: str = ""              # 可选：关系描述
    created_at: str = ""         # 创建时间（ISO），用于时间窗口过滤
    version: int = 0             # 版本号（用于缓存失效）
    # 边的每日置信度增强状态。event_reducer 的防膨胀逻辑早就在读写这两个
    # 字段，但 CausalEdge 从未声明它们：读已有边时直接 AttributeError，
    # 被外层 except 吞成“因果图保存失败”，置信度增强实际从未生效。
    confidence_daily_count: float = 0.0
    confidence_last_reset: str = ""

# @link:block FnModulesMemoryCausalGraphToDict_d73a20 = Structure
    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "from_id": self.from_id,
            "to_id": self.to_id,
            "relation": self.relation,
            "edge_type": self.edge_type,
            "confidence": self.confidence,
            "label": self.label,
            "created_at": self.created_at,
            "version": self.version,
            "confidence_daily_count": self.confidence_daily_count,
            "confidence_last_reset": self.confidence_last_reset,
        }

# @link:block FnModulesMemoryCausalGraphFromDict_746f69 = Structure
    @classmethod
    def from_dict(cls, d: dict) -> "CausalEdge":
        return cls(
            id=d["id"],
            from_id=d["from_id"],
            to_id=d["to_id"],
            relation=d.get("relation", "causes"),
            edge_type=d.get("edge_type", "causal"),
            confidence=d.get("confidence", 0.5),
            label=d.get("label", ""),
            created_at=d.get("created_at", ""),
            version=d.get("version", 0),
            confidence_daily_count=d.get("confidence_daily_count", 0),
            confidence_last_reset=d.get("confidence_last_reset", ""),
        )


class CausalGraph:
    """因果图 — 节点和边的持久化存储，支持邻域扩散"""

    _instance: Optional["CausalGraph"] = None
    _lock = threading.Lock()

# @link:block FnModulesMemoryCausalGraphInit_1f99c1 = Structure
    def __init__(self, db_path: str = None):
        db_path = db_path or cast(str, getattr(settings, "CAUSAL_DB_PATH", "data/causal.db"))
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._db_path = db_path
        self._conn: Optional[sqlite3.Connection] = None
        self._write_lock = threading.Lock()  # 写操作互斥锁
        self._metrics: Dict[str, Any] = {
            "node_count": 0,
            "edge_count": 0,
            "query_count": 0,
            "last_query_time": 0.0,
            "avg_query_time": 0.0,
            "query_time_samples": [],
        }

# @link:block FnModulesMemoryCausalGraphGetInstance_fe36f7 = Structure
    @classmethod
    def get_instance(cls, **kwargs) -> "CausalGraph":
        """端口优先取因果图：接管 ``causal_graph`` 端口 = 换掉全部调用点。

        内置单例挪进 ``_builtin_instance``，bootstrap 给这条端口的 provider 指的也是
        它 —— 指回本函数就是 端口→本函数→端口 的一调用即递归，那种接线由
        scripts/seam_catalogue.py 在生成目录时判错。
        带参数的调用点在接管后不再传参：插件自己决定用什么构造，原来的参数只喂内置实现。
        """
        from infra.tool_manager.service_registry import get_capability

        factory = get_capability("causal_graph")
        if factory is not None:
            return factory()
        return cls._builtin_instance(**kwargs)

# @link:block FnModulesMemoryCausalGraphBuiltinInstance_450ba2 = Structure
    @classmethod
    def _builtin_instance(cls, **kwargs) -> "CausalGraph":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls(**kwargs)
        return cls._instance

    # ── DB ──

# @link:block FnModulesMemoryCausalGraphGetConn_95c343 = Structure
    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            # 工具/异步任务会在共享线程池的不同线程里操作同一单例（如 memory_manage、
            # causal_graph_edit）；EventStore 同样设为 False，这里对齐避免跨线程
            # "SQLite objects created in a thread can only be used in that same thread"。
            self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._init_db()
        return self._conn

# @link:block FnModulesMemoryCausalGraphInitDb_daba04 = Structure
    def _init_db(self):
        conn = self._get_conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS nodes (
                id TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                node_type TEXT DEFAULT 'cause',
                description TEXT DEFAULT '',
                keywords TEXT DEFAULT '[]',
                importance REAL DEFAULT 0.5,
                confidence REAL DEFAULT 0.5,
                confidence_daily_count INTEGER DEFAULT 0,
                confidence_last_reset TEXT DEFAULT '',
                event_count INTEGER DEFAULT 0,
                version INTEGER DEFAULT 0,
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS edges (
                id TEXT PRIMARY KEY,
                from_id TEXT NOT NULL REFERENCES nodes(id),
                to_id TEXT NOT NULL REFERENCES nodes(id),
                relation TEXT DEFAULT 'causes',
                edge_type TEXT DEFAULT 'causal',
                confidence REAL DEFAULT 0.5,
                label TEXT DEFAULT '',
                created_at TEXT DEFAULT '',
                version INTEGER DEFAULT 0,
                confidence_daily_count INTEGER DEFAULT 0,
                confidence_last_reset TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_edges_from ON edges(from_id);
            CREATE INDEX IF NOT EXISTS idx_edges_to ON edges(to_id);
            CREATE INDEX IF NOT EXISTS idx_edges_from_to ON edges(from_id, to_id);
            CREATE INDEX IF NOT EXISTS idx_nodes_label ON nodes(label);
            CREATE INDEX IF NOT EXISTS idx_edges_created_at ON edges(created_at);
        """)
        conn.commit()
        self._migrate_schema(conn)

# @link:block FnModulesMemoryCausalGraphUpdateMetrics_deca55 = Structure
    def _update_metrics(self):
        """更新监控指标"""
        try:
            conn = self._get_conn()
            row = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()
            self._metrics["node_count"] = row[0] if row else 0
            row = conn.execute("SELECT COUNT(*) FROM edges").fetchone()
            self._metrics["edge_count"] = row[0] if row else 0
        except (sqlite3.Error, OSError, RuntimeError) as e:
            # 指标重算失败会让 get_metrics() 返回陈旧值，属静默失真，按 §130-5 至少告警
            logger.warning(f"[因果图] 指标重算失败: {e}")

# @link:block FnModulesMemoryCausalGraphGetMetrics_d19cc2 = Structure
    def get_metrics(self) -> Dict[str, Any]:
        """获取 Prometheus 风格的监控指标

        Returns:
            字典格式的指标，包含：
            - causal_graph_nodes_total: 节点总数
            - causal_graph_edges_total: 边总数
            - causal_graph_query_count: 查询次数
            - causal_graph_avg_query_time_seconds: 平均查询时间
            - causal_graph_last_query_time_seconds: 最后一次查询时间
        """
        # 生产写路径只维护 query_count/edge_count，node_count/edge_count 只有本方法
        # 会按表重算；不调它则管理 API 看到的总数恒为初始值 0（实测 bug）。
        self._update_metrics()
        return {
            "causal_graph_nodes_total": self._metrics["node_count"],
            "causal_graph_edges_total": self._metrics["edge_count"],
            "causal_graph_query_count": self._metrics["query_count"],
            "causal_graph_avg_query_time_seconds": self._metrics["avg_query_time"],
            "causal_graph_last_query_time_seconds": self._metrics["last_query_time"],
        }

# @link:block FnModulesMemoryCausalGraphRecordQueryTime_784781 = Structure
    def record_query_time(self, query_time: float):
        """记录查询时间"""
        self._metrics["query_count"] += 1
        self._metrics["last_query_time"] = query_time
        self._metrics["query_time_samples"].append(query_time)
        if len(self._metrics["query_time_samples"]) > 100:
            self._metrics["query_time_samples"].pop(0)
        if self._metrics["query_time_samples"]:
            self._metrics["avg_query_time"] = sum(self._metrics["query_time_samples"]) / len(self._metrics["query_time_samples"])

    # ── 置信度增量调整（带每日上限，防御膨胀） ──

# @link:block FnModulesMemoryCausalGraphBoostConfidence_5ce66d = Structure
    def boost_confidence(self, node_id: str, delta: float,
                         daily_cap: float = 0.2) -> float:
        """带「每日累计上限」的置信度增量调整（防御长期膨胀）。

        正向 boost 每天累计不超过 daily_cap；负向（delta<0）不受上限约束
        （抑制性调整不会膨胀，无需防）。置信度永远 clamp 在 [0.01, 0.99]。

        Returns:
            调整后的置信度；节点不存在时返回 0.0
        """
        from datetime import datetime

        node = self.get_node(node_id)
        if not node:
            return 0.0
        today = datetime.now().date().isoformat()
        if node.confidence_last_reset != today:
            node.confidence_daily_count = 0
            node.confidence_last_reset = today

        applied = delta
        if delta > 0:
            # 日累计 boost 不超过 daily_cap（留 1e-9 容差抵消浮点误差）
            remaining = max(0.0, daily_cap - node.confidence_daily_count - 1e-9)
            applied = min(delta, remaining)
            node.confidence_daily_count = min(
                daily_cap, node.confidence_daily_count + applied
            )
        node.confidence = min(0.99, max(0.01, node.confidence + applied))
        node.updated_at = datetime.now().isoformat()
        self.save_node(node)
        return node.confidence


# @link:block FnModulesMemoryCausalGraphGetMetricsPrometheus_0d305c = Structure
    def get_metrics_prometheus(self) -> str:
        """获取 Prometheus 格式的指标输出"""
        metrics = self.get_metrics()
        return "\n".join(
            f"{k} {v}" for k, v in metrics.items()
        )

# @link:block FnModulesMemoryCausalGraphMigrateSchema_71845c = Structure
    def _migrate_schema(self, conn):
        """增量迁移：为旧表添加新字段"""
        existing = {row[1] for row in conn.execute("PRAGMA table_info(edges)").fetchall()}
        if "edge_type" not in existing:
            conn.execute("ALTER TABLE edges ADD COLUMN edge_type TEXT DEFAULT 'causal'")
        if "created_at" not in existing:
            conn.execute("ALTER TABLE edges ADD COLUMN created_at TEXT DEFAULT ''")  # pragma: no cover — created_at 缺失时 _init_db 的 idx_edges_created_at 索引先失败，该分支不可达
        if "version" not in existing:
            conn.execute("ALTER TABLE edges ADD COLUMN version INTEGER DEFAULT 0")
        if "confidence_daily_count" not in existing:
            conn.execute("ALTER TABLE edges ADD COLUMN confidence_daily_count INTEGER DEFAULT 0")
        if "confidence_last_reset" not in existing:
            conn.execute("ALTER TABLE edges ADD COLUMN confidence_last_reset TEXT DEFAULT ''")
        
        # 迁移 nodes 表
        existing_nodes = {row[1] for row in conn.execute("PRAGMA table_info(nodes)").fetchall()}
        if "version" not in existing_nodes:
            conn.execute("ALTER TABLE nodes ADD COLUMN version INTEGER DEFAULT 0")
        if "updated_at" not in existing_nodes:
            conn.execute("ALTER TABLE nodes ADD COLUMN updated_at TEXT DEFAULT ''")
        # boost_confidence / save_node 依赖这两列；旧库（如 data/causal.db）缺列会导致
        # "table nodes has no column named confidence_daily_count"（memory_manage 实测触发）。
        if "confidence_daily_count" not in existing_nodes:
            conn.execute("ALTER TABLE nodes ADD COLUMN confidence_daily_count REAL DEFAULT 0")
        if "confidence_last_reset" not in existing_nodes:
            conn.execute("ALTER TABLE nodes ADD COLUMN confidence_last_reset TEXT DEFAULT ''")
        conn.commit()

    # ── DAG 环路检测 ──

# @link:block FnModulesMemoryCausalGraphHasCycle_9d2bd8 = Structure
    def _has_cycle(self, from_id: str, to_id: str) -> bool:
        """检查添加 from_id→to_id 边后是否形成环路（DFS）"""
        if from_id == to_id:
            return True  # 自环
        visited = set()
        stack = [to_id]
        while stack:
            node = stack.pop()
            if node == from_id:
                return True  # 发现环路
            if node in visited:
                continue
            visited.add(node)
            # 只沿 from_id 方向遍历（检查 to_id 是否能到达 from_id）
            rows = self._get_conn().execute(
                "SELECT to_id FROM edges WHERE from_id=?", (node,)
            ).fetchall()
            for r in rows:
                stack.append(r["to_id"])
        return False

    # ── Node CRUD ──

# @link:block FnModulesMemoryCausalGraphSaveNode_326ded = Structure
    def save_node(self, node: CausalNode) -> str:
        with self._write_lock:
            if not node.id:
                node.id = f"cn_{uuid.uuid4().hex[:12]}"
            conn = self._get_conn()
            conn.execute(
                """INSERT OR REPLACE INTO nodes
                   (id, label, node_type, description, keywords, importance, confidence, event_count,
                    confidence_daily_count, confidence_last_reset, updated_at, version)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (node.id, node.label, node.node_type, node.description,
                 json.dumps(node.keywords, ensure_ascii=False),
                 node.importance, node.confidence, node.event_count,
                 node.confidence_daily_count, node.confidence_last_reset,
                 node.updated_at, node.version),
            )
            conn.commit()
            return node.id

# @link:block FnModulesMemoryCausalGraphGetNode_b948ba = Structure
    def get_node(self, node_id: str) -> Optional[CausalNode]:
        row = self._get_conn().execute(
            "SELECT * FROM nodes WHERE id = ?", (node_id,)
        ).fetchone()
        return CausalNode.from_dict(dict(row)) if row else None

# @link:block FnModulesMemoryCausalGraphDeleteNode_f51b3d = Structure
    def delete_node(self, node_id: str) -> bool:
        with self._write_lock:
            conn = self._get_conn()
            conn.execute("DELETE FROM edges WHERE from_id=? OR to_id=?", (node_id, node_id))
            cur = conn.execute("DELETE FROM nodes WHERE id=?", (node_id,))
            conn.commit()
            return cur.rowcount > 0

# @link:block FnModulesMemoryCausalGraphFindNodesByLabel_f8723f = Structure
    def find_nodes_by_label(self, label: str) -> List[CausalNode]:
        rows = self._get_conn().execute(
            "SELECT * FROM nodes WHERE label LIKE ? ORDER BY importance DESC",
            (f"%{label}%",),
        ).fetchall()
        return [CausalNode.from_dict(dict(r)) for r in rows]

# @link:block FnModulesMemoryCausalGraphListNodes_e1c602 = Structure
    def list_nodes(self, limit: int = 100, offset: int = 0) -> List[CausalNode]:
        rows = self._get_conn().execute(
            "SELECT * FROM nodes ORDER BY importance DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return [CausalNode.from_dict(dict(r)) for r in rows]

# @link:block FnModulesMemoryCausalGraphAddNode_693ac4 = Structure
    def add_node(self, *, label: str, node_type: str = "cause", description: str = "",
                 keywords: Optional[List[str]] = None, importance: float = 0.5,
                 confidence: float = 0.5) -> str:
        """按字段新建因果节点（构建 CausalNode 后走 save_node）。供工具层调用。"""
        return self.save_node(CausalNode(
            label=label,
            node_type=node_type if node_type in NODE_TYPES else "cause",
            description=description,
            keywords=list(keywords or []),
            importance=importance,
            confidence=confidence,
        ))

# @link:block FnModulesMemoryCausalGraphEnsureNode_da2ea0 = Structure
    def ensure_node(self, *, label: str, node_type: str = "cause",
                    confidence: float = 0.5) -> str:
        """按标签复用已有节点，没有则新建（精确匹配优先，避免模糊匹配串节点）。"""
        label = (label or "").strip()
        for node in self.find_nodes_by_label(label):
            if node.label.strip() == label:
                return node.id
        return self.add_node(label=label, node_type=node_type, confidence=confidence,
                             keywords=[label])

# @link:block FnModulesMemoryCausalGraphAddEdge_46aaf0 = Structure
    def add_edge(self, *, from_id: str, to_id: str, relation: str = "causes",
                 edge_type: str = "causal", confidence: float = 0.5,
                 label: str = "") -> Optional[str]:
        """按字段新建因果边；形成环路时 save_edge 返回 None。供工具层调用。"""
        return self.save_edge(CausalEdge(
            from_id=from_id,
            to_id=to_id,
            relation=relation if relation in CAUSAL_RELATIONS else "causes",
            edge_type=edge_type if edge_type in ("causal", "correlation") else "causal",
            confidence=confidence,
            label=label,
        ))

    # ── Edge CRUD ──

    # @link:block GraphSaveEdge = Guard · Write
    def save_edge(self, edge: CausalEdge) -> Optional[str]:
        """保存因果边（DAG 校验：形成环路则拒绝写入）"""
        with self._write_lock:
            if not edge.id:
                edge.id = f"ce_{uuid.uuid4().hex[:12]}"

            # 自动填充创建时间
            if not edge.created_at:
                from datetime import datetime, timezone
                edge.created_at = datetime.now(timezone.utc).isoformat()

            # DAG 校验：新边不能形成环路
            if self._has_cycle(edge.from_id, edge.to_id):
                logger.debug(f"[因果图] 环路检测: {edge.from_id}→{edge.to_id} 会形成环，拒绝写入")
                return None

            conn = self._get_conn()
            conn.execute(
                """INSERT OR REPLACE INTO edges
                   (id, from_id, to_id, relation, edge_type, confidence, label, created_at,
                    version, confidence_daily_count, confidence_last_reset)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (edge.id, edge.from_id, edge.to_id, edge.relation,
                 edge.edge_type, edge.confidence, edge.label, edge.created_at,
                 edge.version, edge.confidence_daily_count, edge.confidence_last_reset),
            )
            conn.commit()
            return edge.id

# @link:block FnModulesMemoryCausalGraphGetEdge_ad97a8 = Structure
    def get_edge(self, edge_id: str) -> Optional[CausalEdge]:
        row = self._get_conn().execute(
            "SELECT * FROM edges WHERE id = ?", (edge_id,)
        ).fetchone()
        return CausalEdge.from_dict(dict(row)) if row else None

# @link:block FnModulesMemoryCausalGraphDeleteEdge_00ff9f = Structure
    def delete_edge(self, edge_id: str) -> bool:
        with self._write_lock:
            conn = self._get_conn()
            cur = conn.execute("DELETE FROM edges WHERE id=?", (edge_id,))
            conn.commit()
            return cur.rowcount > 0

    # ── 邻域扩散 ──

    # @link:block GraphNeighbors = Loop(Guard · Retrieve)
    def get_neighbors(
        self, node_id: str, hops: int = 1,
        relation_filter: Optional[str] = None,
        min_confidence: float = 0.0,
        *, excluded_node_ids: frozenset[str] = frozenset(),
    ) -> List[Tuple[CausalNode, CausalEdge, int]]:
        """获取指定节点的邻域节点

        Returns:
            [(node, edge_connecting_to_it, hop_distance), ...]
        """
        _start = time.time()
        conn = self._get_conn()
        if node_id in excluded_node_ids:
            return []
        visited: set = set(excluded_node_ids)
        results: List[Tuple[CausalNode, CausalEdge, int]] = []
        current: List[Tuple[str, int]] = [(node_id, 0)]
        visited.add(node_id)

        while current:
            nid, dist = current.pop(0)
            if dist >= hops:
                continue

            # 用不同的别名避免 n.id 歧义
            query = """
                SELECT e.id AS eid, e.from_id, e.to_id, e.relation, e.confidence AS e_conf, e.label AS e_label,
                       n.id AS nid, n.label, n.node_type, n.description, n.keywords,
                       n.importance, n.confidence AS n_conf, n.event_count
                FROM edges e JOIN nodes n ON n.id = e.from_id
                WHERE e.to_id = ? AND e.confidence >= ?
                UNION
                SELECT e.id AS eid, e.from_id, e.to_id, e.relation, e.confidence AS e_conf, e.label AS e_label,
                       n.id AS nid, n.label, n.node_type, n.description, n.keywords,
                       n.importance, n.confidence AS n_conf, n.event_count
                FROM edges e JOIN nodes n ON n.id = e.to_id
                WHERE e.from_id = ? AND e.confidence >= ?
            """
            params: tuple = (nid, min_confidence, nid, min_confidence)
            if relation_filter:
                query = query.replace("WHERE e", "WHERE e.relation = ? AND e")
                params = (relation_filter, nid, min_confidence, relation_filter, nid, min_confidence)

            rows = conn.execute(query, params).fetchall()
            for r in rows:
                neighbor_id = r["from_id"] if r["from_id"] != nid else r["to_id"]
                if neighbor_id in visited:
                    continue
                visited.add(neighbor_id)
                node = CausalNode.from_dict(dict(
                    zip(("id", "label", "node_type", "description", "keywords",
                         "importance", "confidence", "event_count"),
                        (r["nid"], r["label"], r["node_type"], r["description"],
                         r["keywords"], r["importance"], r["n_conf"], r["event_count"]))))
                edge = CausalEdge(
                    id=r["eid"], from_id=r["from_id"], to_id=r["to_id"],
                    relation=r["relation"], confidence=r["e_conf"], label=r["e_label"],
                )
                results.append((node, edge, dist + 1))
                current.append((neighbor_id, dist + 1))

        self.record_query_time(time.time() - _start)
        return results

# @link:block FnModulesMemoryCausalGraphGetPredecessors_162c5b = Structure
    def get_predecessors(
        self, node_id: str, min_confidence: float = 0.0, *, causal_only: bool = False,
    ) -> List[CausalNode]:
        """获取前驱因节点（溯源用）；causal_only=True 时排除 prevents 与纯共现 correlation 边。"""
        _start = time.time()
        extra = " AND e.relation != 'prevents' AND e.edge_type != 'correlation'" if causal_only else ""
        rows = self._get_conn().execute(
            f"""SELECT n.* FROM nodes n
                JOIN edges e ON e.from_id = n.id
                WHERE e.to_id = ? AND e.confidence >= ?{extra}
                ORDER BY e.confidence DESC""",
            (node_id, min_confidence),
        ).fetchall()
        self.record_query_time(time.time() - _start)
        return [CausalNode.from_dict(dict(r)) for r in rows]

# @link:block FnModulesMemoryCausalGraphGetSuccessors_7e007f = Structure
    def get_successors(
        self, node_id: str, min_confidence: float = 0.0, *, causal_only: bool = False,
    ) -> List[CausalNode]:
        """获取后继果节点（预测用）；causal_only=True 时排除 prevents 与纯共现 correlation 边。"""
        _start = time.time()
        extra = " AND e.relation != 'prevents' AND e.edge_type != 'correlation'" if causal_only else ""
        rows = self._get_conn().execute(
            f"""SELECT n.* FROM nodes n
                JOIN edges e ON e.to_id = n.id
                WHERE e.from_id = ? AND e.confidence >= ?{extra}
                ORDER BY e.confidence DESC""",
            (node_id, min_confidence),
        ).fetchall()
        self.record_query_time(time.time() - _start)
        return [CausalNode.from_dict(dict(r)) for r in rows]

# @link:block FnModulesMemoryCausalGraphFindAnchorNodes_21acc6 = Structure
    def find_anchor_nodes(
        self, query: str, top_k: int = 5, *, excluded_node_ids: frozenset[str] = frozenset(),
    ) -> List[Tuple[CausalNode, float]]:
        """根据关键词和语义相似度找到锚点节点（用于深度回忆入口定位）

        融合策略：
        - 关键词匹配得分（精确匹配）
        - 语义相似度得分（向量余弦相似度）
        - 加权融合：0.6 * 关键词 + 0.4 * 语义
        """
        keywords = self._extract_keywords(query)
        if not keywords:
            return []

        # ── 1. 关键词匹配（原有逻辑）──
        import re as _re
        split_keywords = set()
        for kw in keywords:
            split_keywords.add(kw)
            # 按常见虚词拆分
            parts = _re.split(r'[的怎么了为什么导致因为所以]', kw)
            for p in parts:
                p = p.strip()
                if len(p) >= 2:
                    split_keywords.add(p)
            # 对中文长词按 2-char 滑动窗口拆
            if _re.search(r'[\u4e00-\u9fff]', kw):
                for i in range(len(kw) - 1):
                    bigram = kw[i:i+2]
                    if _re.match(r'[\u4e00-\u9fff]{2}', bigram):
                        split_keywords.add(bigram)

        scored: Dict[str, Tuple[CausalNode, float]] = {}
        conn = self._get_conn()
        # 同一候选集约束关键词归一化和向量化，私有标签不能送给嵌入模型或占用 Top-K。
        candidate_sql = "SELECT * FROM nodes WHERE 1"
        params: tuple = ()
        if excluded_node_ids:
            candidate_sql += " AND id NOT IN (SELECT value FROM json_each(?))"
            params = (json.dumps(list(excluded_node_ids)),)
        for kw in split_keywords:
            rows = conn.execute(
                candidate_sql + " AND (label LIKE ? OR keywords LIKE ?)",
                (*params, f"%{kw}%", f"%{kw}%"),
            ).fetchall()
            for r in rows:
                node = CausalNode.from_dict(dict(r))
                if node.id not in scored:
                    scored[node.id] = (node, 0.0)
                scored[node.id] = (node, scored[node.id][1] + 1.0)

        # ── 2. 仅对可见节点批量向量化 ──
        semantic_scores: Dict[str, float] = {}
        candidates = [CausalNode.from_dict(dict(r)) for r in conn.execute(candidate_sql, params)]
        if candidates:
            node_texts = [f"{n.label} {' '.join(n.keywords)} {n.description}".strip() for n in candidates]
            try:
                from modules.memory.embedding import get_embedding_engine
                embedder = get_embedding_engine()
                query_vec = embedder.embed(query)
                node_vecs = embedder.embed_batch(node_texts)
            except Exception as exc:  # noqa: BLE001 - 可替换的嵌入引擎无统一异常基类
                # 可替换嵌入引擎的异常类型不固定。仅降级模型调用，不能绕过上面的 SQL 过滤。
                logger.warning("[因果图] 嵌入服务不可用，使用关键词匹配 (%s)", type(exc).__name__)
            else:
                if query_vec is not None and node_vecs is not None:
                    import numpy as np
                    query_arr = np.asarray(query_vec, dtype=np.float32)
                    for node, vec in zip(candidates, node_vecs):
                        if vec is None:
                            continue
                        node_arr = np.asarray(vec, dtype=np.float32)
                        if node_arr.shape != query_arr.shape or query_arr.ndim != 1:
                            continue
                        sim = float(np.dot(query_arr, node_arr))
                        if np.isfinite(sim):
                            semantic_scores[node.id] = sim
                            scored.setdefault(node.id, (node, 0.0))

        # ── 3. 加权融合 ──
        # 语义分用绝对值（不再除以 max 归一化）——归一化会让"矮子里拔将军"：
        # 无关查询也会把语义最近的节点抬到固定 0.4 分，导致噪声查询被误锚定。
        # 无关键词命中的节点必须过绝对语义门槛，否则不构成有效锚点。
        max_kw_score = max((s for _, s in scored.values()), default=1.0) or 1.0

        final_scores: Dict[str, Tuple[CausalNode, float]] = {}
        for node_id, (node, kw_score) in scored.items():
            # 归一化关键词分（相对）
            norm_kw = kw_score / max_kw_score
            # 绝对语义相似度（向量已 L2 归一化，点积即余弦）
            abs_sem = semantic_scores.get(node_id, 0.0)

            if kw_score > 0:
                # 有关键词命中：关键词主导 + 语义辅助
                final_score = 0.6 * norm_kw + 0.4 * max(0.0, abs_sem)
            else:
                # 纯语义候选：必须过绝对语义门槛，直接用绝对相似度打分
                if abs_sem < _MIN_ANCHOR_SEMANTIC_SIMILARITY:
                    continue
                final_score = abs_sem

            final_scores[node_id] = (node, final_score)

        # 按最终得分排序
        sorted_nodes = sorted(final_scores.values(), key=lambda x: x[1], reverse=True)
        return sorted_nodes[:top_k]

# @link:block FnModulesMemoryCausalGraphExtractKeywords_e13ad3 = Structure
    @staticmethod
    def _extract_keywords(text: str) -> List[str]:
        import re
        if not text:
            return []
        keywords: Set[str] = set()
        eng = re.findall(r'[a-zA-Z_][a-zA-Z0-9_]{2,}', text)
        keywords.update(w.lower() for w in eng)
        chn = re.findall(r'[\u4e00-\u9fff]{2,}', text)
        keywords.update(chn)
        return list(keywords)

    # ── 共现统计（自动发现因果关系）──

# @link:block FnModulesMemoryCausalGraphUpdateCooccurrence_9563a2 = Structure
    def update_cooccurrence(self, event_ids: List[str] = None, min_cooccur: int = 2, store=None):
        """从事件的 causal_node_ids 中统计共现，用 P(B|A)-P(B|¬A) 区分因果/相关

        Args:
            event_ids: 指定事件 ID 列表（增量更新）；None 则扫描全量
            min_cooccur: 最少共现次数才建边
            store: EventStore 实例（测试用）；None 则用全局单例
        """
        if store is None:
            from modules.memory.event_store import EventStore
            store = EventStore.get_instance()

        if event_ids:
            events = [store.get_event(eid) for eid in event_ids]
            events = [e for e in events if e]
        else:
            events = store.list_events(limit=1000)

        N = len(events)
        if N < 2:
            return 0

        # 统计每个节点出现次数 & 节点对共现次数
        node_counts: Dict[str, int] = {}  # node_id -> count
        pair_counts: Dict[Tuple[str, str], int] = {}  # (A, B) -> count (A 出现时 B 也出现)
        for ev in events:
            node_ids = [nid for nid in (ev.causal_node_ids or []) if nid]
            for nid in node_ids:
                node_counts[nid] = node_counts.get(nid, 0) + 1
            for i in range(len(node_ids)):
                for j in range(len(node_ids)):
                    if i != j:
                        key = (node_ids[i], node_ids[j])
                        pair_counts[key] = pair_counts.get(key, 0) + 1

        # 用 P(B|A) - P(B|¬A) 计算因果强度
        edges_created = 0
        edges_boosted = 0
        for (a_id, b_id), cooccur in pair_counts.items():
            if cooccur < min_cooccur:
                continue

            count_a = node_counts.get(a_id, 0)
            count_b = node_counts.get(b_id, 0)

            # P(B|A) = cooccur(A,B) / count(A)
            p_b_given_a = cooccur / max(count_a, 1)
            # P(B|¬A) = (count(B) - cooccur) / (N - count(A))
            p_b_given_not_a = max(0, count_b - cooccur) / max(N - count_a, 1)

            # 因果强度 = P(B|A) - P(B|¬A)，clamp 到 [0, 1]
            causal_strength = max(0.0, min(1.0, p_b_given_a - p_b_given_not_a))

            # 判断类型：strength > 0.1 → causal，否则 → correlation
            edge_type = "causal" if causal_strength > 0.1 else "correlation"

            # 检查边是否已存在
            existing = self._get_conn().execute(
                "SELECT * FROM edges WHERE from_id=? AND to_id=?",
                (a_id, b_id),
            ).fetchall()

            if existing:
                edge = CausalEdge.from_dict(dict(existing[0]))
                # 升级：correlation → causal（如果新计算是 causal）
                if edge_type == "causal" and edge.edge_type == "correlation":
                    edge.edge_type = "causal"
                boost = min(0.1, causal_strength * 0.1)
                edge.confidence = min(0.99, edge.confidence + boost)
                self.save_edge(edge)
                edges_boosted += 1
            else:
                confidence = min(0.9, 0.2 + causal_strength * 0.7)
                edge = CausalEdge(
                    from_id=a_id, to_id=b_id,
                    relation="causes", edge_type=edge_type,
                    confidence=confidence,
                )
                result = self.save_edge(edge)
                if result:
                    edges_created += 1

        # 更新监控指标
        self._metrics["query_count"] += 1
        self._metrics["edge_count"] = self._get_conn().execute("SELECT COUNT(*) FROM edges").fetchone()[0]

        logger.info(f"[因果图] 共现统计: {edges_created} 条新边, {edges_boosted} 条增强")
        return edges_created + edges_boosted

# @link:block FnModulesMemoryCausalGraphGetRelatedEvents_24be24 = Structure
    def get_related_events(self, node_id: str, limit: int = 20, store=None) -> list:
        """获取关联到指定节点的事件（反向查询）"""
        if store is None:
            from modules.memory.event_store import EventStore
            store = EventStore.get_instance()
        events = store.list_events(limit=500)
        return [e for e in events if node_id in (e.causal_node_ids or [])][:limit]

# @link:block FnModulesMemoryCausalGraphListAllEdges_b61896 = Structure
    def list_all_edges(self, node_ids: Optional[List[str]] = None, time_window: Optional[str] = None) -> List[CausalEdge]:
        """高效获取边列表（O(1) 索引查询，非 O(N²)）
        
        Args:
            node_ids: 可选，只返回涉及指定节点的边
            time_window: 可选，时间窗口（如"30d", "7d", "24h"）
        
        Returns:
            CausalEdge 列表
        """
        conn = self._get_conn()
        clauses: List[str] = []
        params: List[Any] = []

        if node_ids:
            placeholders = ",".join("?" for _ in node_ids)
            clauses.append(f"(from_id IN ({placeholders}) OR to_id IN ({placeholders}))")
            params.extend(node_ids)
            params.extend(node_ids)

        if time_window:
            import re
            from datetime import datetime, timedelta, timezone
            match = re.match(r'^(\d+)(d|h|m)$', str(time_window).strip())
            if match:
                val, unit = int(match.group(1)), match.group(2)
                seconds = val * (3600 * 24 if unit == 'd' else (3600 if unit == 'h' else 60))
                # 与 save_edge 的 ISO-8601 UTC 字符串格式保持一致（避免 'T' vs ' ' 字典序偏差）
                cutoff_iso = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
                clauses.append("created_at >= ?")
                params.append(cutoff_iso)

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT * FROM edges{where_sql} ORDER BY created_at DESC"
        rows = conn.execute(query, params).fetchall()
        return [CausalEdge.from_dict(dict(r)) for r in rows]

# @link:block FnModulesMemoryCausalGraphGetEdgeStats_b2f843 = Structure
    def get_edge_stats(self) -> Dict[str, Any]:
        """获取边统计信息（O(1) 聚合查询）"""
        conn = self._get_conn()
        row = conn.execute("""
            SELECT 
                COUNT(*) as total,
                COUNT(DISTINCT from_id) as from_nodes,
                COUNT(DISTINCT to_id) as to_nodes,
                AVG(confidence) as avg_confidence,
                MIN(created_at) as oldest,
                MAX(created_at) as newest
            FROM edges
        """).fetchone()
        
        return {
            "total_edges": row["total"],
            "from_nodes": row["from_nodes"],
            "to_nodes": row["to_nodes"],
            "avg_confidence": row["avg_confidence"] or 0.5,
            "oldest_edge": row["oldest"],
            "newest_edge": row["newest"],
        }

    # ── 清理 ──

# @link:block FnModulesMemoryCausalGraphClearAll_9ebff9 = Structure
    def clear_all(self):
        conn = self._get_conn()
        conn.execute("DELETE FROM edges")
        conn.execute("DELETE FROM nodes")
        conn.commit()

# @link:block FnModulesMemoryCausalGraphClose_8ae437 = Structure
    def close(self):
        if self._conn:
            self._conn.close()
            self._conn = None

# @link:block FnModulesMemoryCausalGraphDel_87c25e = Structure
    def __del__(self):
        # 解释器关闭/GC 期 builtins 可能已被清空（见 §37 教训），跳过并吞异常
        if sys.is_finalizing():
            return
        try:
            self.close()
        except (OSError, RuntimeError, AttributeError, ValueError) as _swallowed_err:
            logger.debug(f"[__del__] ignored Exception: {_swallowed_err}")
