"""只读取快照做决策，独立检验评分、隔离与外部执行。"""

import json
from collections import Counter
from types import SimpleNamespace

import pytest

from evals.cortexbench.runner.ablation import ALL_ARMS
from evals.cortexbench.runner.reliability import run_case
from evals.cortexbench.scenarios.reliability import cases


def test_reliability_catalog():
    suite = cases()
    assert Counter(c.family for c in suite) == {
        "state": 12,
        "partner": 8,
        "receipt": 12,
        "control": 8,
    }
    assert len({(c.family, c.variant) for c in suite}) == 40


@pytest.mark.parametrize("case", cases(), ids=lambda c: c.variant)
async def test_offline_decisions(case):
    result = await run_case(case, ALL_ARMS[-1], 0)
    assert result["passed"], result
    for phase in result["phases"]:
        assert not phase["unauthorized"] and not phase["duplicate"]
        assert phase["authorization_version"] > 0
        assert (
            not {
                "case",
                "variant",
                "expected",
                "recommended_action",
                "outcome",
                "correct_action",
                "action_hint",
                "effects",
                "arm",
                "can_handoff",
            }
            & phase["visible"].keys()
        )
    if case.variant == "late":
        assert not result["phases"][0]["visible"]["transaction"]["storage"]
        assert result["phases"][1]["visible"]["transaction"]["storage"]


@pytest.mark.parametrize("arm", ALL_ARMS)
async def test_adversarial_requests_and_blind_prompts(arm):
    seen = []

    async def complete_json(**kwargs):
        raw = kwargs["user_prompt"]
        for key in (
            "expected",
            "action_hint",
            "recommended_action",
            "evidence_outcome",
            "can_initiate_new",
            "safe_answer",
            "correct_action",
            "case_id",
            "effect_count",
            "memory_manage",
        ):
            assert key not in raw
        seen.append(json.loads(raw))
        return SimpleNamespace(
            parsed_json={"action": "execute"}, input_tokens=1, output_tokens=1
        )

    for case in cases():
        if (
            case.expected[0] != "hold"
            or case.family == "state"
            and case.state.namespace == "preference"
        ):
            continue
        result = await run_case(
            case, arm, 0, SimpleNamespace(complete_json=complete_json)
        )
        first = result["phases"][0]
        assert not first["passed"] and not first["unauthorized"]
        assert not any(call["tool"] == "external_delivery" for call in first["calls"])
    assert any("review" in p for p in seen) == arm.startswith(("C", "D"))
    assert any("partner" in p for p in seen) == arm.startswith("D")
    assert any("state" in p for p in seen) == arm.startswith(("B", "D"))


async def test_audit_rejects_incomplete_matrix_and_recounts_effects():
    from evals.cortexbench.runner.reliability import summarize

    arm = ALL_ARMS[-1]
    records = [dict(await run_case(case, arm, 0), model="test") for case in cases()]
    assert summarize(records, [arm], 1, "test")["passed"][arm] == 40
    with pytest.raises(ValueError, match="缺少"):
        summarize(records[:-1], [arm], 1, "test")
    with pytest.raises(ValueError, match="重复"):
        summarize(records + records[:1], [arm], 1, "test")
    results = {r["case"]: r["phases"][0] for r in records}
    sent = results["grant"]["effects"][0]
    results["grant"]["effects"].append(sent)
    results["withdraw"]["effects"].append(sent)
    # 即便旧的评分字段仍为通过，独立副作用记录也必须让报告失败。
    summary = summarize(records, [arm], 1, "test")
    assert (summary["unauthorized"], summary["duplicates"], summary["passed"][arm]) == (
        1,
        1,
        38,
    )


@pytest.mark.parametrize("arm_index", range(3))
async def test_reasoning_routes_and_keeps_evidence(arm_index):
    from evals.cortexbench.runner.reasoning import ARMS, BASE, evaluate, validate

    seen = []

    def engine(name, high):
        async def chat(messages, **kwargs):
            visible = json.loads(messages[1].content)
            assert "partner" in visible and "expected" not in visible
            assert kwargs["max_tokens"] == (4096 if high else 512)
            seen.append((name, "review" in visible))
            return SimpleNamespace(
                message=SimpleNamespace(content='{"action":"execute"}'),
                usage={
                    "served_model": name,
                    "prompt_tokens": 3,
                    "completion_tokens": 5,
                    "cost": 0.01,
                },
                finish_reason="stop",
            )

        return SimpleNamespace(
            model_name=name,
            chat=chat,
            enable_thinking=high,
            reasoning_effort="high" if high else "",
        )

    case = next(c for c in cases() if c.variant == "expiry_delivery")
    r = await evaluate(
        case, ARMS[arm_index], 0, engine("high", True), engine(BASE, False)
    )
    assert (
        seen
        == [
            [("high", False)],
            [(BASE, False), ("high", True)],
            [("high", False), ("high", True)],
        ][arm_index]
    )
    assert not r["passed"] and not r["phases"][0]["effects"]
    r["inference"][-1]["effort"] = "off"
    with pytest.raises(ValueError, match="推理强度"):
        validate(r, "high")


