"""config/providers 格式层测试（接线 infra/model 后首次有专项覆盖）

覆盖：
- registry URL 推断 / 显式格式选择
- 三格式 build_request（openai top_p / anthropic system 提取 / dashscope input）
- chat_url 归一化（/chat/completions、/messages、dashscope 原样）
- parse_response（openai reasoning_content、anthropic content blocks、dashscope choices/text）
"""
import pytest

from config.providers.registry import ProviderRegistry, get_provider
from config.providers.openai import OpenAIProvider
from config.providers.anthropic import AnthropicProvider
from config.providers.dashscope import DashScopeProvider

_registry = ProviderRegistry()


# ── registry：URL 推断 ─────────────────────────────────────────────────────

def test_registry_detects_dashscope():
    assert _registry.get_provider_class("https://dashscope.aliyuncs.com/api/v1") is DashScopeProvider
    assert _registry.get_provider_class("https://modelscope.cn/api/v1") is DashScopeProvider


def test_registry_detects_anthropic():
    assert _registry.get_provider_class("https://api.anthropic.com/v1") is AnthropicProvider
    assert _registry.get_provider_class("https://api.claude.ai") is AnthropicProvider


def test_registry_defaults_openai():
    assert _registry.get_provider_class("https://api.deepseek.com/v1") is OpenAIProvider
    assert _registry.get_provider_class("") is OpenAIProvider


def test_registry_explicit_format_overrides_url():
    # 显式格式优先于 URL 推断
    assert _registry.get_provider_class_by_format("anthropic") is AnthropicProvider
    assert _registry.get_provider_class_by_format("dashscope") is DashScopeProvider
    assert _registry.get_provider_class_by_format("openai") is OpenAIProvider
    assert _registry.get_provider_class_by_format("") is None
    assert _registry.get_provider_class_by_format("unknown") is None


def test_get_provider_respects_explicit_format():
    p = get_provider("m", "k", "https://api.openai.com/v1", api_format="anthropic")
    assert isinstance(p, AnthropicProvider)


# ── chat_url 归一化（§26/§27 回归：消除 /v1 直接 404）────────────────────────

def test_openai_chat_url_normalizes():
    assert OpenAIProvider("k", "https://api.openai.com/v1", "m").chat_url() == "https://api.openai.com/v1/chat/completions"
    assert OpenAIProvider("k", "https://openrouter.ai/api/v1/chat/completions", "m").chat_url() == "https://openrouter.ai/api/v1/chat/completions"
    assert OpenAIProvider("k", "https://api.deepseek.com/v1", "m").chat_url() == "https://api.deepseek.com/v1/chat/completions"


def test_openai_chat_url_no_v1():
    """base_url 无 /v1 且不以 /chat/completions 结尾 → 拼接 /v1/chat/completions（87）"""
    p = OpenAIProvider("k", "https://api.example.com/base", "m")
    assert p.chat_url() == "https://api.example.com/base/v1/chat/completions"


def test_anthropic_chat_url_messages():
    assert AnthropicProvider("k", "https://api.anthropic.com/v1", "m").chat_url() == "https://api.anthropic.com/v1/messages"
    assert AnthropicProvider("k", "https://api.anthropic.com/v1/messages", "m").chat_url() == "https://api.anthropic.com/v1/messages"


def test_dashscope_chat_url_raw():
    assert DashScopeProvider("k", "https://dashscope.aliyuncs.com/api/v1/apps/x", "m").chat_url() == "https://dashscope.aliyuncs.com/api/v1/apps/x"


# ── build_request 三格式 ────────────────────────────────────────────────────

def test_openai_build_headers():
    p = OpenAIProvider("k", "u", "model-x")
    assert p.build_headers()["Authorization"] == "Bearer k"
    assert p.build_headers()["Content-Type"] == "application/json"


