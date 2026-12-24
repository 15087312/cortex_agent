"""会话级全局委托与返工预算控制（SessionDelegationBudget）。

防止通过换新 ModelRunner、反复 resume_delegation / resume_agent 或超长接力链
绕过单实例 MAX_WAKEUP_CYCLES 造成无限循环与成本失控。
"""
from __future__ import annotations

import os
import threading
from collections import OrderedDict
from typing import Any, Dict, Tuple

MAX_TRACKED_SESSIONS = 256


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    if not raw or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
        return max(1, val)
    except (TypeError, ValueError):
        return default


def max_session_delegations() -> int:
    """单会话总委托上限（默认 32，支持环境变量 CORTEX_MAX_SESSION_DELEGATIONS 覆写）。"""
    return _env_positive_int("CORTEX_MAX_SESSION_DELEGATIONS", 32)


def max_task_rework_depth() -> int:
    """单任务返工/续跑深度上限（默认 8，支持环境变量 CORTEX_MAX_TASK_REWORK_DEPTH 覆写）。"""
    return _env_positive_int("CORTEX_MAX_TASK_REWORK_DEPTH", 8)


def max_pipeline_role_repeats() -> int:
    """单条接力流水线中同一角色最大重复次数（默认 2，支持 CORTEX_MAX_PIPELINE_ROLE_REPEATS 覆写）。"""
    return _env_positive_int("CORTEX_MAX_PIPELINE_ROLE_REPEATS", 2)


class SessionDelegationBudget:
    """单会话共享的线程安全委托与返工预算计数器。"""

    def __init__(self, session_id: str = "") -> None:
        self.session_id = session_id
        self._lock = threading.Lock()
        self._total_delegations: int = 0
        self._rework_depth: Dict[str, int] = {}

    def _limits(self) -> Tuple[int, int]:
        return max_session_delegations(), max_task_rework_depth()

    def can_consume(
        self,
        origin_task_id: str = "",
        *,
        is_rework_or_resume: bool = False,
        count: int = 1,
    ) -> Tuple[bool, str]:
        """只读预检（不扣费），用于 delegate_pipeline 启动前预检整条链步数。"""
        n = max(1, int(count))
        max_total, max_rework = self._limits()
        task_key = str(origin_task_id or "").strip()
        with self._lock:
            if self._total_delegations + n > max_total:
                return (
                    False,
                    f"会话总委托次数已达上限（当前 {self._total_delegations}/{max_total}，本次请求 {n} 次）",
                )
            if is_rework_or_resume and task_key:
                cur_rw = self._rework_depth.get(task_key, 0)
                if cur_rw + n > max_rework:
                    return (
                        False,
                        f"任务 {task_key} 返工/续跑深度已达上限（当前 {cur_rw}/{max_rework}）",
                    )
        return True, ""

    def try_consume_delegation(
        self,
        origin_task_id: str = "",
        *,
        is_rework_or_resume: bool = False,
        count: int = 1,
    ) -> Tuple[bool, str, bool]:
        """原子预扣委托预算；返回 (ok, error_reason, counted_as_rework)。"""
        n = max(1, int(count))
        max_total, max_rework = self._limits()
        task_key = str(origin_task_id or "").strip()
        with self._lock:
            if self._total_delegations + n > max_total:
                return (
                    False,
                    f"会话总委托次数已达上限（当前 {self._total_delegations}/{max_total}，本次请求 {n} 次）",
                    False,
                )
            counted_rw = False
            if is_rework_or_resume and task_key:
                cur_rw = self._rework_depth.get(task_key, 0)
                if cur_rw + n > max_rework:
                    return (
                        False,
                        f"任务 {task_key} 返工/续跑深度已达上限（当前 {cur_rw}/{max_rework}）",
                        False,
                    )
                self._rework_depth[task_key] = cur_rw + n
                counted_rw = True
            self._total_delegations += n
            return True, "", counted_rw

    def refund(
        self,
        origin_task_id: str = "",
        *,
        counted_as_rework: bool = False,
        count: int = 1,
    ) -> None:
        """派发失败或异常时退还已预扣的预算。"""
        n = max(1, int(count))
        task_key = str(origin_task_id or "").strip()
        with self._lock:
            self._total_delegations = max(0, self._total_delegations - n)
            if counted_as_rework and task_key and task_key in self._rework_depth:
                nxt = max(0, self._rework_depth[task_key] - n)
                if nxt == 0:
                    self._rework_depth.pop(task_key, None)
                else:
                    self._rework_depth[task_key] = nxt

    def is_exhausted(self, origin_task_id: str = "") -> bool:
        """当前会话总委托或指定任务返工深度是否已触顶。"""
        max_total, max_rework = self._limits()
        task_key = str(origin_task_id or "").strip()
        with self._lock:
            if self._total_delegations >= max_total:
                return True
            if task_key and self._rework_depth.get(task_key, 0) >= max_rework:
                return True
            return False

    def snapshot(self) -> Dict[str, Any]:
        max_total, max_rework = self._limits()
        with self._lock:
            return {
                "session_id": self.session_id,
                "total_delegations": self._total_delegations,
                "max_session_delegations": max_total,
                "rework_depth": dict(self._rework_depth),
                "max_task_rework_depth": max_rework,
            }


_session_budgets: "OrderedDict[str, SessionDelegationBudget]" = OrderedDict()
_budgets_lock = threading.Lock()


def get_session_budget(session_id: str) -> SessionDelegationBudget:
    """按 session_id 获取共享预算实例；空 session_id 返回临时独立实例避免测试互染。"""
    sid = str(session_id or "").strip()
    if not sid:
        return SessionDelegationBudget("")
    with _budgets_lock:
        budget = _session_budgets.get(sid)
        if budget is not None:
            _session_budgets.move_to_end(sid)
            return budget
        budget = SessionDelegationBudget(sid)
        _session_budgets[sid] = budget
        while len(_session_budgets) > MAX_TRACKED_SESSIONS:
            _session_budgets.popitem(last=False)
        return budget


def drop_session_budget(session_id: str) -> None:
    sid = str(session_id or "").strip()
    if not sid:
        return
    with _budgets_lock:
        _session_budgets.pop(sid, None)


def clear_all_session_budgets() -> None:
    with _budgets_lock:
        _session_budgets.clear()
