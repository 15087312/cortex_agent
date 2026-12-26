"""会话投影（Phase 4）— 派生状态的整值快照，按 key 覆盖写。

设计见 docs/VISUALIZATION_DESIGN.md §4.3：

- `todos` / `runners` / `tokenUsage` / `contextPressure` 不再靠零散事件拼状态，
  而是各自一份 `{key, value, seq}` 的整值快照；
- 每个 key 只保留**最新一版**（upsert，不追加），刷新/重开会话读一次即可恢复，
  不会像事件那样随时间无限增长；
- seq 与 `session_events` 共用同一个每会话计数器：客户端按 `higher-seq-wins`
  丢旧帧，重连补发或回放读到的旧快照不会盖掉更新的状态。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import Column, DateTime, Integer, String, Text, func
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from modules.database.connection import Base, get_db_manager
from utils.logger import setup_logger

logger = setup_logger("session_projections")

# 单个投影的 value JSON 上限（runners 含每个模型的状态文本，比事件预览大一些；
# 超限时截断而不是丢帧——宁可少几个字段，也不要前端拿不到这份状态）
_MAX_VALUE_CHARS = 20000


# @link:block FnModulesDatabaseSessionProjectionsUtcnow_957944 = Structure
def _utcnow() -> datetime:
    """naive UTC now（与 chat_models / session_events 一致）"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class SessionProjection(Base):
    """会话投影（主键 (session_id, key)；每个 key 只有一行，覆盖写）"""

    __tablename__ = "session_projections"

    session_id = Column(String(100), primary_key=True)
    key = Column(String(40), primary_key=True)
    value_json = Column(Text, nullable=False, default="{}")
    seq = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, default=_utcnow, index=True)


class ProjectionRepository:
    """投影的读取与覆盖写。seq 来自事件仓储的每会话计数器。"""

# @link:block FnModulesDatabaseSessionProjectionsInit_5a6af9 = Structure
    def __init__(self):
        self._db = get_db_manager()

# @link:block FnModulesDatabaseSessionProjectionsSession_820e1c = Structure
    def _session(self):
        return self._db.get_session()

# @link:block FnModulesDatabaseSessionProjectionsUpsert_8f7c5b = Structure
    def upsert(self, session_id: str, key: str, value: Any,
               seq: Optional[int] = None) -> Dict[str, Any]:
        """写入/覆盖一个投影，返回 `{key, value, seq}`。

        seq 未显式给定 → 向事件仓储申请（与事件同一序号空间，客户端可统一比较）。
        使用原子 ON CONFLICT ... WHERE excluded.seq >= session_projections.seq，
        避免并发乱序覆盖或主键冲突。
        """
        if seq is None:
            seq = self._allocate_seq(session_id)
        assigned = int(seq)
        payload = _dumps(value)
        now = _utcnow()
        with self._session() as s:
            stmt = sqlite_insert(SessionProjection).values(
                session_id=session_id,
                key=key,
                value_json=payload,
                seq=assigned,
                updated_at=now,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["session_id", "key"],
                set_={
                    "value_json": stmt.excluded.value_json,
                    "seq": stmt.excluded.seq,
                    "updated_at": stmt.excluded.updated_at,
                },
                where=(stmt.excluded.seq >= SessionProjection.seq),
            )
            s.execute(stmt)
            row = s.query(SessionProjection).filter(
                SessionProjection.session_id == session_id,
                SessionProjection.key == key,
            ).first()
            if row is not None:
                return {"key": row.key, "value": _loads(row.value_json), "seq": int(row.seq or 0)}
        return {"key": key, "value": _loads(payload), "seq": assigned}

# @link:block FnModulesDatabaseSessionProjectionsMaxSeq_d16908 = Structure
    def _max_seq(self, session_id: str) -> int:
        with self._session() as s:
            return int(s.query(func.max(SessionProjection.seq)).filter(
                SessionProjection.session_id == session_id
            ).scalar() or 0)

# @link:block FnModulesDatabaseSessionProjectionsAllocateSeq_c3f53e = Structure
    def _allocate_seq(self, session_id: str) -> int:
        """O(1) 申请一个严格大于该会话旧投影的 seq。"""
        current = self._max_seq(session_id)
        target = current + 1
        try:
            from modules.database.session_events import get_session_event_repo
            repo = get_session_event_repo()
            if hasattr(repo, "bump_seq_at_least"):
                return repo.bump_seq_at_least(session_id, target)
            seq = repo.next_seq(session_id)
            return max(seq, target)
        except (SQLAlchemyError, ImportError, OSError, RuntimeError) as e:
            logger.debug(f"[Projection] 申请 seq 失败，退回时间戳: {e}")
            import time
            return max(target, int(time.time() * 1000))

