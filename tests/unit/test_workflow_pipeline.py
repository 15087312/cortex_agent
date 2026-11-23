"""跨模型串行接力工作流 (delegate_pipeline / DelegationPipelineRunner) 单元测试"""
import asyncio
import json
from unittest.mock import MagicMock

import pytest

from modules.thinking.communication.interface import Message, MessageType
from modules.thinking.communication.addressing import return_bus_addr
from modules.thinking.communication.message_bus import ModelMessageBus
from modules.thinking.core.delegation_port import DelegationResult
from modules.thinking.core.workflow_checkpoint import WorkflowCheckpointManager
from modules.thinking.core.workflow_orchestration import (
    DelegationPipelineRunner,
    PipelineStep,
    cancel_delegation_pipeline,
    validate_pipeline_steps,
)


class _ScriptedDelegationAdapter:
    """模拟 ProbeDelegationAdapter：记录下发的每步请求并按脚本自动回传 thinking_result。"""

    def __init__(self, bus: ModelMessageBus, step_outputs: dict):
        self.bus = bus
        self.step_outputs = step_outputs
        self.dispatched = []

    async def delegate(self, request):
        idx = len(self.dispatched)
        probe_id = f"probe_step_{idx}_{request.role}"
        self.dispatched.append((request, probe_id))
        outcome = self.step_outputs.get(request.role, {"result": f"{request.role} 完成"})

        async def _reply():
            await asyncio.sleep(0.01)
            if outcome.get("fail_delegate"):
                return
            payload = {
                "action": "thinking_result",
                "delegation_id": probe_id,
                "task_id": request.task_id,
                "source_model_id": outcome.get("model_id", f"{request.role}_001"),
                "source_tier": outcome.get("tier", "supervisor"),
                "source_role": request.role,
                "result": outcome.get("result", ""),
                "failed": outcome.get("failed", False),
                "timeout": outcome.get("timeout", False),
                "error": outcome.get("error", ""),
            }
            await self.bus.send(
                Message(
                    msg_type=MessageType.SYSTEM,
                    sender=payload["source_model_id"],
                    recipient=request.return_to_model_id,
                    content=payload,
                )
            )

        if outcome.get("fail_delegate"):
            return DelegationResult(success=False, error=outcome.get("error", "dispatch failed"))

        asyncio.create_task(_reply())
        return DelegationResult(
            success=True,
            probe_id=probe_id,
            metadata={"probe_id": probe_id, "task_id": request.task_id, "target_tier": outcome.get("tier", "supervisor")},
        )


@pytest.mark.asyncio
async def test_large_delegates_supervisor_handoff_pipeline(tmp_path):
    """总指挥预约 主管A → 主管B 接力：A 完成后不唤醒总指挥，直接交棒 B，B 完成后一次性唤醒总指挥"""
    bus = ModelMessageBus()
    cp_mgr = WorkflowCheckpointManager(base_dir=tmp_path / "cp")

    parent_wakeups = []
    await bus.subscribe(
        return_bus_addr("large_primary", "sess_pipe_001"),
        lambda _: parent_wakeups.append(1),
    )

    adapter = _ScriptedDelegationAdapter(
        bus,
        {
            "query_supervisor": {
                "model_id": "supervisor_query_001",
                "tier": "supervisor",
                "result": "调研结论：需修改 api/main.py 与 settings.py",
            },
            "code_supervisor": {
                "model_id": "supervisor_code_001",
                "tier": "supervisor",
                "result": "代码修改已完成并通过验证",
            },
        },
    )

    steps = [
        PipelineStep(role="query_supervisor", task="调研需要改动哪些文件", wait_seconds=30, target_tier="supervisor", identity_key="query_supervisor"),
        PipelineStep(role="code_supervisor", task="根据调研结果完成修改", wait_seconds=30, target_tier="supervisor", identity_key="code_supervisor"),
    ]
    runner = DelegationPipelineRunner(
        session_id="sess_pipe_001",
        caller_model_id="large_primary",
        caller_tier="large",
        steps=steps,
        delegation_adapter=adapter,
        bus=bus,
        checkpoint_mgr=cp_mgr,
    )

    report = await runner.run()

    # 1. 两个主管按顺序各被调用一次，且回传目标均指向 pipeline 内部邮箱（不直接唤醒总指挥）
    assert len(adapter.dispatched) == 2
    req0, _ = adapter.dispatched[0]
    req1, _ = adapter.dispatched[1]
    assert req0.role == "query_supervisor"
    assert req0.return_to_model_id == runner.mailbox_id
    assert req1.role == "code_supervisor"
    assert req1.return_to_model_id == runner.mailbox_id
    # 2. 主管B 自动拿到了主管A 的产出内容
    assert "调研结论：需修改 api/main.py 与 settings.py" in req1.task
    assert "根据调研结果完成修改" in req1.task
    # 3. 总指挥仅被唤醒一次，并收到包含两步产出的最终报告
    assert len(parent_wakeups) == 1
    parent_msgs = await bus.receive(return_bus_addr("large_primary", "sess_pipe_001"), limit=10)
    assert len(parent_msgs) == 1
    msg_body = parent_msgs[0].content
    assert msg_body["action"] == "thinking_result"
    assert msg_body["delegation_id"] == runner.pipeline_id
    assert msg_body["pipeline_completed"] is True
    assert "接力工作流全部完成" in report
    assert "调研结论：需修改 api/main.py 与 settings.py" in msg_body["result"]
    assert "代码修改已完成并通过验证" in msg_body["result"]


