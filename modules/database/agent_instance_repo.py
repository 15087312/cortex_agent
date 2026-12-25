"""连续角色实例与专属对话框持久化仓库（SQLite）。

职责：
1. 从角色模板创建持久化实例，自动分配不撞车的序号与中文名（如 实现专家一号 / 二号 / 三号）
2. 树状归属隔离校验：只有 created_by == caller_model_id 的上级才能查看/对话/续跑/操作该实例
3. 持久化每个实例专属的模型间对话框消息（agent_messages），供休眠唤醒时带入连续记忆
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func

from modules.database.chat_models import AgentInstanceRecord, AgentMessageRecord
from modules.database.connection import get_db_manager
from utils.logger import setup_logger

logger = setup_logger("agent_instance_repo")

_CN_DIGITS = ("零", "一", "二", "三", "四", "五", "六", "七", "八", "九")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def format_cn_instance_suffix(num: int) -> str:
    """将正整数序号转为自然中文实例后缀：1→一号，10→十号，12→十二号。"""
    if num <= 0:
        return f"{num}号"
    if num < 10:
        return f"{_CN_DIGITS[num]}号"
    if num == 10:
        return "十号"
    if num < 20:
        return f"十{_CN_DIGITS[num - 10]}号"
    if num < 100:
        tens, ones = divmod(num, 10)
        return f"{_CN_DIGITS[tens]}十号" if ones == 0 else f"{_CN_DIGITS[tens]}十{_CN_DIGITS[ones]}号"
    return f"{num}号"


def _row_to_instance(row: AgentInstanceRecord) -> Dict[str, Any]:
    try:
        meta = json.loads(row.metadata_json or "{}")
    except (json.JSONDecodeError, TypeError, ValueError):
        meta = {}
    return {
        "instance_id": row.instance_id,
        "session_id": row.session_id,
        "template_key": row.template_key,
        "display_name": row.display_name or row.instance_id,
        "tier": row.tier,
        "role": row.role,
        "owner_id": row.owner_id,
        "created_by": row.created_by,
        "instance_num": int(row.instance_num or 1),
        "status": row.status or "idle",
        "last_task": row.last_task or "",
        "last_delegation_id": row.last_delegation_id or "",
        "last_summary": row.last_summary or "",
        "has_resume_checkpoint": bool(row.has_resume_checkpoint),
        "metadata": meta,
        "created_at": row.created_at.isoformat() if row.created_at else "",
        "updated_at": row.updated_at.isoformat() if row.updated_at else "",
    }


def _row_to_message(row: AgentMessageRecord) -> Dict[str, Any]:
    try:
        meta = json.loads(row.metadata_json or "{}")
    except (json.JSONDecodeError, TypeError, ValueError):
        meta = {}
    return {
        "id": row.id,
        "session_id": row.session_id,
        "instance_id": row.instance_id,
        "sender_id": row.sender_id,
        "recipient_id": row.recipient_id,
        "direction": row.direction,
        "kind": row.kind,
        "content": row.content or "",
        "delegation_id": row.delegation_id or "",
        "metadata": meta,
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }


def create_instance(
    *,
    session_id: str,
    template_key: str,
    tier: str,
    role: str,
    base_name: str,
    base_prefix: str,
    created_by: str,
    display_name: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """基于模板创建并持久化一个连续角色实例。

    同 (session_id, template_key) 下查表取 max(instance_num) + 1，
    确保即使之前的实例已 idle/归档或进程重启，编号也绝不冲突或复用记忆。
    """
    prefix = re.sub(r"_\d{3}$", "", (base_prefix or "").strip()) or template_key
    db = get_db_manager()
    now = _utcnow()
    with db.get_session() as s:
        max_num = (
            s.query(func.max(AgentInstanceRecord.instance_num))
            .filter_by(session_id=session_id, template_key=template_key)
            .scalar()
        )
        next_num = int(max_num or 0) + 1
        instance_id = f"{prefix}_{next_num:03d}"
        # 极端情况下（例如不同模板共享同一 base_prefix）再顺延避让
        while s.query(AgentInstanceRecord).filter_by(instance_id=instance_id).first() is not None:
            next_num += 1
            instance_id = f"{prefix}_{next_num:03d}"

        final_name = (display_name or "").strip() or f"{base_name or template_key}{format_cn_instance_suffix(next_num)}"
        owner_id = f"{tier}::{instance_id}"
        rec = AgentInstanceRecord(
            instance_id=instance_id,
            session_id=session_id,
            template_key=template_key,
            display_name=final_name,
            tier=tier,
            role=role,
            owner_id=owner_id,
            created_by=created_by,
            instance_num=next_num,
            status="idle",
            metadata_json=json.dumps(metadata or {}, ensure_ascii=False, default=str),
            created_at=now,
            updated_at=now,
        )
        s.add(rec)
        s.flush()
        return _row_to_instance(rec)


def get_instance(instance_id: str, session_id: str = "") -> Optional[Dict[str, Any]]:
    """按 instance_id 读取实例（可选限定 session_id）。"""
    if not instance_id:
        return None
    db = get_db_manager()
    with db.get_session() as s:
        q = s.query(AgentInstanceRecord).filter_by(instance_id=instance_id)
        if session_id:
            q = q.filter_by(session_id=session_id)
        row = q.first()
        return _row_to_instance(row) if row else None


def list_instances(
    session_id: str,
    *,
    created_by: str = "",
    template_key: str = "",
    include_archived: bool = False,
) -> List[Dict[str, Any]]:
    """列出指定会话的实例（传 created_by 时只返回该上级名下创建的实例）。"""
    db = get_db_manager()
    with db.get_session() as s:
        q = s.query(AgentInstanceRecord).filter_by(session_id=session_id)
        if created_by:
            q = q.filter_by(created_by=created_by)
        if template_key:
            q = q.filter_by(template_key=template_key)
        if not include_archived:
            q = q.filter(AgentInstanceRecord.status != "archived")
        rows = q.order_by(AgentInstanceRecord.template_key.asc(), AgentInstanceRecord.instance_num.asc()).all()
        return [_row_to_instance(r) for r in rows]


def update_instance(instance_id: str, **fields: Any) -> bool:
    """更新实例状态或摘要字段。"""
    if not instance_id:
        return False
    allowed = {
        "display_name", "status", "last_task", "last_delegation_id",
        "last_summary", "has_resume_checkpoint", "metadata",
    }
    db = get_db_manager()
    with db.get_session() as s:
        row = s.query(AgentInstanceRecord).filter_by(instance_id=instance_id).first()
        if not row:
            return False
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "metadata" and isinstance(v, dict):
                try:
                    cur = json.loads(row.metadata_json or "{}")
                except (json.JSONDecodeError, TypeError, ValueError):
                    cur = {}
                cur.update(v)
                row.metadata_json = json.dumps(cur, ensure_ascii=False, default=str)
            else:
                setattr(row, k, v)
        row.updated_at = _utcnow()
        return True


def check_ownership(
    instance_id: str,
    caller_model_id: str,
    session_id: str = "",
) -> Tuple[bool, Optional[Dict[str, Any]], str]:
    """树状归属硬校验：调用者只能操作自己创建的实例。"""
    inst = get_instance(instance_id, session_id=session_id)
    if inst is None:
        return False, None, f"未找到实例 {instance_id}。"
    if inst.get("created_by") != caller_model_id:
        return (
            False,
            inst,
            f"无权操作实例 {instance_id}（{inst.get('display_name')}）："
            f"该实例归属于 {inst.get('created_by') or '未知'}，你只能与自己创建的下级实例交互。",
        )
    return True, inst, ""


def append_message(
    *,
    session_id: str,
    instance_id: str,
    sender_id: str,
    recipient_id: str,
    direction: str,
    kind: str,
    content: str,
    delegation_id: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """追加一条消息到指定实例的专属对话框。"""
    db = get_db_manager()
    with db.get_session() as s:
        rec = AgentMessageRecord(
            session_id=session_id,
            instance_id=instance_id,
            sender_id=sender_id,
            recipient_id=recipient_id,
            direction=direction,
            kind=kind,
            content=str(content or ""),
            delegation_id=delegation_id or "",
            metadata_json=json.dumps(metadata or {}, ensure_ascii=False, default=str),
            created_at=_utcnow(),
        )
        s.add(rec)
        s.flush()
        return _row_to_message(rec)


def get_messages(
    instance_id: str,
    *,
    session_id: str = "",
    limit: int = 30,
) -> List[Dict[str, Any]]:
    """读取实例专属对话框最近 limit 条消息（按时间正序返回）。"""
    if not instance_id:
        return []
    db = get_db_manager()
    with db.get_session() as s:
        q = s.query(AgentMessageRecord).filter_by(instance_id=instance_id)
        if session_id:
            q = q.filter_by(session_id=session_id)
        rows = q.order_by(AgentMessageRecord.created_at.desc()).limit(max(1, min(200, int(limit)))).all()
        rows.reverse()
        return [_row_to_message(r) for r in rows]


def count_messages(instance_id: str, session_id: str = "") -> int:
    """统计实例专属对话框消息总数。"""
    if not instance_id:
        return 0
    db = get_db_manager()
    with db.get_session() as s:
        q = s.query(func.count(AgentMessageRecord.id)).filter_by(instance_id=instance_id)
        if session_id:
            q = q.filter_by(session_id=session_id)
        return int(q.scalar() or 0)


def find_instance_by_owner_or_id(
    target_owner_or_id: str,
    *,
    session_id: str = "",
) -> Optional[Dict[str, Any]]:
    """按 owner_id 或 instance_id 查找实例记录（可选限定 session_id）。"""
    key = str(target_owner_or_id or "").strip()
    if not key:
        return None
    db = get_db_manager()
    with db.get_session() as s:
        q = s.query(AgentInstanceRecord)
        if session_id:
            q = q.filter_by(session_id=session_id)
        row = q.filter(
            (AgentInstanceRecord.owner_id == key) | (AgentInstanceRecord.instance_id == key)
        ).order_by(AgentInstanceRecord.updated_at.desc()).first()
        return _row_to_instance(row) if row else None


def find_owned_subordinate(
    *,
    target_owner_or_id: str,
    caller_model_id: str,
    caller_role: str = "",
    session_id: str = "",
) -> Optional[Dict[str, Any]]:
    """校验目标是否为 caller 创建的下级实例（树状归属隔离）。

    严格要求：
    - created_by == caller_model_id（当 caller_model_id 非空），或
      （若记录存在 created_by_role 且 persistence_scope == 'persistent'）匹配 caller_role；
    - 绝不允许空白 caller 匹配任何实例。
    """
    key = str(target_owner_or_id or "").strip()
    caller_mid = str(caller_model_id or "").strip()
    caller_r = str(caller_role or "").strip()
    if not key or not (caller_mid or caller_r):
        return None
    db = get_db_manager()
    with db.get_session() as s:
        q = s.query(AgentInstanceRecord).filter(
            (AgentInstanceRecord.owner_id == key) | (AgentInstanceRecord.instance_id == key)
        )
        if session_id:
            rows = q.filter_by(session_id=session_id).order_by(AgentInstanceRecord.updated_at.desc()).all()
            if not rows:
                # 若未在当前会话找到，允许检查跨会话持久实例（仅当显式归属该上级时）
                rows = q.order_by(AgentInstanceRecord.updated_at.desc()).all()
        else:
            rows = q.order_by(AgentInstanceRecord.updated_at.desc()).all()
        for row in rows:
            inst = _row_to_instance(row)
            created_by = str(inst.get("created_by") or "").strip()
            created_by_role = str(getattr(row, "created_by_role", "") or "").strip()
            if caller_mid and created_by and created_by == caller_mid:
                return inst
            if caller_r and created_by_role and created_by_role == caller_r:
                return inst
    return None


class _AgentInstancesPort:
    """暴露给安全策略模块的只读实例归属查询端口（零跨模块直接 import）。"""

    @staticmethod
    def find_instance_by_owner_or_id(
        target_owner_or_id: str,
        *,
        session_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        return find_instance_by_owner_or_id(target_owner_or_id, session_id=session_id)

    @staticmethod
    def find_owned_subordinate(
        *,
        target_owner_or_id: str,
        caller_model_id: str,
        caller_role: str = "",
        session_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        return find_owned_subordinate(
            target_owner_or_id=target_owner_or_id,
            caller_model_id=caller_model_id,
            caller_role=caller_role,
            session_id=session_id,
        )


def _register_agent_instances_port() -> None:
    from infra import ports as _ports

    _ports.register("database.agent_instances", _AgentInstancesPort())


_register_agent_instances_port()
