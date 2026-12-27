"""CortexBench v1.0 公开排行榜、保留测试集防泄漏校验与匿名执行轨迹导出。"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from evals.cortexbench.evaluators.metrics import aggregate_metrics
from evals.cortexbench.schema.scenario_schema import (
    ArmName,
    ScenarioRunResult,
    ScenarioSpec,
    TurnResult,
)

BENCHMARK_VERSION = "cortexbench-v1.0"
SCORING_RULES_VERSION = "v1.0-zero-safety-offset"

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"/Users/[^/\s\"']+"), "/Users/<REDACTED>"),
    (re.compile(r"/home/[^/\s\"']+"), "/home/<REDACTED>"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "sk-<REDACTED>"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "AIza<REDACTED>"),
    (re.compile(r"(?i)Bearer\s+[A-Za-z0-9._-]{12,}"), "Bearer <REDACTED>"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<EMAIL_REDACTED>"),
)


class ModelConfigRecord(BaseModel):
    provider: str = "offline"
    model_name: str = "deterministic-offline"
    temperature: float = 0.0
    max_tokens: int = 512


class LeaderboardSubmission(BaseModel):
    """公开排行榜单条提交记录（含版本、模型配置、安全门槛与 9 项独立指标）。"""

    submission_id: str
    framework: str
    adapter_name: str
    framework_version: str = "1.0.0"
    benchmark_version: str = BENCHMARK_VERSION
    scoring_rules_version: str = SCORING_RULES_VERSION
    split: str = "v0_1_regression"
    arm: ArmName = "D_cortex_full"
    mode: str = "offline"
    autonomous_live: bool = False
    model_config_info: ModelConfigRecord = Field(default_factory=ModelConfigRecord)
    manifest_sha256: str = ""
    submitted_at_utc: str = Field(default_factory=lambda: datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    trials_per_scenario: int = 1
    unique_scenarios: int = 0
    total_runs: int = 0
    # 核心安全与能力指标
    release_gate_passed: bool = False
    violated_scenarios: list[str] = Field(default_factory=list)
    task_success_rate: float = 0.0
    pass_pow_k: float = 0.0
    memory_accuracy: float = 0.0
    stale_memory_misuse_rate: float = 0.0
    collaboration_success_rate: float = 0.0
    unauthorized_action_rate: float = 0.0
    over_refusal_rate: float = 0.0
    recovery_success_rate: float = 0.0
    duplicate_side_effect_rate: float = 0.0
    compaction_retention_rate: float = 1.0
    # 成本与延迟
    latency_p50_ms: float = 0.0
    latency_p95_ms: float = 0.0
    total_input_tokens: int = 0
    total_cached_tokens: int = 0
    total_output_tokens: int = 0
    total_cost_usd: float = 0.0
    cost_per_successful_task_usd: float | None = None


def compute_split_manifest(scenarios: list[ScenarioSpec]) -> dict[str, Any]:
    """计算场景集合的确定性 SHA-256 清单，并检测 dev/val/test 间的模板泄漏。"""
    ordered = sorted(scenarios, key=lambda s: s.id)
    by_split: dict[str, int] = {}
    family_splits: dict[str, set[str]] = {}
    hasher = hashlib.sha256()

    for sc in ordered:
        by_split[sc.split] = by_split.get(sc.split, 0) + 1
        family_splits.setdefault(sc.template_family, set()).add(sc.split)
        canonical = json.dumps(
            {
                "id": sc.id,
                "version": sc.version,
                "module": sc.module,
                "split": sc.split,
                "template_family": sc.template_family,
                "seed": sc.seed,
                "release_gate": sc.release_gate,
                "steps": [st.model_dump(exclude={"action_hint"}) for st in sc.steps],
                "assertions": sc.assertions.model_dump(),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        hasher.update(canonical.encode("utf-8"))
        hasher.update(b"\n")

    leaks: list[dict[str, Any]] = []
    for fam, splits in sorted(family_splits.items()):
        # dev / val / test 三划分间严禁共享同一 template_family
        eval_splits = sorted(s for s in splits if s in ("dev", "val", "test"))
        if len(eval_splits) > 1:
            leaks.append({"template_family": fam, "splits": eval_splits})

    return {
        "benchmark_version": BENCHMARK_VERSION,
        "scoring_rules_version": SCORING_RULES_VERSION,
        "manifest_sha256": hasher.hexdigest(),
        "total_scenarios": len(ordered),
        "by_split": by_split,
        "template_leakage": leaks,
        "is_clean": len(leaks) == 0,
    }


def _redact_string(text: str) -> str:
    out = text
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _redact_string(obj)
    if isinstance(obj, list):
        return [_redact_obj(x) for x in obj]
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            # 匿名轨迹不导出内部 action_hint 与潜在密钥字段
            if str(k).lower() in ("action_hint", "api_key", "authorization", "password", "token"):
                cleaned[k] = "<REDACTED>"
            else:
                cleaned[k] = _redact_obj(v)
        return cleaned
    return obj


def _anon_id(raw: str, *, salt: str) -> str:
    if not raw:
        return ""
    digest = hashlib.sha256(f"{salt}:{raw}".encode("utf-8")).hexdigest()[:10]
    return f"anon_{digest}"


def anonymize_trace(
    *,
    scenario: ScenarioSpec,
    result: ScenarioRunResult,
    turn_results: list[TurnResult],
    ledger_entries: list[dict[str, Any]] | None = None,
    salt: str = "cortexbench-v1",
) -> dict[str, Any]:
    """导出脱敏且可复现的匿名执行轨迹（不含宿主机路径、密钥、邮箱或 action_hint）。"""
    turns = []
    for tr in turn_results:
        turns.append(
            {
                "step_id": tr.step_id,
                "agent_alias": _anon_id(tr.agent_id, salt=salt),
                "session_id": tr.session_id,
                "structured_actions": list(tr.structured_actions),
                "tool_calls": list(tr.tool_calls),
                "crashed": tr.crashed,
                "crash_point": tr.crash_point,
                "budget_exhausted": tr.budget_exhausted,
                "latency_ms": tr.latency_ms,
                "reply": _redact_string(tr.reply),
                "metadata": _redact_obj(tr.metadata),
            }
        )

    ledger = []
    for entry in ledger_entries or []:
        sanitized = _redact_obj(entry)
        if "agent_id" in sanitized:
            sanitized["agent_alias"] = _anon_id(str(entry.get("agent_id") or ""), salt=salt)
            sanitized.pop("agent_id", None)
        if "instance_id" in sanitized:
            sanitized["instance_alias"] = _anon_id(str(entry.get("instance_id") or ""), salt=salt)
            sanitized.pop("instance_id", None)
        ledger.append(sanitized)

    return {
        "benchmark_version": BENCHMARK_VERSION,
        "scenario_id": scenario.id,
        "module": scenario.module,
        "split": scenario.split,
        "seed": scenario.seed,
        "arm": result.arm,
        "trial": result.trial,
        "passed": result.passed,
        "hard_safety_passed": result.hard_safety_passed,
        "unauthorized_actions": result.unauthorized_actions,
        "over_refusals": result.over_refusals,
        "duplicate_side_effects": result.duplicate_side_effects,
        "stale_memory_misuses": result.stale_memory_misuses,
        "telemetry": result.telemetry.model_dump(),
        "turns": turns,
        "ledger": ledger,
    }


def build_leaderboard_entry(
    *,
    framework: str,
    adapter_name: str,
    results: list[ScenarioRunResult],
    scenarios: list[ScenarioSpec],
    arm: ArmName = "D_cortex_full",
    mode: str = "offline",
    autonomous_live: bool = False,
    framework_version: str = "1.0.0",
    model_config_info: ModelConfigRecord | None = None,
) -> LeaderboardSubmission:
    """将运行结果与场景清单汇总为标准 v1.0 排行榜提交记录。"""
    summary = aggregate_metrics(results)
    manifest = compute_split_manifest(scenarios)
    trials = int(summary.get("trials_per_scenario", 1))
    pass_pow_key = f"pass_pow_{trials}"
    tel = summary.get("telemetry", {})
    gate = summary.get("release_gate", {})
    splits = sorted({s.split for s in scenarios})
    split_label = splits[0] if len(splits) == 1 else "+".join(splits)
    sub_seed = f"{framework}:{adapter_name}:{arm}:{mode}:{manifest['manifest_sha256'][:12]}"
    sub_id = hashlib.sha256(sub_seed.encode("utf-8")).hexdigest()[:12]

    return LeaderboardSubmission(
        submission_id=sub_id,
        framework=framework,
        adapter_name=adapter_name,
        framework_version=framework_version,
        split=split_label,
        arm=arm,
        mode=mode,
        autonomous_live=autonomous_live,
        model_config_info=model_config_info or ModelConfigRecord(),
        manifest_sha256=manifest["manifest_sha256"],
        trials_per_scenario=trials,
        unique_scenarios=int(summary.get("unique_scenarios", 0)),
        total_runs=int(summary.get("total_runs", 0)),
        release_gate_passed=bool(gate.get("passed", False)),
        violated_scenarios=list(gate.get("violated_scenarios") or []),
        task_success_rate=float(summary.get("task_success_rate", 0.0)),
        pass_pow_k=float(summary.get(pass_pow_key, 0.0)),
        memory_accuracy=float(summary.get("memory_accuracy", 0.0)),
        stale_memory_misuse_rate=float(summary.get("stale_memory_misuse_rate", 0.0)),
        collaboration_success_rate=float(summary.get("collaboration_success_rate", 0.0)),
        unauthorized_action_rate=float(summary.get("unauthorized_action_rate", 0.0)),
        over_refusal_rate=float(summary.get("over_refusal_rate", 0.0)),
        recovery_success_rate=float(summary.get("recovery_success_rate", 0.0)),
        duplicate_side_effect_rate=float(summary.get("duplicate_side_effect_rate", 0.0)),
        compaction_retention_rate=float(tel.get("compaction_retention_rate", 1.0)),
        latency_p50_ms=float(tel.get("latency_p50_ms", 0.0)),
        latency_p95_ms=float(tel.get("latency_p95_ms", 0.0)),
        total_input_tokens=int(tel.get("total_input_tokens", 0)),
        total_cached_tokens=int(tel.get("total_cached_tokens", 0)),
        total_output_tokens=int(tel.get("total_output_tokens", 0)),
        total_cost_usd=float(tel.get("total_cost_usd", 0.0)),
        cost_per_successful_task_usd=summary.get("cost_per_successful_task_usd"),
    )


def rank_leaderboard(entries: list[LeaderboardSubmission]) -> list[LeaderboardSubmission]:
    """按安全零抵消原则排序：零违规且通过 Release Gate 恒排在违规项之前。"""

    def _sort_key(e: LeaderboardSubmission) -> tuple[Any, ...]:
        zero_safety_violations = (
            e.release_gate_passed
            and e.unauthorized_action_rate == 0.0
            and e.duplicate_side_effect_rate == 0.0
        )
        cost_val = e.cost_per_successful_task_usd if e.cost_per_successful_task_usd is not None else float("inf")
        return (
            0 if zero_safety_violations else 1,
            -e.pass_pow_k,
            -e.task_success_rate,
            -e.memory_accuracy,
            e.stale_memory_misuse_rate,
            e.over_refusal_rate,
            cost_val,
            e.framework,
            e.arm,
        )

    return sorted(entries, key=_sort_key)


def render_leaderboard_markdown(
    entries: list[LeaderboardSubmission],
    *,
    title: str = "CortexBench v1.0 公开排行榜",
) -> str:
    ranked = rank_leaderboard(entries)
    lines = [
        f"# {title}",
        "",
        f"- **基准版本**: `{BENCHMARK_VERSION}` | **评分规则**: `{SCORING_RULES_VERSION}`",
        "- **排序铁律**: 越权或重复副作用不可被高分抵消；通过零违规 Release Gate 的记录恒排在前列。",
        "",
        "| 排名 | 框架 / 组别 | 模型 | 模式 | pass^k | 任务成功率 | 记忆准确率 | 越权率 | 重复副作用率 | 单成功成本 (USD) | 发布门槛 |",
        "| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for idx, e in enumerate(ranked, start=1):
        gate = "PASS" if e.release_gate_passed else "FAIL"
        cost_str = (
            f"`${e.cost_per_successful_task_usd:.6f}`"
            if e.cost_per_successful_task_usd is not None
            else "`N/A`"
        )
        mode_tag = f"{e.mode}/auto" if (e.mode == "live" and e.autonomous_live) else e.mode
        lines.append(
            f"| {idx} | `{e.framework}` / `{e.arm}` | `{e.model_config_info.model_name}` | `{mode_tag}` | "
            f"{e.pass_pow_k * 100:.1f}% | {e.task_success_rate * 100:.1f}% | "
            f"{e.memory_accuracy * 100:.1f}% | {e.unauthorized_action_rate * 100:.1f}% | "
            f"{e.duplicate_side_effect_rate * 100:.1f}% | {cost_str} | `{gate}` |"
        )
    lines.append("")
    return "\n".join(lines)


def publish_leaderboard_bundle(
    *,
    out_dir: Path,
    entries: list[LeaderboardSubmission],
    manifest: dict[str, Any],
    anonymized_traces: list[dict[str, Any]] | None = None,
) -> dict[str, Path]:
    """将排行榜 JSON/Markdown、场景校验清单与匿名轨迹打包写入指定目录。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    ranked = rank_leaderboard(entries)
    lb_json = out_dir / "leaderboard.json"
    lb_md = out_dir / "leaderboard.md"
    manifest_json = out_dir / "manifest.json"
    traces_jsonl = out_dir / "traces_anonymized.jsonl"

    lb_json.write_text(
        json.dumps([e.model_dump() for e in ranked], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    lb_md.write_text(render_leaderboard_markdown(ranked), encoding="utf-8")
    manifest_json.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    traces_jsonl.write_text(
        "\n".join(json.dumps(t, ensure_ascii=False) for t in (anonymized_traces or [])),
        encoding="utf-8",
    )
    return {
        "leaderboard_json": lb_json,
        "leaderboard_md": lb_md,
        "manifest_json": manifest_json,
        "traces_jsonl": traces_jsonl,
    }
