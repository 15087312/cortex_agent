"""
会话持久化模型 — SQLite 存储对话历史

允许前端断线重连后恢复上下文，跨设备查看历史会话。
"""
from datetime import datetime, timezone
from sqlalchemy import Column, String, Text, Integer, DateTime, Boolean, Index
import uuid

from .connection import Base


# @link:block CovModulesDatabaseChatModelsUtcnowDefault = Emit
def _utcnow_default():
    """naive UTC now（替代弃用的 datetime.utcnow）"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ChatSession(Base):
    """会话元数据"""
    __tablename__ = "chat_sessions"

    id = Column(String(100), primary_key=True, default=lambda: f"ses_{uuid.uuid4().hex[:12]}")
    session_id = Column(String(100), nullable=False, unique=True, index=True)
    title = Column(String(200), default="")  # 首条用户消息作为标题
    created_at = Column(DateTime, default=_utcnow_default)
    last_active = Column(DateTime, default=_utcnow_default)
    message_count = Column(Integer, default=0)
    is_active = Column(Boolean, default=True, index=True)
    execution_mode = Column(String(20), default="edit")
    metadata_json = Column(Text, default="{}")

    __table_args__ = (
        Index("ix_chat_sessions_last_active", "last_active"),
    )


class ChatMessage(Base):
    """单条对话消息"""
    __tablename__ = "chat_messages"

    id = Column(String(100), primary_key=True, default=lambda: f"msg_{uuid.uuid4().hex[:12]}")
    session_id = Column(String(100), nullable=False, index=True)
    role = Column(String(20), nullable=False)  # user / assistant / system / tool
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=_utcnow_default, index=True)
    round_num = Column(Integer, default=0)
    tier = Column(String(20), default="")  # large / supervisor / expert
    metadata_json = Column(Text, default="{}")

    __table_args__ = (
        Index("ix_chat_messages_session_round", "session_id", "round_num"),
    )


class MemoryExtractState(Base):
    """记忆提炼计数表 —— 按 owner_id 全局累计未总结的消息数。

    新方案：不再按"每轮会话结束"提炼记忆，而是每个 owner 的消息累计到阈值
    （MEMORY_EXTRACT_THRESHOLD，前端可配）才触发一次总结，且只总结该 owner 的消息。
    水位线 last_message_id 表示"已总结到哪条"，避免重复总结老消息。
    """
    __tablename__ = "memory_extract_state"

    owner_id = Column(String(200), primary_key=True)   # 如 "large::large_primary" / "expert::xxx"
    pending_count = Column(Integer, default=0)          # 自上次总结以来累计的消息数
    last_message_id = Column(String(100), default="")   # 水位线：已总结到的最后一条消息 id
    last_message_created_at = Column(DateTime, default=None)  # 水位线锚点时间（锚点行被删后防倒退重扫）
    last_counted_id = Column(String(100), default="")   # 去重：最近一次计数的消息 id（防钩子重入）
    last_extract_time = Column(DateTime, default=None)
    updated_at = Column(DateTime, default=_utcnow_default, onupdate=_utcnow_default)


class SessionContextSummary(Base):
    """会话上下文滚动摘要（跨轮复用，避免每次超窗都重读/重总结全量历史）

    水位线 summarized_until_id / summarized_until_created_at 表示：
    截至该消息（含）之前的对话已全部浓缩进 summary，下一轮只读取它之后的消息。
    """
    __tablename__ = "session_context_summaries"

    id = Column(String(100), primary_key=True, default=lambda: f"scs_{uuid.uuid4().hex[:12]}")
    session_id = Column(String(100), nullable=False, unique=True, index=True)
    summary = Column(Text, nullable=False)
    summarized_until_id = Column(String(100), default="", index=True)
    summarized_until_created_at = Column(DateTime, nullable=True, index=True)
    mode = Column(String(20), default="ratio")          # ratio / tokens
    context_window = Column(Integer, default=0)
    compress_ratio = Column(String(20), default="")
    model_id = Column(String(100), default="")
    updated_at = Column(DateTime, default=_utcnow_default, index=True)


class BlackboardObservation(Base):
    """agent 黑板协作观察（落库追溯；内存保持 MAX_OBSERVATIONS 上限，旧的可查此表）"""
    __tablename__ = "blackboard_observations"

    id = Column(String(100), primary_key=True, default=lambda: f"obs_{uuid.uuid4().hex[:12]}")
    session_id = Column(String(100), nullable=False, index=True)
    observation_id = Column(String(100), default="")       # 黑板 Observation.observation_id
    tier = Column(String(20), default="")                  # large / supervisor / expert / user
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=_utcnow_default, index=True)
    metadata_json = Column(Text, default="{}")

    __table_args__ = (
        Index("ix_blackboard_obs_session_time", "session_id", "created_at"),
    )


class BlackboardSnapshotRecord(Base):
    """认知黑板快照 — 按 (session_id, blackboard_id) 持久化整块黑板状态（含断点续思考上下文）"""
    __tablename__ = "blackboard_snapshots"

    id = Column(String(100), primary_key=True, default=lambda: f"bbs_{uuid.uuid4().hex[:12]}")
    session_id = Column(String(100), nullable=False, index=True)
    blackboard_id = Column(String(100), nullable=False, index=True)
    turn_id = Column(String(100), default="")
    snapshot_json = Column(Text, nullable=False)   # 黑板完整状态（JSON 序列化）
    updated_at = Column(DateTime, default=_utcnow_default, index=True)

    __table_args__ = (
        Index("ix_blackboard_snapshot_session_bb", "session_id", "blackboard_id"),
    )


class AgentInstanceRecord(Base):
    """连续角色实例表 — 模板创建的持久化主体（支持同模板多开与跨会话/换模型延续）。

    每个实例拥有固定 instance_id、稳定 role_id、独立 owner_id（事件记忆隔离）、
    底层 model_name 追踪、独立跨会话对话框（agent_messages），
    并严格记录 created_by / created_by_role 实现树状归属隔离。
    """
    __tablename__ = "agent_instances"

    instance_id = Column(String(120), primary_key=True)
    session_id = Column(String(100), nullable=False, index=True)
    template_key = Column(String(100), nullable=False, index=True)
    display_name = Column(String(120), nullable=False, default="")
    tier = Column(String(20), nullable=False, default="expert")
    role = Column(String(100), nullable=False, default="")
    role_id = Column(String(100), nullable=False, default="", index=True)
    owner_id = Column(String(200), nullable=False, default="")
    created_by = Column(String(120), nullable=False, default="", index=True)
    created_by_role = Column(String(100), nullable=False, default="", index=True)
    model_name = Column(String(120), nullable=False, default="")
    persistence_scope = Column(String(20), nullable=False, default="persistent")  # persistent / session
    last_session_id = Column(String(100), nullable=False, default="")
    instance_num = Column(Integer, nullable=False, default=1)
    status = Column(String(30), nullable=False, default="idle")  # idle/running/waiting_delegation/failed/archived
    last_task = Column(Text, default="")
    last_delegation_id = Column(String(120), default="")
    last_summary = Column(Text, default="")
    has_resume_checkpoint = Column(Boolean, default=False)
    metadata_json = Column(Text, default="{}")
    created_at = Column(DateTime, default=_utcnow_default, index=True)
    updated_at = Column(DateTime, default=_utcnow_default, onupdate=_utcnow_default, index=True)

    __table_args__ = (
        Index("ix_agent_instances_session_creator", "session_id", "created_by"),
        Index("ix_agent_instances_session_template", "session_id", "template_key"),
        Index("ix_agent_instances_creator_role", "created_by_role", "persistence_scope"),
    )


class AgentMessageRecord(Base):
    """模型间实例专属对话框消息表 — 支持跨会话独立协作线程、模型追溯与任务归属。"""
    __tablename__ = "agent_messages"

    id = Column(String(100), primary_key=True, default=lambda: f"amsg_{uuid.uuid4().hex[:12]}")
    session_id = Column(String(100), nullable=False, index=True)
    instance_id = Column(String(120), nullable=False, index=True)
    thread_id = Column(String(160), nullable=False, default="", index=True)
    task_id = Column(String(120), nullable=False, default="", index=True)
    sender_id = Column(String(120), nullable=False, default="")
    recipient_id = Column(String(120), nullable=False, default="")
    sender_role = Column(String(100), nullable=False, default="")
    recipient_role = Column(String(100), nullable=False, default="")
    model_name = Column(String(120), nullable=False, default="")
    direction = Column(String(16), nullable=False, default="in")  # in / out / system
    kind = Column(String(24), nullable=False, default="chat")     # task / chat / note / reply / resume / status
    content = Column(Text, nullable=False, default="")
    delegation_id = Column(String(120), default="")
    metadata_json = Column(Text, default="{}")
    created_at = Column(DateTime, default=_utcnow_default, index=True)

    __table_args__ = (
        Index("ix_agent_messages_inst_time", "instance_id", "created_at"),
        Index("ix_agent_messages_session_inst", "session_id", "instance_id"),
        Index("ix_agent_messages_thread_time", "thread_id", "created_at"),
    )



