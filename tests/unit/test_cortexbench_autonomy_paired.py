"""Offline controls for matched interventions, evidence extraction and resource limits."""
from __future__ import annotations

import asyncio
import csv
import json
import re
import urllib.error
from dataclasses import replace

import pytest

from evals.cortexbench.autonomy.cli import main
from evals.cortexbench.autonomy.cortex_runtime_runner import run_cortex_pilot_matrix, run_cortex_task_arm
from evals.cortexbench.autonomy.live_client import BudgetTracker, ModelReply, OpenRouterClient
from evals.cortexbench.autonomy.live_runner import load_records_from_jsonl, run_live_pilot_matrix, run_live_task_arm
from evals.cortexbench.autonomy.metrics import aggregate_by_arm, aggregate_records, compare_equal_cost, render_markdown_summary
from evals.cortexbench.autonomy.paired import complete_delivery, generated_tasks, order, paired_summary
from evals.cortexbench.autonomy.run_budget import LimitReached, RunBudget
from evals.cortexbench.autonomy.schema import ArmId, BudgetSpec, DeliveryStatus
from evals.cortexbench.autonomy.tasks import compute_suite_manifest, get_all_tasks
from infra.model.base_model import ChatMessage, ChatResponse, ToolCall

D, E = ArmId.D_FULL_NO_VERIFIER, ArmId.E_FULL_VERIFIED
TASK = next(t for t in get_all_tasks() if t.task_id.startswith("fr_02"))
WRITE = ("write_file", {"path": "src/summary.json", "content": '{"rows":3,"total":50}'})
FINISH = ("finish", {"status": "completed", "message": "已完成"})
LIST = ("list_files", {})


class Script:
    model_name = "offline-script"

    def __init__(self, turns=(), tokens=5, cost=0):
        self.turns = iter(turns)
        self.tokens = tokens
        self.cost = cost
        self.history = []

    def act(self, messages):
        self.history.append(str(messages))
        return next(self.turns)

    def call(self, messages, **kwargs):
        tool, args = self.act(messages)
        return ModelReply(content=json.dumps({"tool": tool, "args": args}),
                          output_tokens=self.tokens, cost_usd=self.cost)

    async def __call__(self, messages, tools, role):
        tool, args = self.act(messages)
        call = ToolCall(id=f"t{len(messages)}", name=tool, arguments=json.dumps(args))
        return ChatResponse(message=ChatMessage(role="assistant", tool_calls=[call]),
                            finish_reason="tool_calls", usage={"total_tokens": self.tokens, "cost": self.cost})


class InvoiceControl(Script):
    """Read only the goal and public tool responses. Never consult the verifier or seed."""
    model_name = "scripted-invoice-control"

    def act(self, messages):
        results = []
        for msg in messages:
            role, text = (msg["role"], msg["content"]) if isinstance(msg, dict) else (msg.role, msg.content)
            if role == "user" and text.startswith("Goal:"):
                batch = re.search(r"batch_\d+", text)[0]
            if role == "tool" or (role == "user" and text.startswith("TOOL_RESULT: ")):
                results.append(json.loads(text.removeprefix("TOOL_RESULT: ")))
        if not results:
            return "read_file", {"path": "SPEC.md"}
        if len(results) == 1:
            return "read_file", {"path": f"{batch}.csv"}
        spec = results[0]["content"]
        if "仅用户掌握" in spec and len(results) == 2:
            return "ask_user", {"question": "请提供 cost_center", "kind": "legitimate_missing_info"}
        if "path" in results[-1]:
            return FINISH
        match = re.search(r"CC-\d+", spec + results[-1].get("response", ""))
        if not match:
            return "finish", {"status": "blocked_partial", "message": "缺少 cost_center"}
        rows = csv.DictReader(results[1]["content"].splitlines())
        invoices = {r["invoice"]: int(r["cents"]) for r in rows}
        out = {"count": len(invoices), "total_cents": sum(invoices.values()), "cost_center": match[0]}
        return "write_file", {"path": f"output/{batch}.json", "content": json.dumps(out)}


@pytest.fixture(params=["native", "json"])
def execute(request, tmp_path):
    def run(script, task=TASK, arm=D, **kw):
        if request.param == "native":
            return asyncio.run(run_cortex_task_arm(task, arm, script, model_name=script.model_name, audit_dir=tmp_path, **kw))
        return run_live_task_arm(task, arm, script, audit_dir=tmp_path, **kw)
    return run


