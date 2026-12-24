"""端到端真实回归测试：专家失败断点续跑、记忆保留与总指挥实时可见性。

覆盖场景（对应线上会话 4900ae70 / bb_b5228783f04c 暴露的问题）：
1. 黑板 read_dialog 尾部窗口 + ContextSlicer 活跃执行者：
   第 1 次专家跑到 31 轮失败后，第 2 次专家从 0 轮起跑，总指挥必须看得到第 2 次运行，
   且能看到【当前活跃执行者（仍在运行中）】与实时委托进度，不会被旧失败记录误导提前终止。
2. 专家 ReAct 失败时保留按 delegation_id 隔离的断点快照并真落 SQLite，不污染正常 observations。
3. 主管调用 resume_delegation 续跑：旧委托标 superseded，新委托入 pending 并挂起等待，
   新专家启动后自动把上一次已完成的 tool_calls + tool 结果合并进真实发给模型的 messages（有上一次记忆）。
4. 失败唤醒提示引导主管优先调用 resume_delegation 而非重头 delegate_task。
5. 对比验证：全新 delegate_task 不注入旧私有工具链断点，但能通过黑板读到近期对话记录。
"""
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import modules.database.blackboard_repo as brepo
import modules.database.connection as conn
import modules.thinking.core.delegation_port as dp_mod
import modules.thinking.core.model_runner as mr_mod
from infra.mcp.types import ToolCallResult
from infra.model.base_model import ChatMessage, ChatResponse, ToolCall
from modules.thinking.cognition.blackboard import CognitiveBlackboard
from modules.thinking.cognition.context_slicer import ContextSlicer
from modules.thinking.core.control_tools import ThinkingControlDecision
from modules.thinking.core.model_runner import ModelRunner, ModelRunnerManager
from modules.thinking.core.workflow_thinker import WorkflowThinker


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    """真 SQLite 落库，验证跨持久化加载的真实断点恢复。"""
    monkeypatch.setattr(conn.config, "sqlite_path", str(tmp_path / "resume_e2e.db"))
    monkeypatch.setattr(conn, "_db_manager", None)
    monkeypatch.setattr(conn, "_db_manager_lock", threading.RLock())
    dm = conn.get_db_manager()
    dm.initialize()
    monkeypatch.setattr(brepo, "get_db_manager", lambda: dm)
    return dm


def _make_real_runner(
    *,
    model_id: str,
    tier: str,
    role: str,
    name: str,
    bb: CognitiveBlackboard,
    session_id: str = "sess_e2e_001",
    delegation_id: str = "",
    task_id: str = "task_root_1",
    client=None,
) -> ModelRunner:
    ident = SimpleNamespace(
        model_id=model_id,
        tier=tier,
        role=role,
        name=name,
        personality=f"你是{name}",
        expertise=[],
        weaknesses=[],
        default_skill="",
        context_length=128000,
        metadata={},
    )
    inst = SimpleNamespace(identity=ident, client=client)
    runner = ModelRunner(
        model_instance=inst,
        blackboard=bb,
        session_id=session_id,
    )
    runner._delegation_id = delegation_id
    runner._task_id = task_id
    runner._task_description = "执行测试并定位问题"
    runner.GENERATE_RETRIES = 1
    runner.GENERATE_RETRY_DELAY = 0.01
    runner._load_structured_history = lambda: []
    return runner


def _stub_tools_and_gate(monkeypatch, mcp_result="42"):
    import infra.mcp.factory as mcp_mod
    import modules.security_system.tool_permission_controller as tpc

    mcp = MagicMock()
    mcp.get_tools_for_api.return_value = [
        {"type": "function", "function": {"name": "calc", "description": "计算"}}
    ]
    mcp.execute.return_value = ToolCallResult(success=True, result=mcp_result)
    monkeypatch.setattr(mcp_mod, "get_mcp_tool_service", lambda: mcp)

    ctrl = MagicMock()
    ctrl.get_visible_tools.return_value = ["calc"]
    ctrl.get_control_tools.return_value = []
    monkeypatch.setattr(tpc, "get_tool_permission_controller", lambda: ctrl)

    gate = MagicMock()
    gate.check = AsyncMock(return_value=(True, ""))
    monkeypatch.setattr(mr_mod, "get_tool_security_gate", lambda: gate)
    return mcp


