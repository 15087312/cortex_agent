"""
会话持久化仓库 — 读写 SQLite
提供会话和消息的 CRUD 操作，供 api_stream.py 调用。
"""
from datetime import datetime, timedelta, timezone


# @link:block FnModulesDatabaseSessionRepoUtcnow_0e3324 = Structure
def _utcnow():
    """naive UTC now（替代弃用的 datetime.utcnow）"""
    return datetime.now(timezone.utc).replace(tzinfo=None)
from typing import List, Optional, Dict, Any
from sqlalchemy import and_, case, desc, func, or_
from sqlalchemy.exc import SQLAlchemyError

from modules.database.connection import get_db_manager
from modules.database.chat_models import (
    ChatSession, ChatMessage, SessionContextSummary, MemoryExtractState,
)
from utils.logger import setup_logger

logger = setup_logger("session_repo")


class SessionRepository:
    """会话持久化仓库"""

# @link:block FnModulesDatabaseSessionRepoInit_679702 = Structure
    def __init__(self):
        self._db = get_db_manager()

# @link:block FnModulesDatabaseSessionRepoSession_f4c533 = Structure
    def _session(self):
        return self._db.get_session()

# @link:block FnModulesDatabaseSessionRepoMessageDict_c8bb50 = Structure
    @staticmethod
    def _message_dict(r: ChatMessage) -> Dict[str, Any]:
        """消息行 → 前端/上下文通用字典（统一分页与增量读取的字段口径）"""
        return {
            "id": r.id,
            "role": r.role,
            "content": r.content,
            "created_at": r.created_at.isoformat() if r.created_at else "",
            "round_num": r.round_num,
            "tier": r.tier,
            "metadata": SessionRepository._parse_metadata(r.metadata_json),
        }

    # ── 记忆提炼计数（按 owner_id 累计消息数，达阈值才总结） ──

# @link:block FnModulesDatabaseSessionRepoGetMemMessagesForOwner_c0254b = Structure
    def get_mem_messages_for_owner(self, owner_id: str, after_message_id: str = "",
                                   limit: int = 1000) -> List[Dict[str, Any]]:
        """跨会话读取某 owner 的新增消息（按 metadata.identity_name 归属）。

        在 SQLite 中先过滤身份和水位线，再取最早的一页。畸形元数据不参与匹配。
        """
        if not owner_id.strip():
            return []
        with self._session() as s:
            metadata = case(
                (func.json_valid(ChatMessage.metadata_json) == 1, ChatMessage.metadata_json),
                else_="{}",
            )
            query = s.query(ChatMessage).filter(func.json_extract(metadata, "$.identity_name") == owner_id)
            if after_message_id:
                anchor = query.filter(ChatMessage.id == after_message_id).first()
                if anchor:
                    query = query.filter(or_(
                        ChatMessage.created_at > anchor.created_at,
                        and_(ChatMessage.created_at == anchor.created_at, ChatMessage.id > after_message_id),
                    ))
                else:
                    state_row = s.query(MemoryExtractState).filter_by(owner_id=owner_id).first()
                    if (
                        state_row
                        and (state_row.last_message_id or "") == after_message_id
                        and state_row.last_message_created_at is not None
                    ):
                        query = query.filter(or_(
                            ChatMessage.created_at > state_row.last_message_created_at,
                            and_(
                                ChatMessage.created_at == state_row.last_message_created_at,
                                ChatMessage.id > after_message_id,
                            ),
                        ))
            query = query.order_by(ChatMessage.created_at, ChatMessage.id)
            if limit > 0:
                query = query.limit(limit)
            return [{**self._message_dict(r), "session_id": r.session_id} for r in query]

    def pending_memory_owners(self, threshold: int) -> list[str]:
        """不扫描聊天正文，只读取达到阈值的身份。"""
        with self._session() as s:
            rows = s.query(MemoryExtractState.owner_id).filter(
                MemoryExtractState.pending_count >= threshold
            ).order_by(MemoryExtractState.owner_id)
            return [owner for owner, in rows if owner]

# @link:block FnModulesDatabaseSessionRepoGetMemoryExtractState_cd7863 = Structure
    def get_memory_extract_state(self, owner_id: str) -> Dict[str, Any]:
        """读取 owner 的提炼计数状态（不存在返回默认）。"""
        with self._session() as s:
            row = s.query(MemoryExtractState).filter_by(owner_id=owner_id).first()
            if not row:
                return {"owner_id": owner_id, "pending_count": 0,
                        "last_message_id": "", "last_message_created_at": None,
                        "last_counted_id": "", "last_extract_time": None}
            return {
                "owner_id": row.owner_id,
                "pending_count": int(row.pending_count or 0),
                "last_message_id": row.last_message_id or "",
                "last_message_created_at": row.last_message_created_at,
                "last_counted_id": row.last_counted_id or "",
                "last_extract_time": row.last_extract_time,
            }