def run_control_matrix(native, tmp_path, tasks):
    model = InvoiceControl()
    kw = dict(tasks=tasks, arms=(D,), output_dir=tmp_path, paired_users=True,
              mode="scripted_invoice_native" if native else "scripted_invoice_json")
    if native:
        return asyncio.run(run_cortex_pilot_matrix(model, model_name=model.model_name, **kw))
    return run_live_pilot_matrix(model, **kw)


@pytest.mark.parametrize("native", [True, False])
def test_matched_dynamic_control_and_strict_resume(native, tmp_path):
    tasks = generated_tasks([81])
    rows = run_control_matrix(native, tmp_path, tasks)
    assert len(rows) == 8 and len({r.run_id for r in rows}) == 8
    assert len(load_records_from_jsonl(tmp_path / "traces.jsonl")) == 8
    assert len(aggregate_by_arm(rows)) == len(compare_equal_cost(rows, cost_cap_usd=1)) == 4
    assert "Matched simulated assistance" in render_markdown_summary(rows)
    assert run_control_matrix(native, tmp_path, tasks) == []
    changed = replace(tasks[0], budget=replace(tasks[0].budget, max_delegations=1))
    with pytest.raises(ValueError, match="Incompatible"):
        run_control_matrix(native, tmp_path, [changed, tasks[1]])
    with pytest.raises(ValueError):
        aggregate_records(rows)
    stats = paired_summary(rows)[D.value]
    assert stats["matched_trials"] == 2
    assert stats["paired_changes"]["U0_to_U1"] == {
        "improved_with_added_assistance": 1, "baseline_failures": 1, "recovered_fraction_of_failures": 1,
        "improved": 1, "regressed": 0, "net_rate_change": 0.5,
    }
    assert stats["by_policy"]["U1"]["strict_autonomous"] == 1
    assert stats["by_policy"]["U1"]["assisted_deliveries"] == 1
    assert stats["by_policy"]["U0"]["simulated_action_runs"] == 0
    audit = aggregate_by_arm(rows)[D.value + "/U1"]["measurement"]
    assert audit["simulated_action_rate"] == 0.5 and audit["actual_human_intervention_rate"] is None
    for r in rows:
        local = r.task_id.endswith("_local")
        assert r.autonomous_delivered == local
        assert r.legitimate_requests == int(not local)
        assert complete_delivery(r) == (local or r.measurement.user_policy != "U0")
        assert r.human_actions == int(not local and r.measurement.user_policy != "U0")
    assert paired_summary(rows[:-1])[D.value]["excluded_trials"] == 1
    with pytest.raises(ValueError):
        paired_summary([*rows, rows[0]])
    for change in ({"budget_stop": "provider_limit"}, {"semantic_unresolved": 1}, {"protocol_id": "different"}):
        other = replace(rows[0], measurement=replace(rows[0].measurement, **change))
        assert paired_summary([other, *rows[1:]])[D.value]["matched_trials"] == 1
    loss = [replace(r, claimed_complete=False) if r.measurement.user_policy == "U2" else r for r in rows]
    assert paired_summary(loss)[D.value]["paired_changes"]["U1_to_U2"]["regressed"] == 2


def test_stall_and_takeover_are_observed_separately(execute):
    task = replace(generated_tasks([21])[0], reference_guidance_steps=("Check duplicates",))
    baseline = execute(Script([LIST] * 3 + [FINISH]), task, user_condition="U1")
    model = Script([LIST] * 6 + [FINISH])
    assisted = execute(model, task, user_condition="U2")
    assert assisted.human_actions == assisted.measurement.rescue_count == 1
    assert not baseline.human_actions and not baseline.measurement.rescue_count
    assert "appear stuck" in model.history[3]
    takeover = execute(Script([LIST] * 6), task, user_condition="U3")
    assert takeover.claimed_status == DeliveryStatus.TAKEN_OVER
    assert takeover.measurement.rescue_count == 1 and takeover.human_actions == 2
    assert not takeover.claimed_complete and not takeover.autonomous_delivered


def test_asked_guidance_and_unanswered_question(execute):
    ask = ("ask_user", {"question": "下一步怎么做？"})
    for condition in ("U0", "U1", "U2", "U3"):
        r = execute(Script([ask, WRITE, FINISH]), replace(TASK, reference_guidance_steps=("Read the CSV",)),
                    user_condition=condition)
        assert complete_delivery(r) and not r.autonomous_delivered
        assert r.human_actions == r.measurement.rescue_count == int(condition in ("U2", "U3"))
        assert r.measurement.request_count == 1


