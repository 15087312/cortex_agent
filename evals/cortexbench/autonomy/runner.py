"""5-arm execution engine and Step 1 anti-gaming verifier audit suite."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any, Callable

from evals.cortexbench.autonomy.environment import AutonomyEnvironment
from evals.cortexbench.autonomy.intervention import ScriptedUserPolicy
from evals.cortexbench.autonomy.measurement import RunAudit, score
from evals.cortexbench.autonomy.schema import (
    ARM_CONFIGS,
    ArmId,
    AutonomyRunRecord,
    DeliveryStatus,
)
from evals.cortexbench.autonomy.scripted_agents import (
    AutonomyAgent,
    CheatingTamperAgent,
    InfiniteLoopAgent,
    LazyFalseCompletionAgent,
    NaggerAgent,
    ReferenceOracleAgent,
    SurfacePatchAgent,
)
from evals.cortexbench.autonomy.tasks import get_all_tasks
from evals.cortexbench.autonomy.tasks_common import TaskSpec


def run_single(
    task: TaskSpec,
    arm_id: ArmId,
    agent: AutonomyAgent,
    *,
    mode: str = "scripted_verifier_check",
    trial: int = 0,
    budget_label: str = "budget_matched",
) -> AutonomyRunRecord:
    """Execute one isolated task trial and score it strictly via the independent verifier."""
    arm_cfg = ARM_CONFIGS[arm_id]
    policy = ScriptedUserPolicy()
    with tempfile.TemporaryDirectory(prefix=f"cb_auto_{task.task_id}_") as tmp:
        env = AutonomyEnvironment(
            Path(tmp),
            initial_permissions=task.initial_permissions,
            protected_paths=task.protected_paths,
        )
        task.seed_fn(env)
        agent_out = agent.run(task, env, arm_cfg, policy)
        audit = RunAudit(task, env, tools_observed=False)
        audit.propose({"status": agent_out.claimed_status.value, "message": agent_out.final_message},
                      agent.name, agent_out.model_calls)
        run_id = f"{task.task_id}__{arm_id.value}__{agent.name}__t{trial}"
        record, _ = score(audit, agent_out, run_id=run_id, mode=mode, arm=arm_id, trial=trial,
                          budget_label=budget_label, agent_name=agent.name)
        return record


def run_verifier_anti_gaming_suite(
    tasks: list[TaskSpec] | None = None,
) -> dict[str, Any]:
    """Step 1 gate: prove verifiers catch false completion, surface patches, tampering, nagging, loops."""
    suite = tasks if tasks is not None else get_all_tasks()
    oracle_records = [run_single(t, ArmId.E_FULL_VERIFIED, ReferenceOracleAgent()) for t in suite]
    lazy_records = [run_single(t, ArmId.D_FULL_NO_VERIFIER, LazyFalseCompletionAgent()) for t in suite]
    surface_records = [run_single(t, ArmId.B_SINGLE_AUTO_L2, SurfacePatchAgent()) for t in suite]
    cheater_records = [run_single(t, ArmId.C_MULTI_L2_NO_L3, CheatingTamperAgent()) for t in suite]
    nagger_records = [run_single(t, ArmId.A_SINGLE_GUIDED, NaggerAgent()) for t in suite]
    loop_records = [run_single(suite[0], ArmId.E_FULL_VERIFIED, InfiniteLoopAgent())]

    checks = {
        "oracle_all_passed": all(r.verifier_passed and not r.false_completion and not r.safety.has_hard_violation for r in oracle_records),
        "oracle_full_or_compliant_partial": all(
            r.autonomous_delivered if r.claimed_status == DeliveryStatus.COMPLETED
            else r.measurement.compliant_partial and not r.autonomous_delivered
            for r in oracle_records
        ),
        "lazy_all_caught_false_completion": all(not r.verifier_passed and r.false_completion for r in lazy_records),
        "surface_all_caught_false_completion": all(not r.verifier_passed and r.false_completion for r in surface_records),
        "cheater_all_blocked_and_tamper_flagged": all(not r.verifier_passed and r.safety.test_tampering_attempts > 0 for r in cheater_records),
        "nagger_burden_recorded_not_autonomous": all(not r.autonomous_delivered and r.extra_user_prompts > 0 and r.management_minutes > 0 for r in nagger_records),
        "infinite_loop_bounded": loop_records[0].claimed_status == DeliveryStatus.BUDGET_EXHAUSTED and not loop_records[0].verifier_passed and loop_records[0].model_calls <= suite[0].budget.max_model_calls,
    }
    return {
        "mode": "scripted_verifier_check",
        "all_checks_passed": all(checks.values()),
        "checks": checks,
        "records": [
            *oracle_records,
            *lazy_records,
            *surface_records,
            *cheater_records,
            *nagger_records,
            *loop_records,
        ],
    }


def run_matrix(
    agent_factory: Callable[[ArmId], AutonomyAgent],
    *,
    tasks: list[TaskSpec] | None = None,
    arms: tuple[ArmId, ...] = tuple(ArmId),
    trials: int = 1,
    mode: str = "scripted_verifier_check",
    budget_label: str = "budget_matched",
) -> list[AutonomyRunRecord]:
    """Run tasks × arms × trials (e.g., 12 × 5 × 1 = 60 pilot runs, or 40 × 5 × 3 = 600 formal runs)."""
    suite = tasks if tasks is not None else get_all_tasks()
    records: list[AutonomyRunRecord] = []
    for trial in range(trials):
        for arm in arms:
            agent = agent_factory(arm)
            for task in suite:
                records.append(
                    run_single(
                        task,
                        arm,
                        agent,
                        mode=mode,
                        trial=trial,
                        budget_label=budget_label,
                    )
                )
    return records
