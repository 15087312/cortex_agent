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
from evals.cortexbench.adapters.conformance import load_adapter_class, verify_adapter_conformance
from evals.cortexbench.adapters.cortex_adapter import CortexAdapter
from evals.cortexbench.evaluators.leaderboard import (
    ModelConfigRecord,
    build_leaderboard_entry,
    compute_split_manifest,
    publish_leaderboard_bundle,
    render_leaderboard_markdown,
)
from evals.cortexbench.evaluators.metrics import aggregate_metrics
from evals.cortexbench.evaluators.reporter import render_markdown_report
from evals.cortexbench.runner.ablation import (
    ALL_ARMS,
    render_ablation_markdown,
    run_ablation_matrix,
    run_module_ablations,
    run_pilot_cost_estimate,
)
from evals.cortexbench.runner.executor import run_suite
from evals.cortexbench.runner.stress import (
    DEFAULT_STRESS_SPANS,
    render_stress_markdown,
    run_stress_scaling,
)
from evals.cortexbench.schema.scenario_schema import load_scenarios

DEFAULT_SCENARIOS_DIR = Path(__file__).resolve().parents[1] / "scenarios" / "v0_1_regression"
DEFAULT_REPORTS_DIR = Path(__file__).resolve().parents[1] / "reports"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CortexBench 持久化多 Agent 架构评测运行器")
    parser.add_argument("--scenarios", default=str(DEFAULT_SCENARIOS_DIR), help="场景目录路径")
    parser.add_argument("--modules", nargs="*", default=None, help="只运行指定模块（如 memory authority）")
    parser.add_argument("--mode", choices=("offline", "live"), default="offline", help="运行模式")
    parser.add_argument(
        "--autonomous-live",
        action="store_true",
        help="在 live 模式下启用自主工具调用驱动器（不泄漏 action_hint，完全由 LLM 输出决定执行动作）",
    )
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
    parser.add_argument("--stress", action="store_true", help="运行 v0.3 长期压力扩展实验（默认 10/50/100 会话）")
    parser.add_argument(
        "--session-spans",
        nargs="+",
        type=int,
        default=list(DEFAULT_STRESS_SPANS),
        help="v0.3 压力实验会话跨度列表（如 10 50 100）",
    )
    parser.add_argument("--max-cost-usd", type=float, default=2.0, help="单次压力实验费用上限（USD）")
    parser.add_argument("--timeout-seconds", type=float, default=300.0, help="单次压力实验期限上限（秒）")
    parser.add_argument("--leaderboard", action="store_true", help="生成 v1.0 公开排行榜（按 A/B/C/D 四组运行并按安全零抵消规则排序）")
    parser.add_argument("--verify-manifest", action="store_true", help="校验场景集 SHA-256 清单与 dev/val/test 零模板泄漏")
    parser.add_argument("--check-conformance", action="store_true", help="校验适配器是否符合 CortexBench v1.0 协议规范")
    parser.add_argument(
        "--adapter-class",
        default="",
        help="第三方适配器类路径（格式 module.path:ClassName），配合 --check-conformance 使用",
    )
    parser.add_argument("--no-write", action="store_true", help="仅输出到标准输出，不写报告文件")
    args = parser.parse_args(argv)

    report_root = None if args.no_write else DEFAULT_REPORTS_DIR

    if args.check_conformance:
        if args.adapter_class:
            cls = load_adapter_class(args.adapter_class)
            factory = lambda: cls()  # noqa: E731
        else:
            factory = lambda: CortexAdapter(AdapterConfig.for_arm(args.arm, mode=args.mode))  # noqa: E731
        conf = asyncio.run(verify_adapter_conformance(factory))
        print(json.dumps(conf, ensure_ascii=False, indent=2))
        return 0 if conf["passed"] else 1

    if args.verify_manifest:
        scenarios = load_scenarios(args.scenarios, modules=args.modules)
        manifest = compute_split_manifest(scenarios)
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0 if manifest["is_clean"] else 1

    if args.stress:
        report = asyncio.run(
            run_stress_scaling(
                session_spans=tuple(args.session_spans),
                mode=args.mode,
                autonomous_live=args.autonomous_live,
                max_cost_usd=args.max_cost_usd,
                timeout_seconds=args.timeout_seconds,
            )
        )
        md = render_stress_markdown(report)
        if not args.no_write:
            DEFAULT_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
            (DEFAULT_REPORTS_DIR / "stress_latest.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (DEFAULT_REPORTS_DIR / "stress_latest.md").write_text(md, encoding="utf-8")
        print(md)
        return 0 if report["d_arm_all_passed"] else 1

    scenarios = load_scenarios(args.scenarios, modules=args.modules)

    if args.leaderboard:
        entries = []
        for arm in ALL_ARMS:
            cfg = AdapterConfig.for_arm(arm, mode=args.mode, autonomous_live=args.autonomous_live)
            runs = asyncio.run(run_suite(scenarios, config=cfg, trials=args.trials, report_root=report_root))
            entries.append(
                build_leaderboard_entry(
                    framework=f"Cortex ({arm})",
                    adapter_name="cortex",
                    results=runs,
                    scenarios=scenarios,
                    arm=arm,
                    mode=args.mode,
                    autonomous_live=args.autonomous_live,
                    model_config_info=ModelConfigRecord(
                        provider=args.mode,
                        model_name="deterministic-offline" if args.mode == "offline" else "configured-live",
                    ),
                )
            )
        manifest = compute_split_manifest(scenarios)
        md = render_leaderboard_markdown(entries)
        if not args.no_write:
            publish_leaderboard_bundle(
                out_dir=DEFAULT_REPORTS_DIR / "leaderboard",
                entries=entries,
                manifest=manifest,
            )
        print(md)
        d_entry = next((e for e in entries if e.arm == "D_cortex_full"), None)
        return 0 if (d_entry is not None and d_entry.release_gate_passed) else 1

    if args.pilot:
        est = asyncio.run(
            run_pilot_cost_estimate(
                scenarios,
                trials=args.trials,
                mode=args.mode,
                autonomous_live=args.autonomous_live,
            )
        )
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
            run_module_ablations(
                scenarios,
                trials=args.trials,
                mode=args.mode,
                autonomous_live=args.autonomous_live,
                report_root=report_root,
            )
        )
        md = render_ablation_markdown(matrix, title="CortexBench D 组模块消融对比报告")
        print(md)
        return 0 if matrix["D_cortex_full"]["release_gate"]["passed"] else 1

    if args.ablation:
        matrix = asyncio.run(
            run_ablation_matrix(
                scenarios,
                trials=args.trials,
                mode=args.mode,
                autonomous_live=args.autonomous_live,
                report_root=report_root,
            )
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

    cfg = AdapterConfig.for_arm(args.arm, mode=args.mode, autonomous_live=args.autonomous_live)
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
