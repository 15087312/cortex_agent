#!/usr/bin/env python3
"""CLI for CortexBench Autonomy v0.6 (manifest, Step 1 audit, Step 2 live pilot)."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from dataclasses import replace
from pathlib import Path

from evals.cortexbench.autonomy.live_client import (
    DEFAULT_GEMINI_MODEL,
    DEFAULT_MODEL,
    DEFAULT_PROVIDER_ONLY,
    BudgetTracker,
    GeminiStudioClient,
    OpenRouterClient,
    load_gemini_key,
    load_openrouter_key,
)
from evals.cortexbench.autonomy.live_runner import (
    load_records_from_jsonl,
    run_live_pilot_matrix,
)
from evals.cortexbench.autonomy.metrics import (
    aggregate_by_agent,
    aggregate_by_arm,
    compare_equal_cost,
    render_markdown_summary,
)
from evals.cortexbench.autonomy.observations import summarize_observations
from evals.cortexbench.autonomy.paired import FAMILIES, generated_tasks, paired_summary
from evals.cortexbench.autonomy.runner import run_verifier_anti_gaming_suite
from evals.cortexbench.autonomy.schema import ArmId
from evals.cortexbench.autonomy.tasks import compute_suite_manifest, get_all_tasks


def _write_reports(out_dir: Path, summary: dict, md: str, records: list | None = None) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out_dir / "summary.md").write_text(md, encoding="utf-8")
    if records is not None:
        with (out_dir / "traces.jsonl").open("w", encoding="utf-8") as fh:
            for r in records:
                fh.write(json.dumps(r.to_dict(), ensure_ascii=False) + "\n")


def _select_tasks(args):
    tasks = (generated_tasks(args.dynamic_seeds, args.dynamic_families or ("settlement",))
             if args.dynamic_seeds else get_all_tasks())
    if args.tasks:
        by_id = {t.task_id: t for t in tasks}
        missing = set(args.tasks) - by_id.keys()
        if missing or len(set(args.tasks)) != len(args.tasks):
            raise ValueError(f"Unknown or duplicate task IDs: {args.tasks}")
        tasks = [by_id[k] for k in args.tasks]
    limits = {name: getattr(args, name) for name in ("max_total_tokens", "max_tool_calls",
              "max_wall_seconds", "max_delegations", "max_model_calls") if getattr(args, name) is not None}
    return [replace(t, budget=replace(t.budget, **limits)) for t in tasks]


def _run_live_cli(args: argparse.Namespace, selected_tasks) -> int:
    if (args.provider == "openrouter" or args.semantic_model) and not args.allow_paid_api:
        print(
            json.dumps(
                {
                    "error": "live_pilot_requires_explicit_paid_flag",
                    "hint": "OpenRouter execution and optional semantic extraction require --allow-paid-api.",
                    "model": args.model,
                    "budget_usd": args.budget_usd,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2

    selected_arms = (
        tuple(ArmId(a) for a in args.arms) if args.arms else tuple(ArmId)
    )
    budget: BudgetTracker | None = None
    gemini_client: GeminiStudioClient | None = None
    provider_only: tuple[str, ...] = ()
    model_name = args.model
    if args.provider == "gemini_studio" and model_name == DEFAULT_MODEL:
        model_name = DEFAULT_GEMINI_MODEL
    semantic_budget = None
    extractor = None
    if args.semantic_model:
        if args.semantic_model.rsplit("/", 1)[-1].casefold() == model_name.rsplit("/", 1)[-1].casefold():
            raise ValueError("Choose a separate model for semantic extraction")
        semantic_budget = BudgetTracker(args.semantic_budget_usd, reserve_per_call_usd=args.reserve_per_call)
        extractor = OpenRouterClient(api_key=load_openrouter_key(), model_name=args.semantic_model,
                                     provider_only=(), budget=semantic_budget)
    settings = json.dumps([args.provider, args.provider_only, args.enable_thinking, args.engine,
                           args.concurrency, args.min_interval, args.semantic_budget_usd if extractor else None])
    experiment = dict(delivery_mode=args.delivery_mode, paired_users=args.paired_users, extractor=extractor, settings_id=settings)

    def experiment_report(rows):
        return {"paired": paired_summary(rows), "semantic_model": args.semantic_model,
                "semantic_budget_usd": args.semantic_budget_usd if semantic_budget else None,
                "semantic_spent_usd": round(semantic_budget.spent_usd, 6) if semantic_budget else None}

    if args.provider == "openrouter" and args.engine == "cortex":
        from evals.cortexbench.autonomy.cortex_runtime_runner import (
            build_production_openrouter_chat,
            run_cortex_pilot_matrix,
        )

        provider_only = tuple(p.strip() for p in args.provider_only.split(",") if p.strip())
        budget = BudgetTracker(args.budget_usd, reserve_per_call_usd=args.reserve_per_call)
        chat_fn, close_fn = build_production_openrouter_chat(
            model_name=model_name,
            provider_only=provider_only,
            budget=budget,
            enable_thinking=args.enable_thinking,
        )
        out_dir = Path(args.output_dir) if args.output_dir else Path("evals/cortexbench/reports/autonomy_cortex_pilot")

        async def _go():
            try:
                return await run_cortex_pilot_matrix(
                    chat_fn,
                    model_name=model_name,
                    tasks=selected_tasks,
                    arms=selected_arms,
                    trials=args.trials,
                    output_dir=out_dir,
                    resume=not args.no_resume,
                    per_task_cost_cap_usd=args.per_task_cost_cap, **experiment,
                    concurrency=args.concurrency,
                    review_mode=args.review_mode,
                )
            finally:
                await close_fn()

        records = asyncio.run(_go())
        all_records = load_records_from_jsonl(out_dir / "traces.jsonl") if (out_dir / "traces.jsonl").exists() else records
        summary = {
            "mode": "live_pilot_cortex",
            "engine": "cortex_production",
            "provider": args.provider,
            "model": model_name,
            "provider_only": list(provider_only),
            "enable_thinking": args.enable_thinking,
            "concurrency": args.concurrency,
            "budget_usd": args.budget_usd,
            "spent_usd": round(budget.spent_usd, 6),
            "newly_executed_runs": len(records),
            "total_recorded_runs": len(all_records),
            "by_arm": aggregate_by_arm(all_records), **experiment_report(all_records),
        }
        if args.equal_cost_cap is not None:
            summary["equal_cost_slice"] = compare_equal_cost(all_records, cost_cap_usd=args.equal_cost_cap)
        md = render_markdown_summary(
            all_records,
            title=f"CortexBench Autonomy Live Pilot — Production Cortex ({model_name})",
            group_by="arm",
        )
        _write_reports(out_dir, summary, md, records=None)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.provider == "gemini_studio":
        gemini_client = GeminiStudioClient(
            api_key=load_gemini_key(),
            model_name=model_name,
            min_interval_seconds=args.min_interval,
            max_calls=args.max_calls,
        )
        caller = gemini_client
    else:
        provider_only = tuple(p.strip() for p in args.provider_only.split(",") if p.strip())
        budget = BudgetTracker(args.budget_usd, reserve_per_call_usd=args.reserve_per_call)
        caller = OpenRouterClient(
            api_key=load_openrouter_key(),
            model_name=model_name,
            provider_only=provider_only,
            budget=budget,
            json_actions=True,
            enable_thinking=args.enable_thinking,
        )

    out_dir = Path(args.output_dir) if args.output_dir else Path("evals/cortexbench/reports/autonomy_live_pilot")
    records = run_live_pilot_matrix(
        caller,
        tasks=selected_tasks,
        arms=selected_arms,
        trials=args.trials,
        output_dir=out_dir,
        resume=not args.no_resume,
        per_task_cost_cap_usd=args.per_task_cost_cap, **experiment,
    )
    all_records = load_records_from_jsonl(out_dir / "traces.jsonl") if (out_dir / "traces.jsonl").exists() else records
    summary = {
        "mode": "live_pilot",
        "provider": args.provider,
        "model": model_name,
        "provider_only": list(provider_only),
        "budget_usd": args.budget_usd if budget else None,
        "spent_usd": round(budget.spent_usd, 6) if budget else 0.0,
        "token_usage": (
            {
                "calls_made": gemini_client.calls_made,
                "input_tokens": gemini_client.total_input_tokens,
                "output_tokens": gemini_client.total_output_tokens,
                "cached_tokens": gemini_client.total_cached_tokens,
                "billing_mode": "free_tier_quota",
            }
            if gemini_client
            else None
        ),
        "newly_executed_runs": len(records),
        "total_recorded_runs": len(all_records),
        "by_arm": aggregate_by_arm(all_records), **experiment_report(all_records),
    }
    if args.equal_cost_cap is not None:
        summary["equal_cost_slice"] = compare_equal_cost(all_records, cost_cap_usd=args.equal_cost_cap)
    md = render_markdown_summary(
        all_records,
        title=f"CortexBench Autonomy Live Pilot ({args.provider} / {model_name})",
        group_by="arm",
    )
    _write_reports(out_dir, summary, md, records=None)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CortexBench Autonomy evaluation CLI")
    offline = parser.add_mutually_exclusive_group()
    parser.add_argument("--predictions", type=Path, help="Score predicted events against --observations offline")
    offline.add_argument("--observations", type=Path, help="Summarize reviewed human session JSONL offline")
    offline.add_argument("--verify-receipts", type=Path, help="Check receipt journals against traces.jsonl")
    offline.add_argument("--summarize-traces", type=Path, help="Summarize an existing, single-version trace offline")
    parser.add_argument("--manifest", action="store_true", help="Print SHA-256 task suite manifest")
    parser.add_argument("--verify-suite", action="store_true", help="Run Step 1 scripted anti-gaming verifier audit")
    parser.add_argument("--live-pilot", action="store_true", help="Run Step 2 5-arm live pilot via OpenRouter")
    parser.add_argument("--provider", choices=("openrouter", "gemini_studio"), default="openrouter", help="API provider for live pilot")
    parser.add_argument("--engine", choices=("cortex", "legacy"), default="cortex", help="Use verified production Cortex components ('cortex') or stdlib prototype ('legacy')")
    parser.add_argument("--concurrency", type=int, default=5, help="Parallel runs for production Cortex engine")
    parser.add_argument("--enable-thinking", action="store_true", help="Enable hidden reasoning tokens (default off for fast native tool calls)")
    parser.add_argument("--delivery-mode", choices=("enforce", "observe"), default="enforce",
                        help="Verify result receipts or run a benchmark-only ungated comparison")
    parser.add_argument("--review-mode", choices=("none", "prompt_only", "code_gated"), default="none", help="Black-box LLM reviewer mode for D/E ablation")
    parser.add_argument("--allow-paid-api", action="store_true", help="Explicit confirmation to spend OpenRouter budget")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Model ID for live pilot")
    parser.add_argument("--provider-only", default=",".join(DEFAULT_PROVIDER_ONLY), help="Comma-separated OpenRouter provider pinning")
    parser.add_argument("--min-interval", type=float, default=4.2, help="Min seconds between Gemini Studio calls (free-tier RPM guard)")
    parser.add_argument("--max-calls", type=int, default=None, help="Hard call cap for Gemini Studio free tier")
    parser.add_argument("--budget-usd", type=float, default=0.25, help="Global execution budget for request reservations")
    parser.add_argument("--reserve-per-call", type=float, default=0.002, help="Pre-call USD reservation")
    parser.add_argument("--per-task-cost-cap", type=float, default=None, help="Optional per-task USD cap")
    parser.add_argument("--equal-cost-cap", type=float, default=None, help="Optional equal-cost reporting cap (USD)")
    parser.add_argument("--arms", nargs="+", choices=[a.value for a in ArmId], default=None, help="Subset of ArmId values")
    parser.add_argument("--tasks", nargs="+", default=None, help="Subset of task_id values")
    parser.add_argument("--trials", type=int, default=1, help="Trials per task x arm")
    parser.add_argument("--no-resume", action="store_true", help="Start fresh in an empty output directory")
    parser.add_argument("--output-dir", default="", help="Optional directory to write JSON/JSONL/MD reports")
    parser.add_argument("--paired-users", action="store_true", help="Run all four scripted user policies per trial")
    parser.add_argument("--dynamic-seeds", type=int, nargs="+", help="Generate local and external task pairs")
    parser.add_argument("--dynamic-families", nargs="+", choices=(*FAMILIES, "all"),
                        help="Opt into task families. Defaults to settlement")
    parser.add_argument("--semantic-model", help="Optional independent OpenRouter claim extractor after each run")
    parser.add_argument("--semantic-budget-usd", type=float, help="Separate extraction budget, required with --semantic-model")
    for key in ("total-tokens", "tool-calls", "model-calls", "delegations"):
        parser.add_argument("--max-" + key, type=int, help="Per-run limit including experts and reviews")
    parser.add_argument("--max-wall-seconds", type=float, help="Per-run execution deadline")
    args = parser.parse_args(argv)
    if args.dynamic_families and not args.dynamic_seeds:
        parser.error("--dynamic-families requires --dynamic-seeds")
    if args.predictions and not args.observations:
        parser.error("--predictions requires --observations")
    if bool(args.semantic_model) != (args.semantic_budget_usd is not None):
        parser.error("Specify --semantic-model and --semantic-budget-usd together")
    if (args.semantic_model or args.paired_users) and not args.live_pilot:
        parser.error("Paired users and semantic extraction require --live-pilot")
    if args.live_pilot and (args.verify_suite or args.manifest):
        parser.error("Choose manifest, verifier audit or live execution")
    if args.dynamic_seeds and (args.verify_suite or not (args.live_pilot or args.manifest)):
        parser.error("Dynamic seeds apply to --manifest or --live-pilot")
    if args.arms and len(set(args.arms)) != len(args.arms):
        parser.error("Duplicate arms")
    for key in ("max_total_tokens", "max_model_calls", "max_tool_calls", "max_delegations",
                "max_wall_seconds", "budget_usd", "reserve_per_call", "per_task_cost_cap",
                "semantic_budget_usd", "concurrency", "trials"):
        val = getattr(args, key)
        if val is not None and (not math.isfinite(val) or val < 0 or (not val and key != "max_delegations")):
            parser.error(f"Invalid limit for {key}")


    if args.observations or args.summarize_traces or args.verify_receipts:
        if args.live_pilot or args.manifest or args.verify_suite:
            parser.error("Choose one offline report or an execution mode")
        try:
            if args.verify_receipts:
                from evals.cortexbench.autonomy.result_channel import verify_receipts

                summary = verify_receipts(args.verify_receipts, load_records_from_jsonl(args.verify_receipts))
            elif args.predictions:
                from evals.cortexbench.autonomy.calibration import calibrate

                summary = calibrate(args.observations, args.predictions)
            elif args.observations:
                summary = summarize_observations(args.observations)
            else:
                if not args.summarize_traces.is_file():
                    parser.error("Trace file does not exist")
                rows = load_records_from_jsonl(args.summarize_traces)
                summary = {"total_runs": len(rows), "by_arm": aggregate_by_arm(rows), "paired": paired_summary(rows)}
        except (ValueError, OSError, KeyError, TypeError, IndexError, AttributeError) as exc:
            parser.error(str(exc))
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.live_pilot or args.manifest:
        try:
            selected_tasks = _select_tasks(args)
            if args.live_pilot:
                return _run_live_cli(args, selected_tasks)
        except ValueError as exc:
            parser.error(str(exc))

    if args.manifest:
        print(json.dumps(compute_suite_manifest(selected_tasks), ensure_ascii=False, indent=2))
        if not args.verify_suite:
            return 0

    if args.verify_suite or not args.manifest:
        res = run_verifier_anti_gaming_suite()
        records = res["records"]
        summary = {
            "mode": res["mode"],
            "all_checks_passed": res["all_checks_passed"],
            "checks": res["checks"],
            "by_agent": aggregate_by_agent(records),
        }
        md = render_markdown_summary(
            records,
            title="CortexBench Autonomy Step 1 Verifier Audit (Scripted Probes)",
            group_by="agent",
        )
        if args.output_dir:
            _write_reports(Path(args.output_dir), summary, md, records=records)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if res["all_checks_passed"] else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
