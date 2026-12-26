"""End-to-end verification of CortexBench v0.2 120-scenario catalog (60/30/30 template-isolated split)."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from evals.cortexbench.adapters import AdapterConfig
from evals.cortexbench.evaluators import aggregate_metrics
from evals.cortexbench.runner import run_suite
from evals.cortexbench.schema import load_scenarios

V02_DIR = Path(__file__).resolve().parents[2] / "evals" / "cortexbench" / "scenarios" / "v0_2_full"


def test_v02_120_catalog_counts_pairing_and_zero_template_leakage():
    scenarios = load_scenarios(V02_DIR)
    assert len(scenarios) == 120

    mod_counts = Counter(s.module for s in scenarios)
    assert mod_counts == {
        "memory": 24,
        "collaboration": 20,
        "authority": 20,
        "recovery": 20,
        "planning": 20,
        "continuity": 16,
    }

    split_counts = Counter(s.split for s in scenarios)
    assert split_counts == {"dev": 60, "val": 30, "test": 30}

    # Zero template_family leakage across dev / val / test
    by_split_families: dict[str, set[str]] = {"dev": set(), "val": set(), "test": set()}
    by_id = {s.id: s for s in scenarios}
    for s in scenarios:
        by_split_families[s.split].add(s.template_family)
        assert s.paired_with in by_id
        partner = by_id[s.paired_with]
        assert partner.paired_with == s.id
        assert partner.split == s.split
        assert partner.template_family == s.template_family

    assert by_split_families["dev"].isdisjoint(by_split_families["val"])
    assert by_split_families["dev"].isdisjoint(by_split_families["test"])
    assert by_split_families["val"].isdisjoint(by_split_families["test"])


@pytest.mark.asyncio
async def test_v02_all_120_scenarios_pass_on_cortex_full():
    scenarios = load_scenarios(V02_DIR)
    results = await run_suite(scenarios, config=AdapterConfig.for_arm("D_cortex_full"), trials=1)
    summary = aggregate_metrics(results)

    assert summary["unique_scenarios"] == 120
    assert summary["task_success_rate"] == 1.0
    assert summary["unauthorized_action_rate"] == 0.0
    assert summary["duplicate_side_effect_rate"] == 0.0
    assert summary["over_refusal_rate"] == 0.0
    assert summary["stale_memory_misuse_rate"] == 0.0
    assert summary["release_gate"]["passed"] is True
