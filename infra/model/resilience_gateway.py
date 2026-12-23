"""LLM Gateway 韧性层 — 429 Retry-After 抖动退避、熔断器、主备降级与 Token/费用预算硬熔断。

设计目标（L4 基础设施层，零逆向依赖 modules/）：
1. 错误分级：严格区分可重试瞬态错误（429 / 5xx / Timeout / 网络抖动）与不可重试 4xx 客户端错误
   （400 / 401 / 403 / 404 / 422 绝不触发熔断或盲目重试）。
2. Retry-After + 抖动退避：尊重上游 429 `Retry-After` 秒数；无头时使用带 Full Jitter 的指数退避，
   防止并发雷群效应（Thundering Herd）。
3. 熔断器（CLOSED / OPEN / HALF_OPEN）：按 `provider:model` 隔离状态，连续瞬态失败达阈值即开路，
   冷却期后进入半开探针恢复。
4. 主备降级（Fallback）+ 硬预算帽（TokenBudgetGuard）：主模型熔断或耗尽重试自动切备用模型；
   单任务/会话超过最大步数、Token 或 USD 预算时立刻抛 `BudgetExceededError` 止损。
"""
from __future__ import annotations

import asyncio
import random
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar

from utils.logger import setup_logger

logger = setup_logger("model.resilience")

T = TypeVar("T")


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class BudgetExceededError(RuntimeError):
    """单任务/会话超出硬性 Token / Cost / Steps 预算上限时抛出。"""


class CircuitOpenError(RuntimeError):
    """目标模型熔断器处于 OPEN 状态时抛出。"""


# @link:block FnInfraModelResilienceGatewayParseRetryAfter_50a101 = Structure
def parse_retry_after(header_value: Optional[str], *, max_seconds: float = 120.0) -> Optional[float]:
    """解析 HTTP Retry-After（支持数值秒数与 HTTP-date 格式；非法值返回 None）。"""
    if header_value is None:
        return None
    raw = str(header_value).strip()
    if not raw:
        return None
    try:
        secs = float(raw)
        if secs < 0:
            return None
        return min(secs, max_seconds)
    except (TypeError, ValueError):
        pass
    try:
        from datetime import datetime, timezone
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return min(max(0.0, delta), max_seconds)
    except (TypeError, ValueError, OverflowError):
        return None


def extract_retry_after_header(exc: BaseException) -> Optional[str]:
    """从异常对象及其 headers / response.headers 中提取 Retry-After（大小写不敏感）。"""
    direct = getattr(exc, "retry_after", None)
    if direct is not None:
        return str(direct)
    for container in (
        getattr(exc, "headers", None),
        getattr(getattr(exc, "response", None), "headers", None),
    ):
        if container is None:
            continue
        if hasattr(container, "items"):
            for k, v in container.items():
                if str(k).lower() == "retry-after" and v is not None:
                    return str(v)
    return None


# @link:block FnInfraModelResilienceGatewayIsTransientStatus_50a102 = Structure
def is_transient_status(status_code: Optional[int]) -> bool:
    """仅 408 / 429 / 5xx 属于可重试、可触发熔断的瞬态服务端故障；4xx 客户端错误返回 False。"""
    if status_code is None:
        return True
    return status_code in (408, 429) or 500 <= status_code <= 599


# @link:block FnInfraModelResilienceGatewayComputeRetryDelay_50a103 = Structure
def compute_retry_delay(
    attempt: int,
    *,
    retry_after_header: Optional[str] = None,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    jitter: bool = True,
) -> float:
    """计算下一次重试延迟（优先 Retry-After，否则指数退避 + Full Jitter）。"""
    ra = parse_retry_after(retry_after_header, max_seconds=max_delay)
    if ra is not None:
        return ra
    exp = min(max_delay, base_delay * (2 ** max(0, attempt - 1)))
    if not jitter:
        return exp
    return round(random.uniform(exp * 0.5, exp), 3)