# @link:block FnModulesDatabaseSessionProjectionsGet_3707ee = Structure
    def get(self, session_id: str, key: str) -> Optional[Dict[str, Any]]:
        """读一个投影的当前值；不存在返回 None。"""
        with self._session() as s:
            row = s.query(SessionProjection).filter(
                SessionProjection.session_id == session_id,
                SessionProjection.key == key,
            ).first()
            if row is None:
                return None
            return {"key": row.key, "value": _loads(row.value_json), "seq": int(row.seq or 0)}

# @link:block FnModulesDatabaseSessionProjectionsAll_3fc859 = Structure
    def all(self, session_id: str) -> Dict[str, Dict[str, Any]]:
        """读该会话的全部投影：key → {key, value, seq}。"""
        with self._session() as s:
            rows = s.query(SessionProjection).filter(
                SessionProjection.session_id == session_id,
            ).all()
            return {
                row.key: {"key": row.key, "value": _loads(row.value_json), "seq": int(row.seq or 0)}
                for row in rows
            }

# @link:block FnModulesDatabaseSessionProjectionsListFrames_dbc4a8 = Structure
    def list_frames(self, session_id: str) -> List[Dict[str, Any]]:
        """按 seq 升序返回投影帧（同 WS `session_projection` 的 data 形状）。"""
        frames = list(self.all(session_id).values())
        frames.sort(key=lambda f: f["seq"])
        return frames

# @link:block FnModulesDatabaseSessionProjectionsClear_b20055 = Structure
    def clear(self, session_id: str) -> int:
        """删除会话全部投影（会话删除时调用），返回删除条数。"""
        try:
            with self._session() as s:
                return int(s.query(SessionProjection).filter(
                    SessionProjection.session_id == session_id
                ).delete(synchronize_session=False) or 0)
        except (TypeError, ValueError) as e:
            logger.warning("[Projection] 清理返回值无效 session=%s (%s)", session_id, type(e).__name__)
            return 0
        except (SQLAlchemyError, OSError, RuntimeError) as e:
            logger.warning(f"[Projection] 清理投影失败，旧快照可能复活 session={session_id}: {e}", exc_info=True)
            return 0


# @link:block FnModulesDatabaseSessionProjectionsNextSeq_31d45e = Structure
def _next_seq(session_id: str) -> int:
    """申请一个 seq（与事件共用序号空间；仓储不可用时退回时间戳，保证单调）"""
    try:
        from modules.database.session_events import get_session_event_repo
        return get_session_event_repo().next_seq(session_id)
    except (SQLAlchemyError, ImportError, OSError, RuntimeError) as e:
        logger.debug(f"[Projection] 申请 seq 失败，退回时间戳: {e}")
        import time
        return int(time.time() * 1000)


# @link:block FnModulesDatabaseSessionProjectionsDumps_d04733 = Structure
def _dumps(value: Any) -> str:
    try:
        payload = json.dumps(value if value is not None else {}, ensure_ascii=False, default=str)
    except (json.JSONDecodeError, TypeError, ValueError) as e:
        logger.warning(f"[Projection] 投影值无法序列化，已存占位符: {e}")
        payload = json.dumps({"_unserializable": str(value)[:500]}, ensure_ascii=False)
    if len(payload) > _MAX_VALUE_CHARS:
        return json.dumps(
            {"_truncated": True, "_preview": payload[: max(0, _MAX_VALUE_CHARS - 200)]},
            ensure_ascii=False,
        )
    return payload


# @link:block FnModulesDatabaseSessionProjectionsLoads_1ca36d = Structure
def _loads(raw: Any) -> Any:
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}


_projection_repo: Optional[ProjectionRepository] = None
_projection_repo_lock = threading.Lock()


# @link:block FnModulesDatabaseSessionProjectionsGetProjectionRepo_3707a6 = Structure
def get_projection_repo() -> ProjectionRepository:
    """端口优先取会话投影仓储：接管 ``projection_repo`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_projection_repo`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("projection_repo")
    if factory is None:
        return _default_projection_repo()
    return factory()


# @link:block FnModulesDatabaseSessionProjectionsDefaultProjectionRepo_7da76f = Structure
def _default_projection_repo() -> ProjectionRepository:
    """获取全局 ProjectionRepository 单例"""
    global _projection_repo
    if _projection_repo is None:
        with _projection_repo_lock:
            if _projection_repo is None:
                _projection_repo = ProjectionRepository()
    return _projection_repo


# @link:block FnModulesDatabaseSessionProjectionsResetProjectionRepo_52dfe0 = Structure
def reset_projection_repo() -> None:
    """测试用：重置单例"""
    global _projection_repo
    with _projection_repo_lock:
        _projection_repo = None