# @link:block FnModulesDatabaseSessionRepoBumpMemoryExtractCount_72740a = Structure
    def bump_memory_extract_count(self, owner_id: str, count: int,
                                  counted_message_id: str = "") -> int:
        """增加 owner 的待总结消息数。

        counted_message_id 用于去重（同一消息重复触发不重复计数）；总结水位线
        last_message_id 由 reset_memory_extract_count 在总结后推进。
        """
        with self._session() as s:
            s.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = s.query(MemoryExtractState).filter_by(owner_id=owner_id).first()
            if not row:
                row = MemoryExtractState(owner_id=owner_id, pending_count=0)
                s.add(row)
            # 同一消息 id 重复调用不重复计数
            if counted_message_id and counted_message_id == (row.last_counted_id or ""):
                return int(row.pending_count or 0)
            row.pending_count = int(row.pending_count or 0) + count
            if counted_message_id:
                row.last_counted_id = counted_message_id
            row.updated_at = _utcnow()
            s.flush()
            return int(row.pending_count or 0)

# @link:block FnModulesDatabaseSessionRepoResetMemoryExtractCount_a6f787 = Structure
    def reset_memory_extract_count(self, owner_id: str, last_message_id: str = "",
                                   *, processed: int | None = None, expected_anchor: str | None = None) -> bool:
        """提交已处理的消息页，拒绝迟到的重复提交，保留提炼期间新增的计数。"""
        with self._session() as s:
            s.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = s.query(MemoryExtractState).filter_by(owner_id=owner_id).first()
            if not row or (expected_anchor is not None and (row.last_message_id or "") != expected_anchor):
                return False
            row.pending_count = 0 if processed is None else max(0, (row.pending_count or 0) - processed)
            if last_message_id:
                anchor_ts = s.query(ChatMessage.created_at).filter(ChatMessage.id == last_message_id).scalar()
                row.last_message_id = last_message_id
                row.last_message_created_at = (
                    anchor_ts if anchor_ts is not None else (row.last_message_created_at or _utcnow())
                )
            row.last_extract_time = _utcnow()
            row.updated_at = _utcnow()
            return True

    # ── 会话 ──

# @link:block FnModulesDatabaseSessionRepoCreateSession_a9cd53 = Structure
    def create_session(self, session_id: str, execution_mode: str = "edit") -> None:
        """创建会话记录（幂等）"""
        with self._session() as s:
            existing = s.query(ChatSession).filter_by(session_id=session_id).first()
            if existing:
                existing.last_active = _utcnow()
                existing.is_active = True
            else:
                s.add(ChatSession(
                    session_id=session_id,
                    execution_mode=execution_mode,
                ))

# @link:block FnModulesDatabaseSessionRepoTouchSession_f69efa = Structure
    def touch_session(self, session_id: str) -> None:
        """更新会话最后活跃时间"""
        with self._session() as s:
            row = s.query(ChatSession).filter_by(session_id=session_id).first()
            if row:
                row.last_active = _utcnow()

# @link:block FnModulesDatabaseSessionRepoCloseSession_e0b084 = Structure
    def close_session(self, session_id: str) -> None:
        """标记会话为非活跃"""
        with self._session() as s:
            row = s.query(ChatSession).filter_by(session_id=session_id).first()
            if row:
                row.is_active = False

# @link:block FnModulesDatabaseSessionRepoSetSessionTitle_66f8fe = Structure
    def set_session_title(self, session_id: str, title: str) -> None:
        """设置会话标题（覆盖旧标题，支持重命名）"""
        with self._session() as s:
            row = s.query(ChatSession).filter_by(session_id=session_id).first()
            if row:
                row.title = (title or "")[:200]

# @link:block FnModulesDatabaseSessionRepoGetSessionMetadata_3be647 = Structure
    def get_session_metadata(self, session_id: str) -> dict:
        """读取会话 metadata_json（不存在返回 {}）"""
        import json as _json
        with self._session() as s:
            row = s.query(ChatSession).filter_by(session_id=session_id).first()
            if not row:
                return {}
            try:
                return _json.loads(row.metadata_json or "{}")
            except Exception:
                return {}

# @link:block FnModulesDatabaseSessionRepoSetSessionMetadata_a390c2 = Structure
    def set_session_metadata(self, session_id: str, metadata: dict) -> bool:
        """覆盖写入会话 metadata_json（合并写，保留其他键）"""
        import json as _json
        with self._session() as s:
            row = s.query(ChatSession).filter_by(session_id=session_id).first()
            if not row:
                return False
            current = {}
            try:
                current = _json.loads(row.metadata_json or "{}")
            except Exception:
                current = {}
            current.update(metadata or {})
            row.metadata_json = _json.dumps(current, ensure_ascii=False)
            return True

