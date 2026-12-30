# @link:block
"""
OpenAI 兼容 API 适配器 (DeepSeek / Groq / OpenRouter 等)
"""
from typing import Dict, Any, List, Optional
import json
from config.providers.base import ProviderBase, extract_reasoning_text, is_reasoning_object_gateway


class OpenAIProvider(ProviderBase):
    """OpenAI 兼容 API

    适用: DeepSeek, OpenRouter, Groq, Mistral, 百川, 智谱, Kimi,
    SiliconFlow, Fireworks, Together, xAI, NVIDIA NIM, Cerebras 等
    """

    format_name = "openai"

    # OpenRouter 聚合路由的上游供应商偏好（如 "DeepInfra, Together"）。
    # 由模型客户端在构造 Provider 后按对应层 *_MODEL_OPENROUTER_SUPPLIER 注入；
    # 仅对 OpenRouter base_url 生效，其他 OpenAI 兼容端点忽略。
    openrouter_supplier: str = ""

    # @link:block OpenAI_BuildHeaders = Think
    def build_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    # @link:block OpenAI_BuildRequest = Emit
    def build_request(
        self,
        messages: List[Dict[str, Any]],
        max_tokens: int,
        temperature: float,
        tools: Optional[List[Dict]] = None,
        tool_choice: Optional[Any] = None,
        stream: bool = False,
        top_p: Optional[float] = None,
        reasoning_effort: str = "",
        enable_thinking: bool = True,  # 桌宠等短对话场景可关闭 DeepSeek thinking，避免首 token 延迟
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if top_p is not None:
            payload["top_p"] = top_p
        if stream:
            payload["stream"] = True
        if tools:
            payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice
        model_lower = (self.model_name or "").lower()
        is_deepseek = "deepseek" in model_lower
        is_openrouter = "openrouter" in (self.base_url or "").lower()
        # 聚合网关（OpenRouter / Numes / xship）统一使用 reasoning 对象。
        # 判定统一入口：config.providers.base.is_reasoning_object_gateway
        # （集中登记的 reasoning 对象网关主机集合）。
        is_reasoning_gateway = is_reasoning_object_gateway(self.base_url)

        # OpenRouter 聚合网关：用户可在设置页指定上游供应商（供应商提供模型算力/托管
        # 的 party，如 DeepInfra / Together / Groq）。以 provider.order 路由偏好发送，
        # 网关按优先级依次尝试；allow_fallbacks 保持默认 true，供应商不可用时回退。
        if is_openrouter and self.openrouter_supplier:
            order = [s.strip() for s in self.openrouter_supplier.split(",") if s.strip()]
            if order:
                payload["provider"] = {"order": order, "allow_fallbacks": True}

        # 推理开关 / 强度：
        # - DeepSeek 原生 API 用 thinking={type: enabled/disabled}（V4 起是结构体）；
        # - OpenRouter 统一用 reasoning 对象（enabled / effort），且响应字段是
        #   reasoning / reasoning_details，而不是 DeepSeek 原生的 reasoning_content。
        # 之前只发 thinking、只读 reasoning_content，导致 OpenRouter 上思考过程
        # 明明返回了却在前端看不到。
        if is_reasoning_gateway:
            if not enable_thinking:
                # 关闭思考要对所有网关推理模型生效，不只 DeepSeek
                payload["reasoning"] = {"enabled": False}
            elif reasoning_effort:
                payload["reasoning"] = {"effort": reasoning_effort}
            elif is_deepseek:
                payload["reasoning"] = {"enabled": True}
        elif is_deepseek:
            if reasoning_effort:
                payload["reasoning_effort"] = reasoning_effort
            payload["thinking"] = {"type": "enabled" if enable_thinking else "disabled"}
        return payload

    # @link:block OpenAI_ParseResponse = Emit
    def parse_response(self, data: Dict[str, Any]) -> Dict[str, Any]:
        choices = data.get("choices", [])
        if not choices:
            return {"content": "", "tool_calls": None, "finish_reason": "stop", "usage": None}

        choice = choices[0]
        message = choice.get("message", {})
        content = message.get("content", "")
        finish_reason = choice.get("finish_reason", "stop")
        tool_calls_raw = message.get("tool_calls")
        # thinking 模式推理内容（客户端展示思考区需要，与 infra/model 行为一致）
        # OpenRouter 返回 reasoning / reasoning_details；DeepSeek 原生返回 reasoning_content。
        reasoning_content = extract_reasoning_text(message) or None

        tool_calls = None
        if tool_calls_raw:
            tool_calls = [
                {
                    "id": tc.get("id", ""),
                    "name": tc.get("function", {}).get("name", ""),
                    "arguments": tc.get("function", {}).get("arguments", "{}"),
                }
                for tc in tool_calls_raw
            ]

        usage = data.get("usage")

        return {
            "content": content or None,
            "tool_calls": tool_calls,
            "finish_reason": finish_reason,
            "usage": usage,
            "reasoning_content": reasoning_content,
        }

    # @link:block OpenAI_ChatUrl = Think
    def chat_url(self) -> str:
        import re
        base = self.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        # 兼容 /v1、/v2（百度）、/v3（火山/Novita）、/v4（智谱）等已含版本号的基址，避免拼出 /v4/v1/chat/completions
        if re.search(r"/v\d+(?:/|$)", base):
            return f"{base}/chat/completions"
        return f"{base}/v1/chat/completions"

    # @link:block OpenAI_ParseStreamLine = Emit
    def parse_stream_line(self, line: str) -> Optional[Dict[str, Any]]:
        if not line.startswith("data:"):
            return None
        data_str = line[5:].strip()
        if data_str == "[DONE]":
            return None
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            return None
        choices = chunk.get("choices", [])
        if not choices:
            return None
        delta = choices[0].get("delta", {})
        result: Dict[str, Any] = {}
        if delta.get("content"):
            result["content"] = delta["content"]
        if delta.get("tool_calls"):
            result["tool_calls"] = delta["tool_calls"]
        fr = choices[0].get("finish_reason")
        if fr:
            result["finish_reason"] = fr
        return result if result else None
