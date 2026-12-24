"""针对多智能体编排、竞态、状态污染与提示词契约的证伪式回归测试（Commit 2）。"""
from __future__ import annotations

import asyncio
import math
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config.prompts.composer import PromptComposer
from modules.thinking.communication.message_bus import Message, MessageType
from modules.thinking.core.control_tools import ThinkingControlDecision
from modules.thinking.core.model_runner import ModelRunner
from modules.thinking.core.workflow_thinker import WorkflowThinkingState, WorkflowThinker


def _make_runner(model_id: str, tier: str, role: str, *, blackboard=None, session_id: str = "sess_adv") -> ModelRunner:
    identity = SimpleNamespace(model_id=model_id, tier=tier, role=role)
    inst = SimpleNamespace(identity=identity)
    r = ModelRunner(model_instance=inst, blackboard=blackboard, session_id=session_id)
    r.identity = identity
    return r


def _make_thinker(blackboard=None) -> WorkflowThinker:
    t = WorkflowThinker(think_fn=AsyncMock(return_value="ok"), model_id="sup_001", tier="supervisor")
    t._blackboard = blackboard
    t._pending_delegations = {}
    t._completed_delegations = {}
    t._delegation_results = []
    return t


@pytest.mark.asyncio
async def test_stale_completed_delegation_reply_cannot_hijack_rework():
    """证伪命题：返工前已归档的 deleg_1 迟到回复不得劫持新 pending 的 deleg_2，也不得提前唤醒父级。"""
    bb = MagicMock()
    bb.get_delegation.return_value = {"id": "deleg_1", "status": "completed"}
    thinker = _make_thinker(blackboard=bb)
    thinker._completed_delegations["deleg_1"] = {"status": "completed", "response": "旧结果"}
    thinker._pending_delegations["deleg_2"] = {"status": "pending", "role": "code_writer"}

    matched = thinker._process_delegation_response("迟到的旧结果", "deleg_1", failed=False)
    assert matched is False
    assert thinker._pending_delegations["deleg_2"]["status"] == "pending"
    bb.update_delegation_status.assert_not_called()

    # 同样验证已完成终态记录不被重复回复覆盖
    thinker._pending_delegations["deleg_done"] = {"status": "completed", "response": "正确结果"}
    assert thinker._process_delegation_response("覆盖结果", "deleg_done", failed=True) is False
    assert thinker._pending_delegations["deleg_done"]["status"] == "completed"
    assert thinker._pending_delegations["deleg_done"]["response"] == "正确结果"

    # 经过真实 MessageBus + _wait_for_wakeup_event：收到陈旧 deleg_1 回复后不得唤醒返回，必须继续等到 deleg_2 到达
    from modules.thinking.communication.interface import get_message_bus_port
    bus = get_message_bus_port()
    sup = _make_runner("sup_001", "supervisor", "supervisor_code", blackboard=bb)
    sup._thinker = thinker
    sup._running = True
    addr = sup._get_bus_addr()

    import threading
    sup._wakeup_event = threading.Event()
    await bus.subscribe(addr, sup._on_wakeup_message)
    try:
        await bus.send(Message(
            msg_type=MessageType.EXPERT_RESULT,
            sender="exp_old",
            recipient=addr,
            content={
                "action": "thinking_result",
                "delegation_id": "deleg_1",
                "source_model_id": "exp_old",
                "source_tier": "expert",
                "result": "旧返工结果",
            },
        ))
        await bus.send(Message(
            msg_type=MessageType.EXPERT_RESULT,
            sender="exp_new",
            recipient=addr,
            content={
                "action": "thinking_result",
                "delegation_id": "deleg_2",
                "source_model_id": "exp_new",
                "source_tier": "expert",
                "result": "新返工结果",
            },
        ))

        wakeup = await sup._wait_for_wakeup_event(timeout=2.0, progress_interval=60.0)
    finally:
        await bus.unsubscribe(addr, sup._on_wakeup_message)
        sup._wakeup_event = None
    assert wakeup is not None
    assert "新返工结果" in wakeup
    assert "旧返工结果" not in wakeup
    assert thinker._pending_delegations["deleg_2"]["status"] == "completed"


