"""工作流状态持久化与检查点管理器 (Workflow Checkpoint Manager — SQLite WAL 事务版)

解决原系统中裸 JSON 文件并发写无原子事务保证、进程重启易损的问题。
机制：
1. 节点完成或发起委托时，以 SQLite WAL + `BEGIN IMMEDIATE` 事务原子落盘 (Checkpoint)；
2. 发起跨模型委托或 HITL 审批时标记为 SUSPENDED，释放协程与线程资源，支持可选签名防篡改；
3. 外部事件（thinking_result / 人工审批）到达时，按 delegation_id/session_id 校验并原子唤醒 (Resume)；
4. 启动时兼容自动迁移旧版 `*.json` 检查点文件到 SQLite 事务表，进程重启可完整自愈恢复。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from utils.logger import setup_logger

logger = setup_logger(__name__)


class CheckpointStatus(str, Enum):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class WorkflowCheckpoint:
    """工作流检查点数据模型"""
    checkpoint_id: str
    session_id: str
    model_id: str
    node_id: str
    status: CheckpointStatus
    state: Dict[str, Any]
    waiting_delegation_id: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    revision: int = 1

# @link:block FnModulesThinkingCoreWorkflowCheckpointToDict_9e99b2 = Structure
    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d

# @link:block FnModulesThinkingCoreWorkflowCheckpointFromDict_6393db = Structure
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> WorkflowCheckpoint:
        data = dict(data)
        data["status"] = CheckpointStatus(data["status"])
        return cls(**data)


class CheckpointConflict(ValueError):
    """提交者持有的版本已失效。"""


class WorkflowCheckpointManager:
    """检查点持久化存储与管理（SQLite WAL 事务持久 + 线程互斥 + 重启自愈）。"""

# @link:block FnModulesThinkingCoreWorkflowCheckpointInit_69a1ff = Structure
    def __init__(self, base_dir: Optional[Path] = None, max_memory_cache: int = 256) -> None:
        if base_dir is None and os.getenv("CORTEX_CHECKPOINT_DIR"):
            base_dir = Path(os.environ["CORTEX_CHECKPOINT_DIR"])
        if base_dir is None:
            # 默认持久化至 data/checkpoints
            self.base_dir = (
                Path(__file__).resolve().parents[3] / "data" / "checkpoints"
            )
        else:
            self.base_dir = Path(base_dir)

        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._db_path = self.base_dir / "checkpoints.db"
        self._lock = threading.Lock()
        self._resume_secret_cache: Optional[str] = None
        self.max_memory_cache = max(1, int(max_memory_cache))
        self._memory_cache: "OrderedDict[str, WorkflowCheckpoint]" = OrderedDict()
        self._init_db()
        self._load_from_disk()

    @staticmethod
    def _row_to_cp(row: sqlite3.Row) -> WorkflowCheckpoint:
        return WorkflowCheckpoint(
            checkpoint_id=row["checkpoint_id"],
            session_id=row["session_id"],
            model_id=row["model_id"],
            node_id=row["node_id"],
            status=CheckpointStatus(row["status"]),
            state=json.loads(row["state_json"] or "{}"),
            waiting_delegation_id=row["waiting_delegation_id"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            revision=int(row["revision"]),
        )

    def _put_cache_locked(self, cp: WorkflowCheckpoint) -> None:
        """写入 LRU 热缓存，超限时优先淘汰最旧的非 SUSPENDED 条目（全为 SUSPENDED 则淘汰最旧项）。"""
        self._memory_cache[cp.checkpoint_id] = cp
        self._memory_cache.move_to_end(cp.checkpoint_id)
        while len(self._memory_cache) > self.max_memory_cache:
            evict_key = None
            for k, v in self._memory_cache.items():
                if v.status != CheckpointStatus.SUSPENDED:
                    evict_key = k
                    break
            if evict_key is None:
                evict_key = next(iter(self._memory_cache))
            self._memory_cache.pop(evict_key, None)

# @link:block FnModulesThinkingCoreWorkflowCheckpointConnect_64f534 = Structure
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

# @link:block FnModulesThinkingCoreWorkflowCheckpointInitDb_64f535 = Structure
    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS workflow_checkpoints (
                        checkpoint_id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        model_id TEXT NOT NULL,
                        node_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        state_json TEXT NOT NULL,
                        waiting_delegation_id TEXT,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        revision INTEGER NOT NULL DEFAULT 1
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_wf_cp_delegation "
                    "ON workflow_checkpoints(waiting_delegation_id)"
                )
                columns = {row[1] for row in conn.execute("PRAGMA table_info(workflow_checkpoints)")}
                if "revision" not in columns:
                    conn.execute("ALTER TABLE workflow_checkpoints ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
                # 即使删除并重建同一 ID，旧领取者也不能用原 revision 再次领取。
                conn.execute("""CREATE TABLE IF NOT EXISTS checkpoint_tombstones (
                    checkpoint_id TEXT PRIMARY KEY, revision INTEGER NOT NULL
                )""")
                conn.execute("""CREATE TRIGGER IF NOT EXISTS checkpoint_deleted AFTER DELETE ON workflow_checkpoints
                    BEGIN INSERT OR REPLACE INTO checkpoint_tombstones VALUES (OLD.checkpoint_id,OLD.revision); END
                """)
                conn.execute("COMMIT")
            finally:
                conn.close()

# @link:block FnModulesThinkingCoreWorkflowCheckpointGetPath_64f533 = Structure
    def _get_path(self, checkpoint_id: str) -> Path:
        return self.base_dir / f"{checkpoint_id}.json"

# @link:block FnModulesThinkingCoreWorkflowCheckpointPersistRow_64f536 = Structure
    def _persist_row(self, cp: WorkflowCheckpoint, expected_revision: int | None = None,
                     *, importing: bool = False) -> None:
        state_json = json.dumps(cp.state, ensure_ascii=False, default=str)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT revision,created_at FROM workflow_checkpoints WHERE checkpoint_id=?", (cp.checkpoint_id,)
            ).fetchone()
            previous = row["revision"] if row else 0
            if expected_revision is not None and previous != expected_revision:
                raise CheckpointConflict("检查点版本已变更")
            if row:
                cp.created_at = float(row["created_at"])
            else:
                tombstone = conn.execute(
                    "SELECT revision FROM checkpoint_tombstones WHERE checkpoint_id=?", (cp.checkpoint_id,)
                ).fetchone()
                if tombstone and importing:
                    raise CheckpointConflict("旧检查点已清理")
                previous = int(tombstone["revision"]) if tombstone else 0
            cp.revision = max(cp.revision, previous + 1)
            conn.execute(
                """
                INSERT INTO workflow_checkpoints (
                    checkpoint_id, session_id, model_id, node_id, status,
                    state_json, waiting_delegation_id, created_at, updated_at, revision
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(checkpoint_id) DO UPDATE SET
                    session_id=excluded.session_id,
                    model_id=excluded.model_id,
                    node_id=excluded.node_id,
                    status=excluded.status,
                    state_json=excluded.state_json,
                    waiting_delegation_id=excluded.waiting_delegation_id,
                    updated_at=excluded.updated_at, revision=excluded.revision
                """,
                (
                    cp.checkpoint_id,
                    cp.session_id,
                    cp.model_id,
                    cp.node_id,
                    cp.status.value,
                    state_json,
                    cp.waiting_delegation_id,
                    cp.created_at,
                    cp.updated_at,
                    cp.revision,
                ),
            )
            conn.execute("COMMIT")
        except (sqlite3.Error, OSError, ValueError, TypeError):
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error as _exc:
                logger.warning("[_persist_row] 事务 ROLLBACK 失败: %s", _exc)
            raise
        finally:
            conn.close()

# @link:block FnModulesThinkingCoreWorkflowCheckpointLoadFromDisk_23b5a3 = Structure
    def _load_from_disk(self) -> None:
        """启动时从 SQLite 预热热缓存，并兼容导入历史遗留 JSON 文件（按 DB 查重防倒灌覆盖）。"""
        with self._lock:
            try:
                conn = self._connect()
                try:
                    rows = conn.execute(
                        """
                        SELECT * FROM workflow_checkpoints
                        ORDER BY (status = 'suspended') DESC, updated_at DESC
                        LIMIT ?
                        """,
                        (self.max_memory_cache,),
                    ).fetchall()
                finally:
                    conn.close()
                for row in reversed(rows):
                    try:
                        self._put_cache_locked(self._row_to_cp(row))
                    except (ValueError, TypeError, KeyError, IndexError) as e:
                        logger.warning(f"[Checkpoint] 读取行 {row['checkpoint_id']} 失败: {e}")
            except (sqlite3.Error, OSError) as e:
                logger.warning(f"[Checkpoint] 读取 SQLite 检查点失败: {e}")

            # 兼容迁移旧版 JSON 文件（按 SQLite 主键查重，绝不以内存热缓存作为唯一存在依据）
            try:
                json_files = list(self.base_dir.glob("*.json"))
                if json_files:
                    conn = self._connect()
                    try:
                        for p in json_files:
                            try:
                                with open(p, "r", encoding="utf-8") as f:
                                    data = json.load(f)
                                cp = WorkflowCheckpoint.from_dict(data)
                                exists = conn.execute(
                                    "SELECT 1 FROM workflow_checkpoints WHERE checkpoint_id = ?",
                                    (cp.checkpoint_id,),
                                ).fetchone()
                                if exists is None:
                                    self._persist_row(cp, expected_revision=0, importing=True)
                                    self._put_cache_locked(cp)
                            except (sqlite3.Error, OSError, CheckpointConflict) as e:
                                logger.warning(f"[Checkpoint] 旧文件 {p} 无法提交: {e}")
                            except (ValueError, TypeError, KeyError) as e:
                                logger.warning(f"[Checkpoint] 迁移旧文件 {p} 失败: {e}")
                    finally:
                        conn.close()
            except (sqlite3.Error, OSError) as e:
                logger.warning(f"[Checkpoint] 扫描磁盘目录失败: {e}")

# @link:block FnModulesThinkingCoreWorkflowCheckpointSaveCheckpoint_669c32 = Structure
    def save_checkpoint(
        self,
        session_id: str,
        model_id: str,
        node_id: str,
        state: Dict[str, Any],
        status: CheckpointStatus = CheckpointStatus.ACTIVE,
        waiting_delegation_id: Optional[str] = None,
        scope: str = "",
        *, expected_revision: int | None = None,
    ) -> WorkflowCheckpoint:
        """保存或覆盖当前会话模型的检查点（SQLite WAL 原子事务；scope 非空时与默认 runner 检查点隔离）。"""
        checkpoint_id = f"{session_id}_{model_id}::{scope}" if scope else f"{session_id}_{model_id}"
        cp = WorkflowCheckpoint(
            checkpoint_id=checkpoint_id,
            session_id=session_id,
            model_id=model_id,
            node_id=node_id,
            status=status,
            state=state,
            waiting_delegation_id=waiting_delegation_id,
            updated_at=time.time(),
        )
        with self._lock:
            self._persist_row(cp, expected_revision)
            self._put_cache_locked(cp)
            logger.info(f"[Checkpoint] 已事务持久化检查点: {checkpoint_id} (status={status.value})")
        return cp

    @property
    def resume_secret(self) -> str:
        """获取或生成检查点 HMAC 恢复签名密钥（优先环境变量 CORTEX_CHECKPOINT_SECRET，否则持久化至 0o600 文件）。"""
        env_secret = os.environ.get("CORTEX_CHECKPOINT_SECRET", "").strip()
        if env_secret:
            return env_secret
        with self._lock:
            if self._resume_secret_cache:
                return self._resume_secret_cache
            secret_path = self.base_dir / ".checkpoint_secret"
            try:
                if secret_path.exists():
                    val = secret_path.read_text(encoding="utf-8").strip()
                    if val:
                        self._resume_secret_cache = val
                        return val
            except OSError:
                pass
            val = os.urandom(32).hex()
            try:
                fd = os.open(str(secret_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(val)
            except OSError as exc:
                logger.warning("[Checkpoint] 无法持久化 .checkpoint_secret，使用进程内临时密钥: %s", exc)
            self._resume_secret_cache = val
            return val

    def sign_resume(
        self,
        checkpoint_id: str,
        waiting_delegation_id: str,
        payload: Any,
    ) -> Tuple[str, str]:
        """为恢复载荷计算 (payload_hash, hmac_signature)。"""
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        sig = self.compute_resume_signature(
            checkpoint_id,
            waiting_delegation_id,
            payload_hash,
            self.resume_secret,
        )
        return payload_hash, sig

# @link:block FnModulesThinkingCoreWorkflowCheckpointComputeResumeSignature_64f537 = Structure
    @staticmethod
    def compute_resume_signature(
        checkpoint_id: str,
        waiting_delegation_id: str,
        payload_hash: str,
        secret: str,
    ) -> str:
        """为 HITL 审批断点生成 HMAC-SHA256 签名（防恢复期 TOCTOU 参数篡改）。"""
        msg = f"{checkpoint_id}|{waiting_delegation_id}|{payload_hash}".encode("utf-8")
        return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()

# @link:block FnModulesThinkingCoreWorkflowCheckpointSuspend_7dfcb4 = Structure
    def suspend(
        self,
        session_id: str,
        model_id: str,
        node_id: str,
        state: Dict[str, Any],
        waiting_delegation_id: str,
        scope: str = "",
        *, expected_revision: int | None = None,
    ) -> WorkflowCheckpoint:
        """将工作流挂起等待外部委托/人工审批结果"""
        return self.save_checkpoint(
            session_id=session_id,
            model_id=model_id,
            node_id=node_id,
            state=state,
            status=CheckpointStatus.SUSPENDED,
            waiting_delegation_id=waiting_delegation_id,
            scope=scope, expected_revision=expected_revision,
        )

# @link:block FnModulesThinkingCoreWorkflowCheckpointResume_1e6e32 = Structure
    def resume(
        self,
        waiting_delegation_id: str,
        delegation_result: Any,
        *,
        checkpoint_id: str | None = None,
        expected_revision: int | None = None,
        signature: Optional[str] = None,
        secret: Optional[str] = None,
        expected_payload_hash: Optional[str] = None,
        pending_delegations: dict[str, Any] | None = None,
    ) -> Optional[WorkflowCheckpoint]:
        """匹配挂起版本并原子领取。旧接口仅在等待 ID 无歧义时允许恢复。"""
        if not waiting_delegation_id:
            return None
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(
                    "SELECT * FROM workflow_checkpoints WHERE waiting_delegation_id=? "
                    "AND status='suspended' AND (? IS NULL OR checkpoint_id=?) LIMIT 2",
                    (waiting_delegation_id, checkpoint_id, checkpoint_id),
                ).fetchall()
                if len(rows) != 1:
                    return None
                target = self._row_to_cp(rows[0])
                if expected_revision is not None and expected_revision != target.revision:
                    return None
                if secret is not None:
                    expected = self.compute_resume_signature(
                        target.checkpoint_id, waiting_delegation_id, expected_payload_hash or "", secret,
                    )
                    if not signature or not hmac.compare_digest(signature, expected):
                        logger.warning("[Checkpoint] HITL 签名不匹配")
                        return None
                # 不修改缓存或调用者手中的旧快照。仅在提交成功后发布新版本。
                target.state["last_delegation_result"] = delegation_result
                if pending_delegations is not None:
                    # 与领取原子提交。ACK 后即使崩溃，也不要求下级再做一次。
                    target.state["pending_delegations"] = pending_delegations
                    target.state["claim_pid"] = os.getpid()
                target.updated_at = time.time()
                result = conn.execute(
                    """UPDATE workflow_checkpoints
                       SET status='active', state_json=?, waiting_delegation_id=NULL,
                           updated_at=?, revision=revision+1
                       WHERE checkpoint_id=? AND revision=? AND status='suspended'
                           AND waiting_delegation_id=?""",
                    (json.dumps(target.state, ensure_ascii=False, default=str), target.updated_at,
                     target.checkpoint_id, target.revision, waiting_delegation_id),
                )
                if result.rowcount != 1:
                    return None
                conn.execute("COMMIT")
                target.status = CheckpointStatus.ACTIVE
                target.waiting_delegation_id = None
                target.revision += 1
                self._put_cache_locked(target)
                return target
            finally:
                # 任何提前返回或异常都没有提交，关闭连接释放写锁并回滚。
                conn.close()

    def relinquish_runner(self, checkpoint_id: str, expected_revision: int) -> bool:
        """原协程中断后交还本进程领取的控制节点，已落盘的结果留给下次重投。"""
        with self._lock:
            conn = self._connect()
            try:
                changed = conn.execute(
                    """UPDATE workflow_checkpoints
                       SET state_json=json_set(state_json,'$.claim_pid',0),revision=revision+1,updated_at=?
                       WHERE checkpoint_id=? AND revision=? AND status='active' AND node_id='control'
                         AND json_extract(state_json,'$.claim_pid')=?""",
                    (time.time(), checkpoint_id, expected_revision, os.getpid()),
                ).rowcount
                if changed:
                    self._memory_cache.pop(checkpoint_id, None)
                return changed == 1
            finally:
                conn.close()

    def reclaim_runner(self, checkpoint_id: str, expected_revision: int) -> WorkflowCheckpoint | None:
        """接管已退出进程或已交还的控制节点。与原领取者、其他接管者互斥。"""
        from infra.runtime_sqlite import owner_alive

        cp = self.get_checkpoint(checkpoint_id, strict=True)
        if (not cp or cp.revision != expected_revision or cp.status != CheckpointStatus.ACTIVE
                or cp.node_id != "control" or "last_delegation_result" not in cp.state
                or "claim_pid" not in cp.state or owner_alive(int(cp.state["claim_pid"]))):
            return None
        cp.state = {**cp.state, "claim_pid": os.getpid()}
        cp.updated_at = time.time()
        try:
            with self._lock:
                self._persist_row(cp, expected_revision)
                self._put_cache_locked(cp)
        except CheckpointConflict:
            return None
        return cp

# @link:block FnModulesThinkingCoreWorkflowCheckpointGetCheckpoint_ff3dfd = Structure
    def get_checkpoint(self, checkpoint_id: str, *, strict: bool = False) -> Optional[WorkflowCheckpoint]:
        with self._lock:
            # 其他进程可能已领取、更新或删除同一检查点。
            try:
                conn = self._connect()
                try:
                    row = conn.execute(
                        "SELECT * FROM workflow_checkpoints WHERE checkpoint_id = ?",
                        (checkpoint_id,),
                    ).fetchone()
                finally:
                    conn.close()
                if row is not None:
                    cp = self._row_to_cp(row)
                    self._put_cache_locked(cp)
                    return cp
            except (sqlite3.Error, OSError) as e:
                if strict:
                    raise
                logger.warning(f"[Checkpoint] 回查 SQLite 失败 checkpoint_id={checkpoint_id}: {e}")
            return None

# @link:block FnModulesThinkingCoreWorkflowCheckpointListSuspended_c90a1f = Structure
    def list_suspended(self) -> List[WorkflowCheckpoint]:
        with self._lock:
            try:
                conn = self._connect()
                try:
                    rows = conn.execute(
                        """
                        SELECT * FROM workflow_checkpoints
                        WHERE status = 'suspended'
                        ORDER BY updated_at DESC
                        """
                    ).fetchall()
                finally:
                    conn.close()
                result: List[WorkflowCheckpoint] = []
                for row in rows:
                    try:
                        result.append(self._row_to_cp(row))
                    except (ValueError, TypeError, KeyError, IndexError) as e:
                        logger.warning(f"[Checkpoint] 解析挂起行失败: {e}")
                return result
            except (sqlite3.Error, OSError) as e:
                logger.warning(f"[Checkpoint] 查询挂起检查点失败，降级使用内存缓存: {e}")
                return [cp for cp in self._memory_cache.values() if cp.status == CheckpointStatus.SUSPENDED]

    def prune_expired(self, ttl_seconds: float = 86400.0, *, include_suspended: bool = False) -> int:
        """按 updated_at TTL 清理过期检查点；默认保护 suspended 长挂起任务不被误删。"""
        cutoff = time.time() - max(0.0, float(ttl_seconds))
        deleted = 0
        with self._lock:
            try:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    if include_suspended:
                        cur = conn.execute(
                            "DELETE FROM workflow_checkpoints WHERE updated_at < ?",
                            (cutoff,),
                        )
                    else:
                        cur = conn.execute(
                            "DELETE FROM workflow_checkpoints WHERE updated_at < ? AND status != 'suspended'",
                            (cutoff,),
                        )
                    conn.execute("COMMIT")
                    deleted = max(0, int(cur.rowcount or 0))
                except (sqlite3.Error, OSError):
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    conn.close()
            except (sqlite3.Error, OSError) as e:
                logger.warning(f"[Checkpoint] 清理过期检查点失败: {e}")
                return 0
            stale_keys = [
                k for k, cp in self._memory_cache.items()
                if cp.updated_at < cutoff and (include_suspended or cp.status != CheckpointStatus.SUSPENDED)
            ]
            for k in stale_keys:
                self._memory_cache.pop(k, None)
        if deleted:
            logger.info(f"[Checkpoint] 已清理 {deleted} 条过期检查点 (ttl={ttl_seconds}s)")
        return deleted

# @link:block FnModulesThinkingCoreWorkflowCheckpointDeleteCheckpoint_dd6e1f = Structure
    def delete_checkpoint(self, checkpoint_id: str, *, expected_revision: int | None = None) -> bool:
        """结束时只能清理自己持有的版本。旧管理接口仍可显式无条件删除。"""
        with self._lock:
            try:
                conn = self._connect()
                try:
                    cur = conn.execute(
                        "DELETE FROM workflow_checkpoints WHERE checkpoint_id=? AND (? IS NULL OR revision=?)",
                        (checkpoint_id, expected_revision, expected_revision),
                    )
                    if cur.rowcount != 1:
                        return False
                finally:
                    conn.close()
            except (sqlite3.Error, OSError) as e:
                logger.warning(f"[Checkpoint] 删除 SQLite 记录失败: {e}")
                return False
            self._memory_cache.pop(checkpoint_id, None)
            path = self._get_path(checkpoint_id)
            if path.parent == self.base_dir:
                try:
                    path.unlink(missing_ok=True)
                except OSError as e:
                    logger.warning(f"[Checkpoint] 删除遗留 JSON 文件失败: {e}")
            return True


_default_checkpoint_manager: Optional[WorkflowCheckpointManager] = None
_last_prune_ts: float = 0.0


def prune_default_checkpoints_throttled(
    ttl_seconds: float = 86400.0,
    min_interval_seconds: float = 300.0,
) -> int:
    """仅当默认检查点管理器已初始化且距上次清理超过 min_interval_seconds 时执行过期清理。"""
    global _last_prune_ts
    mgr = _default_checkpoint_manager
    if mgr is None:
        return 0
    now = time.time()
    if now - _last_prune_ts < min_interval_seconds:
        return 0
    _last_prune_ts = now
    return mgr.prune_expired(ttl_seconds=ttl_seconds)


# @link:block FnModulesThinkingCoreWorkflowCheckpointGetCheckpointManager_3cdf87 = Structure
def get_checkpoint_manager() -> WorkflowCheckpointManager:
    """获取进程级共享的工作流检查点管理器单例"""
    global _default_checkpoint_manager
    if _default_checkpoint_manager is None:
        _default_checkpoint_manager = WorkflowCheckpointManager()
    return _default_checkpoint_manager
