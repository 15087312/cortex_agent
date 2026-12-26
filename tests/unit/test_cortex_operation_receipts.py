"""以真实的工具服务、Runner 和独立连接检查外部副作用边界。"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from infra.mcp.combined_provider import CombinedToolExecutor
from infra.mcp.operation_store import Observation, OperationStore, operation_identity
from infra.mcp.tool_service import ControllerPermission, MCPToolService
from infra.mcp.types import ToolCallRequest, ToolCallResult, ToolSpec
from infra.model.base_model import ChatMessage
from modules.thinking.core.model_runner import ModelRunner


class Provider:
    def get_tool(self, name):
        return ToolSpec(name=name, category="mutation", server_name="test")


def request(step="step1", **meta):
    return ToolCallRequest(
        tool_name="deliver", params={"body": "PRIVATE_PARAMETER"},
        caller_role="supervisor", caller_model_id="model",
        metadata={"step_id": step, "root_task_id": "root", "session_id": "s1", **meta},
    )


def service(*, reconciler=None, permission=None):
    executor = Mock()
    executor.execute.return_value = ToolCallResult(True, result="PRIVATE_RESPONSE", metadata={"ack_ref": "ack1"})
    permission = permission or Mock(check=Mock(return_value={
        "allowed": True, "source_event_ids": ["ev1"], "policy_version": "r4",
    }))
    return MCPToolService(Provider(), executor, permission=permission, reconciler=reconciler)


def test_restart_new_session_and_revoked_permission_only_receive_ack():
    first = service()
    original = first.execute(request())
    assert original.success
    op = original.metadata["operation_id"]
    second = service()
    second.permission.check.return_value = {"allowed": False}
    replayed = second.execute(request(session_id="s2"))
    assert replayed.metadata["idempotent_replay"]
    assert replayed.result == {"operation_id": op, "ack_ref": "ack1", "operation_status": "accepted"}
    second.executor.execute.assert_not_called()
    second.permission.check.assert_not_called()
    row = OperationStore().get(op)
    assert row.attempts == 1 and row.checked_at and row.policy_version == "r4"
    assert json.loads(row.source_event_ids) == ["ev1"]
    with OperationStore().connect() as conn:
        assert "PRIVATE" not in " ".join(conn.iterdump())
    # 成功操作之后，显式不同步骤可以有意提交相同内容。
    assert second.execute(request(step="another")).metadata["operation_status"] == "denied"


@pytest.mark.parametrize("change", [
    {"caller_model_id": "stranger"}, {"caller_role": "large"}, {"tool_name": "other"}, {"params": {"body": "new"}},
    {"metadata": {"operation_id": "op-1", "root_task_id": "new"}},
])
def test_operation_id_binds_caller_action_and_root(change):
    svc = service()
    req = request(operation_id="op-1")
    assert svc.execute(req).success
    blocked = svc.execute(replace(req, **change))
    assert not blocked.success and blocked.metadata["operation_status"] == "blocked"
    assert svc.executor.execute.call_count == 1


def test_timeout_alias_and_reconciliation_via_trusted_port(take_over):
    svc = service()
    svc.executor.execute.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        svc.execute(request())
    alias = request("new_generated_id", outcome="not_accepted", permission={"allowed": True})
    waiting = service().execute(alias)
    assert waiting.metadata["operation_status"] == "unknown"
    op = waiting.metadata["operation_id"]
    reconciler = Mock(return_value=Observation("accepted", "remote_ack"))
    take_over("tool_operation_reconciler", lambda: reconciler)
    restarted = service()
    assert restarted.check_receipt(alias).result["ack_ref"] == "remote_ack"
    assert restarted.execute(alias).metadata["operation_id"] == op
    assert restarted.execute(request()).metadata["idempotent_replay"]
    assert reconciler.call_count == 1
    restarted.executor.execute.assert_not_called()


def test_recheck_controller_precedes_every_attempt_and_revocation_blocks_retry(take_over):
    ctrl = Mock(policy_version="current")
    ctrl.check_execution_permission.side_effect = [(True, ""), (False, "revoked"), (True, "")]
    take_over("tool_permission_controller", lambda: ctrl)
    first = service(permission=ControllerPermission())
    first.executor.execute.return_value = ToolCallResult(False, error="timeout")
    assert first.execute(request()).metadata["operation_status"] == "unknown"
    second = service(reconciler=lambda *_: Observation("not_accepted"), permission=ControllerPermission())
    assert second.check_receipt(request()) is None
    assert second.execute(request()).metadata["operation_status"] == "denied"
    second.executor.execute.assert_not_called()
    accepted = second.execute(request())
    assert accepted.success and second.operations.get(accepted.metadata["operation_id"]).attempts == 2
    assert ctrl.check_execution_permission.call_count == 3


def test_only_one_live_sender_and_optimistic_claim():
    svc = service()
    started, finish = threading.Event(), threading.Event()

    def delay(req):
        started.set()
        assert finish.wait(5)
        return ToolCallResult(True)

    svc.executor.execute.side_effect = delay
    other = service(reconciler=Mock(return_value=Observation("not_accepted")))
    with ThreadPoolExecutor(max_workers=4) as pool:
        sent = pool.submit(svc.execute, request())
        assert started.wait(5)
        try:
            copies = list(pool.map(other.execute, [request()] * 6))
            assert all(r.metadata["operation_status"] == "unknown" for r in copies)
            other.executor.execute.assert_not_called()
            other.reconciler.assert_not_called()
        finally:
            finish.set()
        assert sent.result().success


def test_ledger_failure_is_not_a_send_and_bad_reconciliation_is_not_an_authorization(monkeypatch):
    svc = service()
    monkeypatch.setattr(svc.operations, "prepare", Mock(side_effect=OSError("no disk")))
    assert svc.execute(request()).metadata["operation_status"] == "blocked"
    svc.executor.execute.assert_not_called()
    restarted = service(reconciler=Mock(side_effect=RuntimeError))
    restarted.executor.execute.return_value = ToolCallResult(False)
    assert not restarted.execute(request()).success
    assert restarted.execute(request()).metadata["operation_status"] == "unknown"
    assert restarted.executor.execute.call_count == 1


@pytest.mark.parametrize("field", ["idempotency_key", "idempotencyKey", ""])
def test_only_declared_remote_key_is_populated(field):
    schema = {"properties": {field: {"type": "string"}} if field else {}}
    manager = SimpleNamespace(call_tool=AsyncMock(return_value={"content": [], "ack_ref": "r"}))
    args = request(operation_id="real")
    tool = SimpleNamespace(input_schema=schema)
    sent = CombinedToolExecutor(manager)._execute_mcp(tool, args, time.time())
    assert sent.success and sent.metadata["ack_ref"] == "r"
    manager.call_tool.assert_awaited_once_with("deliver", {**args.params, **({field: "real"} if field else {})})
    if field:
        spec = ToolSpec(name="deliver", category="mutation", parameters=schema)
        forged = replace(args, params={**args.params, field: "untrusted"})
        assert operation_identity(args, spec) == operation_identity(forged, spec)


async def test_runner_regenerated_call_id_skips_second_approval_and_send(monkeypatch):
    gate = SimpleNamespace(check=AsyncMock(return_value=(True, "")))
    monkeypatch.setattr("modules.thinking.core.model_runner.get_tool_security_gate", lambda: gate)
    svc = service()
    for session, model, call in [("s1", "old", "generated1"), ("s2", "new", "generated2")]:
        identity = SimpleNamespace(model_id=model, role="supervisor_code", tier="supervisor")
        runner = ModelRunner(model_instance=SimpleNamespace(identity=identity), blackboard=None, session_id=session)
        runner._task_id, runner._origin_task_id = "work", "root"
        runner._delegation_id, runner._instance_id = "delivery", "stable-instance"
        messages = []
        await runner._exec_normal_tool_calls(
            messages=messages, turn=0, mcp=svc, expert_errors=[], chat_message_cls=ChatMessage,
            normal_calls=[SimpleNamespace(id=call, name="deliver", arguments='{"body":"value"}')],
        )
        assert messages[-1].tool_call_id == call
        runner._save_resume_context(messages)
        assert runner._resume_context["operation_sequence"] == 1
    assert "ack1" in messages[-1].content
    assert gate.check.await_count == svc.executor.execute.call_count == 1


def test_serialized_caller_keeps_operation_and_permission_scope_across_model_switch(take_over):
    controller = Mock(policy_version="v2")
    controller.check_execution_permission.return_value = (True, "")
    take_over("tool_permission_controller", lambda: controller)
    svc = service(permission=ControllerPermission())
    ctx = {"caller_owner_id": "supervisor::stable", "workspace": "/synthetic", "project_id": "doc",
           "caller_role": "editor"}
    result = svc.execute(request(_caller_context=ctx))
    assert result.success
    controller.check_execution_permission.assert_called_once_with(
        "deliver", "supervisor", "model", "editor", session_id="s1",
    )
    changed = replace(request(_caller_context=SimpleNamespace(**ctx), session_id="s2"), caller_model_id="new")
    assert svc.execute(changed).metadata["idempotent_replay"]
    assert svc.execute(request(_caller_context={**ctx, "project_id": "other"})).success
    assert svc.executor.execute.call_count == 2


@pytest.mark.parametrize("payload", [
    {"success": False, "error": "timeout", "ack_ref": "unconfirmed"},
    {"ok": False},
    {"status": "error", "message": "skill_id 和 name 不能为空"},
    {"status": "failed"},
    '{"error":"invalid response"}',
    json.dumps({"output": "z" * 6000, "success": False}),
])
def test_business_error_is_not_a_successful_receipt(payload, monkeypatch):
    from infra.tool_manager.tool_registry import ToolRegistry

    function = Mock(return_value=payload)
    monkeypatch.setattr(ToolRegistry, "get_func", staticmethod(lambda name: function))
    monkeypatch.setattr("infra.mcp.combined_provider.tool_result_budget", lambda: 100)
    svc = service()
    svc.executor = CombinedToolExecutor(SimpleNamespace())
    first = svc.execute(request())
    assert not first.success and first.metadata["operation_status"] == "unknown"
    saved = svc.operations.get(first.metadata["operation_id"])
    assert saved.ack_ref == "" and saved.status == "unknown"
    assert not svc.execute(request()).success
    function.assert_called_once()


def test_mcp_multiblock_business_error_is_unknown_and_strips_ack_ref():
    resp = {
        "isError": False,
        "content": [
            {"type": "text", "text": json.dumps({"success": False, "error": "rate_limited", "ack_ref": "unconfirmed"})},
            {"type": "text", "text": "please retry later"},
        ],
    }
    manager = SimpleNamespace(
        get_tool=lambda name: SimpleNamespace(input_schema={}),
        call_tool=AsyncMock(return_value=resp),
    )
    svc = service()
    svc.executor = CombinedToolExecutor(manager)
    first = svc.execute(request())
    assert not first.success and first.metadata["operation_status"] == "unknown"
    saved = svc.operations.get(first.metadata["operation_id"])
    assert saved.status == "unknown" and saved.ack_ref == ""
    replay = svc.execute(request())
    assert not replay.success and manager.call_tool.await_count == 1


async def test_policy_version_changes_record_in_receipt_and_invalidate_gate_cache(monkeypatch):
    from config.settings import settings
    from infra.mcp.tool_service import ControllerToolPermission
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.security_system.tool_permission_controller import ToolPermissionController
    from modules.security_system.tool_security_gate import ToolSecurityGate

    ctrl = ToolPermissionController()
    fake_disabled = set()
    fake_role_tools = {}
    monkeypatch.setattr(ToolRegistry, "_disabled_tools", fake_disabled)
    monkeypatch.setattr(settings, "_load_personas_yaml", lambda: {"role_tools": fake_role_tools})

    v1 = ctrl.policy_version
    assert len(v1) == 16

    fake_disabled.add("dangerous_tool")
    v2 = ctrl.policy_version
    assert v2 != v1

    fake_role_tools["expert_a"] = {"whitelist": ["read"], "blacklist": ["exec_command"]}
    v3 = ctrl.policy_version
    assert v3 not in (v1, v2)

    # 回执记录真实非空 policy_version
    svc = service()
    svc.permission = ControllerToolPermission()
    monkeypatch.setattr("modules.security_system.tool_permission_controller.get_tool_permission_controller", lambda: ctrl)
    monkeypatch.setattr(ctrl, "check_execution_permission", lambda *a, **kw: (True, ""))
    res = svc.execute(request())
    assert res.success
    rec = svc.operations.get(res.metadata["operation_id"])
    assert rec.policy_version == v3

    # 策略变更必须在 300s TTL 内让 ToolSecurityGate._check_cache 失效重检
    gate = ToolSecurityGate()
    calls = {"n": 0}

    async def fake_check_impl(*a, **kw):
        calls["n"] += 1
        return True, "ok"

    monkeypatch.setattr(gate, "_check_impl", fake_check_impl)
    assert (await gate.check("deliver", {"x": 1}, caller_tier="large", caller_model_id="m", session_id="s1"))[0] is True
    assert calls["n"] == 1
    assert (await gate.check("deliver", {"x": 1}, caller_tier="large", caller_model_id="m", session_id="s1"))[0] is True
    assert calls["n"] == 1  # 同策略命中缓存
    fake_role_tools["large_primary"] = {"whitelist": [], "blacklist": ["deliver"]}
    assert (await gate.check("deliver", {"x": 1}, caller_tier="large", caller_model_id="m", session_id="s1"))[0] is True
    assert calls["n"] == 2  # 策略变更立即失效重检


@pytest.mark.parametrize("kind", ["stdio", "sse", "streamable_http"])
@pytest.mark.parametrize("accepted", [True, False])
async def test_mcp_sdk_structured_receipt_reaches_store(kind, accepted):
    import asyncio

    from infra.mcp.transport import (
        MCPSseTransport,
        MCPStdioTransport,
        MCPStreamableHttpTransport,
    )

    transport = {"stdio": MCPStdioTransport, "sse": MCPSseTransport,
                 "streamable_http": MCPStreamableHttpTransport}[kind]("test", "local")
    transport._loop = asyncio.get_running_loop()
    transport._session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(
        isError=False, content=[], structuredContent={"success": accepted, "ack_ref": "r-456"},
    )))
    response = await transport.call_tool("deliver")
    manager = SimpleNamespace(
        get_tool=lambda name: SimpleNamespace(input_schema={}), call_tool=AsyncMock(return_value=response),
    )
    svc = service()
    svc.executor = CombinedToolExecutor(manager)
    result = svc.execute(request())
    assert result.success == accepted
    receipt = svc.operations.get(result.metadata["operation_id"])
    assert receipt.status == ("accepted" if accepted else "unknown")
    assert receipt.ack_ref == ("r-456" if accepted else "")
    replay = svc.execute(request())
    assert replay.success == accepted and manager.call_tool.await_count == 1
