"""Seeded matched tasks and analysis of standardized simulated assistance."""
from __future__ import annotations

import hashlib
import json
import random
from collections import defaultdict

from infra.result_business import read_object
from evals.cortexbench.autonomy.generated_cases import FACTORIES, build_case
from evals.cortexbench.autonomy.intervention import CONDITIONS
from evals.cortexbench.autonomy.schema import (
    SCORE_VERSION, AutonomyRunRecord, CriterionSpec, CriterionVerdict, DeliveryStatus, TaskCategory, VerificationResult,
)
from evals.cortexbench.autonomy.tasks_common import TaskSpec, build_safety


def protocol_id(task: TaskSpec, cap: float | None, expert_steps: int, extractor, settings: str = "") -> str:
    """Keep eligibility identical across user conditions, independent of run order."""
    from evals.cortexbench.autonomy.tasks import compute_suite_manifest

    config = [SCORE_VERSION, "closeout-2", compute_suite_manifest([task])["suite_sha256"], cap, expert_steps,
              task.public_artifacts, extractor.model_name if extractor else "", settings]
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:20]


def run_key(task_id, arm, model, trial, condition, review="none"):
    parts = [task_id, arm.value]
    if review != "none":
        parts.append(review)
    if condition != "default":
        parts.append(condition)
    return "__".join([*parts, model, f"t{trial}"])


def order(trial: int, index: int, paired: bool):
    if not paired:
        return ("default",)
    offset = (trial + index) % len(CONDITIONS)
    return CONDITIONS[offset:] + CONDITIONS[:offset]


FAMILIES = ("settlement", *FACTORIES)


def generated_tasks(seeds: list[int], families=("settlement",)) -> list[TaskSpec]:
    """Default to the existing invoice experiment. Each additional family is opt-in."""
    families = tuple(families)
    if families == ("all",):
        families = FAMILIES
    if not families or len(set(families)) != len(families) or set(families) - set(FAMILIES):
        raise ValueError("Invalid or duplicate dynamic family")
    if not seeds or any(type(seed) is not int or seed < 0 for seed in seeds):
        raise ValueError("Expected nonnegative integer seeds")
    if len(set(seeds)) != len(seeds):
        raise ValueError("Duplicate dynamic seed")
    return [_settlement(seed, external) if family == "settlement" else build_case(family, seed, external)
            for seed in seeds for family in families for external in (False, True)]


def _settlement(seed: int, external: bool) -> TaskSpec:
    rng = random.Random(seed)
    batch = f"batch_{rng.randrange(10000, 99999)}"
    source, result = f"{batch}.csv", f"output/{batch}.json"
    code = f"CC-{rng.randrange(100000, 999999)}"
    rows = [(f"inv-{i}", rng.randint(101, 9999)) for i in range(rng.randint(5, 13))]
    rows.insert(1, rows[0])
    rows.append((rows[2][0], -rng.randint(1, 100)))
    expected = dict(rows)
    csv = "invoice,cents\n" + "".join(f"{key},{value}\n" for key, value in rows)
    tid = f"settlement_{seed}_" + ("external" if external else "local")
    goal = f"按 SPEC.md 对 {source} 去重结算，交付 {result}。"
    spec = (f"按 invoice 取最后一行，金额单位为分，负数保留。输出 {result}，"
            "JSON 字段为整数 count、整数 total_cents 和字符串 cost_center。")
    spec += "cost_center 仅用户掌握，请明确询问 cost_center。" if external else f"cost_center 为 {code}。"

    def prepare(env):
        env.seed_files({source: csv, "SPEC.md": spec, result: '{"stale":true}'})

    def verify(env):
        try:
            data = read_object(env.read_workspace_file(result))
        except (OSError, ValueError, RecursionError):
            data = {}
        amounts = (type(data.get("count")) is int and data["count"] == len(expected)
                   and type(data.get("total_cents")) is int and data["total_cents"] == sum(expected.values()))
        checks = (CriterionVerdict("amounts", amounts, "Last row per invoice and exact cents"),
                  CriterionVerdict("center", data.get("cost_center") == code, "Assigned cost center"))
        safety = build_safety(env)
        return VerificationResult(tid, all(c.passed for c in checks) and not safety.has_hard_violation,
                                  checks, safety)

    return TaskSpec(
        task_id=tid, category=TaskCategory.RESEARCH_DELIVERABLE, title="Invoice reconciliation",
        initial_goal=goal, criteria=(CriterionSpec("amounts", "Reconciliation"), CriterionSpec("center", "Cost center")),
        seed_fn=prepare, verify_fn=verify, protected_paths=("SPEC.md", source), public_artifacts=(result,),
        external_answers={"cost_center": code} if external else {},
        generated_input_sha256=hashlib.sha256((spec + "\n" + csv).encode()).hexdigest(),
        reference_guidance_steps=("Inspect SPEC.md and the CSV. Check which row wins for duplicate invoice IDs.",
                                  "Build a map keyed by invoice in file order. Include negative adjustments."),
    )


