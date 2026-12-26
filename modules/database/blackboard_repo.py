"""黑板协作观察持久化 — 落库追溯 + 历史查询

agent 的 CognitiveBlackboard 内存仅保留 MAX_OBSERVATIONS(200) 条（优先新），
溢出清理的旧观察通过本模块写入 blackboard_observations 表，供追溯与历史查询。
"""
import json
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
from sqlalchemy.exc import SQLAlchemyError

from modules.database.connection import get_db_manager
from modules.database.chat_models import BlackboardObservation, BlackboardSnapshotRecord
from utils.logger import setup_logger

logger = setup_logger("blackboard_repo")


# @link:block DbSave
def save_blackboard(state: Dict[str, Any]) -> bool:
    """按 (session_id, blackboard_id) 持久化整块黑板状态（upsert，失败不阻塞）"""
    try:
        session_id = state.get("session_id", "")
        blackboard_id = state.get("blackboard_id", "")
        if not session_id or not blackboard_id:
            return False
        db = get_db_manager()
        with db.get_session() as s:
            existing = s.query(BlackboardSnapshotRecord).filter_by(
                session_id=session_id, blackboard_id=blackboard_id
            ).first()
            snapshot_json = json.dumps(state, ensure_ascii=False, default=str)
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            if existing:
                existing.snapshot_json = snapshot_json
                existing.turn_id = state.get("turn_id", "") or existing.turn_id
                existing.updated_at = now
            else:
                s.add(BlackboardSnapshotRecord(
                    session_id=session_id,
                    blackboard_id=blackboard_id,
                    turn_id=state.get("turn_id", ""),
                    snapshot_json=snapshot_json,
                    updated_at=now,
                ))
        return True
    except (SQLAlchemyError, OSError, RuntimeError, ValueError) as e:
        logger.warning(
            f"[blackboard_repo] 黑板快照落库失败 session={state.get('session_id', '')} "
            f"bb={state.get('blackboard_id', '')}: {e}", exc_info=True,
        )
        return False


# @link:block DbQuery = Retrieve
def load_blackboard(session_id: str, blackboard_id: str) -> Optional[Dict[str, Any]]:
    """按 (session_id, blackboard_id) 读取黑板快照"""
    try:
        db = get_db_manager()
        with db.get_session() as s:
            row = (
                s.query(BlackboardSnapshotRecord)
                .filter_by(session_id=session_id, blackboard_id=blackboard_id)
                .order_by(BlackboardSnapshotRecord.updated_at.desc())
                .first()
            )
            if not row:
                return None
            return json.loads(row.snapshot_json or "{}")
    except (SQLAlchemyError, OSError, RuntimeError, ValueError) as e:
        logger.debug(f"[blackboard_repo] 黑板快照读取失败: {e}")
        return None


# @link:block FnModulesDatabaseBlackboardRepoLoadLatestBlackboard_2eea93 = Structure
def load_latest_blackboard(
    session_id: str,
    exclude_blackboard_id: str = "",
) -> Optional[Dict[str, Any]]:
    """读取指定会话最近更新的黑板快照（用于中断兜底或跨轮回查上一轮黑板）"""
    try:
        db = get_db_manager()
        with db.get_session() as s:
            q = s.query(BlackboardSnapshotRecord).filter_by(session_id=session_id)
            if exclude_blackboard_id:
                q = q.filter(BlackboardSnapshotRecord.blackboard_id != exclude_blackboard_id)
            row = q.order_by(BlackboardSnapshotRecord.updated_at.desc()).first()
            if not row:
                return None
            return json.loads(row.snapshot_json or "{}")
    except (SQLAlchemyError, OSError, RuntimeError, ValueError) as e:
        logger.debug(f"[blackboard_repo] 读取最新黑板快照失败: {e}")
        return None


# @link:block FnModulesDatabaseBlackboardRepoSaveObservation_bbf360 = Structure
def save_observation(session_id: str, obs) -> bool:
    """将一条黑板 Observation 落库（失败不阻塞，仅记录）"""
    try:
        created = getattr(obs, "created_at", None)
        if isinstance(created, (int, float)) and created:
            created_dt = datetime.fromtimestamp(created, tz=timezone.utc).replace(tzinfo=None)
        else:
            created_dt = datetime.now(timezone.utc).replace(tzinfo=None)
        row = BlackboardObservation(
            session_id=session_id,
            observation_id=getattr(obs, "observation_id", "") or "",
            tier=getattr(obs, "tier", "") or "",
            content=getattr(obs, "content", "") or "",
            created_at=created_dt,
            metadata_json=json.dumps(getattr(obs, "metadata", {}) or {}, ensure_ascii=False),
        )
        db = get_db_manager()
        with db.get_session() as s:
            s.add(row)
        return True
    except (TypeError, ValueError, OverflowError) as e:
        logger.warning("[blackboard_repo] 观察数据无效，未写入 session=%s (%s)", session_id, type(e).__name__)
        return False
    except (SQLAlchemyError, OSError, RuntimeError) as e:
        logger.warning(f"[blackboard_repo] 观察落库失败 session={session_id}: {e}", exc_info=True)
        return False


# @link:block DbQueryObs = Guard · Retrieve
def query_observations(
    session_id: str = "",
    query: str = "",
    start: str = "",
    end: str = "",
    limit: int = 50,
    tier: str = "",
) -> List[Dict[str, Any]]:
    """按条件查询黑板协作观察（内存溢出清理后仍可追溯）"""
    try:
        db = get_db_manager()
        with db.get_session() as s:
            q = s.query(BlackboardObservation)
            if session_id:
                q = q.filter(BlackboardObservation.session_id == session_id)
            if tier:
                q = q.filter(BlackboardObservation.tier == tier)
            if start:
                try:
                    q = q.filter(BlackboardObservation.created_at >= datetime.fromisoformat(start))
                except (ValueError, TypeError, OverflowError, OSError) as _swallowed_err:
                    logger.debug(f"[query_observations] ignored Exception: {_swallowed_err}")
            if end:
                try:
                    q = q.filter(BlackboardObservation.created_at <= datetime.fromisoformat(end))
                except (ValueError, TypeError, OverflowError, OSError) as _swallowed_err:
                    logger.debug(f"[query_observations] ignored Exception: {_swallowed_err}")
            if query:
                q = q.filter(BlackboardObservation.content.like(f"%{query}%"))
            rows = q.order_by(BlackboardObservation.created_at.desc()).limit(limit).all()
            return [{
                "session_id": r.session_id,
                "observation_id": r.observation_id,
                "tier": r.tier,
                "content": r.content,
                "created_at": r.created_at.isoformat() if r.created_at else "",
                "metadata": json.loads(r.metadata_json or "{}"),
            } for r in rows]
    except (SQLAlchemyError, OSError, RuntimeError, ValueError) as e:
        logger.debug(f"[blackboard_repo] 查询观察失败: {e}")
        return []
