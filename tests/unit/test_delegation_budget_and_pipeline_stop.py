"""Stage 4 (R7 会话级全局委托预算 + 流水线单角色上限与超时/取消发 probe_stopped) 证伪式回归测试。"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from modules.thinking.communication.addressing import return_bus_addr, runner_manager_channel
from modules.thinking.communication.interface import Message, MessageType
from modules.thinking.communication.message_bus import ModelMessageBus
from modules.thinking.core import model_runner as mr_mod
from modules.thinking.core.delegation_budget import (
    get_session_budget,
    max_pipeline_role_repeats,
    max_session_delegations,
    max_task_rework_depth,
)
from modules.thinking.core.delegation_port import DelegationResult
from modules.thinking.core.model_runner import ModelRunner, remove_runner_manager
from modules.thinking.core.workflow_checkpoint import WorkflowCheckpointManager
from modules.thinking.core.workflow_orchestration import (
    DelegationPipelineRunner,
    PipelineStep,
    validate_pipeline_steps,
)


def _make_runner(model_id: str, tier: str, role: str, session_id: str = "sess_bgt") -> ModelRunner:
    identity = SimpleNamespace(model_id=model_id, tier=tier, role=role)
    r = ModelRunner(model_instance=SimpleNamespace(identity=identity), blackboard=None, session_id=session_id)
    r.identity = identity
    r._task_id = "root_task_1"
    r._origin_task_id = "root_task_1"
    r._return_to_model_id = "orch_001"
    r._return_to_session_id = session_id
    return r


def test_budget_env_defaults_and_overrides(monkeypatch):
    """确认默认值为 32 / 8 / 2 且动态响应环境变量覆写与非法值防呆。"""
    monkeypatch.delenv("CORTEX_MAX_SESSION_DELEGATIONS", raising=False)
    monkeypatch.delenv("CORTEX_MAX_TASK_REWORK_DEPTH", raising=False)
    monkeypatch.delenv("CORTEX_MAX_PIPELINE_ROLE_REPEATS", raising=False)
    assert max_session_delegations() == 32
    assert max_task_rework_depth() == 8
    assert max_pipeline_role_repeats() == 2

    monkeypatch.setenv("CORTEX_MAX_SESSION_DELEGATIONS", "5")
    monkeypatch.setenv("CORTEX_MAX_TASK_REWORK_DEPTH", "2")
    monkeypatch.setenv("CORTEX_MAX_PIPELINE_ROLE_REPEATS", "not_int")
    assert max_session_delegations() == 5
    assert max_task_rework_depth() == 2
    assert max_pipeline_role_repeats() == 2


@pytest.mark.asyncio
async def test_cross_runner_global_budget_blocks_bypass_and_refunds_on_failure(monkeypatch):
    """证伪命题：换新主管 runner 或走 resume_delegation 不得绕过全局总委托/返工上限；派发失败须退还预算。"""
    monkeypatch.setenv("CORTEX_MAX_SESSION_DELEGATIONS", "3")
    monkeypatch.setenv("CORTEX_MAX_TASK_REWORK_DEPTH", "2")

    import modules.thinking.core.delegation_port as dp_mod
    from modules.thinking.cognition.blackboard import CognitiveBlackboard

    call_seq = {"n": 0}

    async def _fake_delegate(self, req):
        call_seq["n"] += 1
        if req.role == "bad_role":
            return DelegationResult(success=False, error="未知角色")
        pid = f"p_{call_seq['n']}"
        return DelegationResult(success=True, probe_id=pid, metadata={"probe_id": pid, "target_tier": "expert"})

    monkeypatch.setattr(dp_mod.ProbeDelegationAdapter, "delegate", _fake_delegate)

    sup_a = _make_runner("sup_a", "supervisor", "supervisor_code", session_id="sess_shared")
    sup_b = _make_runner("sup_b", "supervisor", "supervisor_code", session_id="sess_shared")
    sup_a._thinker = MagicMock()
    sup_b._thinker = MagicMock()

    def _tc(role: str, task: str):
        return SimpleNamespace(id="tc1", name="delegate_task", arguments=json.dumps({"role": role, "task": task, "wait_seconds": 30}))

    # 1) 失败派发必须退还预算且不写 5s 缓存
    out_fail = await sup_a._exec_delegate_tool_calls(delegate_calls=[_tc("bad_role", "t0")])
    assert "委托失败" in (out_fail or "")
    assert get_session_budget("sess_shared").snapshot()["total_delegations"] == 0

    # 2) 主管 A 首轮派活 1 次 + 5s 合并窗口重复调用（不双扣）
    assert await sup_a._exec_delegate_tool_calls(delegate_calls=[_tc("code_writer", "任务1")]) is None
    assert await sup_a._exec_delegate_tool_calls(delegate_calls=[_tc("code_writer", "任务1")]) is None
    assert get_session_budget("sess_shared").snapshot()["total_delegations"] == 1

    # 3) 换主管 B（全新 runner）继续对同一 origin_task 走 resume_delegation 返工 2 次（打满 rework=2、total=3）
    bb = CognitiveBlackboard(session_id="sess_shared", turn_id="t1")
    did = bb.write_delegation(
        "code_writer", "任务1", probe_id="p_orig",
        caller_model_id="sup_b", return_to_model_id="sup_b",
        return_to_session_id="sess_shared", origin_task_id="root_task_1",
    )
    sup_b.blackboard = bb
    assert "已继续委托" in await sup_b._handle_resume_delegation({"delegation_id": did})
    assert "已继续委托" in await sup_b._handle_resume_delegation({"delegation_id": did})
    # 第 3 次返工/新委托必被全局预算硬拦截
    blocked_resume = await sup_b._handle_resume_delegation({"delegation_id": did})
    assert "预算已耗尽" in blocked_resume
    blocked_deleg = await sup_a._exec_delegate_tool_calls(delegate_calls=[_tc("tester", "新任务")])
    assert "预算已耗尽" in (blocked_deleg or "")

    # 4) 会话移除只释放缓存，重建与跨会话续跑都必须保持同一根任务的消费。
    await remove_runner_manager("sess_shared")
    assert get_session_budget("sess_shared").snapshot()["total_delegations"] == 3
    assert not get_session_budget("sess_new").can_consume("root_task_1")[0]


def test_validate_pipeline_steps_rejects_excessive_role_repeats(monkeypatch):
    """证伪命题：同一角色在单条接力链中超过上限（默认 2 次）必须被拒绝。"""
    monkeypatch.setenv("CORTEX_MAX_PIPELINE_ROLE_REPEATS", "2")
    ok2, steps2, err2 = validate_pipeline_steps(
        [
            {"role": "code_writer", "task": "步1"},
            {"role": "code_writer", "task": "步2"},
        ],
        caller_tier="supervisor",
        exec_mode="edit",
    )
    assert ok2 is True, err2
    assert len(steps2) == 2

    ok3, steps3, err3 = validate_pipeline_steps(
        [
            {"role": "code_writer", "task": "步1"},
            {"role": "code_writer", "task": "步2"},
            {"role": "code_writer", "task": "步3"},
        ],
        caller_tier="supervisor",
        exec_mode="edit",
    )
    assert ok3 is False
    assert "重复次数超过上限" in err3
    assert steps3 == []


@pytest.mark.asyncio
async def test_pipeline_timeout_and_cancel_send_probe_stopped_once(tmp_path, monkeypatch):
    """证伪命题：接力步骤超时或流水线被外部取消时，必须向 runner_manager_channel 幂等发送 probe_stopped 终止孤儿下级。"""
    bus = ModelMessageBus()
    cp_mgr = WorkflowCheckpointManager(base_dir=tmp_path)

    class _HangingAdapter:
        def __init__(self, probe_id: str):
            self.probe_id = probe_id
            self.calls = 0

        async def delegate(self, req):
            self.calls += 1
            return DelegationResult(
                success=True,
                probe_id=self.probe_id,
                metadata={"probe_id": self.probe_id, "target_tier": "expert"},
            )

    # 1) 取消场景：同步 cancel() 后 run() 兜底发送 probe_stopped
    pipe = DelegationPipelineRunner(
        session_id="sess_pipe_stop",
        caller_model_id="large_primary",
        caller_tier="large",
        steps=[PipelineStep(role="code_writer", task="慢任务", wait_seconds=60, target_tier="expert", identity_key="code_writer")],
        delegation_adapter=_HangingAdapter("probe_hang_cancel"),
        bus=bus,
        checkpoint_mgr=cp_mgr,
    )
    task = pipe.start()
    await asyncio.sleep(0.05)
    pipe.cancel("用户中止")
    await asyncio.wait_for(task, timeout=2.0)

    mgr_msgs = await bus.receive(runner_manager_channel("sess_pipe_stop"), limit=10)
    stop_msgs = [m.content for m in mgr_msgs if isinstance(m.content, dict) and m.content.get("action") == "probe_stopped"]
    assert len(stop_msgs) == 1
    assert stop_msgs[0]["probe_id"] == "probe_hang_cancel"

    # 2) 步骤超时场景：超时立即发 probe_stopped
    pipe2 = DelegationPipelineRunner(
        session_id="sess_pipe_to",
        caller_model_id="large_primary",
        caller_tier="large",
        steps=[PipelineStep(role="code_writer", task="超时任务", wait_seconds=1, target_tier="expert", identity_key="code_writer")],
        delegation_adapter=_HangingAdapter("probe_hang_to"),
        bus=bus,
        checkpoint_mgr=cp_mgr,
    )
    # 加速时间，避免真等 31s
    base_ts = [1000.0]

    def _fast_time():
        base_ts[0] += 40.0
        return base_ts[0]

    with patch("modules.thinking.core.workflow_orchestration.time.time", side_effect=_fast_time):
        await pipe2.run()

    mgr_msgs2 = await bus.receive(runner_manager_channel("sess_pipe_to"), limit=10)
    stop_msgs2 = [m.content for m in mgr_msgs2 if isinstance(m.content, dict) and m.content.get("action") == "probe_stopped"]
    assert len(stop_msgs2) == 1
    assert stop_msgs2[0]["probe_id"] == "probe_hang_to"


@pytest.mark.asyncio
async def test_budget_exhausted_timeout_notification_hard_closes_without_resume_hint(monkeypatch):
    """证伪命题：预算耗尽后 _notify_timeout_to_parent() 必须无参发 failed=True + budget_exhausted=True，且父级唤醒提示禁止续跑。"""
    monkeypatch.setenv("CORTEX_MAX_SESSION_DELEGATIONS", "1")
    bus = ModelMessageBus()
    b = get_session_budget("sess_exh")
    ok, _, _ = b.try_consume_delegation("root_task_1", count=1)
    assert ok is True

    sup = _make_runner("sup_001", "supervisor", "supervisor_code", session_id="sess_exh")
    sup._delegation_id = "dlg_exh"
    with patch("modules.thinking.communication.interface.get_message_bus_port", return_value=bus):
        await sup._notify_timeout_to_parent()

    msgs = await bus.receive(return_bus_addr("orch_001", "sess_exh"), limit=5)
    assert len(msgs) == 1
    body = msgs[0].content
    assert body.get("failed") is True
    assert body.get("budget_exhausted") is True
    assert "timeout" not in body
    assert "resume_delegation" not in body["result"]

    # 父级收到预算耗尽反馈后，_build_awakening_prompt 即使有其他已完成结果也必须走硬收口分支
    large = _make_runner("orch_001", "large", "orchestrator", session_id="sess_exh")
    large._thinker = SimpleNamespace(_pending_delegations={"d_ok": {"status": "completed", "result_received": True}})
    prompt = large._build_awakening_prompt(
        "【主管执行失败 from sup_001】\nsource_tier=supervisor | delegation_id=dlg_exh | failed=True | budget_exhausted=True\n失败原因: 【预算已耗尽】"
    )
    assert "必须立即硬收口" in prompt
    assert "停止发起新的" in prompt
