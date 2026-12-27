"""Risk 模式主聊天链路集成测试（WS/SSE 入口、编排器、真实适配器与清理钩子）。

替换底层模型客户端 chat 和后台 generate 调用，保留主聊天、编排器、Risk 引擎、SQLite 存储与权限校验全部真实运行。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.database.connection import DatabaseManager, config as db_config
from modules.database.risk_private_repo import RiskPrivateRepository
from modules.database.risk_repo import RiskRepository
from modules.database.session_repo import SessionRepository
from modules.thinking import api_stream, chat_gateway
from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel, RunSpec
from modules.thinking.risk.model_caller import RealRiskModelCaller
from modules.thinking.risk.rounds import ActiveRiskRun, get_active_risk_run_registry
from modules.thinking.stream_thinking_system import StreamThinkingSystem


def _stub_background_models(monkeypatch):
    """良知与回合结束记忆提炼另走 generate，不应依赖本机供应商配置。"""
    monkeypatch.setattr("infra.model.small_model_client.SmallModelClient.generate", AsyncMock(return_value=""))
    monkeypatch.setattr("infra.model.large_model_client.LargeModelClient.generate", AsyncMock(return_value='{"events":[]}'))


def _make_temp_db(tmp_path, monkeypatch) -> DatabaseManager:
    db_file = tmp_path / "risk_integration.db"
    monkeypatch.setattr(db_config, "sqlite_path", str(db_file))
    mgr = DatabaseManager()
    mgr.initialize()
    monkeypatch.setattr("modules.database.session_repo.get_db_manager", lambda: mgr)
    monkeypatch.setattr("modules.database.session_repo.get_session_repo", SessionRepository)
    return mgr


class _FakeModelClient:
    """仅模拟底层 client.chat，记录调用次数与消息。"""

    def __init__(self, tier: str, log: list):
        self.tier = tier
        self.log = log
        self._sup_count = 0
        self._large_count = 0

    async def chat(self, messages, tools=None, **kwargs):
        self.log.append((self.tier, messages[0].content))
        if self.tier == "supervisor":
            self._sup_count += 1
            payload = {
                "public_post": f"第 {self._sup_count} 轮主管核查报告：证据完整。",
                "evidence_refs": [f"ev_{self._sup_count}"],
                "open_items": [],
                "has_new_evidence": True,
            }
        else:
            self._large_count += 1
            if "开启第" in messages[0].content:
                payload = {
                    "public_post": "开场 framing",
                    "next_question": "请核查两轮核心约束",
                }
            elif "评审第" in messages[0].content:
                payload = {
                    "public_post": f"总指挥评审意见 #{self._large_count}",
                    "next_question": "请继续找反例",
                    "checks": {"goal_covered": False},
                    "has_blocking_issues": False,
                    "has_new_evidence": True,
                    "has_feasible_checks": True,
                    "draft_final": "阶段草稿",
                }
            else:
                payload = {
                    "draft_final": "两轮协作最终正式答复。",
                }
        return SimpleNamespace(
            message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)),
            usage={"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        )


@pytest.mark.asyncio
async def test_main_chat_two_rounds_one_supervisor_links_real_message_id(tmp_path, monkeypatch):
    mgr = _make_temp_db(tmp_path, monkeypatch)
    srepo = SessionRepository()
    srepo._db = mgr
    rrepo = RiskRepository(mgr)
    session_id = "ses_risk_int_1"
    srepo.create_session(session_id)

    call_log = []
    large_client = _FakeModelClient("large", call_log)
    sup_client = _FakeModelClient("supervisor", call_log)
    caller = RealRiskModelCaller(
        client_provider=lambda tier: large_client if tier == "large" else sup_client
    )

    spec = RunSpec(
        session_id=session_id,
        run_id="rrun_int_2r",
        user_message_id="umsg_placeholder",
        mode="risk",
        config_version=1,
        settings=RiskSettingsModel(
            round_policy="fixed",
            rounds=2,
            max_supervisors=1,
            max_model_calls=12,
            private_enabled=False,
        ),
        roster=(
            MemberSpec("orchestrator", "orchestrator", "large::orchestrator", "large", "总指挥", "orchestrator", True),
            MemberSpec("sup_code", "sup_code", "supervisor::sup_code", "supervisor", "代码主管", "code_supervisor", True),
        ),
        generation=1,
        client_request_id="creq_int_2r",
    )

    _stub_background_models(monkeypatch)
    system = StreamThinkingSystem()
    system._session_repo = srepo
    # 屏蔽真实前端 WS/安全/引导依赖
    monkeypatch.setattr(
        system._orchestrator,
        "_validate_security",
        AsyncMock(return_value=(True, "")),
    )
    monkeypatch.setattr(
        system._orchestrator,
        "_review_output",
        AsyncMock(side_effect=lambda text, *a, **kw: text),
    )
    monkeypatch.setattr(
        "modules.thinking.frontend_channel.confirm_frontend_delivery",
        AsyncMock(return_value=True),
    )

    emitted_events = []

    async def _cb(ev):
        emitted_events.append(ev)

    final_text = await system.think(
        session_id,
        "请做两轮风险复盘",
        callback=_cb,
        mode="risk",
        risk_spec=spec,
        risk_caller=caller,
        risk_repo=rrepo,
    )

    assert "两轮协作最终正式答复" in final_text
    snapshot = srepo.get_context_snapshot(session_id)
    assert snapshot["capture_mode"] == "risk" and not snapshot["tool_names"]
    assert "两轮风险复盘" in snapshot["last_sent_messages"][-1]["content"]
    # 1 open + 2 sup reports + 2 reviews + 1 finalize = 6 calls
    assert len(call_log) == 6
    assert sum(1 for tier, _ in call_log if tier == "supervisor") == 2
    assert sum(1 for tier, _ in call_log if tier == "large") == 4

    # 验证主聊天真实消息 ID 与 run 记录严格一致
    msgs = srepo.get_messages(session_id, limit=10)
    assistant_msgs = [m for m in msgs if m["role"] == "assistant"]
    assert len(assistant_msgs) == 1
    real_msg_id = assistant_msgs[0]["id"]
    assert real_msg_id

    run_rec = rrepo.get_run("rrun_int_2r")
    assert run_rec is not None
    assert run_rec["state"] == "completed"
    assert run_rec["completed_rounds"] == 2
    assert run_rec["final_message_id"] == real_msg_id

    finished_events = [e for e in emitted_events if e.get("type") == "risk" and e.get("event") == "run.finished"]
    assert len(finished_events) == 1
    assert finished_events[0]["data"]["final_message_id"] == real_msg_id

    # 结束后活跃槽位必须已释放
    assert get_active_risk_run_registry().get(session_id) is None


@pytest.mark.asyncio
async def test_stale_stop_run_id_does_not_cancel_new_run():
    reg = get_active_risk_run_registry()
    session_id = "ses_stale_stop"
    new_run = ActiveRiskRun(session_id=session_id, run_id="rrun_new", generation=2)
    assert reg.register(new_run) is True
    try:
        system = StreamThinkingSystem()
        await system.stop(session_id, run_id="rrun_old")
        assert not new_run.cancel_event.is_set()
        await system.stop(session_id, run_id="rrun_new")
        assert new_run.cancel_event.is_set()
    finally:
        reg.unregister(session_id, "rrun_new")


@pytest.mark.asyncio
async def test_gateway_freezes_risk_mode_for_ws_and_sse(monkeypatch):
    monkeypatch.setenv("CORTEX_MODE", "risk")
    ws_mock = AsyncMock()
    sse_mock = AsyncMock(return_value="ok")
    monkeypatch.setattr(api_stream, "_ws_auth_ok", lambda ws: True)
    monkeypatch.setattr(api_stream, "websocket_chat", ws_mock)
    monkeypatch.setattr(api_stream, "sse_session_get", sse_mock)

    fake_ws = MagicMock()
    await chat_gateway.websocket_chat(fake_ws, "ses_gw_ws")
    ws_mock.assert_awaited_once_with(fake_ws, "ses_gw_ws", mode="risk")

    res = await chat_gateway.sse_session_get("ses_gw_sse", question="测试")
    assert res == "ok"
    sse_mock.assert_awaited_once()
    assert sse_mock.call_args.kwargs.get("mode") == "risk"


@pytest.mark.asyncio
async def test_cleanup_hooks_delete_risk_runs_private_data_and_grants(tmp_path, monkeypatch):
    mgr = _make_temp_db(tmp_path, monkeypatch)
    rrepo = RiskRepository(mgr)
    prepo = RiskPrivateRepository(db_path=tmp_path / "private" / "risk_private.db")
    monkeypatch.setattr("modules.database.risk_repo.get_risk_repo", lambda: rrepo)
    monkeypatch.setattr("modules.database.risk_private_repo.get_risk_private_repo", lambda: prepo)
    srepo = SessionRepository()
    srepo._db = mgr
    monkeypatch.setattr("modules.thinking.chat_gateway._get_chat_session_repo", lambda: srepo)
    monkeypatch.setattr("modules.thinking.chat_gateway._clear_session_events", lambda sid: None)
    monkeypatch.setattr("modules.thinking.chat_gateway._clear_session_projections", lambda sid: None)
    monkeypatch.setattr(api_stream, "close_session", AsyncMock(return_value={"success": True}))

    from modules.thinking.risk.access import get_private_view_grant_store
    grants = get_private_view_grant_store()

    for idx, fn in enumerate(("close", "batch", "clear"), start=1):
        sid = f"ses_clean_{idx}"
        rrepo.create_run(session_id=sid, run_id=f"rrun_clean_{idx}")
        prepo.get_or_create_thread(session_id=sid, run_id=f"rrun_clean_{idx}", member_a="sup_a", member_b="sup_b")
        g = grants.issue(session_id=sid, run_id=f"rrun_clean_{idx}", window_id=f"win_{idx}")
        assert g["view_token"]

        if fn == "close":
            await chat_gateway.close_session(sid)
        elif fn == "batch":
            await chat_gateway.batch_delete_sessions({"session_ids": [sid]})
        else:
            await chat_gateway.clear_session_messages(sid)

        assert rrepo.get_run(f"rrun_clean_{idx}") is None
        assert prepo.list_threads_for_user(sid, f"rrun_clean_{idx}") == []
        ok = grants.verify(g["view_token"], session_id=sid, run_id=f"rrun_clean_{idx}", window_id=f"win_{idx}")
        assert ok is False


@pytest.mark.asyncio
async def test_risk_start_error_does_not_fallback_to_agent(tmp_path, monkeypatch):
    mgr = _make_temp_db(tmp_path, monkeypatch)
    srepo = SessionRepository()
    srepo._db = mgr
    session_id = "ses_no_fallback"
    srepo.create_session(session_id)

    _stub_background_models(monkeypatch)
    system = StreamThinkingSystem()
    system._session_repo = srepo
    agent_exec = AsyncMock()
    monkeypatch.setattr(system._orchestrator, "_execute_multi_model_thinking", agent_exec)
    monkeypatch.setattr(
        "modules.thinking.frontend_channel.confirm_frontend_delivery",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "modules.thinking.risk.model_caller.build_risk_run_spec",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("config broken")),
    )

    events = []
    async def _cb(ev):
        events.append(ev)

    out = await system.think(session_id, "测试失败不回退", callback=_cb, mode="risk")
    assert out == ""
    agent_exec.assert_not_awaited()
    assert any(e.get("event") == "risk_start_failed" for e in events)


def test_gateway_risk_ws_sse_replay_and_stale_stop(tmp_path, monkeypatch):
    """在进程内走真实 ASGI 网关、两轮编排和 SQLite，模拟模型与外部依赖。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from modules.database import session_events
    from modules.thinking.risk import model_caller

    mgr = _make_temp_db(tmp_path, monkeypatch)
    repo, sessions = RiskRepository(mgr), SessionRepository()
    sessions._db = mgr
    monkeypatch.setattr(session_events, "get_db_manager", lambda: mgr)
    events = session_events.SessionEventRepository()
    monkeypatch.setattr(session_events, "get_session_event_repo", lambda: events)
    monkeypatch.setattr("modules.database.risk_repo.get_risk_repo", lambda: repo)
    monkeypatch.setattr("modules.thinking.risk.engine.get_risk_repo", lambda: repo)
    monkeypatch.setattr("modules.database.session_repo.get_session_repo", lambda: sessions)
    monkeypatch.setattr("modules.thinking.projections.push_current", lambda sid: None)
    monkeypatch.setattr("modules.thinking.pending_requests.broadcast", lambda sid: None)
    monkeypatch.setattr("modules.thinking.frontend_channel.confirm_frontend_delivery", AsyncMock(return_value=True))
    monkeypatch.setattr("modules.thinking.risk.recall.RiskMemoryRecaller._get_retriever",
                        lambda _: SimpleNamespace(retrieve=AsyncMock(return_value=[])))
    _stub_background_models(monkeypatch)
    system = StreamThinkingSystem()
    system._session_repo = sessions
    system._orchestrator._validate_security = AsyncMock(return_value=(True, ""))
    system._orchestrator._review_output = AsyncMock(side_effect=lambda text, *a, **kw: text)
    monkeypatch.setattr(api_stream, "get_thinking_system", lambda: system)
    monkeypatch.setattr(api_stream, "_ws_auth_ok", lambda ws: True)
    monkeypatch.setattr(api_stream, "connection_manager", api_stream.ConnectionManager())
    monkeypatch.setattr(api_stream, "_event_buffers", {})
    monkeypatch.setattr(api_stream, "_cleanup_session_on_disconnect", MagicMock())
    monkeypatch.setenv("CORTEX_MODE", "risk")
    cfg = RiskSettingsModel(round_policy="fixed", rounds=2, private_enabled=False)
    roster = (
        MemberSpec("cmd", "cmd", "large::cmd", "large", "总指挥"),
        MemberSpec("sup", "sup", "supervisor::sup", "supervisor", "主管"),
    )
    monkeypatch.setattr(model_caller, "get_risk_config_store", lambda: SimpleNamespace(get=lambda: (1, cfg)))
    monkeypatch.setattr(model_caller, "build_roster_from_settings", lambda: roster)
    calls = []
    clients = {tier: _FakeModelClient(tier, calls) for tier in ("large", "supervisor")}
    monkeypatch.setattr(RealRiskModelCaller, "_get_client", lambda _, tier: clients[tier])
    app = FastAPI()
    app.include_router(chat_gateway.router)
    sid = "ses_asgi_risk"
    url = "/stream/sse/" + sid
    with TestClient(app) as client:
        response = client.get(url, params={"question": "两轮讨论", "client_request_id": "req_asgi"})
        assert response.status_code == 200
        frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        first = next(f for f in frames if f.get("event") == "run.started")
        final = next(f for f in frames if f.get("event") == "run.finished")
        assert final["data"]["completed_rounds"] == 2
        assert repo.get_run_by_client_request(sid, "req_asgi")["run_id"] == final["run_id"]
        assert len(calls) == 6
        replay = client.get(url, headers={"Last-Event-ID": str(first["_seq"])})
        missed = [json.loads(line[6:]) for line in replay.text.splitlines() if line.startswith("data: ")]
        assert all(event["_seq"] > first["_seq"] for event in missed)
        assert any(f.get("event_id") == final["event_id"] and f.get("run_id") == final["run_id"] for f in missed)
        with client.websocket_connect("/stream/ws/" + sid) as ws:
            assert ws.receive_json()["event"] == "session_ready"
            ws.send_json({"type": "stop", "run_id": "old_run"})
            assert ws.receive_json()["event"] == "stop_ignored"
            ws.send_json({"type": "input", "content": "两轮讨论", "client_request_id": "req_asgi"})
            assert ws.receive_json()["event"] == "received"
            retry = ws.receive_json()
            assert retry["data"]["deduplicated"] and retry["run_id"] == final["run_id"]
            assert len(calls) == 6
