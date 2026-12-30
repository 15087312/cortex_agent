"""Reproduce successful HTTP responses with no usable assistant message."""
import asyncio

import pytest

from infra.model.base_model import ChatMessage
from tests.unit.test_large_model_client_ext import _attach, _make_client, _MockResponse


def response(text, **choice):
    return _MockResponse(status=200, data={
        "choices": [{"message": {"role": "assistant", "content": text}, **choice}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    })


@pytest.mark.parametrize("method", ["chat", "generate", "chat_stream"])
def test_empty_http_success_retries_in_current_request_only(method):
    client = _make_client()
    if method == "chat_stream":
        first = _MockResponse(status=200, lines=[b"data: [DONE]\n"])
        second = _MockResponse(status=200, lines=[b'data: {"choices":[{"delta":{"content":"ok"}}]}\n', b"data: [DONE]\n"])
    else:
        first, second = response("  "), response("ok")
    http = _attach(client, responses=[first, second])
    if method == "generate":
        assert asyncio.run(client.generate("test", system_prompt="task", max_retries=2)) == "ok"
    else:
        result = asyncio.run(getattr(client, method)([ChatMessage("user", "test")], max_retries=2))
        assert result.message.content == "ok"
        if method == "chat":
            assert result.usage["total_tokens"] == 6
    assert len(http.captured) == 2


def test_empty_stream_with_visible_reasoning_not_replayed():
    client = _make_client()
    first = _MockResponse(status=200, lines=[
        b'data: {"choices":[{"delta":{"reasoning_content":"work"}}]}\n', b"data: [DONE]\n"])
    http = _attach(client, responses=[first])
    chunks = []
    asyncio.run(client.chat_stream([ChatMessage("user", "test")], on_reasoning=chunks.append, max_retries=2))
    assert chunks == ["work"] and len(http.captured) == 1


def test_tool_call_without_text_is_not_replayed():
    client = _make_client()
    http = _attach(client, responses=[_MockResponse(status=200, data={
        "choices": [{"message": {"content": None, "tool_calls": [
            {"id": "id", "function": {"name": "write", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}],
    })])
    result = asyncio.run(client.chat([ChatMessage("user", "test")], max_retries=2))
    assert result.message.tool_calls[0].name == "write" and len(http.captured) == 1


def test_empty_retry_exhaustion_does_not_promote_internal_thoughts():
    client = _make_client()
    http = _attach(client, responses=[_MockResponse(status=200, data={
        "choices": [{"message": {"reasoning_content": "not an answer", "content": None}}]}) for _ in range(3)])
    result = asyncio.run(client.generate("test", system_prompt="task", max_retries=2))
    assert result == "" and len(http.captured) == 2


def test_retry_reasoning_only_truncation_without_expanding_deepseek_budget(monkeypatch):
    from config.settings import settings
    monkeypatch.setattr(settings, "LARGE_MODEL_PROVIDER", "")
    client = _make_client(api_url="https://openrouter.ai/api/v1", model_name="deepseek/deepseek-v4.1-flash-1214")
    first = _MockResponse(status=200, data={
        "choices": [{"message": {"content": None, "reasoning": "internal"}, "finish_reason": "length"}],
    })
    http = _attach(client, responses=[first, response("ok")])
    result = asyncio.run(client.chat([ChatMessage("user", "test")], max_tokens=480, max_retries=2))
    assert result.message.content == "ok"
    assert [r["json"]["max_tokens"] for r in http.captured] == [480, 480]
    assert [r["json"]["reasoning"]["enabled"] for r in http.captured] == [True, False]
    assert client.enable_thinking


def test_empty_native_body_is_a_blank_reply_on_a_single_budgeted_attempt():
    client = _make_client()
    http = _attach(client, responses=[_MockResponse(status=200, data=None)])
    result = asyncio.run(client.chat([ChatMessage("user", "test")], max_retries=1))
    assert not result.message.content and not result.message.tool_calls and len(http.captured) == 1
