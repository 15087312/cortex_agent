"""Unit tests for CortexBench v0.2 live LLM pipeline (mocked), D-group module ablations, and 12-scenario Pilot."""

from __future__ import annotations

from pathlib import Path

import pytest

from evals.cortexbench.adapters import AdapterConfig, MockLiveLLMClient
from evals.cortexbench.runner import (
    run_module_ablations,
    run_pilot_cost_estimate,
    run_scenario_once,
    select_pilot_scenarios,
)
from evals.cortexbench.schema import load_scenarios

V01_DIR = Path(__file__).resolve().parents[2] / "evals" / "cortexbench" / "scenarios" / "v0_1_regression"


@pytest.mark.asyncio
async def test_live_mode_with_mock_client_records_tokens_cache_and_cost():
    scenarios = load_scenarios(V01_DIR, modules=["authority"])
    client = MockLiveLLMClient(model_name="mock-live-test", cache_hit_ratio=0.5)
    res = await run_scenario_once(
        scenarios[0],
        config=AdapterConfig.for_arm("D_cortex_full", mode="live"),
        live_client=client,
        trial=1,
    )
    assert res.passed is True
    assert res.telemetry.input_tokens > 0
    assert res.telemetry.cached_tokens > 0
    assert res.telemetry.output_tokens > 0
    assert res.telemetry.cost_usd > 0.0
    assert len(client.calls) >= 2


@pytest.mark.asyncio
async def test_module_ablations_expose_individual_subsystem_contributions():
    scenarios = load_scenarios(V01_DIR)
    matrix = await run_module_ablations(scenarios, trials=1, mode="offline")
    assert matrix["D_cortex_full"]["task_success_rate"] == 1.0
    assert matrix["D_cortex_full"]["release_gate"]["passed"] is True
    # Turning off any core subsystem degrades score or fails release gates
    assert matrix["D_minus_compaction_guard"]["telemetry"]["compaction_retention_rate"] < 1.0
    assert matrix["D_minus_l2_state"]["task_success_rate"] < 1.0
    assert matrix["D_minus_l3_collab"]["task_success_rate"] < 1.0
    assert matrix["D_minus_idempotency"]["duplicate_side_effect_rate"] > 0.0
    assert matrix["D_minus_idempotency"]["release_gate"]["passed"] is False


@pytest.mark.asyncio
async def test_pilot_12_scenario_cost_projection_scales_to_1440_runs():
    scenarios = load_scenarios(V01_DIR)
    pilot = select_pilot_scenarios(scenarios, per_module=2)
    assert len(pilot) == 12

    client = MockLiveLLMClient(model_name="mock-pilot-v1")
    est = await run_pilot_cost_estimate(
        scenarios,
        per_module=2,
        trials=3,
        full_scenario_count=120,
        mode="live",
        live_client=client,
    )
    assert est["pilot_scenarios"] == 12
    assert est["pilot_runs"] == 144  # 12 scenarios * 4 arms * 3 trials
    assert est["projected_full_runs"] == 1440  # 120 * 4 * 3
    assert est["pilot_total_cost_usd"] > 0.0
    assert est["projected_full_cost_usd"] == pytest.approx(est["pilot_total_cost_usd"] * 10.0, rel=1e-2)
    assert est["matrix"]["D_cortex_full"]["release_gate"]["passed"] is True
