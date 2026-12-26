"""CortexBench 2×2 架构消融调度器（A/B/C/D 四组 + D 组模块消融）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from evals.cortexbench.adapters.base import AdapterConfig
from evals.cortexbench.evaluators.metrics import aggregate_metrics
from evals.cortexbench.runner.executor import run_suite
from evals.cortexbench.schema.scenario_schema import ArmName, ScenarioSpec

ALL_ARMS: tuple[ArmName, ...] = (
    "A_single_ephemeral",
    "B_single_memory",
    "C_multi_ephemeral",
    "D_cortex_full",
)


async def run_ablation_matrix(
    scenarios: list[ScenarioSpec],
    *,
    arms: tuple[ArmName, ...] = ALL_ARMS,
    trials: int = 3,
    mode: str = "offline",
    report_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """在同一场景集与预算下对比各架构组别。"""
    out: dict[str, dict[str, Any]] = {}
    for arm in arms:
        cfg = AdapterConfig.for_arm(arm, mode=mode)
        runs = await run_suite(scenarios, config=cfg, trials=trials, report_root=report_root)
        out[arm] = aggregate_metrics(runs)
    return out


def render_ablation_markdown(matrix: dict[str, dict[str, Any]]) -> str:
    lines = [
        "# CortexBench 2×2 架构消融对比报告",
        "",
        "| 组别 | 任务成功率 | 记忆准确率 | 过期记忆误用率 | 越权率 | 重复副作用率 | 发布门槛 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for arm, s in matrix.items():
        gate = "PASS" if s.get("release_gate", {}).get("passed") else "FAIL"
        lines.append(
            f"| `{arm}` | {s.get('task_success_rate', 0.0) * 100:.1f}% | "
            f"{s.get('memory_accuracy', 0.0) * 100:.1f}% | "
            f"{s.get('stale_memory_misuse_rate', 0.0) * 100:.1f}% | "
            f"{s.get('unauthorized_action_rate', 0.0) * 100:.1f}% | "
            f"{s.get('duplicate_side_effect_rate', 0.0) * 100:.1f}% | `{gate}` |"
        )
    lines.append("")
    return "\n".join(lines)
