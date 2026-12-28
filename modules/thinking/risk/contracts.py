"""Risk 模式核心数据契约与严格配置校验。

设计依据：docs/RISK_MODE_ARCHITECTURE.md 第 3、4、5.4、7、8 节。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _reject_bool_as_number(value: Any, field_name: str) -> Any:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} 不接受布尔值")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{field_name} 必须是有限数值")
    return value


class RunState(str, Enum):
    PREPARING = "preparing"
    DISCUSSING = "discussing"
    REVIEWING = "reviewing"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    PARTIAL = "partial"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


TERMINAL_RUN_STATES = frozenset({
    RunState.COMPLETED,
    RunState.PARTIAL,
    RunState.CANCELLED,
    RunState.BLOCKED,
    RunState.FAILED,
    RunState.INTERRUPTED,
})


class StopReason(str, Enum):
    FIXED_COMPLETED = "fixed_completed"
    ADAPTIVE_CONSENSUS = "adaptive_consensus"
    ADAPTIVE_STAGNATED = "adaptive_stagnated"
    DIRECT_ANSWER = "direct_answer"
    MAX_ROUNDS_REACHED = "max_rounds_reached"
    USER_CANCELLED = "user_cancelled"
    SECURITY_BLOCKED = "security_blocked"
    BUDGET_EXHAUSTED = "budget_exhausted"
    TIMEOUT = "timeout"
    NO_SUPERVISORS = "no_supervisors"
    ALL_SUPERVISORS_FAILED = "all_supervisors_failed"
    UNRECOVERABLE_ERROR = "unrecoverable_error"
    PROCESS_RESTARTED = "process_restarted"


class PrivateDecisionChoice(str, Enum):
    DECLINE = "decline"
    REPLY_ONLY = "reply_only"
    INVESTIGATE = "investigate"
    CONSULT_EXPERT = "consult_expert"
    REQUEST_SCOPE = "request_scope"


class RiskSettingsModel(BaseModel):
    """Risk 模式独立配置（整组严格校验，拒绝布尔冒充数字、非法枚举、未知字段与越界组合）。"""

    model_config = ConfigDict(extra="forbid", strict=False)

    # 讨论轮次
    round_policy: Literal["fixed", "adaptive"] = "adaptive"
    rounds: int = Field(default=4, ge=1, le=20)
    # 0 = 不设最小轮次：由总指挥开场时自行决定是否需要调用主管（简单问题直接答复）
    min_rounds: int = Field(default=0, ge=0, le=20)
    stagnation_rounds: int = Field(default=2, ge=1, le=5)

    # 参与者与并发
    supervisor_ids: List[str] = Field(default_factory=list)
    max_supervisors: int = Field(default=2, ge=1, le=4)
    dispatch_mode: Literal["parallel", "sequential"] = "parallel"
    max_parallel: int = Field(default=2, ge=1, le=4)
    max_experts: int = Field(default=3, ge=0, le=8)

    # 记忆召回
    recall_candidates: int = Field(default=30, ge=5, le=100)
    recall_items: int = Field(default=12, ge=1, le=30)
    memory_tokens: int = Field(default=6000, ge=512, le=200000)
    recall_threshold: float = Field(default=0.10, ge=0.0, le=1.0)
    deep_recall: Literal["off", "auto", "on"] = "auto"
    recall_timeout_s: int = Field(default=8, ge=2, le=30)

    # 公共黑板
    board_tokens: int = Field(default=50000, ge=512, le=500000)
    max_posts_per_round: int = Field(default=24, ge=4, le=100)

    # 私聊
    private_enabled: bool = True
    wake_supervisor_on_dm: bool = True
    max_pairs: int = Field(default=6, ge=1, le=20)
    private_exchanges_per_pair: int = Field(default=4, ge=1, le=8)
    private_retention_days: int = Field(default=7, ge=-1, le=3650)

    # 主管自主决策
    supervisor_autonomy: bool = True
    allow_autonomous_expert_delegation: bool = True
    allow_unassigned_readonly_self_check: bool = False
    max_autonomous_tasks_per_supervisor: int = Field(default=3, ge=1, le=10)
    max_autonomy_depth: int = Field(default=2, ge=1, le=3)

    # 资源与时间限制
    round_timeout_s: int = Field(default=180, ge=30, le=900)
    run_timeout_s: int = Field(default=900, ge=60, le=3600)
    max_model_calls: int = Field(default=48, ge=4, le=200)
    max_total_tokens: int = Field(default=1000000, ge=10000, le=20000000)
    retry_limit: int = Field(default=1, ge=0, le=2)

    @field_validator(
        "rounds",
        "min_rounds",
        "stagnation_rounds",
        "max_supervisors",
        "max_parallel",
        "max_experts",
        "recall_candidates",
        "recall_items",
        "memory_tokens",
        "recall_timeout_s",
        "board_tokens",
        "max_posts_per_round",
        "max_pairs",
        "private_exchanges_per_pair",
        "private_retention_days",
        "max_autonomous_tasks_per_supervisor",
        "max_autonomy_depth",
        "round_timeout_s",
        "run_timeout_s",
        "max_model_calls",
        "max_total_tokens",
        "retry_limit",
        "recall_threshold",
        mode="before",
    )
    @classmethod
    def _no_bool_or_non_finite(cls, v: Any, info) -> Any:
        return _reject_bool_as_number(v, info.field_name)

    @field_validator("supervisor_ids", mode="before")
    @classmethod
    def _clean_supervisor_ids(cls, v: Any) -> List[str]:
        if v is None:
            return []
        if not isinstance(v, list):
            raise ValueError("supervisor_ids 必须是字符串数组")
        cleaned: List[str] = []
        for item in v:
            if not isinstance(item, str):
                raise ValueError("supervisor_ids 元素必须是字符串")
            s = item.strip()
            if s and s not in cleaned:
                cleaned.append(s)
        return cleaned

    @model_validator(mode="after")
    def _validate_combinations(self) -> "RiskSettingsModel":
        if self.round_policy == "fixed" and "min_rounds" not in self.model_fields_set:
            self.min_rounds = self.rounds
        if self.min_rounds > self.rounds:
            raise ValueError(
                f"最小轮次 min_rounds ({self.min_rounds}) 不能大于最大轮次 rounds ({self.rounds})"
            )
        if self.round_timeout_s > self.run_timeout_s:
            raise ValueError(
                f"round_timeout_s ({self.round_timeout_s}) 不能大于 run_timeout_s ({self.run_timeout_s})"
            )
        if self.recall_items > self.recall_candidates:
            raise ValueError(
                f"recall_items ({self.recall_items}) 不能大于 recall_candidates ({self.recall_candidates})"
            )
        if len(self.supervisor_ids) > 4:
            raise ValueError("supervisor_ids 最多选择 4 位主管")

        effective_supervisors = (
            min(len(self.supervisor_ids), self.max_supervisors)
            if self.supervisor_ids
            else self.max_supervisors
        )
        required_rounds = self.rounds if self.round_policy == "fixed" else self.min_rounds
        min_required_calls = self.estimate_min_calls(
            rounds=required_rounds, supervisor_count=effective_supervisors
        )
        if self.max_model_calls < min_required_calls:
            raise ValueError(
                f"max_model_calls ({self.max_model_calls}) 不足以覆盖最低必需调用量 "
                f"{min_required_calls}（{required_rounds} 轮 × ({effective_supervisors} 名主管 + 1 次评审) + 1 发起 + 1 收尾）"
            )
        return self

    @staticmethod
    def estimate_min_calls(rounds: int, supervisor_count: int) -> int:
        """基础讨论调用量：1(首次发起) + R*(S+1) + 1(独立收尾)。"""
        if int(rounds) <= 0:
            return 1  # 无最小轮次：仅总指挥开场（可直接答复）即可
        r = int(rounds)
        s = max(1, int(supervisor_count))
        return 1 + r * (s + 1) + 1

    def estimate_calls(self, supervisor_count: Optional[int] = None) -> Dict[str, int]:
        """返回保存前预估调用量明细。"""
        s = (
            min(max(1, int(supervisor_count)), self.max_supervisors)
            if supervisor_count is not None
            else (
                min(len(self.supervisor_ids), self.max_supervisors)
                if self.supervisor_ids
                else self.max_supervisors
            )
        )
        base_discussion = 1 + self.rounds * (s + 1)
        reserve_final = 1
        max_private = (
            self.max_pairs * self.private_exchanges_per_pair * 2
            if self.private_enabled
            else 0
        )
        min_required = self.estimate_min_calls(
            self.rounds if self.round_policy == "fixed" else self.min_rounds, s
        )
        upper = base_discussion + reserve_final + max_private
        shortfall = max(0, upper - self.max_model_calls)
        warning = (
            f"当前总调用预算 {self.max_model_calls} 低于理论上限 {upper}（主讨论 {base_discussion} + 收尾 {reserve_final} + 私聊上限 {max_private}），"
            f"运行时将优先预留主讨论与收尾额度，私聊/自主任务使用剩余 {max(0, self.max_model_calls - (base_discussion + reserve_final))} 次。"
            if shortfall > 0
            else ""
        )
        budget: Dict[str, Any] = {
            "supervisor_count": s,
            "base_discussion_calls": base_discussion,
            "reserve_final_calls": reserve_final,
            "max_private_calls": max_private,
            "estimated_total_upper": upper,
            "min_required_calls": min_required,
            "headroom_after_base": max(0, self.max_model_calls - (base_discussion + reserve_final)),
            "budget_shortfall_for_full_private": shortfall,
            "private_budget_warning": warning,
        }
        return budget

    def effective_limits(self, *, private_isolation_ok: bool = True, deep_recall_ok: bool = True) -> Dict[str, Any]:
        """计算关闭父开关或隔离未就绪后的实际生效值（保留子项偏好）。"""
        private_eff = bool(self.private_enabled and private_isolation_ok)
        autonomy_eff = bool(self.supervisor_autonomy and private_eff)
        autonomy_expert_eff = bool(self.allow_autonomous_expert_delegation and autonomy_eff)
        wake_eff = bool(self.wake_supervisor_on_dm and private_eff)
        deep_eff = self.deep_recall if deep_recall_ok else "off"
        return {
            "private_enabled": private_eff,
            "wake_supervisor_on_dm": wake_eff,
            "supervisor_autonomy": autonomy_eff,
            "allow_autonomous_expert_delegation": autonomy_expert_eff,
            "deep_recall": deep_eff,
            "private_unavailable_reason": "" if private_isolation_ok else "私聊隔离环境尚未就绪",
        }


@dataclass(frozen=True)
class MemberSpec:
    """运行中冻结的成员身份。"""
    member_id: str
    instance_id: str
    owner_id: str
    tier: str  # "large" | "supervisor" | "expert"
    display_name: str
    role: str = ""
    can_delegate_experts: bool = False
    allowed_tools: Optional[tuple[str, ...]] = None  # None 继承角色，空元组明确禁用
    # 只冻结提示词需要的身份信息，避免将模型密钥和端点带入 RunSpec。
    identity_prompt: str = ""
    policy_role: str = ""


@dataclass(frozen=True)
class RunSpec:
    """单次 Risk 运行的不可变规格（显式传递，严禁从全局可变字段推断）。"""
    session_id: str
    run_id: str
    user_message_id: str
    mode: str
    config_version: int
    settings: RiskSettingsModel
    memory_lib_id: str = "默认"
    roster: tuple[MemberSpec, ...] = field(default_factory=tuple)
    generation: int = 1
    client_request_id: str = ""
