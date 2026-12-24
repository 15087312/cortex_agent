"""证伪式回归测试：验证 PromptComposer 异常回退时保底注入安全、模式与验收规则。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import yaml

from config.settings import settings
from modules.thinking.core.model_runner import ModelRunner


def _make_stub_runner(tier: str = "large", personality: str = "我是原始人设内容"):
    r = ModelRunner.__new__(ModelRunner)
    r.identity = SimpleNamespace(
        model_id="test_large_001",
        tier=tier,
        role="orchestrator",
        name="总指挥",
        personality=personality,
    )
    r.tier = tier
    r.model_id = "test_large_001"
    r.session_id = "sess_fallback_test"
    r.blackboard = None
    r._active_skill = None
    r._active_skill_tool_rules = None
    r._include_system_history = False
    return r


def test_prompt_composer_failure_preserves_safety_mode_acceptance_and_personality(monkeypatch):
    """PromptComposer 抛异常时，回退结果仍含 base.yaml 安全规则、plan 模式约束、验收要求及原 personality。"""
    import config.prompts.composer as comp_mod

    class _BrokenComposer:
        def build_system(self, req):
            raise RuntimeError("yaml broken")

        def compose(self, *args, **kwargs):
            raise RuntimeError("yaml broken")

    monkeypatch.setattr(comp_mod, "PromptComposer", _BrokenComposer)
    monkeypatch.setattr(settings, "EXECUTION_MODE", "plan")

    runner = _make_stub_runner(tier="large", personality="保留原始人格_XYZ")
    result = runner._build_system_prompt_for_mode()

    assert "must_follow=True" in result
    assert "只读模式" in result or "plan" in result.lower()
    assert "禁止" in result
    assert "验收" in result
    assert "保留原始人格_XYZ" in result


def test_prompt_fallback_survives_yaml_loader_failure(monkeypatch):
    """连 YAML 加载器也抛异常时，仍返回硬编码最小安全与验收底线，且不抛未捕获异常。"""
    import config.prompts.composer as comp_mod

    class _BrokenComposer:
        def build_system(self, req):
            raise RuntimeError("composer broken")

    monkeypatch.setattr(comp_mod, "PromptComposer", _BrokenComposer)
    monkeypatch.setattr(yaml, "safe_load", MagicMock(side_effect=RuntimeError("yaml loader dead")))
    monkeypatch.setattr(settings, "EXECUTION_MODE", "plan")

    runner = _make_stub_runner(tier="expert", personality="专家原人格_ABC")
    result = runner._build_system_prompt_for_mode()

    assert "安全" in result
    assert "禁止" in result
    assert "plan" in result.lower() or "只读" in result
    assert "验收" in result
    assert "专家原人格_ABC" in result
