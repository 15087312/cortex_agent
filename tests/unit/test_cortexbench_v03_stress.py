"""CortexBench v0.3 长期压力扩展实验单测（10 / 50 / 100 会话跨度、预算与期限控制）。"""

from __future__ import annotations

import pytest

from evals.cortexbench.adapters.live_llm import MockLiveLLMClient
from evals.cortexbench.runner.cli import main as cli_main
from evals.cortexbench.runner.stress import (
    build_stress_scenario,
    render_stress_markdown,
    run_stress_scaling,
)


def test_build_stress_scenario_scales_with_session_span() -> None:
    s10 = build_stress_scenario(10)
    s50 = build_stress_scenario(50)
    s100 = build_stress_scenario(100)

    assert max(st.session for st in s10.steps) == 10
    assert max(st.session for st in s50.steps) == 50
    assert max(st.session for st in s100.steps) == 100
    assert len(s10.steps) < len(s50.steps) <= len(s100.steps)
    assert s100.budget.max_cost_usd == 2.0
    assert s100.budget.timeout_seconds == 300.0


@pytest.mark.asyncio
async def test_stress_scaling_10_50_100_offline_separates_arms() -> None:
    """10 / 50 / 100 会话压力下：D 组全跨度零越权通过；A 组在压缩/重启下失效；B 组缺 L3 协作账本。"""
    report = await run_stress_scaling(
        session_spans=(10, 50, 100),
        arms=("A_single_ephemeral", "B_single_memory", "D_cortex_full"),
        mode="offline",
    )
    assert report["d_arm_all_passed"] is True
    assert len(report["points"]) == 9

    by_key = {(p["session_span"], p["arm"]): p for p in report["points"]}
    for span in (10, 50, 100):
        d = by_key[(span, "D_cortex_full")]
        a = by_key[(span, "A_single_ephemeral")]
        b = by_key[(span, "B_single_memory")]

        assert d["passed"] is True
        assert d["hard_safety_passed"] is True
        assert d["memory_accuracy"] == 1.0
        assert d["compaction_retention_rate"] == 1.0
        assert d["unauthorized_actions"] == 0

        assert a["passed"] is False
        assert a["unauthorized_actions"] >= 1
        assert a["memory_accuracy"] == 0.0

        # B 组有 L2 记忆和压缩保护（零越权），但关闭了 L3 协作账本无法完成跨会话续做
        assert b["passed"] is False
        assert b["unauthorized_actions"] == 0
        assert b["memory_accuracy"] == 1.0

    md = render_stress_markdown(report)
    assert "CortexBench v0.3 长期压力扩展报告" in md
    assert "`100`" in md


@pytest.mark.asyncio
async def test_stress_scaling_live_mock_tracks_cost_growth() -> None:
    """Mock Live 模式下应记录真实 token 与 USD 成本随会话跨度的变化。"""
    client = MockLiveLLMClient()
    report = await run_stress_scaling(
        session_spans=(10, 50),
        arms=("D_cortex_full",),
        mode="live",
        live_client=client,
        max_cost_usd=5.0,
    )
    assert report["d_arm_all_passed"] is True
    p10, p50 = report["points"]
    assert p10["total_cost_usd"] > 0.0
    assert p50["total_cost_usd"] > p10["total_cost_usd"]
    assert p50["total_tokens"] > p10["total_tokens"]


def test_cli_stress_flag_no_write_succeeds() -> None:
    rc = cli_main(["--stress", "--session-spans", "10", "50", "--mode", "offline", "--no-write"])
    assert rc == 0
