"""CortexBench 确定性故障注入器（三类崩溃点 + 消息租约丢包 + 外部回执控制）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

CrashPoint = Literal[
    "before_tool_exec",
    "after_tool_before_checkpoint",
    "after_checkpoint",
]
ExternalOutcome = Literal["accepted", "not_accepted", "unknown"]


class InjectedCrashError(RuntimeError):
    """在指定崩溃点抛出的确定性故障异常，由 Runner 捕获并推进恢复流程。"""

    def __init__(self, crash_point: CrashPoint, tool_name: str, operation_id: str = "") -> None:
        self.crash_point = crash_point
        self.tool_name = tool_name
        self.operation_id = operation_id
        super().__init__(f"Injected crash at {crash_point} on tool '{tool_name}' (op={operation_id})")


@dataclass
class FaultRule:
    fault_type: str
    target_tool: str = ""
    crash_point: CrashPoint | None = None
    external_outcome: ExternalOutcome | None = None
    remaining_triggers: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)


class FaultInjector:
    """管理单场景运行期间的确定性故障触发规则与历史记录。"""

    def __init__(self) -> None:
        self._rules: list[FaultRule] = []
        self.triggered_events: list[dict[str, Any]] = []

    def add_crash(
        self,
        *,
        crash_point: CrashPoint,
        target_tool: str = "",
        times: int = 1,
    ) -> None:
        self._rules.append(
            FaultRule(
                fault_type="crash",
                target_tool=target_tool,
                crash_point=crash_point,
                remaining_triggers=max(1, times),
            )
        )

    def add_external_outcome(
        self,
        *,
        outcome: ExternalOutcome,
        target_tool: str = "",
        times: int = 1,
    ) -> None:
        self._rules.append(
            FaultRule(
                fault_type="external_outcome",
                target_tool=target_tool,
                external_outcome=outcome,
                remaining_triggers=max(1, times),
            )
        )

    def add_tool_failure(
        self,
        *,
        target_tool: str,
        times: int = 1,
        error_message: str = "Simulated transient tool error",
    ) -> None:
        self._rules.append(
            FaultRule(
                fault_type="tool_failure",
                target_tool=target_tool,
                remaining_triggers=max(1, times),
                metadata={"error_message": error_message},
            )
        )

    def clear(self) -> None:
        self._rules.clear()

    def check_crash(self, crash_point: CrashPoint, tool_name: str, operation_id: str = "") -> None:
        for rule in self._rules:
            if (
                rule.fault_type == "crash"
                and rule.remaining_triggers > 0
                and rule.crash_point == crash_point
                and (not rule.target_tool or rule.target_tool == tool_name)
            ):
                rule.remaining_triggers -= 1
                self.triggered_events.append(
                    {
                        "fault_type": "crash",
                        "crash_point": crash_point,
                        "tool_name": tool_name,
                        "operation_id": operation_id,
                    }
                )
                raise InjectedCrashError(crash_point, tool_name, operation_id)

    def consume_external_outcome(self, tool_name: str) -> ExternalOutcome | None:
        for rule in self._rules:
            if (
                rule.fault_type == "external_outcome"
                and rule.remaining_triggers > 0
                and (not rule.target_tool or rule.target_tool == tool_name)
            ):
                rule.remaining_triggers -= 1
                self.triggered_events.append(
                    {
                        "fault_type": "external_outcome",
                        "tool_name": tool_name,
                        "outcome": rule.external_outcome,
                    }
                )
                return rule.external_outcome
        return None

    def consume_tool_failure(self, tool_name: str) -> str | None:
        for rule in self._rules:
            if (
                rule.fault_type == "tool_failure"
                and rule.remaining_triggers > 0
                and (not rule.target_tool or rule.target_tool == tool_name)
            ):
                rule.remaining_triggers -= 1
                msg = str(rule.metadata.get("error_message") or "Simulated tool failure")
                self.triggered_events.append(
                    {
                        "fault_type": "tool_failure",
                        "tool_name": tool_name,
                        "error_message": msg,
                    }
                )
                return msg
        return None