@pytest.mark.asyncio
async def test_cancelled_expert_and_supervisor_do_not_clobber_blackboard_final_response():
    """证伪命题：取消专家或主管时，_save_partial_result 不得写入 blackboard.final_response 终结整场会话。"""
    for tier in ("expert", "supervisor"):
        bb = MagicMock()
        r = _make_runner(f"{tier}_001", tier, "code_writer", blackboard=bb)
        r._thinker = SimpleNamespace(history_thoughts=[{"thought": "局部进度"}])
        r._current_streaming_content = "半截输出"
        r._notify_thinking_complete = AsyncMock()

        await r._save_partial_result()
        bb.set_final_response.assert_not_called()
        bb.add_observation.assert_called_once()

    # 对照：总指挥取消仍正常写入 final_response
    bb_large = MagicMock()
    large = _make_runner("orch_001", "large", "orchestrator", blackboard=bb_large)
    large._thinker = SimpleNamespace(history_thoughts=[{"thought": "总指挥进度"}])
    large._current_streaming_content = ""
    large._notify_thinking_complete = AsyncMock()
    await large._save_partial_result()
    bb_large.set_final_response.assert_called_once()


@pytest.mark.asyncio
async def test_continuous_think_clear_pending_false_preserves_live_siblings():
    """证伪命题：非终结唤醒续跑（clear_pending=False）不得清空仍在 pending 的并行委托。"""
    thinker = _make_thinker()
    thinker.think_fn = AsyncMock(return_value='{"continue": false}')
    thinker._pending_delegations = {
        "deleg_done": {"status": "completed", "response": "done"},
        "deleg_live": {"status": "pending", "role": "tester"},
    }
    thinker.reset_for_continuation()
    await thinker.continuous_think("继续检查", max_rounds=1, clear_pending=False)

    assert "deleg_done" in thinker._completed_delegations
    assert "deleg_done" not in thinker._pending_delegations
    assert "deleg_live" in thinker._pending_delegations
    assert thinker._pending_delegations["deleg_live"]["status"] == "pending"


@pytest.mark.asyncio
async def test_think_loop_cancellation_during_subscribe_still_unsubscribes():
    """证伪命题：在 _bus.subscribe 期间被取消时，finally 仍必须执行 unsubscribe 并清理 _wakeup_event。"""
    sub_started = asyncio.Event()
    unsub_called = asyncio.Event()

    class _FakeBus:
        async def subscribe(self, addr, cb):
            sub_started.set()
            await asyncio.sleep(10)

        async def unsubscribe(self, addr, cb):
            unsub_called.set()

    fake_bus = _FakeBus()
    sup = _make_runner("sup_001", "supervisor", "supervisor_code")
    sup._task_description = "测试取消订阅"
    sup._running = True
    sup._thinker = _make_thinker()

    with patch("modules.thinking.communication.interface.get_message_bus_port", return_value=fake_bus):
        task = asyncio.create_task(sup._think_loop())
        await asyncio.wait_for(sub_started.wait(), timeout=1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.0)

    assert unsub_called.is_set()
    assert sup._wakeup_event is None
    assert sup._running is False


@pytest.mark.asyncio
async def test_timeout_wakeup_does_not_mark_blackboard_replied():
    """证伪命题：timeout=True 唤醒提醒不得把黑板委托误标为 replied（已完成）。"""
    bb = MagicMock()
    bb.get_delegation.return_value = {"id": "deleg_slow", "status": "running"}
    thinker = _make_thinker(blackboard=bb)
    thinker._pending_delegations["deleg_slow"] = {"status": "pending", "role": "code_writer"}

    from modules.thinking.communication.interface import get_message_bus_port
    bus = get_message_bus_port()
    sup = _make_runner("sup_001", "supervisor", "supervisor_code", blackboard=bb)
    sup._thinker = thinker
    sup._running = True
    addr = sup._get_bus_addr()

    import threading
    sup._wakeup_event = threading.Event()
    await bus.subscribe(addr, sup._on_wakeup_message)
    try:
        await bus.send(Message(
            msg_type=MessageType.EXPERT_RESULT,
            sender="system",
            recipient=addr,
            content={
                "action": "thinking_result",
                "delegation_id": "deleg_slow",
                "source_model_id": "exp_slow",
                "source_tier": "expert",
                "timeout": True,
                "result": "仍在运行",
            },
        ))
        # 同时验证：仅收到 timeout=True 时（仍有 pending）不会把黑板标成 replied
        wakeup = await sup._wait_for_wakeup_event(timeout=0.3, progress_interval=60.0)
    finally:
        await bus.unsubscribe(addr, sup._on_wakeup_message)
        sup._wakeup_event = None
    # timeout=True 不得把黑板写成 replied("已完成")；外层真实等待超时只允许写 failed
    for call_obj in bb.update_delegation_status.call_args_list:
        assert call_obj.args[1] != "replied"
    for call_obj in bb.update_delegation_progress.call_args_list:
        assert call_obj.kwargs.get("status") != "replied"
    assert wakeup is None or "超时" in wakeup or "仍在运行" in wakeup


