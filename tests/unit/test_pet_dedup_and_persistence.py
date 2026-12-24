"""桌宠重复回复/双显、毛玻璃弹窗隔离与页面持久化回归测试（全部 mock LLM）。"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest


# ── 1. PetStore: thinking & tool_calls 持久化与旧库迁移 ──


def test_pet_history_persists_thinking_and_tool_calls(tmp_path):
    """写入带 thinking 与 tool_calls 的历史后，重新读取（模拟重进页面）完整还原。"""
    from modules.desktop_pet.store import PetStore

    store = PetStore(db_path=str(tmp_path / "pet.db"))
    tools = [
        {
            "callId": "call_1",
            "name": "calc",
            "args": {"expr": "1+1"},
            "status": "ok",
            "preview": "2",
            "view": {"title": "计算"},
        }
    ]
    mid = store.add_history(
        "assistant",
        "结果是 2",
        thinking="先调用计算器算一下 1+1",
        tool_calls=tools,
    )
    assert mid > 0

    rows = store.get_history(limit=10)
    assert len(rows) == 1
    assert rows[0]["content"] == "结果是 2"
    assert rows[0]["thinking"] == "先调用计算器算一下 1+1"
    assert rows[0]["tool_calls"] == tools


def test_pet_history_migrates_legacy_db_without_thinking_or_tool_calls(tmp_path):
    """旧版 pet.db 缺少 thinking/tool_calls 列时，初始化自动补列且旧数据可读。"""
    db_path = tmp_path / "legacy_pet.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE pet_config (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            persona TEXT NOT NULL,
            api_url TEXT NOT NULL DEFAULT '',
            api_key TEXT NOT NULL DEFAULT '',
            api_model TEXT NOT NULL DEFAULT '',
            api_format TEXT NOT NULL DEFAULT '',
            api_provider TEXT NOT NULL DEFAULT '',
            loop_type TEXT NOT NULL DEFAULT 'direct',
            memory_enabled INTEGER NOT NULL DEFAULT 1,
            updated_at REAL NOT NULL
        );
        INSERT INTO pet_config (id, persona, updated_at) VALUES (1, 'old', 1.0);
        CREATE TABLE pet_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        INSERT INTO pet_history (role, content, created_at) VALUES ('assistant', '旧消息', 1.0);
        """
    )
    conn.commit()
    conn.close()

    from modules.desktop_pet.store import PetStore

    store = PetStore(db_path=str(db_path))
    rows = store.get_history(limit=10)
    assert len(rows) == 1
    assert rows[0]["content"] == "旧消息"
    assert rows[0]["thinking"] == ""
    assert rows[0]["tool_calls"] == []


# ── 2. 重复回复拦截：归一化比对 + CustomLoop + _stream_task + _after_reply ──


def test_last_assistant_same_as_normalizes_say_tags_and_whitespace(tmp_path):
    """<say> 标签与多余空白差异也应识别为重复回复。"""
    from modules.desktop_pet.pet_context_mixin import PetContextMixin
    from modules.desktop_pet.store import PetStore

    store = PetStore(db_path=str(tmp_path / "pet.db"))
    store.add_history("assistant", "主人，要不要休息一下？")

    assert PetContextMixin._last_assistant_same_as(None, "<say>主人，要不要休息一下？</say>", store) is True
    assert PetContextMixin._last_assistant_same_as(None, "  主人，要不要休息一下？  ", store) is True
    assert PetContextMixin._last_assistant_same_as(None, "换个新话题吧", store) is False


