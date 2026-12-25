"""审查复现缺陷与安全门禁回归测试（并发槽位、supervisor_ids、空白报告、已发起禁退、私聊门禁与到期）。"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules.database.connection import DatabaseManager, config as db_config
from modules.database.risk_private_repo import (
    RiskPrivateAccessError,
    RiskPrivateRepository,
)
from modules.database.risk_repo import RiskRepository
from modules.thinking.risk import api as risk_api
from modules.thinking.risk.access import PrivateViewGrantStore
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


def _make_repo(tmp_path, monkeypatch, name: str = "reg.db") -> RiskRepository:
    monkeypatch.setattr(db_config, "sqlite_path", str(tmp_path / name))
    mgr = DatabaseManager()
    mgr.initialize()
    return RiskRepository(mgr)


def _roster_two() -> tuple[MemberSpec, ...]:
    return (
        MemberSpec("orch", "orch", "large::orch", "large", "总指挥", "orchestrator", True),
        MemberSpec("sup_1", "sup_1", "supervisor::sup_1", "supervisor", "主管1", "sup1", True),
        MemberSpec("sup_2", "sup_2", "supervisor::sup_2", "supervisor", "主管2", "sup2", True),
    )


@pytest.mark.asyncio
async def test_concurrent_different_run_ids_in_same_session_conflicts(tmp_path, monkeypatch):
    """复现 1：同 session 暂停第一个 run 时提交不同 run_id，第二个不得写库或调模型。"""
    repo = _make_repo(tmp_path, monkeypatch, "conc.db")
    entered = asyncio.Event()
    release = asyncio.Event()
    second_called = False

    class BlockingCaller:
        async def call_commander_open(self, *, spec, **kwargs):
            nonlocal second_called
            if spec.run_id == "rrun_1":
                entered.set()
                await release.wait()
            else:
                second_called = True
            return ModelTurnResult(public_post="ok", next_question="q", tokens_used=50)

        async def call_supervisor_report(self, **kwargs):
            return ModelTurnResult(public_post="报告内容", tokens_used=50)

        async def call_commander_review(self, **kwargs):
            return ModelTurnResult(public_post="评审结论", checks={"c": True}, tokens_used=50)

        async def call_commander_finalize(self, **kwargs):
            return ModelTurnResult(draft_final="完成", tokens_used=50)

    cfg = RiskSettingsModel(round_policy="fixed", rounds=1, max_supervisors=1, max_model_calls=10)
    spec1 = RunSpec("ses_c", "rrun_1", "u1", "risk", 1, cfg, roster=_roster_two())
    spec2 = RunSpec("ses_c", "rrun_2", "u2", "risk", 1, cfg, roster=_roster_two())
    caller = BlockingCaller()

    t1 = asyncio.create_task(run_risk_session(spec=spec1, user_input="t1", caller=caller, repo=repo))
    await entered.wait()
    res2 = await run_risk_session(spec=spec2, user_input="t2", caller=caller, repo=repo)
    assert res2["state"] == "conflict"
    assert res2["stop_reason"] == "session_busy"
    assert second_called is False
    assert repo.get_run("rrun_2") is None

    release.set()
    res1 = await t1
    assert res1["state"] == RunState.COMPLETED.value


@pytest.mark.asyncio
async def test_supervisor_ids_selection_respected(tmp_path, monkeypatch):
    """复现 2：指定 supervisor_ids=['sup_2'] 且上限 1 时，必须选中 sup_2 而非 sup_1。"""
    repo = _make_repo(tmp_path, monkeypatch, "supid.db")
    seen_sups = []

    class RecordingCaller:
        async def call_commander_open(self, **kwargs):
            return ModelTurnResult(public_post="开场", next_question="q", tokens_used=50)

        async def call_supervisor_report(self, *, supervisor, **kwargs):
            seen_sups.append(supervisor.member_id)
            return ModelTurnResult(public_post="有效报告", tokens_used=50)

        async def call_commander_review(self, **kwargs):
            return ModelTurnResult(public_post="评审", checks={"c": True}, tokens_used=50)

        async def call_commander_finalize(self, **kwargs):
            return ModelTurnResult(draft_final="完成", tokens_used=50)

    cfg = RiskSettingsModel(
        round_policy="fixed",
        rounds=1,
        supervisor_ids=["sup_2"],
        max_supervisors=1,
        max_model_calls=10,
    )
    spec = RunSpec("ses_s", "rrun_s", "u1", "risk", 1, cfg, roster=_roster_two())
    res = await run_risk_session(spec=spec, user_input="选定主管", caller=RecordingCaller(), repo=repo)
    assert res["state"] == RunState.COMPLETED.value
    assert seen_sups == ["sup_2"]
    members = {m["member_id"] for m in repo.list_members("rrun_s")}
    assert "sup_2" in members and "sup_1" not in members


@pytest.mark.asyncio
async def test_blank_supervisor_reports_rejected_and_not_counted(tmp_path, monkeypatch):
    """复现 3：所有主管返回空白报告时不得进入评审或计为完成 1 轮。"""
    repo = _make_repo(tmp_path, monkeypatch, "blank.db")
    review_called = False

    class BlankCaller:
        async def call_commander_open(self, **kwargs):
            return ModelTurnResult(public_post="开场", next_question="q", tokens_used=50)

        async def call_supervisor_report(self, **kwargs):
            return ModelTurnResult(public_post="   ", tokens_used=50)

        async def call_commander_review(self, **kwargs):
            nonlocal review_called
            review_called = True
            return ModelTurnResult(public_post="评审", tokens_used=50)

        async def call_commander_finalize(self, **kwargs):
            return ModelTurnResult(draft_final="收尾", tokens_used=50)

    cfg = RiskSettingsModel(
        round_policy="fixed",
        rounds=1,
        max_supervisors=2,
        max_model_calls=20,
        retry_limit=1,
    )
    spec = RunSpec("ses_b", "rrun_b", "u1", "risk", 1, cfg, roster=_roster_two())
    res = await run_risk_session(spec=spec, user_input="空白报告测试", caller=BlankCaller(), repo=repo)
    assert review_called is False
    assert res["state"] == RunState.FAILED.value
    assert res["stop_reason"] == StopReason.ALL_SUPERVISORS_FAILED.value
    assert res["completed_rounds"] == 0


@pytest.mark.asyncio
async def test_dispatched_errors_are_billed_not_refunded(tmp_path, monkeypatch):
    """复现 4：开场 1 次 + 两名主管各发起 1 次后抛错 + 收尾 1 次 → 账本必须记录 4 次而非 2 次。"""
    repo = _make_repo(tmp_path, monkeypatch, "bill.db")

    class ErroringSupCaller:
        def __init__(self):
            self.calls = 0

        async def call_commander_open(self, **kwargs):
            self.calls += 1
            return ModelTurnResult(public_post="开场", next_question="q", tokens_used=100)

        async def call_supervisor_report(self, **kwargs):
            self.calls += 1
            raise RuntimeError("模拟模型超时/异常")

        async def call_commander_review(self, **kwargs):
            self.calls += 1
            return ModelTurnResult(public_post="评审", tokens_used=100)

        async def call_commander_finalize(self, **kwargs):
            self.calls += 1
            return ModelTurnResult(draft_final="收尾", tokens_used=100)

    cfg = RiskSettingsModel(
        round_policy="fixed",
        rounds=1,
        max_supervisors=2,
        max_model_calls=20,
        retry_limit=0,
    )
    caller = ErroringSupCaller()
    spec = RunSpec("ses_e", "rrun_e", "u1", "risk", 1, cfg, roster=_roster_two())
    res = await run_risk_session(spec=spec, user_input="计费测试", caller=caller, repo=repo)
    assert caller.calls == 4
    assert res["usage"]["settled_calls"] == 4
    assert res["usage"]["used_calls"] == 4


def test_budget_dispatched_cannot_be_refunded():
    b = RiskBudgetTracker(max_model_calls=2, max_total_tokens=10000)
    ok, _, rsv = b.reserve(estimated_tokens=500)
    assert ok
    assert b.mark_dispatched(rsv) is True
    assert b.refund(rsv) is False
    assert b.settle(rsv, actual_tokens=None) is True
    assert b.snapshot()["settled_tokens"] == 500


def test_private_isolation_defaults_off_and_window_id_bound(tmp_path, monkeypatch):
    """安全门禁：未开启隔离时默认关闭；开启后绑定 window_id 且删除需独立确认。"""
    repo = _make_repo(tmp_path, monkeypatch, "gate.db")
    priv = RiskPrivateRepository(db_path=tmp_path / "priv" / "risk_private.db")
    grants = PrivateViewGrantStore()
    cfg_store = RiskConfigStore(path=tmp_path / "risk_settings.json")

    monkeypatch.setattr(risk_api, "get_risk_repo", lambda: repo)
    monkeypatch.setattr(risk_api, "get_risk_private_repo", lambda: priv)
    monkeypatch.setattr(risk_api, "get_private_view_grant_store", lambda: grants)
    monkeypatch.setattr(risk_api, "get_risk_config_store", lambda: cfg_store)
    # P6.3 默认开启；同时支持环境变量显式应急关闭与非法值 fail-closed
    monkeypatch.delenv("RISK_PRIVATE_ISOLATION_VERIFIED", raising=False)
    app = FastAPI()
    app.include_router(risk_api.config_router)
    app.include_router(risk_api.risk_view_router)
    client = TestClient(app)

    default_resp = client.get("/config/risk")
    assert default_resp.json()["data"]["capabilities"]["private_isolation_ready"] is True
    assert default_resp.json()["data"]["effective_limits"]["private_enabled"] is True

    monkeypatch.setenv("RISK_PRIVATE_ISOLATION_VERIFIED", "false")
    cfg_resp = client.get("/config/risk")
    assert cfg_resp.json()["data"]["capabilities"]["private_isolation_ready"] is False
    assert cfg_resp.json()["data"]["effective_limits"]["private_enabled"] is False
    repo.create_run(session_id="ses_g", run_id="rrun_g")
    assert client.post("/risk-view/ses_g/rrun_g/grant").status_code == 403

    monkeypatch.setenv("RISK_PRIVATE_ISOLATION_VERIFIED", "invalid_val")
    assert client.post("/risk-view/ses_g/rrun_g/grant").status_code == 403

    # 恢复默认开启（取消环境变量）后校验 window_id 绑定与独立删除授权
    monkeypatch.delenv("RISK_PRIVATE_ISOLATION_VERIFIED", raising=False)
    th = priv.get_or_create_thread(
        session_id="ses_g", run_id="rrun_g", member_a="sup_1", member_b="sup_2", retention_days=0
    )
    # retention_days == 0 建线程时必须仍可读（运行结束才清理）
    assert priv.list_threads_for_user("ses_g", "rrun_g")

    grant = client.post("/risk-view/ses_g/rrun_g/grant", headers={"X-Risk-Window-Id": "win_A"})
    assert grant.status_code == 200
    token = grant.json()["data"]["view_token"]

    # 错误 window_id 被拒
    assert client.get(
        "/risk-view/ses_g/rrun_g/threads",
        headers={"X-Risk-View-Token": token, "X-Risk-Window-Id": "win_B"},
    ).status_code == 404
    # 正确 window_id 可读
    assert client.get(
        "/risk-view/ses_g/rrun_g/threads",
        headers={"X-Risk-View-Token": token, "X-Risk-Window-Id": "win_A"},
    ).status_code == 200
    other = client.post("/risk-view/ses_g/rrun_g/grant", headers={"X-Risk-Window-Id": "win_B"})
    other_headers = {"X-Risk-View-Token": other.json()["data"]["view_token"], "X-Risk-Window-Id": "win_B"}
    headers = {"X-Risk-View-Token": token, "X-Risk-Window-Id": "win_A"}
    path = "/risk-view/ses_g/rrun_g"
    client.post(path + "/revoke", headers={**headers, "X-Risk-Window-Id": "win_B"})
    assert client.get(path + "/threads", headers=headers).status_code == 200
    assert client.post(path + "/revoke", headers=headers).status_code == 200
    assert client.get(path + "/threads", headers=headers).status_code == 404
    assert client.get(path + "/threads", headers=other_headers).status_code == 200
    # 无独立删除确认头被拒
    assert client.delete(f"/risk-view/ses_g/rrun_g/threads/{th['thread_id']}").status_code == 403
    # 有确认头删除成功
    assert client.delete(
        f"/risk-view/ses_g/rrun_g/threads/{th['thread_id']}",
        headers={"X-Risk-Delete-Confirm": "confirmed"},
    ).status_code == 200


def test_private_repo_checks_expiry_on_read_and_write(tmp_path):
    """每次读写校验到期时间，不依赖定期清理。"""
    priv = RiskPrivateRepository(db_path=tmp_path / "priv" / "exp.db")
    th = priv.get_or_create_thread(
        session_id="ses_x", run_id="rrun_x", member_a="sup_1", member_b="sup_2", retention_days=1
    )
    # 手工将 expires_at 改为过去
    past = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)).isoformat()
    conn = priv._connect()
    conn.execute("UPDATE risk_private_threads SET expires_at=? WHERE thread_id=?", (past, th["thread_id"]))
    conn.commit()
    conn.close()

    assert priv.list_threads_for_member("rrun_x", "sup_1") == []
    assert priv.list_threads_for_user("ses_x", "rrun_x") == []
    assert priv.read_thread_for_user(session_id="ses_x", run_id="rrun_x", thread_id=th["thread_id"]) is None
    with pytest.raises(RiskPrivateAccessError):
        priv.post_message(thread_id=th["thread_id"], sender_id="sup_1", body="过期写入")