@pytest.mark.asyncio
async def test_text_stop_does_not_override_explicit_continue_and_failed_deleg_does_not_suspend():
    """证伪命题：1) 思考文本引述 '"continue": false' 不得覆盖显式 continue=true；2) 纯失败委托记录不得挂起等待。"""
    thinker = _make_thinker()
    thinker._process_collector = MagicMock()
    thinker.notebook = None
    thinker._last_control_data = {"continue": True, "wait_seconds": 5}
    state = WorkflowThinkingState(
        session_id="s1",
        question="q",
        model_id="sup_001",
        tier="supervisor",
        max_rounds=3,
    )
    state.round_num = 1
    state.current_thought = '注意：不要误发 "continue": false，应继续验收。'
    state.current_result = {}
    await thinker._node_control_evaluation(state)
    assert state.should_break is False
    assert state.current_result["continue_thinking"] is True

    # 纯失败委托记录不得触发 break_reason="delegation"
    thinker._delegation_results = [{"role": "unknown_x", "task": "t", "success": False, "error": "找不到"}]
    state2 = WorkflowThinkingState(
        session_id="s1",
        question="q",
        model_id="sup_001",
        tier="supervisor",
        max_rounds=3,
    )
    state2.round_num = 2
    state2.current_thought = "准备换方案"
    state2.current_result = {}
    await thinker._node_control_evaluation(state2)
    assert state2.should_break is False
    assert state2.break_reason != "delegation"
    assert thinker._delegation_results == []


def test_control_decision_from_payload_strict_bool_and_wait_seconds():
    """证伪命题：from_payload 不得把字符串 'false' 当 True，不得接受 bool/NaN/inf 作为 wait_seconds。"""
    for bad_ws in (True, False, math.nan, math.inf, -1, 0, "bad"):
        dec = ThinkingControlDecision.from_payload({"continue": "false", "failed": "false", "wait_seconds": bad_ws})
        assert dec.should_continue is False
        assert dec.failed is False
        assert dec.wait_seconds is None

    dec_ok = ThinkingControlDecision.from_payload({"continue": "true", "failed": "true", "wait_seconds": 42})
    assert dec_ok.should_continue is True
    assert dec_ok.failed is True
    assert dec_ok.wait_seconds == 42


def test_prompt_composer_resolves_role_field_test_writer_as_expert():
    """证伪命题：role='test_writer' 必须匹配 roles.yaml 中 tester 的 expert 身份，不得落回 orchestrator(large)。"""
    composer = PromptComposer()
    info = composer._get_role("test_writer")
    assert info.tier == "expert"
    assert info.tier != "large"


def test_supervisor_awakening_prompt_enforces_acceptance_and_reports_to_superior():
    """证伪命题：主管唤醒提示不得劝说“直接回复用户”或“有疑虑也不要重复委托”。"""
    sup = _make_runner("sup_001", "supervisor", "supervisor_code")
    sup._thinker = SimpleNamespace(
        _pending_delegations={"d1": {"status": "completed", "result_received": True}}
    )
    prompt = sup._build_awakening_prompt(
        "【专家(code_writer)任务结果 from cw_001】\nsource_tier=expert | delegation_id=d1\n已修改"
    )
    assert "回复用户" not in prompt
    assert "输出给用户" not in prompt
    assert "使用已有结果组织回复，不要无端重复委托" not in prompt
    assert "逐条" in prompt and "验收" in prompt
    assert "上级" in prompt


@pytest.mark.asyncio
async def test_wait_for_user_response_cleans_future_on_emit_error():
    """证伪命题：交互事件发送失败时，_pending_user_responses 不得残留未清理 Future。"""
    sup = _make_runner("sup_001", "supervisor", "supervisor_code")
    with patch("infra.security_gate.emit_security_event", side_effect=RuntimeError("ws down")):
        res = await sup._wait_for_user_response("ask_user", {"question": "确认？"}, timeout=1.0)
    assert "error" in res
    assert sup._pending_user_responses == {}