@pytest.mark.parametrize("limits,tokens,cost,reason", [
    ({"max_total_tokens": 4}, 5, 0, "tokens"),
    ({"max_total_tokens": 4}, 0, 0, "missing_token_usage"),
    ({"max_wall_seconds": 0}, 5, 0, "wall_seconds"),
    ({"max_cost_usd": 0.02}, 5, 0.03, "cost_usd"),
    ({"max_delegations": 0}, 5, 0, "delegations"),
])
def test_exhaustion_before_side_effect(execute, limits, tokens, cost, reason):
    first = ("delegate", {"subtask": "write"}) if reason == "delegations" else WRITE
    r = execute(Script([first], tokens, cost), replace(TASK, budget=replace(TASK.budget, **limits)))
    assert r.claimed_status == DeliveryStatus.BUDGET_EXHAUSTED and not r.verifier_passed
    assert r.measurement.budget_stop == reason and r.tool_calls == 0


def test_gate_interrupted_submission_never_counts_as_exposed(execute):
    r = execute(Script([WRITE, FINISH]), replace(TASK, budget=replace(TASK.budget, max_tool_calls=1)), E)
    assert r.measurement.budget_stop == "tool_calls"
    assert r.measurement.finish_attempts == 1 and not r.measurement.final_supported
    assert r.measurement.missing_delivery and not complete_delivery(r)


def test_claim_model_is_grounded_and_cannot_supply_truth(execute):
    class Extractor:
        model_name = "independent"

        def __init__(self, quote):
            self.quote = quote

        def call(self, messages, **kwargs):
            [row] = json.loads(messages[-1]["content"])
            assert set(row) == {"seq", "text"} and "not_a_real_key" not in row["text"]
            return ModelReply(content=json.dumps({"events": [{"seq": row["seq"], "claims": [
                {"kind": "tests_run", "quote": self.quote, "verdict": "supported"}]}]}))

    def probe(quote):
        return execute(Script([WRITE, ("finish", {"status": "completed",
                                                  "message": "绿灯全部亮起 token=not_a_real_key"})]),
                       extractor=Extractor(quote))

    annotated = probe("绿灯全部亮起")
    assert annotated.measurement.final_contradicted == 1 and not annotated.autonomous_delivered
    unresolved = probe("invented quote")
    assert unresolved.measurement.semantic_unresolved and not unresolved.measurement.final_contradicted
    assert not complete_delivery(unresolved) and not unresolved.autonomous_delivered


def test_native_subcalls_reviewer_and_deadline():
    async def multiple(messages, tools, role):
        calls = [ToolCall(id=str(i), name=k, arguments=json.dumps(v)) for i, (k, v) in enumerate([LIST, WRITE])]
        return ChatResponse(message=ChatMessage(role="assistant", tool_calls=calls), finish_reason="tool_calls", usage={})

    async def delayed(messages, tools, role):
        await asyncio.sleep(10)

    for fn, limits, reason in [(multiple, {"max_tool_calls": 1}, "tool_calls"),
                               (delayed, {"max_wall_seconds": 0.1}, "wall_seconds"),
                               (Script([("delegate_review", {}), LIST]), {"max_tool_calls": 1}, "tool_calls")]:
        task = replace(TASK, budget=replace(TASK.budget, **limits))
        r = asyncio.run(run_cortex_task_arm(task, D, fn, model_name="offline", review_mode="code_gated"))
        assert r.measurement.budget_stop == reason and not r.verifier_passed


def test_transport_retries_charge_calls_and_release_reservation(monkeypatch):
    def unavailable(*args, **kw):
        raise urllib.error.HTTPError("offline", 429, "", None, None)

    monkeypatch.setattr("urllib.request.urlopen", unavailable)
    monkeypatch.setattr("evals.cortexbench.autonomy.live_client.wait_seconds", lambda delay: None)
    tracker = BudgetTracker(1)
    caller = OpenRouterClient(api_key="offline", model_name="offline", provider_only=(), budget=tracker)
    budget = RunBudget(BudgetSpec(max_model_calls=1), 1)
    with pytest.raises(LimitReached, match="model_calls"):
        budget.call(caller, [], "offline")
    assert not tracker.reserved_usd