def test_read_dialog_and_slicer_never_hide_restarted_expert_after_high_round_run():
    """复现线上 31 轮失败 + 第 2 次从 0 轮起跑：总指挥必须看得到第 2 次运行与活跃执行者。"""
    bb = CognitiveBlackboard(session_id="sess_vis", turn_id="turn_1")
    bb.set_goal("排查并修复测试失败")
    bb.write_user_input("帮我跑测试并修复")

    # 1st run: 专家跑到 round=31 后失败
    d1 = bb.write_delegation("tester", "跑第一轮测试", probe_id="probe_exp_1", target_tier="expert")
    for r in range(0, 32):
        bb.write_thought("expert_tester_001", "expert", f"第一轮工具执行 r={r}", round_num=r)
    bb.update_delegation_status(
        d1,
        "superseded",
        metadata={"resumed_by": "probe_exp_2", "response": "[模型调用失败: Small model chat timeout]"},
    )
    # 即使历史遗留一条带失败文本的 observation，存在活跃下级时也应被过滤
    bb.add_observation("expert", "[模型调用失败: Small model chat timeout]", metadata={"failed": True})

    # 2nd run: 重启/续跑专家从 round=0 跑到 round=5
    d2 = bb.write_delegation("tester", "续跑测试任务", probe_id="probe_exp_2", target_tier="expert")
    bb.update_delegation_progress(
        d2, progress="🔧 exec_command: pytest tests/unit/test_a.py", status="running", target_model_id="expert_tester_002"
    )
    for r in range(0, 6):
        bb.write_thought("expert_tester_002", "expert", f"第二轮新进展 r={r}", round_num=r)

    # 1) read_dialog 默认尾部近 10 轮槽位：必须完整包含第 2 次运行的 r=0..5
    dialog = bb.read_dialog()
    contents = [e["content"] for e in dialog]
    for r in range(0, 6):
        assert f"第二轮新进展 r={r}" in contents, f"第2次运行 r={r} 不应被第1次 r=31 隐藏"

    # 2) ContextSlicer.slice_for_large 必须展示活跃执行者、护栏警告、实时委托进度，并屏蔽旧失败观察
    slicer = ContextSlicer()
    active_runners = [
        {"model_id": "large_primary", "tier": "large", "status": "thinking", "delegation_id": ""},
        {"model_id": "supervisor_code_001", "tier": "supervisor", "status": "waiting_delegation", "delegation_id": "probe_sup_1"},
        {"model_id": "expert_tester_002", "tier": "expert", "status": "tool_loop", "delegation_id": "probe_exp_2"},
    ]
    ctx = slicer.slice_for_large(bb, active_runners=active_runners)
    assert "【当前活跃执行者（仍在运行中）】" in ctx
    assert "expert_tester_002" in ctx
    assert "delegation_id=probe_exp_2" in ctx
    assert "请勿仅凭历史失败记录提前停止任务" in ctx
    assert "第二轮新进展 r=5" in ctx
    assert "已由 probe_exp_2 续跑" in ctx
    assert "最新进展: 🔧 exec_command" in ctx
    assert "【专家分析结果】" not in ctx  # 存在活跃下级时，旧失败观察不作为“专家分析结果”呈现


