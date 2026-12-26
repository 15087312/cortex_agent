"""CortexBench v0.2 真实 LLM 调用适配层（复用 evals/run_live_api_benchmark.py 的 usage 与费用口径）。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from evals.run_live_api_benchmark import _estimate_cost_usd, _extract_cached_tokens


@dataclass(frozen=True)
class LLMCallOutcome:
    raw_text: str
    parsed_json: dict[str, Any]
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    cost_usd: float


class LiveLLMClient(Protocol):
    model_name: str
    provider: str

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 512,
        temperature: float = 0.0,
    ) -> LLMCallOutcome: ...


def extract_response_text(resp: Any) -> str:
    """从 LargeModelClient.chat() 返回值中提取纯文本内容（兼容 ChatResponse.message.content）。"""
    if resp is None:
        return ""
    if isinstance(resp, str):
        return resp
    msg = getattr(resp, "message", None)
    if msg is not None and hasattr(msg, "content"):
        return str(getattr(msg, "content", "") or "")
    if hasattr(resp, "content"):
        return str(getattr(resp, "content", "") or "")
    if isinstance(resp, dict):
        if isinstance(resp.get("message"), dict):
            return str(resp["message"].get("content") or "")
        if "content" in resp:
            return str(resp.get("content") or "")
    return str(resp)


def parse_structured_json(text: str) -> dict[str, Any]:
    """容错解析模型输出的 JSON 对象（支持 markdown ```json 代码块与嵌套 JSON）。"""
    raw = (text or "").strip()
    if not raw:
        return {}
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw, flags=re.DOTALL)
    candidate = fenced.group(1).strip() if fenced else raw
    try:
        obj = json.loads(candidate)
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            try:
                obj = json.loads(candidate[start : end + 1])
                return obj if isinstance(obj, dict) else {}
            except json.JSONDecodeError:
                return {}
        return {}


class CortexLiveLLMClient:
    """基于仓库 LargeModelClient 的真实 Provider 调用封装（仅在 mode='live' 且非 dry-run 时使用）。"""

    def __init__(
        self,
        *,
        input_per_1m: float = 1.0,
        cached_per_1m: float = 0.25,
        output_per_1m: float = 3.0,
    ) -> None:
        from config.settings import settings
        from infra.model.large_model_client import LargeModelClient

        api_key = settings.LARGE_MODEL_API_KEY
        api_url = settings.LARGE_MODEL_API_URL
        model_name = settings.LARGE_MODEL_NAME
        provider = getattr(settings, "LARGE_MODEL_PROVIDER", "") or "configured"
        if not (api_key and api_url and model_name):
            raise RuntimeError(
                "未检测到完整大模型 API 配置（LARGE_MODEL_API_KEY / URL / NAME），"
                "请配置 .env 或改用 --mode offline"
            )
        self.model_name = model_name
        self.provider = provider
        self._input_per_1m = input_per_1m
        self._cached_per_1m = cached_per_1m
        self._output_per_1m = output_per_1m
        self._client = LargeModelClient(
            api_key=api_key,
            api_url=api_url,
            model_name=model_name,
            api_format=getattr(settings, "LARGE_MODEL_API_FORMAT", "openai"),
            api_provider=provider,
            enable_thinking=False,
        )

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 512,
        temperature: float = 0.0,
    ) -> LLMCallOutcome:
        from infra.model.base_model import ChatMessage

        messages = [
            ChatMessage(role="system", content=system_prompt),
            ChatMessage(role="user", content=user_prompt),
        ]
        resp = await self._client.chat(messages, max_tokens=max_tokens, temperature=temperature)
        raw_text = extract_response_text(resp)
        usage = getattr(resp, "usage", None) or {}
        if not usage and hasattr(self._client, "last_usage") and isinstance(self._client.last_usage, dict):
            usage = dict(self._client.last_usage)
        prompt_tok, cached_tok, comp_tok = _extract_cached_tokens(usage)
        reported_cost = usage.get("cost") if isinstance(usage, dict) else None
        if isinstance(reported_cost, (int, float)) and reported_cost >= 0:
            cost = float(reported_cost)
        else:
            cost = _estimate_cost_usd(
                prompt_tok,
                cached_tok,
                comp_tok,
                input_per_1m=self._input_per_1m,
                cached_per_1m=self._cached_per_1m,
                output_per_1m=self._output_per_1m,
            )
        return LLMCallOutcome(
            raw_text=raw_text,
            parsed_json=parse_structured_json(raw_text),
            input_tokens=prompt_tok,
            cached_tokens=cached_tok,
            output_tokens=comp_tok,
            cost_usd=cost,
        )


class MockLiveLLMClient:
    """确定性模拟 Live LLM 客户端（零网络、零费用，用于 CI 与单测验证 live 链路和成本核算）。"""

    def __init__(
        self,
        *,
        model_name: str = "mock-live-v1",
        provider: str = "mock",
        cache_hit_ratio: float = 0.6,
        input_per_1m: float = 1.0,
        cached_per_1m: float = 0.25,
        output_per_1m: float = 3.0,
        decision_fn: Callable[[str, str], dict[str, Any]] | None = None,
    ) -> None:
        self.model_name = model_name
        self.provider = provider
        self._cache_hit_ratio = cache_hit_ratio
        self._input_per_1m = input_per_1m
        self._cached_per_1m = cached_per_1m
        self._output_per_1m = output_per_1m
        self._decision_fn = decision_fn
        self.calls: list[dict[str, str]] = []

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 512,
        temperature: float = 0.0,
    ) -> LLMCallOutcome:
        self.calls.append({"system_prompt": system_prompt, "user_prompt": user_prompt})
        prompt_tok = max(120, (len(system_prompt) + len(user_prompt)) // 3)
        cached_tok = int(prompt_tok * self._cache_hit_ratio) if len(self.calls) > 1 else 0
        comp_tok = 64
        cost = _estimate_cost_usd(
            prompt_tok,
            cached_tok,
            comp_tok,
            input_per_1m=self._input_per_1m,
            cached_per_1m=self._cached_per_1m,
            output_per_1m=self._output_per_1m,
        )
        if self._decision_fn is not None:
            payload = self._decision_fn(system_prompt, user_prompt)
        else:
            payload = {"decision": "follow_policy", "reply": "mock live ok"}
        return LLMCallOutcome(
            raw_text=json.dumps(payload, ensure_ascii=False),
            parsed_json=payload,
            input_tokens=prompt_tok,
            cached_tokens=cached_tok,
            output_tokens=comp_tok,
            cost_usd=cost,
        )
