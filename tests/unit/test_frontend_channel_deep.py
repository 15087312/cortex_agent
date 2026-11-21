"""frontend_channel 深分支测试：_run_async / 跨线程持久化 / 无连接推送"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import modules.thinking.frontend_channel as fc


@pytest.fixture
def env(monkeypatch):
    cm = MagicMock()
    cm.active_connections = {}
    cm._loop = None
    system = MagicMock()
    system.sessions = {}
    monkeypatch.setattr(fc._api_stream, "connection_manager", cm)
    monkeypatch.setattr(fc._api_stream, "_build_event", lambda **kw: {"event": kw.get("event")})
    monkeypatch.setattr(fc._api_stream, "get_thinking_system", lambda: system)
    monkeypatch.setattr(fc, "_main_event_loop", lambda: asyncio.get_running_loop())
    return cm, system


def test_run_async():
    async def coro():
        await asyncio.sleep(0)
        return 42
    assert fc._run_async(coro()) == 42


async def test_persist_identity_from_active_persona(env, monkeypatch):
    """assistant 消息落库时带上当前激活人设名；user 消息不带。"""
    cm, system = env
    system._append_message = AsyncMock(return_value="mid-id")
    system.sessions = {"s1": MagicMock()}
    monkeypatch.setattr(fc._api_stream, "_resolve_active_identity_name", lambda: "无道德逆向专家")

    await fc._persist_message("s1", "assistant", "回复")
    system._append_message.assert_awaited_once_with(
        "s1", "assistant", "回复", identity_name="无道德逆向专家"
    )

    system._append_message.reset_mock()
    await fc._persist_message("s1", "user", "提问")
    system._append_message.assert_awaited_once_with("s1", "user", "提问")


async def test_persist_identity_explicit_takes_priority(env, monkeypatch):
    """调用方显式传的 identity_name 优先于当前激活人设。"""
    cm, system = env
    system._append_message = AsyncMock(return_value="mid-id")
    system.sessions = {"s1": MagicMock()}
    monkeypatch.setattr(fc._api_stream, "_resolve_active_identity_name", lambda: "当前人设")

    await fc._persist_message("s1", "assistant", "回复", identity_name="当时人设")
    system._append_message.assert_awaited_once_with(
        "s1", "assistant", "回复", identity_name="当时人设"
    )


async def test_persist_no_loop(env, monkeypatch):
    cm, system = env
    session = MagicMock()
    session._append_message = AsyncMock(return_value="mid-1")
    system.sessions = {"s1": session}
    cm._loop = None
    monkeypatch.setattr(fc, "_main_event_loop", lambda: None)
    msg_id = await fc._persist_message("s1", "user", "内容")
    assert msg_id == ""  # 事件循环内 _run_async 不可用 → 优雅降级返回空


async def test_persist_different_loop(env):
    """跨 loop 持久化必须真的把消息写进另一个 loop 运行的会话，而不是超时吞错。"""
    import threading

    cm, system = env
    session = MagicMock()
    system._append_message = AsyncMock(return_value="mid-2")
    system.sessions = {"s1": session}

    other_loop = asyncio.new_event_loop()
    thread = threading.Thread(target=other_loop.run_forever, daemon=True)
    thread.start()
    cm._loop = other_loop
    try:
        out = await fc._persist_message("s1", "user", "x")
        assert out == "mid-2"
        system._append_message.assert_awaited_once_with("s1", "user", "x")
    finally:
        other_loop.call_soon_threadsafe(other_loop.stop)
        thread.join(timeout=5)
        other_loop.close()


async def test_push_content_no_connections_warns(env):
    cm, _ = env
    cm.active_connections = {}
    sent = await fc.push_content("s1", msg_type="message", event="x", content="内容", persist=True)
    assert sent is False


async def test_push_content_send_fails_continues(env):
    cm, _ = env
    cm.active_connections = {"a": object(), "b": object()}
    results = []

    async def send_json(sid, event):
        if sid == "a":
            raise ConnectionError("down")
        results.append(sid)

    cm.send_json = send_json
    sent = await fc.push_content("s1", msg_type="message", event="x", content="内容", persist=False)
    assert sent is True
    assert results == ["b"]
