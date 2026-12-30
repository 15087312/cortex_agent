"""One execution budget per trial, including delegated and reviewer work."""
from __future__ import annotations

import asyncio
import math
import time
from contextvars import ContextVar

from evals.cortexbench.autonomy.schema import BudgetSpec


class LimitReached(RuntimeError):
    """A limit reached before an action, or while waiting for the provider."""


_current: ContextVar[RunBudget | None] = ContextVar("autonomy_budget", default=None)


def time_left(default: float) -> float:
    active = _current.get()
    return min(active.remaining(), default) if active else default


def output_cap(default: int) -> int:
    active = _current.get()
    if active is None or active.spec.max_total_tokens is None:
        return default
    return min(default, active.spec.max_total_tokens - active.tokens)


def wait_seconds(delay: float) -> None:
    if time_left(delay) < delay:
        raise LimitReached("wall_seconds")
    time.sleep(delay)


def count_retry() -> None:
    active = _current.get()
    if active:
        active.begin_model()


class RunBudget:
    def __init__(self, spec: BudgetSpec, cost_cap: float):
        self.spec = spec
        self.deadline = time.monotonic() + spec.max_wall_seconds
        self.cost_cap = cost_cap
        self.model_calls = self.tool_calls = self.tokens = self.delegations = 0
        self.cost_usd = 0.0
        self.reason = ""
        self.empty_responses = self.empty_retries = 0
        self.final_turn_requested = False

    def turns_left(self, step: int) -> int:
        return min(self.spec.max_turns - step + 1, self.spec.max_model_calls - self.model_calls)

    def closeout(self, step: int) -> str:
        """Prompt within the original budget. A missing submission stays missing."""
        left = self.turns_left(step)
        if left == 2:
            return ("Two turns remain including this one. Use check_result now if proof is needed. "
                    "Keep the last turn for submit_result.")
        if left == 1:
            self.final_turn_requested = True
            return ("Final turn. Call only submit_result now. Use success only with all current receipts. "
                    "Otherwise submit blocked for a real dependency, failed for a known failure, "
                    "or unverified if uncertain. Give a factual summary and evidence [] for these three statuses.")
        return ""

    def _retry_empty(self, attempt: int, step: int) -> bool:
        self.empty_responses += 1
        # Preserve a final reporting call when another turn is scheduled.
        if attempt or self.spec.max_model_calls - self.model_calls <= int(step < self.spec.max_turns):
            return False
        self.empty_retries += 1
        return True

    def action(self, caller, messages, role, step):
        for attempt in range(2):
            reply = self.call(caller, messages, role)
            if reply.content.strip() or not self._retry_empty(attempt, step):
                return reply

    async def chat_action(self, chat_fn, messages, tools, role, step):
        for attempt in range(2):
            reply = await self.chat(chat_fn, messages, tools, role)
            msg = reply.message
            if msg.tool_calls or (msg.content or "").strip() or not self._retry_empty(attempt, step):
                return reply

    def diagnostics(self):
        return {"empty_responses": self.empty_responses, "empty_retries": self.empty_retries,
                "final_turn_requested": self.final_turn_requested, "stop": self.reason}

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise LimitReached("wall_seconds")
        return remaining

    def begin_model(self) -> None:
        self.remaining()
        if self.model_calls >= self.spec.max_model_calls:
            raise LimitReached("model_calls")
        if self.cost_usd >= self.cost_cap:
            raise LimitReached("cost_usd")
        if self.spec.max_total_tokens is not None and self.tokens >= self.spec.max_total_tokens:
            raise LimitReached("tokens")
        self.model_calls += 1

    def tool(self, name: str) -> None:
        self.remaining()
        if self.tool_calls >= self.spec.max_tool_calls:
            raise LimitReached("tool_calls")
        if name in ("delegate", "delegate_review"):
            if self.delegations >= self.spec.max_delegations:
                raise LimitReached("delegations")
            self.delegations += 1
        self.tool_calls += 1

    def _settle(self, cost, tokens) -> None:
        if not math.isfinite(cost) or cost < 0 or type(tokens) is not int or tokens < 0:
            raise LimitReached("invalid_usage")
        self.cost_usd += cost
        self.tokens += tokens
        if self.cost_usd > self.cost_cap:
            raise LimitReached("cost_usd")
        if self.spec.max_total_tokens is not None:
            if not tokens:
                raise LimitReached("missing_token_usage")
            if self.tokens > self.spec.max_total_tokens:
                raise LimitReached("tokens")
        self.remaining()

    def call(self, caller, messages, role):
        self.begin_model()
        token = _current.set(self)
        try:
            result = caller.call(messages, role=role, max_tokens=output_cap(4096))
        except RuntimeError:
            self.remaining()
            raise
        finally:
            _current.reset(token)
        self._settle(result.cost_usd, result.input_tokens + result.output_tokens)
        return result

    async def chat(self, chat_fn, messages, tools, role):
        self.begin_model()
        token = _current.set(self)
        try:
            async with asyncio.timeout(self.remaining()):
                result = await chat_fn(messages, tools, role)
        except TimeoutError as exc:
            raise LimitReached("wall_seconds") from exc
        finally:
            _current.reset(token)
        usage = result.usage or {}
        count = usage.get("total_tokens") or (
            (usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
            + (usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        )
        self._settle(float(usage.get("cost") or 0), count)
        return result