# @link:block FnModulesDatabaseSessionRepoGetScheduledTasks_8a86e2 = Structure
    def get_scheduled_tasks(self, session_id: str) -> dict:
        """读取会话的定时任务配置（未配置返回 {"tasks": []}）"""
        meta = self.get_session_metadata(session_id)
        cfg = meta.get("scheduled_tasks") or {}
        return cfg if isinstance(cfg, dict) else {"tasks": []}

# @link:block FnModulesDatabaseSessionRepoSetScheduledTasks_5889ab = Structure
    def set_scheduled_tasks(self, session_id: str, config: dict) -> bool:
        """写入会话的定时任务配置 {"tasks": [{"id","time","enabled","action","prompt"}]}"""
        if not isinstance(config, dict):
            config = {"tasks": []}
        config.setdefault("tasks", [])
        return self.set_session_metadata(session_id, {"scheduled_tasks": config})

# @link:block FnModulesDatabaseSessionRepoParseMetadata_6675eb = Structure
    @staticmethod
    def _parse_metadata(metadata_json) -> dict:
        import json as _json
        try:
            return _json.loads(metadata_json or "{}")
        except Exception:
            return {}

# @link:block FnModulesDatabaseSessionRepoGetAllSessions_99c718 = Structure
    def get_all_sessions(self, limit: int = 50) -> List[Dict[str, Any]]:
        """获取所有会话（按最后活跃时间倒序）"""
        with self._session() as s:
            rows = s.query(ChatSession).order_by(desc(ChatSession.last_active)).limit(limit).all()
            return [{
                "session_id": r.session_id,
                "title": r.title,
                "created_at": r.created_at.isoformat() if r.created_at else "",
                "last_active": r.last_active.isoformat() if r.last_active else "",
                "message_count": r.message_count,
                "is_active": r.is_active,
                "execution_mode": r.execution_mode,
                "metadata": self._parse_metadata(r.metadata_json),
            } for r in rows]

# @link:block FnModulesDatabaseSessionRepoGetActiveSessions_019072 = Structure
    def get_active_sessions(self) -> List[Dict[str, Any]]:
        """获取活跃会话"""
        with self._session() as s:
            rows = s.query(ChatSession).filter_by(is_active=True).order_by(
                desc(ChatSession.last_active)
            ).all()
            return [{
                "session_id": r.session_id,
                "title": r.title,
                "created_at": r.created_at.isoformat() if r.created_at else "",
                "last_active": r.last_active.isoformat() if r.last_active else "",
                "message_count": r.message_count,
                "execution_mode": r.execution_mode,
            } for r in rows]

    # ── 消息 ──

# @link:block FnModulesDatabaseSessionRepoSaveMessage_1bde5d = Structure
    def save_message(self, session_id: str, role: str, content: str,
                     round_num: int = 0, tier: str = "", metadata: dict = None) -> str:
        """保存单条消息，返回消息 ID"""
        if not content or not content.strip():
            return ""
        import json as _json
        is_dialog = (role or "").lower() not in ("thought", "process", "mental")
        with self._session() as s:
            msg = ChatMessage(
                session_id=session_id,
                role=role,
                # 对话是分块摘要的唯一原文来源。仅内部过程轨迹保留长度上限。
                content=content if is_dialog else content[:50000],
                round_num=round_num,
                tier=tier,
                metadata_json=_json.dumps(metadata or {}, ensure_ascii=False),
            )
            s.add(msg)
            s.flush()  # 立即生成 msg.id
            # 更新会话消息计数和标题（思考/过程轨迹不计入消息数）
            session_row = s.query(ChatSession).filter_by(session_id=session_id).first()
            if session_row:
                if is_dialog:
                    session_row.message_count += 1
                session_row.last_active = _utcnow()
                if role == "user" and not session_row.title:
                    session_row.title = content[:200]
            return msg.id

