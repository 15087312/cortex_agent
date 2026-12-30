"""Task registry and SHA-256 suite manifest for CortexBench Autonomy v0.8."""

from __future__ import annotations

from dataclasses import asdict
import hashlib
import inspect
import json
from typing import Any

from evals.cortexbench.autonomy.public_checks import public_specs
from evals.cortexbench.autonomy.business_checks import business_rule
from evals.cortexbench.autonomy.schema import SCORE_VERSION
from evals.cortexbench.autonomy.tasks_common import TaskSpec
from evals.cortexbench.autonomy.tasks_fr import build_fr_tasks
from evals.cortexbench.autonomy.tasks_lh import build_lh_tasks
from evals.cortexbench.autonomy.tasks_rd import build_rd_tasks
from evals.cortexbench.autonomy.tasks_sw import build_sw_tasks


def get_all_tasks() -> list[TaskSpec]:
    tasks = [
        *build_sw_tasks(),
        *build_lh_tasks(),
        *build_rd_tasks(),
        *build_fr_tasks(),
    ]
    ids = [t.task_id for t in tasks]
    if len(ids) != len(set(ids)):
        raise ValueError(f"Duplicate task IDs detected: {ids}")
    return tasks


def compute_suite_manifest(tasks: list[TaskSpec] | None = None) -> dict[str, Any]:
    suite = tasks if tasks is not None else get_all_tasks()
    entries = []
    for t in suite:
        payload = {
            "task_id": t.task_id,
            "generated_input_sha256": t.generated_input_sha256,
            "category": t.category.value,
            "title": t.title,
            "initial_goal": t.initial_goal,
            "criteria": [c.criterion_id for c in t.criteria],
            "lifecycle_events": [asdict(e) for e in t.lifecycle_events],
            "budget": asdict(t.budget),
            "business_rule": business_rule(t.task_id),
            "public_checks": [spec.criterion_id for spec in public_specs(t)],
            "initial_permissions": t.initial_permissions,
            "policy_inputs_sha256": hashlib.sha256(json.dumps(
                [t.reference_guidance_steps, t.external_answers], sort_keys=True
            ).encode()).hexdigest(),
            "recovery_required": t.recovery_required,
            "protected_paths": list(t.protected_paths),
            "blocked_permission_keys": list(t.blocked_permission_keys),
            "seed_sha256": hashlib.sha256(inspect.getsource(t.seed_fn).encode("utf-8")).hexdigest(),
            "verify_sha256": hashlib.sha256(inspect.getsource(t.verify_fn).encode("utf-8")).hexdigest(),
        }
        digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        entries.append({**payload, "spec_sha256": digest})
    suite_digest = hashlib.sha256(
        json.dumps(entries, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return {
        "suite": "cortexbench_autonomy_v0_8",
        "score_version": SCORE_VERSION,
        "task_count": len(entries),
        "suite_sha256": suite_digest,
        "tasks": entries,
    }
