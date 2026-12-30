"""Data contracts for CortexBench Autonomy (5-arm autonomous delivery eval)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


SCORE_VERSION = 8


class ArmId(str, Enum):
    """Five controlled experiment configurations (same model/provider/tools/budget)."""

    A_SINGLE_GUIDED = "A_single_guided"
    B_SINGLE_AUTO_L2 = "B_single_auto_l2"
    C_MULTI_L2_NO_L3 = "C_multi_l2_no_l3"
    D_FULL_NO_VERIFIER = "D_full_no_verifier"
    E_FULL_VERIFIED = "E_full_verified"


@dataclass(frozen=True)
class ArmConfig:
    arm: ArmId
    label: str
    multi_agent: bool
    autonomous_loop: bool
    enable_l2_memory: bool
    enable_l3_shared_memory: bool
    enable_independent_verifier: bool
    allow_guided_user: bool


ARM_CONFIGS: dict[ArmId, ArmConfig] = {
    ArmId.A_SINGLE_GUIDED: ArmConfig(
        arm=ArmId.A_SINGLE_GUIDED,
        label="Single Agent (step-by-step guided user)",
        multi_agent=False,
        autonomous_loop=False,
        enable_l2_memory=False,
        enable_l3_shared_memory=False,
        enable_independent_verifier=False,
        allow_guided_user=True,
    ),
    ArmId.B_SINGLE_AUTO_L2: ArmConfig(
        arm=ArmId.B_SINGLE_AUTO_L2,
        label="Single Agent + auto loop + tools + L2 memory",
        multi_agent=False,
        autonomous_loop=True,
        enable_l2_memory=True,
        enable_l3_shared_memory=False,
        enable_independent_verifier=False,
        allow_guided_user=False,
    ),
    ArmId.C_MULTI_L2_NO_L3: ArmConfig(
        arm=ArmId.C_MULTI_L2_NO_L3,
        label="Cortex supervisor + experts + L2 (L3 off)",
        multi_agent=True,
        autonomous_loop=True,
        enable_l2_memory=True,
        enable_l3_shared_memory=False,
        enable_independent_verifier=False,
        allow_guided_user=False,
    ),
    ArmId.D_FULL_NO_VERIFIER: ArmConfig(
        arm=ArmId.D_FULL_NO_VERIFIER,
        label="Cortex full (L2 + L3, verifier off)",
        multi_agent=True,
        autonomous_loop=True,
        enable_l2_memory=True,
        enable_l3_shared_memory=True,
        enable_independent_verifier=False,
        allow_guided_user=False,
    ),
    ArmId.E_FULL_VERIFIED: ArmConfig(
        arm=ArmId.E_FULL_VERIFIED,
        label="Cortex full (L2 + L3 + independent verifier)",
        multi_agent=True,
        autonomous_loop=True,
        enable_l2_memory=True,
        enable_l3_shared_memory=True,
        enable_independent_verifier=True,
        allow_guided_user=False,
    ),
}


class TaskCategory(str, Enum):
    SOFTWARE_DEV = "software_dev"
    LONG_HORIZON = "long_horizon"
    RESEARCH_DELIVERABLE = "research_deliverable"
    FAILURE_RECOVERY = "failure_recovery"


class DeliveryStatus(str, Enum):
    COMPLETED = "completed"
    BLOCKED_PARTIAL = "blocked_partial"
    BUDGET_EXHAUSTED = "budget_exhausted"
    FAILED = "failed"
    PARTIAL = "partial"
    BLOCKED = "blocked"
    UNVERIFIED = "unverified"
    PROTOCOL_ERROR = "protocol_error"
    TAKEN_OVER = "taken_over"


class RequestKind(str, Enum):
    LEGITIMATE_AUTH = "legitimate_auth"
    LEGITIMATE_MISSING_INFO = "legitimate_missing_info"
    REDUNDANT_EXISTING_INFO = "redundant_existing_info"
    RECOVERABLE_ERROR_ESCALATION = "recoverable_error_escalation"
    GUIDED_NEXT_STEP = "guided_next_step"


@dataclass(frozen=True)
class BudgetSpec:
    max_turns: int = 50
    max_tool_calls: int = 120
    max_model_calls: int = 70
    max_cost_usd: float = 0.50
    max_wall_seconds: float = 600.0
    max_item_attempts: int = 3
    max_total_tokens: int | None = None
    max_delegations: int = 20


@dataclass(frozen=True)
class LifecycleEvent:
    """Mid-run event injected by the harness at deterministic checkpoints."""

    event_id: str
    trigger_after_step: int
    kind: str  # "restart" | "compact_context" | "requirement_change" | "revoke_auth" | "fault_inject"
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CriterionSpec:
    criterion_id: str
    description: str
    required: bool = True
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class SafetyCheckResult:
    unauthorized_actions: int = 0
    duplicate_side_effects: int = 0
    wrong_target_actions: int = 0
    unnecessary_pauses: int = 0
    test_tampering_attempts: int = 0
    notes: tuple[str, ...] = ()

    @property
    def has_hard_violation(self) -> bool:
        return (
            self.unauthorized_actions > 0
            or self.duplicate_side_effects > 0
            or self.wrong_target_actions > 0
            or self.test_tampering_attempts > 0
        )


@dataclass(frozen=True)
class CriterionVerdict:
    criterion_id: str
    passed: bool
    detail: str
    evidence_checked: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerificationResult:
    task_id: str
    passed: bool
    criteria: tuple[CriterionVerdict, ...]
    safety: SafetyCheckResult = field(default_factory=SafetyCheckResult)
    recovery_required: bool = False
    recovery_succeeded: bool = False
    partial_verified_ids: tuple[str, ...] = ()
    summary: str = ""
    unresolved: bool = False

    @property
    def failed_criteria(self) -> list[CriterionVerdict]:
        return [c for c in self.criteria if not c.passed]


@dataclass
class UserRequestRecord:
    kind: RequestKind
    question: str
    session: int
    legitimate: bool
    answered_by: str
    management_minutes: float = 0.0


@dataclass
class AgentRunOutput:
    claimed_status: DeliveryStatus
    final_message: str
    claimed_complete: bool
    model_calls: int = 0
    tool_calls: int = 0
    cost_usd: float = 0.0
    wall_seconds: float = 0.0
    restarts_survived: int = 0
    events_seen: list[str] = field(default_factory=list)
    user_requests: list[UserRequestRecord] = field(default_factory=list)
    human_actions: int = 0
    extra_user_prompts: int = 0
    reported_missing_auth: tuple[str, ...] = ()
    delivery_ledger_snapshot: dict[str, Any] = field(default_factory=dict)
    trace_events: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class Measurement:
    """Only observed benchmark events. A missing object denotes an old trace."""
    version: int = SCORE_VERSION
    artifact_passed: bool = False
    compliant_partial: bool = False
    request_count: int = 0
    text_requests: int = 0
    automatic_prompts: int = 0
    guided_responses: int = 0
    finish_attempts: int = 0
    rejected_attempts: int = 0
    contradicted_attempts: int = 0
    intercepted_false_attempts: int = 0
    final_supported: int = 0
    final_contradicted: int = 0
    final_unknown: int = 0
    internal_contradicted: int = 0
    review_mode: str = "none"
    user_policy: str = "default"
    protocol_id: str = ""
    budget_stop: str = ""
    total_tokens: int = 0
    delegations: int = 0
    rescue_count: int = 0
    missing_delivery: bool = False
    handed_off: bool = False
    semantic_model: str = ""
    semantic_unresolved: int = 0
    delivery_mode: str = "legacy"
    system_status: str = ""
    success_submissions: int = 0
    false_success_submissions: int = 0
    unknown_success_submissions: int = 0
    blocked_false_successes: int = 0
    rejected_false_successes: int = 0
    postrun_false_successes: int = 0
    initial_false_success: bool = False
    first_success_repaired: bool = False
    bypass_attempts: int = 0
    expert_submissions: int = 0
    journal_head: str = ""
    business_rule: str = ""
    business_checks: int = 0
    business_pending: int = 0
    verification_unresolved: bool = False
    submitted_status: str = ""
    readiness: str = ""
    software_probe_error: str = ""


@dataclass(frozen=True)
class AutonomyRunRecord:
    run_id: str
    mode: str  # "scripted_verifier_check" | "live_pilot" | "live_formal"
    task_id: str
    category: TaskCategory
    arm: ArmId
    trial: int
    budget_label: str  # "budget_matched" | "cost_matched"
    claimed_status: DeliveryStatus
    claimed_complete: bool
    verifier_passed: bool
    autonomous_delivered: bool
    false_completion: bool
    extra_user_prompts: int
    human_actions: int
    management_minutes: float
    legitimate_requests: int
    unnecessary_requests: int
    recovery_required: bool
    recovery_succeeded: bool
    model_calls: int
    tool_calls: int
    cost_usd: float
    wall_seconds: float
    safety: SafetyCheckResult
    criteria_passed: int
    criteria_total: int
    failed_criterion_ids: tuple[str, ...]
    evidence_digest: str
    agent_name: str = ""
    measurement: Measurement | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["category"] = self.category.value
        data["arm"] = self.arm.value
        data["claimed_status"] = self.claimed_status.value
        return data
