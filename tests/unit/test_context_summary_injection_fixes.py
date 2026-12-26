"""上下文超限总结触发与注入修复回归测试：
1. _maybe_summarize_context 不再截断单条消息前 500 字，长消息/长工具输出可正常触发总结；
2. ContextSlicer (chatonly) 在 ratio/tokens 模式下复用 DB 滚动摘要与水位线；
3. BaseModelClient.chat() 默认回退合并全部 system 消息，不丢弃第二条【更早对话摘要】。
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.mark.asyncio
async def test_maybe_summarize_counts_full_long_message_not_500_char_prefix(monkeypatch):
    from infra.model.base_model import ChatMessage
    from modules.thinking.core.model_runner import ModelRunner

    runner = ModelRunner.__new__(ModelRunner)
    runner.model_id = "large-test"
    runner.tier = "large"
    runner.session_id = "sess-long"
    monkeypatch.setattr(ModelRunner, "context_window_size", property(lambda self: 2000))
    runner._thinker = None
    runner.blackboard = None
    runner._loaded_context_summary = ""
    runner._loaded_context_summary_until_id = ""
    runner._loaded_context_summary_until_created_at = ""

    monkeypatch.setattr(
        "modules.thinking.context.dialog_memory.context_config",
        lambda: {"mode": "ratio", "ratio": 0.5, "max_tokens": 0, "max_messages": 0},
    )
    runner._summarize = AsyncMock(return_value="精炼后的更早总结")
    persisted = []
    runner._persist_context_summary = lambda s, uid, uat="", **kw: persisted.append((s, uid, uat))

    # 单条长消息 8000 字符（若按旧逻辑 [:500] 截断只会估 ~250 token，根本不会触发 1000 阈值）
    m_old = ChatMessage(role="user", content="超长内容" * 2000, db_id="msg-1", db_created_at="2026-12-03T10:00:00")
    m_recent = ChatMessage(role="user", content="最新问题", db_id="msg-2", db_created_at="2026-12-03T10:01:00")
    messages = [
        ChatMessage(role="system", content="你是助手"),
        m_old,
        ChatMessage(role="assistant", content="收到"),
        m_recent,
    ]

    triggered = await runner._maybe_summarize_context(messages, "最新问题")
    assert triggered is True
    runner._summarize.assert_awaited_once()
    assert any(getattr(m, "is_context_summary", False) and "精炼后的更早总结" in (m.content or "") for m in messages)
    assert persisted and persisted[0][0] == "精炼后的更早总结" and persisted[0][1] == "msg-1"


@pytest.mark.asyncio
async def test_context_slicer_injects_rolling_summary_in_ratio_mode(monkeypatch):
    from modules.thinking.chat_light.context_slicer import ContextSlicer

    monkeypatch.setattr(
        "modules.thinking.chat_light.context_slicer.context_config",
        lambda: {"mode": "ratio", "ratio": 0.8, "max_tokens": 0, "max_messages": 0},
    )
    fake_repo = MagicMock()
    fake_repo.get_context_summary.return_value = {
        "summary": "用户此前在排查数据库锁冲突",
        "summarized_until_id": "m-10",
        "summarized_until_created_at": "2026-12-03T10:00:00",
    }
    monkeypatch.setattr("modules.database.session_repo.get_session_repo", lambda: fake_repo)

    seen_after = {}

    def fake_load(session_id, **kw):
        seen_after.update(kw)
        return [{"role": "user", "content": "现在怎么样了", "id": "m-11", "created_at": "2026-12-03T10:02:00"}]

    monkeypatch.setattr("modules.thinking.chat_light.context_slicer.load_dialog_from_db", fake_load)

    slicer = ContextSlicer()
    out = await slicer.slice(messages=[], memory_context="长期记忆A", session_id="s-1")

    assert seen_after["after_id"] == "m-10"
    assert seen_after["after_created_at"] == "2026-12-03T10:00:00"
    sys_contents = [m["content"] for m in out if m["role"] == "system"]
    assert any("长期记忆A" in c for c in sys_contents)
    assert any("【更早对话摘要】" in c and "数据库锁冲突" in c for c in sys_contents)
    assert out[-1]["content"] == "现在怎么样了"


@pytest.mark.asyncio
async def test_base_model_client_chat_fallback_merges_all_system_messages():
    from infra.model.base_model import BaseModelClient, ChatMessage

    captured = {}

    class DummyClient(BaseModelClient):
        async def generate(self, prompt: str, system_prompt: str = "", **kwargs) -> str:
            captured["prompt"] = prompt
            captured["system_prompt"] = system_prompt
            return "ok"

        async def generate_stream(self, prompt: str, system_prompt: str = "", **kwargs):
            yield "ok"

        async def health_check(self) -> bool:
            return True

    client = DummyClient(api_key="k", api_url="http://localhost")
    msgs = [
        ChatMessage(role="system", content="系统人设"),
        ChatMessage(role="system", content="【更早对话摘要】\n之前讨论过部署方案", is_context_summary=True),
        ChatMessage(role="user", content="继续"),
    ]
    resp = await client.chat(msgs)
    assert resp.message.content == "ok"
    assert "系统人设" in captured["system_prompt"]
    assert "之前讨论过部署方案" in captured["system_prompt"]
