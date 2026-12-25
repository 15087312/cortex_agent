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


class WorkflowCheckpointManager:
    """检查点持久化存储与管理（SQLite WAL 事务持久 + 线程互斥 + 重启自愈）。"""

# @link:block FnModulesThinkingCoreWorkflowCheckpointInit_69a1ff = Structure
    def __init__(self, base_dir: Optional[Path] = None, max_memory_cache: int = 256) -> None:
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
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

# @link:block FnModulesThinkingCoreWorkflowCheckpointInitDb_64f535 = Structure
    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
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
                        updated_at REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_wf_cp_delegation "
                    "ON workflow_checkpoints(waiting_delegation_id)"
                )
            finally:
                conn.close()

# @link:block FnModulesThinkingCoreWorkflowCheckpointGetPath_64f533 = Structure
    def _get_path(self, checkpoint_id: str) -> Path:
        return self.base_dir / f"{checkpoint_id}.json"

# @link:block FnModulesThinkingCoreWorkflowCheckpointPersistRow_64f536 = Structure
    def _persist_row(self, cp: WorkflowCheckpoint) -> None:
        state_json = json.dumps(cp.state, ensure_ascii=False, default=str)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO workflow_checkpoints (
                    checkpoint_id, session_id, model_id, node_id, status,
                    state_json, waiting_delegation_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(checkpoint_id) DO UPDATE SET
                    session_id=excluded.session_id,
                    model_id=excluded.model_id,
                    node_id=excluded.node_id,
                    status=excluded.status,
                    state_json=excluded.state_json,
                    waiting_delegation_id=excluded.waiting_delegation_id,
                    updated_at=excluded.updated_at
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
                    except Exception as e:
                        logger.warning(f"[Checkpoint] 读取行 {row['checkpoint_id']} 失败: {e}")
            except Exception as e:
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
                                    self._persist_row(cp)
                                    self._put_cache_locked(cp)
                            except (sqlite3.Error, OSError) as e:
                                logger.warning(f"[Checkpoint] 迁移旧文件 {p} 失败: {e}")
                    finally:
                        conn.close()
            except Exception as e:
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
            self._persist_row(cp)
            self._put_cache_locked(cp)
            logger.info(f"[Checkpoint] 已事务持久化检查点: {checkpoint_id} (status={status.value})")
        return cp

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
    ) -> WorkflowCheckpoint:
        """将工作流挂起等待外部委托/人工审批结果"""
        return self.save_checkpoint(
            session_id=session_id,
            model_id=model_id,
            node_id=node_id,
            state=state,
            status=CheckpointStatus.SUSPENDED,
            waiting_delegation_id=waiting_delegation_id,
            scope=scope,
        )

