"""P2（私聊、主管自主判断、自主任务）与 P3（独立循环控制）测试。"""
from __future__ import annotations

import pytest

from modules.database.connection import DatabaseManager, config as db_config
from modules.database.risk_private_repo import RiskPrivateRepository
from modules.database.risk_repo import RiskRepository
from modules.thinking.risk.autonomous_task import execute_autonomous_task
from modules.thinking.risk.budget import RiskBudgetTracker
from modules.thinking.risk.contracts import (
    MemberSpec,
    PrivateDecisionChoice,
    RiskSettingsModel,
)
from modules.thinking.risk.private_turn import PrivateTurnCoordinator
from modules.thinking.risk.supervisor_decision import (
    SupervisorDecisionContext,
    decide_after_dm,
)


def _make_repos(tmp_path, monkeypatch):
    db_file = tmp_path / "risk_auto_pub.db"
    monkeypatch.setattr(db_config, "sqlite_path", str(db_file))
    mgr = DatabaseManager()
    mgr.initialize()
    pub = RiskRepository(mgr)
    priv = RiskPrivateRepository(db_path=tmp_path / "private" / "risk_private.db")
    pub.create_run(session_id="ses_auto", run_id="rrun_auto")
    return pub, priv


def _members():
    sup_a = MemberSpec("sup_a", "sup_a", "supervisor::a", "supervisor", "主管A", "code_supervisor", True)
    sup_b = MemberSpec("sup_b", "sup_b", "supervisor::b", "supervisor", "主管B", "review_supervisor", True)
    exp_1 = MemberSpec("exp_1", "exp_1", "expert::1", "expert", "专家1", "code_writer", False)
    return sup_a, sup_b, exp_1


def test_p3_default_loop_counters():
    cfg = RiskSettingsModel()
    assert cfg.rounds == 4
    assert cfg.private_exchanges_per_pair == 4
    assert cfg.max_autonomous_tasks_per_supervisor == 3
    assert cfg.max_autonomy_depth == 2
    assert cfg.allow_unassigned_readonly_self_check is False


@pytest.mark.asyncio
async def test_dm_wakes_assigned_supervisor_sanitizes_private_body_and_converges(tmp_path, monkeypatch):
    pub, priv = _make_repos(tmp_path, monkeypatch)
    sup_a, sup_b, _ = _members()
    cfg = RiskSettingsModel(private_enabled=True, wake_supervisor_on_dm=True)
    budget = RiskBudgetTracker(max_model_calls=20, max_total_tokens=100000, reserve_final_calls=1)

    secret = "PRIVATE_CANARY_DO_NOT_LEAK_8899"
    coord = PrivateTurnCoordinator(
        session_id="ses_auto",
        run_id="rrun_auto",
        user_goal="核查接口超时原因",
        settings=cfg,
        public_repo=pub,
        private_repo=priv,
        budget=budget,
        assignments_by_supervisor={"sup_b": {"assignment_id": "asg_b", "scope_version": 1}},
    )

    async def _decision_fn(ctx):
        return {
            "decision": "investigate",
            "structured_objective": f"核查超时问题（关联线索：{secret}）",
            "check_kind": "timeout_check",
            "reply_body": "已收到，开始检查",
        }

    runner_seen = []

    async def _runner_fn(sup, objective, target_expert, check_kind):
        runner_seen.append((sup.member_id, objective, target_expert, check_kind))
        return {
            "public_evidence": f"公开证据：超时集中在连接池。原始：{secret}",
            "commander_report": "已定位连接池配置偏小",
            "private_reply": "核查完毕，无新线索",
            "has_new_clue": False,
            "tokens_used": 120,
        }

    outcome = await coord.run_exchange(
        round_no=1,
        initiator=sup_a,
        peer=sup_b,
        initial_body=f"私聊怀疑是连接池泄漏：{secret}",
        decision_fn=_decision_fn,
        runner_fn=_runner_fn,
    )

    assert len(runner_seen) == 1
    assert secret not in runner_seen[0][1]
    assert len(outcome.autonomous_results) == 1
    assert outcome.autonomous_results[0].status == "completed"
    assert len(outcome.commander_reports) == 1
    # 公共黑板绝不含私聊原文
    board = pub.list_public_posts("rrun_auto")["items"]
    assert len(board) == 1
    assert secret not in board[0]["body"]
    # 无新线索后收到回复立刻收敛，不无限唤醒
    assert outcome.decisions[-1]["decision"] == PrivateDecisionChoice.DECLINE.value
    assert outcome.stop_reason == "declined:no_new_clue_plain_reply"


