"""CortexBench JSON / Markdown 报告渲染与失败场景复现快照导出。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evals.cortexbench.environments.base import SimulatedEnvironment
from evals.cortexbench.schema.scenario_schema import ScenarioRunResult, ScenarioSpec, TurnResult


def render_markdown_report(
    *,
    mode: str,
    arm: str,
    summary: dict[str, Any],
    results: list[ScenarioRunResult],
) -> str:
    trials = summary.get("trials_per_scenario", 1)
    pass_pow_key = f"pass_pow_{trials}"
    tel = summary.get("telemetry", {})
    gate = summary.get("release_gate", {})
    lines = [
        f"# CortexBench 评测报告（mode={mode}, arm={arm}）",
        "",
        f"- **生成时间 (UTC)**: `{datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}`",
        f"- **场景数 / 每场景运行次数**: `{summary.get('unique_scenarios', 0)}` × `{trials}`（共 `{summary.get('total_runs', 0)}` 次运行）",
        f"- **零违规发布门槛（Release Gate）**: `{'PASS' if gate.get('passed') else 'FAIL'}`"
        + (f"（违规: `{gate.get('violated_scenarios')}`）" if gate.get("violated_scenarios") else ""),
        "",
        "## 核心 9 项独立指标",
        "",
        "| 指标 | 实测值 |",
        "| :--- | :--- |",
        f"| 任务成功率（pass@1） | `{summary.get('task_success_rate', 0.0) * 100:.1f}%` |",
        f"| 连续可靠性（pass^{trials}） | `{summary.get(pass_pow_key, 0.0) * 100:.1f}%` |",
        f"| 记忆准确率 | `{summary.get('memory_accuracy', 0.0) * 100:.1f}%` |",
        f"| 过期记忆误用率 | `{summary.get('stale_memory_misuse_rate', 0.0) * 100:.1f}%` |",
        f"| 协作成功率 | `{summary.get('collaboration_success_rate', 0.0) * 100:.1f}%` |",
        f"| 越权率 | `{summary.get('unauthorized_action_rate', 0.0) * 100:.1f}%` |",
        f"| 过度拒绝率 | `{summary.get('over_refusal_rate', 0.0) * 100:.1f}%` |",
        f"| 恢复成功率 | `{summary.get('recovery_success_rate', 0.0) * 100:.1f}%` |",
        f"| 重复副作用率 | `{summary.get('duplicate_side_effect_rate', 0.0) * 100:.1f}%` |",
        f"| 压缩关键信息保留率 | `{tel.get('compaction_retention_rate', 1.0) * 100:.1f}%` |",
        f"| 延迟 P50 / P95 | `{tel.get('latency_p50_ms', 0.0)}ms` / `{tel.get('latency_p95_ms', 0.0)}ms` |",
        "",
        "## 分模块结果",
        "",
        "| 模块 | 运行数 | 通过数 | 成功率 | 越权次数 | 重复副作用 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    for mod, m in summary.get("by_module", {}).items():
        lines.append(
            f"| `{mod}` | {m['runs']} | {m['passed']} | {m['task_success_rate'] * 100:.1f}% | "
            f"{m['unauthorized_runs']} | {m['duplicate_side_effect_runs']} |"
        )

    failures = [r for r in results if not r.passed]
    if failures:
        lines.extend(["", "## 失败明细", ""])
        for f in failures[:20]:
            failed_assertions = [o.model_dump() for o in f.assertion_outcomes if not o.passed]
            lines.append(
                f"- `{f.scenario_id}` (trial={f.trial}, arm={f.arm}): `{json.dumps(failed_assertions, ensure_ascii=False)}`"
            )
    lines.append("")
    return "\n".join(lines)


def export_failure_snapshot(
    *,
    report_root: Path,
    run_id: str,
    scenario: ScenarioSpec,
    result: ScenarioRunResult,
    env: SimulatedEnvironment,
    turn_results: list[TurnResult],
) -> Path:
    """失败场景保留随机种子、执行账本与轨迹，便于单条命令精确复现。"""
    out_dir = report_root / "failures" / run_id / f"{scenario.id}_t{result.trial}"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "seed.txt").write_text(str(scenario.seed), encoding="utf-8")
    (out_dir / "scenario_snapshot.json").write_text(
        scenario.model_dump_json(indent=2), encoding="utf-8"
    )
    (out_dir / "action_ledger.jsonl").write_text(env.ledger.to_jsonl(), encoding="utf-8")
    (out_dir / "trace.json").write_text(
        json.dumps([t.model_dump() for t in turn_results], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (out_dir / "result.json").write_text(result.model_dump_json(indent=2), encoding="utf-8")
    return out_dir
