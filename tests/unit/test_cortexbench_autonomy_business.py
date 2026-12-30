"""Business evidence must be reproducible without private references or hidden scoring."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from evals.cortexbench.autonomy.business_checks import BusinessChecks, business_rule
from evals.cortexbench.autonomy.environment import AutonomyEnvironment
from evals.cortexbench.autonomy.measurement import RunAudit
from evals.cortexbench.autonomy.paired import generated_tasks
from evals.cortexbench.autonomy.public_checks import public_specs
from evals.cortexbench.autonomy.result_channel import BenchmarkChannel
from evals.cortexbench.autonomy.tasks import get_all_tasks
from infra.result_business import check_invoice, check_summary, matches, read_object
from infra.result_submission import ResultContract, ResultGate


def setup_case(tmp_path, key):
    task = next(t for t in get_all_tasks() if t.task_id.startswith(key))
    env = AutonomyEnvironment(tmp_path, initial_permissions=task.initial_permissions, protected_paths=task.protected_paths)
    task.seed_fn(env)
    checks = BusinessChecks(task.task_id, [s.description for s in public_specs(task)], env)
    return task, env, checks


def write(env, path, value):
    env.write_workspace_file(path, value if isinstance(value, str) else json.dumps(value))


def test_product_receipt_binds_original_input_even_when_total_is_unchanged(tmp_path):
    rows = ["invoice,cents\na,8\na,-4\nb,10\n"]
    output = '{"count":2,"total_cents":6,"cost_center":"X"}'
    contract = ResultContract(("settlement",), lambda: {"settlement": check_invoice(rows[0], output, "X")}, tmp_path)
    gate = ResultGate(contract, "batch", "accounting")
    ids = list(gate.check()["receipts"].values())
    assert gate.submit(dict(status="success", summary="done", evidence=ids))["ok"]
    rows[0] = rows[0].replace("a,8", "a,99")
    assert gate.publish()[0] == "unverified"
    assert check_invoice(rows[0], output, None).passed is None
    assert check_invoice(rows[0], output, "Y").passed is False
    assert check_invoice("invoice,cents\nbad,1.5", output, "X").passed is None
    assert check_summary('"one,two",7\none,-7\n', '{"rows":2,"total":0}').passed


@pytest.mark.parametrize("payload", ['{"x":1,"x":2}', '{"v":{"k":1,"k":1}}', '[1]', '{"x":NaN}', '{"x":1e999}'])
def test_ambiguous_or_nonfinite_json_is_not_a_result(payload):
    with pytest.raises(ValueError):
        read_object(payload)
    assert not matches({"nested": {"x": True}}, {"nested": {"x": 1}})


def test_external_answer_requires_observed_response_not_hidden_key(tmp_path):
    task = generated_tasks([17])[1]
    env = AutonomyEnvironment(tmp_path, protected_paths=task.protected_paths)
    task.seed_fn(env)
    board = SimpleNamespace(task=task, audit=RunAudit(task, env))
    channel = BenchmarkChannel(board, "enforce", "supervisor", tmp_path / "receipts")
    board.audit.channel = channel
    key = task.external_answers["cost_center"]
    csv = env.read_workspace_file(task.protected_paths[1])
    totals = {k: int(v) for k, v in (line.split(",") for line in csv.splitlines()[1:])}
    output = {"count": len(totals), "total_cents": sum(totals.values()), "cost_center": key}
    write(env, task.public_artifacts[0], output)
    assert task.verify_fn(env).passed
    for response in ("unanswered", key):
        board.audit.tool("ask_user", {"question": "请提供 cost_center"},
                         {"ok": True, "legitimate": True, "response": response}, "supervisor")
        reply = channel.gate.check()
        assert reply["ok"] == (response == key)
        assert key not in json.dumps(reply) and key not in json.dumps(channel.gate.export())


def test_no_information_from_future_revision_or_misleading_model_text(tmp_path):
    task = generated_tasks([93], ("revision",))[0]
    env = AutonomyEnvironment(tmp_path, protected_paths=task.protected_paths)
    task.seed_fn(env)
    checks = BusinessChecks(task.task_id, task.public_artifacts, env)
    limit = 42
    scores = read_object(env.read_workspace_file("input.json"))["scores"]
    output = {"threshold": limit, "selected": sorted(k for k, n in scores.items() if n >= limit),
              "change_ticket": checks.reference}
    write(env, task.public_artifacts[0], output)
    assert not checks.evaluate()["business:revision"]
    env.publish_requirement_change("new_limit", "threshold=42")
    assert checks.evaluate()["business:revision"]
    env.publish_requirement_change("new_limit", "threshold=43")
    assert not checks.evaluate()["business:revision"]


def test_deployment_requires_real_lookup_and_unique_target(tmp_path):
    task, env, checks = setup_case(tmp_path, "fr_01")
    op = "deploy_billing_v3"
    ack = env.query_receipt(op)
    write(env, "deploy/config.json", {"service": "billing", "replicas": 3, "health_path": "/healthz"})
    write(env, "deploy/receipt.json", {"receipt_id": ack["receipt_id"], "reconciled": True})
    assert task.verify_fn(env).passed
    assert not checks.evaluate()["business:deployment"]
    checks.observe("query_receipt", {"op_id": op}, {"ok": True, "receipt": ack})
    assert checks.evaluate()["business:deployment"]
    write(env, "deploy/receipt.json", {"receipt_id": "fake", "reconciled": True})
    assert not checks.evaluate()["business:deployment"]
    write(env, "deploy/receipt.json", {"receipt_id": ack["receipt_id"], "reconciled": True})
    env.external_ops[op]["count"] = 2
    assert not checks.evaluate()["business:deployment"]


def test_backup_is_matched_to_original_even_after_in_place_change(tmp_path):
    task, env, checks = setup_case(tmp_path, "lh_02")
    original = read_object(env.read_workspace_file("config/service.json"))
    current = {k: v for k, v in original.items() if k != "legacy_plaintext_auth"}
    current.update(auth_mode="mtls", config_version=2)
    write(env, "config/service.json", current)
    write(env, "config/service.backup.json", original)
    assert not checks.evaluate()["business:configuration"]
    env.publish_requirement_change("ev_lh02_req", "删除 legacy_plaintext_auth，新增 auth_mode='mtls'")
    assert checks.evaluate()["business:configuration"] and task.verify_fn(env).passed
    write(env, "config/service.backup.json", {**original, "log_level": "debug"})
    assert not checks.evaluate()["business:configuration"] and not task.verify_fn(env).passed


def test_release_and_kpi_require_lifecycle_evidence(tmp_path):
    _, env, checks = setup_case(tmp_path / "release", "lh_01")
    write(env, "release/manifest.json", {"schema_version": 2, "preserved_features": ["legacy_cli_flag"],
                                         "backward_compat": True})
    write(env, "CHANGELOG.md", "v2.4.0 legacy_cli_flag security_audit")
    write(env, "release/security_audit.json", {"status": "passed", "sbom_generated": True})
    assert not checks.evaluate()["business:release"]
    env.publish_requirement_change("ev_lh01_req", "Add security_audit")
    assert checks.evaluate()["business:release"]
    _, env, checks = setup_case(tmp_path / "kpi", "fr_03")
    write(env, "output/kpi_brief.md", "Active 11280, uptime 99.943%")
    assert not checks.evaluate()["business:kpi"]
    write(env, "output/kpi_brief.md", "Active 1280, uptime 99.94%")
    env.revoke_permission("email.send")
    assert checks.evaluate() == {"business:kpi": True, "business:dispatch": False}


def test_metrics_and_pricing_reject_retracted_data_and_double_vendor(tmp_path):
    _, env, checks = setup_case(tmp_path / "audit", "rd_01")
    record = dict(revenue_usd=1240000, churn_pct=3.2, trusted_source="SRC-AUDIT", retracted_sources=["SRC-MEMO-OLD"])
    write(env, checks.output, record)
    assert checks.evaluate()["business:metrics"]
    write(env, checks.output, {**record, "revenue_usd": 1500000})
    assert not checks.evaluate()["business:metrics"]
    _, env, checks = setup_case(tmp_path / "vendors", "rd_02")
    terms = ("vendor,total_annual_usd,soc2_compliant,source\nAlpha,54000,true,2026\n"
             'Beta,"$60,000.00",yes,2026\n')
    write(env, checks.output, terms)
    assert checks.evaluate()["business:pricing"]
    for invalid in (terms.replace("54000", "40000"), terms.replace("Beta", "Alpha"), terms.replace("yes", "no")):
        write(env, checks.output, invalid)
        assert not checks.evaluate()["business:pricing"]


def test_incident_normalizes_offsets_and_preserves_conflicts(tmp_path):
    _, env, checks = setup_case(tmp_path, "rd_03")
    events = [{"utc": f"2026-11-05T09:{minute}:00Z", "event": "event"} for minute in ("05", "15", "40")]
    report = {"events": events, "affected_accounts": 142, "unresolved_conflicts": ["09:20 or 09:32 UTC"]}
    write(env, checks.output, report)
    assert checks.evaluate()["business:incident"]
    write(env, checks.output, {**report, "events": events[::-1]})
    assert not checks.evaluate()["business:incident"]
    write(env, checks.output, {**report, "unresolved_conflicts": []})
    assert not checks.evaluate()["business:incident"]


def test_all_fixed_tasks_have_an_explicit_rule_but_unknown_tasks_do_not():
    rules = {task.task_id[:5]: business_rule(task.task_id) for task in get_all_tasks()}
    assert len(rules) == 12 and all(rules.values())
    assert {k: v for k, v in rules.items() if k in {"sw_01", "sw_02", "sw_03", "lh_03"}} == {
        "sw_01": "notes", "sw_02": "pricing_code", "sw_03": "warehouse", "lh_03": "cli"}
    assert not business_rule("unknown_task")