@pytest.mark.asyncio
async def test_supervisor_delegates_three_experts_handoff_pipeline(tmp_path):
    """主管预约 3 名专家接力（实现 → 审查 → 测试）：前两步不唤醒主管，最后一步看到前序摘要与上一步产出"""
    bus = ModelMessageBus()
    cp_mgr = WorkflowCheckpointManager(base_dir=tmp_path / "cp")

    adapter = _ScriptedDelegationAdapter(
        bus,
        {
            "code_writer": {"model_id": "expert_writer_001", "tier": "expert", "result": "已实现新功能模块 foo.py"},
            "code_reviewer": {"model_id": "expert_reviewer_001", "tier": "expert", "result": "审查通过，无高危缺陷"},
            "tester": {"model_id": "expert_tester_001", "tier": "expert", "result": "12 项单测全部通过"},
        },
    )

    ok, norm_steps, err = validate_pipeline_steps(
        [
            {"role": "code_writer", "task": "实现 foo.py", "wait_seconds": 30},
            {"role": "code_reviewer", "task": "审查 foo.py", "wait_seconds": 30},
            {"role": "tester", "task": "为 foo.py 编写并运行测试", "wait_seconds": 30},
        ],
        caller_tier="supervisor",
        exec_mode="edit",
    )
    assert ok is True, err
    assert len(norm_steps) == 3

    runner = DelegationPipelineRunner(
        session_id="sess_pipe_002",
        caller_model_id="supervisor_code_001",
        caller_tier="supervisor",
        steps=norm_steps,
        delegation_adapter=adapter,
        bus=bus,
        checkpoint_mgr=cp_mgr,
    )
    await runner.run()

    assert len(adapter.dispatched) == 3
    req2, _ = adapter.dispatched[2]
    assert "已实现新功能模块 foo.py" in req2.task  # 更早步骤摘要
    assert "审查通过，无高危缺陷" in req2.task     # 上一步完整产出

    sv_msgs = await bus.receive(return_bus_addr("supervisor_code_001", "sess_pipe_002"), limit=10)
    assert len(sv_msgs) == 1
    assert "12 项单测全部通过" in sv_msgs[0].content["result"]


