"""Risk 模式持久化 ORM 模型（公共与运行元数据，不含私聊正文）。

私聊线程、消息与决策存于独立的受保护仓库（risk_private_repo.py）。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from .connection import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class RiskRunRecord(Base):
    __tablename__ = "risk_runs"

    run_id = Column(String(120), primary_key=True, default=lambda: f"rrun_{uuid.uuid4().hex[:12]}")
    session_id = Column(String(100), nullable=False, index=True)
    client_request_id = Column(String(120), nullable=False, default="")
    user_message_id = Column(String(120), nullable=False, default="")
    final_message_id = Column(String(120), nullable=False, default="")
    mode = Column(String(20), nullable=False, default="risk")
    config_version = Column(Integer, nullable=False, default=0)
    config_snapshot_json = Column(Text, nullable=False, default="{}")
    memory_lib_id = Column(String(120), nullable=False, default="默认")
    generation = Column(Integer, nullable=False, default=1)
    state = Column(String(30), nullable=False, default="preparing", index=True)
    attempted_rounds = Column(Integer, nullable=False, default=0)
    completed_rounds = Column(Integer, nullable=False, default=0)
    target_rounds = Column(Integer, nullable=False, default=4)
    round_policy = Column(String(20), nullable=False, default="fixed")
    stop_reason = Column(String(60), nullable=False, default="")
    usage_json = Column(Text, nullable=False, default="{}")
    recall_stats_json = Column(Text, nullable=False, default="{}")
    final_response = Column(Text, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, default=_utcnow, index=True)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)
    finished_at = Column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("session_id", "client_request_id", name="uq_risk_runs_session_client_req"),
    )


class RiskMemberRecord(Base):
    __tablename__ = "risk_members"

    id = Column(String(120), primary_key=True, default=lambda: f"rmem_{uuid.uuid4().hex[:12]}")
    run_id = Column(String(120), nullable=False, index=True)
    member_id = Column(String(120), nullable=False)
    instance_id = Column(String(120), nullable=False, default="")
    owner_id = Column(String(200), nullable=False, default="")
    tier = Column(String(20), nullable=False, default="supervisor")  # large | supervisor | expert
    role = Column(String(100), nullable=False, default="")
    display_name_snapshot = Column(String(120), nullable=False, default="")
    can_delegate_experts = Column(Boolean, nullable=False, default=False)
    joined_seq = Column(Integer, nullable=False, default=0)
    left_seq = Column(Integer, nullable=True)
    last_read_public_seq = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False, default=_utcnow)

    __table_args__ = (
        UniqueConstraint("run_id", "member_id", name="uq_risk_members_run_member"),
    )


class RiskRoundRecord(Base):
    __tablename__ = "risk_rounds"

    id = Column(String(120), primary_key=True, default=lambda: f"rrnd_{uuid.uuid4().hex[:12]}")
    run_id = Column(String(120), nullable=False, index=True)
    round_no = Column(Integer, nullable=False)
    question = Column(Text, nullable=False, default="")
    criteria_json = Column(Text, nullable=False, default="[]")
    expected_members_json = Column(Text, nullable=False, default="[]")
    report_refs_json = Column(Text, nullable=False, default="{}")
    missing_members_json = Column(Text, nullable=False, default="[]")
    public_cutoff = Column(Integer, nullable=False, default=0)
    decision_json = Column(Text, nullable=False, default="{}")
    state = Column(String(30), nullable=False, default="open")  # open | reviewing | completed | failed
    deadline_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        UniqueConstraint("run_id", "round_no", name="uq_risk_rounds_run_round"),
    )


class RiskPublicPostRecord(Base):
    __tablename__ = "risk_public_posts"

    post_id = Column(String(120), primary_key=True, default=lambda: f"rpost_{uuid.uuid4().hex[:12]}")
    run_id = Column(String(120), nullable=False, index=True)
    public_seq = Column(Integer, nullable=False)
    round_no = Column(Integer, nullable=False, default=0)
    sender_id = Column(String(120), nullable=False)
    sender_name = Column(String(120), nullable=False, default="")
    sender_tier = Column(String(20), nullable=False, default="")
    kind = Column(String(40), nullable=False, default="post")
    # goal | question | report | evidence | objection | review | scope_request | scope_decision | interjection
    body = Column(Text, nullable=False, default="")
    reply_to = Column(String(120), nullable=True)
    evidence_refs_json = Column(Text, nullable=False, default="[]")
    request_id = Column(String(120), nullable=False, default="")
    created_at = Column(DateTime, nullable=False, default=_utcnow)

    __table_args__ = (
        UniqueConstraint("run_id", "public_seq", name="uq_risk_public_posts_run_seq"),
        UniqueConstraint("run_id", "sender_id", "request_id", name="uq_risk_public_posts_sender_req"),
        Index("ix_risk_public_posts_run_round", "run_id", "round_no"),
    )


class RiskAssignmentRecord(Base):
    __tablename__ = "risk_assignments"

    assignment_id = Column(String(120), primary_key=True, default=lambda: f"rasg_{uuid.uuid4().hex[:12]}")
    run_id = Column(String(120), nullable=False, index=True)
    supervisor_id = Column(String(120), nullable=False, index=True)
    issued_by = Column(String(120), nullable=False)
    scope_version = Column(Integer, nullable=False, default=1)
    objective = Column(Text, nullable=False, default="")
    resource_refs_json = Column(Text, nullable=False, default="[]")
    allowed_actions_json = Column(Text, nullable=False, default="[]")
    criteria_json = Column(Text, nullable=False, default="[]")
    state = Column(String(30), nullable=False, default="active")  # active | revoked | closed
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)


class RiskActionRecord(Base):
    """工作动作与去重台账（严禁保存私聊引用、线程 ID 或正文）。"""

    __tablename__ = "risk_actions"

    action_id = Column(String(120), primary_key=True)
    run_id = Column(String(120), nullable=False, index=True)
    round_no = Column(Integer, nullable=False, default=0)
    actor_id = Column(String(120), nullable=False)
    assignment_id = Column(String(120), nullable=False, default="")
    scope_version = Column(Integer, nullable=False, default=1)
    operation_key = Column(String(200), nullable=False, default="")
    check_kind = Column(String(80), nullable=False, default="")
    parent_action_id = Column(String(120), nullable=False, default="")
    autonomy_depth = Column(Integer, nullable=False, default=0)
    state = Column(String(30), nullable=False, default="pending")  # pending | running | completed | failed | cancelled
    result_ref = Column(String(200), nullable=False, default="")
    usage_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        Index("ix_risk_actions_run_opkey", "run_id", "operation_key"),
    )


class RiskAutonomyUsageRecord(Base):
    """主管自主任务个人配额记账（仅调度器可读）。"""

    __tablename__ = "risk_autonomy_usage"

    id = Column(String(120), primary_key=True, default=lambda: f"raut_{uuid.uuid4().hex[:12]}")
    run_id = Column(String(120), nullable=False, index=True)
    supervisor_id = Column(String(120), nullable=False)
    reserved_count = Column(Integer, nullable=False, default=0)
    started_count = Column(Integer, nullable=False, default=0)
    version = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        UniqueConstraint("run_id", "supervisor_id", name="uq_risk_autonomy_run_sup"),
    )