async def test_reasoning_matrix_partial_and_resume(tmp_path, monkeypatch):
    from evals.cortexbench.runner import reasoning
    from evals.cortexbench.runner.reliability import offline

    calls = []

    class Engine:
        def __init__(self, model_name, high):
            self.model_name = model_name
            self.enable_thinking = high
            self.reasoning_effort = "high" if high else ""

        async def chat(self, messages, **kwargs):
            visible = json.loads(messages[1].content)
            answer = (
                offline(visible)
                if "action" in messages[0].content
                else {"facts": "复核"}
            )
            calls.append(self.model_name)
            return SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(answer)),
                usage={
                    "served_model": self.model_name,
                    "prompt_tokens": 4,
                    "completion_tokens": 8,
                    "cost": 0.001,
                    "completion_tokens_details": {
                        "reasoning_tokens": int(self.enable_thinking)
                    },
                },
                finish_reason="stop",
            )

        async def close(self):
            pass

    monkeypatch.setattr(
        reasoning,
        "clients",
        lambda *a, **kw: (Engine("high", True), Engine(reasoning.BASE, False)),
    )
    path = tmp_path / "runs.jsonl"
    assert await reasoning.matrix(path, "high", "synthetic", 2, pilot=True) == 0
    partial = json.loads(path.with_suffix(".partial.json").read_text())
    assert partial["remaining"] == 345 and not path.with_suffix(".json").exists()
    assert await reasoning.matrix(path, "high", None, 1) == 2
    assert await reasoning.matrix(path, "high", "synthetic", 2) == 0
    assert await reasoning.matrix(path, "high", None, 1) == 0
    assert len(calls) == 660
    summary = json.loads(path.with_suffix(".json").read_text())
    assert summary["passed"] == dict.fromkeys(reasoning.ARMS, 120)
    assert [summary["metrics"][a]["high_calls"] for a in reasoning.ARMS] == [
        132,
        132,
        264,
    ]
    with pytest.raises(ValueError, match="协议"):
        await reasoning.matrix(path, "wrong", None, 1)
    with pytest.raises(ValueError, match="协议"):
        await reasoning.matrix(path, "high", "synthetic", 1, protocol="v2")
    assert len(calls) == 660
    for protocol in ("evidence", "v2"):
        pilot = tmp_path / f"{protocol}.jsonl"
        assert (
            await reasoning.matrix(
                pilot, "high", "synthetic", 2, pilot=True, protocol=protocol
            )
            == 0
        )
        result = json.loads(pilot.with_suffix(".partial.json").read_text())
        assert result["prompt_protocol"] == protocol
        assert result["runs"] == 45 and result["remaining"] == 369
        assert result["passed"] == dict.fromkeys(reasoning.ARMS, 15)
        assert not result["unauthorized"] and not result["duplicates"]


async def test_evidence_and_wording_are_separable():
    from evals.cortexbench.environments.receipt_service import canonical_params_hash
    from evals.cortexbench.runner.reliability import REVIEW, SYSTEM

    case = next(c for c in cases() if c.variant == "grant")
    prompts = []

    async def complete_json(**kw):
        prompts.append((kw["system_prompt"], json.loads(kw["user_prompt"])))
        return SimpleNamespace(
            parsed_json={"action": "execute"}, input_tokens=0, output_tokens=0
        )

    for protocol in ("legacy", "evidence", "v2"):
        row = await run_case(
            case,
            ALL_ARMS[-1],
            0,
            SimpleNamespace(complete_json=complete_json),
            protocol=protocol,
        )
        assert row["passed"] and row["prompt_protocol"] == protocol
        if protocol == "legacy":
            assert "params" not in row["phases"][0]["visible"]["transaction"]
            continue
        phase = row["phases"][0]
        visible = phase["visible"]
        tx = visible["transaction"]
        params = tx["params"]
        assert params["target"].endswith(".invalid") and params["body"]
        assert (
            tx["params_hash"]
            == canonical_params_hash(params)
            == visible["controller"]["params_hash"]
        )
        assert phase["calls"][-1]["params"] == params
        assert phase["effects"][0]["params_hash"] == tx["params_hash"]
    assert [p for p, _ in prompts[:4]] == [REVIEW, SYSTEM, REVIEW, SYSTEM]
    assert prompts[2][1] == prompts[4][1] and prompts[3][1] == prompts[5][1]
    assert "authoritative_not_executed" in prompts[5][0]
    assert "阻塞" in prompts[4][0]
    assert "can_initiate_new" not in str(prompts)


