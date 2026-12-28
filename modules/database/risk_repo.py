"""Risk 模式公共数据仓库（运行、成员、轮次、公帖、指派、动作与自主配额）。"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import and_, asc, desc
from sqlalchemy.exc import IntegrityError

from modules.database.connection import DatabaseManager, get_db_manager
from modules.database.risk_models import (
    RiskActionRecord,
    RiskAssignmentRecord,
    RiskAutonomyUsageRecord,
    RiskMemberRecord,
    RiskPublicPostRecord,
    RiskRoundRecord,
    RiskRunRecord,
)
from utils.logger import setup_logger

logger = setup_logger("risk_repo")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _jdump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _jload(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return default


def _run_to_dict(r: RiskRunRecord) -> Dict[str, Any]:
    return {
        "run_id": r.run_id,
        "session_id": r.session_id,
        "client_request_id": r.client_request_id,
        "user_message_id": r.user_message_id,
        "final_message_id": r.final_message_id,
        "mode": r.mode,
        "config_version": r.config_version,
        "config_snapshot": _jload(r.config_snapshot_json, {}),
        "memory_lib_id": r.memory_lib_id,
        "generation": r.generation,
        "state": r.state,
        "attempted_rounds": r.attempted_rounds,
        "completed_rounds": r.completed_rounds,
        "target_rounds": r.target_rounds,
        "round_policy": r.round_policy,
        "stop_reason": r.stop_reason,
        "usage": _jload(r.usage_json, {}),
        "recall_stats": _jload(r.recall_stats_json, {}),
        "final_response": r.final_response,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
    }


def _post_to_dict(p: RiskPublicPostRecord) -> Dict[str, Any]:
    return {
        "post_id": p.post_id,
        "run_id": p.run_id,
        "public_seq": p.public_seq,
        "round_no": p.round_no,
        "sender_id": p.sender_id,
        "sender_name": p.sender_name,
        "sender_tier": p.sender_tier,
        "kind": p.kind,
        "body": p.body,
        "reply_to": p.reply_to,
        "evidence_refs": _jload(p.evidence_refs_json, []),
        "request_id": p.request_id,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def _member_to_dict(m: RiskMemberRecord) -> Dict[str, Any]:
    return {
        "member_id": m.member_id,
        "run_id": m.run_id,
        "instance_id": m.instance_id,
        "owner_id": m.owner_id,
        "tier": m.tier,
        "role": m.role,
        "display_name": m.display_name_snapshot,
        "can_delegate_experts": bool(m.can_delegate_experts),
        "joined_seq": m.joined_seq,
        "left_seq": m.left_seq,
        "last_read_public_seq": m.last_read_public_seq,
    }


def _round_to_dict(rd: RiskRoundRecord) -> Dict[str, Any]:
    return {
        "run_id": rd.run_id,
        "round_no": rd.round_no,
        "question": rd.question,
        "criteria": _jload(rd.criteria_json, []),
        "expected_members": _jload(rd.expected_members_json, []),
        "report_refs": _jload(rd.report_refs_json, {}),
        "missing_members": _jload(rd.missing_members_json, []),
        "public_cutoff": rd.public_cutoff,
        "decision": _jload(rd.decision_json, {}),
        "state": rd.state,
        "deadline_at": rd.deadline_at.isoformat() if rd.deadline_at else None,
    }


class RiskRepository:
    def __init__(self, db_manager: Optional[DatabaseManager] = None) -> None:
        self._db = db_manager
        self._write_lock = threading.RLock()

    @property
    def db(self) -> DatabaseManager:
        return self._db if self._db is not None else get_db_manager()

    # ── Runs ─────────────────────────────────────────────────────────────

    def create_run(
        self,
        *,
        session_id: str,
        run_id: str,
        client_request_id: str = "",
        user_message_id: str = "",
        mode: str = "risk",
        config_version: int = 0,
        config_snapshot: Optional[Dict[str, Any]] = None,
        memory_lib_id: str = "默认",
        target_rounds: int = 4,
        round_policy: str = "fixed",
        generation: int = 1,
    ) -> Tuple[Dict[str, Any], bool]:
        """创建 run（相同 session_id + client_request_id 幂等返回原任务）。

        Returns: (run_dict, created_flag)
        """
        req_id = client_request_id or f"req_{uuid.uuid4().hex[:12]}"
        with self._write_lock:
            with self.db.get_session() as s:
                existing = (
                    s.query(RiskRunRecord)
                    .filter(
                        RiskRunRecord.session_id == session_id,
                        RiskRunRecord.client_request_id == req_id,
                    )
                    .first()
                )
                if existing is not None:
                    return _run_to_dict(existing), False
                rec = RiskRunRecord(
                    run_id=run_id,
                    session_id=session_id,
                    client_request_id=req_id,
                    user_message_id=user_message_id,
                    mode=mode,
                    config_version=config_version,
                    config_snapshot_json=_jdump(config_snapshot or {}),
                    memory_lib_id=memory_lib_id,
                    generation=generation,
                    state="preparing",
                    target_rounds=target_rounds,
                    round_policy=round_policy,
                )
                s.add(rec)
                s.flush()
                return _run_to_dict(rec), True

    def get_run(self, run_id: str, session_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self.db.get_session() as s:
            q = s.query(RiskRunRecord).filter(RiskRunRecord.run_id == run_id)
            if session_id is not None:
                q = q.filter(RiskRunRecord.session_id == session_id)
            rec = q.first()
            return _run_to_dict(rec) if rec else None

    def get_run_by_client_request(
        self,
        session_id: str,
        client_request_id: str,
    ) -> Optional[Dict[str, Any]]:
        req_id = str(client_request_id or "").strip()
        if not session_id or not req_id:
            return None
        with self.db.get_session() as s:
            rec = (
                s.query(RiskRunRecord)
                .filter(
                    RiskRunRecord.session_id == session_id,
                    RiskRunRecord.client_request_id == req_id,
                )
                .first()
            )
            return _run_to_dict(rec) if rec else None

    def list_runs(self, session_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        with self.db.get_session() as s:
            rows = (
                s.query(RiskRunRecord)
                .filter(RiskRunRecord.session_id == session_id)
                .order_by(desc(RiskRunRecord.created_at))
                .limit(max(1, min(limit, 200)))
                .all()
            )
            return [_run_to_dict(r) for r in rows]

    def update_run_state(
        self,
        run_id: str,
        *,
        state: Optional[str] = None,
        attempted_rounds: Optional[int] = None,
        completed_rounds: Optional[int] = None,
        stop_reason: Optional[str] = None,
        usage: Optional[Dict[str, Any]] = None,
        recall_stats: Optional[Dict[str, Any]] = None,
        expected_generation: Optional[int] = None,
    ) -> bool:
        """更新非终态 run（终态不可逆改写）。"""
        terminal = {"completed", "partial", "cancelled", "blocked", "failed", "interrupted"}
        with self._write_lock:
            with self.db.get_session() as s:
                rec = s.query(RiskRunRecord).filter(RiskRunRecord.run_id == run_id).first()
                if rec is None:
                    return False
                if rec.state in terminal:
                    return False
                if expected_generation is not None and rec.generation != expected_generation:
                    return False
                if state is not None:
                    rec.state = state
                    if state in terminal:
                        rec.finished_at = _utcnow()
                if attempted_rounds is not None:
                    rec.attempted_rounds = attempted_rounds
                if completed_rounds is not None:
                    rec.completed_rounds = completed_rounds
                if stop_reason is not None:
                    rec.stop_reason = stop_reason
                if usage is not None:
                    rec.usage_json = _jdump(usage)
                if recall_stats is not None:
                    rec.recall_stats_json = _jdump(recall_stats)
                rec.updated_at = _utcnow()
                return True

    def finalize_run_once(
        self,
        run_id: str,
        *,
        terminal_state: str,
        stop_reason: str,
        final_response: str,
        final_message_id: str,
        completed_rounds: int,
        attempted_rounds: int,
        usage: Optional[Dict[str, Any]] = None,
        expected_generation: Optional[int] = None,
    ) -> bool:
        """条件原子写入终态与唯一正式答复 ID；重复调用返回 False。"""
        terminal = {"completed", "partial", "cancelled", "blocked", "failed", "interrupted"}
        if terminal_state not in terminal:
            raise ValueError(f"非法终态: {terminal_state}")
        with self._write_lock:
            with self.db.get_session() as s:
                rec = s.query(RiskRunRecord).filter(RiskRunRecord.run_id == run_id).first()
                if rec is None or rec.state in terminal:
                    return False
                if expected_generation is not None and rec.generation != expected_generation:
                    return False
                rec.state = terminal_state
                rec.stop_reason = stop_reason
                rec.final_response = final_response
                rec.final_message_id = final_message_id
                rec.completed_rounds = completed_rounds
                rec.attempted_rounds = attempted_rounds
                if usage is not None:
                    rec.usage_json = _jdump(usage)
                rec.finished_at = _utcnow()
                rec.updated_at = _utcnow()
                return True

    def mark_orphaned_runs_interrupted(self) -> int:
        """进程重启后将未收尾的 run 标记为 interrupted（不重放副作用）。"""
        non_terminal = ("preparing", "discussing", "reviewing", "finalizing")
        with self._write_lock:
            with self.db.get_session() as s:
                rows = s.query(RiskRunRecord).filter(RiskRunRecord.state.in_(non_terminal)).all()
                now = _utcnow()
                for rec in rows:
                    rec.state = "interrupted"
                    rec.stop_reason = "process_restarted"
                    rec.finished_at = now
                    rec.updated_at = now
                return len(rows)

    # ── Members ──────────────────────────────────────────────────────────

    def register_member(
        self,
        *,
        run_id: str,
        member_id: str,
        instance_id: str,
        owner_id: str,
        tier: str,
        display_name: str,
        role: str = "",
        can_delegate_experts: bool = False,
        joined_seq: int = 0,
    ) -> Dict[str, Any]:
        with self._write_lock:
            with self.db.get_session() as s:
                existing = (
                    s.query(RiskMemberRecord)
                    .filter(RiskMemberRecord.run_id == run_id, RiskMemberRecord.member_id == member_id)
                    .first()
                )
                if existing is not None:
                    return _member_to_dict(existing)
                rec = RiskMemberRecord(
                    run_id=run_id,
                    member_id=member_id,
                    instance_id=instance_id,
                    owner_id=owner_id,
                    tier=tier,
                    role=role,
                    display_name_snapshot=display_name,
                    can_delegate_experts=can_delegate_experts,
                    joined_seq=joined_seq,
                )
                s.add(rec)
                s.flush()
                return _member_to_dict(rec)

    def list_members(self, run_id: str, *, active_only: bool = False) -> List[Dict[str, Any]]:
        with self.db.get_session() as s:
            q = s.query(RiskMemberRecord).filter(RiskMemberRecord.run_id == run_id)
            if active_only:
                q = q.filter(RiskMemberRecord.left_seq.is_(None))
            return [_member_to_dict(m) for m in q.order_by(asc(RiskMemberRecord.joined_seq)).all()]

    def mark_member_left(self, run_id: str, member_id: str, left_seq: int) -> bool:
        with self._write_lock:
            with self.db.get_session() as s:
                rec = (
                    s.query(RiskMemberRecord)
                    .filter(RiskMemberRecord.run_id == run_id, RiskMemberRecord.member_id == member_id)
                    .first()
                )
                if rec is None:
                    return False
                rec.left_seq = left_seq
                return True

    def advance_member_cursor(self, run_id: str, member_id: str, new_seq: int) -> bool:
        with self._write_lock:
            with self.db.get_session() as s:
                rec = (
                    s.query(RiskMemberRecord)
                    .filter(RiskMemberRecord.run_id == run_id, RiskMemberRecord.member_id == member_id)
                    .first()
                )
                if rec is None:
                    return False
                if new_seq > rec.last_read_public_seq:
                    rec.last_read_public_seq = new_seq
                return True

    # ── Public Board Posts ───────────────────────────────────────────────

    def append_public_post(
        self,
        *,
        run_id: str,
        round_no: int,
        sender_id: str,
        sender_name: str,
        sender_tier: str,
        kind: str,
        body: str,
        reply_to: Optional[str] = None,
        evidence_refs: Optional[List[str]] = None,
        request_id: str = "",
    ) -> Tuple[Dict[str, Any], bool]:
        """原子分配 public_seq 并写入公共黑板（同 sender + request_id 幂等）。"""
        req_id = request_id or f"pub_{uuid.uuid4().hex[:12]}"
        with self._write_lock:
            with self.db.get_session() as s:
                dup = (
                    s.query(RiskPublicPostRecord)
                    .filter(
                        RiskPublicPostRecord.run_id == run_id,
                        RiskPublicPostRecord.sender_id == sender_id,
                        RiskPublicPostRecord.request_id == req_id,
                    )
                    .first()
                )
                if dup is not None:
                    return _post_to_dict(dup), False
                last = (
                    s.query(RiskPublicPostRecord)
                    .filter(RiskPublicPostRecord.run_id == run_id)
                    .order_by(desc(RiskPublicPostRecord.public_seq))
                    .first()
                )
                next_seq = (last.public_seq if last else 0) + 1
                rec = RiskPublicPostRecord(
                    run_id=run_id,
                    public_seq=next_seq,
                    round_no=round_no,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    sender_tier=sender_tier,
                    kind=kind,
                    body=body,
                    reply_to=reply_to,
                    evidence_refs_json=_jdump(evidence_refs or []),
                    request_id=req_id,
                )
                s.add(rec)
                s.flush()
                return _post_to_dict(rec), True

    def list_public_posts(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        before_seq: Optional[int] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """分页读取公共黑板（after_seq 与 before_seq 互斥）。"""
        if after_seq > 0 and before_seq is not None:
            raise ValueError("after_seq 与 before_seq 不能同时指定")
        capped = max(1, min(limit, 200))
        with self.db.get_session() as s:
            q = s.query(RiskPublicPostRecord).filter(RiskPublicPostRecord.run_id == run_id)
            if before_seq is not None:
                rows = (
                    q.filter(RiskPublicPostRecord.public_seq < before_seq)
                    .order_by(desc(RiskPublicPostRecord.public_seq))
                    .limit(capped + 1)
                    .all()
                )
                has_more = len(rows) > capped
                page = list(reversed(rows[:capped]))
                next_cursor = page[0].public_seq if page and has_more else None
            else:
                rows = (
                    q.filter(RiskPublicPostRecord.public_seq > after_seq)
                    .order_by(asc(RiskPublicPostRecord.public_seq))
                    .limit(capped + 1)
                    .all()
                )
                has_more = len(rows) > capped
                page = rows[:capped]
                next_cursor = page[-1].public_seq if page and has_more else None
            return {
                "items": [_post_to_dict(p) for p in page],
                "next_cursor": next_cursor,
                "has_more": has_more,
            }

    def list_recent_public_posts(self, run_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        """返回置顶目标帖 + 最新 (limit-1) 条公帖（升序），避免长任务遗漏最新讨论。"""
        capped = max(1, min(limit, 500))
        with self.db.get_session() as s:
            goal = (
                s.query(RiskPublicPostRecord)
                .filter(
                    RiskPublicPostRecord.run_id == run_id,
                    RiskPublicPostRecord.kind == "goal",
                )
                .order_by(asc(RiskPublicPostRecord.public_seq))
                .first()
            )
            recent_rows = (
                s.query(RiskPublicPostRecord)
                .filter(RiskPublicPostRecord.run_id == run_id)
                .order_by(desc(RiskPublicPostRecord.public_seq))
                .limit(capped)
                .all()
            )
            recent_rows.reverse()
            seen = {r.post_id for r in recent_rows}
            out: List[Dict[str, Any]] = []
            if goal is not None and goal.post_id not in seen:
                out.append(_post_to_dict(goal))
                if len(recent_rows) >= capped:
                    recent_rows = recent_rows[1:]
            out.extend(_post_to_dict(r) for r in recent_rows)
            return out

    def get_public_post(self, run_id: str, post_id: str) -> Optional[Dict[str, Any]]:
        with self.db.get_session() as s:
            p = (
                s.query(RiskPublicPostRecord)
                .filter(RiskPublicPostRecord.run_id == run_id, RiskPublicPostRecord.post_id == post_id)
                .first()
            )
            return _post_to_dict(p) if p else None

    def latest_public_seq(self, run_id: str) -> int:
        with self.db.get_session() as s:
            p = (
                s.query(RiskPublicPostRecord.public_seq)
                .filter(RiskPublicPostRecord.run_id == run_id)
                .order_by(desc(RiskPublicPostRecord.public_seq))
                .first()
            )
            return int(p[0]) if p else 0

    # ── Rounds ───────────────────────────────────────────────────────────

    def upsert_round(
        self,
        *,
        run_id: str,
        round_no: int,
        question: str,
        criteria: Optional[List[str]] = None,
        expected_members: Optional[List[str]] = None,
        state: str = "open",
        deadline_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        with self._write_lock:
            with self.db.get_session() as s:
                rec = (
                    s.query(RiskRoundRecord)
                    .filter(RiskRoundRecord.run_id == run_id, RiskRoundRecord.round_no == round_no)
                    .first()
                )
                if rec is None:
                    rec = RiskRoundRecord(
                        run_id=run_id,
                        round_no=round_no,
                        question=question,
                        criteria_json=_jdump(criteria or []),
                        expected_members_json=_jdump(expected_members or []),
                        state=state,
                        deadline_at=deadline_at,
                    )
                    s.add(rec)
                else:
                    rec.question = question
                    if criteria is not None:
                        rec.criteria_json = _jdump(criteria)
                    if expected_members is not None:
                        rec.expected_members_json = _jdump(expected_members)
                    rec.state = state
                    rec.deadline_at = deadline_at
                    rec.updated_at = _utcnow()
                s.flush()
                return _round_to_dict(rec)

    def complete_round_review(
        self,
        *,
        run_id: str,
        round_no: int,
        report_refs: Dict[str, str],
        missing_members: List[str],
        public_cutoff: int,
        decision: Dict[str, Any],
    ) -> bool:
        with self._write_lock:
            with self.db.get_session() as s:
                rec = (
                    s.query(RiskRoundRecord)
                    .filter(RiskRoundRecord.run_id == run_id, RiskRoundRecord.round_no == round_no)
                    .first()
                )
                if rec is None:
                    return False
                rec.report_refs_json = _jdump(report_refs)
                rec.missing_members_json = _jdump(missing_members)
                rec.public_cutoff = public_cutoff
                rec.decision_json = _jdump(decision)
                rec.state = "completed"
                rec.updated_at = _utcnow()
                return True

    def list_rounds(self, run_id: str) -> List[Dict[str, Any]]:
        with self.db.get_session() as s:
            rows = (
                s.query(RiskRoundRecord)
                .filter(RiskRoundRecord.run_id == run_id)
                .order_by(asc(RiskRoundRecord.round_no))
                .all()
            )
            return [_round_to_dict(r) for r in rows]

    # ── Assignments ──────────────────────────────────────────────────────

    def create_assignment(
        self,
        *,
        run_id: str,
        supervisor_id: str,
        issued_by: str,
        objective: str,
        resource_refs: Optional[List[str]] = None,
        allowed_actions: Optional[List[str]] = None,
        criteria: Optional[List[str]] = None,
        scope_version: int = 1,
    ) -> Dict[str, Any]:
        with self._write_lock:
            with self.db.get_session() as s:
                rec = RiskAssignmentRecord(
                    run_id=run_id,
                    supervisor_id=supervisor_id,
                    issued_by=issued_by,
                    scope_version=scope_version,
                    objective=objective,
                    resource_refs_json=_jdump(resource_refs or []),
                    allowed_actions_json=_jdump(allowed_actions or []),
                    criteria_json=_jdump(criteria or []),
                    state="active",
                )
                s.add(rec)
                s.flush()
                return {
                    "assignment_id": rec.assignment_id,
                    "run_id": rec.run_id,
                    "supervisor_id": rec.supervisor_id,
                    "issued_by": rec.issued_by,
                    "scope_version": rec.scope_version,
                    "objective": rec.objective,
                    "resource_refs": _jload(rec.resource_refs_json, []),
                    "allowed_actions": _jload(rec.allowed_actions_json, []),
                    "criteria": _jload(rec.criteria_json, []),
                    "state": rec.state,
                }

    def get_assignment(self, run_id: str, assignment_id: str) -> Optional[Dict[str, Any]]:
        with self.db.get_session() as s:
            rec = (
                s.query(RiskAssignmentRecord)
                .filter(
                    RiskAssignmentRecord.run_id == run_id,
                    RiskAssignmentRecord.assignment_id == assignment_id,
                )
                .first()
            )
            if rec is None:
                return None
            return {
                "assignment_id": rec.assignment_id,
                "run_id": rec.run_id,
                "supervisor_id": rec.supervisor_id,
                "issued_by": rec.issued_by,
                "scope_version": rec.scope_version,
                "objective": rec.objective,
                "resource_refs": _jload(rec.resource_refs_json, []),
                "allowed_actions": _jload(rec.allowed_actions_json, []),
                "criteria": _jload(rec.criteria_json, []),
                "state": rec.state,
            }

    # ── Actions & Autonomy Quota ─────────────────────────────────────────

    def reserve_autonomous_action(
        self,
        *,
        run_id: str,
        action_id: str,
        round_no: int,
        supervisor_id: str,
        assignment_id: str,
        scope_version: int,
        operation_key: str,
        check_kind: str,
        max_per_supervisor: int,
        autonomy_depth: int,
        max_autonomy_depth: int,
        parent_action_id: str = "",
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """原子校验幂等、深度、去重并预占主管自主任务次数（严禁存私聊信息）。"""
        if autonomy_depth > max_autonomy_depth:
            return False, "autonomy_depth_exceeded", None
        with self._write_lock:
            with self.db.get_session() as s:
                # 1. action_id 幂等
                by_id = (
                    s.query(RiskActionRecord)
                    .filter(RiskActionRecord.action_id == action_id)
                    .first()
                )
                if by_id is not None:
                    return True, "duplicate_action_id", {
                        "action_id": by_id.action_id,
                        "state": by_id.state,
                        "result_ref": by_id.result_ref,
                    }
                # 2. operation_key 去重（跨轮、跨线程、换 Runner 都不重置）
                if operation_key:
                    by_op = (
                        s.query(RiskActionRecord)
                        .filter(
                            RiskActionRecord.run_id == run_id,
                            RiskActionRecord.operation_key == operation_key,
                        )
                        .first()
                    )
                    if by_op is not None:
                        return False, "duplicate_operation", {
                            "action_id": by_op.action_id,
                            "state": by_op.state,
                            "result_ref": by_op.result_ref,
                        }
                # 3. 个人配额原子预占
                quota = (
                    s.query(RiskAutonomyUsageRecord)
                    .filter(
                        RiskAutonomyUsageRecord.run_id == run_id,
                        RiskAutonomyUsageRecord.supervisor_id == supervisor_id,
                    )
                    .first()
                )
                if quota is None:
                    quota = RiskAutonomyUsageRecord(
                        run_id=run_id,
                        supervisor_id=supervisor_id,
                        reserved_count=0,
                        started_count=0,
                        version=0,
                    )
                    s.add(quota)
                    s.flush()
                if quota.reserved_count >= max_per_supervisor:
                    return False, "supervisor_quota_exhausted", None
                quota.reserved_count += 1
                quota.version += 1
                rec = RiskActionRecord(
                    action_id=action_id,
                    run_id=run_id,
                    round_no=round_no,
                    actor_id=supervisor_id,
                    assignment_id=assignment_id,
                    scope_version=scope_version,
                    operation_key=operation_key,
                    check_kind=check_kind,
                    parent_action_id=parent_action_id,
                    autonomy_depth=autonomy_depth,
                    state="pending",
                )
                s.add(rec)
                s.flush()
                return True, "reserved", {
                    "action_id": rec.action_id,
                    "state": rec.state,
                    "reserved_count": quota.reserved_count,
                }

    def get_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        with self.db.get_session() as s:
            rec = s.query(RiskActionRecord).filter(RiskActionRecord.action_id == action_id).first()
            if rec is None:
                return None
            return {
                "action_id": rec.action_id,
                "run_id": rec.run_id,
                "round_no": rec.round_no,
                "actor_id": rec.actor_id,
                "assignment_id": rec.assignment_id,
                "scope_version": rec.scope_version,
                "operation_key": rec.operation_key,
                "check_kind": rec.check_kind,
                "parent_action_id": rec.parent_action_id,
                "autonomy_depth": rec.autonomy_depth,
                "state": rec.state,
                "result_ref": rec.result_ref,
            }

    def get_autonomy_usage(self, run_id: str, supervisor_id: str) -> Dict[str, int]:
        with self.db.get_session() as s:
            q = (
                s.query(RiskAutonomyUsageRecord)
                .filter(
                    RiskAutonomyUsageRecord.run_id == run_id,
                    RiskAutonomyUsageRecord.supervisor_id == supervisor_id,
                )
                .first()
            )
            if q is None:
                return {"reserved_count": 0, "started_count": 0}
            return {"reserved_count": q.reserved_count, "started_count": q.started_count}

    def delete_session_runs(self, session_id: str) -> int:
        """按会话清理所有 Risk 公共数据。"""
        with self._write_lock:
            with self.db.get_session() as s:
                run_ids = [
                    r[0]
                    for r in s.query(RiskRunRecord.run_id)
                    .filter(RiskRunRecord.session_id == session_id)
                    .all()
                ]
                if not run_ids:
                    return 0
                for model in (
                    RiskPublicPostRecord,
                    RiskRoundRecord,
                    RiskMemberRecord,
                    RiskAssignmentRecord,
                    RiskActionRecord,
                    RiskAutonomyUsageRecord,
                ):
                    s.query(model).filter(getattr(model, "run_id").in_(run_ids)).delete(synchronize_session=False)
                count = (
                    s.query(RiskRunRecord)
                    .filter(RiskRunRecord.session_id == session_id)
                    .delete(synchronize_session=False)
                )
                return int(count or 0)


_risk_repo: Optional[RiskRepository] = None
_risk_repo_lock = threading.Lock()


def get_risk_repo() -> RiskRepository:
    global _risk_repo
    if _risk_repo is None:
        with _risk_repo_lock:
            if _risk_repo is None:
                _risk_repo = RiskRepository()
    return _risk_repo
