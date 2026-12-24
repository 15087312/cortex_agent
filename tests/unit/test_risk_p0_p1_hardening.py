"""Risk 后端 P0/P1 补齐回归测试：防截断JSON泄漏、默认路径、跨层级私聊、单run协调器、决策计费与负责人区分。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from modules.database.risk_private_repo import RiskPrivateRepository
from modules.database.risk_repo import RiskRepository
from modules.database.session_repo import SessionRepository
from modules.thinking.risk.budget import RiskBudgetTracker
from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel, RunSpec
from modules.thinking.risk.engine import run_risk_session
from modules.thinking.risk.model_caller import (
    RealRiskModelCaller,
    _to_turn_result,
    make_default_decision_fn,
)
from modules.thinking.risk.private_turn import PrivateTurnCoordinator
from modules.thinking.risk.supervisor_decision import SupervisorDecisionContext


def _member(mid: str, tier: str, name: str = "", can_del: bool = False) -> MemberSpec:
    return MemberSpec(
        member_id=mid,
        instance_id=mid,
        owner_id=f"{tier}::{mid}",
        tier=tier,
        display_name=name or mid,
        role=mid,
        can_delegate_experts=can_del,
    )


def test_truncated_private_json_never_leaks_to_public_post():
    """复现并回归：模型返回被截断的含 private_requests 的 JSON 时，严禁写入 public_post 或 draft_final。"""
    canary = "LEAK_TEST_TOKEN_999"
    truncated = (
        '```json\n'
        '{"public_post": "正常摘要", '
        f'"private_requests": [{{"to": "sup_b", "body": "内部线索 {canary}'
    )
    res = _to_turn_result(truncated, {"total_tokens": 50}, default_field="public_post")
    assert res.public_post == ""
    assert res.draft_final == ""
    assert canary not in res.public_post
    assert canary not in res.draft_final

    raw_brace = f'{{"public_post":"abc","private_requests":[{{"to":"sup_b","body":"{canary}'
    res2 = _to_turn_result(raw_brace, {"total_tokens": 40}, default_field="draft_final")
    assert res2.public_post == ""
    assert res2.draft_final == ""


@pytest.mark.asyncio
async def test_private_dm_allows_any_two_distinct_agents(tmp_path, monkeypatch):
    """允许任意两名参与 Agent（含 large↔supervisor、supervisor↔expert、expert↔expert）建立双人私聊。"""
    from tests.unit.test_risk_main_chat_integration import _make_temp_db

    mgr = _make_temp_db(tmp_path, monkeypatch)
    rrepo = RiskRepository(mgr)
    prepo = RiskPrivateRepository(db_path=tmp_path / "priv.db")
    cfg = RiskSettingsModel(round_policy="fixed", rounds=2, max_supervisors=2, private_enabled=True, wake_supervisor_on_dm=True)
    budget = RiskBudgetTracker(max_model_calls=20, max_total_tokens=100000, reserve_final_calls=1)

    rrepo.create_run(
        session_id="s1",
        run_id="r1",
        client_request_id="c1",
        user_message_id="u1",
        mode="risk",
        config_version=1,
        config_snapshot=cfg.model_dump(mode="json"),
        memory_lib_id="默认",
        target_rounds=2,
        round_policy="fixed",
        generation=1,
    )
    coord = PrivateTurnCoordinator(
        session_id="s1",
        run_id="r1",
        user_goal="核查系统状态",
        settings=cfg,
        public_repo=rrepo,
        private_repo=prepo,
        budget=budget,
    )

    cmd = _member("cmd", "large", "总指挥", True)
    sup = _member("sup_a", "supervisor", "主管A", True)
    exp1 = _member("exp_1", "expert", "专家1", False)
    exp2 = _member("exp_2", "expert", "专家2", False)

    async def _reply_stop(ctx):
        return {"decision": "reply_only", "reply_body": "收到", "has_new_clue": False}

    for a, b in ((cmd, sup), (sup, exp1), (exp1, exp2)):
        out = await coord.run_exchange(
            round_no=1,
            initiator=a,
            peer=b,
            initial_body=f"来自 {a.member_id} 的协作消息",
            decision_fn=_reply_stop,
        )
        assert out.thread_id
        assert out.messages_posted == 2
        assert out.exchanges_completed >= 1

    # 共享计数器跨调用累加
    assert coord.counters()["pairs_used"] == 3


@pytest.mark.asyncio
async def test_default_decision_fn_bills_shared_budget_and_enforces_deadline():
    """默认决策模型调用必须纳入共享预算，预算不足或超时直接 decline。"""
    spec = RunSpec(
        session_id="s_b",
        run_id="r_b",
        user_message_id="u_b",
        mode="risk",
        config_version=1,
        settings=RiskSettingsModel(round_policy="fixed", rounds=1, max_supervisors=1, max_model_calls=6),
        roster=(_member("cmd", "large"), _member("sup_a", "supervisor")),
    )
    budget = RiskBudgetTracker(max_model_calls=3, max_total_tokens=50000, reserve_final_calls=1)
    deadline = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=30)

    class _FakeClient:
        async def chat(self, messages, tools=None, **kwargs):
            return SimpleNamespace(
                message=SimpleNamespace(content=json.dumps({"decision": "reply_only", "reply_body": "ok", "has_new_clue": False})),
                usage={"total_tokens": 111},
            )

    caller = RealRiskModelCaller(client_provider=lambda tier: _FakeClient())
    dec_fn = make_default_decision_fn(caller, spec, budget, deadline)
    ctx = SupervisorDecisionContext(
        run_id="r_b",
        round_no=1,
        thread_id="t1",
        message_id="m1",
        sender=_member("sup_a", "supervisor"),
        recipient=_member("sup_b", "supervisor"),
        message_body="请确认状态",
        user_goal="测试计费",
    )

    out = await dec_fn(ctx)
    assert out["decision"] == "reply_only"
    snap = budget.snapshot()
    assert snap["settled_calls"] == 1
    assert snap["settled_tokens"] == 111

    # 消耗剩余非预留额度后，决策应因 budget_exhausted 直接 decline 且不再调用模型
    ok, _, rsv = budget.reserve(category="private", estimated_tokens=100)
    assert ok is True
    budget.settle(rsv, actual_tokens=100)
    out2 = await dec_fn(ctx)
    assert out2["decision"] == "decline"
    assert out2["reason"] == "call_budget_exhausted"

    # 过期截止时间直接 decline
    expired_dec = make_default_decision_fn(
        caller,
        spec,
        RiskBudgetTracker(max_model_calls=10, max_total_tokens=50000, reserve_final_calls=1),
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1),
    )
    out3 = await expired_dec(ctx)
    assert out3["decision"] == "decline"
    assert out3["reason"] == "timeout"


@pytest.mark.asyncio
async def test_engine_default_path_no_injected_callbacks_and_owner_assignment(tmp_path, monkeypatch):
    """不注入 recaller/decision_fn/autonomous_runner_fn 时，默认路径也能完成召回、私聊决策、负责人区分与终态提交。"""
    from tests.unit.test_risk_main_chat_integration import _make_temp_db

    mgr = _make_temp_db(tmp_path, monkeypatch)
    rrepo = RiskRepository(mgr)
    prepo = RiskPrivateRepository(db_path=tmp_path / "priv_default.db")
    cfg = RiskSettingsModel(
        round_policy="fixed",
        rounds=2,
        max_supervisors=2,
        private_enabled=True,
        allow_unassigned_readonly_self_check=False,
        max_model_calls=24,
    )
    spec = RunSpec(
        session_id="s_def",
        run_id="r_def",
        user_message_id="u_def",
        mode="risk",
        config_version=1,
        settings=cfg,
        roster=(
            _member("cmd", "large", "总指挥", True),
            _member("sup_a", "supervisor", "主管A", True),
            _member("sup_b", "supervisor", "主管B", False),
        ),
    )

    large_calls = {"n": 0}
    sup_calls = {"n": 0}

    class _FakeLLM:
        def __init__(self, tier: str):
            self.tier = tier

        async def chat(self, messages, tools=None, **kwargs):
            sys_txt = messages[0].content if messages else ""
            if self.tier == "large":
                large_calls["n"] += 1
                if large_calls["n"] == 1:
                    return SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps({
                            "public_post": "开场讨论",
                            "next_question": "请主管A负责主核查，主管B参与讨论。",
                            "assigned_supervisors": ["sup_a"],
                        }, ensure_ascii=False)),
                        usage={"total_tokens": 80},
                    )
                if large_calls["n"] in (2, 3):
                    return SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps({
                            "public_post": "评审通过",
                            "next_question": "继续第2轮",
                            "checks": {"ok": large_calls["n"] == 3},
                            "has_new_evidence": large_calls["n"] == 2,
                            "draft_final": "阶段结论",
                        }, ensure_ascii=False)),
                        usage={"total_tokens": 80},
                    )
                return SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps({"draft_final": "最终正式回复"}, ensure_ascii=False)),
                    usage={"total_tokens": 80},
                )

            # 默认自主决策调用（来自 make_default_decision_fn）
            if "你收到一条来自队友的私信" in sys_txt:
                return SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps({
                        "decision": "investigate",
                        "reason": "未获正式指派但想核查",
                        "has_new_clue": False,
                    }, ensure_ascii=False)),
                    usage={"total_tokens": 60},
                )

            sup_calls["n"] += 1
            if "主管A" in sys_txt and sup_calls["n"] <= 2:
                return SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps({
                        "public_post": "主管A汇报完成",
                        "has_new_evidence": True,
                        "private_requests": [{"to": "sup_b", "body": "请顺便核查一下"}],
                    }, ensure_ascii=False)),
                    usage={"total_tokens": 70},
                )
            return SimpleNamespace(
                message=SimpleNamespace(content=json.dumps({
                    "public_post": "主管汇报完成",
                    "has_new_evidence": True,
                }, ensure_ascii=False)),
                usage={"total_tokens": 70},
            )

    caller = RealRiskModelCaller(client_provider=lambda tier: _FakeLLM(tier))

    # 不注入 recaller / decision_fn / autonomous_runner_fn
    res = await run_risk_session(
        spec=spec,
        user_input="评估上线风险",
        caller=caller,
        repo=rrepo,
        private_repo=prepo,
        final_message_id_factory=lambda _: "msg_real_1",
    )
    assert res["state"] == "completed"
    assert res["completed_rounds"] == 2
    assert isinstance(res.get("recall_stats"), dict)
    assert res["recall_stats"]["totals"]["calls"] >= 1

    # sup_b 未在 assigned_supervisors 中 → 发起 investigate 应被降级为 request_scope 并使用固定模板上报（不含模型自由文本）
    posts = rrepo.list_recent_public_posts("r_def", limit=100)
    assert any("请求扩大任务授权范围" in str(p.get("body") or "") for p in posts)
    assert all("未获正式指派但想核查" not in str(p.get("body") or "") for p in posts)
