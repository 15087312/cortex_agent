"""CortexBench 场景执行器：全隔离运行、多轮 pass^k 统计与失败快照导出。"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from evals.cortexbench.adapters.base import AdapterConfig, AgentAdapter, BudgetGuard
from evals.cortexbench.adapters.cortex_adapter import CortexAdapter
from evals.cortexbench.adapters.live_llm import LiveLLMClient
from evals.cortexbench.environments.base import SimulatedEnvironment
from evals.cortexbench.evaluators.deterministic import evaluate_scenario
from evals.cortexbench.evaluators.reporter import export_failure_snapshot
from evals.cortexbench.schema.scenario_schema import ScenarioRunResult, ScenarioSpec, TurnResult


def _ensure_offline_isolation_env() -> None:
    os.environ.setdefault("LOGGING_ENABLED", "false")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"


async def run_scenario_once(
    scenario: ScenarioSpec,
    *,
    adapter_factory: Callable[[], AgentAdapter] | None = None,
    config: AdapterConfig | None = None,
    live_client: LiveLLMClient | None = None,
    trial: int = 1,
    report_root: Path | None = None,
    run_id: str = "",
) -> ScenarioRunResult:
    """在完全隔离的临时目录中执行单个场景的一次试验。"""
    _ensure_offline_isolation_env()
    workdir = Path(tempfile.mkdtemp(prefix=f"cortexbench_{scenario.id}_t{trial}_"))
    env = SimulatedEnvironment(scenario.initial_env)
    adapter = (
        adapter_factory()
        if adapter_factory
        else CortexAdapter(config or AdapterConfig.for_arm("D_cortex_full"), live_client=live_client)
    )
    budget = BudgetGuard(scenario.budget)
    turn_results: list[TurnResult] = []
    try:
        await adapter.setup(scenario, env, workdir)
        for step in scenario.steps:
            if step.kind == "env_op":
                env.apply_env_op(step.op, step.params, session_id=step.session)
            elif step.kind == "fault_inject":
                env.apply_fault_inject(step.op, step.params)
            elif step.kind == "lifecycle":
                await adapter.trigger_lifecycle(step)
            elif step.kind == "turn":
                if step.side_env_op is not None:
                    env.apply_env_op(step.side_env_op.op, step.side_env_op.params, session_id=step.session)
                res = await adapter.run_turn(step, budget=budget)
                turn_results.append(res)
                if res.budget_exhausted:
                    break
        result = await evaluate_scenario(scenario, env, adapter, turn_results, trial=trial)
        if not result.passed and report_root is not None:
            rid = run_id or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            export_failure_snapshot(
                report_root=report_root,
                run_id=rid,
                scenario=scenario,
                result=result,
                env=env,
                turn_results=turn_results,
            )
        return result
    finally:
        await adapter.teardown()
        shutil.rmtree(workdir, ignore_errors=True)


async def run_suite(
    scenarios: list[ScenarioSpec],
    *,
    config: AdapterConfig | None = None,
    adapter_factory: Callable[[], AgentAdapter] | None = None,
    live_client: LiveLLMClient | None = None,
    trials: int = 3,
    report_root: Path | None = None,
) -> list[ScenarioRunResult]:
    """按指定试验次数运行整个场景集合，返回全部独立运行结果。"""
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    results: list[ScenarioRunResult] = []
    for scenario in scenarios:
        for trial in range(1, max(1, trials) + 1):
            res = await run_scenario_once(
                scenario,
                adapter_factory=adapter_factory,
                config=config,
                live_client=live_client,
                trial=trial,
                report_root=report_root,
                run_id=run_id,
            )
            results.append(res)
    return results
