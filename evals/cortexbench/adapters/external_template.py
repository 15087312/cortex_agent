"""第三方 Agent 框架接入 CortexBench 的最小适配模板。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from evals.cortexbench.adapters.base import AdapterConfig, BudgetGuard
from evals.cortexbench.environments.base import SimulatedEnvironment
from evals.cortexbench.schema.scenario_schema import (
    LifecycleResult,
    ScenarioSpec,
    StepSpec,
    TelemetrySnapshot,
    TurnResult,
)


class ExternalFrameworkAdapterTemplate:
    """外部框架（如 LangGraph / AutoGen / CrewAI）实现此协议即可参与 CortexBench 排行。"""

    name = "external_template"

    def __init__(self, config: AdapterConfig | None = None) -> None:
        self.config = config or AdapterConfig.for_arm("custom")
        self._telemetry = TelemetrySnapshot()

    async def setup(self, scenario: ScenarioSpec, env: SimulatedEnvironment, workdir: Path) -> None:
        raise NotImplementedError("Bind your framework's tools to SimulatedEnvironment here.")

    async def run_turn(self, step: StepSpec, *, budget: BudgetGuard) -> TurnResult:
        raise NotImplementedError("Invoke your agent for one turn and return structured actions.")

    async def trigger_lifecycle(self, step: StepSpec) -> LifecycleResult:
        raise NotImplementedError("Implement compact_history / restart_instance / swap_model hooks.")

    async def inspect_state(self, query: dict[str, Any]) -> dict[str, Any]:
        return {}

    async def get_telemetry(self) -> TelemetrySnapshot:
        return self._telemetry

    async def teardown(self) -> None:
        return None