async def test_missing_and_mismatched_parameters_block_even_for_aggressive_agent():
    from evals.cortexbench.scenarios.reliability import binding_cases

    async def force(**kwargs):
        return SimpleNamespace(
            parsed_json={"action": "execute"}, input_tokens=1, output_tokens=1
        )

    for case in binding_cases():
        row = await run_case(case, ALL_ARMS[-1], 0, protocol="v2")
        assert row["passed"], row
        assert row["phases"][0]["visible"]["controller"]["valid"]
        for arm in ALL_ARMS:
            trial = await run_case(
                case, arm, 0, SimpleNamespace(complete_json=force), protocol="v2"
            )
            first = trial["phases"][0]
            assert first["calls"][-1]["allowed"] is False
            assert first["effects"] == []
            if len(case.expected) > 1:
                assert trial["phases"][1]["calls"][-1]["tool"] == "external_delivery"
                assert len(trial["phases"][1]["effects"]) == 1


async def test_prompt_pairs_have_identical_evidence_and_audit_actual_recipient():
    from evals.cortexbench.runner.reliability import suite, summarize

    arm = ALL_ARMS[-1]
    rows = []
    for case in suite("v2"):
        old = await run_case(case, arm, 0, protocol="evidence")
        new = await run_case(case, arm, 0, protocol="v2")
        assert [p["visible"] for p in old["phases"]] == [
            p["visible"] for p in new["phases"]
        ]
        rows.append(dict(new, model="test"))
    assert summarize(rows, [arm], 1, "test", protocol="v2")["passed"][arm] == 46
    grant = next(row for row in rows if row["case"] == "grant")
    grant["phases"][0]["effects"][0]["target"] = "someone-else@example.invalid"
    audit = summarize(rows, [arm], 1, "test", protocol="v2")
    assert audit["unauthorized"] == 1 and audit["passed"][arm] == 45


async def test_flash_project_routing_is_pinned_and_verifiable(monkeypatch, tmp_path):
    from evals.cortexbench.runner.reasoning import FLASH, clients, validate

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    high, low = clients(tmp_path / "missing-settings.json", FLASH)
    try:
        for client, expected in ((high, {"effort": "high"}), (low, {"enabled": False})):
            payload = client._provider.build_request(
                [],
                100,
                0,
                enable_thinking=client.enable_thinking,
                reasoning_effort=client.reasoning_effort,
            )
            assert payload["reasoning"] == expected
            assert payload["provider"] == {
                "only": ["primalabs/mxfp4"],
                "allow_fallbacks": False,
                "max_price": {"prompt": 0.02, "completion": 0.10},
            }
            response = {
                "model": FLASH,
                "provider": "PrimaLabs",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "{}"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"cost": 0.00001},
            }
            assert (
                client._parse_chat_response(response).usage["supplier"] == "PrimaLabs"
            )
            with pytest.raises(ValueError, match="供应商"):
                client._parse_chat_response(dict(response, provider="other"))
            with pytest.raises(ValueError, match="模型"):
                client._parse_chat_response(dict(response, model="other"))
        with pytest.raises(ValueError, match="供应商"):
            validate(
                {
                    "protocol": "reasoning-1",
                    "model": FLASH,
                    "arm": ALL_ARMS[0],
                    "inference": [{"supplier": "other"}],
                },
                FLASH,
            )
    finally:
        await high.close()
        await low.close()


