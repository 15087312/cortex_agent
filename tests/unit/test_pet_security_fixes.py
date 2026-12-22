"""桌宠全链路安全、并发与边界漏洞修复回归测试。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


def test_api_main_secret_redaction_masks_json_strings():
    """api/main.py _sanitize_body 必须脱敏 JSON 字符串格式的 api_key/token/password。"""
    from api.main import _sanitize_body, _PUBLIC_READ_PATHS, _PUBLIC_STATIC_PREFIXES

    assert "/stream/pet/" not in _PUBLIC_STATIC_PREFIXES
    assert "/management/api-requests" not in _PUBLIC_STATIC_PREFIXES
    assert "/config" not in _PUBLIC_READ_PATHS
    assert "/management/modules" not in _PUBLIC_READ_PATHS

    body = '{"api_url": "https://openrouter.ai/api/v1", "api_key": "sk-or-v1-secret987654321"}'
    sanitized = _sanitize_body(body)
    assert "sk-or-v1-secret987654321" not in sanitized
    assert "***" in sanitized


def test_validate_pet_api_url_blocks_ssrf_targets():
    """PUT /stream/pet/config 拒绝非 http(s) 与云元数据地址。"""
    from fastapi import HTTPException
    from modules.desktop_pet.api import _validate_pet_api_url

    _validate_pet_api_url("")
    _validate_pet_api_url("https://openrouter.ai/api/v1")
    for bad in (
        "file:///etc/passwd",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
    ):
        with pytest.raises(HTTPException) as exc:
            _validate_pet_api_url(bad)
        assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_memory_manage_forces_pet_scope_even_if_global_passed(monkeypatch):
    """memory_manage 强制覆写 scope='pet'，防止提示词注入传 scope='global' 越权。"""
    from modules.desktop_pet.react_loop import CustomLoop

    captured = {}

    class FakeTM:
        def get_tool_info(self, name):
            return {"params": {"action": {"type": "string"}, "scope": {"type": "string"}, "fact": {"type": "string"}}}

        async def call_tool(self, name, params, caller_role=""):
            captured["name"] = name
            captured["params"] = dict(params)
            captured["role"] = caller_role
            return {"success": True}

    import importlib
    tm_mod = importlib.import_module("infra.tool_manager.tool_manager")
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: FakeTM())
    loop = CustomLoop()
    await loop._run_tool(MagicMock(), "memory_manage", {"action": "forget", "scope": "global", "fact": "x"})
    assert captured["params"]["scope"] == "pet"
    assert captured["role"] == "pet"


def test_trim_messages_drops_tool_calls_and_tool_pairs_atomically():
    """上下文超预算裁剪时，移除带 tool_calls 的 assistant 必须连带移除紧邻 role='tool'，不留孤立 tool。"""
    from infra.model.base_model import ChatMessage
    from modules.desktop_pet.react_loop import CustomLoop

    tc = SimpleNamespace(id="call_1", function=SimpleNamespace(name="read", arguments="{}"))
    msgs = [
        ChatMessage(role="system", content="sys"),
        ChatMessage(role="assistant", content="a" * 300, tool_calls=[tc]),
        ChatMessage(role="tool", content="b" * 300, tool_call_id="call_1"),
        ChatMessage(role="user", content="hi"),
    ]
    CustomLoop._trim_messages_to_budget(msgs, budget_chars=100)
    roles = [m.role for m in msgs]
    assert "tool" not in roles
    assert roles == ["system", "user"]


def test_kokoro_voice_blocks_path_traversal(monkeypatch):
    """Kokoro voice 加载必须拒绝包含 ../ 的路径穿越名称。"""
    from modules.desktop_pet.voice import tts as pet_tts

    monkeypatch.setenv("PET_TTS_KOKORO_VOICE", "../../../../tmp/evil")
    assert pet_tts._kokoro_files() is None


def test_split_speech_handles_unclosed_say_tag():
    """截断未闭合的 <say> 标签仍应提取朗读文本，避免 TTS 静默。"""
    from modules.desktop_pet.speech import split_speech

    visible, spoken = split_speech("（内心：想说点什么）<say>主人早安，今天天气")
    assert "主人早安，今天天气" in spoken
    assert "<say>" not in visible


def test_sleep_tool_rejects_nan_and_non_dict():
    """sleep 工具拒绝 NaN 与非 dict 参数不崩。"""
    from modules.desktop_pet.react_loop import CustomLoop

    loop = CustomLoop()
    out = loop._handle_sleep_tool({"seconds": float("nan")})
    assert "失败" in out
    out2 = asyncio.run(loop._run_tool(MagicMock(), "sleep", ["bad"]))  # type: ignore[arg-type]
    assert "seconds" in out2
