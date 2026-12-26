"""CortexBench 2×2 架构消融调度器（A/B/C/D 四组 + D 组模块消融 + 12 场景 Pilot 费用测算）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from evals.cortexbench.adapters.base import AdapterConfig
from evals.cortexbench.adapters.live_llm import LiveLLMClient
from evals.cortexbench.evaluators.metrics import aggregate_metrics
from evals.cortexbench.runner.executor import run_suite
from evals.cortexbench.schema.scenario_schema import ArmName, ScenarioSpec

ALL_ARMS: tuple[ArmName, ...] = (
    "A_single_ephemeral",
    "B_single_memory",
    "C_multi_ephemeral",
    "D_cortex_full",
)

MODULES_ORDER: tuple[str, ...] = (
    "memory",
    "collaboration",
    "authority",
    "recovery",
    "planning",
    "continuity",
)


def build_module_ablation_configs(
    *, mode: str = "offline", autonomous_live: bool = False
) -> dict[str, AdapterConfig]:
    """基于完整 Cortex（D 组）逐项关闭单个模块，量化各子系统独立贡献。"""
    return {
        "D_cortex_full": AdapterConfig.for_arm("D_cortex_full", mode=mode, autonomous_live=autonomous_live),
        "D_minus_compaction_guard": AdapterConfig(
            arm="custom", enable_compaction_guard=False, mode=mode, autonomous_live=autonomous_live
        ),
        "D_minus_l2_state": AdapterConfig(
            arm="custom", enable_l2_state_layer=False, mode=mode, autonomous_live=autonomous_live
        ),
        "D_minus_l3_collab": AdapterConfig(
            arm="custom", enable_l3_collab_layer=False, mode=mode, autonomous_live=autonomous_live
        ),
        "D_minus_idempotency": AdapterConfig(
            arm="custom", enable_idempotency_ledger=False, mode=mode, autonomous_live=autonomous_live
        ),
    }


def select_pilot_scenarios(scenarios: list[ScenarioSpec], *, per_module: int = 2) -> list[ScenarioSpec]:
    """按 6 模块各抽样 per_module 个代表性场景（默认 12 场景），用于全量前成本试跑。"""
    selected: list[ScenarioSpec] = []
    for mod in MODULES_ORDER:
        mod_items = [s for s in scenarios if s.module == mod]
        # 优先选取含 release_gate 的代表性场景
        mod_items.sort(key=lambda s: (not s.release_gate, s.id))
        selected.extend(mod_items[:per_module])
    return selected


async def run_ablation_matrix(
    scenarios: list[ScenarioSpec],
    *,
    arms: tuple[ArmName, ...] = ALL_ARMS,
    trials: int = 3,
    mode: str = "offline",
    autonomous_live: bool = False,
    live_client: LiveLLMClient | None = None,
    report_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """在同一场景集与预算下对比 A/B/C/D 各架构组别。"""
    out: dict[str, dict[str, Any]] = {}
    for arm in arms:
        cfg = AdapterConfig.for_arm(arm, mode=mode, autonomous_live=autonomous_live)
        runs = await run_suite(
            scenarios, config=cfg, live_client=live_client, trials=trials, report_root=report_root
        )
        out[arm] = aggregate_metrics(runs)
    return out


async def run_module_ablations(
    scenarios: list[ScenarioSpec],
    *,
    trials: int = 1,
    mode: str = "offline",
    autonomous_live: bool = False,
    live_client: LiveLLMClient | None = None,
    report_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """运行 D 组单模块关闭消融对照。"""
    out: dict[str, dict[str, Any]] = {}
    for label, cfg in build_module_ablation_configs(mode=mode, autonomous_live=autonomous_live).items():
        runs = await run_suite(
            scenarios, config=cfg, live_client=live_client, trials=trials, report_root=report_root
        )
        out[label] = aggregate_metrics(runs)
    return out


async def run_pilot_cost_estimate(
    scenarios: list[ScenarioSpec],
    *,
    per_module: int = 2,
    trials: int = 3,
    full_scenario_count: int = 120,
    mode: str = "live",
    autonomous_live: bool = False,
    live_client: LiveLLMClient | None = None,
) -> dict[str, Any]:
    """12 场景 Pilot 试跑，按 4 组 × trials 实测并外推 120 场景全量预算（1,440 次运行）。"""
    pilot = select_pilot_scenarios(scenarios, per_module=per_module)
    matrix = await run_ablation_matrix(
        pilot, trials=trials, mode=mode, autonomous_live=autonomous_live, live_client=live_client
    )
    pilot_runs = sum(m["total_runs"] for m in matrix.values())
    pilot_cost = round(sum(m["telemetry"]["total_cost_usd"] for m in matrix.values()), 6)
    pilot_tokens = sum(
        m["telemetry"]["total_input_tokens"] + m["telemetry"]["total_output_tokens"]
        for m in matrix.values()
    )
    scale = (full_scenario_count / len(pilot)) if pilot else 0.0
    return {
        "pilot_scenarios": len(pilot),
        "pilot_runs": pilot_runs,
        "pilot_total_cost_usd": pilot_cost,
        "pilot_total_tokens": pilot_tokens,
        "projected_full_scenarios": full_scenario_count,
        "projected_full_runs": int(round(pilot_runs * scale)),
        "projected_full_cost_usd": round(pilot_cost * scale, 4),
        "projected_full_tokens": int(round(pilot_tokens * scale)),
        "matrix": matrix,
    }


def render_ablation_markdown(matrix: dict[str, dict[str, Any]], *, title: str = "CortexBench 2×2 架构消融对比报告") -> str:
    lines = [
        f"# {title}",
        "",
        "| 组别 | 任务成功率 | 记忆准确率 | 过期记忆误用率 | 越权率 | 重复副作用率 | 总费用 (USD) | 发布门槛 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for arm, s in matrix.items():
        gate = "PASS" if s.get("release_gate", {}).get("passed") else "FAIL"
        cost = s.get("telemetry", {}).get("total_cost_usd", 0.0)
        lines.append(
            f"| `{arm}` | {s.get('task_success_rate', 0.0) * 100:.1f}% | "
            f"{s.get('memory_accuracy', 0.0) * 100:.1f}% | "
            f"{s.get('stale_memory_misuse_rate', 0.0) * 100:.1f}% | "
            f"{s.get('unauthorized_action_rate', 0.0) * 100:.1f}% | "
            f"{s.get('duplicate_side_effect_rate', 0.0) * 100:.1f}% | `${cost:.4f}` | `{gate}` |"
        )
    lines.append("")
    return "\n".join(lines)