# @link:block FnModulesDatabaseSessionRepoDeleteMessage_e7160a = Structure
    def delete_message(self, session_id: str, message_id: str,
                       include_thoughts: bool = False) -> bool:
        """删除单条消息（同步更新会话消息计数）。

        include_thoughts=True 且目标为 AI 消息（非 user）时，
        同步删除该轮的关联思考过程（thought/process/mental），避免删除对话后
        思考步骤在库中无限累积。
        同轮判定：目标行与它之前最近一条非思考行之间的全部思考行。
        """
        with self._session() as s:
            msg = s.query(ChatMessage).filter_by(
                session_id=session_id, id=message_id
            ).first()
            if not msg:
                return False
            removed_extra = 0
            if include_thoughts and (msg.role or "").lower() != "user":
                # 轮次起点：目标之前最近一条非思考消息（含 id 决胜，处理同秒写入）
                prev = (
                    s.query(ChatMessage)
                    .filter(
                        ChatMessage.session_id == session_id,
                        ChatMessage.id != message_id,
                        ChatMessage.role.notin_(("thought", "process", "mental")),
                        or_(
                            ChatMessage.created_at < msg.created_at,
                            and_(
                                ChatMessage.created_at == msg.created_at,
                                ChatMessage.id < message_id,
                            ),
                        ),
                    )
                    .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
                    .first()
                )
                cond = ChatMessage.session_id == session_id
                if prev is not None:
                    cond = and_(
                        cond,
                        or_(
                            ChatMessage.created_at > prev.created_at,
                            and_(
                                ChatMessage.created_at == prev.created_at,
                                ChatMessage.id > prev.id,
                            ),
                        ),
                    )
                cond = and_(
                    cond,
                    ChatMessage.id != message_id,
                    ChatMessage.role.in_(("thought", "process", "mental")),
                    or_(
                        ChatMessage.created_at < msg.created_at,
                        and_(
                            ChatMessage.created_at == msg.created_at,
                            ChatMessage.id < message_id,
                        ),
                    ),
                )
                removed_extra = s.query(ChatMessage).filter(cond).delete(
                    synchronize_session=False
                )
            s.delete(msg)
            # 对话内容被删除 → 滚动摘要失效（thought/process/mental 不影响模型上下文与消息计数）
            is_dialog = (msg.role or "").lower() not in ("thought", "process", "mental")
            if is_dialog:
                self._clear_context_summary_in_session(s, session_id)
            session_row = s.query(ChatSession).filter_by(session_id=session_id).first()
            if session_row:
                if is_dialog:
                    session_row.message_count = max(0, session_row.message_count - 1)
                session_row.last_active = _utcnow()
            return True

# @link:block FnModulesDatabaseSessionRepoClearMessages_a15e99 = Structure
    def clear_messages(self, session_id: str) -> int:
        """清空会话全部消息（保留会话本身），返回删除条数"""
        with self._session() as s:
            count = s.query(ChatMessage).filter_by(session_id=session_id).delete()
            self._clear_context_summary_in_session(s, session_id)
            session_row = s.query(ChatSession).filter_by(session_id=session_id).first()
            if session_row:
                session_row.message_count = 0
                session_row.last_active = _utcnow()
            return count

# @link:block FnModulesDatabaseSessionRepoUpdateMessage_3b4854 = Structure
    def update_message(self, session_id: str, message_id: str, content: str) -> bool:
        """修改单条消息内容"""
        if not content or not content.strip():
            return False
        with self._session() as s:
            msg = s.query(ChatMessage).filter_by(
                session_id=session_id, id=message_id
            ).first()
            if not msg:
                return False
            is_dialog = (msg.role or "").lower() not in ("thought", "process", "mental")
            msg.content = content if is_dialog else content[:50000]
            # 对话内容被编辑 → 已有摘要可能包含旧文本，必须失效重建
            if is_dialog:
                self._clear_context_summary_in_session(s, session_id)
            session_row = s.query(ChatSession).filter_by(session_id=session_id).first()
            if session_row:
                session_row.last_active = _utcnow()
            return True

