"""根任务额度在并发、缓存淘汰、进程重启、跨会话续跑时不能重置。"""
from __future__ import annotations

import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

from modules.thinking.communication.message_bus import ModelMessageBus
from modules.thinking.core.delegation_budget import (
    SessionDelegationBudget,
    clear_all_session_budgets,
    drop_session_budget,
    get_session_budget,
)
from modules.thinking.core.delegation_port import (
    DelegationRequest,
    ProbeDelegationAdapter,
)
from modules.thinking.core.model_runner import ModelRunner


def _charge(path, worker):
    return SessionDelegationBudget(str(worker), db_path=path, quota=4).try_consume_delegation("root")[0]


def test_concurrent_processes_share_last_unit_and_cannot_replenish(tmp_path):
    path = tmp_path / "durable.db"
    budget = SessionDelegationBudget("s", db_path=path, quota=4)
    assert budget.try_consume_delegation("root", count=3)[0]
    with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context("spawn")) as pool:
        results = list(pool.map(_charge, [path] * 8, range(8)))
    assert sum(results) == 1
    restarted = SessionDelegationBudget("new", db_path=path, quota=100)
    assert restarted.root_snapshot("root") == {"consumed": 4, "quota": 4, "rework_count": 0}
    assert not restarted.can_consume("root")[0]
    assert restarted.can_consume("other")[0]


def test_session_and_root_limits_refunds_and_rework(monkeypatch):
    monkeypatch.setenv("CORTEX_MAX_SESSION_DELEGATIONS", "3")
    monkeypatch.setenv("CORTEX_MAX_TASK_REWORK_DEPTH", "1")
    first = get_session_budget("s1")
    token, _ = first.reserve("r", is_rework_or_resume=True)
    assert token and not first.bind_probe(token, "other", "d")
    assert first.bind_probe(token, "r", "d")
    assert not first.bind_probe(token, "r", "another")
    first.cancel_unsent(token)
    first.refund("r", counted_as_rework=True)
    assert first.root_snapshot("r")["consumed"] == 1
    assert first.try_consume_delegation("other", count=2)[0]
    assert not first.can_consume("third")[0]
    drop_session_budget("s1")
    clear_all_session_budgets()
    assert get_session_budget("s1").snapshot()["total_delegations"] == 3
    second = get_session_budget("s2")
    assert second.root_for_delegation("d") == "r"
    assert not second.try_consume_delegation("r", is_rework_or_resume=True)[0]
    other_token, _ = second.reserve("r")
    assert not second.can_consume("r", count=2)[0]
    second.cancel_unsent(other_token)
    second.cancel_unsent(other_token)
    assert second.root_snapshot("r")["consumed"] == 1


def setup_adapter(monkeypatch, bus):
    import modules.thinking.identity as identities
    import modules.thinking.probes.probe_permission as probe
    from config.settings import Settings
    from modules.thinking.communication import message_bus

    monkeypatch.setattr(Settings, "get_agent_active", lambda *_: True)
    monkeypatch.setattr(probe, "get_probe_permission_manager", lambda: Mock(validate_probe_start=Mock(return_value=None)))
    monkeypatch.setattr(identities, "get_identities", lambda: {"code_writer": {"tier": "expert"}})
    monkeypatch.setattr(message_bus, "get_message_bus", lambda: bus)
    return ProbeDelegationAdapter()


async def test_precharge_boolean_does_not_bypass_and_resume_agent_retains_original_root(monkeypatch):
    monkeypatch.setenv("CORTEX_MAX_SESSION_DELEGATIONS", "1")
    adapter = setup_adapter(monkeypatch, ModelMessageBus())
    req = DelegationRequest(role="code_writer", task="work", session_id="first", task_id="root",
                            metadata={"_budget_charged": True})
    dispatched = await adapter.delegate(req)
    assert dispatched.success
    assert not (await adapter.delegate(req)).success
    clear_all_session_budgets()
    second = get_session_budget("second")
    assert second.root_for_delegation(dispatched.probe_id) == "root"
    runner = ModelRunner(model_instance=SimpleNamespace(
        identity=SimpleNamespace(model_id="super", tier="supervisor", role="supervisor_code"),
    ), blackboard=None, session_id="second")
    runner._task_id = "new_turn"
    ok, _, reason = await runner._dispatch_instance_task(
        inst={"instance_id": "stable", "role": "code_writer"}, task="continue", wait_seconds=20,
        resume_from_delegation_id=dispatched.probe_id, msg_kind="resume",
    )
    assert not ok and "预算已耗尽" in reason
    assert second.root_snapshot("new_turn")["consumed"] == 0


async def test_confirmed_unsent_refund_but_enqueue_then_failure_is_still_charged(monkeypatch):
    monkeypatch.setenv("CORTEX_MAX_SESSION_DELEGATIONS", "1")

    class Bus(ModelMessageBus):
        sent = False

        async def send(self, message):
            if self.sent:
                await super().send(message)
            raise RuntimeError("interrupt")

    bus = Bus()
    adapter = setup_adapter(monkeypatch, bus)
    req = DelegationRequest(role="code_writer", task="work", session_id="first", task_id="root")
    assert not (await adapter.delegate(req)).success
    assert get_session_budget("first").root_snapshot("root")["consumed"] == 0
    bus.sent = True
    assert (await adapter.delegate(req)).success
    assert not get_session_budget("second").can_consume("root")[0]


def test_eviction_past_256_sessions_and_persistent_token_cost_budget(tmp_path):
    path = tmp_path / "budget_res.db"
    first = SessionDelegationBudget("s_orig", db_path=path, quota=32, max_tokens=1000, max_cost_usd=0.05)
    assert first.try_consume_delegation("t_orig", count=32)[0]
    assert not first.can_consume("t_orig")[0]
    for i in range(260):
        SessionDelegationBudget(f"s_sim_{i}", db_path=path).can_consume(f"t_{i}")
    reopened = SessionDelegationBudget("s_orig", db_path=path, quota=32)
    assert reopened.snapshot()["total_delegations"] == 32
    assert not reopened.can_consume("t_orig")[0]

    # Token 与成本持久化，跨实例重启仍有效并触发预算阻断
    b1 = SessionDelegationBudget("s_tok", db_path=path, quota=32, max_tokens=500, max_cost_usd=0.10)
    b1.record_usage("t_tok", prompt_tokens=200, completion_tokens=100, cached_tokens=50, cost_usd=0.03)
    b2 = SessionDelegationBudget("s_tok", db_path=path, quota=32, max_tokens=500, max_cost_usd=0.10)
    snap = b2.record_usage("t_tok", prompt_tokens=150, completion_tokens=100, cost_usd=0.02)
    assert snap["total_tokens"] == 550 and snap["cached_tokens"] == 50
    assert abs(snap["cost_usd"] - 0.05) < 1e-9
    ok, reason = b2.can_consume("t_tok")
    assert not ok and "Token 预算已耗尽" in reason

    b_cost = SessionDelegationBudget("s_cost", db_path=path, quota=32, max_tokens=10_000, max_cost_usd=0.04)
    b_cost.record_usage("t_cost", prompt_tokens=100, completion_tokens=50, cost_usd=0.05)
    ok_c, reason_c = SessionDelegationBudget("s_cost", db_path=path, max_cost_usd=0.04).can_consume("t_cost")
    assert not ok_c and "成本预算已耗尽" in reason_c
