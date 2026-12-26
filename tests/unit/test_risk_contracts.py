"""Risk 模式契约校验、配置存储与三模式路由单元测试（T01/T13）。"""
import pytest
from pydantic import ValidationError

from config.settings import Settings
from modules.thinking import chat_gateway
from modules.thinking.risk.config_store import (
    ConfigVersionConflictError,
    RiskConfigStore,
)
from modules.thinking.risk.contracts import RiskSettingsModel


class TestRiskSettingsValidation:
    def test_defaults_valid_and_estimate_matches_spec(self):
        cfg = RiskSettingsModel()
        est = cfg.estimate_calls()
        # 4 轮、2 名主管：1 + 4*(2+1) = 13 次基础讨论 + 1 收尾 + 24 私聊 = 38
        assert est["base_discussion_calls"] == 13
        assert est["reserve_final_calls"] == 1
        assert est["max_private_calls"] == 48
        assert est["estimated_total_upper"] == 62
        assert est["headroom_after_base"] == 34
        assert cfg.board_tokens == 50000
        assert cfg.max_total_tokens == 1000000
        assert cfg.private_retention_days == 7

    def test_token_caps_and_retention_boundaries(self):
        # 边界合法值
        cfg = RiskSettingsModel(
            board_tokens=500000,
            memory_tokens=200000,
            max_total_tokens=20000000,
            private_retention_days=-1,
        )
        assert cfg.board_tokens == 500000
        assert cfg.memory_tokens == 200000
        assert cfg.max_total_tokens == 20000000
        assert cfg.private_retention_days == -1

        for valid_days in (-1, 0, 1, 45, 3650):
            assert RiskSettingsModel(private_retention_days=valid_days).private_retention_days == valid_days

        # 证伪越界与布尔伪装
        for bad_kwargs in (
            {"board_tokens": 500001},
            {"memory_tokens": 200001},
            {"max_total_tokens": 20000001},
            {"private_retention_days": -2},
            {"private_retention_days": 3651},
            {"private_retention_days": True},
            {"private_retention_days": False},
        ):
            with pytest.raises(ValidationError):
                RiskSettingsModel(**bad_kwargs)

    def test_rejects_bool_as_number(self):
        with pytest.raises(ValidationError):
            RiskSettingsModel(rounds=True)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            RiskSettingsModel(recall_threshold=False)  # type: ignore[arg-type]

    def test_rejects_non_finite_float(self):
        with pytest.raises(ValidationError):
            RiskSettingsModel(recall_threshold=float("nan"))
        with pytest.raises(ValidationError):
            RiskSettingsModel(recall_threshold=float("inf"))

    def test_rejects_unknown_fields(self):
        with pytest.raises(ValidationError):
            RiskSettingsModel(unknown_field=123)  # type: ignore[call-arg]

    def test_rejects_invalid_enums_and_combinations(self):
        with pytest.raises(ValidationError):
            RiskSettingsModel(round_policy="invalid")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            RiskSettingsModel(round_policy="adaptive", rounds=3, min_rounds=4)
        with pytest.raises(ValidationError):
            RiskSettingsModel(round_policy="fixed", rounds=3, min_rounds=4)
        # 兼容旧调用：固定模式未显式传 min_rounds 且 rounds=1 时自动收窄 min_rounds=1
        assert RiskSettingsModel(round_policy="fixed", rounds=1).min_rounds == 1
        with pytest.raises(ValidationError):
            RiskSettingsModel(recall_candidates=10, recall_items=11)
        # 固定 20 轮、2 名主管基础需要 1 + 20*3 + 1 = 62 次，48 次预算必须拒绝
        with pytest.raises(ValidationError, match="不足以覆盖最低必需调用量"):
            RiskSettingsModel(round_policy="fixed", rounds=20, max_supervisors=2, max_model_calls=48)

    def test_effective_limits_cascade_from_parent_toggles(self):
        cfg = RiskSettingsModel(
            private_enabled=False,
            wake_supervisor_on_dm=True,
            supervisor_autonomy=True,
            allow_autonomous_expert_delegation=True,
            deep_recall="on",
        )
        eff = cfg.effective_limits(private_isolation_ok=True, deep_recall_ok=False)
        assert eff["private_enabled"] is False
        assert eff["wake_supervisor_on_dm"] is False
        assert eff["supervisor_autonomy"] is False
        assert eff["allow_autonomous_expert_delegation"] is False
        assert eff["deep_recall"] == "off"


class TestRiskConfigStore:
    def test_atomic_save_and_version_conflict(self, tmp_path):
        store = RiskConfigStore(path=tmp_path / "risk_settings.json")
        v0, cfg0 = store.get()
        assert v0 == 0
        assert cfg0.rounds == 4

        v1, cfg1 = store.save({"rounds": 6, "max_model_calls": 60}, expected_version=0)
        assert v1 == 1
        assert cfg1.rounds == 6

        with pytest.raises(ConfigVersionConflictError):
            store.save({"rounds": 2}, expected_version=0)

        # 新实例从磁盘恢复
        store2 = RiskConfigStore(path=tmp_path / "risk_settings.json")
        v_reloaded, cfg_reloaded = store2.get()
        assert v_reloaded == 1
        assert cfg_reloaded.rounds == 6


class TestCortexModeThreeWayRouting:
    def test_settings_validator_normalizes_and_rejects_unknown(self):
        assert Settings.validate_cortex_mode("agent") == "agent"
        assert Settings.validate_cortex_mode("risk") == "risk"
        assert Settings.validate_cortex_mode("RISK") == "risk"
        assert Settings.validate_cortex_mode("chatonly") == "chatonly"
        assert Settings.validate_cortex_mode("chat_only") == "chatonly"
        assert Settings.validate_cortex_mode("chat-only") == "chatonly"
        with pytest.raises(ValueError, match="CORTEX_MODE"):
            Settings.validate_cortex_mode("unknown_mode")

    def test_gateway_resolve_mode_handles_all_three_modes(self, monkeypatch):
        monkeypatch.setenv("CORTEX_MODE", "risk")
        assert chat_gateway._resolve_mode() == "risk"
        monkeypatch.setenv("CORTEX_MODE", "chat-only")
        assert chat_gateway._resolve_mode() == "chatonly"
        monkeypatch.setenv("CORTEX_MODE", "agent")
        assert chat_gateway._resolve_mode() == "agent"