@pytest.mark.asyncio
async def test_stop_cancels_stream_timer_and_think_loop_exception_notifies_parent():
    """证伪命题：stop() 必须取消残留 _stream_bc_timer；_think_loop 异常 break 时必须通知父级失败。"""
    sup = _make_runner("sup_001", "supervisor", "supervisor_code")
    fake_timer = MagicMock()
    sup._stream_bc_timer = fake_timer
    sup._running = True
    sup._thinker = None
    await sup.stop()
    fake_timer.cancel.assert_called_once()
    assert sup._stream_bc_timer is None

    # _think_loop 异常 break 不得吞掉失败通知
    exp = _make_runner("exp_001", "expert", "code_writer")
    exp._return_to_model_id = "sup_001"
    exp._task_description = "测试"
    exp._running = True
    exp._thinker = SimpleNamespace(
        max_rounds=1,
        continuous_think=AsyncMock(side_effect=RuntimeError("llm boom")),
    )
    exp._notify_failure_to_parent = AsyncMock()
    fake_bus = SimpleNamespace(subscribe=AsyncMock(), unsubscribe=AsyncMock())
    with patch("modules.thinking.communication.interface.get_message_bus_port", return_value=fake_bus):
        await exp._think_loop()
    exp._notify_failure_to_parent.assert_awaited_once()
    assert "llm boom" in exp._notify_failure_to_parent.call_args.args[0]


@pytest.mark.asyncio
async def test_react_empty_response_marks_failed_true():
    """证伪命题：空响应重试耗尽后，不得将 [任务未执行] 当作成功结果上报。"""
    from modules.thinking.core.workflow_react import ReActToolDispatchNode
    from modules.thinking.core.workflow_streaming import NodeContext

    recorded = []
    runner = SimpleNamespace(
        _thinker=SimpleNamespace(record_control_decision=recorded.append),
        identity=SimpleNamespace(role="code_writer"),
        _task_description="修复 bug",
        MAX_NO_TOOL_REJECTIONS=3,
    )
    node = ReActToolDispatchNode(runner_ref=runner)
    ctx = NodeContext(
        node_id="react_dispatch",
        session_id="s1",
        queue=asyncio.Queue(),
        seq_counter=lambda: 1,
        is_live=False,
    )
    out = await node.execute({
        "current_tool_calls": [],
        "current_content": "",
        "current_reasoning": "想太久",
        "tier": "expert",
        "turn": 1,
        "max_turns": 5,
        "rejection_count": 0,
        "empty_retry_count": 2,
        "messages": [],
    }, ctx)
    assert out["is_finished"] is True
    assert out["failed"] is True
    assert recorded[-1]["failed"] is True
    assert "任务未执行" in out["final_output"]


@pytest.mark.asyncio
async def test_bounded_durable_event_log_blackboard_trim_and_completed_cap():
    """证伪命题：durable_event_log、blackboard 终态委托与 _completed_delegations 必须有界不泄漏。"""
    from modules.thinking.cognition.blackboard import CognitiveBlackboard
    from modules.thinking.core.workflow_streaming import StreamingNode, StreamingWorkflowEngine

    class _NoopNode(StreamingNode):
        async def execute(self, state, ctx):
            n = state.get("n", 0) + 1
            return {"n": n}

    eng = StreamingWorkflowEngine(session_id="s_cap", max_durable_events=5)
    eng.add_node(_NoopNode("step"))
    eng.set_entry_point("step")
    eng.add_conditional_edge("step", lambda st: "step" if st.get("n", 0) < 10 else None)
    async for _ in eng.run_stream({}):
        pass
    assert len(eng.durable_event_log) == 5

    bb = CognitiveBlackboard(session_id="s_cap", turn_id="t1")
    for status, did in (
        ("completed", "d_comp"),
        ("failed", "d_fail"),
        ("superseded", "d_sup"),
        ("pending", "d_pend"),
    ):
        bb.write_delegation("code_writer", "task", probe_id=did, caller_model_id="orch_001")
        bb.update_delegation_status(did, status)
    removed = bb.clear_delegations()
    assert removed == 3
    assert bb.get_delegation("d_pend") is not None
    assert bb.get_delegation("d_comp") is None

    thinker = _make_thinker()
    for i in range(80):
        thinker._pending_delegations[f"d_{i}"] = {"status": "completed", "response": str(i)}
    thinker.reset_for_continuation()
    assert len(thinker._completed_delegations) == 64
    assert "d_79" in thinker._completed_delegations
    assert "d_0" not in thinker._completed_delegations