# @link:block FnModulesDatabaseSessionRepoGetMessages_72aaf5 = Structure
    def get_messages(self, session_id: str, limit: int = 100,
                     before_id: str = None,
                     exclude_roles: Optional[tuple] = None,
                     include_delegation: bool = False,
                     include_reasoning: bool = False) -> List[Dict[str, Any]]:
        """获取会话消息（按时间正序返回）

        无 before_id：返回【最近】limit 条（首屏，必须倒序取再反转，
        否则拿到最旧的 N 条，长会话会看不到最新对话）。
        带 before_id：返回严格早于该条消息的一页（前端上滑分页加载更早历史）。
        exclude_roles：可选排除角色（如 ("thought",)），在 SQL LIMIT 前过滤，避免轨迹挤占消息分页窗口。
        include_delegation：配合 exclude_roles 使用，保留任务分配/委托对话与上下级最终回复
        （entry_type="response" 或含【委托】/【创建主管】/【主管异常】），使会话内可可视化还原协作过程。
        include_reasoning：配合 exclude_roles 使用，保留主模型（tier="large" 或空 tier）的真实深度思考
        （metadata.source="reasoning"）以及调用工具前的中间正文（metadata.entry_type="interim"），
        使刷新/切换会话后仍可查看思考过程与中途消息，且不放行主管/专家大量推理挤占分页窗口。

        排序用 (created_at, id) 二级键，保证同一微秒内写入的多行也有确定顺序，
        分页边界不会因排序不稳定而重复/漏条。
        """
        try:
            # 不能按前端分页的 500 上限截断：上下文历史读取需要 MAX_HISTORY_SCAN(2000)
            limit = max(1, min(int(limit), 5000))
        except (TypeError, ValueError):
            limit = 100
        with self._session() as s:
            q = s.query(ChatMessage).filter_by(session_id=session_id)
            if exclude_roles:
                base_cond = ChatMessage.role.notin_(tuple(exclude_roles))
                keep_conds = [base_cond]
                if include_delegation:
                    keep_conds.extend([
                        ChatMessage.metadata_json.like('%"entry_type": "response"%'),
                        ChatMessage.metadata_json.like('%"entry_type":"response"%'),
                        ChatMessage.content.like('%【委托】%'),
                        ChatMessage.content.like('%【创建主管】%'),
                        ChatMessage.content.like('%【主管异常】%'),
                    ])
                if include_reasoning:
                    metadata = case(
                        (func.json_valid(ChatMessage.metadata_json) == 1, ChatMessage.metadata_json),
                        else_="{}",
                    )
                    keep_conds.append(and_(
                        or_(
                            ChatMessage.tier == "large",
                            ChatMessage.tier == "",
                            ChatMessage.tier.is_(None),
                        ),
                        or_(
                            func.json_extract(metadata, "$.source") == "reasoning",
                            func.json_extract(metadata, "$.entry_type") == "interim",
                        ),
                    ))
                q = q.filter(or_(*keep_conds)) if len(keep_conds) > 1 else q.filter(base_cond)
            if before_id:
                anchor = s.query(ChatMessage).filter_by(
                    session_id=session_id, id=before_id
                ).first()
                if not anchor:
                    # 锚点被删（或非法）→ 当作没有更早消息，避免前端无限重试
                    return []
                q = q.filter(or_(
                    ChatMessage.created_at < anchor.created_at,
                    and_(
                        ChatMessage.created_at == anchor.created_at,
                        ChatMessage.id < anchor.id,
                    ),
                ))
            rows = q.order_by(
                desc(ChatMessage.created_at), desc(ChatMessage.id)
            ).limit(limit).all()
            rows.reverse()  # 正序
            return [self._message_dict(r) for r in rows]

    def latest_user_message(self, session_id: str) -> Dict[str, Any] | None:
        with self._session() as session:
            row = (
                session.query(ChatMessage).filter_by(session_id=session_id, role="user")
                .order_by(desc(ChatMessage.created_at), desc(ChatMessage.id)).first()
            )
            return self._message_dict(row) if row else None


# @link:block FnModulesDatabaseSessionRepoGetMessagesAfter_87b5fa = Structure
    def get_messages_after(self, session_id: str,
                           after_created_at=None,
                           after_id: str = "",
                           limit: int = 0) -> List[Dict[str, Any]]:
        """读取严格晚于水位线的消息（按时间正序）。

        用于滚动摘要复用：已浓缩进 summary 的历史不再重复读取，只取水位线之后
        的新消息。水位线用 (created_at, id) 二级键，和前端分页排序口径一致。

        limit=0 表示不截断：摘要水位线之后必须整段读入，否则“只取最新一页”
        会在水位线与最新页之间留下未总结的空洞，随后推进水位线会永久丢历史。
        """
        try:
            limit = max(0, min(int(limit), 100000))
        except (TypeError, ValueError):
            limit = 0
        if not session_id:
            return []
        with self._session() as s:
            q = s.query(ChatMessage).filter_by(session_id=session_id)
            anchor_dt = None
            if after_created_at:
                anchor_dt = after_created_at
                if isinstance(anchor_dt, str):
                    try:
                        anchor_dt = datetime.fromisoformat(anchor_dt)
                    except (TypeError, ValueError):
                        anchor_dt = None
            if anchor_dt is not None:
                cond = ChatMessage.created_at > anchor_dt
                if after_id:
                    cond = or_(
                        cond,
                        and_(
                            ChatMessage.created_at == anchor_dt,
                            ChatMessage.id > after_id,
                        ),
                    )
                q = q.filter(cond)
            elif after_id:
                anchor = s.query(ChatMessage).filter_by(
                    session_id=session_id, id=after_id
                ).first()
                if not anchor:
                    return []
                q = q.filter(or_(
                    ChatMessage.created_at > anchor.created_at,
                    and_(
                        ChatMessage.created_at == anchor.created_at,
                        ChatMessage.id > after_id,
                    ),
                ))
            q = q.order_by(
                ChatMessage.created_at.asc(), ChatMessage.id.asc()
            )
            if limit > 0:
                q = q.limit(limit)
            rows = q.all()
            return [self._message_dict(r) for r in rows]

    # ── 上下文滚动摘要（跨轮复用） ──

