"""chat_gateway 测试：模式解析 / schema 对齐 / 事件流 / 路由分流"""
import asyncio
import json
import os
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import modules.thinking.chat_gateway as cg


# ── _resolve_mode ──────────────────────────────────────────────────────

def test_resolve_mode_chatonly(monkeypatch):
    import config.settings as cfg_mod
    monkeypatch.setenv("CORTEX_MODE", "chatonly")
    assert cg._resolve_mode() == "chatonly"
    monkeypatch.setenv("CORTEX_MODE", "chat_only")
    assert cg._resolve_mode() == "chatonly"
    monkeypatch.setenv("CORTEX_MODE", "chat-only")
    assert cg._resolve_mode() == "chatonly"


def test_resolve_mode_agent(monkeypatch):
    from config.settings import settings
    monkeypatch.setenv("CORTEX_MODE", "agent")
    assert cg._resolve_mode() == "agent"
    monkeypatch.setattr(settings, "CORTEX_MODE", "agent")
    monkeypatch.delenv("CORTEX_MODE", raising=False)
    assert cg._resolve_mode() == "agent"


# ── ensure_shared_schema ───────────────────────────────────────────────

def test_ensure_shared_schema_migrates(tmp_path, monkeypatch):
    db = str(tmp_path / "mem.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE chat_sessions (id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE chat_messages (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(cg, "_schema_checked", False)
    monkeypatch.setenv("MEMORY_DB_PATH", db)
    cg.ensure_shared_schema()
    conn = sqlite3.connect(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(chat_sessions)").fetchall()}
    assert "execution_mode" in cols and "metadata_json" in cols
    mcols = {r[1] for r in conn.execute("PRAGMA table_info(chat_messages)").fetchall()}
    assert "tier" in mcols and "metadata_json" in mcols
    conn.close()
    assert cg._schema_checked is True


def test_ensure_shared_schema_idempotent(tmp_path, monkeypatch):
    db = str(tmp_path / "mem2.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, execution_mode TEXT)")
    conn.execute("CREATE TABLE chat_messages (id TEXT PRIMARY KEY, tier TEXT)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(cg, "_schema_checked", False)
    monkeypatch.setenv("MEMORY_DB_PATH", db)
    cg.ensure_shared_schema()
    assert cg._schema_checked is True
    cg.ensure_shared_schema()  # 二次调用幂等


def test_ensure_shared_schema_missing_tables(tmp_path, monkeypatch):
    db = str(tmp_path / "mem3.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE unrelated (x TEXT)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(cg, "_schema_checked", False)
    monkeypatch.setenv("MEMORY_DB_PATH", db)
    cg.ensure_shared_schema()  # 表不存在 → 不置 flag
    assert cg._schema_checked is False


def test_ensure_shared_schema_error(monkeypatch):
    monkeypatch.setattr(cg, "_schema_checked", False)
    monkeypatch.setenv("MEMORY_DB_PATH", "/nonexistent/dir/x.db")
    cg.ensure_shared_schema()  # 不抛异常


# ── 工具函数 ───────────────────────────────────────────────────────────

def test_envelope():
    e = cg._envelope("s1", "ack", "received", "内容", "system", {"k": 1})
    assert e["type"] == "ack"
    assert e["data"] == {"k": 1}


async def test_safe_ws_send():
    ws = MagicMock()
    ws.send_json = AsyncMock(return_value=None)
    assert await cg._safe_ws_send(ws, {}) is True
    ws2 = MagicMock()
    ws2.send_json = AsyncMock(side_effect=RuntimeError("down"))
    assert await cg._safe_ws_send(ws2, {}) is False


def test_get_chat_thinker_lazy(monkeypatch):
    monkeypatch.setattr(cg, "_chat_thinker", None)
    thinker = MagicMock()
    monkeypatch.setattr("modules.thinking.chat_light.continuous_thinker.ContinuousThinker", lambda: thinker)
    assert cg._get_chat_thinker() is thinker
    assert cg._get_chat_thinker() is thinker


# ── _consume_turn ──────────────────────────────────────────────────────

class FakeWS:
    def __init__(self):
        self.sent = []

    async def send_json(self, data):
        self.sent.append(data)
        return None


async def test_consume_turn_message_flow(monkeypatch):
    ws = FakeWS()
    repo = MagicMock()
    repo.save_message = MagicMock(side_effect=lambda sid, role, c, **kw: f"id_{role}")
    thinker = MagicMock()

    async def fake_think(sid, content, queue, **kwargs):
        await queue.put({"type": "message", "content": "你"})
        await queue.put({"type": "message", "content": "好"})
        await queue.put({"type": "thinking", "content": "思考中", "identity_name": "总指挥", "tier": "large"})
        await queue.put({"type": "mental", "content": "心理活动"})
        await queue.put({"type": "done"})

    thinker.think = fake_think
    monkeypatch.setattr("modules.thinking.frontend_channel.confirm_frontend_connection", lambda sid: True)
    await cg._consume_turn(ws, "s1", repo, thinker, "你好")
    types = [s["type"] for s in ws.sent]
    assert "ack" in types
    assert "message" in types
    assert "thinking" in types
    assert "mental" in types
    assert "done" in types


# ── _record_user_message（事件日志锚点）──────────────────────────────

def test_record_user_message_persists_event(monkeypatch):
    rec = MagicMock()
    monkeypatch.setattr("modules.database.session_events.get_session_event_repo", lambda: rec)
    cg._record_user_message("s1", "m1")
    assert rec.append.call_args.args[0] == "s1"
    kw = rec.append.call_args.kwargs
    # durable 类型 + 只存 id（正文以 chat_messages 为真源）
    assert kw["type"] == "user_message"
    assert kw["event"] == "user_message"
    assert kw["role"] == "user"
    assert kw["content"] == ""
    assert kw["data"] == {"message_id": "m1"}


def test_record_user_message_skips_missing_id(monkeypatch):
    rec = MagicMock()
    monkeypatch.setattr("modules.database.session_events.get_session_event_repo", lambda: rec)
    cg._record_user_message("s1", "")
    cg._record_user_message("s1", None)
    rec.append.assert_not_called()


def test_record_user_message_swallows_repo_error(monkeypatch):
    rec = MagicMock()
    rec.append.side_effect = RuntimeError("db down")
    monkeypatch.setattr("modules.database.session_events.get_session_event_repo", lambda: rec)
    # 事件日志不可用不能影响对话
    cg._record_user_message("s1", "m1")


async def test_consume_turn_records_user_message_after_ack(monkeypatch):
    ws = FakeWS()
    repo = MagicMock()
    repo.save_message = MagicMock(return_value="m1")
    thinker = MagicMock()

    async def fake_think(sid, content, queue, **kwargs):
        await queue.put({"type": "done"})

    thinker.think = fake_think
    monkeypatch.setattr("modules.thinking.frontend_channel.confirm_frontend_connection", lambda sid: True)
    seen = []
    monkeypatch.setattr(cg, "_record_user_message", lambda sid, mid: seen.append((sid, mid, ws.sent[-1]["event"])))
    await cg._consume_turn(ws, "s1", repo, thinker, "你好")
    # ack(received) 之后才记录 —— 回放时锚点必然排在工具事件之前
    assert seen == [("s1", "m1", "received")]


async def test_consume_turn_error_flow(monkeypatch):
    ws = FakeWS()
    repo = MagicMock()
    repo.save_message = MagicMock(return_value="m1")
    thinker = MagicMock()

    async def fake_think(sid, content, queue, **kwargs):
        await queue.put({"type": "error", "content": "模型出错"})

    thinker.think = fake_think
    monkeypatch.setattr("modules.thinking.frontend_channel.confirm_frontend_connection", lambda sid: True)
    await cg._consume_turn(ws, "s1", repo, thinker, "你好")
    assert any(s["type"] == "error" for s in ws.sent)


async def test_consume_turn_connection_lost(monkeypatch):
    ws = FakeWS()
    repo = MagicMock()
    repo.save_message = MagicMock(return_value="m1")
    thinker = MagicMock()
    monkeypatch.setattr("modules.thinking.frontend_channel.confirm_frontend_connection", lambda sid: False)
    await cg._consume_turn(ws, "s1", repo, thinker, "你好")
    assert any(s["event"] == "connection_lost" for s in ws.sent)


# ── _chatonly_sse ──────────────────────────────────────────────────────

async def test_chatonly_sse_flow(monkeypatch):
    repo = MagicMock()
    repo.save_message = MagicMock(return_value="m")
    monkeypatch.setattr(cg, "_get_chat_session_repo", lambda: repo)
    thinker = MagicMock()

    async def fake_think(sid, content, queue, **kwargs):
        await queue.put({"type": "message", "content": "答案"})
        await queue.put({"type": "done"})

    thinker.think = fake_think
    monkeypatch.setattr(cg, "_get_chat_thinker", lambda: thinker)
    events = [e async for e in cg._chatonly_sse("s1", "问题")]
    assert any(e["event"] == "assistant_message" for e in events)
    assert any(e["event"] == "done" for e in events)


async def test_chatonly_sse_error(monkeypatch):
    repo = MagicMock()
    monkeypatch.setattr(cg, "_get_chat_session_repo", lambda: repo)
    thinker = MagicMock()

    async def fake_think(sid, content, queue, **kwargs):
        await queue.put({"type": "error", "content": "内部错误"})

    thinker.think = fake_think
    monkeypatch.setattr(cg, "_get_chat_thinker", lambda: thinker)
    events = [e async for e in cg._chatonly_sse("s1", "问题")]
    assert any(e["event"] == "error" for e in events)


# ── 路由（chatonly 分支）──────────────────────────────────────────────

def _set_chatonly(monkeypatch):
    monkeypatch.setattr(cg, "_resolve_mode", lambda: "chatonly")


async def test_route_create_session_chatonly(monkeypatch):
    _set_chatonly(monkeypatch)
    repo = MagicMock()
    repo.create_session = MagicMock()
    monkeypatch.setattr(cg, "_get_chat_session_repo", lambda: repo)
    monkeypatch.setattr(cg, "ensure_shared_schema", lambda: None)
    out = await cg.create_session()
    assert out["success"] is True
    assert out["data"]["session_id"].startswith("ses_")


async def test_route_create_session_agent(monkeypatch):
    monkeypatch.setattr(cg, "_resolve_mode", lambda: "agent")
    api_stream = MagicMock()
    api_stream.create_session = AsyncMock(return_value={"success": True, "data": {"session_id": "x"}})
    monkeypatch.setattr("modules.thinking.api_stream", api_stream)
    out = await cg.create_session()
    assert out["data"]["session_id"] == "x"


async def test_route_get_context_chatonly(monkeypatch):
    _set_chatonly(monkeypatch)
    # get_context 走公共层 load_dialog_from_db，需 mock 模块级 get_session_repo
    repo = MagicMock()
    repo.get_messages = MagicMock(return_value=[{"role": "user", "content": "hi"}])
    monkeypatch.setattr("modules.database.session_repo.get_session_repo", lambda: repo)
    out = await cg.get_context("s1")
    assert out["data"]["count"] == 1


async def test_route_close_session_not_protected(monkeypatch):
    """pet_main 不再是保留会话，走正常关闭"""
    _set_chatonly(monkeypatch)
    repo = MagicMock()
    monkeypatch.setattr(cg, "_get_chat_session_repo", lambda: repo)
    out = await cg.close_session("pet_main")
    assert out["success"] is True


async def test_route_close_session_chatonly(monkeypatch):
    _set_chatonly(monkeypatch)
    repo = MagicMock()
    monkeypatch.setattr(cg, "_get_chat_session_repo", lambda: repo)
    out = await cg.close_session("s1")
    assert out["success"] is True


async def test_route_batch_delete(monkeypatch):
    repo = MagicMock()
    repo.delete_session = MagicMock()
    monkeypatch.setattr(cg, "_get_chat_session_repo", lambda: repo)
    out = await cg.batch_delete_sessions({"session_ids": ["a", "pet_main", "b"]})
    assert out["data"]["deleted"] == ["a", "pet_main", "b"]
    resp = await cg.batch_delete_sessions({})
    assert resp.status_code == 422


async def test_route_clear_session_messages(monkeypatch):
    repo = MagicMock()
    repo.clear_messages = MagicMock()
    monkeypatch.setattr(cg, "_get_chat_session_repo", lambda: repo)
    out = await cg.clear_session_messages("s1")
    assert out["success"] is True


async def test_route_get_tasks_set_tasks(monkeypatch):
    repo = MagicMock()
    repo.get_scheduled_tasks = MagicMock(return_value={"tasks": []})
    repo.set_scheduled_tasks = MagicMock()
    monkeypatch.setattr(cg, "_get_chat_session_repo", lambda: repo)
    out = await cg.get_tasks("s1")
    assert out["success"] is True
    out2 = await cg.set_tasks("s1", {"tasks": {"tasks": [{"id": "t"}]}})
    assert out2["success"] is True
    resp = await cg.set_tasks("s1", {"tasks": "bad"})
    assert resp.status_code == 422




async def test_route_update_title_delete_update_message(monkeypatch):
    _set_chatonly(monkeypatch)
    repo = MagicMock()
    monkeypatch.setattr(cg, "_get_chat_session_repo", lambda: repo)
    out = await cg.update_session_title("s1", {"title": "标题"})
    assert out["success"] is True
    out2 = await cg.delete_message("s1", "m1")
    assert out2["success"] is True
    out3 = await cg.update_message("s1", "m1", {"content": "新"})
    assert out3["success"] is True


async def test_route_get_status_and_sessions(monkeypatch):
    _set_chatonly(monkeypatch)
    repo = MagicMock()
    repo.delete_empty_sessions = MagicMock()
    repo.get_all_sessions = MagicMock(return_value=[{"session_id": "s1"}])
    monkeypatch.setattr(cg, "_get_chat_session_repo", lambda: repo)
    out = await cg.get_status()
    assert out["data"]["running"] is True
    out2 = await cg.get_sessions()
    assert len(out2["data"]) == 1


async def test_route_stop_thinking(monkeypatch):
    _set_chatonly(monkeypatch)
    task = asyncio.create_task(asyncio.sleep(10))
    cg._CHATONLY_TASKS["s1"] = task
    out = await cg.stop_thinking(session_id="s1")
    assert out["success"] is True
    cg._CHATONLY_TASKS.clear()


async def test_route_sse_requires_question(monkeypatch):
    _set_chatonly(monkeypatch)
    from infra.errors import AppError
    with pytest.raises(AppError):
        await cg.sse_session_get("s1", "")


async def test_route_get_session_messages(monkeypatch):
    _set_chatonly(monkeypatch)
    repo = MagicMock()
    repo.get_messages = MagicMock(return_value=[{"id": "m1"}])
    monkeypatch.setattr(cg, "_get_chat_session_repo", lambda: repo)
    out = await cg.get_session_messages("s1")
    assert out["data"] == [{"id": "m1"}]


async def test_route_get_session_graph(monkeypatch):
    store = MagicMock()
    store.get_graph = MagicMock(return_value={"nodes": [], "edges": []})
    store.restore = MagicMock()
    monkeypatch.setattr("modules.thinking.session_graph.get_session_graph_store", lambda: store)
    repo = MagicMock()
    repo.get_session_metadata = MagicMock(return_value={"session_graph": {"nodes": [1]}})
    monkeypatch.setattr(cg, "_get_chat_session_repo", lambda: repo)
    out = await cg.get_session_graph("s1")
    assert out["success"] is True
