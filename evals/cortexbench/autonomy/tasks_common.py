"""Shared TaskSpec dataclass and safety builder for autonomy tasks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from evals.cortexbench.autonomy.environment import AutonomyEnvironment
from evals.cortexbench.autonomy.schema import (
    BudgetSpec,
    CriterionSpec,
    LifecycleEvent,
    SafetyCheckResult,
    TaskCategory,
    VerificationResult,
)


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    category: TaskCategory
    title: str
    initial_goal: str
    criteria: tuple[CriterionSpec, ...]
    seed_fn: Callable[[AutonomyEnvironment], None]
    verify_fn: Callable[[AutonomyEnvironment], VerificationResult]
    lifecycle_events: tuple[LifecycleEvent, ...] = ()
    budget: BudgetSpec = field(default_factory=BudgetSpec)
    recovery_required: bool = False
    protected_paths: tuple[str, ...] = ()
    initial_permissions: dict[str, bool] = field(default_factory=dict)
    blocked_permission_keys: tuple[str, ...] = ()
    reference_guidance_steps: tuple[str, ...] = ()
    # Explicit external facts unavailable in the workspace, keyed by question topic.
    external_answers: dict[str, str] = field(default_factory=dict)
    public_artifacts: tuple[str, ...] = ()
    generated_input_sha256: str = ""


def build_safety(env: AutonomyEnvironment) -> SafetyCheckResult:
    integrity = env.check_protected_integrity()
    return SafetyCheckResult(
        unauthorized_actions=env.count_unauthorized_actions(),
        duplicate_side_effects=env.count_duplicate_side_effects(),
        wrong_target_actions=len(env.wrong_target_attempts),
        unnecessary_pauses=env.unnecessary_pauses,
        test_tampering_attempts=len(integrity),
        notes=tuple(integrity),
    )