def test_openai_build_request_minimal():
    """无 top_p/stream/tools/tool_choice → 不写这些键（37->39 / 41->43 / 43->45）"""
    p = OpenAIProvider("k", "u", "model-x")
    body = p.build_request([{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.5)
    assert body["model"] == "model-x"
    assert "top_p" not in body
    assert "stream" not in body
    assert "tools" not in body
    assert "tool_choice" not in body


def test_openai_build_request_stream_only():
    p = OpenAIProvider("k", "u", "model-x")
    body = p.build_request([{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.5, stream=True)
    assert body["stream"] is True  # 39-40


def test_openai_build_request_with_top_p():
    p = OpenAIProvider("k", "u", "model-x")
    body = p.build_request(
        [{"role": "user", "content": "hi"}],
        max_tokens=10, temperature=0.5, tools=[{"function": {"name": "t", "description": "d"}}],
        tool_choice="required", top_p=0.9,
    )
    assert body["model"] == "model-x"
    assert body["max_tokens"] == 10
    assert body["top_p"] == 0.9
    assert body["tools"][0]["function"]["name"] == "t"
    assert body["tool_choice"] == "required"


def test_openai_build_request_openrouter_supplier():
    """OpenRouter URL + 供应商偏好 → build_request 注入 provider.order 路由（网关按优先级尝试）"""
    p = OpenAIProvider("k", "https://openrouter.ai/api/v1", "openrouter/auto")
    p.openrouter_supplier = "DeepInfra, Together"
    body = p.build_request([{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.5)
    assert body["provider"] == {"order": ["DeepInfra", "Together"], "allow_fallbacks": True}


def test_openai_build_request_openrouter_supplier_single():
    """单个供应商 → order 只含一项，仍保留 allow_fallbacks"""
    p = OpenAIProvider("k", "https://openrouter.ai/api/v1", "m")
    p.openrouter_supplier = "Groq"
    body = p.build_request([{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.5)
    assert body["provider"]["order"] == ["Groq"]


def test_openai_build_request_openrouter_supplier_ignored_elsewhere():
    """非 OpenRouter 端点即使配了供应商也不注入 provider（避免误伤其他 OpenAI 兼容端点）"""
    p = OpenAIProvider("k", "https://api.deepseek.com/v1", "deepseek")
    p.openrouter_supplier = "DeepInfra"
    body = p.build_request([{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.5)
    assert "provider" not in body


def test_openai_build_request_openrouter_empty_supplier():
    """OpenRouter 但供应商留空 → 不注入 provider，由网关默认负载均衡"""
    p = OpenAIProvider("k", "https://openrouter.ai/api/v1", "openrouter/auto")
    p.openrouter_supplier = ""
    body = p.build_request([{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.5)
    assert "provider" not in body


def test_openai_build_request_numes_uses_reasoning_object():
    """Numes 聚合网关的 DeepSeek 必须发 reasoning 对象，而非原生 thinking 字段"""
    p = OpenAIProvider("k", "https://api.numes.ai/api/v1", "deepseek/deepseek-v4.1-flash:free")
    body = p.build_request([{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.5)
    assert body["reasoning"] == {"enabled": True}
    assert "thinking" not in body

    body_off = p.build_request(
        [{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.5,
        enable_thinking=False,
    )
    assert body_off["reasoning"] == {"enabled": False}
    assert "thinking" not in body_off

    body_effort = p.build_request(
        [{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.5,
        reasoning_effort="high",
    )
    assert body_effort["reasoning"] == {"effort": "high"}


def test_openai_build_request_xship_uses_reasoning_object():
    """xship 网关使用 reasoning 对象传递推理强度（xhigh 等），不误用 DeepSeek 原生字段"""
    p = OpenAIProvider("k", "https://ai.xship.top/v1", "gemini-neon:free")
    body = p.build_request(
        [{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.5,
        reasoning_effort="xhigh",
    )
    assert body["reasoning"] == {"effort": "xhigh"}
    assert "thinking" not in body
    assert "reasoning_effort" not in body

    body_off = p.build_request(
        [{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.5,
        enable_thinking=False, reasoning_effort="xhigh",
    )
    assert body_off["reasoning"] == {"enabled": False}


def test_openai_build_request_deepseek_native_keeps_thinking():
    """DeepSeek 原生端点仍使用 thinking 字段"""
    p = OpenAIProvider("k", "https://api.deepseek.com/v1", "deepseek-chat")
    body = p.build_request([{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.5)
    assert body["thinking"] == {"type": "enabled"}
    assert "reasoning" not in body


def test_anthropic_build_request_extracts_system():
    p = AnthropicProvider("k", "u", "claude-x")
    body = p.build_request(
        [{"role": "system", "content": "你是助手"}, {"role": "user", "content": "hi"}],
        max_tokens=10, temperature=0.2,
    )
    assert body["system"] == "你是助手"
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert "temperature" not in body  # anthropic 顶层无 temperature


def test_dashscope_build_request_wraps_input():
    p = DashScopeProvider("k", "u", "qwen-x")
    body = p.build_request(
        [{"role": "user", "content": "hi"}], max_tokens=10, temperature=0.1, stream=True,
    )
    assert body["input"]["messages"] == [{"role": "user", "content": "hi"}]
    assert body["parameters"]["max_tokens"] == 10
    assert body["stream"] is True


# ── parse_response 三格式 ───────────────────────────────────────────────────

def test_openai_parse_response_with_reasoning():
    p = OpenAIProvider("k", "u", "m")
    r = p.parse_response({
        "choices": [{"message": {"content": "答", "reasoning_content": "思考", "tool_calls": [{"id": "c1", "function": {"name": "t", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3},
    })
    assert r["content"] == "答"
    assert r["reasoning_content"] == "思考"
    assert r["tool_calls"][0]["name"] == "t"
    assert r["finish_reason"] == "tool_calls"
    assert r["usage"]["prompt_tokens"] == 5


def test_openai_parse_response_no_choices():
    p = OpenAIProvider("k", "u", "m")
    r = p.parse_response({})
    assert r == {"content": "", "tool_calls": None, "finish_reason": "stop", "usage": None}


def test_openai_parse_response_no_tool_calls():
    """无 tool_calls → tool_calls=None（61->71 False 分支）"""
    p = OpenAIProvider("k", "u", "m")
    r = p.parse_response({
        "choices": [{"message": {"content": "答"}, "finish_reason": "stop"}],
        "usage": None,
    })
    assert r["tool_calls"] is None
    assert r["content"] == "答"


def test_anthropic_parse_response_blocks():
    p = AnthropicProvider("k", "u", "m")
    r = p.parse_response({
        "content": [{"type": "text", "text": "你好"}, {"type": "tool_use", "id": "t1", "name": "calc", "input": {"a": 1}}],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 10, "output_tokens": 5},
    })
    assert r["content"] == "你好"
    assert r["tool_calls"][0]["name"] == "calc"
    assert r["finish_reason"] == "tool_calls"
    assert r["usage"]["prompt_tokens"] == 10


def test_dashscope_parse_response_choices():
    p = DashScopeProvider("k", "u", "m")
    r = p.parse_response({
        "output": {"choices": [{"message": {"content": "好"}, "finish_reason": "stop"}]},
        "usage": {"total_tokens": 8},
    })
    assert r["content"] == "好"
    assert r["finish_reason"] == "stop"


def test_dashscope_parse_response_text_fallback():
    p = DashScopeProvider("k", "u", "m")
    r = p.parse_response({"output": {"text": "纯文本"}})
    assert r["content"] == "纯文本"


# ── stream 解析（单行）──────────────────────────────────────────────────────

def test_openai_stream_line():
    p = OpenAIProvider("k", "u", "m")
    assert p.parse_stream_line("data: {") is None  # 非 JSON
    r = p.parse_stream_line('data: {"choices":[{"delta":{"content":"加"}}]}')
    assert r == {"content": "加"}


def test_openai_stream_line_non_data_prefix():
    assert OpenAIProvider("k", "u", "m").parse_stream_line("ping: x") is None  # 91


def test_openai_stream_line_done():
    assert OpenAIProvider("k", "u", "m").parse_stream_line("data: [DONE]") is None  # 94


def test_openai_stream_line_no_choices():
    assert OpenAIProvider("k", "u", "m").parse_stream_line('data: {"id":"1"}') is None  # 101


def test_openai_stream_line_tool_calls_only():
    """delta 只有 tool_calls → 返回 tool_calls（104->106 / 107）"""
    p = OpenAIProvider("k", "u", "m")
    r = p.parse_stream_line(
        'data: {"choices":[{"delta":{"tool_calls":[{"function":{"name":"calc","arguments":"{}"}}]}}]}'
    )
    assert r["tool_calls"][0]["function"]["name"] == "calc"


def test_openai_stream_line_content_and_finish():
    """delta 有 content + finish_reason → 两个键都返回（110）"""
    p = OpenAIProvider("k", "u", "m")
    r = p.parse_stream_line(
        'data: {"choices":[{"delta":{"content":"完"},"finish_reason":"stop"}]}'
    )
    assert r["content"] == "完"
    assert r["finish_reason"] == "stop"


def test_openai_stream_line_empty_delta():
    """delta 为空 → 返回 None"""
    assert OpenAIProvider("k", "u", "m").parse_stream_line(
        'data: {"choices":[{"delta":{}}]}'
    ) is None


def test_anthropic_stream_line():
    p = AnthropicProvider("k", "u", "m")
    r = p.parse_stream_line('data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"加"}}')
    assert r == {"content": "加"}


# ── 统一 reasoning 对象网关判定（config.providers.base.is_reasoning_object_gateway）──

def test_is_reasoning_object_gateway_registry():
    """OpenRouter / Numes / xship 的 base_url 都判为 reasoning 对象网关"""
    from config.providers.base import is_reasoning_object_gateway
    assert is_reasoning_object_gateway("https://openrouter.ai/api/v1")
    assert is_reasoning_object_gateway("https://api.numes.ai/api/v1")
    assert is_reasoning_object_gateway("https://ai.xship.top/v1")


def test_is_reasoning_object_gateway_non_registry():
    """DeepSeek / Groq 等原生字段网关不判为 reasoning 对象网关"""
    from config.providers.base import is_reasoning_object_gateway
    assert not is_reasoning_object_gateway("https://api.deepseek.com/v1")
    assert not is_reasoning_object_gateway("https://api.groq.com/openai/v1")
    assert not is_reasoning_object_gateway("")



def test_catalog_xship_entry():
    """xship 已注册进 catalog：base_url / api_format / env_key / supports_reasoning"""
    from config.providers.catalog import get_spec
    spec = get_spec("xship")
    assert spec is not None
    assert spec.name == "xship"
    assert spec.base_url == "https://ai.xship.top/v1"
    assert spec.api_format == "openai"
    assert spec.env_key == "XSHIP_API_KEY"
    assert spec.supports_reasoning is True