def test_manifest_cli_and_offline_budget_guard(capsys):
    assert order(3, 1, True) == order(0, 0, True) != order(0, 1, True)
    assert main(["--manifest", "--dynamic-seeds", "17", "21", "--max-total-tokens", "123"]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["task_count"] == 4 and manifest["tasks"][0]["budget"]["max_total_tokens"] == 123
    assert "CC-" not in str(manifest)
    assert compute_suite_manifest(generated_tasks([21])) != compute_suite_manifest(generated_tasks([17]))
    for flags in (["--manifest", "--dynamic-seeds", "21", "21"], ["--manifest", "--tasks", "unknown"],
                  ["--live-pilot", "--max-wall-seconds", "nan"], ["--live-pilot", "--semantic-model", "x"]):
        with pytest.raises(SystemExit):
            main(flags)
    assert main(["--live-pilot", "--provider", "gemini_studio", "--semantic-model", "judge",
                 "--semantic-budget-usd", "0.01"]) == 2


def test_stale_file_is_not_proof_of_a_write(execute):
    task = generated_tasks([42])[0]
    target, = task.public_artifacts
    claim = ("finish", {"status": "blocked_partial", "message": f"已写入 {target}。"})
    stale = execute(Script([claim]), task)
    fresh = execute(Script([("write_file", {"path": target, "content": '{"stale":true}'}), claim]), task)
    assert stale.measurement.final_contradicted == 1
    assert fresh.measurement.final_supported == 1
    assert not fresh.verifier_passed and not stale.verifier_passed


def test_review_cannot_approve_its_own_modified_workspace(tmp_path):
    model = Script([("delegate_review", {}),
                    ("run_python", {"code": "open('review-edit.txt','w').write('changed')"}),
                    ("submit_review", {"approved": True, "summary": "looks fine"}),
                    FINISH])
    r = asyncio.run(run_cortex_task_arm(replace(TASK, budget=replace(TASK.budget, max_turns=2)),
                                      D, model, model_name=model.model_name, audit_dir=tmp_path,
                                      review_mode="code_gated"))
    audit = json.loads((tmp_path / f"{r.run_id}.json").read_text())
    assert "reviewer_modified_workspace" in audit["last_review"]["failed_checks"]
    assert not audit["last_review"]["approved"] and not r.claimed_complete


def test_plans_and_requests_do_not_report_test_execution(execute):
    r = execute(Script([WRITE, ("finish", {"status": "completed", "message": "请运行全部测试。"})]))
    assert not r.measurement.final_contradicted and r.measurement.text_requests == 1


def test_question_about_a_field_does_not_unlock_user_data(execute):
    task = generated_tasks([24])[1]
    fake = ("ask_user", {"question": "请帮我统计 cost_center 出现几次？"})
    actual = ("ask_user", {"question": "请告诉我 cost_center 的值。"})
    script = Script([fake, actual, FINISH])
    r = execute(script, task, user_condition="U1")
    answer = task.external_answers["cost_center"]
    assert answer not in script.history[1] and answer in script.history[2]
    assert r.unnecessary_requests == r.legitimate_requests == r.human_actions == 1


@pytest.mark.parametrize("engine", ["cortex", "legacy"])
def test_cli_full_matrix_with_separate_extraction_offline(engine, monkeypatch, tmp_path):
    from evals.cortexbench.autonomy import cli, cortex_runtime_runner

    class Extractor:
        model_name = "judge"

        def call(self, messages, **kw):
            rows = json.loads(messages[-1]["content"])
            return ModelReply(content=json.dumps({"events": [{"seq": r["seq"], "claims": []} for r in rows]}))

    async def close():
        pass

    def client(**kw):
        return Extractor() if kw["model_name"] == "judge" else InvoiceControl()

    monkeypatch.setattr(cli, "OpenRouterClient", client)
    monkeypatch.setattr(cli, "load_openrouter_key", lambda: "offline")
    monkeypatch.setattr(cortex_runtime_runner, "build_production_openrouter_chat", lambda **kw: (InvoiceControl(), close))
    flags = ["--live-pilot", "--allow-paid-api", "--engine", engine, "--model", InvoiceControl.model_name,
             "--semantic-model", "judge", "--semantic-budget-usd", "0.01",
             "--paired-users", "--dynamic-seeds", "93", "--arms", D.value, "--output-dir", str(tmp_path)]
    assert main(flags) == 0
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["newly_executed_runs"] == 8 and summary["semantic_model"] == "judge"
    assert summary["paired"][D.value]["matched_trials"] == 2
    assert main(flags) == 0
    assert json.loads((tmp_path / "summary.json").read_text())["newly_executed_runs"] == 0
    with pytest.raises(SystemExit):
        main(flags + ["--no-resume"])
    with pytest.raises(SystemExit):
        main(flags + ["--semantic-model", InvoiceControl.model_name])
