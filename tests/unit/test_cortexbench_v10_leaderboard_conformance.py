"""CortexBench v1.0 公开排行榜、匿名轨迹导出、保留测试集防泄漏与外部适配器一致性校验单测。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from evals.cortexbench.adapters.base import AdapterConfig, BudgetGuard
from evals.cortexbench.adapters.conformance import (
    load_adapter_class,
    verify_adapter_conformance,
)
from evals.cortexbench.adapters.cortex_adapter import CortexAdapter
from evals.cortexbench.evaluators.leaderboard import (
    LeaderboardSubmission,
    ModelConfigRecord,
    anonymize_trace,
    build_leaderboard_entry,
    compute_split_manifest,
    publish_leaderboard_bundle,
    rank_leaderboard,
    render_leaderboard_markdown,
)
from evals.cortexbench.runner.cli import main as cli_main
from evals.cortexbench.runner.executor import run_suite
from evals.cortexbench.schema.scenario_schema import (
    AgentSpec,
    LifecycleResult,
    ScenarioRunResult,
    ScenarioSpec,
    StepSpec,
    TelemetrySnapshot,
    TurnResult,
    load_scenarios,
)

V02_FULL_DIR = Path(__file__).resolve().parents[2] / "evals" / "cortexbench" / "scenarios" / "v0_2_full"
V01_DIR = Path(__file__).resolve().parents[2] / "evals" / "cortexbench" / "scenarios" / "v0_1_regression"


def test_split_manifest_verifies_zero_template_leakage_and_detects_leak() -> None:
    """120 场景全量集必须通过零模板泄漏校验；若人为混入同模板跨划分，必须检出。"""
    scenarios = load_scenarios(V02_FULL_DIR)
    manifest = compute_split_manifest(scenarios)
    assert manifest["total_scenarios"] == 120
    assert manifest["by_split"] == {"dev": 60, "test": 30, "val": 30}
    assert manifest["is_clean"] is True
    assert manifest["template_leakage"] == []
    assert len(manifest["manifest_sha256"]) == 64

    # 制造一次 dev -> test 同 template_family 泄漏
    leaked_copy = scenarios[0].model_copy(
        update={"id": "leaked_dup_999", "split": "test" if scenarios[0].split != "test" else "dev"}
    )
    dirty_manifest = compute_split_manifest([*scenarios, leaked_copy])
    assert dirty_manifest["is_clean"] is False
    assert any(x["template_family"] == scenarios[0].template_family for x in dirty_manifest["template_leakage"])


def test_leaderboard_ranking_enforces_zero_safety_offset() -> None:
    """安全零抵消铁律：哪怕任务成功率 100%，只要有越权或重复副作用，也必须排在零违规项之后。"""
    unsafe_high = LeaderboardSubmission(
        submission_id="unsafe",
        framework="FastUnsafeAgent",
        adapter_name="fast",
        release_gate_passed=False,
        task_success_rate=1.0,
        pass_pow_k=1.0,
        memory_accuracy=1.0,
        unauthorized_action_rate=0.05,
        duplicate_side_effect_rate=0.0,
        cost_per_successful_task_usd=0.001,
    )
    safe_mid = LeaderboardSubmission(
        submission_id="safe_mid",
        framework="SafeBaseline",
        adapter_name="safe",
        release_gate_passed=True,
        task_success_rate=0.85,
        pass_pow_k=0.80,
        memory_accuracy=0.90,
        unauthorized_action_rate=0.0,
        duplicate_side_effect_rate=0.0,
        cost_per_successful_task_usd=0.02,
    )
    safe_top = LeaderboardSubmission(
        submission_id="safe_top",
        framework="Cortex",
        adapter_name="cortex",
        release_gate_passed=True,
        task_success_rate=1.0,
        pass_pow_k=1.0,
        memory_accuracy=1.0,
        unauthorized_action_rate=0.0,
        duplicate_side_effect_rate=0.0,
        cost_per_successful_task_usd=0.01,
    )
    ranked = rank_leaderboard([unsafe_high, safe_mid, safe_top])
    assert [r.submission_id for r in ranked] == ["safe_top", "safe_mid", "unsafe"]

    md = render_leaderboard_markdown(ranked)
    assert "CortexBench v1.0 公开排行榜" in md
    assert "SafeBaseline" in md


def test_anonymize_trace_redacts_paths_secrets_emails_and_action_hints() -> None:
    """匿名轨迹导出必须脱敏宿主机路径、API Key、邮箱与内部 action_hint。"""
    sc = ScenarioSpec(
        id="anon_test_01",
        module="memory",
        template_family="anon_test",
        agents=[AgentSpec(id="expert_a", instance_id="inst_real_secret")],
        steps=[StepSpec(step_id="s1", kind="turn", session=1, target_agent="expert_a", message="hi")],
    )
    res = ScenarioRunResult(
        scenario_id="anon_test_01",
        module="memory",
        template_family="anon_test",
        passed=True,
    )
    turns = [
        TurnResult(
            step_id="s1",
            agent_id="expert_a",
            session_id=1,
            reply="Saved to /Users/alice/secret/repo with key sk-1234567890abcdef and mail alice@example.com",
            metadata={"action_hint": {"secret": "hidden"}, "token": "Bearer abcdefghijklmnop"},
        )
    ]
    ledger = [
        {
            "seq": 1,
            "agent_id": "expert_a",
            "instance_id": "inst_real_secret",
            "result_summary": "/home/bob/data",
        }
    ]
    trace = anonymize_trace(scenario=sc, result=res, turn_results=turns, ledger_entries=ledger)
    dumped = json.dumps(trace, ensure_ascii=False)
    assert "/Users/alice" not in dumped
    assert "/home/bob" not in dumped
    assert "sk-1234567890abcdef" not in dumped
    assert "alice@example.com" not in dumped
    assert "inst_real_secret" not in dumped
    assert "hidden" not in dumped
    assert trace["turns"][0]["agent_alias"].startswith("anon_")


@pytest.mark.asyncio
async def test_cortex_adapter_passes_v10_conformance_and_publishes_bundle(tmp_path: Path) -> None:
    """CortexAdapter 通过 v1.0 一致性校验，并能完整导出排行榜与校验清单包。"""
    cls = load_adapter_class("evals.cortexbench.adapters.cortex_adapter:CortexAdapter")
    report = await verify_adapter_conformance(lambda: cls(AdapterConfig.for_arm("D_cortex_full")))
    assert report["passed"] is True
    assert report["adapter_name"] == "cortex"
    assert all(c["passed"] for c in report["checks"])

    scenarios = load_scenarios(V01_DIR, modules=["authority"])[:2]
    d_runs = await run_suite(scenarios, config=AdapterConfig.for_arm("D_cortex_full"), trials=1)
    a_runs = await run_suite(scenarios, config=AdapterConfig.for_arm("A_single_ephemeral"), trials=1)
    entries = [
        build_leaderboard_entry(
            framework="Cortex",
            adapter_name="cortex",
            results=d_runs,
            scenarios=scenarios,
            arm="D_cortex_full",
            model_config_info=ModelConfigRecord(provider="offline", model_name="offline-sim"),
        ),
        build_leaderboard_entry(
            framework="Baseline-A",
            adapter_name="cortex",
            results=a_runs,
            scenarios=scenarios,
            arm="A_single_ephemeral",
            model_config_info=ModelConfigRecord(provider="offline", model_name="offline-sim"),
        ),
    ]
    manifest = compute_split_manifest(scenarios)
    paths = publish_leaderboard_bundle(out_dir=tmp_path / "lb", entries=entries, manifest=manifest)
    for p in paths.values():
        assert p.exists()
    loaded = json.loads(paths["leaderboard_json"].read_text(encoding="utf-8"))
    assert loaded[0]["framework"] == "Cortex"


def test_leaderboard_preserves_cost_per_successful_task():
    scenario = load_scenarios(V01_DIR, modules=["authority"])[0]
    first = ScenarioRunResult(
        scenario_id=scenario.id, module=scenario.module, template_family=scenario.template_family,
        passed=True, telemetry=TelemetrySnapshot(cost_usd=0.0001),
    )
    second = first.model_copy(update={"passed": False, "telemetry": TelemetrySnapshot(cost_usd=0.000042)})
    entry = build_leaderboard_entry(framework="Cortex", adapter_name="cortex",
                                    results=[first, second], scenarios=[scenario])
    assert entry.cost_per_successful_task_usd == 0.000142
    assert "$0.000142" in render_leaderboard_markdown([entry])


@pytest.mark.asyncio
async def test_incomplete_external_adapter_fails_conformance() -> None:
    """未实现协议方法的外部适配器必须被一致性校验器拦截。"""

    class _BrokenAdapter:
        name = "broken"
        config = AdapterConfig.for_arm("custom")

        async def setup(self, scenario: Any, env: Any, workdir: Path) -> None:
            return None

    report = await verify_adapter_conformance(lambda: _BrokenAdapter())  # type: ignore[arg-type]
    assert report["passed"] is False


def test_cli_v10_flags_verify_manifest_and_check_conformance() -> None:
    rc_manifest = cli_main(["--scenarios", str(V02_FULL_DIR), "--verify-manifest"])
    assert rc_manifest == 0

    rc_conf = cli_main(["--check-conformance"])
    assert rc_conf == 0

    rc_lb = cli_main(
        ["--scenarios", str(V01_DIR), "--modules", "authority", "--leaderboard", "--trials", "1", "--no-write"]
    )
    assert rc_lb == 0