@pytest.mark.asyncio
async def test_pipeline_abort_on_error_stops_remaining_steps(tmp_path):
    """默认 on_error=abort_and_report：Step 1 失败时不再启动 Step 2，立刻回传上级"""
    bus = ModelMessageBus()
    cp_mgr = WorkflowCheckpointManager(base_dir=tmp_path / "cp")

    adapter = _ScriptedDelegationAdapter(
        bus,
        {
            "query_supervisor": {
                "model_id": "supervisor_query_001",
                "tier": "supervisor",
                "failed": True,
                "error": "网络连接失败",
                "result": "无法访问外部源",
            },
            "code_supervisor": {"model_id": "supervisor_code_001", "tier": "supervisor", "result": "不应执行"},
        },
    )
    steps = [
        PipelineStep(role="query_supervisor", task="查询", wait_seconds=10, target_tier="supervisor", identity_key="query_supervisor"),
        PipelineStep(role="code_supervisor", task="写代码", wait_seconds=10, target_tier="supervisor", identity_key="code_supervisor"),
    ]
    runner = DelegationPipelineRunner(
        session_id="sess_pipe_err",
        caller_model_id="large_primary",
        caller_tier="large",
        steps=steps,
        on_error="abort_and_report",
        delegation_adapter=adapter,
        bus=bus,
        checkpoint_mgr=cp_mgr,
    )
    report = await runner.run()

    assert len(adapter.dispatched) == 1
    assert "接力工作流中途终止" in report
    assert "网络连接失败" in report
    msgs = await bus.receive(return_bus_addr("large_primary", "sess_pipe_err"), limit=10)
    assert len(msgs) == 1
    assert msgs[0].content["pipeline_completed"] is False


@pytest.mark.asyncio
async def test_pipeline_continue_on_error_runs_next_step(tmp_path):
    """on_error=continue：Step 1 失败后仍带着报错上下文进入 Step 2"""
    bus = ModelMessageBus()
    cp_mgr = WorkflowCheckpointManager(base_dir=tmp_path / "cp")

    adapter = _ScriptedDelegationAdapter(
        bus,
        {
            "query_supervisor": {"failed": True, "error": "部分资料缺失", "result": "局部结果"},
            "code_supervisor": {"result": "已基于兜底方案完成代码"},
        },
    )
    steps = [
        PipelineStep(role="query_supervisor", task="查询", wait_seconds=10, target_tier="supervisor", identity_key="query_supervisor"),
        PipelineStep(role="code_supervisor", task="写代码", wait_seconds=10, target_tier="supervisor", identity_key="code_supervisor"),
    ]
    runner = DelegationPipelineRunner(
        session_id="sess_pipe_cont",
        caller_model_id="large_primary",
        caller_tier="large",
        steps=steps,
        on_error="continue",
        delegation_adapter=adapter,
        bus=bus,
        checkpoint_mgr=cp_mgr,
    )
    report = await runner.run()
    assert len(adapter.dispatched) == 2
    assert "已基于兜底方案完成代码" in report


def test_validate_pipeline_permissions_and_plan_mode():
    """权限与安全预检：主管不能预约其他主管；plan 模式拦截写操作；控制工具按层级可见"""
    # 1. 主管越权预约主管 → 拒绝
    ok, _, err = validate_pipeline_steps(
        [{"role": "code_supervisor", "task": "做工程", "wait_seconds": 60}],
        caller_tier="supervisor",
        exec_mode="edit",
    )
    assert ok is False
    assert "权限" in err or "不能" in err

    # 2. plan 模式写操作关键词拦截
    import modules.security_system.tool_security_gate  # noqa: F401
    ok2, _, err2 = validate_pipeline_steps(
        [
            {"role": "query_supervisor", "task": "查看目录结构", "wait_seconds": 30},
            {"role": "code_supervisor", "task": "删除文件并修改文件", "wait_seconds": 60},
        ],
        caller_tier="large",
        exec_mode="plan",
    )
    assert ok2 is False
    assert "plan 模式" in err2

    # 3. 角色不存在拒绝
    ok3, _, err3 = validate_pipeline_steps(
        [{"role": "nonexistent_role_xyz", "task": "干活"}],
        caller_tier="large",
    )
    assert ok3 is False
    assert "不存在" in err3

    # 4. 控制工具可见性：large 与 supervisor 可见，expert 不可见
    from modules.security_system.tool_permission_controller import ToolPermissionController
    tpc = ToolPermissionController()
    large_names = {t["function"]["name"] for t in tpc.get_control_tools("large", "agent", True)}
    sup_names = {t["function"]["name"] for t in tpc.get_control_tools("supervisor", "agent", True)}
    exp_names = {t["function"]["name"] for t in tpc.get_control_tools("expert", "agent", True)}
    assert "delegate_pipeline" in large_names
    assert "delegate_pipeline" in sup_names
    assert "delegate_pipeline" not in exp_names