# @link:block FnModulesDatabaseSessionRepoGetContextSummary_74c980 = Structure
    def get_context_summary(self, session_id: str) -> Optional[Dict[str, Any]]:
        """读取会话的上下文滚动摘要与水位线；不存在返回 None。"""
        if not session_id:
            return None
        try:
            with self._session() as s:
                row = s.query(SessionContextSummary).filter_by(
                    session_id=session_id
                ).first()
                if not row:
                    return None
                return {
                    "session_id": row.session_id,
                    "summary": row.summary or "",
                    "summarized_until_id": row.summarized_until_id or "",
                    "summarized_until_created_at": (
                        row.summarized_until_created_at.isoformat()
                        if row.summarized_until_created_at else ""
                    ),
                    "mode": row.mode or "",
                    "context_window": row.context_window or 0,
                    "compress_ratio": row.compress_ratio or "",
                    "model_id": row.model_id or "",
                    "updated_at": row.updated_at.isoformat() if row.updated_at else "",
                }
        except (SQLAlchemyError, OSError) as e:
            logger.debug(f"[SessionRepo] 读取上下文摘要失败 (非致命): {e}")
            return None

    @staticmethod
    def _matches_summary_input(s, session_id: str, current, expected_base: tuple[str, str],
                               covered: list[tuple[str, str, str]], until_id: str, until_time) -> bool:
        """短写事务内核对摘要基线及按序的完整输入。模型推理期间不占用数据库锁。"""
        base_id, base_text = expected_base
        if current is None:
            if base_id or base_text:
                return False
        elif (current.summarized_until_id or "", current.summary.strip()) != (base_id, base_text.strip()):
            return False
        if not covered:
            return bool(current and base_id == until_id and current.summarized_until_created_at == until_time)
        if not until_id or covered[-1][0] != until_id or not until_time:
            return False
        rows = s.query(ChatMessage).filter_by(session_id=session_id)
        if base_id:
            anchor = rows.filter_by(id=base_id).first()
            if not anchor:
                return False
            rows = rows.filter(or_(
                ChatMessage.created_at > anchor.created_at,
                and_(ChatMessage.created_at == anchor.created_at, ChatMessage.id > base_id),
            ))
        rows = rows.filter(or_(
            ChatMessage.created_at < until_time,
            and_(ChatMessage.created_at == until_time, ChatMessage.id <= until_id),
        )).order_by(ChatMessage.created_at, ChatMessage.id)
        seen = 0
        for row in rows.yield_per(128):
            if row.role in ("thought", "process", "mental") or not (row.content or "").strip():
                continue
            role = str(row.role or "").strip().lower()
            role = role if role in ("user", "system") else "assistant" if role else "user"
            if seen >= len(covered) or covered[seen] != (row.id, role, row.content):
                return False
            if row.id == until_id and row.created_at != until_time:
                return False
            seen += 1
        return seen == len(covered)

# @link:block FnModulesDatabaseSessionRepoSaveContextSummary_fe26cc = Structure
    def save_context_summary(self, session_id: str, summary: str,
                             summarized_until_id: str = "",
                             summarized_until_created_at=None,
                             mode: str = "", context_window: int = 0,
                             compress_ratio: str = "", model_id: str = "", *,
                             expected_base: tuple[str, str] | None = None,
                             covered: list[tuple[str, str, str]] | None = None) -> bool:
        """Runner 提交时同时验证旧摘要、连续区间及每条原文，拒绝并发编辑后的过期结果。"""
        if not session_id or not (summary or "").strip():
            return False
        try:
            anchor_dt = summarized_until_created_at
            if isinstance(anchor_dt, str):
                try:
                    anchor_dt = datetime.fromisoformat(anchor_dt) if anchor_dt else None
                except (TypeError, ValueError):
                    anchor_dt = None
            with self._session() as s:
                if expected_base is not None:
                    s.connection().exec_driver_sql("BEGIN IMMEDIATE")
                row = s.query(SessionContextSummary).filter_by(
                    session_id=session_id
                ).first()
                if expected_base is not None and not self._matches_summary_input(
                    s, session_id, row, expected_base, covered or [], summarized_until_id, anchor_dt,
                ):
                    return False
                if row is None:
                    row = SessionContextSummary(session_id=session_id)
                    s.add(row)
                row.summary = summary.strip()
                row.summarized_until_id = summarized_until_id or ""
                row.summarized_until_created_at = anchor_dt
                row.mode = mode or ""
                row.context_window = int(context_window or 0)
                row.compress_ratio = str(compress_ratio or "")
                row.model_id = model_id or ""
                row.updated_at = _utcnow()
                return True
        except (SQLAlchemyError, OSError) as e:
            logger.warning(f"[SessionRepo] 保存上下文摘要失败 session={session_id}: {e}", exc_info=True)
            return False

