# @link:block
"""
Google Gemini 原生 API 适配器（generativelanguage.googleapis.com）

协议与 OpenAI / Anthropic 均不同：contents[] / parts[] 结构，
流式为 :streamGenerateContent?alt=sse。认证用 x-goog-api-key 头。
"""
import json
from typing import Any, Dict, List, Optional

from config.providers.base import ProviderBase
from utils.logger import setup_logger



logger = setup_logger(__name__)


# Gemini functionDeclarations.parameters 只接受 JSON Schema 的一个子集。
# 直接透传 OpenAI 风格 schema 会因为 additionalProperties / minProperties 等
# 关键字报 400（Unknown name "additionalProperties" ...）。这里按白名单清洗，
# 其余约束靠 description 表达，避免整次模型调用失败。
_GEMINI_SCHEMA_KEYS = frozenset({
    "type", "description", "enum", "items", "properties", "required",
    "format", "nullable", "minimum", "maximum", "minLength", "maxLength",
    "pattern", "minItems", "maxItems", "anyOf",
})


class GeminiProvider(ProviderBase):
    """Google Gemini 原生 GenerateContent API"""

    format_name = "gemini"

    # @link:block Gemini_BuildHeaders = Think
    def build_headers(self) -> Dict[str, str]:
        return {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }

    # ------------------------------------------------------------------
    # 消息/工具转换
    # ------------------------------------------------------------------

# @link:block FnConfigProvidersGeminiRoleToGemini_21eeac = Structure
    @staticmethod
    def _role_to_gemini(role: str) -> str:
        if role == "assistant":
            return "model"
        return "user"  # user / tool / system → user（Gemini API 仅接受 user 或 model）

# @link:block FnConfigProvidersGeminiMessagesToContents_07c85f = Structure
    def _messages_to_contents(self, messages: List[Dict[str, Any]]) -> tuple[List[Dict[str, Any]], List[str]]:
        contents: List[Dict[str, Any]] = []
        system_texts: List[str] = []
        for m in messages:
            role = m.get("role", "user")
            if role == "system":
                content = m.get("content")
                if isinstance(content, str):
                    system_texts.append(content)
                continue
            content = m.get("content") or ""
            parts: List[Dict[str, Any]] = []
            if m.get("tool_calls"):
                for tc in m["tool_calls"]:
                    fn = tc.get("function", tc)
                    args = fn.get("arguments") or "{}"
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except json.JSONDecodeError:
                            args = {}
                    parts.append({
                        "functionCall": {"name": fn.get("name", ""), "args": args},
                    })
            elif m.get("tool_call_id"):
                parts.append({"text": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)})
            elif isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text" and blk.get("text"):
                        parts.append({"text": str(blk["text"])})
                    elif btype == "image_url":
                        url = (blk.get("image_url") or {}).get("url", "")
                        if isinstance(url, str) and url.startswith("data:") and "," in url:
                            head, b64 = url.split(",", 1)
                            mime = head[5:].split(";", 1)[0] or "image/jpeg"
                            parts.append({"inlineData": {"mimeType": mime, "data": b64}})
            else:
                parts.append({"text": content})
            contents.append({"role": self._role_to_gemini(role), "parts": parts})
        return contents, system_texts

    @classmethod
    def _sanitize_schema(cls, schema: Any) -> Any:
        """把 OpenAI/JSON Schema 转成 Gemini Schema 支持的子集（递归）。"""
        if not isinstance(schema, dict):
            return schema
        out: Dict[str, Any] = {}
        schema_type = schema.get("type")
        if isinstance(schema_type, list):
            # Gemini 的 type 是单值；联合类型里的 null 用 nullable 表达
            non_null = [t for t in schema_type if t != "null"]
            if non_null:
                out["type"] = non_null[0] if len(non_null) == 1 else non_null
                if "null" in schema_type:
                    out["nullable"] = True
        for key, value in schema.items():
            if key == "type" and isinstance(schema_type, list):
                continue
            if key not in _GEMINI_SCHEMA_KEYS:
                continue
            if key == "properties" and isinstance(value, dict):
                out[key] = {name: cls._sanitize_schema(prop) for name, prop in value.items()}
            elif key == "items":
                out[key] = cls._sanitize_schema(value)
            elif key == "anyOf" and isinstance(value, list):
                out[key] = [cls._sanitize_schema(item) for item in value]
            else:
                out[key] = value
        return out

