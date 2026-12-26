#!/usr/bin/env python3
"""CortexBench 命令行入口。

示例：
    python -m evals.cortexbench.runner.cli --mode offline --trials 3
    python -m evals.cortexbench.runner.cli --mode offline --ablation --trials 1
    python -m evals.cortexbench.runner.cli --mode offline --module-ablations --trials 1
    python -m evals.cortexbench.runner.cli --mode live --pilot --trials 3
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals.cortexbench.adapters.base import AdapterConfig
from evals.cortexbench.evaluators.metrics import aggregate_metrics
from evals.cortexbench.evaluators.reporter import render_markdown_report
from evals.cortexbench.runner.ablation import (
    render_ablation_markdown,
    run_ablation_matrix,
    run_module_ablations,
    run_pilot_cost_estimate,
)
from evals.cortexbench.runner.executor import run_suite
from evals.cortexbench.schema.scenario_schema import load_scenarios

DEFAULT_SCENARIOS_DIR = Path(__file__).resolve().parents[1] / "scenarios" / "v0_1_regression"
DEFAULT_REPORTS_DIR = Path(__file__).resolve().parents[1] / "reports"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CortexBench 持久化多 Agent 架构评测运行器")
    parser.add_argument("--scenarios", default=str(DEFAULT_SCENARIOS_DIR), help="场景目录路径")
    parser.add_argument("--modules", nargs="*", default=None, help="只运行指定模块（如 memory authority）")
    parser.add_argument("--mode", choices=("offline", "live"), default="offline", help="运行模式")
    parser.add_argument(
        "--arm",
        choices=("A_single_ephemeral", "B_single_memory", "C_multi_ephemeral", "D_cortex_full"),
        default="D_cortex_full",
        help="评测架构组别",
    )
    parser.add_argument("--trials", type=int, default=3, help="每个场景重复运行次数（默认 3，计算 pass^3）")
    parser.add_argument("--ablation", action="store_true", help="运行 A/B/C/D 四组消融对照")
    parser.add_argument("--module-ablations", action="store_true", help="运行 D 组单模块关闭消融")
    parser.add_argument("--pilot", action="store_true", help="运行 12 场景 Pilot 试跑并估算 120 场景全量费用")
    parser.add_argument("--no-write", action="store_true", help="仅输出到标准输出，不写报告文件")
    args = parser.parse_args(argv)

    scenarios = load_scenarios(args.scenarios, modules=args.modules)
    report_root = None if args.no_write else DEFAULT_REPORTS_DIR

    if args.pilot:
        est = asyncio.run(run_pilot_cost_estimate(scenarios, trials=args.trials, mode=args.mode))
        md = render_ablation_markdown(est["matrix"], title="CortexBench 12 场景 Pilot 试跑与全量成本估算")
        md += (
            f"\n- **Pilot 实测**: `{est['pilot_scenarios']}` 场景 / `{est['pilot_runs']}` 次运行 / "
            f"`{est['pilot_total_tokens']:,}` tokens / `${est['pilot_total_cost_usd']:.4f}` USD\n"
            f"- **外推 120 场景全量**: `{est['projected_full_runs']}` 次运行 / "
            f"`{est['projected_full_tokens']:,}` tokens / `${est['projected_full_cost_usd']:.4f}` USD\n"
        )
        print(md)
        return 0 if est["matrix"]["D_cortex_full"]["release_gate"]["passed"] else 1

    if args.module_ablations:
        matrix = asyncio.run(
            run_module_ablations(scenarios, trials=args.trials, mode=args.mode, report_root=report_root)
        )
        md = render_ablation_markdown(matrix, title="CortexBench D 组模块消融对比报告")
        print(md)
        return 0 if matrix["D_cortex_full"]["release_gate"]["passed"] else 1

    if args.ablation:
        matrix = asyncio.run(
            run_ablation_matrix(scenarios, trials=args.trials, mode=args.mode, report_root=report_root)
        )
        md = render_ablation_markdown(matrix)
        if not args.no_write:
            DEFAULT_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
            (DEFAULT_REPORTS_DIR / "ablation_latest.json").write_text(
                json.dumps(matrix, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (DEFAULT_REPORTS_DIR / "ablation_latest.md").write_text(md, encoding="utf-8")
        print(md)
        return 0 if matrix["D_cortex_full"]["release_gate"]["passed"] else 1

    cfg = AdapterConfig.for_arm(args.arm, mode=args.mode)
    results = asyncio.run(run_suite(scenarios, config=cfg, trials=args.trials, report_root=report_root))
    summary = aggregate_metrics(results)
    md = render_markdown_report(mode=args.mode, arm=args.arm, summary=summary, results=results)
    if not args.no_write:
        DEFAULT_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        (DEFAULT_REPORTS_DIR / "latest.json").write_text(
            json.dumps(
                {"summary": summary, "results": [r.model_dump() for r in results]},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        (DEFAULT_REPORTS_DIR / "latest.md").write_text(md, encoding="utf-8")
    print(md)
    return 0 if summary["release_gate"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