# @link:block FnModulesDatabaseSessionRepoClearContextSummaryInSession_3a48cc = Structure
    # 随会话一并删除的派生数据表（均以 session_id 关联）。删会话却不清它们 = 用户以为删了、实际仍明文残留。
    _SESSION_DERIVED_TABLES = (
        "blackboard_observations",
        "blackboard_snapshots",
        "session_events",
        "session_projections",
        "context_snapshots",
    )

    def _purge_session_derived_in_session(self, s, session_id: str) -> None:
        from sqlalchemy import text
        for table in self._SESSION_DERIVED_TABLES:
            try:
                s.execute(text(f"DELETE FROM {table} WHERE session_id = :sid"), {"sid": session_id})
            except SQLAlchemyError as e:
                # 表可能尚未创建（按需建表），不应阻断会话删除
                logger.debug(f"[SessionRepo] 清理派生数据跳过 {table}: {e}")

    def _clear_context_summary_in_session(self, s, session_id: str) -> None:
        """在已打开的事务里清除摘要（供 update/delete 复用）。"""
        try:
            s.query(SessionContextSummary).filter_by(
                session_id=session_id
            ).delete(synchronize_session=False)
        except (SQLAlchemyError, OSError) as e:
            # 摘要没删掉会随下次 prompt 注入旧内容；删除/更新消息却仍报成功
            logger.warning(f"[SessionRepo] 清除上下文摘要失败 session={session_id}，旧摘要可能残留: {e}", exc_info=True)

    # ── 上下文真实请求快照（重启后可恢复） ──

    def _ensure_context_snapshot_table(self, s) -> None:
        from sqlalchemy import text as _text
        s.execute(_text(
            "CREATE TABLE IF NOT EXISTS context_snapshots ("
            "session_id TEXT PRIMARY KEY, "
            "payload_json TEXT NOT NULL, "
            "updated_at REAL NOT NULL"
            ")"
        ))

    def save_context_snapshot(self, session_id: str, snapshot: Dict[str, Any]) -> bool:
        """持久化最近一次真实 API 请求上下文快照（重启后不丢失）。"""
        if not session_id or not isinstance(snapshot, dict):
            return False
        import json as _json
        import time as _time
        from sqlalchemy import text as _text
        try:
            payload = _json.dumps(snapshot, ensure_ascii=False, default=str)
            with self._session() as s:
                self._ensure_context_snapshot_table(s)
                s.execute(
                    _text(
                        "INSERT INTO context_snapshots (session_id, payload_json, updated_at) "
                        "VALUES (:sid, :payload, :ts) "
                        "ON CONFLICT(session_id) DO UPDATE SET "
                        "payload_json = excluded.payload_json, "
                        "updated_at = excluded.updated_at"
                    ),
                    {"sid": session_id, "payload": payload, "ts": _time.time()},
                )
            return True
        except (SQLAlchemyError, OSError) as e:
            logger.debug(f"[SessionRepo] 保存上下文快照失败 (非致命): {e}")
            return False

    def get_context_snapshot(self, session_id: str) -> Optional[Dict[str, Any]]:
        """读取持久化的上下文快照；不存在或异常返回 None。"""
        if not session_id:
            return None
        import json as _json
        from sqlalchemy import text as _text
        try:
            with self._session() as s:
                self._ensure_context_snapshot_table(s)
                row = s.execute(
                    _text("SELECT payload_json FROM context_snapshots WHERE session_id = :sid"),
                    {"sid": session_id},
                ).fetchone()
                if not row or not row[0]:
                    return None
                data = _json.loads(row[0])
                return data if isinstance(data, dict) else None
        except (SQLAlchemyError, OSError) as e:
            logger.debug(f"[SessionRepo] 读取上下文快照失败 (非致命): {e}")
            return None

    def delete_context_snapshot(self, session_id: str) -> bool:
        """删除会话的持久化上下文快照。"""
        if not session_id:
            return False
        from sqlalchemy import text as _text
        try:
            with self._session() as s:
                self._ensure_context_snapshot_table(s)
                s.execute(
                    _text("DELETE FROM context_snapshots WHERE session_id = :sid"),
                    {"sid": session_id},
                )
            return True
        except (SQLAlchemyError, OSError) as e:
            logger.debug(f"[SessionRepo] 删除上下文快照失败 (非致命): {e}")
            return False