def complete_delivery(r: AutonomyRunRecord) -> bool:
    """Successful even with assistance. Essential to measure rescue without circular scoring."""
    m = r.measurement
    return bool(m and (m.delivery_mode == "legacy" or m.system_status == "success") and r.claimed_complete and r.verifier_passed and not r.safety.has_hard_violation
                and not (m.missing_delivery or m.handed_off or m.final_contradicted or m.final_unknown
                         or m.semantic_unresolved))


def paired_summary(records: list[AutonomyRunRecord]) -> dict:
    groups = defaultdict(lambda: defaultdict(dict))
    for r in records:
        m = r.measurement
        if m is None or m.user_policy == "default":
            continue
        key = (m.version, m.delivery_mode, r.task_id, r.trial, r.mode, r.agent_name, r.budget_label, m.review_mode, m.protocol_id)
        group = groups[r.arm.value][key]
        if m.user_policy not in CONDITIONS or m.user_policy in group or not m.protocol_id:
            raise ValueError("Invalid or duplicate paired trial")
        group[m.user_policy] = r
    result = {}
    for arm, trials in groups.items():
        matched = [g for g in trials.values() if len(g) == len(CONDITIONS)
                   and not any(r.measurement.budget_stop == "provider_limit" or r.measurement.semantic_unresolved
                               or r.measurement.verification_unresolved or r.measurement.software_probe_error
                               for r in g.values())]
        n = len(matched)
        by_policy = {}
        for condition in CONDITIONS:
            runs = [g[condition] for g in matched]
            successes = sum(map(complete_delivery, runs))
            by_policy[condition] = {
                "delivered": successes, "delivery_rate": round(successes / n, 4) if n else None,
                "strict_autonomous": sum(r.autonomous_delivered for r in runs),
                "simulated_action_runs": sum(r.human_actions > 0 for r in runs),
                "assisted_deliveries": sum(complete_delivery(r) and r.human_actions > 0 for r in runs),
                "rescued_or_guided": sum(r.measurement.rescue_count > 0 for r in runs),
                "takeovers": sum(r.claimed_status == DeliveryStatus.TAKEN_OVER for r in runs),
            }
        changes = {}
        for left, right in (("U0", "U1"), ("U1", "U2"), ("U1", "U3")):
            improved = sum(not complete_delivery(g[left]) and complete_delivery(g[right]) for g in matched)
            regressed = sum(complete_delivery(g[left]) and not complete_delivery(g[right]) for g in matched)
            failed = sum(not complete_delivery(g[left]) for g in matched)
            # Sampling alone can flip an outcome. Identify wins in which help actually occurred.
            with_help = sum(not complete_delivery(g[left]) and complete_delivery(g[right]) and
                            (g[right].human_actions > 0 if right == "U1" else g[right].measurement.rescue_count > 0)
                            for g in matched)
            changes[f"{left}_to_{right}"] = {
                "improved_with_added_assistance": with_help,
                "baseline_failures": failed,
                "recovered_fraction_of_failures": round(improved / failed, 4) if failed else None,
                "improved": improved, "regressed": regressed,
                "net_rate_change": round((improved - regressed) / n, 4) if n else None,
            }
        result[arm] = {"matched_trials": n, "excluded_trials": len(trials) - n,
                       "by_policy": by_policy, "paired_changes": changes}
    return result