@pytest.mark.asyncio
async def test_stream_task_persists_thinking_tools_and_blocks_duplicate_followup(tmp_path, monkeypatch):
    """_stream_task 持久化 thinking/tool_calls，且同一流内第 2 轮重复回复不会二次落库或广播。"""
    from modules.desktop_pet.pet_engine import PetEngine
    from modules.desktop_pet.store import PetStore

    store = PetStore(db_path=str(tmp_path / "pet.db"))
    monkeypatch.setattr(PetStore, "get_instance", classmethod(lambda cls: store))

    engine = PetEngine()
    emitted_events = []
    monkeypatch.setattr(engine, "_emit_pet_event", lambda ev, data: emitted_events.append((ev, data)))

    class _FakeLoop:
        name = "direct"

        async def run(self, eng, text, on_token=None, on_reasoning=None, on_message=None, extra_system="", on_tool=None):
            if on_reasoning:
                on_reasoning("思考步骤1 ")
                on_reasoning("思考步骤2")
            if on_tool:
                on_tool("tool_call", {"call_id": "c1", "name": "calc", "args": {"x": 1}})
                on_tool("tool_result", {"call_id": "c1", "name": "calc", "args": {"x": 1}, "status": "ok", "preview": "2"})
            if on_message:
                on_message("<say>你好呀</say>")
                # 第 2 轮重复同一句话 → 应被拦截，不落库也不广播
                on_message("你好呀")
            return "你好呀"

    engine._loop = _FakeLoop()
    tokens = []
    await engine._stream_task("hi", on_token=tokens.append)

    rows = store.get_history(limit=10)
    assistant_rows = [r for r in rows if r["role"] == "assistant"]
    assert len(assistant_rows) == 1
    assert assistant_rows[0]["content"] == "你好呀"
    assert assistant_rows[0]["thinking"] == "思考步骤1 思考步骤2"
    assert len(assistant_rows[0]["tool_calls"]) == 1
    assert assistant_rows[0]["tool_calls"][0]["name"] == "calc"
    assert assistant_rows[0]["tool_calls"][0]["status"] == "ok"

    assistant_events = [d for ev, d in emitted_events if ev == "message" and d.get("role") == "assistant"]
    assert len(assistant_events) == 1
    assert assistant_events[0]["thinking"] == "思考步骤1 思考步骤2"
    assert len(assistant_events[0]["tool_calls"]) == 1


@pytest.mark.asyncio
async def test_custom_loop_stops_when_autothink_repeats_db_last_assistant(tmp_path, monkeypatch):
    """主动思考新开 CustomLoop.run() 时，若首轮输出与库内最近一条相同，直接停止不再次上报。"""
    from modules.desktop_pet.react_loop import CustomLoop
    from modules.desktop_pet.store import PetStore

    store = PetStore(db_path=str(tmp_path / "pet.db"))
    store.add_history("assistant", "今天天气不错呢")
    monkeypatch.setattr(PetStore, "get_instance", classmethod(lambda cls: store))

    engine = MagicMock()
    engine.config = {
        "min_think_interval": 0,
        "idle_backoff_max": 1,
        "tools_enabled": False,
        "max_loop_rounds": 3,
        "max_output_tokens": 128,
        "self_exploration_enabled": False,
    }
    engine.build_context = AsyncMock(return_value="")
    engine.build_messages = MagicMock(return_value=[])

    loop = CustomLoop()
    monkeypatch.setattr(loop, "_react_cycle", AsyncMock(return_value="<say>今天天气不错呢</say>"))

    received = []
    reply = await loop.run(engine, "", on_message=lambda m, *a: received.append(m))
    assert reply == ""
    assert received == []


@pytest.mark.asyncio
async def test_after_reply_does_not_refresh_last_reply_timestamp_for_identical_recent_text(monkeypatch):
    """_after_reply 对 5 秒内相同文本不刷新 last_reply 时间戳，避免气泡二次弹出。"""
    from modules.desktop_pet.pet_engine import PetEngine

    engine = PetEngine()
    t0 = time.time()
    engine.last_reply = {"time": t0, "text": "同一句回复"}
    monkeypatch.setattr(engine, "emit_reply", AsyncMock())
    monkeypatch.setattr(engine, "_player", MagicMock())

    await engine._after_reply("同一句回复", user_turn=False)
    assert engine.last_reply["time"] == t0


# ── 3. Pet.vue 前端防双显与持久化静态回归契约 ──


def test_pet_vue_deduplicates_auto_stream_and_persists_state():
    """验证 Pet.vue 关键修复点：自动流不再放行重复插入、历史还原 thinking/tool_calls、UI 状态持久化。"""
    src = Path("frontend/src/pages/Pet.vue").read_text(encoding="utf-8")
    # 1) 不再有仅拦截手动流的漏网判断
    assert "if (sending.value && !currentStreamIsAuto) return" not in src
    assert "if (sending.value) return" in src
    # 2) loadHistory 还原 thinking 与 tool_calls
    assert "m.tool_calls" in src
    assert "thinking: m.thinking || ''" in src
    # 3) 页面 UI 状态持久化（tab / input / stopAuto / toolSearch / memKind / memText）
    assert "cortex_pet_page_state_v1" in src
    assert "setStopAuto(" in src
