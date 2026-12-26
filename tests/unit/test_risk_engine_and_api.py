"""Risk 核心引擎、预算、权限与 API 路由测试（T02/T03/T10/T13/T15）。"""
import pytest
from fastapi.testclient import TestClient

from modules.database.connection import DatabaseManager, config as db_config
from modules.database.risk_private_repo import RiskPrivateRepository
from modules.database.risk_repo import RiskRepository
from modules.thinking.risk.access import can_delegate, can_review_round
from modules.thinking.risk.api import (
    config_router as risk_config_router,
    risk_view_router,
    stream_risk_router,
)
from modules.thinking.risk.budget import RiskBudgetTracker
from modules.thinking.risk.config_store import RiskConfigStore
from modules.thinking.risk.contracts import (
    MemberSpec,
    RiskSettingsModel,
    RunSpec,
    RunState,
    StopReason,
)
from modules.thinking.risk.engine import ModelTurnResult, run_risk_session


def _make_repo(tmp_path, monkeypatch) -> RiskRepository:
    monkeypatch.setattr(db_config, "sqlite_path", str(tmp_path / "risk_engine.db"))
    mgr = DatabaseManager()
    mgr.initialize()
    return RiskRepository(mgr)


class FakeCaller:
    """模拟模型调用器（不触发真实 LLM API）。"""

    def __init__(
        self,
        *,
        suggest_early_stop: bool = False,
        all_checks_passed: bool = False,
        has_new_evidence: bool = True,
        has_feasible_checks: bool = True,
    ):
        self.suggest_early_stop = suggest_early_stop
        self.all_checks_passed = all_checks_passed
        self.has_new_evidence = has_new_evidence
        self.has_feasible_checks = has_feasible_checks
        self.open_calls = 0
        self.report_calls = 0
        self.review_calls = 0
        self.finalize_calls = 0

    async def call_commander_open(self, **kwargs):
        self.open_calls += 1
        return ModelTurnResult(public_post="第 1 轮目标与验收项", next_question="请评估核心风险", tokens_used=120)

    async def call_supervisor_report(self, *, supervisor, round_no, **kwargs):
        self.report_calls += 1
        return ModelTurnResult(
            public_post=f"{supervisor.display_name} 第 {round_no} 轮报告",
            evidence_refs=[f"ev_{round_no}_{supervisor.member_id}"],
            has_new_evidence=self.has_new_evidence,
            tokens_used=100,
        )

    async def call_commander_review(self, *, round_no, **kwargs):
        self.review_calls += 1
        return ModelTurnResult(
            public_post=f"第 {round_no} 轮评审结论",
            checks={"c1": self.all_checks_passed},
            has_blocking_issues=not self.all_checks_passed,
            has_new_evidence=self.has_new_evidence,
            has_feasible_checks=self.has_feasible_checks,
            suggest_stop=self.suggest_early_stop,
            next_question=f"第 {round_no + 1} 轮复核问题",
            draft_final=f"草稿（截至第 {round_no} 轮）",
            tokens_used=110,
        )

    async def call_commander_finalize(self, *, stop_reason, **kwargs):
        self.finalize_calls += 1
        return ModelTurnResult(draft_final=f"唯一正式答复 ({stop_reason})", public_post="", tokens_used=130)


def _roster(num_sups: int) -> tuple[MemberSpec, ...]:
    members = [
        MemberSpec(
            member_id="orch",
            instance_id="orch",
            owner_id="large::orch",
            tier="large",
            display_name="总指挥",
            role="orchestrator",
            can_delegate_experts=True,
        )
    ]
    for i in range(1, num_sups + 1):
        members.append(
            MemberSpec(
                member_id=f"sup_{i}",
                instance_id=f"sup_{i}",
                owner_id=f"supervisor::sup_{i}",
                tier="supervisor",
                display_name=f"主管{i}",
                role=f"supervisor_{i}",
                can_delegate_experts=True,
            )
        )
    members.append(
        MemberSpec(
            member_id="exp_1",
            instance_id="exp_1",
            owner_id="expert::exp_1",
            tier="expert",
            display_name="专家1",
            role="tester",
            can_delegate_experts=False,
        )
    )
    return tuple(members)


