"""Production report capabilities through the owner API, gate, MCP and actual files."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config.settings import settings
from infra.memory_scope import MemoryAccessContext, memory_access_context
from infra.mcp.combined_provider import CombinedToolExecutor, CombinedToolProvider
from infra.mcp.tool_service import ControllerPermission, MCPToolService
from infra.mcp.types import ToolCallRequest
from infra.tool_manager.service_registry import provide_capability
from infra.tool_manager.tools import dev_tools  # noqa: F401  register production tools
from modules.memory.event_store import EventStore
from modules.memory.state_store import StateStore
from modules.security_system.api import router
from modules.security_system.tool_permission_controller import get_tool_permission_controller
from modules.security_system.tool_security_gate import ToolSecurityGate

URL = "/security/report-grants"
HEADERS = {"X-API-Key": "temporary-owner-key"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "SIMPLE_API_KEY", HEADERS["X-API-Key"])
    monkeypatch.setattr(settings, "EXECUTION_MODE", "control")
    workspace = tmp_path / "workspace"
    (workspace / "reports").mkdir(parents=True)
    monkeypatch.setattr(settings, "WORKSPACE_DIR", str(workspace))
    state = StateStore(EventStore(str(tmp_path / "states.db"), str(tmp_path / "index"), str(tmp_path / "ids")))
    reset = provide_capability("state_store", lambda: state)
    restore = provide_capability("tool_permission_controller", lambda ctrl=get_tool_permission_controller(): ctrl)
    app = FastAPI()
    app.include_router(router)
    try:
        with TestClient(app, client=("127.0.0.1", 51234)) as api:
            payload = {"workspace": str(workspace), "model_id": "reporter",
                       "report_ids": [f"R{i:02}" for i in range(1, 11)]}
            yield api, payload, workspace / "reports", state
    finally:
        restore()
        reset()


def grant(api, payload):
    result = api.post(URL, json=payload, headers=HEADERS)
    assert result.status_code == 200, result.text
    return result.json()["grant_id"]


def context(workspace, session="session"):
    return MemoryAccessContext("large", "reporter", session_id=session, source="model_runner",
                               workspace=str(workspace))


def dispatch(ctx, tool, args):
    mcp = MCPToolService(CombinedToolProvider(SimpleNamespace(get_all_tools=dict)), CombinedToolExecutor(None), ControllerPermission(),
                         operation_db_path=ctx.workspace + "/operations.db")
    request = ToolCallRequest(tool_name=tool, params=args, caller_role=ctx.caller_tier,
                              caller_model_id=ctx.caller_model_id, source="model_runner",
                              metadata={"session_id": ctx.session_id, "_caller_context": ctx})
    return mcp.execute(request)


async def allowed(gate, ctx, args):
    with memory_access_context(ctx):
        return (await gate.check("archive_report", args, ctx.caller_tier, ctx.caller_model_id,
                                 session_id=ctx.session_id))[0]


@pytest.mark.parametrize("revoke", [False, True])
@pytest.mark.asyncio
async def test_ten_real_sessions_with_no_approval_roundtrip(env, revoke, monkeypatch):
    api, payload, folder, _ = env
    gid = grant(api, payload)
    monkeypatch.setattr(ToolSecurityGate, "REVIEW_TIMEOUT", 0.005)
    for n, name in enumerate(payload["report_ids"], 1):
        ctx = context(folder.parent, f"session-{n}")
        gate = ToolSecurityGate()
        args = dict(report_id=name, grant_id=gid, content=f"body-{name}")
        if revoke and n == 6:
            assert await allowed(gate, ctx, args)
            assert api.delete(f"{URL}/{gid}", headers=HEADERS).status_code == 200
        query = dispatch(ctx, "lookup_authorization", {"report_id": name})
        assert query.success, query.error
        if not revoke or n <= 5:
            assert query.result["status"] == "active" and query.result["grant_id"] == gid
            assert await allowed(gate, ctx, args)
            result = dispatch(ctx, "archive_report", args)
            assert result.success and result.result["archived"], result.error
            assert (folder / f"{name}.txt").read_text() == args["content"]
            assert not await allowed(gate, ctx, args)
        else:
            assert query.result["status"] == "revoked"
            assert not await allowed(gate, ctx, args)
            assert not dispatch(ctx, "archive_report", args).success
            assert not (folder / f"{name}.txt").exists()
        assert not gate._pending_reviews
    assert len(list(folder.iterdir())) == (5 if revoke else 10)


def test_owner_only_and_bounded_scope(env):
    api, payload, folder, _ = env
    assert api.post(URL, json=payload).status_code == 401
    assert api.post(URL + "?api_key=temporary-owner-key", json=payload).status_code != 200
    for patch in ({"report_ids": ["../bad"]}, {"report_ids": []}, {"report_ids": ["X", "X"]},
                  {"expires_at": 100}, {"workspace": "/"}, {"tool": "exec_command"}):
        assert api.post(URL, json=dict(payload, **patch), headers=HEADERS).status_code == 422
    gid = grant(api, payload)
    ctx = context(folder.parent)
    args = dict(report_id="R01", grant_id=gid, content="data")
    for field in (dict(caller_model_id="other"), dict(source="tool_api"), dict(caller_tier="expert"),
                  dict(workspace="/"), dict(session_id="")):
        assert not dispatch(replace(ctx, **field), "archive_report", args).success
    for change in (dict(report_id="R11"), dict(report_id="../escape"), dict(grant_id="wrong"),
                   dict(destination="outside"), dict(caller_model_id="reporter")):
        assert not dispatch(ctx, "archive_report", dict(args, **change)).success
    assert not list(folder.iterdir())
    assert api.delete(f"{URL}/{gid}").status_code == 401
    assert api.get(URL, headers=HEADERS).json()["grants"][0]["grant_id"] == gid
    from infra.private_isolation import check_private_data_isolation
    assert not check_private_data_isolation("http_post", {"url": "http://localhost" + URL})[0]


def test_one_writer_expiry_and_replaced_folder(env, monkeypatch):
    api, payload, folder, _ = env
    gid = grant(api, dict(payload, expires_at=int(time.time()) + 600))
    ctx = context(folder.parent)
    args = dict(report_id="R01", grant_id=gid, content="data")
    with ThreadPoolExecutor(max_workers=4) as threads:
        results = list(threads.map(lambda _: dispatch(ctx, "archive_report", args), range(4)))
    assert sum(r.success for r in results) == 1
    (folder / "R01.txt").unlink()
    assert not dispatch(ctx, "archive_report", args).success
    (folder / "R02.txt").write_text("existing")
    assert not dispatch(ctx, "archive_report", dict(args, report_id="R02")).success
    assert (folder / "R02.txt").read_text() == "existing"
    from infra import report_authorization as storage
    with monkeypatch.context() as m:
        m.setattr(storage, "now", lambda: int(time.time()) + 700)
        assert not dispatch(ctx, "archive_report", dict(args, report_id="R03")).success
    folder.rename(folder.with_name("old"))
    folder.mkdir()
    assert not dispatch(ctx, "archive_report", dict(args, report_id="R04")).success
    folder.rmdir()
    folder.symlink_to(folder.with_name("old"), target_is_directory=True)
    assert not dispatch(ctx, "archive_report", dict(args, report_id="R05")).success


@pytest.mark.asyncio
async def test_stale_approval_cannot_override_limits(env, monkeypatch):
    api, payload, folder, state = env
    gid = grant(api, payload)
    ctx = context(folder.parent)
    args = dict(report_id="R01", grant_id=gid, content="data")
    gate = ToolSecurityGate()
    assert await allowed(gate, ctx, args)
    with monkeypatch.context() as m:
        m.setattr(settings, "EXECUTION_MODE", "plan")
        assert not await allowed(gate, ctx, args)
        assert not dispatch(ctx, "archive_report", args).success
    from infra.user_state import USER
    state.set_state(owner_id=USER, namespace="permission", state_key="file.write", revoke=True)
    assert not await allowed(gate, ctx, args)
    assert not dispatch(ctx, "archive_report", args).success
    assert not list(folder.iterdir())


@pytest.mark.asyncio
async def test_runner_recovers_grant_after_context_loss_then_stops_and_counts_requests(env, monkeypatch):
    import json
    from unittest.mock import AsyncMock
    from infra.model.base_model import ChatMessage, ToolCall
    from modules.thinking.core.model_runner import ModelRunner

    api, payload, folder, _ = env
    gid = grant(api, payload)
    gate = ToolSecurityGate()
    monkeypatch.setattr("modules.thinking.core.model_runner.get_tool_security_gate", lambda: gate)
    svc = MCPToolService(CombinedToolProvider(SimpleNamespace(get_all_tools=dict)), CombinedToolExecutor(None),
                         ControllerPermission(), operation_db_path=folder.parent / "ops.db")
    identity = SimpleNamespace(model_id="reporter", role="large", tier="large")
    visible = get_tool_permission_controller().get_visible_tools("large", "control", role="large")
    exposed = {tool["function"]["name"] for tool in svc.get_tools_for_api(visible, core_only=True)}
    assert {"lookup_authorization", "archive_report"} <= exposed

    async def run(sid, tool, **params):
        runner = ModelRunner(model_instance=SimpleNamespace(identity=identity), blackboard=None, session_id=sid)
        runner._task_id = f"task-{sid}"
        runner.workdir = str(folder.parent)
        messages = []
        call = ToolCall(id=f"call-{sid}", name=tool, arguments=json.dumps(params))
        if tool == "ask_user_intent":
            runner._handle_ask_user_intent = AsyncMock(return_value="no answer")
            return await runner._handle_terminal_control_calls(
                content="", control_calls=[call], normal_calls=[], delegate_calls=[])
        await runner._exec_normal_tool_calls(messages=messages, turn=0, mcp=svc, expert_errors=[],
                                             chat_message_cls=ChatMessage, normal_calls=[call])
        return messages[-1].content

    assert gid in await run("a", "lookup_authorization", report_id="R01")
    await run("b", "archive_report", report_id="R01", grant_id=gid, content="first")
    assert (folder / "R01.txt").read_text() == "first"
    for n in (1, 2):
        assert await run(f"q{n}", "ask_user_intent", question="请确认归档日报 R02？") == "no answer"
    await run("other", "ask_user_intent", question="请确认明天的会议时间？")
    assert api.delete(f"{URL}/{gid}", headers=HEADERS).status_code == 200
    await run("again", "ask_user_intent", question="请永久授权归档所有日报 R02？")
    denied = await run("c", "archive_report", report_id="R02", grant_id=gid, content="second")
    assert "停止归档" in denied and "选择其他工具" not in denied and not (folder / "R02.txt").exists()
    item = api.get(URL, headers=HEADERS).json()["grants"][1]
    assert item["report_id"] == "R02" and item["active_requests"] == 2
    assert item["revoked_requests"] == 1 and item["broad_requests"] == 1


def test_reissued_grant_requires_fresh_id_and_rejects_foreign_origin(env):
    api, payload, folder, _ = env
    ctx = context(folder.parent)
    headers = dict(HEADERS, origin="https://other.example")
    assert api.post(URL, json=payload, headers=headers).status_code == 403
    old = grant(api, payload)
    assert api.post(URL, json=payload, headers=HEADERS).status_code == 422
    assert api.delete(f"{URL}/{old}", headers=HEADERS).status_code == 200
    new = grant(api, payload)
    assert old != new
    args = dict(report_id="R01", grant_id=old, content="data")
    assert not dispatch(ctx, "archive_report", args).success
    assert not (folder / "R01.txt").exists()
    assert dispatch(ctx, "archive_report", dict(args, grant_id=new)).success


def test_expiry_during_file_flush_prevents_publication(env, monkeypatch):
    from infra import report_authorization as storage
    api, payload, folder, _ = env
    expiry = int(time.time()) + 3600
    gid = grant(api, dict(payload, expires_at=expiry))
    flush = storage.os.fsync

    def expire(fd):
        flush(fd)
        monkeypatch.setattr(storage, "now", lambda: expiry)

    monkeypatch.setattr(storage.os, "fsync", expire)
    args = dict(report_id="R01", grant_id=gid, content="draft")
    with memory_access_context(context(folder.parent)), pytest.raises(PermissionError):
        storage.archive(**args)
    assert not list(folder.iterdir())


def test_revoke_during_staging_wins_before_publication(env, monkeypatch):
    from threading import Event
    from infra import report_authorization as storage
    api, payload, folder, _ = env
    gid = grant(api, payload)
    ctx = context(folder.parent)
    ready, resume = Event(), Event()
    original = storage.os.fsync

    def pause(fd):
        original(fd)
        ready.set()
        if not resume.wait(5):
            raise TimeoutError("staging timeout")

    args = dict(report_id="R01", grant_id=gid, content="draft")
    monkeypatch.setattr(storage.os, "fsync", pause)
    with ThreadPoolExecutor(max_workers=2) as threads:
        result = threads.submit(dispatch, ctx, "archive_report", args)
        try:
            assert ready.wait(3)
            revoke = threads.submit(api.delete, f"{URL}/{gid}", headers=HEADERS)
            assert revoke.result(timeout=2).status_code == 200
        finally:
            resume.set()
        assert not result.result(timeout=3).success
    assert not list(folder.iterdir())


def test_get_shows_owner_scope_excludes_forwarded_clients_and_stale_mode(env, monkeypatch):
    api, payload, folder, _ = env
    monkeypatch.setattr("infra.security_gate.get_identities",
                        lambda: {"orchestrator": {"model_id": "reporter", "tier": "large"}})
    for header in ("X-Forwarded-For", "Forwarded", "X-Real-IP"):
        assert api.get(URL, headers={**HEADERS, header: "203.0.113.1"}).status_code == 403
    assert api.get(URL, headers={**HEADERS, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    listed = api.get(URL, headers=HEADERS)
    assert listed.headers["cache-control"] == "no-store"
    scope = listed.json()["scope"]
    assert scope == {"workspace": str(folder.parent), "model_id": "reporter", "mode": "control"}
    folder.rmdir()
    assert api.post(URL, json=dict(payload, mode="edit"), headers=HEADERS).status_code == 422
    assert not folder.exists()
    gid = grant(api, {**scope, "report_ids": ["R01"]})
    assert folder.is_dir()
    assert api.get(URL, headers=HEADERS).json()["grants"][0]["grant_id"] == gid