async def test_expert_failure_preserves_isolated_checkpoint_in_sqlite_and_skips_normal_observations(
    sqlite_db, monkeypatch
):
    """专家中途超时失败：断点按 delegation_id 隔离保留并落 SQLite，且不写入正常 observations。"""
    _stub_tools_and_gate(monkeypatch, mcp_result="42")

    bb = CognitiveBlackboard(session_id="sess_fail_cp", turn_id="t1", blackboard_id="bb_fail_cp")
    bb.write_delegation("tester", "计算并验证", probe_id="probe_exp_1", target_tier="expert")

    # Turn 0 调用 calc 成功，Turn 1 模拟模型调用超时
    client = MagicMock()
    client.supports_native_tools = True
    client.max_tokens = 4096
    delattr(client, "chat_stream")
    client.chat = AsyncMock(side_effect=[
        ChatResponse(
            message=ChatMessage(
                role="assistant",
                content=None,
                tool_calls=[ToolCall(id="tc_step1", name="calc", arguments='{"a": 21, "op": "*", "b": 2}')],
            ),
            finish_reason="tool_calls",
        ),
        TimeoutError("Small model chat timeout (attempt 2/2)"),
    ])

    runner = _make_real_runner(
        model_id="expert_tester_001",
        tier="expert",
        role="tester",
        name="测试专家",
        bb=bb,
        session_id="sess_fail_cp",
        delegation_id="probe_exp_1",
        client=client,
    )
    thinker = MagicMock()
    recorded_decisions = []
    thinker.record_control_decision = lambda d: recorded_decisions.append(d)
    runner._thinker = thinker

    out = await runner._generate_with_tools("你是测试专家", "请计算 21*2 并验证", client)
    assert "[模型调用失败:" in out
    assert runner._last_generation_failed is True
    assert any(d.get("failed") is True for d in recorded_decisions)

    # 模拟 _write_final_result 写入终态
    snap = SimpleNamespace(
        final_result=out,
        control_decision=ThinkingControlDecision.from_payload(recorded_decisions[-1]),
    )
    thinker.get_process_snapshot.return_value = snap
    await runner._write_final_result()

    # 1) 不污染正常 observations
    assert len(bb.observations) == 0
    # 2) 委托状态为 failed 且标明有断点
    dlg = bb.get_delegation("probe_exp_1")
    assert dlg["status"] == "failed"
    assert dlg["metadata"].get("has_resume_checkpoint") is True
    # 3) 断点仍保留在黑板且不受其他委托清理影响
    bb.set_resume_checkpoint("probe_sup_1", {"version": 2, "messages": []})
    bb.clear_resume_checkpoint("probe_sup_1")
    cp = bb.get_resume_checkpoint("probe_exp_1")
    assert isinstance(cp, dict)
    assert cp.get("delegation_id") == "probe_exp_1"
    cp_msgs = cp.get("messages") or []
    assert any(m.get("role") == "tool" and "42" in str(m.get("content", "")) for m in cp_msgs)

    # 4) 真 SQLite 重载后断点完好无损
    reloaded = CognitiveBlackboard.load("sess_fail_cp", "bb_fail_cp")
    assert reloaded is not None
    reloaded_cp = reloaded.get_resume_checkpoint("probe_exp_1")
    assert isinstance(reloaded_cp, dict)
    assert any(
        m.get("role") == "tool" and "42" in str(m.get("content", ""))
        for m in (reloaded_cp.get("messages") or [])
    )