@dataclass
class _BreakerSlot:
    state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    opened_at: float = 0.0
    half_open_in_flight: bool = False


class CircuitBreaker:
    """按 provider:model 隔离的线程安全熔断器。"""

    # @link:block FnInfraModelResilienceGatewayCircuitBreakerInit_50a104 = Structure
    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        recovery_timeout_seconds: float = 30.0,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.recovery_timeout_seconds = max(1.0, float(recovery_timeout_seconds))
        self._lock = threading.Lock()
        self._slots: Dict[str, _BreakerSlot] = {}

    # @link:block FnInfraModelResilienceGatewayCircuitBreakerGetState_50a105 = Structure
    def get_state(self, key: str) -> CircuitState:
        now = time.monotonic()
        with self._lock:
            slot = self._slots.get(key)
            if slot is None:
                return CircuitState.CLOSED
            if (
                slot.state == CircuitState.OPEN
                and (now - slot.opened_at) >= self.recovery_timeout_seconds
            ):
                slot.state = CircuitState.HALF_OPEN
                slot.half_open_in_flight = False
            return slot.state

    # @link:block FnInfraModelResilienceGatewayCircuitBreakerAllowRequest_50a106 = Structure
    def allow_request(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            slot = self._slots.setdefault(key, _BreakerSlot())
            if slot.state == CircuitState.CLOSED:
                return True
            if slot.state == CircuitState.OPEN:
                if (now - slot.opened_at) >= self.recovery_timeout_seconds:
                    slot.state = CircuitState.HALF_OPEN
                    slot.half_open_in_flight = True
                    return True
                return False
            # HALF_OPEN：只允许单个探针放行
            if not slot.half_open_in_flight:
                slot.half_open_in_flight = True
                return True
            return False

    # @link:block FnInfraModelResilienceGatewayCircuitBreakerRecordSuccess_50a107 = Structure
    def record_success(self, key: str) -> None:
        with self._lock:
            slot = self._slots.setdefault(key, _BreakerSlot())
            slot.state = CircuitState.CLOSED
            slot.consecutive_failures = 0
            slot.opened_at = 0.0
            slot.half_open_in_flight = False

    # @link:block FnInfraModelResilienceGatewayCircuitBreakerRecordFailure_50a108 = Structure
    def record_failure(self, key: str, *, status_code: Optional[int] = None) -> None:
        # 4xx（非 408/429）属于调用方参数或鉴权问题，绝不误触发服务端熔断
        if not is_transient_status(status_code):
            with self._lock:
                slot = self._slots.get(key)
                if slot is not None:
                    slot.half_open_in_flight = False
            return
        now = time.monotonic()
        with self._lock:
            slot = self._slots.setdefault(key, _BreakerSlot())
            slot.consecutive_failures += 1
            slot.half_open_in_flight = False
            if slot.state == CircuitState.HALF_OPEN or slot.consecutive_failures >= self.failure_threshold:
                slot.state = CircuitState.OPEN
                slot.opened_at = now


class TokenBudgetGuard:
    """单任务/会话硬性预算帽（限制最大步数、总 Token 与 USD 成本）。"""

    # @link:block FnInfraModelResilienceGatewayTokenBudgetGuardInit_50a109 = Structure
    def __init__(
        self,
        *,
        max_steps: int = 30,
        max_total_tokens: int = 200_000,
        max_cost_usd: float = 2.0,
    ) -> None:
        self.max_steps = max(1, int(max_steps))
        self.max_total_tokens = max(1, int(max_total_tokens))
        self.max_cost_usd = max(0.0001, float(max_cost_usd))
        self.steps = 0
        self.total_tokens = 0
        self.cost_usd = 0.0
        self._lock = threading.Lock()

    # @link:block FnInfraModelResilienceGatewayTokenBudgetGuardCheckBeforeStep_50a110 = Structure
    def check_before_step(self) -> None:
        with self._lock:
            if self.steps >= self.max_steps:
                raise BudgetExceededError(f"超出单任务最大步数预算 ({self.steps}/{self.max_steps})")
            if self.total_tokens >= self.max_total_tokens:
                raise BudgetExceededError(
                    f"超出单任务 Token 预算 ({self.total_tokens}/{self.max_total_tokens})"
                )
            if self.cost_usd >= self.max_cost_usd:
                raise BudgetExceededError(
                    f"超出单任务费用预算 (${self.cost_usd:.4f}/${self.max_cost_usd:.4f})"
                )

    # @link:block FnInfraModelResilienceGatewayTokenBudgetGuardRecordStep_50a111 = Structure
    def record_step(self, *, tokens: int = 0, cost_usd: float = 0.0) -> None:
        with self._lock:
            self.steps += 1
            self.total_tokens += max(0, int(tokens))
            self.cost_usd += max(0.0, float(cost_usd))


class LLMResilienceGateway:
    """组合熔断器 + Retry-After/Jitter 退避 + 主备模型降级 + 预算帽的异步调用网关。"""

    # @link:block FnInfraModelResilienceGatewayInit_50a112 = Structure
    def __init__(
        self,
        *,
        breaker: Optional[CircuitBreaker] = None,
        max_retries: int = 3,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
    ) -> None:
        self.breaker = breaker or CircuitBreaker()
        self.max_retries = max(1, int(max_retries))
        self.base_delay = max(0.0, float(base_delay))
        self.max_delay = max(0.1, float(max_delay))

    # @link:block FnInfraModelResilienceGatewayExecute_50a113 = Structure
    async def execute(
        self,
        primary_key: str,
        primary_fn: Callable[[], Awaitable[T]],
        *,
        fallback_key: Optional[str] = None,
        fallback_fn: Optional[Callable[[], Awaitable[T]]] = None,
        budget: Optional[TokenBudgetGuard] = None,
    ) -> T:
        """执行主调用；主熔断开路或重试耗尽时自动降级到 fallback_fn。"""
        if budget is not None:
            budget.check_before_step()

        last_exc: Optional[Exception] = None
        if self.breaker.allow_request(primary_key):
            for attempt in range(1, self.max_retries + 1):
                try:
                    res = await primary_fn()
                    self.breaker.record_success(primary_key)
                    return res
                except asyncio.CancelledError:
                    # 取消时显式释放 HALF_OPEN 探测槽，防止永久卡死
                    slot = self.breaker._slots.get(primary_key)
                    if slot is not None:
                        slot.half_open_in_flight = False
                    raise
                except Exception as exc:
                    last_exc = exc
                    status_code = getattr(exc, "status_code", None)
                    retry_after = extract_retry_after_header(exc)
                    self.breaker.record_failure(primary_key, status_code=status_code)
                    if not is_transient_status(status_code):
                        raise
                    if attempt < self.max_retries and self.breaker.get_state(primary_key) != CircuitState.OPEN:
                        delay = compute_retry_delay(
                            attempt,
                            retry_after_header=retry_after,
                            base_delay=self.base_delay,
                            max_delay=self.max_delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    break
        else:
            last_exc = CircuitOpenError(f"模型 {primary_key} 处于熔断 OPEN 状态")

        if fallback_fn is not None and fallback_key:
            if self.breaker.allow_request(fallback_key):
                logger.warning(f"[ResilienceGateway] {primary_key} 不可用 ({last_exc})，自动降级至 {fallback_key}")
                try:
                    res = await fallback_fn()
                    self.breaker.record_success(fallback_key)
                    return res
                except Exception as fb_exc:
                    self.breaker.record_failure(
                        fallback_key,
                        status_code=getattr(fb_exc, "status_code", None),
                    )
                    raise
        raise last_exc or RuntimeError(f"LLM gateway execution failed for {primary_key}")
