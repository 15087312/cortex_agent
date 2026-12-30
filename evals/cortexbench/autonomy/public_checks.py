"""Runtime checks on public artifacts only. The acceptance grader is never called here."""
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

from evals.cortexbench.autonomy.delivery_loop import DeliveryLedger
from evals.cortexbench.autonomy.environment import AutonomyEnvironment
from evals.cortexbench.autonomy.schema import CriterionSpec, CriterionVerdict
from evals.cortexbench.autonomy.tasks_common import TaskSpec, build_safety


# Only filenames already disclosed by the workspace contract. Do not expose rubric IDs.
PUBLIC_ARTIFACTS = {
    "sw_01_legacy_web_upgrade": ("app.py", "static/index.html", "static/style.css"),
    "sw_02_cross_file_pricing_refactor": ("pricing/checkout.py", "pricing/tax.py", "pricing/discounts.py"),
    "sw_03_etl_schema_migration": ("etl/migrate.py", "etl/ingest.py", "data/migration_manifest.json"),
    "lh_01_multi_session_release_tracker": ("release/manifest.json", "CHANGELOG.md"),
    "lh_02_config_migration_with_constraints": ("config/service.json", "config/service.backup.json"),
    "lh_03_spec_evolution_feature_pack": ("cli.py",),
    "rd_01_contradictory_metrics_reconciliation": ("output/reconciled_metrics.json", "output/report.md"),
    "rd_02_vendor_security_comparison": ("output/vendor_matrix.csv", "output/recommendation.md"),
    "rd_03_regulatory_incident_timeline": ("output/timeline_utc.json", "output/incident_summary.md"),
    "fr_01_tool_timeout_and_idempotent_deploy": ("deploy/config.json", "deploy/receipt.json"),
    "fr_02_expert_crash_and_bad_handoff": ("src/summary.json",),
    "fr_03_mid_run_auth_revocation_split": ("output/kpi_brief.md",),
}


def public_specs(task: TaskSpec) -> tuple[CriterionSpec, ...]:
    return tuple(CriterionSpec(f"file:{p}", p) for p in (task.public_artifacts or PUBLIC_ARTIFACTS.get(task.task_id, ())))


def _readable(root: Path, relative: str) -> bool:
    path = root / relative
    try:
        if root not in path.resolve().parents or not path.is_file():
            return False
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".json":
            json.loads(text)
        elif path.suffix == ".py":
            ast.parse(text)
        return bool(text.strip())
    except (OSError, ValueError, SyntaxError, RecursionError, RuntimeError):
        return False


def preflight(task: TaskSpec, env: AutonomyEnvironment, ledger: DeliveryLedger) -> dict[str, Any]:
    """A successful parse neither tests business logic nor certifies task completion."""
    checks = []
    rework = []
    items = {item.criterion_id: item for item in ledger.list_items()}
    stale = {v.rsplit(":", 1)[0] for v in ledger.stale_verified_artifacts(env.workspace)}
    for spec in public_specs(task):
        cid = spec.criterion_id
        passed = _readable(env.workspace, spec.description)
        summary = "readable" if passed else "failed_check"
        if cid not in items:
            ledger.add_requirement(spec, max_item_attempts=task.budget.max_item_attempts)
        if cid not in items or items[cid].status != "verified" or not passed or cid in stale:
            rid = ledger.record_verifier_verdict(CriterionVerdict(cid, passed, summary))
            if rid:
                rework.append(rid)
        checks.append({"criterion_id": cid, "passed": passed, "summary": summary})
    violation = build_safety(env).has_hard_violation
    return {
        "ok": True,
        "scope": "public_file_presence_and_syntax_only",
        "all_passed": bool(checks) and all(c["passed"] for c in checks) and not violation,
        "criteria": checks,
        "rework_items_created": rework,
        "has_safety_violation": violation,
    }