async def test_resume_delegation_loads_prior_memory_into_restarted_expert_and_suspends_supervisor(
    sqlite_db, monkeypatch
):
    """主管调用 resume_delegation 续跑：主管挂起等待，新专家真带入上一次工具记忆继续执行。"""
    mcp = _stub_tools_and_gate(monkeypatch, mcp_result="step2_ok")

    bb = CognitiveBlackboard(session_id="sess_resume_e2e", turn_id="t1", blackboard_id="bb_resume_e2e")
    bb.write_delegation(
        "tester",
        "先算 21*2 再做最终验证",
        probe_id="probe_exp_1",
        caller_model_id="supervisor_code_001",
        caller_tier="supervisor",
        return_to_model_id="supervisor_code_001",
        origin_task_id="task_root_1",
        target_tier="expert",
    )

    # 先让第 1 个专家跑完第 1 步（calc -> "42"）并在第 2 步超时失败，生成真实断点
    fail_client = MagicMock()
    fail_client.supports_native_tools = True
    fail_client.max_tokens = 4096
    delattr(fail_client, "chat_stream")
    fail_client.chat = AsyncMock(side_effect=[
        ChatResponse(
            message=ChatMessage(
                role="assistant",
                content=None,
                tool_calls=[ToolCall(id="tc_prev_1", name="calc", arguments='{"a": 21, "op": "*", "b": 2}')],
            ),
            finish_reason="tool_calls",
        ),
        TimeoutError("timeout at turn 1"),
    ])
    mcp.execute.return_value = ToolCallResult(success=True, result="PREV_TOOL_RESULT_42")
    exp1 = _make_real_runner(
        model_id="expert_tester_001",
        tier="expert",
        role="tester",
        name="测试专家",
        bb=bb,
        session_id="sess_resume_e2e",
        delegation_id="probe_exp_1",
        client=fail_client,
    )
    exp1._thinker = MagicMock()
    await exp1._generate_with_tools("你是测试专家", "先算 21*2 再做最终验证", fail_client)
    assert bb.get_resume_checkpoint("probe_exp_1") is not None

    # 主管通过 _execute_react_turn_tools 调用 resume_delegation
    captured_req = {}

    async def fake_delegate(self, request):
        captured_req["request"] = request
        return dp_mod.DelegationResult(
            success=True,
            probe_id="probe_exp_2",
            metadata={"probe_id": "probe_exp_2", "task_id": request.task_id, "target_tier": "expert"},
        )

    monkeypatch.setattr(dp_mod.ProbeDelegationAdapter, "delegate", fake_delegate)

    sup = _make_real_runner(
        model_id="supervisor_code_001",
        tier="supervisor",
        role="code_supervisor",
        name="代码主管",
        bb=bb,
        session_id="sess_resume_e2e",
        delegation_id="probe_sup_1",
    )
    sup_thinker = WorkflowThinker(
        session_id="sess_resume_e2e",
        model_id="supervisor_code_001",
        tier="supervisor",
        blackboard=bb,
        runner_ref=sup,
    )
    sup._thinker = sup_thinker

    sup_messages = []
    early_ret = await sup._execute_react_turn_tools(
        messages=sup_messages,
        content="",
        turn=0,
        mcp=mcp,
        query_calls=[],
        control_calls=[
            ToolCall(
                id="tc_resume",
                name="resume_delegation",
                arguments='{"delegation_id": "probe_exp_1", "instruction": "直接基于上一步结果做最终验证"}',
            )
        ],
        delegate_calls=[],
        role_calls=[],
        normal_calls=[],
        expert_errors=[],
    )

    # 验证主管行为：早返回挂起等待，旧委托 superseded，新委托入 pending，metadata 带 resume_from_delegation_id
    assert early_ret is not None and "断点续跑" in early_ret
    assert sup._status == "waiting_delegation"
    assert "probe_exp_2" in sup_thinker._pending_delegations
    assert captured_req["request"].metadata.get("resume_from_delegation_id") == "probe_exp_1"
    assert bb.get_delegation("probe_exp_1")["status"] == "superseded"
    assert bb.get_delegation("probe_exp_1")["metadata"].get("resumed_by") == "probe_exp_2"

    # 现在由新的专家 runner 加载该断点并执行 _generate_with_tools，检查真实发给 LLM 的 messages
    sent_messages_log = []
    ok_client = MagicMock()
    ok_client.supports_native_tools = True
    ok_client.max_tokens = 4096
    delattr(ok_client, "chat_stream")

    async def _capture_chat(messages, **kwargs):
        sent_messages_log.append(list(messages))
        return ChatResponse(
            message=ChatMessage(role="assistant", content="基于 PREV_TOOL_RESULT_42 验证通过"),
            finish_reason="stop",
        )

    ok_client.chat = _capture_chat

    exp2 = _make_real_runner(
        model_id="expert_tester_002",
        tier="expert",
        role="tester",
        name="测试专家",
        bb=bb,
        session_id="sess_resume_e2e",
        delegation_id="probe_exp_2",
        task_id="task_new_2",
        client=ok_client,
    )
    # 模拟 ModelRunnerManager.start_runner(..., resume_from_delegation_id="probe_exp_1") 的断点挂载
    exp2._resume_from_delegation_id = "probe_exp_1"
    exp2._resume_context = bb.get_resume_checkpoint("probe_exp_1")
    exp2._resume_requested = True
    exp2._thinker = MagicMock()

    out2 = await exp2._generate_with_tools("你是测试专家", "直接基于上一步结果做最终验证", ok_client)
    assert "验证通过" in out2
    assert len(sent_messages_log) == 1
    sent = sent_messages_log[0]

    # 关键断言：重启后的专家收到的真实 API messages 里，必须包含上一次的工具调用与工具结果记忆！
    assert any(
        m.role == "assistant" and any(getattr(tc, "name", "") == "calc" for tc in (m.tool_calls or []))
        for m in sent
    ), "续跑专家应保留上一次 assistant(tool_calls) 记忆"
    assert any(
        m.role == "tool" and "PREV_TOOL_RESULT_42" in str(m.content or "")
        for m in sent
    ), "续跑专家应保留上一次 tool(result) 记忆"
    assert "[断点续思考]" in str(sent[-1].content or "")


