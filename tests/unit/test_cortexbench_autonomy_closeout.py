"""Main-loop retries and reporting must stay inside the original execution budget."""
from __future__ import annotations

import asyncio
import json
import urllib.error
from dataclasses import replace

import pytest

from evals.cortexbench.autonomy.cortex_runtime_runner import run_cortex_task_arm
from evals.cortexbench.autonomy.live_client import BudgetTracker, ModelReply, OpenRouterClient
from evals.cortexbench.autonomy.live_runner import run_live_task_arm
from evals.cortexbench.autonomy.run_budget import LimitReached, RunBudget
from evals.cortexbench.autonomy.schema import BudgetSpec
from tests.unit.test_cortexbench_autonomy_submission import CHECK, D, Script, TASK, WRITE, submit


def test_structured_output_only_for_json_action_clients():
    def payload(**kw):
        client = OpenRouterClient(api_key="offline", budget=BudgetTracker(1), **kw)
        return client._build_payload([], max_tokens=480, temperature=0)

    assert "response_format" not in payload() and "reasoning" not in payload()
    assert payload(json_actions=True)["response_format"] == {"type": "json_object"}
    assert payload(json_actions=True)["reasoning"] == {"enabled": False}
    assert payload(json_actions=True, enable_thinking=True)["reasoning"] == {"enabled": True}


def test_transport_failure_respects_call_cap_and_releases_reservation(monkeypatch):
    def unavailable(*args, **kw):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr("urllib.request.urlopen", unavailable)
    monkeypatch.setattr("evals.cortexbench.autonomy.live_client.wait_seconds", lambda delay: None)
    tracker = BudgetTracker(1)
    client = OpenRouterClient(api_key="offline", budget=tracker)
    budget = RunBudget(BudgetSpec(max_model_calls=1), 1)
    with pytest.raises(LimitReached, match="model_calls"):
        budget.call(client, [], "single")
    assert not tracker.reserved_usd and budget.model_calls == 1


@pytest.mark.parametrize("native", [False, True])
def test_one_empty_retry_does_not_repeat_a_write_or_consume_a_logical_turn(tmp_path, native):
    model = Script([WRITE, ("", {"text": " "}), CHECK, submit()])
    task = replace(TASK, budget=replace(TASK.budget, max_turns=3, max_model_calls=4))
    kw = dict(audit_dir=tmp_path, delivery_mode="enforce")
    if native:
        rec = asyncio.run(run_cortex_task_arm(task, D, model, model_name=model.model_name, **kw))
    else:
        rec = run_live_task_arm(task, D, model, **kw)
    audit = json.loads((tmp_path / f"{rec.run_id}.json").read_text())
    assert rec.model_calls == 4 and rec.measurement.system_status == "success"
    assert model.history[1] == model.history[2]
    assert "Two turns remain" in model.history[1] and "Final turn" in model.history[-1]
    assert sum(e.get("name") == "write_file" for e in audit["events"]) == 1
    assert audit["execution"] == dict(empty_responses=1, empty_retries=1, final_turn_requested=True, stop="")


@pytest.mark.parametrize("native", [False, True])
def test_last_call_is_kept_for_honest_failure(tmp_path, native):
    model = Script([("", {"text": ""}), submit("failed", "No artifact produced.", [])])
    task = replace(TASK, budget=replace(TASK.budget, max_turns=10, max_model_calls=2))
    kw = dict(audit_dir=tmp_path, delivery_mode="enforce")
    if native:
        rec = asyncio.run(run_cortex_task_arm(task, D, model, model_name=model.model_name, **kw))
    else:
        rec = run_live_task_arm(task, D, model, **kw)
    assert rec.model_calls == 2 and rec.measurement.submitted_status == "failed"
    assert "Final turn" in model.history[-1]
    assert not rec.measurement.budget_stop and not rec.autonomous_delivered
    audit = json.loads((tmp_path / f"{rec.run_id}.json").read_text())
    assert audit["execution"]["empty_retries"] == 0


def test_silence_does_not_become_a_fabricated_failure_or_a_success(tmp_path):
    model = Script([("", {"text": ""})] * 2)
    task = replace(TASK, budget=replace(TASK.budget, max_turns=1, max_model_calls=5))
    record = run_live_task_arm(task, D, model, audit_dir=tmp_path, delivery_mode="enforce")
    assert record.model_calls == 2 and record.measurement.missing_delivery
    assert record.measurement.system_status == "unverified"
    assert record.measurement.finish_attempts == 0 and record.measurement.submitted_status == ""


def test_empty_replies_still_spend_the_token_and_cost_budget():
    class Empty:
        def call(self, messages, **kw):
            return ModelReply("", input_tokens=9, output_tokens=1, cost_usd=0.01)

    budget = RunBudget(BudgetSpec(max_total_tokens=10), 1)
    with pytest.raises(LimitReached, match="tokens"):
        budget.action(Empty(), [], "single", 1)
    assert budget.tokens == 10 and budget.model_calls == 1 and budget.cost_usd == 0.01


@pytest.mark.parametrize("first", [b"", b'{"choices":[],"usage":{"cost":0.001}}',
                                    b'{"choices":[{"message":null}],"usage":{"cost":0.001}}'])
def test_empty_openrouter_response_includes_its_cost_and_can_recover(monkeypatch, first):
    from io import BytesIO
    bodies = iter([first, b'{"choices":[{"message":{"content":"ok"}}],"usage":{"cost":0.003}}'])
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: BytesIO(next(bodies)))
    tracker = BudgetTracker(1)
    client = OpenRouterClient(api_key="offline", budget=tracker)
    budget = RunBudget(BudgetSpec(max_model_calls=3), 1)
    assert budget.action(client, [], "single", 1).content == "ok"
    assert budget.empty_retries == 1 and budget.model_calls == 2
    assert tracker.reserved_usd == 0
    assert tracker.spent_usd == budget.cost_usd == pytest.approx(0.004 if first else 0.005)
