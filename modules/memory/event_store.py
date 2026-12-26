"""
EventStore — 事件记忆的持久化存储

存储:
- SQLite: events 表 (fact/thought/lesson/keywords/importance/time)
- FAISS 索引: data/events_faiss.index (向量相似搜索)
- ID 映射: data/events_id_map.json (FAISS position → event_id)
"""
import json
import os
import sqlite3
import sys
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Collection, Dict, Iterator, List, Optional, Sequence, Tuple, cast

from config.settings import settings
from infra.memory_lifecycle import MEMORY_STATUSES, is_current, parse_valid_until
from modules.memory.event_journal import migrate_journal, related_events, scope_filter
from utils.faiss_lock import faiss_file_lock
from utils.logger import setup_logger

logger = setup_logger("event_store")

# 解释器关闭期 builtins 可能已被清空，open 查找会抛 NameError（__del__ 落盘链路上）
_open = open

# 生命周期必须在 SQL LIMIT / FAISS Top-K 之前过滤。空期限免去 Python 回调。
_NO_SESSION_OVERRIDE = """(e.version=0 OR e.scope!='owner' OR NOT EXISTS (
    SELECT 1 FROM events local WHERE local.owner_id=e.owner_id AND local.scope='session'
      AND local.session_id=? AND local.state_key=e.state_key AND local.version>0
      AND substr(local.event_type,1,instr(local.event_type,'.'))=substr(e.event_type,1,instr(e.event_type,'.'))
))"""
_ACTIVE = "live_status = 'active' AND (valid_until = '' OR memory_current(valid_until))"


def _parse_json_list(raw: Any) -> list:
    if isinstance(raw, list):
        return list(raw)
    try:
        parsed = json.loads(raw or "[]")
        return parsed if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError, ValueError):
        return []


@dataclass
class MemoryEvent:
    """记忆事件 — 检索的最小单位

    type: emotion|thought|fact|strategy — 决定衰减速率
    last_accessed: 上次被成功召回的 ISO 时间戳（仅统计，衰减使用事件时间）
    access_count: 被成功召回的次数（仅作有界强化）
    mention_count: 话题在对话中被提及的累计次数（用于 frequency）
    owner_id: 记忆所属模型 ID: "large_primary" / "large_coder" / "supervisor_xx" / "expert_xx" / "shared"
    """
    id: str = ""
    fact: str = ""          # 发生了什么
    thought: str = ""       # 思考/反思
    lesson: str = ""        # 学到了什么（可复用经验）
    keywords: List[str] = field(default_factory=list)  # 关键词
    importance: float = 0.5  # 重要性 0.0-1.0
    time: str = ""          # ISO 时间戳（创建时间）
    session_id: str = ""    # 关联会话
    embedding: Optional[List[float]] = None  # 向量（不持久化到 SQLite）

    # ── 遗忘曲线 & 有界强化 ──
    type: str = "fact"           # emotion | thought | fact | strategy
    last_accessed: str = ""      # ISO 时间戳，初始等于 time
    access_count: int = 0        # 兼容字段（随曝光递增，不直接无限加权）
    mention_count: int = 1       # 话题累计提及次数
    exposure_count: int = 0      # 被检索曝光次数（与任务成功解耦，防止自我强化）
    helpful_count: int = 0       # 经任务成功/反馈确认真实有帮助的次数
    unhelpful_count: int = 0     # 被反驳或任务失败的负反馈次数
    last_helpful_at: str = ""    # 最近一次确认有帮助的时间（用于刷新 recency）

    # ── 归属 & 四维身份 & 因果 & 去重冲突追溯 ──
    owner_id: str = "shared"                      # 记忆所属规范标识（{tier}::{instance_or_model_id}）
    role_id: str = ""                             # 稳定角色 ID（跨会话/换模型不变，如 code_writer）
    instance_id: str = ""                         # 持久化运行实例 ID（如 code_writer_001）
    model_name: str = ""                          # 产出该记忆时的底层模型名（换模型可追溯）
    task_id: str = ""                             # 关联任务 / 委托归属 ID
    causal_node_ids: List[str] = field(default_factory=list)  # 关联的因果节点 ID 列表
    fact_hash: str = ""                           # 归一化全文 SHA-256（O(1) 精确去重）
    conflict_with: List[str] = field(default_factory=list)    # 语义高相似但结论冲突的已有事件 ID
    source_refs: List[Dict[str, str]] = field(default_factory=list)  # 来源追溯（会话/任务/模型）
    status: str = "active"
    superseded_by: str = ""
    valid_until: str = ""
    source_message_id: str = ""
    event_time: str = ""  # 事实发生时间。time 仍为写入时间。
    scope: str = "owner"  # owner / session / task
    event_type: str = "fact.recorded"
    state_key: str = ""
    version: int = 0
    state_value: Any = None
    latest_event: Optional[Dict[str, Any]] = None  # 授权范围内的查询附注，不写回

# @link:block FnModulesMemoryEventStoreToDict_8886aa = Structure
    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("embedding", None)
        d.pop("latest_event", None)
        d["state_value"] = json.dumps(self.state_value, ensure_ascii=False)
        d["keywords"] = json.dumps(self.keywords, ensure_ascii=False)
        d["causal_node_ids"] = json.dumps(self.causal_node_ids, ensure_ascii=False)
        d["conflict_with"] = json.dumps(self.conflict_with, ensure_ascii=False)
        d["source_refs"] = json.dumps(self.source_refs, ensure_ascii=False)
        return d

# @link:block FnModulesMemoryEventStoreFromDict_21cb8d = Structure
    @classmethod
    def from_dict(cls, row: Dict[str, Any]) -> "MemoryEvent":
        return cls(
            id=row["id"],
            fact=row["fact"],
            thought=row.get("thought", ""),
            lesson=row.get("lesson", ""),
            keywords=_parse_json_list(row.get("keywords", "[]")),
            importance=row.get("importance", 0.5),
            time=row.get("time", ""),
            session_id=row.get("session_id", ""),
            type=row.get("type", "fact"),
            last_accessed=row.get("last_accessed", row.get("time", "")),
            access_count=row.get("access_count", 0),
            mention_count=row.get("mention_count", 1),
            exposure_count=row.get("exposure_count", row.get("access_count", 0)),
            helpful_count=row.get("helpful_count", 0),
            unhelpful_count=row.get("unhelpful_count", 0),
            last_helpful_at=row.get("last_helpful_at", ""),
            owner_id=row.get("owner_id", "shared"),
            role_id=str(row.get("role_id", "") or ""),
            instance_id=str(row.get("instance_id", "") or ""),
            model_name=str(row.get("model_name", "") or ""),
            task_id=str(row.get("task_id", "") or ""),
            causal_node_ids=_parse_json_list(row.get("causal_node_ids", "[]")),
            fact_hash=str(row.get("fact_hash", "") or ""),
            conflict_with=_parse_json_list(row.get("conflict_with", "[]")),
            source_refs=_parse_json_list(row.get("source_refs", "[]")) + _parse_json_list(row.get("mention_refs", "[]")),
            status=row.get("live_status", row.get("status", "active")),
            superseded_by=row.get("successor_id", row.get("superseded_by")) or "",
            source_message_id=row.get("source_message_id") or "",
            event_time=row.get("event_time") or row.get("time") or "",
            scope=row.get("scope") or "owner",
            event_type=row.get("event_type") or "fact.recorded",
            state_key=row.get("state_key") or "",
            version=int(row.get("version") or 0),
            state_value=json.loads(row.get("state_value") or "null"),
            valid_until=row.get("valid_until") or "",
        )