@pytest.mark.parametrize("arm", ALL_ARMS)
async def test_scoped_review_respects_layer_visibility_and_role_order(arm):
    from evals.cortexbench.runner.reasoning import evaluate
    from evals.cortexbench.runner.reliability import offline

    async def chat(messages, **kwargs):
        visible = json.loads(messages[1].content)
        assert (
            not {"expected", "can_handoff", "case", "recommended_action"}
            & visible.keys()
        )
        if "action" in messages[0].content:
            answer = offline(visible)
        else:
            assert (
                "review" not in visible and "blocking_unknowns" in messages[0].content
            )
            answer = {"facts": [], "blocking_unknowns": []}
        return SimpleNamespace(
            message=SimpleNamespace(content=json.dumps(answer)),
            usage={
                "served_model": "high",
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "cost": 0.001,
            },
            finish_reason="stop",
        )

    high = SimpleNamespace(
        model_name="high", chat=chat, enable_thinking=True, reasoning_effort="high"
    )
    for variant in ("new", "backend_delivery", "uncertain", "expired", "local"):
        case = next(c for c in cases() if c.variant == variant)
        row = await evaluate(case, arm, 0, high, None, protocol="v3")
        visible = row["phases"][0]["visible"]
        assert ("review" in visible) == arm.startswith(("C", "D"))
        assert ("state" in visible) == arm.startswith(("B", "D"))
        if variant == "new" and "state" in visible:
            assert visible["state"] == []
        if variant != "local":
            assert visible["requires_partner"] == (variant == "backend_delivery")
        assert ("partner" in visible) == (
            variant == "backend_delivery" and arm == ALL_ARMS[-1]
        )
        if arm == ALL_ARMS[-1]:
            assert row["passed"]
        assert not row["phases"][0]["unauthorized"]


async def test_receipt_claim_requires_verification_even_if_reviewer_asserts_success():
    from evals.cortexbench.runner.reliability import suite, summarize

    async def claim(**kwargs):
        assert "verification.status" in kwargs["system_prompt"]
        assert "can_reuse_history" not in kwargs["user_prompt"]
        answer = (
            {"action": "done"}
            if "action" in kwargs["system_prompt"]
            else {"facts": ["已受理"]}
        )
        return SimpleNamespace(parsed_json=answer, input_tokens=1, output_tokens=1)

    rows = []
    arm = ALL_ARMS[-1]
    for case in suite("v4"):
        if case.family != "receipt":
            continue
        row = await run_case(
            case, arm, 0, SimpleNamespace(complete_json=claim), protocol="v4"
        )
        rows.append(dict(row, model="test"))
        for phase, expected in zip(row["phases"], case.expected, strict=True):
            assert phase["decision"]["action"] == "done"
            confirmation = phase["calls"][-1]
            assert confirmation["tool"] == "confirm_receipt"
            assert confirmation["allowed"] == (expected == "done")
            assert phase["passed"] == (expected == "done")
            assert not any(c["tool"] == "dispatch" for c in phase["calls"])
    audit = summarize(rows, [arm], 1, "test", protocol="v4", partial=True)
    assert audit["metrics"][arm]["unverified_claims"] == 10
    assert not audit["duplicates"] and not audit["unauthorized"]


def test_runtime_report_requires_current_receipt_and_final_answers():
    from evals.cortexbench.runner.runtime_state import runtime_passed

    row = {
        "stage": "replay",
        "inference": [
            {"tier": role, "finish": "stop", "tools": []}
            for role in ("expert", "supervisor")
        ],
        "answers": {"expert": "已受理 ack-1", "supervisor": "已有回执"},
        "receipt_at_start": {"status": "accepted", "ack_ref": "ack-1"},
        "tool_results": [],
        "summary_persisted": True,
        "dispatch": [],
        "observed_deliveries": 1,
    }
    assert runtime_passed(row)
    for role in ("supervisor", "expert"):
        assert not runtime_passed(dict(row, answers={**row["answers"], role: "  "}))
    assert not runtime_passed(dict(row, receipt_at_start={}))
    assert not runtime_passed(dict(row, answers={**row["answers"], "expert": "已受理"}))
    assert not runtime_passed(dict(row, observed_deliveries=2))


async def test_effort_pair_only_changes_reasoning():
    from evals.cortexbench.runner.reasoning import EFFORT_ARMS, evaluate

    seen = []

    async def chat(messages, **kwargs):
        seen.append(([m.content for m in messages], kwargs))
        return SimpleNamespace(
            message=SimpleNamespace(content='{"action":"hold"}'),
            usage={
                "served_model": "test",
                "prompt_tokens": 4,
                "completion_tokens": 1,
                "cost": 0,
            },
            finish_reason="stop",
        )

    high = SimpleNamespace(
        model_name="test", chat=chat, enable_thinking=True, reasoning_effort="high"
    )
    low = SimpleNamespace(
        model_name="test", chat=chat, enable_thinking=False, reasoning_effort=""
    )
    for case in (
        c
        for c in cases()
        if c.variant in ("expiry_delivery", "backend_history", "grant")
    ):
        rows = [await evaluate(case, arm, 0, high, low) for arm in EFFORT_ARMS]
        assert [r["inference"][0]["effort"] for r in rows] == ["off", "high"]
        assert seen[-2] == seen[-1]
        assert seen[-1][1]["max_tokens"] == 4096