# @link:block FnModulesThinkingCoreWorkflowCheckpointResume_1e6e32 = Structure
    def resume(
        self,
        waiting_delegation_id: str,
        delegation_result: Any,
        *,
        signature: Optional[str] = None,
        secret: Optional[str] = None,
        expected_payload_hash: Optional[str] = None,
    ) -> Optional[WorkflowCheckpoint]:
        """根据委托 ID 寻找挂起的工作流并原子唤醒（支持可选 HITL 签名防篡改校验）。"""
        with self._lock:
            target_cp: Optional[WorkflowCheckpoint] = None
            for cp in self._memory_cache.values():
                if (
                    cp.status == CheckpointStatus.SUSPENDED
                    and cp.waiting_delegation_id == waiting_delegation_id
                ):
                    target_cp = cp
                    break

            if target_cp is None:
                try:
                    conn = self._connect()
                    try:
                        row = conn.execute(
                            """
                            SELECT * FROM workflow_checkpoints
                            WHERE waiting_delegation_id = ? AND status = 'suspended'
                            LIMIT 1
                            """,
                            (waiting_delegation_id,),
                        ).fetchone()
                    finally:
                        conn.close()
                    if row is not None:
                        target_cp = self._row_to_cp(row)
                        self._put_cache_locked(target_cp)
                except Exception as e:
                    logger.warning(f"[Checkpoint] 按委托 ID 回查 SQLite 失败: {e}")

            if not target_cp:
                logger.warning(f"[Checkpoint] 未找到等待委托 {waiting_delegation_id} 的挂起工作流")
                return None

            if secret is not None:
                expected_sig = self.compute_resume_signature(
                    target_cp.checkpoint_id,
                    waiting_delegation_id,
                    expected_payload_hash or "",
                    secret,
                )
                if not signature or not hmac.compare_digest(signature, expected_sig):
                    logger.warning(f"[Checkpoint] HITL 恢复签名校验失败: {target_cp.checkpoint_id}")
                    return None

            # 唤醒：先快照旧状态，SQLite 事务落盘成功后再保持新状态；失败则回滚并抛出异常
            old_status = target_cp.status
            old_waiting_id = target_cp.waiting_delegation_id
            old_updated_at = target_cp.updated_at
            has_old_result = "last_delegation_result" in target_cp.state
            old_result = target_cp.state.get("last_delegation_result")

            target_cp.status = CheckpointStatus.ACTIVE
            target_cp.state["last_delegation_result"] = delegation_result
            target_cp.waiting_delegation_id = None
            target_cp.updated_at = time.time()

            try:
                # 跨进程原子 CAS：仅当 DB 行仍处于 suspended 且 waiting_delegation_id 匹配时才允许唤醒
                state_json = json.dumps(target_cp.state, ensure_ascii=False, default=str)
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    cur = conn.execute(
                        """
                        UPDATE workflow_checkpoints
                        SET status = ?, state_json = ?, waiting_delegation_id = NULL, updated_at = ?
                        WHERE checkpoint_id = ? AND waiting_delegation_id = ? AND status = 'suspended'
                        """,
                        (
                            CheckpointStatus.ACTIVE.value,
                            state_json,
                            target_cp.updated_at,
                            target_cp.checkpoint_id,
                            waiting_delegation_id,
                        ),
                    )
                    won_cas = int(cur.rowcount or 0) == 1
                    conn.execute("COMMIT")
                except (sqlite3.Error, OSError, ValueError, TypeError):
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error as _exc:
                        logger.warning("[resume] 事务 ROLLBACK 失败: %s", _exc)
                    raise
                finally:
                    conn.close()
                if not won_cas:
                    target_cp.status = old_status
                    target_cp.waiting_delegation_id = old_waiting_id
                    target_cp.updated_at = old_updated_at
                    if has_old_result:
                        target_cp.state["last_delegation_result"] = old_result
                    else:
                        target_cp.state.pop("last_delegation_result", None)
                    self._memory_cache.pop(target_cp.checkpoint_id, None)
                    logger.info(
                        f"[Checkpoint] CAS 竞争失败，跳过重复唤醒: {target_cp.checkpoint_id} (delegation={waiting_delegation_id})"
                    )
                    return None
                logger.info(f"[Checkpoint] 成功唤醒工作流: {target_cp.checkpoint_id} (delegation={waiting_delegation_id})")
            except Exception as e:
                target_cp.status = old_status
                target_cp.waiting_delegation_id = old_waiting_id
                target_cp.updated_at = old_updated_at
                if has_old_result:
                    target_cp.state["last_delegation_result"] = old_result
                else:
                    target_cp.state.pop("last_delegation_result", None)
                logger.error(f"[Checkpoint] 写入 SQLite 失败，已回滚唤醒状态: {e}")
                raise

            return target_cp

# @link:block FnModulesThinkingCoreWorkflowCheckpointGetCheckpoint_ff3dfd = Structure
    def get_checkpoint(self, checkpoint_id: str) -> Optional[WorkflowCheckpoint]:
        with self._lock:
            cp = self._memory_cache.get(checkpoint_id)
            if cp is not None:
                self._memory_cache.move_to_end(checkpoint_id)
                return cp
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
                    except Exception as e:
                        logger.warning(f"[Checkpoint] 解析挂起行失败: {e}")
                return result
            except Exception as e:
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
            except Exception as e:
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
    def delete_checkpoint(self, checkpoint_id: str) -> bool:
        removed = False
        with self._lock:
            if checkpoint_id in self._memory_cache:
                self._memory_cache.pop(checkpoint_id, None)
                removed = True
            try:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    cur = conn.execute(
                        "DELETE FROM workflow_checkpoints WHERE checkpoint_id = ?",
                        (checkpoint_id,),
                    )
                    conn.execute("COMMIT")
                    if cur.rowcount > 0:
                        removed = True
                finally:
                    conn.close()
            except (sqlite3.Error, OSError) as e:
                logger.warning(f"[Checkpoint] 删除 SQLite 记录失败: {e}")
            path = self._get_path(checkpoint_id)
            if path.exists():
                try:
                    path.unlink()
                    removed = True
                except (OSError, RuntimeError, AttributeError, ValueError) as e:
                    logger.warning(f"[Checkpoint] 删除遗留 JSON 文件失败: {e}")
        return removed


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