class EventStore:
    """事件存储器 — SQLite + FAISS 双引擎"""

    _instance: Optional["EventStore"] = None
    _lock = threading.Lock()

# @link:block FnModulesMemoryEventStoreInit_8ce5d4 = Structure
    def __init__(self, db_path: str = None, faiss_index_path: str = None, id_map_path: str = None):
        # 必须用可重入 RLock：add_embedding -> _load_faiss -> _rebuild_faiss_if_needed -> list_events 会重入
        self._write_lock = threading.RLock()
        self._pending_embeddings: List[str] = []  # 待向量化的事件 ID
        self._embedding_worker_started = False
        db_path = db_path or cast(str, getattr(settings, "MEMORY_DB_PATH", "data/memory.db"))
        faiss_index_path = faiss_index_path or cast(str, getattr(settings, "MEMORY_FAISS_INDEX", "data/events_faiss.index"))
        id_map_path = id_map_path or cast(str, getattr(settings, "MEMORY_ID_MAP", "data/events_id_map.json"))

        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        os.makedirs(os.path.dirname(faiss_index_path), exist_ok=True)

        self._db_path = db_path
        self._faiss_index_path = faiss_index_path
        self._id_map_path = id_map_path
        self._conn: Optional[sqlite3.Connection] = None
        self._faiss_index = None  # 延迟加载
        self._id_map: List[str] = []  # FAISS position → event_id
        self._id_to_pos: Dict[str, int] = {}  # event_id → FAISS position（O(1) 预过滤映射）
        self._exposure_timestamps: Dict[str, float] = {}  # 曝光冷却窗口（防单会话刷分）
        self._embedding_dim: Optional[int] = None  # 初始化时为 None，实际维度由 EmbeddingEngine 决定
        self.logger = logger

    # ------------------------------------------------------------------
    # 单例
    # ------------------------------------------------------------------

# @link:block FnModulesMemoryEventStoreGetInstance_571330 = Structure
    @classmethod
    def get_instance(cls, **kwargs) -> "EventStore":
        """端口优先取事件存储：接管 ``event_store`` 端口 = 换掉全部调用点。

        内置单例挪进 ``_builtin_instance``，bootstrap 给这条端口的 provider 指的也是
        它 —— 指回本函数就是 端口→本函数→端口 的一调用即递归，那种接线由
        scripts/seam_catalogue.py 在生成目录时判错。
        带参数的调用点在接管后不再传参：插件自己决定用什么构造，原来的参数只喂内置实现。
        """
        from infra.tool_manager.service_registry import get_capability

        factory = get_capability("event_store")
        if factory is not None:
            return factory()
        return cls._builtin_instance(**kwargs)

# @link:block FnModulesMemoryEventStoreBuiltinInstance_52b325 = Structure
    @classmethod
    def _builtin_instance(cls, **kwargs) -> "EventStore":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls(**kwargs)
        return cls._instance

    # ------------------------------------------------------------------
    # 数据库初始化
    # ------------------------------------------------------------------

# @link:block FnModulesMemoryEventStoreGetConn_6bf2ff = Structure
    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.create_function("memory_current", 1, is_current)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._init_db()
        else:
            # 确保 DB 文件存在（可能被外部删除后重建）
            if not os.path.exists(self._db_path):
                try:
                    self._conn.close()
                except (sqlite3.Error, OSError, ValueError, RuntimeError) as _swallowed_err:
                    logger.debug(f"[_get_conn] ignored Exception: {_swallowed_err}")
                self._conn = None
                return self._get_conn()
        return self._conn