# @link:block FnConfigProvidersGeminiToolsToGemini_6086ff = Structure
    def _tools_to_gemini(self, tools: List[Dict]) -> Optional[List[Dict]]:
        declarations = []
        for t in tools:
            func = t.get("function", t)
            declarations.append({
                "name": func.get("name", ""),
                "description": func.get("description", ""),
                "parameters": self._sanitize_schema(
                    func.get("parameters", func.get("input_schema", {}))
                ),
            })
        if not declarations:
            return None
        return [{"functionDeclarations": declarations}]

    # ------------------------------------------------------------------
    # 请求构建 / URL
    # ------------------------------------------------------------------

    # @link:block Gemini_BuildRequest = Emit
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
    ) -> Dict[str, Any]:
        contents, system_texts = self._messages_to_contents(messages)
        payload: Dict[str, Any] = {"contents": contents}
        if system_texts:
            payload["systemInstruction"] = {
                "parts": [{"text": "".join(system_texts)}],
            }
        gen_cfg: Dict[str, Any] = {"maxOutputTokens": max_tokens}
        if temperature is not None:
            gen_cfg["temperature"] = temperature
        if top_p is not None:
            gen_cfg["topP"] = top_p
        payload["generationConfig"] = gen_cfg
        gemini_tools = self._tools_to_gemini(tools or [])
        if gemini_tools:
            payload["tools"] = gemini_tools
        if tool_choice:
            # Gemini 原生无强制 tool_choice，仅可设 functionCallingConfig
            pass
        return payload

    # @link:block Gemini_ChatUrl = Think
    def chat_url(self) -> str:
        base = self.base_url.rstrip("/")
        return f"{base}/models/{self.model_name}:generateContent"

    # @link:block Gemini_StreamUrl = Think
    def stream_url(self) -> str:
        base = self.base_url.rstrip("/")
        return f"{base}/models/{self.model_name}:streamGenerateContent?alt=sse"

    # ------------------------------------------------------------------
    # 响应解析
    # ------------------------------------------------------------------

    # @link:block Gemini_ParseResponse = Emit
    def parse_response(self, data: Dict[str, Any]) -> Dict[str, Any]:
        candidates = data.get("candidates") or []
        text_parts: List[str] = []
        tool_calls = None
        finish_reason = "stop"
        if candidates:
            content = candidates[0].get("content", {})
            for part in content.get("parts", []):
                if "text" in part:
                    text_parts.append(part["text"])
                elif "functionCall" in part:
                    if tool_calls is None:
                        tool_calls = []
                    fc = part["functionCall"]
                    tool_calls.append({
                        "id": fc.get("name", ""),
                        "name": fc.get("name", ""),
                        "arguments": json.dumps(fc.get("args", {}), ensure_ascii=False),
                    })
            fr = candidates[0].get("finishReason", "STOP")
            if fr == "STOP":
                finish_reason = "stop"
            elif fr == "MAX_TOKENS":
                finish_reason = "length"
            elif fr == "MALFORMED_FUNCTION_CALL":
                finish_reason = "tool_calls"
        usage = data.get("usageMetadata")
        usage_out = None
        if usage:
            usage_out = {
                "prompt_tokens": usage.get("promptTokenCount", 0),
                "completion_tokens": usage.get("candidatesTokenCount", 0),
            }
        return {
            "content": "\n".join(text_parts) if text_parts else None,
            "tool_calls": tool_calls,
            "finish_reason": finish_reason,
            "usage": usage_out,
            "reasoning_content": self._extract_reasoning(candidates),
        }

# @link:block FnConfigProvidersGeminiExtractReasoning_0addef = Structure
    @staticmethod
    def _extract_reasoning(candidates: List[Dict]) -> Optional[str]:
        if not candidates:
            return None
        try:
            thought = candidates[0].get("content", {}).get("parts", [])
            for p in thought:
                if "thought" in p:
                    return p["thought"]
        except (TypeError, ValueError, KeyError, AttributeError) as _swallowed_err:
            logger.debug(f"[_extract_reasoning] ignored Exception: {_swallowed_err}")
        return None

# @link:block FnConfigProvidersGeminiParseStreamLine_a6afce = Structure
    def parse_stream_line(self, line: str) -> Optional[Dict[str, Any]]:
        if not line.startswith("data:"):
            return None
        data_str = line[5:].strip()
        if not data_str or data_str == "[DONE]":
            return None
        try:
            data = json.loads(data_str)
        except json.JSONDecodeError:
            return None
        candidates = data.get("candidates") or []
        result: Dict[str, Any] = {}
        usage = data.get("usageMetadata")
        if isinstance(usage, dict):
            result["usage"] = {
                "prompt_tokens": usage.get("promptTokenCount", 0),
                "completion_tokens": usage.get("candidatesTokenCount", 0),
                "total_tokens": usage.get("totalTokenCount", 0)
                or (usage.get("promptTokenCount", 0) + usage.get("candidatesTokenCount", 0)),
            }
        if not candidates:
            return result if result else None
        parts = candidates[0].get("content", {}).get("parts", [])
        for part in parts:
            if "text" in part:
                result["content"] = result.get("content", "") + part["text"]
            elif "thought" in part:
                # Gemini thinking 模型的思考片段（流式）
                result["reasoning_content"] = result.get("reasoning_content", "") + part["thought"]
            elif "functionCall" in part:
                fc = part["functionCall"]
                result["tool_calls"] = result.get("tool_calls", []) + [
                    {"id": fc.get("name", ""), "name": fc.get("name", ""),
                     "arguments": json.dumps(fc.get("args", {}), ensure_ascii=False)},
                ]
        fin = candidates[0].get("finishReason")
        if fin:
            result["finish_reason"] = "stop" if fin == "STOP" else fin.lower()
        return result if result else None
