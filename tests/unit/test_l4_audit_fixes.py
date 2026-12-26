"""L4 层（Thinking 思考引擎 / 流式网关 / 良知 / 消息总线 / 定时任务）审计修复回归测试。"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ── 1. POST /stream/stop 不传 session_id 不再自死锁 (ISSUE-L4-B1) ────────────

def test_stop_thinking_all_sessions_does_not_deadlock():
    from modules.thinking import api_stream

    async def _run():
        sys_inst = api_stream.StreamThinkingSystem()
        sys_inst.sessions["s1"] = {"running": True, "processing": True, "messages": []}
        sys_inst.sessions["s2"] = {"running": True, "processing": False, "messages": []}
        with patch.object(api_stream, "get_thinking_system", return_value=sys_inst):
            res = await asyncio.wait_for(api_stream.stop_thinking(body={}, session_id=""), timeout=2.0)
            assert res["success"] is True
            assert sys_inst.sessions["s1"]["running"] is False
            assert sys_inst.sessions["s2"]["running"] is False

    asyncio.run(_run())


# ── 2. Conscience.think 在运行中事件循环内不自死锁 (ISSUE-L4-B2) ─────────────

def test_conscience_think_async_no_event_loop_deadlock():
    from modules.thinking.conscience import Conscience

    async def _run():
        fake_client = MagicMock()
        fake_client.generate = AsyncMock(return_value="保持谨慎。")
        c = Conscience(model_client=fake_client)
        fake_retrieval = MagicMock()
        fake_retrieval.retrieve = AsyncMock(return_value=[])
        fake_graph = MagicMock()
        fake_graph.find_anchor_nodes.return_value = []
        with patch("modules.memory.event_retrieval.EventRetrieval.get_instance", return_value=fake_retrieval), \
             patch("modules.memory.causal_graph.CausalGraph.get_instance", return_value=fake_graph):
            out = await asyncio.wait_for(c.think("测试用户输入"), timeout=2.0)
            assert isinstance(out, str)
            fake_retrieval.retrieve.assert_awaited_once()

    asyncio.run(_run())


# ── 3. chat_gateway.get_context 不再双重包裹 (ISSUE-L4-B3) ──────────────────

def test_chat_gateway_get_context_no_double_wrap():
    from modules.thinking import chat_gateway as cg

    async def _run():
        inner = {
            "success": True,
            "data": {"session_id": "s1", "messages": [{"role": "user", "content": "hi"}], "count": 1},
        }
        with patch.object(cg, "_resolve_mode", return_value="agent"), \
             patch("modules.thinking.api_stream.get_context", AsyncMock(return_value=inner)):
            out = await cg.get_context("s1")
            assert out == inner
            assert isinstance(out["data"]["messages"], list)
            assert out["data"]["count"] == 1

    asyncio.run(_run())


# ── 4. chat_gateway 暴露 POST /stream/ack 与 body session_id stop (B7, B12) ─

def test_chat_gateway_has_ack_route_and_stop_reads_body():
    from modules.thinking import chat_gateway as cg

    paths = {getattr(r, "path", "") for r in cg.router.routes}
    assert "/stream/ack" in paths

    async def _run():
        fake_task = MagicMock()
        fake_task.done.return_value = False
        cg._CHATONLY_TASKS["s_body"] = fake_task
        try:
            with patch.object(cg, "_resolve_mode", return_value="chatonly"):
                res = await cg.stop_thinking(body={"session_id": "s_body"}, session_id="")
                assert res["data"]["cancelled"] is True
                fake_task.cancel.assert_called_once()
        finally:
            cg._CHATONLY_TASKS.pop("s_body", None)

    asyncio.run(_run())


# ── 5. delete_message 历史会话不在内存时不报 KeyError (ISSUE-L4-B10) ─────────

def test_delete_message_session_not_in_memory():
    from modules.thinking import api_stream

    async def _run():
        sys_inst = api_stream.StreamThinkingSystem()
        fake_repo = MagicMock()
        with patch.object(api_stream, "get_thinking_system", return_value=sys_inst), \
             patch.object(sys_inst, "_get_session_repo", return_value=fake_repo):
            res = await api_stream.delete_message("cold_session", "msg_1")
            assert res["success"] is True
            fake_repo.delete_message.assert_called_once_with("cold_session", "msg_1", include_thoughts=True)

    asyncio.run(_run())


# ── 6. ConnectionManager.send_json 不持全局锁 await IO (ISSUE-L4-B8) ────────

def test_connection_manager_send_json_releases_lock_during_io():
    from modules.thinking.api_stream import ConnectionManager

    async def _run():
        cm = ConnectionManager()
        lock_held_during_send = {"held": None}

        class SlowWS:
            async def send_json(self, data):
                lock_held_during_send["held"] = cm._lock.locked()

        cm.active_connections["s1"] = SlowWS()
        await cm.send_json("s1", {"type": "ping"})
        assert lock_held_during_send["held"] is False

    asyncio.run(_run())


# ── 7. ModelMessageBus unsubscribe 清理空键与 request CancelledError 清理 (B9) ─

def test_message_bus_unsubscribe_and_request_cancel_cleanup():
    from modules.thinking.communication.message_bus import Message, ModelMessageBus

    async def _run():
        bus = ModelMessageBus()

        async def cb(_):
            pass

        await bus.subscribe("agent@s1", cb)
        assert "agent@s1" in bus._subscriptions
        await bus.unsubscribe("agent@s1", cb)
        assert "agent@s1" not in bus._subscriptions
        assert "agent@s1" not in bus._queues

        # request 被取消时必须清理 _pending_responses
        msg = Message(sender="a", recipient="b", content="hi", correlation_id="c_cancel")
        task = asyncio.create_task(bus.request(msg, timeout=10.0))
        await asyncio.sleep(0.02)
        assert "c_cancel" in bus._pending_responses
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert "c_cancel" not in bus._pending_responses

    asyncio.run(_run())


# ── 8. L4-A 核心引擎回归测试 (A1, A2, A4, A6, A7, A8) ───────────────────────

def test_message_bus_broadcast_isolates_session_and_skips_orchestrator():
    from modules.thinking.communication.message_bus import Message, ModelMessageBus

    async def _run():
        bus = ModelMessageBus()
        # 订阅者才是活跃的广播接收者。没有订阅的临时队列在取空后会立即回收。
        for addr in ("r1@sess_a", "r2@sess_b", "orchestrator@sess_a"):
            await bus.subscribe(addr, lambda _: None)
        # 预先建立 3 个队列：同会话 runner、异会话 runner、orchestrator 控制通道
        await bus.send(Message(sender="sys", recipient="r1@sess_a", content="init"))
        await bus.send(Message(sender="sys", recipient="r2@sess_b", content="init"))
        await bus.send(Message(sender="sys", recipient="orchestrator@sess_a", content="init"))
        await bus.receive("r1@sess_a", limit=10)
        await bus.receive("r2@sess_b", limit=10)
        await bus.receive("orchestrator@sess_a", limit=10)

        await bus.broadcast(Message(sender="bb", content="secret_a", metadata={"session_id": "sess_a"}))
        a_msgs = await bus.receive("r1@sess_a", limit=10)
        b_msgs = await bus.receive("r2@sess_b", limit=10)
        orch_msgs = await bus.receive("orchestrator@sess_a", limit=10)
        assert len(a_msgs) == 1 and a_msgs[0].content == "secret_a"
        assert len(b_msgs) == 0
        assert len(orch_msgs) == 0

    asyncio.run(_run())


def test_context_controller_handles_special_token_literals():
    from modules.thinking.context.controller import ContextController

    cc = ContextController()
    n = cc.count_tokens("hello <|endoftext|> <|fim_prefix|> world")
    assert n > 0
    m = cc.count_messages_tokens([{"role": "user", "content": "<|endoftext|> test"}])
    assert m > 0


def test_workflow_react_all_control_tool_names_defined():
    from modules.thinking.core import workflow_react

    assert hasattr(workflow_react, "_ALL_CONTROL_TOOL_NAMES")
    assert "narrow_my_tools" in workflow_react._ALL_CONTROL_TOOL_NAMES
    assert "delegate_pipeline" in workflow_react._ALL_CONTROL_TOOL_NAMES


def test_delegation_pipeline_runner_subscribes_session_scoped_bus_addr():
    from modules.thinking.core.workflow_orchestration import DelegationPipelineRunner, PipelineStep

    runner = DelegationPipelineRunner(
        steps=[PipelineStep(role="coder", task="t")],
        session_id="sess_xyz",
        caller_model_id="large::p",
        caller_tier="large",
        pipeline_id="pipe1",
    )
    assert runner._bus_addr == "pipeline::pipe1@sess_xyz"


def test_security_gate_isolates_active_blackboard_per_session():
    from modules.security_system.tool_security_gate import ToolSecurityGate

    gate = ToolSecurityGate.__new__(ToolSecurityGate)
    gate._active_blackboard = None
    gate._active_blackboards = {}
    bb_a = MagicMock()
    bb_a.session_id = "sess_a"
    bb_a.has_security_block.return_value = True
    bb_b = MagicMock()
    bb_b.session_id = "sess_b"
    bb_b.has_security_block.return_value = False

    gate.set_active_blackboard(bb_a)
    gate.set_active_blackboard(bb_b)
    assert gate._active_blackboards["sess_a"].has_security_block() is True
    assert gate._active_blackboards["sess_b"].has_security_block() is False


def test_trim_messages_to_budget_preserves_tool_roles_and_metadata():
    from infra.model.base_model import ChatMessage
    from modules.thinking.core.model_runner import ModelRunner

    runner = ModelRunner.__new__(ModelRunner)
    msgs = [
        ChatMessage(role="system", content="sys"),
        ChatMessage(role="user", content="u1 " + "x" * 200),
        ChatMessage(role="assistant", content="a1", tool_calls=[{"id": "c1", "function": {"name": "f", "arguments": "{}"}}]),
        ChatMessage(role="tool", content="tool_res", tool_call_id="c1", name="f"),
    ]
    with patch("modules.thinking.context.dialog_memory.budget_trim", side_effect=lambda rows: rows[-2:]):
        runner._trim_messages_to_budget(msgs)
    assert msgs[0].role == "system"
    assert msgs[1].role == "assistant" and msgs[1].tool_calls is not None
    assert msgs[2].role == "tool" and msgs[2].tool_call_id == "c1"
