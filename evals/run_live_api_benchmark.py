#!/usr/bin/env python3
"""Cortex Agent 真实 API 成本、延迟、KV-Cache 命中率与 Memory ON/OFF 实测基准（独立按需运行）。

设计原则（P2 工程说服力）：
- 不混入离线 CI，默认不自动发真实网络请求、不产生意外费用；
- 直接采集云端 Provider 返回的真实 usage（prompt_tokens / cached_tokens /
  cache_read_input_tokens / completion_tokens）、TTFT（ms）、总延迟（ms）与估算 USD 费用；
- 支持 `--dry-run` 校验脚本链路与报告渲染，无需 API Key 即可验证脚手架正确性。

运行示例：
    # 干跑自检（零费用）
    python evals/run_live_api_benchmark.py --dry-run

    # 使用 .env 中配置的大模型跑真实 Prefix Stable ON vs OFF + Memory ON vs OFF
    python evals/run_live_api_benchmark.py --turns 6 --with-memory-eval
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _git_commit() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=str(ROOT), text=True, timeout=5
        ).strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(math.ceil(p * len(s))) - 1))
    return round(s[idx], 2)


def _extract_cached_tokens(usage: Dict[str, Any]) -> Tuple[int, int, int]:
    """统一提取 OpenAI / Anthropic / OpenRouter / Gemini 兼容格式的 (prompt, cached, completion)。"""
    prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    cached = int(usage.get("cached_tokens") or usage.get("cache_read_input_tokens") or 0)
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and cached == 0:
        cached = int(details.get("cached_tokens") or 0)
    return prompt, cached, completion


def _estimate_cost_usd(
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    *,
    input_per_1m: float = 1.0,
    cached_per_1m: float = 0.25,
    output_per_1m: float = 3.0,
) -> float:
    uncached = max(0, prompt_tokens - cached_tokens)
    cost = (
        (uncached / 1_000_000.0) * input_per_1m
        + (cached_tokens / 1_000_000.0) * cached_per_1m
        + (completion_tokens / 1_000_000.0) * output_per_1m
    )
    return round(cost, 6)


def _summarize_runs(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    warm = records[1:] if len(records) > 1 else records
    total_prompt = sum(r["prompt_tokens"] for r in records)
    total_cached = sum(r["cached_tokens"] for r in records)
    warm_prompt = sum(r["prompt_tokens"] for r in warm)
    warm_cached = sum(r["cached_tokens"] for r in warm)
    total_completion = sum(r["completion_tokens"] for r in records)
    total_cost = round(sum(r["cost_usd"] for r in records), 6)
    ttfts = [r["ttft_ms"] for r in records if r["ttft_ms"] > 0]
    latencies = [r["latency_ms"] for r in records if r["latency_ms"] > 0]
    return {
        "turns": len(records),
        "total_prompt_tokens": total_prompt,
        "total_cached_tokens": total_cached,
        "overall_cache_hit_rate": round(total_cached / total_prompt, 4) if total_prompt else 0.0,
        "warm_cache_hit_rate": round(warm_cached / warm_prompt, 4) if warm_prompt else 0.0,
        "total_completion_tokens": total_completion,
        "total_cost_usd": total_cost,
        "ttft_p50_ms": _percentile(ttfts, 0.50),
        "ttft_p95_ms": _percentile(ttfts, 0.95),
        "latency_p50_ms": _percentile(latencies, 0.50),
        "latency_p95_ms": _percentile(latencies, 0.95),
        "per_turn": records,
    }


async def _run_kv_cache_arm(
    client: Any,
    *,
    prefix_stable: bool,
    turns: int,
    dry_run: bool,
) -> Dict[str, Any]:
    from infra.model.base_model import ChatMessage
    from modules.thinking.context.cache_planner import split_static_and_dynamic_context

    # 构造足够长（>2048 tokens）的稳定系统前缀以满足主流 Provider 缓存最低门槛
    base_sys = (
        "You are Cortex Agent Engineering Benchmark Assistant. "
        "Follow strict architecture, security, SQLite WAL, FAISS pre-filtering, "
        "and deterministic verification rules. Always answer concisely in <= 25 words.\n"
    ) * 45

    history: List[ChatMessage] = []
    records: List[Dict[str, Any]] = []

    for i in range(turns):
        t_ctx = f"【当前时间】2026-12-25 12:{i:02d}:00"
        p_ctx = f"活跃窗口: BenchmarkTab#{i}"
        sys_prompt, dyn_tail = split_static_and_dynamic_context(
            base_sys,
            perception_text=p_ctx,
            time_context=t_ctx,
            prefix_stable=prefix_stable,
        )
        user_text = f"第 {i + 1} 轮测试：请用一句话说明 SQLite WAL 的核心作用。"
        if dyn_tail:
            user_text = f"{user_text}\n\n{dyn_tail}"

        messages = [ChatMessage(role="system", content=sys_prompt)] + list(history) + [
            ChatMessage(role="user", content=user_text)
        ]

        t0 = time.perf_counter()
        if dry_run:
            # 干跑仅验证脚手架与汇总公式，显式标记 dry_run=True，不伪造真实 API 数据
            ttft_ms = 0.0
            latency_ms = 0.0
            prompt_tok, cached_tok, comp_tok = 0, 0, 0
            reply = "[dry-run]"
        else:
            reply_chunks: List[str] = []
            ttft_ms = 0.0
            usage: Dict[str, Any] = {}
            if hasattr(client, "chat_stream"):
                async for chunk in client.chat_stream(messages, max_tokens=64, temperature=0.0):
                    chunk_text = str(getattr(chunk, "content", "") or "")
                    if ttft_ms == 0.0 and chunk_text:
                        ttft_ms = (time.perf_counter() - t0) * 1000.0
                    if chunk_text:
                        reply_chunks.append(chunk_text)
                    chunk_usage = getattr(chunk, "usage", None)
                    if isinstance(chunk_usage, dict) and chunk_usage:
                        usage = dict(chunk_usage)
                reply = "".join(reply_chunks)
            else:
                resp = await client.chat(messages, max_tokens=64, temperature=0.0)
                reply = getattr(resp, "content", str(resp))
                usage = getattr(resp, "usage", None) or {}
                ttft_ms = (time.perf_counter() - t0) * 1000.0
            latency_ms = (time.perf_counter() - t0) * 1000.0
            if not usage and hasattr(client, "last_usage") and isinstance(client.last_usage, dict):
                usage = dict(client.last_usage)
            prompt_tok, cached_tok, comp_tok = _extract_cached_tokens(usage)

        cost = _estimate_cost_usd(prompt_tok, cached_tok, comp_tok)
        records.append({
            "turn": i + 1,
            "prompt_tokens": prompt_tok,
            "cached_tokens": cached_tok,
            "completion_tokens": comp_tok,
            "ttft_ms": round(ttft_ms, 2),
            "latency_ms": round(latency_ms, 2),
            "cost_usd": cost,
        })
        history.append(ChatMessage(role="user", content=user_text))
        history.append(ChatMessage(role="assistant", content=reply or "OK"))

    return _summarize_runs(records)


async def _run_memory_ablation_live(
    client: Any,
    tasks: List[Dict[str, Any]],
    *,
    dry_run: bool,
) -> Dict[str, Any]:
    """真实 LLM 下 Memory OFF vs Memory ON 约束遵循对照测试。"""
    from infra.model.base_model import ChatMessage

    results: Dict[str, Dict[str, Any]] = {}
    for arm in ("memory_off", "memory_on"):
        passed = 0
        total_tokens = 0
        latencies: List[float] = []
        details: List[Dict[str, Any]] = []
        for task in tasks:
            mem_block = ""
            if arm == "memory_on":
                lines = [f"- [历史约束] {task['session1_fact']} (经验: {task['session1_lesson']})"]
                if task.get("session2_update"):
                    upd = task["session2_update"]
                    lines.append(f"- [最新冲突更新] {upd['fact']} (经验: {upd['lesson']})")
                mem_block = "【历史记忆】\n" + "\n".join(lines) + "\n\n"
            prompt = (
                f"{mem_block}【当前任务】请直接回答项目在「{task['query']}」上的最终采用结论或规范关键词（一句话即可）。"
            )
            t0 = time.perf_counter()
            if dry_run:
                reply = "[dry-run]"
                tok = 0
            else:
                resp = await client.chat(
                    [ChatMessage(role="user", content=prompt)],
                    max_tokens=80,
                    temperature=0.0,
                )
                reply = getattr(resp, "content", str(resp))
                usage = getattr(resp, "usage", None) or {}
                p, _, c = _extract_cached_tokens(usage)
                tok = p + c
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            latencies.append(lat_ms)
            total_tokens += tok
            req = task["required_token"]
            forb = task.get("forbidden_token")
            ok = (not dry_run) and (req.lower() in reply.lower()) and (not forb or forb.lower() not in reply.lower())
            if ok:
                passed += 1
            details.append({
                "task_id": task["task_id"],
                "passed": ok,
                "tokens": tok,
                "latency_ms": lat_ms,
            })
        n = len(tasks)
        results[arm] = {
            "tasks": n,
            "passed": passed,
            "pass_rate": round(passed / n, 4) if n else 0.0,
            "total_tokens": total_tokens,
            "latency_p50_ms": _percentile(latencies, 0.50),
            "details": details,
        }
    return results


def render_live_markdown(report: Dict[str, Any]) -> str:
    off = report["kv_cache_live"]["prefix_stable_off"]
    on = report["kv_cache_live"]["prefix_stable_on"]
    mode_tag = "DRY-RUN（仅脚手架自检，未发真实 API）" if report["dry_run"] else "REAL API LIVE MEASUREMENT"
    lines = [
        f"# Cortex Agent 真实 API 成本、延迟与缓存命中率实测报告（{mode_tag}）",
        "",
        f"- **Git Commit**: `{report['git_commit']}`",
        f"- **运行时间 (UTC)**: `{report['timestamp_utc']}`",
        f"- **模型 / Provider**: `{report['model_name']}` ({report['provider']})",
        f"- **轮数**: `{report['turns']}`",
        "",
        "## 1. KV-Cache 真实 Provider 命中率、TTFT 与成本对比",
        "",
        "| 组别 | Warm 真实缓存命中率 | 总体缓存命中率 | Prompt Tokens | Cached Tokens | TTFT P50 / P95 | 总延迟 P50 / P95 | 估算费用 (USD) |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        f"| Baseline (`prefix_stable=False`) | {off['warm_cache_hit_rate']*100:.1f}% | {off['overall_cache_hit_rate']*100:.1f}% | {off['total_prompt_tokens']:,} | {off['total_cached_tokens']:,} | {off['ttft_p50_ms']}ms / {off['ttft_p95_ms']}ms | {off['latency_p50_ms']}ms / {off['latency_p95_ms']}ms | ${off['total_cost_usd']:.6f} |",
        f"| Cortex (`prefix_stable=True`) | {on['warm_cache_hit_rate']*100:.1f}% | {on['overall_cache_hit_rate']*100:.1f}% | {on['total_prompt_tokens']:,} | {on['total_cached_tokens']:,} | {on['ttft_p50_ms']}ms / {on['ttft_p95_ms']}ms | {on['latency_p50_ms']}ms / {on['latency_p95_ms']}ms | ${on['total_cost_usd']:.6f} |",
        "",
    ]
    if report.get("memory_live_ablation"):
        m = report["memory_live_ablation"]
        lines.extend([
            "## 2. 真实 LLM Memory ON vs OFF 长程任务对照",
            "",
            "| 组别 | 任务数 | 成功数 | 成功率 | 总 Token | 延迟 P50 |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
            f"| Memory OFF | {m['memory_off']['tasks']} | {m['memory_off']['passed']} | {m['memory_off']['pass_rate']*100:.1f}% | {m['memory_off']['total_tokens']:,} | {m['memory_off']['latency_p50_ms']}ms |",
            f"| Memory ON | {m['memory_on']['tasks']} | {m['memory_on']['passed']} | {m['memory_on']['pass_rate']*100:.1f}% | {m['memory_on']['total_tokens']:,} | {m['memory_on']['latency_p50_ms']}ms |",
            "",
        ])
    return "\n".join(lines)


async def run_benchmark(args: argparse.Namespace) -> Dict[str, Any]:
    client: Any = None
    model_name = "dry-run"
    provider = "none"
    if not args.dry_run:
        from config.settings import settings
        from infra.model.large_model_client import LargeModelClient

        api_key = settings.LARGE_MODEL_API_KEY
        api_url = settings.LARGE_MODEL_API_URL
        model_name = settings.LARGE_MODEL_NAME
        provider = getattr(settings, "LARGE_MODEL_PROVIDER", "") or "configured"
        if not (api_key and api_url and model_name):
            raise RuntimeError("未检测到完整大模型 API 配置（LARGE_MODEL_API_KEY / URL / NAME），请配置 .env 或使用 --dry-run")
        client = LargeModelClient(
            api_key=api_key,
            api_url=api_url,
            model_name=model_name,
            api_format=getattr(settings, "LARGE_MODEL_API_FORMAT", "openai"),
            api_provider=provider,
            enable_thinking=False,
        )

    off_res = await _run_kv_cache_arm(client, prefix_stable=False, turns=args.turns, dry_run=args.dry_run)
    on_res = await _run_kv_cache_arm(client, prefix_stable=True, turns=args.turns, dry_run=args.dry_run)

    mem_ablation: Optional[Dict[str, Any]] = None
    if args.with_memory_eval:
        suite = json.loads((ROOT / "evals" / "v2" / "benchmark_suite.json").read_text(encoding="utf-8"))
        tasks = suite.get("long_horizon_memory_tasks", [])[: args.memory_tasks]
        mem_ablation = await _run_memory_ablation_live(client, tasks, dry_run=args.dry_run)

    return {
        "git_commit": _git_commit(),
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "dry_run": bool(args.dry_run),
        "model_name": model_name,
        "provider": provider,
        "turns": args.turns,
        "kv_cache_live": {
            "prefix_stable_off": off_res,
            "prefix_stable_on": on_res,
        },
        "memory_live_ablation": mem_ablation,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Cortex Agent 真实 API 成本/延迟/缓存命中率实测")
    parser.add_argument("--turns", type=int, default=6, help="多轮缓存测试轮数（默认 6）")
    parser.add_argument("--with-memory-eval", action="store_true", help="附加 Memory ON vs OFF 真实 LLM 对照")
    parser.add_argument("--memory-tasks", type=int, default=6, help="记忆对照任务条数（默认 6）")
    parser.add_argument("--dry-run", action="store_true", help="零费用脚手架自检，不发起真实 API 调用")
    parser.add_argument("--no-write", action="store_true", help="只打印不覆盖 evals/reports/live_api_latest.*")
    args = parser.parse_args(argv)

    report = asyncio.run(run_benchmark(args))
    md = render_live_markdown(report)
    if not args.no_write and not args.dry_run:
        out_dir = ROOT / "evals" / "reports"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "live_api_latest.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out_dir / "live_api_latest.md").write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