@pytest.mark.asyncio
async def test_pipeline_cancel(tmp_path):
    """cancel_delegation_pipeline 可中止等待中的接力工作流并释放活跃登记"""
    bus = ModelMessageBus()
    cp_mgr = WorkflowCheckpointManager(base_dir=tmp_path / "cp")

    class _HangingAdapter:
        async def delegate(self, request):
            return DelegationResult(success=True, probe_id="probe_hang_1", metadata={"probe_id": "probe_hang_1"})

    steps = [
        PipelineStep(role="query_supervisor", task="慢任务", wait_seconds=60, target_tier="supervisor", identity_key="query_supervisor"),
    ]
    runner = DelegationPipelineRunner(
        session_id="sess_pipe_cancel",
        caller_model_id="large_primary",
        caller_tier="large",
        steps=steps,
        delegation_adapter=_HangingAdapter(),
        bus=bus,
        checkpoint_mgr=cp_mgr,
    )
    task = runner.start()
    await asyncio.sleep(0.05)
    assert cancel_delegation_pipeline(runner.pipeline_id, reason="测试中止") is True
    await asyncio.wait_for(task, timeout=2.0)
    assert cancel_delegation_pipeline(runner.pipeline_id) is False


@pytest.mark.asyncio
async def test_model_runner_executes_delegate_pipeline_tool(monkeypatch):
    """ModelRunner._execute_react_turn_tools 调用 delegate_pipeline 时预检、启动并挂起等待"""
    from infra.model.base_model import ToolCall
    from modules.thinking.core.model_runner import ModelRunner
    import modules.thinking.core.workflow_orchestration as wo_mod

    started = {}

    class _FakePipeRunner:
        pipeline_id = "pipeline_mock_01"
        role_chain = "query_supervisor → code_supervisor"

    def _fake_start(**kwargs):
        started.update(kwargs)
        return _FakePipeRunner()

    monkeypatch.setattr(wo_mod, "start_delegation_pipeline", _fake_start)

    runner = ModelRunner.__new__(ModelRunner)
    runner.model_id = "large_primary"
    runner.tier = "large"
    runner.session_id = "sess_mr_pipe"
    runner._return_to_session_id = "sess_mr_pipe"
    runner._task_id = "task_mr_01"
    runner._delegation_id = ""
    runner._origin_task_id = "task_mr_01"
    runner._status = "thinking"
    runner._status_detail = ""
    runner._thinker = MagicMock()
    runner.blackboard = None
    runner._record_delegation_chain = MagicMock()

    tc = ToolCall(
        id="call_pipe_1",
        name="delegate_pipeline",
        arguments=json.dumps({
            "steps": [
                {"role": "query_supervisor", "task": "调研接口现状", "wait_seconds": 60},
                {"role": "code_supervisor", "task": "按调研结果改代码", "wait_seconds": 120},
            ],
            "on_error": "abort_and_report",
        }),
    )

    ret = await runner._execute_react_turn_tools(
        messages=[],
        content="",
        turn=0,
        mcp=MagicMock(),
        query_calls=[],
        control_calls=[],
        delegate_calls=[tc],
        role_calls=[],
        normal_calls=[],
        expert_errors=[],
    )

    assert "预约接力流水线" in ret
    assert "query_supervisor → code_supervisor" in ret
    assert runner._status == "waiting_delegation"
    assert started["caller_model_id"] == "large_primary"
    assert len(started["steps"]) == 2
    runner._thinker.record_delegation.assert_called_once()
    runner._record_delegation_chain.assert_called_once()