@pytest.mark.asyncio
@pytest.mark.parametrize("rounds,sups", [(1, 1), (4, 1), (12, 3), (20, 3)])
async def test_fixed_rounds_exact_completion_even_if_model_wants_early_stop(tmp_path, monkeypatch, rounds, sups):
    """T02：总指挥第一轮就建议停止时，固定模式仍精确执行配置的轮数且只提交一次正式答复。"""
    repo = _make_repo(tmp_path, monkeypatch)
    min_calls = RiskSettingsModel.estimate_min_calls(rounds, sups)
    cfg = RiskSettingsModel(
        round_policy="fixed",
        rounds=rounds,
        max_supervisors=sups,
        max_model_calls=max(48, min_calls + 2),
        max_total_tokens=200000,
    )
    spec = RunSpec(
        session_id="ses_t02",
        run_id=f"rrun_t02_{rounds}_{sups}",
        user_message_id="umsg_1",
        mode="risk",
        config_version=1,
        settings=cfg,
        roster=_roster(sups),
    )
    caller = FakeCaller(suggest_early_stop=True, all_checks_passed=True)
    events = []

    async def _emit(ev):
        events.append(ev)

    result = await run_risk_session(
        spec=spec,
        user_input="评估数据库迁移方案",
        caller=caller,
        repo=repo,
        emit_event=_emit,
    )
    assert result["state"] == RunState.COMPLETED.value
    assert result["stop_reason"] == StopReason.FIXED_COMPLETED.value
    assert result["completed_rounds"] == rounds
    assert result["attempted_rounds"] == rounds
    assert caller.open_calls == 1
    assert caller.report_calls == rounds * sups
    assert caller.review_calls == rounds
    assert caller.finalize_calls == 1
    assert len([e for e in events if e["event"] == "run.finished"]) == 1


@pytest.mark.asyncio
async def test_adaptive_stops_on_consensus_and_stagnation(tmp_path, monkeypatch):
    """T03：自适应模式在 min_rounds 后达成共识或连续停滞时提前收尾。"""
    repo = _make_repo(tmp_path, monkeypatch)
    cfg = RiskSettingsModel(
        round_policy="adaptive",
        rounds=6,
        min_rounds=2,
        stagnation_rounds=2,
        max_supervisors=2,
        max_model_calls=48,
    )
    spec_ok = RunSpec(
        session_id="ses_t03",
        run_id="rrun_t03_cons",
        user_message_id="u1",
        mode="risk",
        config_version=1,
        settings=cfg,
        roster=_roster(2),
    )
    res_cons = await run_risk_session(
        spec=spec_ok,
        user_input="共识场景",
        caller=FakeCaller(all_checks_passed=True),
        repo=repo,
    )
    assert res_cons["completed_rounds"] == 2
    assert res_cons["stop_reason"] == StopReason.ADAPTIVE_CONSENSUS.value

    spec_stag = RunSpec(
        session_id="ses_t03",
        run_id="rrun_t03_stag",
        user_message_id="u2",
        mode="risk",
        config_version=1,
        settings=cfg,
        roster=_roster(2),
    )
    res_stag = await run_risk_session(
        spec=spec_stag,
        user_input="停滞场景",
        caller=FakeCaller(all_checks_passed=False, has_new_evidence=False, has_feasible_checks=False),
        repo=repo,
    )
    assert res_stag["completed_rounds"] == 2
    assert res_stag["stop_reason"] == StopReason.ADAPTIVE_STAGNATED.value


@pytest.mark.asyncio
async def test_missing_supervisors_fails_explicitly(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path, monkeypatch)
    cfg = RiskSettingsModel(round_policy="fixed", rounds=2, max_supervisors=2, max_model_calls=20)
    only_commander = (_roster(1)[0],)
    spec = RunSpec(
        session_id="ses_nosup",
        run_id="rrun_nosup",
        user_message_id="u1",
        mode="risk",
        config_version=1,
        settings=cfg,
        roster=only_commander,
    )
    res = await run_risk_session(spec=spec, user_input="测试无主管", caller=FakeCaller(), repo=repo)
    assert res["state"] == RunState.FAILED.value
    assert res["stop_reason"] == StopReason.NO_SUPERVISORS.value


def test_budget_reserves_required_calls_and_refunds():
    """T10：可选调用不能挤占必需预留额度；未启动前可幂等退款。"""
    b = RiskBudgetTracker(max_model_calls=3, max_total_tokens=10000, reserve_final_calls=1)
    ok1, _, r1 = b.reserve(category="required", estimated_tokens=1000)
    ok2, _, r2 = b.reserve(category="required", estimated_tokens=1000)
    assert ok1 and ok2
    # 剩 1 次，留给必需收尾 → 可选私聊必须被拒
    ok_opt, reason_opt, _ = b.reserve(category="optional_private", estimated_tokens=500, remaining_required_calls=1)
    assert ok_opt is False and reason_opt == "call_budget_exhausted"
    # 退还 r2 后允许结算 r1
    assert b.refund(r2) is True
    assert b.refund(r2) is False
    assert b.settle(r1, actual_tokens=800) is True
    snap = b.snapshot()
    assert snap["settled_calls"] == 1
    assert snap["settled_tokens"] == 800
    assert snap["remaining_calls"] == 2


def test_hierarchy_forbids_peer_supervisor_delegation():
    """T15：同级主管之间严禁派活，专家无委派权，仅总指挥可评审。"""
    cmd, sup1, sup2, exp1 = _roster(2)
    assert can_delegate(cmd, sup1)[0] is True
    assert can_delegate(sup1, sup2) == (False, "peer_supervisor_delegation_forbidden")
    assert can_delegate(sup1, exp1, allow_expert_delegation=True)[0] is True
    assert can_delegate(sup1, exp1, allow_expert_delegation=False) == (
        False,
        "autonomous_expert_delegation_disabled",
    )
    assert can_delegate(exp1, sup1) == (False, "expert_cannot_delegate")
    assert can_review_round(cmd) is True
    assert can_review_round(sup1) is False


