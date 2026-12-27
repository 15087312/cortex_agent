"""Risk 模式预算预占、已发起标记、结算、退款与必需轮次保护。

设计依据：docs/RISK_MODE_ARCHITECTURE.md §7。
- 每次调用前原子预占次数及估算 token。
- 调用前发送失败（status == "reserved"）可按 reservation_id 幂等退还。
- 一旦 mark_dispatched() 标记为已发起（status == "dispatched"），禁止退款；
  调用抛错或缺 usage 时必须按保守估计结算。
- 优先保留必需轮次与收尾调用额度，先裁剪可选私聊、自主调查与额外讨论。
"""
from __future__ import annotations

import asyncio
import threading
import uuid
from dataclasses import dataclass
from typing import Dict, Optional, Tuple


class TurnBudgetExhausted(RuntimeError):
    """本回合无法在保留必需调用的前提下继续。"""


@dataclass(frozen=True)
class TurnBudget:
    tracker: RiskBudgetTracker
    reservation: str
    cancel_event: Optional[asyncio.Event] = None


@dataclass
class _Reservation:
    reservation_id: str
    category: str  # "required" | "optional_private" | "optional_autonomy" | "optional_extra"
    estimated_tokens: int
    status: str = "reserved"  # "reserved" | "dispatched" | "settled" | "refunded"
    actual_tokens: int = 0


class RiskBudgetTracker:
    """线程安全的单 run 调用次数与 token 预算账本。"""

    def __init__(
        self,
        *,
        max_model_calls: int,
        max_total_tokens: int,
        reserve_final_calls: int = 1,
    ) -> None:
        self.max_model_calls = max(1, int(max_model_calls))
        self.max_total_tokens = max(1, int(max_total_tokens))
        self.reserve_final_calls = max(0, int(reserve_final_calls))
        self._lock = threading.Lock()
        self._reservations: Dict[str, _Reservation] = {}
        self._active_calls = 0
        self._active_tokens = 0
        self._settled_calls = 0
        self._settled_tokens = 0
        self._protected_required_calls = 0

    def reserve(
        self,
        *,
        estimated_tokens: int = 2000,
        category: str = "required",
        remaining_required_calls: int = 0,
        reservation_id: Optional[str] = None,
    ) -> Tuple[bool, str, str]:
        """原子预占一次模型调用预算。"""
        rid = reservation_id or f"rsv_{uuid.uuid4().hex[:12]}"
        est = max(0, int(estimated_tokens))
        with self._lock:
            existing = self._reservations.get(rid)
            if existing is not None:
                return existing.status != "refunded", "duplicate_reservation", rid

            used_calls = self._active_calls + self._settled_calls
            used_tokens = self._active_tokens + self._settled_tokens

            protected = 0
            if category != "required":
                protected = max(
                    self.reserve_final_calls,
                    self._protected_required_calls,
                    max(0, int(remaining_required_calls)),
                )

            if used_calls + 1 + protected > self.max_model_calls:
                return False, "call_budget_exhausted", rid
            if used_tokens + est > self.max_total_tokens:
                return False, "token_budget_exhausted", rid

            self._reservations[rid] = _Reservation(
                reservation_id=rid,
                category=category,
                estimated_tokens=est,
            )
            self._active_calls += 1
            self._active_tokens += est
            return True, "reserved", rid

    def set_remaining_required_calls(self, count: int) -> None:
        """动态更新主讨论+收尾必需预留调用数（优先保护主流程不被私聊/自主任务挤占）。"""
        with self._lock:
            self._protected_required_calls = max(self.reserve_final_calls, max(0, int(count)))

    def has_optional_call(self) -> bool:
        with self._lock:
            protected = max(self.reserve_final_calls, self._protected_required_calls)
            return self._active_calls + self._settled_calls + protected < self.max_model_calls

    def resize(self, reservation_id: str, estimated_tokens: int) -> bool:
        """装配完工具和记忆后，按完整请求修正预占，超额时由调用方降级或退款。"""
        with self._lock:
            res = self._reservations[reservation_id]
            if res.status != "reserved":
                return False
            diff = estimated_tokens - res.estimated_tokens
            if self._active_tokens + self._settled_tokens + diff > self.max_total_tokens:
                return False
            self._active_tokens += diff
            res.estimated_tokens = estimated_tokens
            return True

    def mark_dispatched(self, reservation_id: str) -> bool:
        """标记调用已真实发起；此后严禁退款，失败必须保守结算。"""
        with self._lock:
            res = self._reservations.get(reservation_id)
            if res is None or res.status != "reserved":
                return False
            res.status = "dispatched"
            return True

    def settle(self, reservation_id: str, *, actual_tokens: Optional[int] = None) -> bool:
        """按实际 usage 结算；缺 usage 时按保守估计结算。"""
        with self._lock:
            res = self._reservations.get(reservation_id)
            if res is None or res.status not in ("reserved", "dispatched"):
                return False
            used = res.estimated_tokens if actual_tokens is None else max(0, int(actual_tokens))
            res.status = "settled"
            res.actual_tokens = used
            self._active_calls -= 1
            self._active_tokens -= res.estimated_tokens
            self._settled_calls += 1
            self._settled_tokens += used
            return True

    def refund(self, reservation_id: str) -> bool:
        """仅在调用未发起前（status == "reserved"）退还未使用额度（幂等）。"""
        with self._lock:
            res = self._reservations.get(reservation_id)
            if res is None or res.status != "reserved":
                return False
            res.status = "refunded"
            self._active_calls -= 1
            self._active_tokens -= res.estimated_tokens
            return True

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            used_calls = self._active_calls + self._settled_calls
            used_tokens = self._active_tokens + self._settled_tokens
            return {
                "max_model_calls": self.max_model_calls,
                "max_total_tokens": self.max_total_tokens,
                "used_calls": used_calls,
                "settled_calls": self._settled_calls,
                "remaining_calls": max(0, self.max_model_calls - used_calls),
                "used_tokens": used_tokens,
                "settled_tokens": self._settled_tokens,
                "remaining_tokens": max(0, self.max_total_tokens - used_tokens),
            }