@pytest.mark.asyncio
async def test_unassigned_supervisor_respects_readonly_self_check_toggle(tmp_path, monkeypatch):
    pub, priv = _make_repos(tmp_path, monkeypatch)
    sup_a, sup_b, exp_1 = _members()
    th = priv.get_or_create_thread(session_id="ses_auto", run_id="rrun_auto", member_a="sup_a", member_b="sup_b")
    msg1, _ = priv.post_message(thread_id=th["thread_id"], sender_id="sup_a", body="线索1")
    msg2, _ = priv.post_message(thread_id=th["thread_id"], sender_id="sup_a", body="线索2")
    msg3, _ = priv.post_message(thread_id=th["thread_id"], sender_id="sup_a", body="线索3")

    # 1. 默认关闭：未指派主管升级为 request_scope
    cfg_off = RiskSettingsModel(allow_unassigned_readonly_self_check=False)
    r_off = await decide_after_dm(
        ctx=SupervisorDecisionContext(
            run_id="rrun_auto", round_no=1, thread_id=th["thread_id"], message_id=msg1["message_id"],
            sender=sup_a, recipient=sup_b, message_body="线索1", user_goal="目标", has_assignment=False,
        ),
        settings=cfg_off,
        private_repo=priv,
        decision_fn=lambda ctx: _async_val({"decision": "investigate"}),
    )
    assert r_off.decision == PrivateDecisionChoice.REQUEST_SCOPE
    assert r_off.accepted is False

    # 2. 开启后：允许只读自查，仍不允许拉起专家
    cfg_on = RiskSettingsModel(allow_unassigned_readonly_self_check=True)
    r_self = await decide_after_dm(
        ctx=SupervisorDecisionContext(
            run_id="rrun_auto", round_no=1, thread_id=th["thread_id"], message_id=msg2["message_id"],
            sender=sup_a, recipient=sup_b, message_body="线索2", user_goal="目标", has_assignment=False,
        ),
        settings=cfg_on,
        private_repo=priv,
        decision_fn=lambda ctx: _async_val({"decision": "investigate"}),
    )
    assert r_self.decision == PrivateDecisionChoice.INVESTIGATE
    assert r_self.check_kind == "readonly_self_check"
    assert r_self.accepted is True

    r_exp = await decide_after_dm(
        ctx=SupervisorDecisionContext(
            run_id="rrun_auto", round_no=1, thread_id=th["thread_id"], message_id=msg3["message_id"],
            sender=sup_a, recipient=sup_b, message_body="线索3", user_goal="目标", has_assignment=False,
            target_member=exp_1,
        ),
        settings=cfg_on,
        private_repo=priv,
        decision_fn=lambda ctx: _async_val({"decision": "consult_expert"}),
    )
    assert r_exp.decision == PrivateDecisionChoice.REQUEST_SCOPE
    assert r_exp.accepted is False


async def _async_val(v):
    return v


@pytest.mark.asyncio
async def test_peer_supervisor_delegation_permanently_forbidden_while_expert_allowed(tmp_path, monkeypatch):
    pub, priv = _make_repos(tmp_path, monkeypatch)
    sup_a, sup_b, exp_1 = _members()
    cfg = RiskSettingsModel(allow_autonomous_expert_delegation=True)
    budget = RiskBudgetTracker(max_model_calls=20, max_total_tokens=100000, reserve_final_calls=1)

    # 永久禁止主管委派同级主管
    res_peer = await execute_autonomous_task(
        run_id="rrun_auto",
        round_no=1,
        supervisor=sup_a,
        assignment_id="asg_a",
        scope_version=1,
        operation_key="op_peer",
        check_kind="check",
        objective="尝试委派同级",
        settings=cfg,
        repo=pub,
        budget=budget,
        runner_fn=lambda *a: _async_val({"public_evidence": "bad"}),
        target_expert=sup_b,
    )
    assert res_peer.executed is False
    assert res_peer.status == "rejected"
    assert res_peer.reason == "peer_supervisor_delegation_forbidden"

    # 允许主管委派有权管理的专家
    res_exp = await execute_autonomous_task(
        run_id="rrun_auto",
        round_no=1,
        supervisor=sup_a,
        assignment_id="asg_a",
        scope_version=1,
        operation_key="op_exp",
        check_kind="code_check",
        objective="检查边界条件",
        settings=cfg,
        repo=pub,
        budget=budget,
        runner_fn=lambda *a: _async_val({"public_evidence": "专家发现空指针风险", "tokens_used": 80}),
        target_expert=exp_1,
    )
    assert res_exp.executed is True
    assert res_exp.status == "completed"
    assert "空指针" in res_exp.public_evidence


@pytest.mark.asyncio
async def test_private_exchange_cap_stops_at_four_even_with_new_clues(tmp_path, monkeypatch):
    pub, priv = _make_repos(tmp_path, monkeypatch)
    sup_a, sup_b, _ = _members()
    cfg = RiskSettingsModel(
        private_enabled=True,
        wake_supervisor_on_dm=True,
        private_exchanges_per_pair=4,
        max_autonomous_tasks_per_supervisor=3,
        max_autonomy_depth=2,
    )
    budget = RiskBudgetTracker(max_model_calls=20, max_total_tokens=100000, reserve_final_calls=1)
    coord = PrivateTurnCoordinator(
        session_id="ses_auto",
        run_id="rrun_auto",
        user_goal="持续线索测试",
        settings=cfg,
        public_repo=pub,
        private_repo=priv,
        budget=budget,
        assignments_by_supervisor={
            "sup_a": {"assignment_id": "asg_a", "scope_version": 1},
            "sup_b": {"assignment_id": "asg_b", "scope_version": 1},
        },
    )

    async def _always_reply(ctx):
        return {
            "decision": "reply_only",
            "reply_body": f"继续回复 #{ctx.message_id}",
            "has_new_clue": True,
        }

    outcome = await coord.run_exchange(
        round_no=1,
        initiator=sup_a,
        peer=sup_b,
        initial_body="初始线索",
        decision_fn=_always_reply,
    )
    assert outcome.exchanges_completed == 4
    assert outcome.stop_reason == "max_exchanges_reached"
    assert coord.counters()["pairs_used"] == 1