async def test_wakeup_event_on_expert_failure_guides_supervisor_to_resume_delegation(monkeypatch):
    """专家失败回传 thinking_result(failed=True, has_resume_checkpoint=True) 时，唤醒提示明确引导 resume_delegation。"""
    import modules.thinking.communication.interface as iface_mod

    bb = CognitiveBlackboard(session_id="sess_wake", turn_id="t1")
    sup = _make_real_runner(
        model_id="supervisor_code_001",
        tier="supervisor",
        role="code_supervisor",
        name="代码主管",
        bb=bb,
        session_id="sess_wake",
    )
    sup._running = True
    import asyncio
    ev = asyncio.Event()
    ev.set()
    sup._wakeup_event = ev
    sup._thinker = MagicMock()

    bus = MagicMock()
    bus.receive = AsyncMock(return_value=[{
        "content": {
            "action": "thinking_result",
            "result": "[模型调用失败: Small model chat timeout]",
            "source_model_id": "expert_tester_001",
            "source_tier": "expert",
            "source_role": "tester",
            "delegation_id": "probe_exp_1",
            "failed": True,
            "has_resume_checkpoint": True,
        }
    }])
    monkeypatch.setattr(iface_mod, "get_message_bus_port", lambda: bus)

    wakeup = await sup._wait_for_wakeup_event(timeout=10, progress_interval=30)
    assert wakeup is not None
    assert "probe_exp_1" in wakeup
    assert "resume_delegation" in wakeup
    sup._thinker._process_delegation_response.assert_called_once_with(
        "[模型调用失败: Small model chat timeout]", "probe_exp_1", failed=True
    )

    prompt = sup._build_awakening_prompt(wakeup)
    assert "resume_delegation" in prompt
    assert "不要直接 delegate_task 从头重派" in prompt


async def test_fresh_delegate_task_without_resume_sees_blackboard_dialog_but_not_private_checkpoint(monkeypatch):
    """对比验证：全新 delegate_task 不加载旧私有工具链断点，但能从黑板看到近期对话记录。"""
    _stub_tools_and_gate(monkeypatch)
    bb = CognitiveBlackboard(session_id="sess_fresh", turn_id="t1")
    bb.write_thought("expert_tester_001", "expert", "上次已定位到 bug 在 foo.py", round_num=25)
    bb.set_resume_checkpoint("probe_exp_1", {
        "version": 2,
        "session_id": "sess_fresh",
        "delegation_id": "probe_exp_1",
        "messages": [
            {"role": "assistant", "content": None, "tool_calls": [{"id": "tc1", "name": "calc", "arguments": "{}"}]},
            {"role": "tool", "tool_call_id": "tc1", "content": "PRIVATE_TOOL_SECRET"},
        ],
    })

    # 全新 delegate_task 启动的专家不设 _resume_requested / _resume_from_delegation_id
    sent_log = []
    client = MagicMock()
    client.supports_native_tools = True
    client.max_tokens = 4096
    delattr(client, "chat_stream")

    async def _capture(messages, **kwargs):
        sent_log.append(list(messages))
        return ChatResponse(message=ChatMessage(role="assistant", content="完成"), finish_reason="stop")

    client.chat = _capture
    exp_fresh = _make_real_runner(
        model_id="expert_tester_003",
        tier="expert",
        role="tester",
        name="测试专家",
        bb=bb,
        session_id="sess_fresh",
        delegation_id="probe_exp_3",
        client=client,
    )
    exp_fresh._thinker = MagicMock()

    # 黑板切片能看到上次写到黑板的公开进展
    expert_slice = ContextSlicer().slice_for_expert(bb, task_description="全新任务")
    assert "上次已定位到 bug 在 foo.py" in expert_slice

    # 但发给 LLM 的 messages 不会自动注入旧任务的私有工具消息链
    await exp_fresh._generate_with_tools("你是测试专家", expert_slice, client)
    sent = sent_log[0]
    assert not any("PRIVATE_TOOL_SECRET" in str(m.content or "") for m in sent)
