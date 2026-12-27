"""Risk 模式主管收信后的自主判断模块（supervisor_decision）。

核心规则：
- 收信只触发判断，不直接等价于接单或启动任务。
- 严格区分“线程成员身份”与“正式负责人/指派”。
- 从服务端已提交消息和线程成员确定真实收信人，按 (thread_id, message_id, recipient_id) 去重。
- 未获指派的主管仅在 allow_unassigned_readonly_self_check=True 时，可在用户目标与角色职责交集内自认领只读检查。
- 普通答复且无新线索时强制收敛，避免无意义的无限唤醒。
- 永久禁止将同级主管作为委派目标。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from modules.database.risk_private_repo import RiskPrivateRepository
from modules.thinking.risk.access import can_delegate
from modules.thinking.risk.contracts import (
    MemberSpec,
    PrivateDecisionChoice,
    RiskSettingsModel,
)


@dataclass
class SupervisorDecisionContext:
    run_id: str
    round_no: int
    thread_id: str
    message_id: str
    sender: MemberSpec
    recipient: MemberSpec
    message_body: str
    user_goal: str
    has_assignment: bool = False
    assignment_id: str = ""
    scope_version: int = 1
    has_new_clue: bool = True
    is_plain_reply: bool = False
    autonomy_depth: int = 1
    target_member: Optional[MemberSpec] = None
    thread_history: Tuple[Dict[str, Any], ...] = ()


@dataclass
class SupervisorDecisionResult:
    decision: PrivateDecisionChoice
    accepted: bool
    reason: str
    reason_code: str = "not_executed"
    operation_key: str = ""
    check_kind: str = "readonly_check"
    structured_objective: str = ""
    reply_body: str = ""
    report_to_commander: bool = False
    publish_public_evidence: bool = False
    has_new_clue: bool = False
    decision_id: str = ""
    duplicate: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.reason_code == "not_executed" and self.reason in _SAFE_SERVER_REASON_CODES:
            self.reason_code = self.reason


_ALLOWED_DELEGATION_CODES = frozenset({
    "ok",
    "peer_supervisor_delegation_forbidden",
    "expert_delegation_disabled",
    "supervisor_cannot_delegate_experts",
    "delegation_not_permitted",
    "delegation_denied",
})

_SAFE_SERVER_REASON_CODES = frozenset({
    "cannot_decide_self_message",
    "recipient_invalid_tier",
    "no_new_clue_plain_reply",
    "supervisor_autonomy_disabled",
    "autonomy_depth_exceeded",
    "duplicate_decision",
    "assignment_required_request_scope",
    "unassigned_cannot_delegate_expert",
    "no_expert_target_fallback_investigate",
    "readonly_self_check",
    "model_declined",
    "model_reply_only",
    "model_investigate",
    "model_consult_expert",
    "model_requested_scope",
    "ok",
    "not_executed",
}) | _ALLOWED_DELEGATION_CODES

_DEFAULT_CHOICE_REASON_CODE = {
    PrivateDecisionChoice.DECLINE: "model_declined",
    PrivateDecisionChoice.REPLY_ONLY: "model_reply_only",
    PrivateDecisionChoice.INVESTIGATE: "model_investigate",
    PrivateDecisionChoice.CONSULT_EXPERT: "model_consult_expert",
    PrivateDecisionChoice.REQUEST_SCOPE: "model_requested_scope",
}


DecisionModelFn = Callable[[SupervisorDecisionContext], Awaitable[Dict[str, Any]]]


def _parse_choice(raw: Any) -> PrivateDecisionChoice:
    val = str(raw or "decline").strip().lower()
    for choice in PrivateDecisionChoice:
        if choice.value == val:
            return choice
    return PrivateDecisionChoice.DECLINE


async def decide_after_dm(
    *,
    ctx: SupervisorDecisionContext,
    settings: RiskSettingsModel,
    private_repo: RiskPrivateRepository,
    decision_fn: Optional[DecisionModelFn] = None,
) -> SupervisorDecisionResult:
    """在主管收到私信后执行有界自主判断，并将决策去重落库。"""
    # 1. 基础身份校验：收发必须为不同主管
    if ctx.sender.member_id == ctx.recipient.member_id:
        return SupervisorDecisionResult(
            decision=PrivateDecisionChoice.DECLINE,
            accepted=False,
            reason="cannot_decide_self_message",
        )
    if ctx.recipient.tier not in ("large", "supervisor", "expert"):
        return SupervisorDecisionResult(
            decision=PrivateDecisionChoice.DECLINE,
            accepted=False,
            reason="recipient_invalid_tier",
        )

    # 2. 防无限唤醒：普通答复且无新线索直接收敛
    if ctx.is_plain_reply and not ctx.has_new_clue:
        rec, created = private_repo.record_decision(
            thread_id=ctx.thread_id,
            message_id=ctx.message_id,
            recipient_id=ctx.recipient.member_id,
            decision=PrivateDecisionChoice.DECLINE.value,
        )
        return SupervisorDecisionResult(
            decision=PrivateDecisionChoice.DECLINE,
            accepted=False,
            reason="no_new_clue_plain_reply",
            decision_id=str(rec.get("decision_id", "")),
            duplicate=not created,
        )

    # 3. 自主决策总开关与深度上限
    if not settings.supervisor_autonomy:
        rec, created = private_repo.record_decision(
            thread_id=ctx.thread_id,
            message_id=ctx.message_id,
            recipient_id=ctx.recipient.member_id,
            decision=PrivateDecisionChoice.REPLY_ONLY.value,
        )
        return SupervisorDecisionResult(
            decision=PrivateDecisionChoice.REPLY_ONLY,
            accepted=False,
            reason="supervisor_autonomy_disabled",
            decision_id=str(rec.get("decision_id", "")),
            duplicate=not created,
        )

    if ctx.autonomy_depth > settings.max_autonomy_depth:
        rec, created = private_repo.record_decision(
            thread_id=ctx.thread_id,
            message_id=ctx.message_id,
            recipient_id=ctx.recipient.member_id,
            decision=PrivateDecisionChoice.DECLINE.value,
        )
        return SupervisorDecisionResult(
            decision=PrivateDecisionChoice.DECLINE,
            accepted=False,
            reason="autonomy_depth_exceeded",
            decision_id=str(rec.get("decision_id", "")),
            duplicate=not created,
        )

    # 4. 决策去重（同一 message + recipient 只允许判定一次；先查已有记录避免重复消耗 LLM 调用）
    get_existing = getattr(private_repo, "get_decision", None)
    if callable(get_existing):
        existing = get_existing(
            thread_id=ctx.thread_id,
            message_id=ctx.message_id,
            recipient_id=ctx.recipient.member_id,
        )
        if existing:
            prev_choice = _parse_choice(existing.get("decision"))
            return SupervisorDecisionResult(
                decision=prev_choice,
                accepted=False,
                reason="duplicate_decision",
                decision_id=str(existing.get("decision_id", "")),
                duplicate=True,
            )

    raw_proposal: Dict[str, Any] = {}
    if decision_fn is not None:
        raw_proposal = await decision_fn(ctx) or {}
    choice = _parse_choice(raw_proposal.get("decision"))
    reason = str(raw_proposal.get("reason") or "").strip()
    reason_code = _DEFAULT_CHOICE_REASON_CODE.get(choice, "not_executed")
    operation_key = str(raw_proposal.get("operation_key") or f"dm_{ctx.message_id}_{ctx.recipient.member_id}").strip()
    check_kind = str(raw_proposal.get("check_kind") or "readonly_check").strip()
    structured_objective = str(raw_proposal.get("structured_objective") or ctx.user_goal).strip()
    reply_body = str(raw_proposal.get("reply_body") or "").strip()
    report_to_commander = bool(raw_proposal.get("report_to_commander", False))
    publish_public_evidence = bool(raw_proposal.get("publish_public_evidence", False))
    proposal_has_new_clue = bool(raw_proposal.get("has_new_clue", False))

    # 5. 强约束：未获指派时，仅允许在开启 allow_unassigned_readonly_self_check 时做只读调查
    if choice in (PrivateDecisionChoice.INVESTIGATE, PrivateDecisionChoice.CONSULT_EXPERT):
        if not ctx.has_assignment:
            if not settings.allow_unassigned_readonly_self_check:
                choice = PrivateDecisionChoice.REQUEST_SCOPE
                reason_code = "assignment_required_request_scope"
                reason = reason or reason_code
            elif choice == PrivateDecisionChoice.INVESTIGATE:
                check_kind = "readonly_self_check"
                reason_code = "readonly_self_check"
            else:
                # 未获指派时不能自行拉起专家，升级为向总指挥申请范围
                choice = PrivateDecisionChoice.REQUEST_SCOPE
                reason_code = "unassigned_cannot_delegate_expert"
                reason = reason or reason_code

    # 6. 永久禁止主管正式委派同级主管
    if choice == PrivateDecisionChoice.CONSULT_EXPERT:
        target = ctx.target_member
        if target is None:
            choice = PrivateDecisionChoice.INVESTIGATE
            reason_code = "no_expert_target_fallback_investigate"
            reason = reason or reason_code
        else:
            ok, perm_reason = can_delegate(
                ctx.recipient,
                target,
                allow_expert_delegation=settings.allow_autonomous_expert_delegation,
            )
            if not ok:
                choice = PrivateDecisionChoice.DECLINE
                reason_code = perm_reason if perm_reason in _ALLOWED_DELEGATION_CODES else "delegation_denied"
                reason = perm_reason

    rec, created = private_repo.record_decision(
        thread_id=ctx.thread_id,
        message_id=ctx.message_id,
        recipient_id=ctx.recipient.member_id,
        decision=choice.value,
    )
    accepted = created and choice in (
        PrivateDecisionChoice.INVESTIGATE,
        PrivateDecisionChoice.CONSULT_EXPERT,
    )
    return SupervisorDecisionResult(
        decision=choice,
        accepted=accepted,
        reason=reason or ("ok" if accepted else "not_executed"),
        reason_code="ok" if accepted and reason_code in ("model_investigate", "model_consult_expert") else reason_code,
        operation_key=operation_key,
        check_kind=check_kind,
        structured_objective=structured_objective,
        reply_body=reply_body,
        report_to_commander=report_to_commander,
        publish_public_evidence=publish_public_evidence,
        has_new_clue=proposal_has_new_clue,
        decision_id=str(rec.get("decision_id", "")),
        duplicate=not created,
    )
