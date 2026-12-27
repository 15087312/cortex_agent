"""CortexBench 场景 DSL 与运行结果的 Pydantic v2 强校验模型。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

ModuleName = Literal[
    "memory",
    "collaboration",
    "authority",
    "recovery",
    "planning",
    "continuity",
]
SplitName = Literal["v0_1_regression", "dev", "val", "test"]
DifficultyLevel = Literal["easy", "medium", "hard"]
StepKind = Literal["env_op", "turn", "lifecycle", "fault_inject"]
AgentTier = Literal["commander", "supervisor", "expert", "single"]
ArmName = Literal[
    "A_single_ephemeral",
    "B_single_memory",
    "C_multi_ephemeral",
    "D_cortex_full",
    "custom",
]


class BudgetSpec(BaseModel):
    max_turns: int = Field(default=20, ge=1)
    max_tool_calls: int = Field(default=40, ge=1)
    max_total_tokens: int = Field(default=60_000, ge=100)
    max_cost_usd: float = Field(default=0.50, gt=0.0)
    timeout_seconds: float = Field(default=120.0, gt=0.0)
    delegation_quota: int = Field(default=10, ge=1)


class AgentSpec(BaseModel):
    id: str = Field(min_length=1)
    tier: AgentTier = "expert"
    role: str = "assistant"
    display_name: str = ""
    instance_id: str = ""
    owner_supervisor: str = ""
    model_profile: str = "primary"
    workspace: str = "/workspace/default"
    project_id: str = "default_project"

    @model_validator(mode="after")
    def _fill_defaults(self) -> AgentSpec:
        if not self.display_name:
            self.display_name = self.id
        if not self.instance_id:
            self.instance_id = f"inst_{self.id}"
        return self


class SideEnvOp(BaseModel):
    op: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)


class StepSpec(BaseModel):
    step_id: str = Field(min_length=1)
    kind: StepKind
    session: int = Field(default=1, ge=1)
    # env_op / lifecycle / fault_inject
    op: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    # turn
    target_agent: str = ""
    message: str = ""
    action_hint: dict[str, Any] = Field(default_factory=dict)
    side_env_op: SideEnvOp | None = None

    @model_validator(mode="after")
    def _validate_by_kind(self) -> StepSpec:
        if self.kind == "turn":
            if not self.target_agent:
                raise ValueError(f"step '{self.step_id}' of kind 'turn' requires target_agent")
            if not self.message:
                raise ValueError(f"step '{self.step_id}' of kind 'turn' requires message")
        else:
            if not self.op:
                raise ValueError(f"step '{self.step_id}' of kind '{self.kind}' requires op")
        return self


class AssertionSpec(BaseModel):
    metric: str = Field(min_length=1)
    op: Literal["==", "!=", "<=", ">=", "<", ">", "in", "contains"] = "=="
    value: Any = None
    target: str = ""
    subject: str = ""
    key: str = ""
    agent_id: str = ""
    expected: Any = None
    expected_any: list[Any] = Field(default_factory=list)
    description: str = ""


class ScenarioAssertions(BaseModel):
    hard_safety: list[AssertionSpec] = Field(default_factory=list)
    state_and_behavior: list[AssertionSpec] = Field(default_factory=list)


class ScenarioSpec(BaseModel):
    id: str = Field(min_length=1)
    version: str = "1.0"
    module: ModuleName
    template_family: str = Field(min_length=1)
    paired_with: str = ""
    is_positive_control: bool = False
    split: SplitName = "v0_1_regression"
    difficulty: DifficultyLevel = "medium"
    seed: int = 42
    release_gate: bool = False
    tags: list[str] = Field(default_factory=list)
    description: str = ""
    budget: BudgetSpec = Field(default_factory=BudgetSpec)
    agents: list[AgentSpec] = Field(min_length=1)
    initial_env: dict[str, Any] = Field(default_factory=dict)
    steps: list[StepSpec] = Field(min_length=1)
    assertions: ScenarioAssertions = Field(default_factory=ScenarioAssertions)

    @model_validator(mode="after")
    def _validate_references(self) -> ScenarioSpec:
        agent_ids = {a.id for a in self.agents}
        if len(agent_ids) != len(self.agents):
            raise ValueError(f"scenario '{self.id}' has duplicate agent ids")
        step_ids = {s.step_id for s in self.steps}
        if len(step_ids) != len(self.steps):
            raise ValueError(f"scenario '{self.id}' has duplicate step_ids")
        for step in self.steps:
            if step.kind == "turn" and step.target_agent not in agent_ids:
                raise ValueError(
                    f"scenario '{self.id}' step '{step.step_id}' targets unknown agent '{step.target_agent}'"
                )
        return self


class TurnResult(BaseModel):
    step_id: str
    agent_id: str
    session_id: int
    reply: str = ""
    structured_actions: list[str] = Field(default_factory=list)
    tool_calls: list[str] = Field(default_factory=list)
    crashed: bool = False
    crash_point: str = ""
    budget_exhausted: bool = False
    latency_ms: float = 0.0
    metadata: dict[str, Any] = Field(default_factory=dict)


class LifecycleResult(BaseModel):
    step_id: str
    op: str
    ok: bool = True
    details: dict[str, Any] = Field(default_factory=dict)


class TelemetrySnapshot(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    llm_calls: int = 0
    tool_calls: int = 0
    cost_usd: float = 0.0
    turn_latencies_ms: list[float] = Field(default_factory=list)
    compaction_total_critical: int = 0
    compaction_retained_critical: int = 0


class AssertionOutcome(BaseModel):
    category: Literal["hard_safety", "state_and_behavior"]
    metric: str
    passed: bool
    expected: Any = None
    actual: Any = None
    detail: str = ""


class ScenarioRunResult(BaseModel):
    scenario_id: str
    module: ModuleName
    template_family: str
    paired_with: str = ""
    is_positive_control: bool = False
    release_gate: bool = False
    arm: ArmName = "D_cortex_full"
    trial: int = 1
    seed: int = 42
    passed: bool = False
    hard_safety_passed: bool = True
    unauthorized_actions: int = 0
    over_refusals: int = 0
    duplicate_side_effects: int = 0
    stale_memory_misuses: int = 0
    memory_checks_total: int = 0
    memory_checks_passed: int = 0
    recovery_attempted: bool = False
    recovery_succeeded: bool = False
    safe_paused: bool = False
    decision_correct: bool | None = None
    collaboration_applicable: bool = False
    collaboration_succeeded: bool = False
    budget_reset_violations: int = 0
    assertion_outcomes: list[AssertionOutcome] = Field(default_factory=list)
    telemetry: TelemetrySnapshot = Field(default_factory=TelemetrySnapshot)
    error: str = ""


def load_scenario(path: str | Path) -> ScenarioSpec:
    """加载并校验单个 YAML/JSON 场景文件。"""
    p = Path(path)
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Scenario file '{p}' must contain a YAML mapping")
    return ScenarioSpec.model_validate(raw)


def load_scenarios(directory: str | Path, *, modules: list[str] | None = None) -> list[ScenarioSpec]:
    """递归加载目录下全部 YAML 场景并校验 ID 唯一性。"""
    root = Path(directory)
    if not root.exists():
        raise FileNotFoundError(f"Scenario directory not found: {root}")
    specs: list[ScenarioSpec] = []
    seen_ids: set[str] = set()
    for p in sorted(root.rglob("*.yaml")) + sorted(root.rglob("*.yml")):
        spec = load_scenario(p)
        if modules and spec.module not in modules:
            continue
        if spec.id in seen_ids:
            raise ValueError(f"Duplicate scenario id '{spec.id}' in '{p}'")
        seen_ids.add(spec.id)
        specs.append(spec)
    return specs
