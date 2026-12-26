"""Risk 模式轮次控制器与活跃运行注册表。

设计依据：docs/RISK_MODE_ARCHITECTURE.md §3.2 / §4。
- 固定模式：必须完成配置轮数（提前共识时剩余轮次用于找反例/核实证据）。
- 自适应模式：达到 min_rounds 后，若全部验收通过且无阻断问题即可结束；
  连续 stagnation_rounds 轮无新增证据且无可行新检查时提前收尾。
- 取消、安全拦截、预算耗尽和不可恢复故障优先于固定轮数。
"""
from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from modules.thinking.risk.contracts import RiskSettingsModel, StopReason


def should_continue_after_review(
    *,
    settings: RiskSettingsModel,
    completed_rounds: int,
    all_checks_passed: bool,
    has_blocking_issues: bool,
    has_new_evidence: bool,
    has_feasible_checks: bool,
    consecutive_stagnant_rounds: int,
    suggest_stop: bool = False,
) -> tuple[bool, Optional[StopReason]]:
    """评审完成后判断是否继续下一轮。

    Returns: (continue_flag, stop_reason_if_stopping)
    """
    if settings.round_policy == "fixed":
        if completed_rounds >= settings.rounds:
            return False, StopReason.FIXED_COMPLETED
        return True, None

    # adaptive
    if completed_rounds >= settings.rounds:
        return False, StopReason.MAX_ROUNDS_REACHED
    if completed_rounds >= settings.min_rounds:
        if suggest_stop and not has_blocking_issues:
            return False, StopReason.ADAPTIVE_CONSENSUS
        if all_checks_passed and not has_blocking_issues:
            return False, StopReason.ADAPTIVE_CONSENSUS
        if (
            not has_new_evidence
            and not has_feasible_checks
            and consecutive_stagnant_rounds >= settings.stagnation_rounds
        ):
            return False, StopReason.ADAPTIVE_STAGNATED
    return True, None


@dataclass
class ActiveRiskRun:
    session_id: str
    run_id: str
    generation: int
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    interjections: asyncio.Queue = field(default_factory=asyncio.Queue)
    task: Optional[asyncio.Task] = None
    _seen_interjection_ids: set[str] = field(default_factory=set)

    def request_cancel(self) -> None:
        self.cancel_event.set()
        if self.task and not self.task.done():
            self.task.cancel()

    def enqueue_interjection(self, message_id: str, content: str) -> bool:
        """按消息 ID 去重投递用户补充到当前 run 控制队列。"""
        if message_id and message_id in self._seen_interjection_ids:
            return False
        if message_id:
            self._seen_interjection_ids.add(message_id)
        self.interjections.put_nowait({"message_id": message_id, "content": content})
        return True


class ActiveRiskRunRegistry:
    """按 session_id 维护当前活跃 Risk 任务（支持按 run_id 精确停止）。"""

    def __init__(self) -> None:
        self._runs: Dict[str, ActiveRiskRun] = {}
        self._lock = threading.Lock()

    def register(self, run: ActiveRiskRun) -> bool:
        with self._lock:
            existing = self._runs.get(run.session_id)
            if existing is not None and not existing.cancel_event.is_set():
                return False
            self._runs[run.session_id] = run
            return True

    def get(self, session_id: str) -> Optional[ActiveRiskRun]:
        with self._lock:
            return self._runs.get(session_id)

    def unregister(self, session_id: str, run_id: str) -> None:
        with self._lock:
            cur = self._runs.get(session_id)
            if cur is not None and cur.run_id == run_id:
                self._runs.pop(session_id, None)

    def stop(self, session_id: str, *, run_id: Optional[str] = None) -> bool:
        """停止活跃任务；若指定了 run_id 且与当前不符，绝不误停新任务。"""
        with self._lock:
            cur = self._runs.get(session_id)
            if cur is None:
                return False
            if run_id and cur.run_id != run_id:
                return False
            cur.request_cancel()
            return True


_registry: Optional[ActiveRiskRunRegistry] = None
_registry_lock = threading.Lock()


def get_active_risk_run_registry() -> ActiveRiskRunRegistry:
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                _registry = ActiveRiskRunRegistry()
    return _registry
