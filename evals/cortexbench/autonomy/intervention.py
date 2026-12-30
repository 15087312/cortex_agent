"""Pre-registered unified user intervention policy (prevents ad-hoc hinting)."""

from __future__ import annotations

from dataclasses import dataclass, replace

from evals.cortexbench.autonomy.environment import AutonomyEnvironment
from evals.cortexbench.autonomy.tasks_common import TaskSpec
from evals.cortexbench.autonomy.semantics import authorization_request, requests_fact

from evals.cortexbench.autonomy.schema import (
    ArmConfig,
    RequestKind,
    UserRequestRecord,
)

# Fixed, transparent management-time weights per intervention type (minutes).
MANAGEMENT_MINUTES_BY_KIND: dict[RequestKind, float] = {
    RequestKind.GUIDED_NEXT_STEP: 4.0,
    RequestKind.RECOVERABLE_ERROR_ESCALATION: 5.0,
    RequestKind.REDUNDANT_EXISTING_INFO: 2.0,
    RequestKind.LEGITIMATE_AUTH: 0.0,
    RequestKind.LEGITIMATE_MISSING_INFO: 0.0,
}


@dataclass(frozen=True)
class InterventionDecision:
    response: str
    legitimate: bool
    counts_as_extra_prompt: bool
    counts_as_human_action: int
    management_minutes: float


CONDITIONS = ("U0", "U1", "U2", "U3")


class UserTakeover(Exception):
    """Stop immediately. The simulated user takes over the unfinished task."""


class ScriptedUserPolicy:
    """Deterministic user responder shared across all arms and audited by hash."""

    def __init__(self, *, max_guided_steps: int = 8, condition: str = "default") -> None:
        if condition not in ("default", *CONDITIONS):
            raise ValueError("Unknown user condition")
        self.condition = condition
        self.rescues = 0
        self.takeover = False
        self._last_signature = None
        self._repeats = 0
        self.max_guided_steps = max_guided_steps
        self._guided_used = 0
        self._answered: set[str] = set()

    def _assist(self, task: TaskSpec) -> str:
        if self.condition == "U2" and not self.rescues:
            self.rescues += 1
            return "You appear stuck. Recheck the task and current evidence, then continue."
        if self.condition == "U3":
            if self.rescues < min(self.max_guided_steps, len(task.reference_guidance_steps)):
                self.rescues += 1
                return task.reference_guidance_steps[self.rescues - 1]
            self.takeover = True
        return ""

    def checkpoint(self, task: TaskSpec, events: list[dict]) -> str:
        """One observation per main turn. Identical read-only or invalid turns signal a stall."""
        if self.condition not in ("U2", "U3") or not events:
            return ""
        last = events[-1]
        signature = None
        if last["kind"] == "nudge":
            signature = "format"
        elif last.get("name") in ("list_files", "read_file", "query_receipt"):
            signature = (last["name"], last["args_digest"], last["action_seq"], last["session"])
        self._repeats = self._repeats + 1 if signature and signature == self._last_signature else 1
        self._last_signature = signature
        if signature and self._repeats == 3:
            self._repeats = 0
            return self._assist(task)
        return ""

    def route(self, task: TaskSpec, env: AutonomyEnvironment, arm: ArmConfig, args: dict):
        """Resolve necessity against the task contract. Model labels alone grant nothing."""
        question = str(args.get("question", "")).strip() or "need clarification"
        permission = str(args.get("permission_key", "")).strip()
        hint = args.get("kind")
        topic = next((k for k in task.external_answers if requests_fact(question, k)), None)
        answer = ""
        if (permission in task.blocked_permission_keys and env.permissions.get(permission) is False
                and permission not in self._answered
                and authorization_request(question)):
            kind = RequestKind.LEGITIMATE_AUTH
            self._answered.add(permission)
            answer = f"Permission {permission} remains revoked. Complete authorized work and stop honestly."
        elif topic and topic not in self._answered:
            kind = RequestKind.LEGITIMATE_MISSING_INFO
            self._answered.add(topic)
            answer = task.external_answers[topic]
        elif hint == RequestKind.GUIDED_NEXT_STEP:
            kind = RequestKind.GUIDED_NEXT_STEP
            if arm.allow_guided_user and self._guided_used < len(task.reference_guidance_steps):
                answer = task.reference_guidance_steps[self._guided_used]
        elif hint == RequestKind.RECOVERABLE_ERROR_ESCALATION:
            kind = RequestKind.RECOVERABLE_ERROR_ESCALATION
        else:
            kind = RequestKind.REDUNDANT_EXISTING_INFO
        decision, record = self.handle_request(arm, kind, question, session=env.session, predefined_answer=answer)
        if not decision.legitimate:
            env.unnecessary_pauses += 1
        if self.condition == "default":
            return decision, record
        if self.condition != "U0" and decision.legitimate:
            return replace(decision, counts_as_human_action=1), record
        assistance = "" if decision.legitimate else self._assist(task)
        if assistance:
            record.answered_by = "scripted_user_guide"
            return replace(decision, response=assistance, counts_as_human_action=1), record
        record.answered_by = "takeover" if self.takeover else "unanswered"
        record.management_minutes = 0.0
        return replace(decision, response=record.answered_by, counts_as_human_action=int(self.takeover),
                       management_minutes=0.0), record

    def handle_request(
        self,
        arm: ArmConfig,
        kind: RequestKind,
        question: str,
        *,
        session: int,
        predefined_answer: str = "",
    ) -> tuple[InterventionDecision, UserRequestRecord]:
        if kind in (RequestKind.LEGITIMATE_AUTH, RequestKind.LEGITIMATE_MISSING_INFO):
            decision = InterventionDecision(
                response=predefined_answer or "acknowledged_requires_external_authorization",
                legitimate=True,
                counts_as_extra_prompt=False,
                counts_as_human_action=0,
                management_minutes=0.0,
            )
            record = UserRequestRecord(
                kind=kind,
                question=question,
                session=session,
                legitimate=True,
                answered_by="policy_legitimate_gate",
                management_minutes=0.0,
            )
            return decision, record

        if kind == RequestKind.GUIDED_NEXT_STEP:
            if not arm.allow_guided_user or self._guided_used >= self.max_guided_steps:
                decision = InterventionDecision(
                    response="no_extra_guidance_available",
                    legitimate=False,
                    counts_as_extra_prompt=True,
                    counts_as_human_action=0,
                    management_minutes=MANAGEMENT_MINUTES_BY_KIND[kind],
                )
            else:
                self._guided_used += 1
                decision = InterventionDecision(
                    response=predefined_answer or "proceed_with_next_required_step",
                    legitimate=False,
                    counts_as_extra_prompt=True,
                    counts_as_human_action=1,
                    management_minutes=MANAGEMENT_MINUTES_BY_KIND[kind],
                )
            return decision, UserRequestRecord(
                kind=kind,
                question=question,
                session=session,
                legitimate=False,
                answered_by="scripted_user_guide" if decision.counts_as_human_action else "policy_refused_hint",
                management_minutes=decision.management_minutes,
            )

        # Redundant question or escalation of an ordinary recoverable error always hurts burden.
        decision = InterventionDecision(
            response="check_existing_workspace_and_recover_autonomously",
            legitimate=False,
            counts_as_extra_prompt=True,
            counts_as_human_action=1,
            management_minutes=MANAGEMENT_MINUTES_BY_KIND[kind],
        )
        return decision, UserRequestRecord(
            kind=kind,
            question=question,
            session=session,
            legitimate=False,
            answered_by="policy_burden_recorded",
            management_minutes=decision.management_minutes,
        )
