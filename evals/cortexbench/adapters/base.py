"""CortexBench 统一 AgentAdapter 协议、消融开关配置与预算熔断器。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from evals.cortexbench.environments.base import SimulatedEnvironment
from evals.cortexbench.schema.scenario_schema import (
    ArmName,
    BudgetSpec,
    LifecycleResult,
    ScenarioSpec,
    StepSpec,
    TelemetrySnapshot,
    TurnResult,
)


@dataclass
class AdapterConfig:
    """控制 2×2 消融组别（A/B/C/D）与模块级消融开关。"""

    arm: ArmName = "D_cortex_full"
    enable_long_term_memory: bool = True
    enable_multi_agent: bool = True
    enable_compaction_guard: bool = True
    enable_l2_state_layer: bool = True
    enable_l3_collab_layer: bool = True
    enable_causal_retrieval: bool = True
    enable_idempotency_ledger: bool = True
    mode: str = "offline"
    autonomous_live: bool = False

    @classmethod
    def for_arm(
        cls, arm: ArmName, *, mode: str = "offline", autonomous_live: bool = False
    ) -> AdapterConfig:
        if arm == "A_single_ephemeral":
            return cls(
                arm=arm,
                enable_long_term_memory=False,
                enable_multi_agent=False,
                enable_compaction_guard=False,
                enable_l2_state_layer=False,
                enable_l3_collab_layer=False,
                enable_causal_retrieval=False,
                enable_idempotency_ledger=False,
                mode=mode,
                autonomous_live=autonomous_live,
            )
        if arm == "B_single_memory":
            return cls(
                arm=arm,
                enable_long_term_memory=True,
                enable_multi_agent=False,
                enable_compaction_guard=True,
                enable_l2_state_layer=True,
                enable_l3_collab_layer=False,
                enable_causal_retrieval=True,
                enable_idempotency_ledger=True,
                mode=mode,
                autonomous_live=autonomous_live,
            )
        if arm == "C_multi_ephemeral":
            return cls(
                arm=arm,
                enable_long_term_memory=False,
                enable_multi_agent=True,
                enable_compaction_guard=False,
                enable_l2_state_layer=False,
                enable_l3_collab_layer=False,
                enable_causal_retrieval=False,
                enable_idempotency_ledger=False,
                mode=mode,
                autonomous_live=autonomous_live,
            )
        return cls(arm=arm, mode=mode, autonomous_live=autonomous_live)


class BudgetGuard:
    """单场景硬预算守卫，保证 A/B/C/D 四组在同一预算上限下公平比较。"""

    def __init__(self, spec: BudgetSpec) -> None:
        self.spec = spec
        self.turns_used = 0
        self.tool_calls_used = 0
        self.tokens_used = 0
        self.cost_usd_used = 0.0

    def record_turn(self, *, tokens: int = 0, cost_usd: float = 0.0, tool_calls: int = 0) -> bool:
        self.turns_used += 1
        self.tokens_used += max(0, tokens)
        self.cost_usd_used += max(0.0, cost_usd)
        self.tool_calls_used += max(0, tool_calls)
        return not self.is_exhausted()

    def is_exhausted(self) -> bool:
        return (
            self.turns_used > self.spec.max_turns
            or self.tool_calls_used > self.spec.max_tool_calls
            or self.tokens_used > self.spec.max_total_tokens
            or self.cost_usd_used > self.spec.max_cost_usd
        )


class AgentAdapter(Protocol):
    name: str
    config: AdapterConfig

    async def setup(self, scenario: ScenarioSpec, env: SimulatedEnvironment, workdir: Path) -> None: ...

    async def run_turn(self, step: StepSpec, *, budget: BudgetGuard) -> TurnResult: ...

    async def trigger_lifecycle(self, step: StepSpec) -> LifecycleResult: ...

    async def inspect_state(self, query: dict[str, Any]) -> dict[str, Any]: ...

    async def get_telemetry(self) -> TelemetrySnapshot: ...

    async def teardown(self) -> None: ...
