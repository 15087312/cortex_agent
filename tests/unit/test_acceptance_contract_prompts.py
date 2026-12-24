"""证伪式回归测试：验证总指挥与项目主管的检查/验收责任契约与轮次预算。

试图证伪的命题：
- 项目主管（supervisor）或总指挥（large/orchestrator）在真实组装后的 system prompt、
  任务契约、首次增强提示词或控制工具 schema 中仍缺少「未达标严禁结束/须返工或调检查验收专家或亲自验收」约束；
- 项目主管仍受限于 max_rounds=3，导致无法完成「委托→等待→检查→返工/验收→提交」闭环；
- 旧版提前交差引导语（“即使还有待处理的委托，如果已收到结果也应该汇总并展示”）仍残留在提示词中。
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import yaml


def test_roles_and_base_yaml_include_four_stage_acceptance_obligation():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    roles_data = yaml.safe_load((root / "config" / "prompts" / "roles.yaml").read_text(encoding="utf-8"))
    base_data = yaml.safe_load((root / "config" / "prompts" / "base.yaml").read_text(encoding="utf-8"))

    # 主管三角色必须升级为四阶段且具备结果验收职责
    for sup_key in ("code_supervisor", "query_supervisor", "creative_supervisor"):
        sup = roles_data["roles"][sup_key]
        assert "四阶段" in sup["personality"]
        assert "检查与验收" in sup["personality"]
        assert "结果验收" in sup["expertise"]

    # 总指挥必须具备最终交付验收职责，未达标不得提交
    orch = roles_data["roles"]["orchestrator"]
    assert "交付验收" in orch["expertise"]
    assert "禁止结束或提交" in orch["personality"]

    # supervisor_phases 必须包含第 4 阶段「检查与验收」
    phases = base_data["supervisor_phases"]
    assert 4 in phases
    assert "检查与验收" in phases[4]


def test_prompt_composer_injects_acceptance_gates_for_supervisor_and_large():
    from config.prompts.composer import PromptComposer, PromptRequest
    from config.prompts.loader import get_loader

    loader = get_loader()
    loader.reload("base")
    loader.reload("roles")
    composer = PromptComposer()

    large_prompt = composer.build_system(PromptRequest(tier="large", role="orchestrator", mode="edit"))
    assert "终审验收义务" in large_prompt
    assert "再次呼叫对应主管" in large_prompt
    assert "code_reviewer" in large_prompt
    assert "亲自验收" in large_prompt

    for sup_role in ("code_supervisor", "query_supervisor", "creative_supervisor"):
        sup_prompt = composer.build_system(PromptRequest(tier="supervisor", role=sup_role, mode="edit"))
        assert "责任与验收义务" in sup_prompt
        assert "返工" in sup_prompt
        assert "亲自核验" in sup_prompt
        assert "严禁未经核验直接转发" in sup_prompt


def test_task_contract_enhancement_prompt_and_continue_tool_enforce_acceptance():
    from modules.thinking.core.control_tools import CONTINUE_THINKING_TOOL, ThinkingTaskContext
    from modules.thinking.core.model_runner import _TASK_ENHANCEMENT_PROMPT
    from modules.thinking.core.workflow_thinker import WorkflowThinker

    # 不得再残留诱导“有待处理委托也提前汇总交差”的旧文案
    assert "即使还有待处理的委托，如果已收到结果也应该汇总并展示" not in _TASK_ENHANCEMENT_PROMPT
    assert "未达标严禁结束或提交" in _TASK_ENHANCEMENT_PROMPT
    assert "验收" in CONTINUE_THINKING_TOOL["function"]["description"]

    for tier, expected_markers in (
        ("supervisor", ("检查与验收义务", "结束门禁", "code_reviewer", "亲自核验")),
        ("large", ("总指挥终审验收门禁", "再次呼叫对应主管", "code_reviewer", "亲自验收")),
    ):
        thinker = WorkflowThinker(
            think_fn=MagicMock(),
            tier=tier,
            model_id=f"test_{tier}",
            session_id="sess_accept_test",
        )
        ctx = ThinkingTaskContext(
            task_id="t_acc_1",
            loop_goal="验证验收门禁",
            origin_model_id="large_primary",
            return_to_model_id="large_primary",
            caller_tier=tier,
        )
        contract = thinker._build_task_contract_section(ctx)
        for marker in expected_markers:
            assert marker in contract, f"tier={tier} 契约缺失关键字: {marker}"


@pytest.mark.asyncio
async def test_model_runner_supervisor_has_enough_rounds_for_acceptance_loop(monkeypatch):
    from modules.thinking.core.model_runner import ModelRunner

    captured = {}

    class _SpyThinker:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self._running = False
            self._pending_delegations = {}

        async def continuous_think(self, task_desc):
            captured["task_desc"] = task_desc
            captured["runner"]._running = False
            return []

    monkeypatch.setattr("modules.thinking.core.workflow_thinker.WorkflowThinker", _SpyThinker)

    async def _noop(self):
        return None

    monkeypatch.setattr(ModelRunner, "_write_final_result", _noop)

    fake_instance = MagicMock()
    fake_instance.identity.model_id = "supervisor_code_001"
    fake_instance.identity.tier = "supervisor"
    fake_instance.identity.role = "code_supervisor"
    runner = ModelRunner(
        model_instance=fake_instance,
        blackboard=MagicMock(),
        session_id="sess_rounds",
    )
    captured["runner"] = runner
    runner._task_description = "实现并验收功能"
    runner._running = True
    await runner._think_loop()

    assert captured["max_rounds"] >= 6
    assert "未达标严禁结束或提交" in captured["task_desc"]
    assert "即使还有待处理的委托，如果已收到结果也应该汇总并展示" not in captured["task_desc"]

    # 反向核对：专家仍保持单轮职责（max_rounds == 1），不受主管扩容影响
    expert_instance = MagicMock()
    expert_instance.identity.model_id = "expert_reviewer_001"
    expert_instance.identity.tier = "expert"
    expert_instance.identity.role = "code_reviewer"
    expert_runner = ModelRunner(
        model_instance=expert_instance,
        blackboard=MagicMock(),
        session_id="sess_rounds_exp",
    )
    captured.clear()
    captured["runner"] = expert_runner
    expert_runner._task_description = "审查改动"
    expert_runner._running = True
    await expert_runner._think_loop()
    assert captured["max_rounds"] == 1


def test_prompt_composer_injects_supervisor_phases_only_for_supervisor_and_from_yaml(monkeypatch):
    """证伪式测试：supervisor_phases 必须真正由 PromptComposer 从 base.yaml 注入且仅对 supervisor 生效。"""
    from config.prompts.composer import PromptComposer, PromptRequest
    from config.prompts.loader import get_loader

    loader = get_loader()
    loader.reload("base")
    loader.reload("roles")
    composer = PromptComposer()

    sup_prompt = composer.build_system(
        PromptRequest(tier="supervisor", role="code_supervisor", mode="edit")
    )
    assert "【主管执行阶段】" in sup_prompt
    idx_1 = sup_prompt.index("【阶段：目标分析】")
    idx_2 = sup_prompt.index("【阶段：规划与委托】")
    idx_3 = sup_prompt.index("【阶段：等待结果】")
    idx_4 = sup_prompt.index("【阶段：检查与验收】")
    assert idx_1 < idx_2 < idx_3 < idx_4

    # 反向对照：large 与 expert 不得注入【主管执行阶段】
    large_prompt = composer.build_system(
        PromptRequest(tier="large", role="orchestrator", mode="edit")
    )
    expert_prompt = composer.build_system(
        PromptRequest(tier="expert", role="code_writer", mode="edit")
    )
    assert "【主管执行阶段】" not in large_prompt
    assert "【主管执行阶段】" not in expert_prompt

    # 证伪硬编码：覆盖 loader 返回的 supervisor_phases，输出必须随之变化且按数字升序排列
    orig_load = composer._loader.load

    def _patched_load(name: str):
        data = dict(orig_load(name) or {})
        if name == "base":
            data["supervisor_phases"] = {
                2: "【自定义阶段二】派发任务",
                1: "【自定义阶段一】拆解验收",
            }
        return data

    monkeypatch.setattr(composer._loader, "load", _patched_load)
    custom_prompt = composer.build_system(
        PromptRequest(tier="supervisor", role="code_supervisor", mode="edit")
    )
    assert "【主管执行阶段】" in custom_prompt
    assert "【自定义阶段一】拆解验收" in custom_prompt
    assert "【自定义阶段二】派发任务" in custom_prompt
    assert custom_prompt.index("【自定义阶段一】拆解验收") < custom_prompt.index("【自定义阶段二】派发任务")
    assert "【阶段：目标分析】" not in custom_prompt