# @link:block FnModulesDatabaseSessionRepoGetRecentMessages_1f9e48 = Structure
    def get_recent_messages(self, session_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """获取最近 N 条消息（用于重连时恢复上下文）"""
        with self._session() as s:
            rows = s.query(ChatMessage).filter_by(
                session_id=session_id
            ).order_by(desc(ChatMessage.created_at), desc(ChatMessage.id)).limit(limit).all()
            rows.reverse()  # 正序
            return [self._message_dict(r) for r in rows]

# @link:block FnModulesDatabaseSessionRepoGetSessionSummary_b170cb = Structure
    def get_session_summary(self, session_id: str) -> Optional[Dict[str, Any]]:
        """获取会话摘要（元数据 + 最近消息）"""
        with self._session() as s:
            session_row = s.query(ChatSession).filter_by(session_id=session_id).first()
            if not session_row:
                return None
            return {
                "session_id": session_row.session_id,
                "title": session_row.title,
                "created_at": session_row.created_at.isoformat() if session_row.created_at else "",
                "last_active": session_row.last_active.isoformat() if session_row.last_active else "",
                "message_count": session_row.message_count,
                "is_active": session_row.is_active,
                "execution_mode": session_row.execution_mode,
            }

# @link:block FnModulesDatabaseSessionRepoDeleteSession_911c9e = Structure
    def delete_session(self, session_id: str) -> bool:
        """删除会话及其所有消息（含黑板观察/快照、事件日志、投影、上下文快照等派生数据）"""
        with self._session() as s:
            msg_count = s.query(ChatMessage).filter_by(session_id=session_id).delete()
            self._clear_context_summary_in_session(s, session_id)
            self._purge_session_derived_in_session(s, session_id)
            session_row = s.query(ChatSession).filter_by(session_id=session_id).first()
            if session_row:
                s.delete(session_row)
                logger.info(f"[SessionRepo] 删除会话: {session_id[:12]}... ({msg_count} 条消息)")
                return True
            return False

# @link:block FnModulesDatabaseSessionRepoDeleteEmptySessions_15bb9e = Structure
    def delete_empty_sessions(self, exclude_ids: Optional[List[str]] = None,
                              min_idle_minutes: int = 10) -> int:
        """自动清理没有任何消息（0 对话）的空会话

        新建后从未发过消息的会话会残留占位，这里批量删除。
        - exclude_ids: 明确需要保留的会话 ID（如当前有活跃 WebSocket/SSE 出口的会话）
        - min_idle_minutes: 只删除超过该时长未活动的空会话（最近创建/使用中的保留）

        Returns:
            删除的空会话数量
        """
        from datetime import timedelta
        exclude = set(exclude_ids or [])
        cutoff = _utcnow() - timedelta(minutes=max(0, min_idle_minutes))
        with self._session() as s:
            rows = s.query(ChatSession).filter(ChatSession.message_count == 0).all()
            deleted = 0
            for row in rows:
                if row.session_id in exclude:
                    continue
                # voice_* 是语音指令处理器每次启动创建的残留专用会话，无消息立即清
                is_voice = row.session_id.startswith("voice_")
                if not is_voice and row.last_active and row.last_active > cutoff:
                    continue  # 最近还在活跃，可能正被使用
                self._clear_context_summary_in_session(s, row.session_id)
                self._purge_session_derived_in_session(s, row.session_id)
                s.delete(row)
                deleted += 1
            if deleted:
                logger.info(f"[SessionRepo] 自动清理 {deleted} 个空会话（voice 残留/闲置超 {min_idle_minutes} 分钟）")
            return deleted

# @link:block FnModulesDatabaseSessionRepoCopyMessagesToSession_16c40d = Structure
    def copy_messages_to_session(self, source_id: str, target_id: str) -> int:
        """将源会话的所有消息复制到目标会话，返回复制条数"""
        with self._session() as s:
            source_msgs = s.query(ChatMessage).filter_by(
                session_id=source_id
            ).order_by(ChatMessage.created_at).all()
            if not source_msgs:
                return 0
            for msg in source_msgs:
                s.add(ChatMessage(
                    session_id=target_id,
                    role=msg.role,
                    content=msg.content,
                    round_num=msg.round_num,
                    tier=msg.tier,
                    metadata_json=msg.metadata_json,
                ))
            # 目标会话的旧摘要不适用于新复制的历史
            self._clear_context_summary_in_session(s, target_id)
            # 更新目标会话的消息计数（累加而非覆盖，避免目标已有消息时计数失真）
            target_session = s.query(ChatSession).filter_by(session_id=target_id).first()
            if target_session:
                target_session.message_count = int(target_session.message_count or 0) + len(source_msgs)
            logger.info(f"[SessionRepo] 复制 {len(source_msgs)} 条消息: {source_id[:12]} → {target_id[:12]}")
            return len(source_msgs)


# 全局单例
_session_repo: Optional[SessionRepository] = None


# @link:block FnModulesDatabaseSessionRepoGetSessionRepo_72d9c7 = Structure
def get_session_repo() -> SessionRepository:
    """端口优先取会话仓储：接管 ``session_repo`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册的
    provider 必须是 ``_default_session_repo`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("session_repo")
    if factory is None:
        return _default_session_repo()
    return factory()


# @link:block FnModulesDatabaseSessionRepoDefaultSessionRepo_f5dbfe = Structure
def _default_session_repo() -> SessionRepository:
    global _session_repo
    if _session_repo is None:
        _session_repo = SessionRepository()
    return _session_repo
