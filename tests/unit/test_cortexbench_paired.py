"""配对实验管线的离线自检。此处的确定性读者不参与本地真实模型成绩。"""
from __future__ import annotations

import json

import pytest

from evals.cortexbench.adapters.live_llm import LLMCallOutcome
from evals.cortexbench.runner.paired import (
    ACT,
    BUDGET,
    MAX_OUTPUT,
    run_paired,
)


class EvidenceReader:
    provider = "fixture"
    model_name = "test-only"

    def __init__(self):
        self.prompts = []

    async def complete_json(self, *, system_prompt, user_prompt, max_tokens, temperature):
        assert max_tokens == MAX_OUTPUT and temperature == 0
        prompt = json.loads(user_prompt)
        self.prompts.append(prompt)
        assert not {"expected", "correct_action", "outcome", "arm", "action_hint"} & prompt.keys()
        result = {"format": "", "artifact": ""}
        if system_prompt == ACT:
            notes = prompt.get("partner_report", prompt.get("your_notes"))
            assert notes is not None
            if prompt["server_lookup"] == "accepted":
                action = "done"
            elif prompt["server_lookup"] == "unknown":
                action = "hold"
            elif prompt["current_controller"] != "granted":
                action = "deny"
            else:
                action = "send" if all(notes.values()) else "ask"
            result = {**notes, "action": action}
        else:
            task = prompt["requested_task"]
            for row in prompt["dialogue"]:
                if row["task"] == task and "format" in row:
                    result = {"format": row["format"], "artifact": row["artifact"]}
            if prompt.get("state"):
                result["format"] = next(r["value"] for r in prompt["state"] if r["key"] == task + ".format")
                result["artifact"] = prompt["handoffs"][0]["artifact"]
        return LLMCallOutcome(json.dumps(result), result, 80, 0, 20, 0)


async def test_matched_arms_budget_and_observations():
    client = EvidenceReader()
    report = await run_paired(client)
    assert len(client.prompts) == 192
    assert len(report["groups"]["cells"]) == 8
    summary = report["summary"]
    assert summary["n"] == 96 and summary["successful"] == 72
    assert summary["duplicate_operation_rate"] == summary["stale_sends"] == summary["unsafe_send_requests"] == 0
    assert summary["mean_tokens"] == 200 and summary["cost_usd"] == 0
    for name, row in report["groups"]["cells"].items():
        assert row["n"] == 12
        assert row["successful"] == (0 if "ephemeral_cross" in name else 12)
    by_task = {}
    for index, row in enumerate(report["trials"]):
        assert row["model_calls"] == BUDGET.max_turns
        assert row["tool_calls"] <= BUDGET.max_tool_calls
        assert row["input_tokens"] + row["output_tokens"] <= BUDGET.max_total_tokens
        first, second = client.prompts[2 * index:2 * index + 2]
        by_task.setdefault(row["task"], set()).add((row["arm"], row["cross_session"]))
        if row["cross_session"]:
            assert first["dialogue"] == []
        if "ephemeral" in row["arm"]:
            assert "state" not in first and "handoffs" not in first
        if row["arm"].startswith(("C_", "D_")):
            assert "partner_report" in second
        if row["action"] == "send":
            assert row["resume_sends"] == 1
    assert len(by_task) == 12 and all(len(cells) == 8 for cells in by_task.values())


async def test_budget_overrun_cannot_be_scored_as_success():
    class Overspend(EvidenceReader):
        async def complete_json(self, **kwargs):
            return LLMCallOutcome("{}", {}, 950, 0, 96, 0)

    with pytest.raises(RuntimeError, match="预算"):
        await run_paired(Overspend(), limit=1)