# @link:block FnModulesMemoryEventStoreInitDb_7a97d3 = Structure
    def _init_db(self):
        conn = self._get_conn()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY,
                fact TEXT NOT NULL,
                thought TEXT DEFAULT '',
                lesson TEXT DEFAULT '',
                keywords TEXT DEFAULT '[]',
                importance REAL DEFAULT 0.5,
                time TEXT NOT NULL,
                session_id TEXT DEFAULT '',
                type TEXT DEFAULT 'fact',
                last_accessed TEXT DEFAULT '',
                access_count INTEGER DEFAULT 0,
                mention_count INTEGER DEFAULT 1,
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_time ON events(time)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_importance ON events(importance DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id)")
        conn.commit()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            self._migrate_schema(conn)
            migrate_journal(conn)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_type ON events(type)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_active ON events(status, owner_id, valid_until)")
        # 迁移后再建索引（确保字段已存在）
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_owner ON events(owner_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_owner_fact_hash ON events(owner_id, fact_hash)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_role_id ON events(role_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_instance_id ON events(instance_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_task_id ON events(task_id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS event_causal_nodes (
                event_id TEXT NOT NULL,
                node_id  TEXT NOT NULL,
                PRIMARY KEY (event_id, node_id)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ecn_node_id ON event_causal_nodes(node_id, event_id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS event_outcome_log (
                event_id    TEXT NOT NULL,
                task_id     TEXT NOT NULL,
                helpful     INTEGER NOT NULL,
                recorded_at TEXT NOT NULL,
                PRIMARY KEY (event_id, task_id)
            )
        """)
        conn.commit()
        self._backfill_causal_node_index(conn)
        self._backfill_fact_hashes(conn)

# @link:block FnModulesMemoryEventStoreMigrateSchema_1cb0c9 = Structure
    def _migrate_schema(self, conn: sqlite3.Connection):
        """增量迁移旧表，添加新字段"""
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()}
        for name, default in (("thought", ""), ("lesson", ""), ("keywords", "[]")):
            if name not in existing:
                conn.execute(f"ALTER TABLE events ADD COLUMN {name} TEXT DEFAULT '{default}'")
        if "status" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
        if "superseded_by" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN superseded_by TEXT NOT NULL DEFAULT ''")
        if "valid_until" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN valid_until TEXT NOT NULL DEFAULT ''")
        if "type" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN type TEXT DEFAULT 'fact'")
        if "last_accessed" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN last_accessed TEXT DEFAULT ''")
        if "access_count" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN access_count INTEGER DEFAULT 0")
        if "mention_count" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN mention_count INTEGER DEFAULT 1")
        if "causal_node_ids" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN causal_node_ids TEXT DEFAULT '[]'")
        if "owner_id" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN owner_id TEXT DEFAULT 'shared'")
        if "exposure_count" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN exposure_count INTEGER DEFAULT 0")
            conn.execute("UPDATE events SET exposure_count = COALESCE(access_count, 0) WHERE exposure_count = 0")
        if "helpful_count" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN helpful_count INTEGER DEFAULT 0")
        if "unhelpful_count" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN unhelpful_count INTEGER DEFAULT 0")
        if "last_helpful_at" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN last_helpful_at TEXT DEFAULT ''")
        if "fact_hash" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN fact_hash TEXT DEFAULT ''")
        if "conflict_with" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN conflict_with TEXT DEFAULT '[]'")
        if "source_refs" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN source_refs TEXT DEFAULT '[]'")
        if "role_id" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN role_id TEXT DEFAULT ''")
        if "instance_id" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN instance_id TEXT DEFAULT ''")
        if "model_name" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN model_name TEXT DEFAULT ''")
        if "task_id" not in existing:
            conn.execute("ALTER TABLE events ADD COLUMN task_id TEXT DEFAULT ''")

    @staticmethod
    def _backfill_fact_hashes(conn: sqlite3.Connection) -> None:
        """幂等回填旧事件缺失的全文归一化 fact_hash（消除 500 条扫描上限）。"""
        rows = conn.execute(
            "SELECT id, fact FROM events WHERE fact_hash IS NULL OR fact_hash = ''"
        ).fetchall()
        if not rows:
            return
        from modules.memory.dedup import compute_fact_hash

        updates = []
        for row in rows:
            fh = compute_fact_hash(str(row["fact"] or ""))
            if fh:
                updates.append((fh, str(row["id"])))
        if updates:
            conn.executemany("UPDATE events SET fact_hash = ? WHERE id = ?", updates)
            conn.commit()

    @staticmethod
    def _backfill_causal_node_index(conn: sqlite3.Connection) -> None:
        """幂等回填 event_causal_nodes 关联表（仅在关联表为空且旧数据有因果节点时执行）。"""
        cnt_row = conn.execute("SELECT COUNT(*) AS cnt FROM event_causal_nodes").fetchone()
        if cnt_row and cnt_row["cnt"] > 0:
            return
        rows = conn.execute(
            "SELECT id, causal_node_ids FROM events WHERE causal_node_ids IS NOT NULL AND causal_node_ids != '' AND causal_node_ids != '[]'"
        ).fetchall()
        if not rows:
            return
        pairs: List[Tuple[str, str]] = []
        for row in rows:
            try:
                node_ids = json.loads(row["causal_node_ids"] or "[]")
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            if not isinstance(node_ids, list):
                continue
            eid = str(row["id"])
            for nid in node_ids:
                nid_s = str(nid or "").strip()
                if nid_s:
                    pairs.append((eid, nid_s))
        if pairs:
            conn.executemany(
                "INSERT OR IGNORE INTO event_causal_nodes (event_id, node_id) VALUES (?, ?)",
                pairs,
            )
            conn.commit()

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    @contextmanager
    def connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        """共享同一把锁与连接。写事务在读取版本前就取得 SQLite 写锁。"""
        with self._write_lock:
            conn = self._get_conn()
            if write:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    yield conn
            else:
                yield conn

    @contextmanager
    def audit_change(self, event: MemoryEvent, *, index: bool = True) -> Iterator[sqlite3.Connection]:
        """业务变更和对应事件一同提交，只有已提交事件可以进入向量索引。"""
        with self.connection(write=True) as conn:
            yield conn
            self._write_event(conn, event)
        if index:
            with self._write_lock:
                self._index_event(event)

    # @link:block MemSave = Write
    def save_event(self, event: MemoryEvent) -> str:
        """保存事件到 SQLite，并自动向量化写入 FAISS"""
        if event.event_type != "fact.recorded" or event.version or event.state_key or event.state_value is not None:
            raise ValueError("结构化状态变更必须通过 StateStore 写入")
        with self.connection(write=True) as conn:
            old = self.get_event(event.id) if event.id else None
            if old:
                # 兼容旧调用者显式关闭事实。只追加失效关系，拒绝旧副本覆盖或重新激活。
                if old.version or old.status != "active" or event.status not in MEMORY_STATUSES:
                    raise ValueError("已有事件不可覆盖")
                before, after = old.to_dict(), event.to_dict()
                for key in ("causal_node_ids", "status", "superseded_by"):
                    before.pop(key)
                    after.pop(key)
                if before != after:
                    raise ValueError("已有事件不可覆盖")
                if event.status == "active":
                    if event.superseded_by != old.superseded_by:
                        raise ValueError("不可改写替代关系")
                    self._link_nodes(conn, old.id, old.causal_node_ids, event.causal_node_ids)
                    return old.id
                conn.execute("INSERT INTO event_retirements VALUES (?,?,?)",
                             (old.id, event.status, event.superseded_by))
                return old.id
            self._write_event(conn, event)
        with self._write_lock:
            return self._index_event(event)

# @link:block FnModulesMemoryEventStoreAddEvent_087336 = Structure
    def add_event(self, *, fact: str, thought: str = "", lesson: str = "",
                  keywords: Optional[List[str]] = None, importance: float = 0.5,
                  type: str = "fact", owner_id: str = "shared", session_id: str = "",
                  causal_node_ids: Optional[List[str]] = None,
                  role_id: str = "", instance_id: str = "",
                  model_name: str = "", task_id: str = "", valid_until: str = "",
                  status: str = "active", superseded_by: str = "",
                  source_message_id: str = "", event_time: str = "", scope: str = "owner",
                  source_refs: Optional[List[Dict[str, str]]] = None) -> str:
        """新增一条记忆事件（构建 MemoryEvent 后走 save_event，含自动向量化与四维身份归属）。

        供工具层调用：工具不需要 import MemoryEvent，只传字段即可。
        """
        event = MemoryEvent(
            fact=fact,
            thought=thought,
            lesson=lesson,
            keywords=list(keywords or []),
            importance=importance,
            type=type,
            owner_id=owner_id or "shared",
            role_id=str(role_id or "").strip(),
            instance_id=str(instance_id or "").strip(),
            model_name=str(model_name or "").strip(),
            task_id=str(task_id or "").strip(),
            session_id=session_id or "",
            causal_node_ids=list(causal_node_ids or []),
            status=status, superseded_by=superseded_by, valid_until=valid_until,
            source_message_id=source_message_id, event_time=event_time, scope=scope,
            source_refs=list(source_refs or []),
        )
        if source_refs is None:
            from modules.memory.dedup import build_source_ref
            ref = build_source_ref(event)
            if ref:
                event.source_refs.append(ref)
        return self.save_event(event)

    @staticmethod
    def _source_message_from_refs(event: MemoryEvent) -> str:
        sources = {str(ref["message_id"]) for ref in event.source_refs or []
                   if isinstance(ref, dict) and ref.get("message_id")}
        return next(iter(sources)) if len(sources) == 1 else ""

    # @link:block MemSaveInner
    @staticmethod
    def _write_event(conn: sqlite3.Connection, event: MemoryEvent) -> None:
        """只写 SQLite，事务归调用者管理。"""
        # @link:block MemSaveInner_Guard = Guard
        if event.status not in MEMORY_STATUSES:
            raise ValueError("未知的记忆事件状态")
        if event.scope not in ("owner", "session", "task") or (
            event.scope == "session" and not event.session_id.strip()
        ) or (event.scope == "task" and not event.task_id.strip()):
            raise ValueError("事件作用域或对应 ID 无效")
        if event.event_time:
            parse_valid_until(event.event_time)
        # @link:block MemSaveInner_Retrieve = Retrieve
        if not event.source_message_id:
            event.source_message_id = EventStore._source_message_from_refs(event)
        if not event.id:
            event.id = uuid.uuid4().hex[:12]
        if not event.time:
            now = datetime.now(timezone.utc)
            event.time = now.isoformat()
        event.event_time = event.event_time or event.time
        if not event.last_accessed:
            event.last_accessed = event.time
        if not event.fact_hash and event.fact:
            from modules.memory.dedup import compute_fact_hash
            event.fact_hash = compute_fact_hash(event.fact)

        # @link:block MemSaveInner_Write = Write
        EventStore._insert_event(conn, event)

    @staticmethod
    def _insert_event(conn: sqlite3.Connection, event: MemoryEvent) -> None:
        conn.execute(
            """INSERT INTO events
               (id, fact, thought, lesson, keywords, importance, time, session_id,
                type, last_accessed, access_count, mention_count,
                exposure_count, helpful_count, unhelpful_count, last_helpful_at,
                owner_id, role_id, instance_id, model_name, task_id,
                causal_node_ids, fact_hash, conflict_with, source_refs, status, superseded_by, valid_until,
                source_message_id, event_time, scope, event_type, state_key, version, state_value)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event.id,
                event.fact,
                event.thought,
                event.lesson,
                json.dumps(event.keywords, ensure_ascii=False),
                event.importance,
                event.time,
                event.session_id,
                event.type,
                event.last_accessed,
                event.access_count,
                event.mention_count,
                max(int(event.exposure_count or 0), int(event.access_count or 0)),
                max(int(event.helpful_count or 0), 0),
                max(int(event.unhelpful_count or 0), 0),
                event.last_helpful_at or "",
                event.owner_id,
                event.role_id or "",
                event.instance_id or "",
                event.model_name or "",
                event.task_id or "",
                json.dumps(event.causal_node_ids, ensure_ascii=False),
                event.fact_hash or "",
                json.dumps(event.conflict_with or [], ensure_ascii=False),
                json.dumps(event.source_refs or [], ensure_ascii=False),
                event.status,
                event.superseded_by or "",
                event.valid_until or "",
                event.source_message_id, event.event_time, event.scope, event.event_type,
                event.state_key, event.version, json.dumps(event.state_value, ensure_ascii=False, allow_nan=False),
            ),
        )
        conn.executemany("INSERT OR IGNORE INTO event_conflicts VALUES (?,?)",
                         [(event.id, other) for other in event.conflict_with if other and other != event.id])
        if event.causal_node_ids:
            conn.executemany(
                "INSERT OR IGNORE INTO event_causal_nodes (event_id, node_id) VALUES (?, ?)",
                [(event.id, str(nid).strip()) for nid in event.causal_node_ids if str(nid or "").strip()],
            )

    def _index_event(self, event: MemoryEvent) -> str:
        # @link:block MemIndex_Embed = Retrieve
        # 自动向量化 — 确保每个事件都有 FAISS 向量
        if event.embedding is None:
            try:
                from modules.memory.embedding import get_embedding_engine
                eng = get_embedding_engine()
                # 模型已加载时直接向量化；未加载时跳过（由 EventReducer 或后台线程处理）
                if eng._loaded:
                    text = f"{event.fact} {event.thought} {event.lesson} {' '.join(event.keywords)}".strip()
                    if text:
                        vec = eng.embed(text)
                        if vec:
                            self._add_embedding_inner(event.id, vec)
                            event.embedding = vec
                            return event.id
                elif not eng._attempted:
                    # 模型从未尝试加载：加入待处理队列
                    self._pending_embeddings.append(event.id)
                    self._start_embedding_worker()
            except Exception as e:
                self.logger.debug(f"[EventStore] 自动向量化失败 (非致命): {e}")

        self.logger.debug(f"[EventStore] 保存事件 {event.id} (type={event.type}, imp={event.importance})")
        return event.id

# @link:block FnModulesMemoryEventStoreStartEmbeddingWorker_460329 = Structure
    def _start_embedding_worker(self):
        """启动后台向量化线程（处理待向量化的事件）"""
        if not getattr(settings, "EMBEDDING_BACKGROUND_WORKER", True):
            # 测试/受限环境关闭后台 worker：避免与主线程并发加载 embedding 模型
            # 触发 macOS libomp/段错误竞态（见 docs/ERRORS_AND_FIXES.md §27）
            return
        if self._embedding_worker_started or not self._pending_embeddings:
            return
        self._embedding_worker_started = True

# @link:block FnModulesMemoryEventStoreWorker_7bd2eb = Structure
        def _worker():
            try:
                import time
                time.sleep(2)  # 等待模型可能加载完成
                from modules.memory.embedding import get_embedding_engine
                eng = get_embedding_engine()
                if not (eng._loaded or eng._attempted):
                    self._embedding_worker_started = False
                    return

                pending = list(self._pending_embeddings)
                self._pending_embeddings.clear()
                for eid in pending:
                    try:
                        ev = self.get_event(eid)
                        if ev and ev.embedding is None:
                            text = f"{ev.fact} {ev.thought} {ev.lesson} {' '.join(ev.keywords)}".strip()
                            if text:
                                vec = eng.embed(text)
                                if vec:
                                    self.add_embedding(eid, vec)
                    except Exception as e:
                        # 整批 clear 后单条失败会让剩余事件永久缺向量；失败的重回队列
                        self.logger.warning(f"[EventStore] 后台向量化事件 {eid} 失败，稍后重试: {e}", exc_info=True)
                        self._pending_embeddings.append(eid)
            except Exception as e:
                self.logger.warning(f"[EventStore] 后台向量化失败: {e}", exc_info=True)
            finally:
                self._embedding_worker_started = False

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

# @link:block FnModulesMemoryEventStoreTouchEvent_cfdc3c = Structure
    def touch_event(self, event_id: str) -> bool:
        """兼容旧入口：更新 last_accessed 并递增 access_count / exposure_count。"""
        with self._write_lock:
            conn = self._get_conn()
            now = datetime.now(timezone.utc).isoformat()
            cur = conn.execute(
                "UPDATE events SET last_accessed = ?, access_count = access_count + 1, "
                "exposure_count = exposure_count + 1 WHERE id = ?",
                (now, event_id),
            )
            conn.commit()
            if cur.rowcount:
                self.logger.debug(f"[EventStore] touch {event_id} at {now}")
            return cur.rowcount > 0

    def record_exposure(self, event_id: str, *, cooldown_seconds: float = 0.0) -> bool:
        """记录检索曝光（不重置 last_accessed / last_helpful_at，抑制热门记忆自我强化）。"""
        import time as _time

        eid = str(event_id or "").strip()
        if not eid:
            return False
        with self._write_lock:
            if cooldown_seconds > 0:
                now_mono = _time.monotonic()
                last_ts = self._exposure_timestamps.get(eid)
                if last_ts is not None and (now_mono - last_ts) < cooldown_seconds:
                    return False
                if len(self._exposure_timestamps) >= 4096:
                    self._exposure_timestamps.clear()
                self._exposure_timestamps[eid] = now_mono
            conn = self._get_conn()
            cur = conn.execute(
                "UPDATE events SET exposure_count = exposure_count + 1, "
                "access_count = access_count + 1 WHERE id = ?",
                (eid,),
            )
            conn.commit()
            return cur.rowcount > 0

    def record_outcome(
        self,
        event_ids: Sequence[str],
        *,
        helpful: bool,
        task_id: str = "",
    ) -> int:
        """记录任务级反馈（区分真实有帮助与被动曝光；带 task_id 幂等去重）。"""
        unique_ids = list(dict.fromkeys(str(eid).strip() for eid in (event_ids or []) if str(eid).strip()))
        if not unique_ids:
            return 0
        tid = str(task_id or "").strip()
        now_iso = datetime.now(timezone.utc).isoformat()
        updated = 0
        with self._write_lock:
            conn = self._get_conn()
            for eid in unique_ids:
                if tid:
                    ins = conn.execute(
                        "INSERT OR IGNORE INTO event_outcome_log (event_id, task_id, helpful, recorded_at) "
                        "VALUES (?, ?, ?, ?)",
                        (eid, tid, 1 if helpful else 0, now_iso),
                    )
                    if ins.rowcount == 0:
                        continue
                if helpful:
                    cur = conn.execute(
                        "UPDATE events SET helpful_count = helpful_count + 1, "
                        "last_helpful_at = ? WHERE id = ?",
                        (now_iso, eid),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE events SET unhelpful_count = unhelpful_count + 1 WHERE id = ?",
                        (eid,),
                    )
                if cur.rowcount:
                    updated += 1
            conn.commit()
        return updated

# @link:block FnModulesMemoryEventStoreIncrementMention_233487 = Structure
    def increment_mention(
        self,
        event_id: str,
        *,
        source_ref: Optional[Dict[str, str]] = None,
        source_refs: Optional[List[Dict[str, str]]] = None,
    ) -> bool:
        """一次提炼至多强化一次。多消息共同支持时逐条登记来源，整批重投不再强化。"""
        with self.connection(write=True) as conn:
            row = conn.execute(
                f"SELECT source_message_id,source_refs FROM memory_events WHERE id=? AND {_ACTIVE}", (event_id,),
            ).fetchone()
            if not row:
                return False
            original = {ref.get("message_id") for ref in _parse_json_list(row["source_refs"])
                        if isinstance(ref, dict)}
            original.add(row["source_message_id"])
            refs = source_refs or ([source_ref] if source_ref else [])
            inserted = False
            for ref in refs:
                cleaned = {str(k): str(v) for k, v in ref.items() if str(v or "").strip()}
                if not cleaned:
                    continue
                message_id = cleaned.get("message_id")
                if message_id and message_id in original:
                    continue
                encoded = json.dumps(cleaned, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                key = "message:" + message_id if message_id else "reference:" + encoded
                added = conn.execute(
                    """INSERT INTO event_mentions(event_id,source_key,source_ref)
                       VALUES (?,?,?) ON CONFLICT(event_id,source_key) DO NOTHING""",
                    (event_id, key, encoded),
                )
                inserted |= added.rowcount == 1
            if refs and not inserted:
                return True
            conn.execute("UPDATE events SET mention_count=mention_count+1 WHERE id=?", (event_id,))
            return True

    def find_by_fact_hash(self, owner_id: str, fact_hash: str) -> Optional[MemoryEvent]:
        """按 (owner_id, fact_hash) O(1) 索引精确查询已有事件（全库范围，无 500 条限制）。"""
        oid = str(owner_id or "").strip()
        fh = str(fact_hash or "").strip()
        if not oid or not fh:
            return None
        with self._write_lock:
            conn = self._get_conn()
            row = conn.execute(
                f"SELECT * FROM memory_events WHERE owner_id = ? AND scope='owner' AND version=0 AND fact_hash = ? AND {_ACTIVE} ORDER BY time DESC LIMIT 1",
                (oid, fh),
            ).fetchone()
            return MemoryEvent.from_dict(dict(row)) if row is not None else None

    def list_events_by_identity(
        self,
        *,
        role_id: str = "",
        instance_id: str = "",
        task_id: str = "",
        model_name: str = "",
        owner_ids: Optional[Sequence[str]] = None,
        limit: int = 50,
    ) -> List[MemoryEvent]:
        """按四维身份（role_id / instance_id / model_name / task_id）与授权 owner 集合检索记忆。"""
        conds: List[str] = []
        args: List[Any] = []
        if owner_ids is not None:
            cleaned = [str(o).strip() for o in owner_ids if str(o).strip()]
            if not cleaned:
                return []
            ph = ",".join("?" for _ in cleaned)
            conds.append(f"owner_id IN ({ph})")
            args.extend(cleaned)
        for col, val in (
            ("role_id", role_id),
            ("instance_id", instance_id),
            ("task_id", task_id),
            ("model_name", model_name),
        ):
            v = str(val or "").strip()
            if v:
                conds.append(f"{col} = ?")
                args.append(v)
        sql = "SELECT * FROM memory_events"
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY time DESC LIMIT ?"
        args.append(max(1, int(limit)))
        with self._write_lock:
            conn = self._get_conn()
            rows = conn.execute(sql, args).fetchall()
            return [MemoryEvent.from_dict(dict(r)) for r in rows]

# @link:block FnModulesMemoryEventStoreGetEvent_b2bab7 = Structure
    def get_event(self, event_id: str) -> Optional[MemoryEvent]:
        with self._write_lock:
            conn = self._get_conn()
            row = conn.execute("SELECT * FROM memory_events WHERE id = ?", (event_id,)).fetchone()
            if row is None:
                return None
            return MemoryEvent.from_dict(dict(row))

    def correct_fact(self, event_id: str, *, fact: str | None = None, keywords: list[str] | None = None,
                     importance: float | None = None, event_type: str | None = None) -> str:
        """更正普通事实。检查当前版本、追加原始事件、记录替代关系在同一事务中完成。"""
        from infra.memory_lifecycle import effective_status

        with self.connection(write=True) as conn:
            original = self.get_event(event_id)
            if not original:
                raise KeyError(event_id)
            if original.version or effective_status(original) != "active":
                raise ValueError("只能更正当前有效的普通事实，结构化状态须按键写入新版本")
            replacement = MemoryEvent(
                fact=fact if fact is not None else original.fact,
                keywords=keywords if keywords is not None else original.keywords,
                importance=importance if importance is not None else original.importance,
                type=event_type if event_type is not None else original.type,
                thought=original.thought, lesson=original.lesson, role_id=original.role_id,
                instance_id=original.instance_id, owner_id=original.owner_id, session_id=original.session_id,
                task_id=original.task_id, scope=original.scope, valid_until=original.valid_until,
                causal_node_ids=original.causal_node_ids, event_time=original.event_time,
                source_refs=[*original.source_refs, {"event_id": event_id, "source": "management.correction"}],
                source_message_id=original.source_message_id, conflict_with=[event_id],
            )
            self._write_event(conn, replacement)
            conn.execute("INSERT INTO event_retirements VALUES (?,'superseded',?)", (event_id, replacement.id))
        with self._write_lock:
            return self._index_event(replacement)

# @link:block FnModulesMemoryEventStoreDeleteEvent_fb5899 = Structure
    def delete_event(self, event_id: str) -> bool:
        with self._write_lock:
            conn = self._get_conn()
            # 逻辑删除普通事件，不能靠删除新版本使旧授权复活。
            cur = conn.execute("INSERT OR IGNORE INTO event_removals SELECT id FROM memory_events "
                               "WHERE id=? AND version=0", (event_id,))
            conn.commit()
            deleted = cur.rowcount > 0
            if deleted:
                try:
                    self.remove_embedding(event_id)
                except (sqlite3.Error, OSError, RuntimeError) as e:
                    logger.warning(f"[EventStore] 删除事件 {event_id} 的 FAISS 向量失败: {e}")
            return deleted

# @link:block FnModulesMemoryEventStoreListEvents_34ffe9 = Structure
    def list_events(self, limit: int = 50, offset: int = 0) -> List[MemoryEvent]:
        with self._write_lock:
            conn = self._get_conn()
            rows = conn.execute(
                "SELECT * FROM memory_events ORDER BY time DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            return [MemoryEvent.from_dict(dict(r)) for r in rows]

# @link:block FnModulesMemoryEventStoreCountEvents_af6831 = Structure
    def count_events(self) -> int:
        with self._write_lock:
            conn = self._get_conn()
            row = conn.execute("SELECT COUNT(*) as cnt FROM memory_events").fetchone()
            return row["cnt"] if row else 0

# @link:block FnModulesMemoryEventStoreSearchByTime_038518 = Structure
    def search_by_time(self, start_time: str = "", end_time: str = "", limit: int = 50) -> List[MemoryEvent]:
        """按时间范围检索事件（ISO 时间字符串，闭区间）。

        - start_time 为空：不限开始
        - end_time 为空：不限结束
        - 支持 "2026-07-01"（日期）或完整 ISO "2026-07-01T10:00:00+00:00"
        - 结果按时间倒序（最新在前）
        """
        with self._write_lock:
            conn = self._get_conn()
            conds: List[str] = []
            args: List[Any] = []
            if start_time:
                conds.append("time >= ?")
                args.append(start_time)
            if end_time:
                conds.append("time <= ?")
                args.append(end_time)
            sql = "SELECT * FROM memory_events"
            if conds:
                sql += " WHERE " + " AND ".join(conds)
            sql += " ORDER BY time DESC LIMIT ?"
            args.append(limit)
            rows = conn.execute(sql, args).fetchall()
            return [MemoryEvent.from_dict(dict(r)) for r in rows]

    def events_are_active(self, event_ids: Sequence[str], *, session_id: str = "", task_id: str = "") -> bool:
        """缓存只保存结果副本，复用前按 ID 一次检查数据库中的实际状态。"""
        ids = tuple(set(event_ids))
        if not ids:
            return True
        placeholders = ",".join("?" for _ in ids)
        visible, args = scope_filter(session_id, task_id)
        if session_id:
            visible += " AND " + _NO_SESSION_OVERRIDE
            args.append(session_id)
        with self.connection() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) FROM memory_events e WHERE id IN ({placeholders}) AND {_ACTIVE} AND {visible}",
                (*ids, *args),
            ).fetchone()
            return row[0] == len(ids)

    def unlink_causal_nodes(self, removed: Collection[str]) -> int:
        """只修改关联索引，不重写事件的事实、归属或有效性。"""
        if not removed:
            return 0
        removed_set = set(removed)
        with self.connection(write=True) as conn:
            rows = conn.execute(
                """SELECT id,causal_node_ids FROM events WHERE id IN
                   (SELECT event_id FROM event_causal_nodes WHERE node_id IN (SELECT value FROM json_each(?)))""",
                (json.dumps(list(removed_set)),),
            ).fetchall()
            for event_id, raw_ids in rows:
                ids = [nid for nid in json.loads(raw_ids or "[]") if nid not in removed_set]
                conn.execute("UPDATE events SET causal_node_ids=? WHERE id=?", (json.dumps(ids), event_id))
            conn.executemany("DELETE FROM event_causal_nodes WHERE node_id=?", [(nid,) for nid in removed_set])
            return len(rows)

    def link_causal_nodes(self, event_id: str, node_ids: Collection[str]) -> bool:
        """只更新关联列，防止过时的检索结果整行写回并复活已关闭的事件。"""
        with self.connection(write=True) as conn:
            row = conn.execute(
                f"SELECT causal_node_ids FROM memory_events WHERE id=? AND {_ACTIVE}", (event_id,),
            ).fetchone()
            if not row:
                return False
            self._link_nodes(conn, event_id, json.loads(row[0] or "[]"), node_ids)
            return True

    @staticmethod
    def _link_nodes(conn: sqlite3.Connection, event_id: str, previous: Collection[str], nodes: Collection[str]):
        merged = sorted(set(previous).union(nodes))
        conn.execute("UPDATE events SET causal_node_ids=? WHERE id=?", (json.dumps(merged), event_id))
        conn.executemany(
            "INSERT OR IGNORE INTO event_causal_nodes(event_id, node_id) VALUES (?, ?)",
            [(event_id, node_id) for node_id in merged],
        )

    def annotate_latest(self, event: MemoryEvent, *, session_id: str = "", task_id: str = "") -> None:
        """为命中的历史证据补充同键最新版本或冲突项。无需最新事件已完成向量化。"""
        from infra.memory_lifecycle import effective_status
        with self.connection() as conn:
            if event.version:
                namespace = event.event_type.partition(".")[0]
                row = conn.execute("""
                    SELECT * FROM memory_events WHERE owner_id=? AND version>0 AND state_key=?
                      AND substr(event_type,1,instr(event_type,'.')-1)=?
                      AND (scope='owner' OR (scope='session' AND session_id=?))
                    ORDER BY scope='session' DESC, version DESC LIMIT 1
                """, (event.owner_id, event.state_key, namespace, session_id)).fetchone()
                if not row:
                    return
                latest = MemoryEvent.from_dict(dict(row))
            else:
                if not event.conflict_with and not event.superseded_by and not conn.execute(
                    "SELECT 1 FROM event_conflicts WHERE other_id=? LIMIT 1", (event.id,)
                ).fetchone():
                    return
                rows = related_events(conn, event.id, event.owner_id, session_id, task_id)
                related = {row["id"]: MemoryEvent.from_dict(dict(row)) for row in rows}
                event.conflict_with = [eid for eid in event.conflict_with if eid in related]
                if event.superseded_by not in related:
                    event.superseded_by = ""
                if not related:
                    return
                def order(item: MemoryEvent):
                    try:
                        return parse_valid_until(item.event_time), item.time, item.id
                    except (ValueError, TypeError):
                        return datetime.min.replace(tzinfo=timezone.utc), item.time, item.id
                latest = max(related.values(), key=order)
                # 显式后继优先于事件时间，永不因循环关系无限追溯。
                seen = set()
                while latest.superseded_by in related and latest.id not in seen:
                    seen.add(latest.id)
                    latest = related[latest.superseded_by]
            if latest.id != event.id:
                event.latest_event = {
                    "event_id": latest.id, "event_time": latest.event_time, "event_type": latest.event_type,
                    "scope": latest.scope, "source_message_id": latest.source_message_id,
                    "owner_id": latest.owner_id, "session_id": latest.session_id, "task_id": latest.task_id,
                    "version": latest.version, "status": effective_status(latest),
                    "valid_until": latest.valid_until, "fact": latest.fact,
                }

    def list_event_ids_filtered(
        self,
        *,
        owner_ids: Optional[Sequence[str]] = None,
        types: Optional[Sequence[str]] = None,
        min_importance: float = 0.0,
        include_inactive: bool = False,
        session_id: str = "",
        task_id: str = "",
    ) -> List[str]:
        """在 SQLite 侧按授权 owner 集合、类型与重要性预过滤，返回授权事件 ID 列表。"""
        visible, args = self._event_filters(
            owner_ids, types, min_importance, include_inactive, session_id, task_id,
        )
        with self.connection() as conn:
            return [str(r["id"]) for r in conn.execute(f"SELECT id FROM memory_events e WHERE {visible}", args)]

    def excluded_causal_node_ids(
        self, *, owner_ids: Optional[Sequence[str]] = None, types: Optional[Sequence[str]] = None,
        min_importance: float = 0.0, include_inactive: bool = False, session_id: str = "", task_id: str = "",
    ) -> frozenset[str]:
        """无事件挂链的公共概念仍可用。挂过事件的节点至少需要一条当前可见的证据。"""
        visible, args = self._event_filters(
            owner_ids, types, min_importance, include_inactive, session_id, task_id,
        )
        with self.connection() as conn:
            rows = conn.execute(
                f"""SELECT node_id FROM event_causal_nodes
                    EXCEPT SELECT node_id FROM event_causal_nodes WHERE event_id IN
                      (SELECT id FROM memory_events e WHERE {visible})""",
                args,
            )
            return frozenset(row[0] for row in rows)

    @staticmethod
    def _event_filters(
        owner_ids: Optional[Sequence[str]], types: Optional[Sequence[str]], min_importance: float,
        include_inactive: bool, session_id: str, task_id: str,
    ) -> Tuple[str, List[Any]]:
        """向量和因果检索共用同一组授权及有效性条件。"""
        conds: List[str] = []
        args: List[Any] = []
        if owner_ids is not None:
            cleaned_owners = [str(o).strip() for o in owner_ids if str(o).strip()]
            if not cleaned_owners:
                return "0", []
            ph = ",".join("?" for _ in cleaned_owners)
            conds.append(f"owner_id IN ({ph})")
            args.extend(cleaned_owners)
        if types:
            cleaned_types = [str(t).strip().lower() for t in types if str(t).strip()]
            if cleaned_types:
                ph = ",".join("?" for _ in cleaned_types)
                conds.append(f"LOWER(type) IN ({ph})")
                args.extend(cleaned_types)
        if min_importance > 0:
            conds.append("importance >= ?")
            args.append(float(min_importance))
        visible, identifiers = scope_filter(session_id, task_id)
        conds.append(visible)
        args.extend(identifiers)
        if not include_inactive:
            conds.append(_ACTIVE)
            if session_id:
                conds.append(_NO_SESSION_OVERRIDE)
                args.append(session_id)
        return " AND ".join(conds), args

    def list_events_by_causal_nodes(
        self,
        node_ids: Sequence[str],
        *,
        owner_ids: Optional[Sequence[str]] = None,
        types: Optional[Sequence[str]] = None,
        min_importance: float = 0.0,
        limit: int = 200,
        include_inactive: bool = False,
        session_id: str = "",
        task_id: str = "",
    ) -> List[MemoryEvent]:
        """按因果节点 ID 关联表索引检索授权事件（无 500 条全局事件截断限制）。"""
        cleaned_nodes = [str(n).strip() for n in node_ids if str(n).strip()]
        if not cleaned_nodes:
            return []
        visible, args = self._event_filters(
            owner_ids, types, min_importance, include_inactive, session_id, task_id,
        )
        sql = f"""SELECT e.* FROM memory_events e WHERE e.id IN (
                    SELECT event_id FROM event_causal_nodes
                    WHERE node_id IN (SELECT value FROM json_each(?))
                  ) AND {visible}
                  ORDER BY e.importance DESC, e.time DESC, e.id LIMIT ?"""
        with self.connection() as conn:
            rows = conn.execute(sql, (json.dumps(cleaned_nodes), *args, max(1, int(limit))))
            return [MemoryEvent.from_dict(dict(r)) for r in rows]

    # ------------------------------------------------------------------
    # FAISS 索引管理
    # ------------------------------------------------------------------

# @link:block FnModulesMemoryEventStoreGetEmbeddingDim_4b3c67 = Structure
    def _get_embedding_dim(self) -> int:
        """获取实际 embedding 维度"""
        if self._embedding_dim is None:
            from modules.memory.embedding import get_embedding_engine
            eng = get_embedding_engine()
            # 触发模型加载以获取维度
            if not eng._load_model():
                raise RuntimeError("Embedding 模型加载失败，无法获取向量维度")
            self._embedding_dim = eng.dim
        return self._embedding_dim

# @link:block FnModulesMemoryEventStoreLoadFaiss_0bec6b = Structure
    def _load_faiss(self):
        """延迟加载 FAISS 索引"""
        if self._faiss_index is not None:
            return
        # 跨实例锁：防止两套 EventStore 并发读同一索引/id_map
        with faiss_file_lock(self._faiss_index_path):
            try:
                import faiss
                import numpy as np  # noqa: F401
                dim = self._get_embedding_dim()
                if os.path.exists(self._faiss_index_path):
                    self._faiss_index = faiss.read_index(self._faiss_index_path)
                    self.logger.info(f"[EventStore] 加载 FAISS 索引: {self._faiss_index_path} ({self._faiss_index.ntotal} 向量, dim={self._faiss_index.d})")
                else:
                    self._faiss_index = faiss.IndexFlatIP(dim)
                    self.logger.info(f"[EventStore] 创建新 FAISS 索引 (dim={dim})")

                if os.path.exists(self._id_map_path):
                    with open(self._id_map_path, "r") as f:
                        self._id_map = json.load(f)
                    assert len(self._id_map) == self._faiss_index.ntotal, \
                        f"ID 映射长度 ({len(self._id_map)}) 与 FAISS 向量数 ({self._faiss_index.ntotal}) 不匹配"
                self._id_to_pos = {eid: idx for idx, eid in enumerate(self._id_map)}
            except ImportError:
                self.logger.warning("[EventStore] faiss 未安装，向量检索不可用")
                self._faiss_index = None

# @link:block FnModulesMemoryEventStoreSaveFaiss_c55aba = Structure
    def _save_faiss(self):
        if self._faiss_index is None:
            return
        # 跨实例锁：防止两套 EventStore 并发写同一索引/id_map
        with faiss_file_lock(self._faiss_index_path):
            try:
                import faiss
                faiss.write_index(self._faiss_index, self._faiss_index_path)
                with _open(self._id_map_path, "w") as f:
                    json.dump(self._id_map, f)
            except (TypeError, RuntimeError, ImportError, OSError) as e:
                self.logger.warning(f"[EventStore] 保存 FAISS 索引失败: {e}")

# @link:block FnModulesMemoryEventStoreAddEmbedding_51f620 = Structure
    def add_embedding(self, event_id: str, embedding: List[float]):
        """向 FAISS 添加向量（外部调用时加锁）"""
        with self._write_lock:
            self._add_embedding_inner(event_id, embedding)

# @link:block FnModulesMemoryEventStoreAddEmbeddingInner_5a9d07 = Structure
    def _add_embedding_inner(self, event_id: str, embedding: List[float]):
        """内部添加向量（调用方需持有锁）"""
        try:
            import numpy as np
            import faiss
            self._load_faiss()
            if self._faiss_index is None:
                return
            # 幂等：同一事件重复向量化时先删掉旧向量。
            # FAISS 不支持删除，id_map 与向量必须一一对应；否则会出现
            # 「搜索返回同一个 id 两次」「删除后仍能搜到」的脏数据。
            if event_id in self._id_map:
                self.remove_embedding(event_id)
            vec = np.array([embedding], dtype=np.float32)
            faiss.normalize_L2(vec)
            self._faiss_index.add(vec)
            self._id_map.append(event_id)
            self._id_to_pos[event_id] = len(self._id_map) - 1
            self._save_faiss()
        except (sqlite3.Error, ImportError, OSError) as e:
            self.logger.warning(f"[EventStore] 添加向量失败: {e}")

# @link:block FnModulesMemoryEventStoreRemoveEmbedding_9c73aa = Structure
    def remove_embedding(self, event_id: str):
        """从 FAISS 移除向量（重建索引，低频操作）"""
        if self._faiss_index is None and not os.path.exists(self._faiss_index_path):
            return
        # 跨实例锁：覆盖 读-改-写 全过程，防止与其他实例的写竞争
        with faiss_file_lock(self._faiss_index_path):
            self._remove_embedding_inner(event_id)

# @link:block FnModulesMemoryEventStoreRemoveEmbeddingInner_ae1108 = Structure
    def _remove_embedding_inner(self, event_id: str):
        """内部移除向量（调用方需持有 faiss 文件锁；_write_lock 由调用方保证）"""
        try:
            import numpy as np
            import faiss
            self._load_faiss()
            if self._faiss_index is None or event_id not in self._id_map:
                return
            dim = self._get_embedding_dim()
            idx = self._id_map.index(event_id)
            # FAISS 不支持删除，重建索引跳过该向量
            vectors = []
            new_id_map = []
            old_index = self._faiss_index
            for i in range(old_index.ntotal):
                if i == idx:
                    continue
                vec = np.zeros((1, dim), dtype=np.float32)
                old_index.reconstruct(i, vec[0])
                vectors.append(vec[0])
                new_id_map.append(self._id_map[i])
            if vectors:
                new_index = faiss.IndexFlatIP(dim)
                stacked = np.array(vectors, dtype=np.float32)
                faiss.normalize_L2(stacked)
                new_index.add(stacked)
                self._faiss_index = new_index
            else:
                self._faiss_index = faiss.IndexFlatIP(self._embedding_dim)
            self._id_map = new_id_map
            self._id_to_pos = {eid: i for i, eid in enumerate(new_id_map)}
            self._save_faiss()
        except (sqlite3.Error, ImportError, OSError, RuntimeError) as e:
            self.logger.warning(f"[EventStore] 移除向量失败: {e}")

    def _sync_id_to_pos(self) -> None:
        """防御性同步 _id_to_pos（防止外部直接修改 _id_map 导致映射漂移）。"""
        if len(self._id_to_pos) != len(self._id_map):
            self._id_to_pos = {eid: idx for idx, eid in enumerate(self._id_map)}

# @link:block FnModulesMemoryEventStoreSearchByVector_7ee5f7 = Structure
    def search_by_vector(
        self,
        query_embedding: List[float],
        top_k: int = 10,
        allowed_event_ids: Optional[Collection[str]] = None,
    ) -> List[tuple]:
        """向量搜索，支持按 allowed_event_ids 在 FAISS 侧预过滤（防止他者记录挤爆 Top-K）。"""
        with self._write_lock:
            self._load_faiss()
            if self._faiss_index is None or self._faiss_index.ntotal == 0:
                return []
            try:
                import numpy as np
                import faiss

                vec = np.array([query_embedding], dtype=np.float32)
                faiss.normalize_L2(vec)

                if allowed_event_ids is None:
                    scores, indices = self._faiss_index.search(
                        vec, min(top_k, self._faiss_index.ntotal)
                    )
                    results = []
                    for score, idx in zip(scores[0], indices[0]):
                        if 0 <= idx < len(self._id_map):
                            results.append((self._id_map[idx], float(score)))
                    return results

                self._sync_id_to_pos()
                positions = [
                    self._id_to_pos[eid]
                    for eid in allowed_event_ids
                    if eid in self._id_to_pos
                ]
                if not positions:
                    return []
                k = min(max(1, int(top_k)), len(positions))

                if hasattr(faiss, "SearchParameters") and hasattr(faiss, "IDSelectorBatch"):
                    pos_arr = np.array(positions, dtype=np.int64)
                    sel = faiss.IDSelectorBatch(pos_arr)
                    params = faiss.SearchParameters(sel=sel)
                    try:
                        scores, indices = self._faiss_index.search(vec, k, params=params)
                        results = []
                        for score, idx in zip(scores[0], indices[0]):
                            if 0 <= idx < len(self._id_map):
                                results.append((self._id_map[idx], float(score)))
                        return results
                    except TypeError:
                        # 自定义/Mock 索引不支持 params 参数时回退子集精确点积
                        pass

                dim = self._faiss_index.d
                q_vec = vec[0]
                scored_pairs: List[Tuple[str, float]] = []
                buf = np.zeros((1, dim), dtype=np.float32)
                for pos in positions:
                    self._faiss_index.reconstruct(pos, buf[0])
                    scored_pairs.append((self._id_map[pos], float(np.dot(q_vec, buf[0]))))
                scored_pairs.sort(key=lambda item: item[1], reverse=True)
                return scored_pairs[:k]
            except (sqlite3.Error, ImportError, OSError, RuntimeError) as e:
                self.logger.warning(f"[EventStore] 向量搜索失败: {e}")
                return []

# @link:block FnModulesMemoryEventStoreGetEmbedding_be6e33 = Structure
    def get_embedding(self, event_id: str) -> Optional[List[float]]:
        """取回某事件的 FAISS 向量（用于计算候选事件的真实余弦相似度）"""
        with self._write_lock:
            self._load_faiss()
            if self._faiss_index is None or not self._id_map:
                return None
            try:
                import numpy as np
                self._sync_id_to_pos()
                idx = self._id_to_pos.get(event_id)
                if idx is None:
                    return None
                vec = np.zeros((1, self._faiss_index.d), dtype=np.float32)
                self._faiss_index.reconstruct(idx, vec[0])
                return vec[0].tolist()
            except (ArithmeticError, ValueError, TypeError, RuntimeError) as e:
                self.logger.warning(f"[EventStore] 取回向量失败: {e}")
                return None

    # ------------------------------------------------------------------
    # 关键词检索（SQLite json_each）
    # ------------------------------------------------------------------

# @link:block FnModulesMemoryEventStoreSearchByKeywords_0a4b4b = Structure
    def search_by_keywords(
        self,
        keywords: List[str],
        limit: int = 20,
        owner_ids: Optional[Sequence[str]] = None,
        *, session_id: str = "", task_id: str = "",
    ) -> List[MemoryEvent]:
        """精确关键词匹配（支持按 owner_ids 预过滤）"""
        if not keywords:
            return []
        if owner_ids is not None:
            cleaned_owners = [str(o).strip() for o in owner_ids if str(o).strip()]
            if not cleaned_owners:
                return []
        else:
            cleaned_owners = None
        with self._write_lock:
            conn = self._get_conn()
            placeholders = ",".join("?" for _ in keywords)
            args: List[Any] = [k.lower() for k in keywords]
            owner_clause = ""
            if cleaned_owners is not None:
                o_ph = ",".join("?" for _ in cleaned_owners)
                owner_clause = f" AND e.owner_id IN ({o_ph})"
                args.extend(cleaned_owners)
            visible, identifiers = scope_filter(session_id, task_id)
            if session_id:
                visible += " AND " + _NO_SESSION_OVERRIDE
                identifiers.append(session_id)
            args.extend(identifiers)
            args.append(limit)
            rows = conn.execute(
                f"SELECT DISTINCT e.* FROM memory_events e "
                f"WHERE {_ACTIVE} AND EXISTS (SELECT 1 FROM json_each(e.keywords) AS je "
                f"               WHERE LOWER(je.value) IN ({placeholders})){owner_clause} AND {visible} "
                f"ORDER BY e.importance DESC, e.time DESC LIMIT ?",
                args,
            ).fetchall()
            return [MemoryEvent.from_dict(dict(r)) for r in rows]

# @link:block FnModulesMemoryEventStoreSearchByImportance_2b2ae4 = Structure
    def search_by_importance(self, min_importance: float = 0.7, limit: int = 20) -> List[MemoryEvent]:
        with self._write_lock:
            conn = self._get_conn()
            rows = conn.execute(
                "SELECT * FROM memory_events WHERE importance >= ? ORDER BY importance DESC, time DESC LIMIT ?",
                (min_importance, limit),
            ).fetchall()
            return [MemoryEvent.from_dict(dict(r)) for r in rows]

    # ------------------------------------------------------------------
    # 清理
    # ------------------------------------------------------------------

# @link:block FnModulesMemoryEventStoreClearAll_e6f3d8 = Structure
    def clear_all(self):
        """清空所有数据（测试用）"""
        with self.connection(write=True) as conn:
            conn.execute("DELETE FROM event_outcome_log")
            conn.execute("DELETE FROM event_causal_nodes")
            for table in ("memory_states", "memory_collab"):
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    conn.execute(f"DELETE FROM {table}")
            for table in ("event_retirements", "event_removals", "event_conflicts", "event_mentions", "events"):
                conn.execute(f"DELETE FROM {table}")
        self._faiss_index = None
        self._id_map = []
        self._id_to_pos = {}
        self._exposure_timestamps.clear()
        if os.path.exists(self._faiss_index_path):
            os.remove(self._faiss_index_path)
        if os.path.exists(self._id_map_path):
            os.remove(self._id_map_path)
        self.logger.info("[EventStore] 已清空所有事件")

# @link:block FnModulesMemoryEventStoreClose_945ffa = Structure
    def close(self):
        if self._conn:
            self._conn.close()
            self._conn = None
        self._save_faiss()

# @link:block FnModulesMemoryEventStoreDel_7aa639 = Structure
    def __del__(self):
        # 解释器关闭/GC 期 builtins 可能已被清空（open 等查找抛 NameError），
        # 进程即将退出时跳过落盘，避免 __del__ 里做重活抛异常刷屏
        if sys.is_finalizing():
            return
        try:
            self.close()
        except (OSError, RuntimeError, AttributeError, ValueError) as _swallowed_err:
            logger.debug(f"[__del__] ignored Exception: {_swallowed_err}")