def test_risk_api_config_versioning_and_private_view_auth(tmp_path, monkeypatch):
    """T11 / T13：/config/risk 乐观锁、/risk-view/* 短期凭证与只读保护。"""
    from fastapi import FastAPI
    from modules.thinking.risk import api as risk_api

    repo = _make_repo(tmp_path, monkeypatch)
    priv = RiskPrivateRepository(db_path=tmp_path / "priv" / "risk_private.db")
    cfg_store = RiskConfigStore(path=tmp_path / "risk_settings.json")

    monkeypatch.setattr(risk_api, "get_risk_repo", lambda: repo)
    monkeypatch.setattr(risk_api, "get_risk_private_repo", lambda: priv)
    monkeypatch.setattr(risk_api, "get_risk_config_store", lambda: cfg_store)
    monkeypatch.setenv("RISK_PRIVATE_ISOLATION_VERIFIED", "true")

    app = FastAPI()
    app.include_router(risk_config_router)
    app.include_router(stream_risk_router)
    app.include_router(risk_view_router)
    client = TestClient(app)

    # 配置读写与 409 版本冲突
    g = client.get("/config/risk")
    assert g.status_code == 200
    assert g.json()["data"]["version"] == 0
    bad = client.put("/config/risk", json={"expected_version": 0, "settings": {"rounds": True}})
    assert bad.status_code == 422
    ok = client.put("/config/risk", json={"expected_version": 0, "settings": {"rounds": 5, "max_model_calls": 48}})
    assert ok.status_code == 200
    assert ok.json()["data"]["version"] == 1
    stale = client.put("/config/risk", json={"expected_version": 0, "settings": {"rounds": 3}})
    assert stale.status_code == 409

    # 创建 run 与一条私聊线程
    repo.create_run(session_id="ses_v", run_id="rrun_v")
    th = priv.get_or_create_thread(session_id="ses_v", run_id="rrun_v", member_a="sup_1", member_b="sup_2")
    priv.post_message(thread_id=th["thread_id"], sender_id="sup_1", body="仅授权窗口可见")

    # 缺凭证 401
    assert client.get("/risk-view/ses_v/rrun_v/threads").status_code == 401

    # 签发短期凭证
    grant = client.post("/risk-view/ses_v/rrun_v/grant")
    assert grant.status_code == 200
    assert grant.headers.get("cache-control") == "no-store"
    token = grant.json()["data"]["view_token"]

    # 合法凭证可读
    threads = client.get("/risk-view/ses_v/rrun_v/threads", headers={"X-Risk-View-Token": token})
    assert threads.status_code == 200
    assert threads.headers.get("cache-control") == "no-store"
    assert len(threads.json()["data"]["items"]) == 1

    # 只读凭证不能跨 run 读或执行删除
    assert client.get("/risk-view/ses_v/other_run/threads", headers={"X-Risk-View-Token": token}).status_code == 404
    assert (
        client.delete(
            f"/risk-view/ses_v/rrun_v/threads/{th['thread_id']}",
            headers={"X-Risk-View-Token": token},
        ).status_code
        == 403
    )


@pytest.mark.asyncio
async def test_run_finish_retention_zero_purges_but_permanent_keeps_private_threads(tmp_path, monkeypatch):
    """证伪：run 结束清理钩子仅在 private_retention_days==0 时删私聊，-1（永久）必须完整保留。"""
    import modules.database.risk_private_repo as priv_mod

    repo = _make_repo(tmp_path, monkeypatch)
    priv = RiskPrivateRepository(db_path=tmp_path / "priv" / "risk_private.db")
    monkeypatch.setattr(priv_mod, "get_risk_private_repo", lambda: priv)

    for retention_days, run_id, should_exist in [
        (0, "rrun_ret_0", False),
        (-1, "rrun_ret_perm", True),
    ]:
        th = priv.get_or_create_thread(
            session_id="ses_ret",
            run_id=run_id,
            member_a="sup_1",
            member_b="sup_2",
            retention_days=retention_days,
        )
        priv.post_message(thread_id=th["thread_id"], sender_id="sup_1", body="留存测试")
        cfg = RiskSettingsModel(
            round_policy="fixed",
            rounds=1,
            max_supervisors=1,
            max_model_calls=10,
            private_retention_days=retention_days,
        )
        spec = RunSpec(
            session_id="ses_ret",
            run_id=run_id,
            user_message_id=f"u_{run_id}",
            mode="risk",
            config_version=1,
            settings=cfg,
            roster=_roster(1),
        )
        await run_risk_session(spec=spec, user_input="测试留存", caller=FakeCaller(), repo=repo)
        remaining = priv.list_threads_for_user("ses_ret", run_id)
        assert bool(remaining) is should_exist
