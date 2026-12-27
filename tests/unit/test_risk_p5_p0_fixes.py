"""P5.1（P0）回归测试：私聊理由防泄漏、跨模式停止防误伤、重试幂等防重复消息。"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from modules.database.connection import DatabaseManager, config as db_config
from modules.database.risk_private_repo import RiskPrivateRepository
from modules.database.risk_repo import RiskRepository
from modules.database.session_repo import SessionRepository
from modules.thinking.risk.budget import RiskBudgetTracker
from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel, RunSpec
from modules.thinking.risk.model_caller import RealRiskModelCaller
from modules.thinking.risk.private_turn import PrivateTurnCoordinator
from modules.thinking.risk.rounds import ActiveRiskRun, get_active_risk_run_registry
from modules.thinking.stream_thinking_system import StreamThinkingSystem


def _make_repos(tmp_path, monkeypatch):
    db_file = tmp_path / "risk_p5_p0.db"
    monkeypatch.setattr(db_config, "sqlite_path", str(db_file))
    mgr = DatabaseManager()
    mgr.initialize()
    srepo = SessionRepository()
    srepo._db = mgr
    pub = RiskRepository(mgr)
    priv = RiskPrivateRepository(db_path=tmp_path / "private" / "risk_private.db")
    return srepo, pub, priv


@pytest.mark.asyncio
async def test_p0_1_private_dm_reason_never_leaks_on_scope_request_or_decline(tmp_path, monkeypatch):
    """P0-1：模型把私信敏感标记放进 reason（request_scope / decline / autonomous_report）时不得进入公共黑板或事件。"""
    _, pub, priv = _make_repos(tmp_path, monkeypatch)
    pub.create_run(session_id="ses_p01", run_id="rrun_p01")
    sup_a = MemberSpec("sup_a", "sup_a", "supervisor::a", "supervisor", "主管A", "sup_a", True)
    sup_b = MemberSpec("sup_b", "sup_b", "supervisor::b", "supervisor", "主管B", "sup_b", True)
    cfg = RiskSettingsModel(private_enabled=True, wake_supervisor_on_dm=True)
    budget = RiskBudgetTracker(max_model_calls=20, max_total_tokens=100000, reserve_final_calls=1)
    canary = "P5_PRIVATE_BODY_883211"

    coord = PrivateTurnCoordinator(
        session_id="ses_p01",
        run_id="rrun_p01",
        user_goal="排查接口延迟",
        settings=cfg,
        public_repo=pub,
        private_repo=priv,
        budget=budget,
        assignments_by_supervisor={"sup_b": {"assignment_id": "asg_b", "scope_version": 1}},
    )

    # 1. request_scope 分支
    out_scope = await coord.run_exchange(
        round_no=1,
        initiator=sup_a,
        peer=sup_b,
        initial_body=f"私聊线索 {canary}",
        decision_fn=lambda ctx: _val({"decision": "request_scope", "reason": canary}),
    )
    assert out_scope.stop_reason == "scope_requested"
    assert canary not in json.dumps(out_scope.commander_reports, ensure_ascii=False)
    assert canary not in json.dumps(out_scope.decisions, ensure_ascii=False)
    assert out_scope.decisions[0]["reason_code"] == "model_requested_scope"

    # 2. decline 分支
    out_dec = await coord.run_exchange(
        round_no=2,
        initiator=sup_a,
        peer=sup_b,
        initial_body=f"另一条私聊线索 {canary}",
        decision_fn=lambda ctx: _val({"decision": "decline", "reason": canary}),
    )
    assert out_dec.stop_reason == "declined:model_declined"
    assert canary not in out_dec.stop_reason
    assert canary not in json.dumps(out_dec.decisions, ensure_ascii=False)

    # 公共黑板绝不含敏感标记
    board = pub.list_public_posts("rrun_p01")["items"]
    assert canary not in json.dumps(board, ensure_ascii=False)


async def _val(v):
    return v


@pytest.mark.asyncio
async def test_p0_2_stale_risk_stop_does_not_cancel_normal_agent():
    """P0-2：携带旧 Risk run_id 的停止请求在无活跃 Risk 任务（或切到普通 Agent）时必须忽略。"""
    sts = StreamThinkingSystem()
    sid = "ses_p02_switch"
    sts.sessions[sid] = {"running": True, "processing": True, "messages": []}

    cancelled_flag = {"hit": False}

    async def _normal_agent():
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled_flag["hit"] = True
            raise

    task = asyncio.create_task(_normal_agent())
    sts.sessions[sid]["scheduler_task"] = task

    try:
        # 1. 无活跃 Risk 任务，但携带 run_id -> 必须忽略，不得误停普通 Agent
        await sts.stop(sid, run_id="rrun_old_a")
        await asyncio.sleep(0.05)
        assert not task.done()
        assert sts.sessions[sid]["running"] is True
        assert cancelled_flag["hit"] is False

        # 2. 活跃 Risk 任务为 rrun_new_b，携带旧 rrun_old_a -> 必须忽略
        reg = get_active_risk_run_registry()
        active_b = ActiveRiskRun(session_id=sid, run_id="rrun_new_b", generation=2, task=None)
        assert reg.register(active_b)
        try:
            await sts.stop(sid, run_id="rrun_old_a")
            assert not active_b.cancel_event.is_set()
            assert not task.done()

            # 3. 携带匹配的 rrun_new_b -> 正常停止对应 Risk 任务
            await sts.stop(sid, run_id="rrun_new_b")
            assert active_b.cancel_event.is_set()
        finally:
            reg.unregister(sid, "rrun_new_b")

        # 4. 未携带 run_id -> 保留原有通用停止逻辑
        await sts.stop(sid)
        await asyncio.sleep(0.05)
        assert sts.sessions[sid]["running"] is False
        assert cancelled_flag["hit"] is True
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


@pytest.mark.asyncio
async def test_p0_3_retry_with_same_client_request_id_does_not_duplicate_messages(tmp_path, monkeypatch):
    """P0-3：相同 client_request_id 重试（即使 run_id 不同）不得重复写入用户/助手聊天消息。"""
    srepo, risk_repo, _ = _make_repos(tmp_path, monkeypatch)
    sid = "ses_p03_idemp"
    srepo.create_session(sid)

    call_count = {"n": 0}

    class _CountingClient:
        async def chat(self, messages, tools=None, **kwargs):
            call_count["n"] += 1
            return SimpleNamespace(
                message=SimpleNamespace(content=json.dumps({
                    "public_post": "讨论结论",
                    "next_question": "请检查",
                    "checks": {"ok": True},
                    "has_blocking_issues": False,
                    "has_new_evidence": False,
                    "draft_final": "唯一正式回复",
                }, ensure_ascii=False)),
                usage={"total_tokens": 50},
            )

    client = _CountingClient()
    caller = RealRiskModelCaller(client_provider=lambda tier: client)
    cfg = RiskSettingsModel(round_policy="fixed", rounds=1, max_supervisors=1, private_enabled=False, deep_recall="off")
    roster = (
        MemberSpec("orch", "orch", "large::orch", "large", "总指挥", "orchestrator", True),
        MemberSpec("sup_a", "sup_a", "supervisor::a", "supervisor", "主管A", "sup_a", True),
    )

    from tests.unit.test_risk_main_chat_integration import _stub_background_models
    _stub_background_models(monkeypatch)
    sts = StreamThinkingSystem()
    sts._session_repo = srepo
    sts._orchestrator._validate_security = AsyncMock(return_value=(True, ""))
    sts._orchestrator._review_output = AsyncMock(side_effect=lambda raw, *a, **kw: raw)

    spec1 = RunSpec(
        session_id=sid, run_id="rrun_p03_1", user_message_id="", mode="risk",
        config_version=1, settings=cfg, roster=roster, generation=1,
        client_request_id="creq_same_123",
    )
    spec2 = RunSpec(
        session_id=sid, run_id="rrun_p03_2", user_message_id="", mode="risk",
        config_version=1, settings=cfg, roster=roster, generation=2,
        client_request_id="creq_same_123",
    )

    with patch("modules.database.risk_repo.get_risk_repo", return_value=risk_repo), \
         patch("modules.database.session_repo.get_session_repo", return_value=srepo), \
         patch("modules.thinking.frontend_channel.confirm_frontend_delivery", AsyncMock(return_value=True)):
        res1 = await sts.think(sid, "请分析一次", mode="risk", client_request_id="creq_same_123", risk_spec=spec1, risk_caller=caller, risk_repo=risk_repo)
        calls_after_first = call_count["n"]
        msgs_after_first = srepo.get_recent_messages(sid, limit=20)
        user_cnt_1 = sum(1 for m in msgs_after_first if m["role"] == "user")
        asst_cnt_1 = sum(1 for m in msgs_after_first if m["role"] == "assistant")

        events_retry = []

        async def _cap(ev):
            events_retry.append(ev)

        res2 = await sts.think(sid, "请分析一次", callback=_cap, mode="risk", client_request_id="creq_same_123", risk_spec=spec2, risk_caller=caller, risk_repo=risk_repo)

    assert res1 == res2
    assert call_count["n"] == calls_after_first
    msgs_after_second = srepo.get_recent_messages(sid, limit=20)
    assert sum(1 for m in msgs_after_second if m["role"] == "user") == user_cnt_1 == 1
    assert sum(1 for m in msgs_after_second if m["role"] == "assistant") == asst_cnt_1 == 1
    fin_ev = next((e for e in events_retry if e.get("event") == "run.finished"), None)
    assert fin_ev is not None
    assert fin_ev["run_id"] == "rrun_p03_1"
    assert fin_ev["data"]["deduplicated"] is True
