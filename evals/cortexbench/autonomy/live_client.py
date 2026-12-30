"""Provider-agnostic model caller interface and pure-stdlib OpenRouter client.

Reserve ahead of each request and settle against reported provider usage.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from threading import Lock
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from evals.cortexbench.autonomy.run_budget import LimitReached, count_retry, time_left, wait_seconds

DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1214"
DEFAULT_API_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_PROVIDER_ONLY = ("primalabs/mxfp4",)
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


class BudgetExhaustedError(RuntimeError):
    """Raised before dispatching a call that would exceed the configured USD budget."""


@dataclass(frozen=True)
class ModelReply:
    content: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float = 0.0
    served_model: str = ""
    supplier: str = ""
    raw_usage: dict[str, Any] = field(default_factory=dict)


class ModelCaller(Protocol):
    model_name: str

    def call(
        self,
        messages: list[dict[str, str]],
        *,
        role: str = "single",
        max_tokens: int = 2048,
        temperature: float = 0.0,
    ) -> ModelReply: ...


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)


def parse_action_json(text: str) -> dict[str, Any] | None:
    """Extract a single JSON object action from model output (tolerates code fences)."""
    raw = (text or "").strip()
    if not raw:
        return None
    fenced = _JSON_FENCE_RE.search(raw)
    candidate = fenced.group(1).strip() if fenced else raw
    for attempt in (candidate, _slice_outer_braces(candidate)):
        if not attempt:
            continue
        try:
            obj = json.loads(attempt)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _slice_outer_braces(text: str) -> str:
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return text[start : end + 1]
    return ""


def load_openrouter_key(env_file: Path | None = None) -> str:
    """Read OPENROUTER_API_KEY from environment or project .env without python-dotenv."""
    val = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if val:
        return val
    target = env_file or (Path(__file__).resolve().parents[3] / ".env")
    if not target.exists():
        raise ValueError("Missing OPENROUTER_API_KEY in environment and .env file.")
    for line in target.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, raw = stripped.split("=", 1)
        if key.strip() == "OPENROUTER_API_KEY":
            cleaned = raw.strip().strip('"').strip("'")
            if cleaned:
                return cleaned
    raise ValueError("OPENROUTER_API_KEY not found or empty in .env file.")


class BudgetTracker:
    """Thread-safe pre-call reservations. Actual cost may exceed the estimate."""

    def __init__(self, max_budget_usd: float, *, reserve_per_call_usd: float = 0.002) -> None:
        if max_budget_usd <= 0:
            raise ValueError("max_budget_usd must be positive.")
        self.max_budget_usd = float(max_budget_usd)
        self.reserve_per_call_usd = float(reserve_per_call_usd)
        self.spent_usd = 0.0
        self.reserved_usd = 0.0
        self._lock = Lock()

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.max_budget_usd - self.spent_usd - self.reserved_usd)

    def reserve(self) -> float:
        with self._lock:
            if self.remaining_usd < self.reserve_per_call_usd:
                raise BudgetExhaustedError(
                    f"Budget ceiling reached: spent={self.spent_usd:.6f}, max={self.max_budget_usd:.6f}"
                )
            self.reserved_usd += self.reserve_per_call_usd
            return self.reserve_per_call_usd

    def settle(self, reserved: float, actual_cost_usd: float) -> None:
        with self._lock:
            self.reserved_usd = max(0.0, self.reserved_usd - reserved)
            self.spent_usd += max(0.0, actual_cost_usd)


def load_gemini_key(env_file: Path | None = None) -> str:
    """Read GEMINI_API_KEY (or GOOGLE_API_KEY) from env or .env without logging it."""
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(name, "").strip()
        if val:
            return val
    target = env_file or (Path(__file__).resolve().parents[3] / ".env")
    if not target.exists():
        raise ValueError("Missing GEMINI_API_KEY / GOOGLE_API_KEY in environment and .env file.")
    for line in target.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, raw = stripped.split("=", 1)
        if key.strip() in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            cleaned = raw.strip().strip('"').strip("'")
            if cleaned:
                return cleaned
    raise ValueError("GEMINI_API_KEY / GOOGLE_API_KEY not found in .env file.")


def _to_gemini_payload(
    messages: list[dict[str, str]],
    *,
    max_tokens: int,
    temperature: float,
) -> dict[str, Any]:
    """Convert OpenAI-style messages to Gemini generateContent payload."""
    system_parts: list[dict[str, str]] = []
    contents: list[dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role", "user"))
        text = str(msg.get("content", ""))
        if role == "system":
            if text:
                system_parts.append({"text": text})
            continue
        g_role = "model" if role == "assistant" else "user"
        if contents and contents[-1]["role"] == g_role:
            contents[-1]["parts"].append({"text": text})
        else:
            contents.append({"role": g_role, "parts": [{"text": text}]})
    if not contents:
        contents = [{"role": "user", "parts": [{"text": "Proceed."}]}]
    payload: dict[str, Any] = {
        "contents": contents,
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json",
        },
    }
    if system_parts:
        payload["systemInstruction"] = {"parts": system_parts}
    return payload


def _parse_retry_after(err_body: str, fallback: float) -> float:
    m = re.search(r"retryDelay[\"']?\s*[:=]\s*[\"']?(\d+(?:\.\d+)?)s", err_body)
    if m:
        return min(60.0, max(1.0, float(m.group(1)) + 0.5))
    return fallback


class GeminiStudioClient:
    """Pure-stdlib Google AI Studio (Gemini API) client with free-tier rate-limit handling.

    Uses x-goog-api-key header (never query-string ?key=) so keys never leak into URLs
    or exception text. Tracks exact token usage with cost_usd=0.0 under free-tier mode
    while also supporting an optional max_calls hard cap to protect daily RPD quota.
    """

    def __init__(
        self,
        *,
        api_key: str,
        model_name: str = DEFAULT_GEMINI_MODEL,
        base_url: str = DEFAULT_GEMINI_BASE_URL,
        timeout_seconds: float = 90.0,
        max_retries_429: int = 5,
        min_interval_seconds: float = 4.2,
        max_calls: int | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("Gemini API key must be non-empty.")
        self._api_key = api_key.strip()
        self.model_name = model_name
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries_429 = max_retries_429
        self.min_interval_seconds = min_interval_seconds
        self.max_calls = max_calls
        self.calls_made = 0
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.total_cached_tokens = 0
        self._last_call_ts = 0.0

    def _throttle(self) -> None:
        if self.min_interval_seconds <= 0:
            return
        elapsed = time.monotonic() - self._last_call_ts
        if self._last_call_ts > 0 and elapsed < self.min_interval_seconds:
            wait_seconds(self.min_interval_seconds - elapsed)

    def _headers(self) -> dict[str, str]:
        return {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }

    def list_models(self) -> list[str]:
        url = f"{self.base_url}/models"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=time_left(self.timeout_seconds)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Gemini list_models failed: HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Gemini list_models error: {type(exc).__name__}") from None
        out = []
        for m in data.get("models") or []:
            methods = m.get("supportedGenerationMethods") or []
            if "generateContent" in methods:
                out.append(str(m.get("name", "")).removeprefix("models/"))
        return sorted(out)

    def call(
        self,
        messages: list[dict[str, str]],
        *,
        role: str = "single",
        max_tokens: int = 2048,
        temperature: float = 0.0,
    ) -> ModelReply:
        if self.max_calls is not None and self.calls_made >= self.max_calls:
            raise BudgetExhaustedError(f"Gemini max_calls ceiling reached ({self.max_calls}).")
        payload = _to_gemini_payload(messages, max_tokens=max_tokens, temperature=temperature)
        body = json.dumps(payload).encode("utf-8")
        url = f"{self.base_url}/models/{self.model_name}:generateContent"
        last_err = ""
        for attempt in range(self.max_retries_429 + 1):
            if attempt:
                count_retry()
            self._throttle()
            req = urllib.request.Request(url, data=body, headers=self._headers(), method="POST")
            self._last_call_ts = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=time_left(self.timeout_seconds)) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self.calls_made += 1
                return self._parse_response(data)
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")[:400]
                except OSError:
                    err_body = ""
                last_err = f"HTTP {exc.code}"
                if exc.code == 429 and attempt < self.max_retries_429:
                    wait_s = _parse_retry_after(err_body, 6.0 * (attempt + 1))
                    wait_seconds(wait_s)
                    continue
                if exc.code in (500, 503, 504) and attempt < self.max_retries_429:
                    wait_seconds(min(45.0, 5.0 * (2 ** attempt)))
                    continue
                safe_detail = err_body.replace(self._api_key, "[REDACTED]")
                raise RuntimeError(f"Gemini request failed: {last_err} {safe_detail}") from None
            except (urllib.error.URLError, TimeoutError) as exc:
                last_err = type(exc).__name__
                if attempt < min(2, self.max_retries_429):
                    wait_seconds(4.0 * (attempt + 1))
                    continue
                raise RuntimeError(f"Gemini transport error: {last_err}") from None
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"Gemini transport error: {type(exc).__name__}") from None
        raise RuntimeError(f"Gemini request exhausted retries: {last_err}")

    def _parse_response(self, data: dict[str, Any]) -> ModelReply:
        cands = data.get("candidates") or []
        if not cands and (data.get("promptFeedback") or data.get("error")):
            raise RuntimeError("Gemini rejected the request.")
        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
        content = "".join(str(p.get("text") or "") for p in parts if not p.get("thought"))
        usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
        in_tok = int(usage.get("promptTokenCount") or 0)
        out_tok = int(usage.get("candidatesTokenCount") or 0)
        cached_tok = int(usage.get("cachedContentTokenCount") or 0)
        self.total_input_tokens += in_tok
        self.total_output_tokens += out_tok
        self.total_cached_tokens += cached_tok
        return ModelReply(
            content=content,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached_tok,
            cost_usd=0.0,
            served_model=str(data.get("modelVersion") or self.model_name),
            supplier="google_ai_studio_free_tier",
            raw_usage={
                "prompt_tokens": in_tok,
                "completion_tokens": out_tok,
                "cached_tokens": cached_tok,
                "billing_mode": "free_tier_quota",
            },
        )


class OpenRouterClient:
    """Pure-stdlib OpenRouter client with strict budget guard and optional provider pinning."""

    def __init__(
        self,
        *,
        api_key: str,
        model_name: str = DEFAULT_MODEL,
        api_url: str = DEFAULT_API_URL,
        provider_only: tuple[str, ...] = DEFAULT_PROVIDER_ONLY,
        budget: BudgetTracker,
        timeout_seconds: float = 90.0,
        max_retries_429: int = 2,
        json_actions: bool = False,
        enable_thinking: bool = False,
    ) -> None:
        if not api_key.strip():
            raise ValueError("OpenRouter API key must be non-empty.")
        self._api_key = api_key.strip()
        self.model_name = model_name
        self.api_url = api_url
        self.provider_only = provider_only
        self.budget = budget
        self.json_actions = json_actions
        self.enable_thinking = enable_thinking
        self.timeout_seconds = timeout_seconds
        self.max_retries_429 = max_retries_429

    def _build_payload(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int,
        temperature: float,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if self.json_actions:
            payload["response_format"] = {"type": "json_object"}
            payload["reasoning"] = {"enabled": self.enable_thinking}
        if self.provider_only:
            payload["provider"] = {
                "only": list(self.provider_only),
                "allow_fallbacks": False,
            }
        return payload

    def call(
        self,
        messages: list[dict[str, str]],
        *,
        role: str = "single",
        max_tokens: int = 2048,
        temperature: float = 0.0,
    ) -> ModelReply:
        reserved = self.budget.reserve()
        payload = self._build_payload(messages, max_tokens=max_tokens, temperature=temperature)
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/15087312/cortex_agent",
            "X-Title": f"CortexBench-Autonomy-{role}",
        }
        try:
            last_err = ""
            for attempt in range(self.max_retries_429 + 1):
                if attempt:
                    count_retry()
                req = urllib.request.Request(self.api_url, data=body, headers=headers, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=time_left(self.timeout_seconds)) as resp:
                        raw = resp.read()
                        data = json.loads(raw) if raw.strip() else {}
                    return self._parse_response(data, reserved)
                except urllib.error.HTTPError as exc:
                    last_err = f"HTTP {exc.code}"
                    if exc.code in (429, 500, 502, 503, 504) and attempt < self.max_retries_429:
                        wait_seconds(2.0 * (attempt + 1))
                        continue
                    self.budget.settle(reserved, 0.0)
                    raise RuntimeError(f"OpenRouter request failed: {last_err}") from None
                except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                    if attempt == 0 and self.max_retries_429 and isinstance(exc, (urllib.error.URLError, TimeoutError)):
                        wait_seconds(1.0)
                        continue
                    self.budget.settle(reserved, 0.0)
                    raise RuntimeError(f"OpenRouter transport error: {type(exc).__name__}") from None
            self.budget.settle(reserved, 0.0)
            raise RuntimeError(f"OpenRouter request exhausted retries: {last_err}")
        except LimitReached:
            self.budget.settle(reserved, 0.0)
            raise

    def _parse_response(self, data: dict[str, Any], reserved: float) -> ModelReply:
        if not isinstance(data, dict) or data.get("error"):
            self.budget.settle(reserved, reserved)
            raise RuntimeError("OpenRouter returned an error response.")
        choices = data.get("choices") or []
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        message = choice.get("message") or {}
        if not isinstance(message, dict) or message.get("refusal") or choice.get("finish_reason") in (
                "content_filter", "error", "refusal"):
            self.budget.settle(reserved, reserved)
            raise RuntimeError("OpenRouter did not return a usable completion.")
        content = str(message.get("content") or "")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        cost_val = usage.get("cost")
        estimated = cost_val is None and not content.strip()
        if estimated:
            # Empty transports can still be billed. Charge the reservation before a bounded retry.
            cost_val = reserved
        if type(cost_val) not in (int, float) or not math.isfinite(cost_val) or cost_val < 0:
            self.budget.settle(reserved, reserved)
            raise RuntimeError("OpenRouter response missing usage.cost billing field.")
        self.budget.settle(reserved, float(cost_val))
        details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
        return ModelReply(
            content=content,
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
            cached_tokens=int(details.get("cached_tokens") or 0),
            cost_usd=float(cost_val),
            served_model=str(data.get("model") or self.model_name),
            supplier=str(data.get("provider") or ""),
            raw_usage={
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
                "cached_tokens": int(details.get("cached_tokens") or 0),
                "cost": float(cost_val),
                **({"estimated": True} if estimated else {}),
            },
        )
