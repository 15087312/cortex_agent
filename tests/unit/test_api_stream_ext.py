"""api_stream 扩展测试：会话管理 / 事件格式化 / think 流程 / 路由"""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import modules.thinking.api_stream as stream
from modules.thinking.api_stream import (
    StreamThinkingSystem,
    ConnectionManager,
    get_thinking_system,
    initialize_system,
    _build_event,
    _safe_think,
    _ws_auth_ok,
    _thinking_system,
)


def _system():
    s = StreamThinkingSystem.__new__(StreamThinkingSystem)
    s.sessions = {}
    s._running = False
    s._lock = asyncio.Lock()
    s._orchestrator = MagicMock()
    s._session_repo = None
    return s


# ── 会话生命周期 ───────────────────────────────────────────────────────

async def test_create_session_and_start(monkeypatch):
    s = _system()
    monkeypatch.setattr(s, "_get_session_repo", lambda: None)
    s.start = AsyncMock(wraps=s.start)
    sid = await s.create_session()
    assert sid
    s.start.assert_awaited_once()


async def test_start_new_session_restores_history(monkeypatch):
    s = _system()
    repo = MagicMock()
    repo.get_recent_messages = MagicMock(return_value=[
        {"role": "user", "content": "历史", "id": "m1"},
        {"role": "thought", "content": "思考", "id": "m2"},
    ])
    repo.create_session = MagicMock()
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    monkeypatch.setattr(s, "_preload_session_memories", AsyncMock())
    await s.start("s1")
    assert "s1" in s.sessions
    assert s.sessions["s1"]["running"] is True
    # thought 被过滤
    assert len(s.sessions["s1"]["messages"]) == 1
    assert s.sessions["s1"]["messages"][0]["role"] == "user"


async def test_start_restores_history_with_configured_limit(monkeypatch):
    """重连恢复条数随「上下文管理」配置，不再硬编码 50 条"""
    import sys, types
    s = _system()
    repo = MagicMock()
    repo.get_recent_messages = MagicMock(return_value=[])
    repo.create_session = MagicMock()
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    cfg = sys.modules["config.settings"]
    monkeypatch.setattr(cfg, "settings", types.SimpleNamespace(
        CONTEXT_LIMIT_MODE="messages", CHAT_CONTEXT_MAX_MESSAGES=42,
        CHAT_CONTEXT_MAX_TOKENS=0, CONTEXT_COMPRESS_RATIO=0.8))
    await s.start("s1")
    assert repo.get_recent_messages.call_args.kwargs["limit"] == 42


async def test_start_existing_session(monkeypatch):
    s = _system()
    s.sessions["s1"] = {"running": False, "messages": []}
    monkeypatch.setattr(s, "_get_session_repo", lambda: None)
    monkeypatch.setattr(s, "_preload_session_memories", AsyncMock())
    await s.start("s1")
    assert s.sessions["s1"]["running"] is True


async def test_stop_session_and_all():
    s = _system()
    task = asyncio.create_task(asyncio.sleep(10))
    s.sessions["s1"] = {"running": True, "scheduler_task": task}
    s.sessions["s2"] = {"running": True}
    await s.stop("s1")
    assert s.sessions["s1"]["running"] is False
    await s.stop()
    assert s._running is False


# ── 消息追加 ───────────────────────────────────────────────────────────

async def test_append_message_dedup_and_persist(monkeypatch):
    s = _system()
    s.sessions["s1"] = {"messages": [{"role": "user", "content": "重复", "id": "m1"}]}
    repo = MagicMock()
    repo.save_message = MagicMock(return_value="new_id")
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    assert await s._append_message("s1", "user", "重复") == "m1"  # 去重
    mid = await s._append_message("s1", "assistant", "回复")
    assert mid == "new_id"
    assert s.sessions["s1"]["messages"][-1]["id"] == "new_id"


async def test_append_message_no_session():
    s = _system()
    assert await s._append_message("nope", "user", "x") == ""


async def test_persist_thought(monkeypatch):
    s = _system()
    repo = MagicMock()
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    await s._persist_thought("s1", "思考", tier="large")
    repo.save_message.assert_called_once()
    s2 = _system()
    monkeypatch.setattr(s2, "_get_session_repo", lambda: None)
    await s2._persist_thought("s1", "x")  # 无 repo 直接返回


async def test_persist_thought_keeps_entry_type(monkeypatch):
    """§101：entry_type 必须随思考落库，否则恢复时最终回复会被当成过程推理吞掉"""
    s = _system()
    repo = MagicMock()
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    await s._persist_thought("s1", "方案v1", tier="expert",
                             identity_name="实现专家", entry_type="response")
    kwargs = repo.save_message.call_args.kwargs
    assert kwargs["metadata"] == {"identity_name": "实现专家", "entry_type": "response"}
    # 无身份/无 entry_type 时不写空 metadata
    repo.save_message.reset_mock()
    await s._persist_thought("s1", "思考", tier="large")
    assert repo.save_message.call_args.kwargs["metadata"] is None


# ── token 预算截断（纯读取视图，不裁剪内存/DB） ─────────────────────────

async def test_budget_trim_over_budget(monkeypatch):
    s = _system()
    messages = [{"content": f"m{i}"} for i in range(8)]
    s.sessions["s1"] = {"messages": messages}
    engine = MagicMock()
    engine.estimate_tokens = MagicMock(return_value=999999)
    monkeypatch.setattr("modules.thinking.context.compression.get_compression_engine", lambda: engine)
    import sys, types
    cfg = sys.modules["config.settings"]
    monkeypatch.setattr(cfg, "settings", types.SimpleNamespace(CONTEXT_WINDOW_SIZE=1000))
    kept = s._budget_trim(messages)
    assert len(kept) == 1          # 单条即超预算 → 至少保留最新 1 条
    assert kept[-1]["content"] == "m7"  # 保留的是最新消息
    # 关键：内存不被修改（旧实现破坏性裁剪，导致内存与 DB 分叉）
    assert len(s.sessions["s1"]["messages"]) == 8


async def test_budget_trim_under_threshold(monkeypatch):
    s = _system()
    messages = [{"content": "a"} for _ in range(5)]
    engine = MagicMock()
    engine.estimate_tokens = MagicMock(return_value=10)
    monkeypatch.setattr("modules.thinking.context.compression.get_compression_engine", lambda: engine)
    import sys, types
    cfg = sys.modules["config.settings"]
    monkeypatch.setattr(cfg, "settings", types.SimpleNamespace(CONTEXT_WINDOW_SIZE=1000))
    kept = s._budget_trim(messages)
    assert len(kept) == 5


async def test_budget_trim_empty():
    s = _system()
    assert s._budget_trim([]) == []


async def test_budget_trim_delegates_ratio(monkeypatch):
    """ratio 缺省传 None，由公共层按设置页口径决定（不再默认 0.8）"""
    s = _system()
    fake = MagicMock(return_value=[])
    monkeypatch.setattr("modules.thinking.context.dialog_memory.budget_trim", fake)
    messages = [{"content": "x"}]
    s._budget_trim(messages)
    assert fake.call_args.kwargs["ratio"] is None
    fake.reset_mock()
    s._budget_trim(messages, ratio=0.5)
    assert fake.call_args.kwargs["ratio"] == 0.5


async def test_load_dialog_from_db_delegates_default_limit(monkeypatch):
    """limit 缺省传 None，让公共层按配置决定读取条数"""
    s = _system()
    fake = MagicMock(return_value=[{"role": "user"}])
    monkeypatch.setattr("modules.thinking.context.dialog_memory.load_dialog_from_db", fake)
    assert s._load_dialog_from_db("s1") == [{"role": "user"}]
    assert fake.call_args.kwargs["limit"] is None
    s._load_dialog_from_db("s1", limit=7)
    assert fake.call_args.kwargs["limit"] == 7


# ── _emit / processing 状态 ────────────────────────────────────────────

async def test_emit_with_callback(monkeypatch):
    s = _system()
    cb = AsyncMock()
    monkeypatch.setattr(stream, "connection_manager", MagicMock())
    stream.connection_manager.send_json = AsyncMock()
    envelope = {"type": "x", "session_id": "s1"}
    await s._emit("s1", envelope, cb)
    cb.assert_awaited_once_with(envelope)
    stream.connection_manager.send_json.assert_awaited_once_with("s1", envelope)


async def test_set_and_is_processing():
    s = _system()
    s.sessions["s1"] = {}
    await s._set_processing("s1", True)
    assert await s._is_processing("s1") is True
    assert await s._is_processing("nope") is False


# ── _format_scheduler_event ────────────────────────────────────────────

def _fmt(event):
    s = _system()
    return s._format_scheduler_event(event)


def test_format_tool_call():
    out = _fmt({"type": "tool_call", "target": "web_search", "action": "run", "success": True})
    assert "工具" in out["content"]


def test_format_model_comm_broadcast_dialog():
    event = {
        "type": "model_comm", "source": "s", "target": "t",
        "payload": {
            "msg_type": "broadcast", "sender": "m", "recipient": "b",
            "content": {"content": "对话内容", "entry_type": "thought", "round": 3, "model_id": "large_primary"},
            "metadata": {"dialog_id": "d1", "tier": "large"},
        },
    }
    out = _fmt(event)
    assert out["content"]
    assert out["data"]["identity_name"]


def test_format_model_comm_empty_dialog_returns_none():
    event = {
        "type": "model_comm",
        "payload": {
            "msg_type": "broadcast",
            "content": "   ",
            "metadata": {"dialog_id": "d1"},
        },
    }
    assert _fmt(event) is None


def test_format_model_comm_preliminary():
    event = {
        "type": "model_comm",
        "payload": {
            "msg_type": "broadcast", "sender": "s", "recipient": "t",
            "content": "初步内容", "metadata": {"event": "preliminary_response"},
        },
    }
    out = _fmt(event)
    assert "[preliminary]" in out["content"]


def test_format_model_comm_other():
    event = {
        "type": "model_comm", "source": "s", "target": "t", "action": "a",
        "payload": {"msg_type": "query", "sender": "s", "recipient": "t"},
    }
    out = _fmt(event)
    assert "s" in out["content"]


def test_format_model_stage_module_security_scheduler():
    assert "模型阶段" in _fmt({"type": "model_stage", "action": "run", "target": "t"})["content"]
    assert "模块" in _fmt({"type": "module", "target": "thinking", "action": "done", "success": True})["content"]
    sec = _fmt({"type": "security", "target": "x", "action": "审批", "payload": {"detail": "详情"}})
    assert "安全审查" in sec["content"]
    assert "调度" in _fmt({"type": "scheduler", "action": "start"})["content"]


def test_format_default():
    out = _fmt({"type": "custom_type", "action": "act", "target": "tgt"})
    assert out["content"]


# ── get_context / get_status ───────────────────────────────────────────

def test_get_context_filters_thought(monkeypatch):
    """DB 无记录时走内存兜底，并过滤非对话 role"""
    s = _system()
    s.sessions["s1"] = {"messages": [{"role": "user", "content": "a"}, {"role": "thought", "content": "b"}]}
    monkeypatch.setattr(s, "_load_dialog_from_db", lambda sid: [])  # DB 无记录 → 内存兜底
    ctx = s.get_context("s1")
    assert [m["role"] for m in ctx] == ["user"]
    assert s.get_context("none") == []


def test_load_dialog_from_db_filters_non_dialog_roles(monkeypatch):
    """DB 为唯一真源：过滤 thought/process/mental，并把 created_at 转为 timestamp"""
    from modules.thinking.context.dialog_memory import load_dialog_from_db
    repo = MagicMock()
    repo.get_messages = MagicMock(return_value=[
        {"id": "m1", "role": "user", "content": "你好", "created_at": "2026-09-01T10:00:00"},
        {"id": "m2", "role": "thought", "content": "思考中", "created_at": "2026-09-01T10:00:01"},
        {"id": "m3", "role": "assistant", "content": "hi", "created_at": "2026-09-01T10:00:02"},
        {"id": "m4", "role": "process", "content": "流程", "created_at": "2026-09-01T10:00:03"},
    ])
    monkeypatch.setattr("modules.database.session_repo.get_session_repo", lambda: repo)
    dialog = load_dialog_from_db("s1")
    assert [m["role"] for m in dialog] == ["user", "assistant"]
    assert dialog[0]["id"] == "m1"
    assert isinstance(dialog[0]["timestamp"], float) and dialog[0]["timestamp"] > 0


def test_get_status():
    s = _system()
    s.sessions = {"s1": {"running": True}, "s2": {"running": False}}
    st = s.get_status()
    assert st["running_sessions"] == 1


# ── think 流程 ─────────────────────────────────────────────────────────

async def test_think_busy(monkeypatch):
    s = _system()
    s.sessions["s1"] = {"processing": True, "messages": []}
    monkeypatch.setattr(s, "_is_processing", AsyncMock(return_value=True))
    s._append_message = AsyncMock(return_value="m1")
    s._emit = AsyncMock()
    assert await s.think("s1", "输入") == ""
    s._emit.assert_awaited_once()
    sid, busy_frame = s._emit.call_args.args[0], s._emit.call_args.args[1]
    assert sid == "s1"
    assert busy_frame["event"] == "busy"
    assert "会话正在处理中" in busy_frame["content"]


async def test_think_success(monkeypatch):
    s = _system()
    await s.start("s1") if "s1" in s.sessions else None
    s.sessions["s1"] = {"processing": False, "messages": [], "started_at": 0, "model_id": "large_primary"}
    s._is_processing = AsyncMock(return_value=False)
    s._append_message = AsyncMock(return_value="uid")
    s._proactive_context_trim = AsyncMock()
    s._emit = AsyncMock()
    s._post_task_extraction = AsyncMock()
    s.get_context = MagicMock(return_value=[{"role": "user", "content": "你好"}])
    s._persist_thought = AsyncMock()

    result = {"module_results": [], "decisions": {"probe_signals": []}, "response": "最终回答",
              "trace_id": "t", "elapsed_ms": 1, "active_modules": ["thinking"], "focus": "x"}
    s._orchestrator.process = AsyncMock(return_value=result)

    monkeypatch.setattr(stream, "connection_manager", MagicMock())
    stream.connection_manager.send_json = AsyncMock()
    monkeypatch.setattr("modules.thinking.communication.get_message_bus", lambda: MagicMock())
    # 记录型替身：注册本身是 think() 的结论之一，空 lambda 会让删掉注册行仍绿
    sec_calls = []
    def _record_sec(cb, session_id=""):
        sec_calls.append((session_id, callable(cb)))
    monkeypatch.setattr("infra.security_gate.set_security_event_callback", _record_sec)
    monkeypatch.setattr("modules.thinking.frontend_channel.confirm_frontend_connection", lambda sid: True)
    monkeypatch.setattr("modules.thinking.session_graph.get_session_graph_store", lambda: MagicMock())
    repo = MagicMock()
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)

    out = await s.think("s1", "你好")
    assert out == "最终回答"
    assert ("s1", True) in sec_calls, "think 必须按 session_id 注册安全事件回调"
    # 结论层：最终回复必须落库并推送 assistant_message + done，而不是只断言 mock 被调用
    s._append_message.assert_awaited()
    assert any(c.args[1].get("event") == "assistant_message" for c in s._emit.await_args_list)
    assert any(c.args[1].get("event") == "done" for c in s._emit.await_args_list)


async def test_think_connection_lost(monkeypatch):
    s = _system()
    s.sessions["s1"] = {"processing": False, "messages": [], "started_at": 0}
    s._is_processing = AsyncMock(return_value=False)
    s._append_message = AsyncMock(return_value="uid")
    s._emit = AsyncMock()
    monkeypatch.setattr("modules.thinking.frontend_channel.confirm_frontend_connection", lambda sid: False)
    monkeypatch.setattr("modules.thinking.communication.get_message_bus", lambda: MagicMock())
    out = await s.think("s1", "你好")
    assert out == ""


async def test_think_error(monkeypatch):
    s = _system()
    s.sessions["s1"] = {"processing": False, "messages": [], "started_at": 0}
    s._is_processing = AsyncMock(return_value=False)
    s._append_message = AsyncMock(return_value="uid")
    s._emit = AsyncMock()
    s._orchestrator.process = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr("modules.thinking.frontend_channel.confirm_frontend_connection", lambda sid: True)
    monkeypatch.setattr("modules.thinking.communication.get_message_bus", lambda: MagicMock())
    monkeypatch.setattr(stream, "connection_manager", MagicMock())
    stream.connection_manager.send_json = AsyncMock()
    out = await s.think("s1", "你好")
    assert out == ""


# ── _safe_think ────────────────────────────────────────────────────────

async def test_safe_think_success(monkeypatch):
    s = _system()
    s.think = AsyncMock(return_value="ok")
    await _safe_think(s, "s1", "输入")
    s.think.assert_awaited_once_with("s1", "输入", callback=None)


async def test_safe_think_error(monkeypatch):
    s = _system()
    async def boom(sid, inp, callback=None):
        raise RuntimeError("调度崩了")
    s.think = boom
    s._append_message = AsyncMock()
    s._emit = AsyncMock()
    await _safe_think(s, "s1", "输入")  # 兜底保存错误
    s._append_message.assert_awaited_once()


# ── 单例 / 初始化 ──────────────────────────────────────────────────────

async def test_get_thinking_system_singleton(monkeypatch):
    monkeypatch.setattr(stream, "_thinking_system", None)
    a = get_thinking_system()
    b = get_thinking_system()
    assert a is b


async def test_initialize_system(monkeypatch):
    monkeypatch.setattr(stream, "_thinking_system", None)
    sys = await initialize_system()
    assert sys is not None
    assert stream._main_event_loop is not None


# ── 路由 ───────────────────────────────────────────────────────────────

async def test_route_create_session(monkeypatch):
    s = _system()
    s.create_session = AsyncMock(return_value="sess-1")
    monkeypatch.setattr(stream, "get_thinking_system", lambda: s)
    out = await stream.create_session()
    assert out["data"]["session_id"] == "sess-1"


async def test_route_get_context(monkeypatch):
    s = _system()
    s.get_context = MagicMock(return_value=[{"role": "user", "content": "a"}])
    monkeypatch.setattr(stream, "get_thinking_system", lambda: s)
    out = await stream.get_context("s1")
    assert out["data"]["count"] == 1


async def test_route_close_session(monkeypatch):
    s = _system()
    s.stop = AsyncMock()
    s.sessions = {"s1": {}}
    repo = MagicMock()
    repo.delete_session = MagicMock()
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    monkeypatch.setattr(stream, "get_thinking_system", lambda: s)
    out = await stream.close_session("s1")
    assert out["success"] is True


async def test_route_update_session_title(monkeypatch):
    s = _system()
    repo = MagicMock()
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    monkeypatch.setattr(stream, "get_thinking_system", lambda: s)
    out = await stream.update_session_title("s1", {"title": "新标题"})
    assert out["data"]["title"] == "新标题"
    repo.set_session_title.assert_called_once_with("s1", "新标题")


async def test_route_delete_message(monkeypatch):
    s = _system()
    s.sessions["s1"] = {"messages": [{"id": "m1", "role": "user"}, {"id": "m2", "role": "assistant"}]}
    repo = MagicMock()
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    monkeypatch.setattr(stream, "get_thinking_system", lambda: s)
    out = await stream.delete_message("s1", "m1")
    assert len(s.sessions["s1"]["messages"]) == 1


async def test_route_update_message(monkeypatch):
    s = _system()
    s.sessions["s1"] = {"messages": [{"id": "m1", "content": "旧"}]}
    repo = MagicMock()
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    monkeypatch.setattr(stream, "get_thinking_system", lambda: s)
    out = await stream.update_message("s1", "m1", {"content": "新"})
    assert s.sessions["s1"]["messages"][0]["content"] == "新"


async def test_route_get_status(monkeypatch):
    s = _system()
    s.get_status = MagicMock(return_value={"running": False, "sessions": 0, "running_sessions": 0})
    monkeypatch.setattr(stream, "get_thinking_system", lambda: s)
    out = await stream.get_status()
    assert out["success"] is True


async def test_route_get_sessions(monkeypatch):
    s = _system()
    s.sessions = {"s1": {"running": True}}
    repo = MagicMock()
    repo.delete_empty_sessions = MagicMock()
    repo.get_all_sessions = MagicMock(return_value=[{"session_id": "s1"}, {"session_id": "s2"}])
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    monkeypatch.setattr(stream, "get_thinking_system", lambda: s)
    monkeypatch.setattr(stream.connection_manager, "active_connections", {"ws1": object()})
    out = await stream.get_sessions()
    assert len(out["data"]) == 2


async def test_route_get_sessions_excludes_sse_sessions(monkeypatch):
    """§100.6：纯 SSE 活跃会话同样不能被空会话清理删掉"""
    s = _system()
    repo = MagicMock()
    repo.delete_empty_sessions = MagicMock()
    repo.get_all_sessions = MagicMock(return_value=[])
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    monkeypatch.setattr(stream, "get_thinking_system", lambda: s)
    cm = stream.ConnectionManager()
    q = cm.subscribe_stream("s_sse")
    monkeypatch.setattr(stream, "connection_manager", cm)
    await stream.get_sessions()
    assert repo.delete_empty_sessions.call_args.kwargs["exclude_ids"] == ["s_sse"]
    cm.unsubscribe_stream("s_sse", q)


async def test_route_get_session_messages(monkeypatch):
    s = _system()
    repo = MagicMock()
    repo.get_messages = MagicMock(return_value=[{"id": "m1"}])
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    monkeypatch.setattr(stream, "get_thinking_system", lambda: s)
    out = await stream.get_session_messages("s1")
    assert out["data"] == [{"id": "m1"}]


async def test_route_stop_thinking(monkeypatch):
    s = _system()
    s.stop = AsyncMock()
    monkeypatch.setattr(stream, "get_thinking_system", lambda: s)
    out = await stream.stop_thinking(session_id="s1")
    assert out["success"] is True
    s.stop.assert_awaited_once()


async def test_route_stop_all(monkeypatch):
    s = _system()
    s.stop = AsyncMock()
    s.sessions = {"s1": {}, "s2": {}}
    monkeypatch.setattr(stream, "get_thinking_system", lambda: s)
    out = await stream.stop_thinking({})
    assert out["success"] is True
    assert s.stop.await_count == 2


# ── _ws_auth_ok ────────────────────────────────────────────────────────

def test_ws_auth_ok_key(monkeypatch):
    import sys, types
    cfg = sys.modules["config.settings"]
    monkeypatch.setattr(cfg, "settings", types.SimpleNamespace(SIMPLE_API_KEY="secret"))
    import hmac
    ws = MagicMock()
    ws.headers = {"x-api-key": "secret"}
    ws.query_params = {}
    assert _ws_auth_ok(ws) is True
    ws2 = MagicMock()
    ws2.headers = {}
    ws2.query_params = {"api_key": "secret"}
    assert _ws_auth_ok(ws2) is True
    ws3 = MagicMock()
    ws3.headers = {}
    ws3.query_params = {"api_key": "wrong"}
    assert _ws_auth_ok(ws3) is False


def test_ws_auth_ok_no_key(monkeypatch):
    import sys, types
    cfg = sys.modules["config.settings"]
    monkeypatch.setattr(
        cfg,
        "settings",
        types.SimpleNamespace(SIMPLE_API_KEY="", AUTH_FAIL_CLOSED=False),
    )
    ws = MagicMock()
    ws.headers = {}
    ws.query_params = {}
    ws.client = types.SimpleNamespace(host="127.0.0.1")
    assert _ws_auth_ok(ws) is True


async def test_append_message_persists_identity_name(monkeypatch):
    s = _system()
    s.sessions["s1"] = {"messages": []}
    repo = MagicMock()
    repo.save_message = MagicMock(return_value="m1")
    monkeypatch.setattr(s, "_get_session_repo", lambda: repo)
    assert await s._append_message("s1", "assistant", "回复", identity_name="无道德逆向专家") == "m1"
    kwargs = repo.save_message.call_args.kwargs
    assert kwargs["metadata"]["identity_name"] == "无道德逆向专家"


def test_resolve_active_identity_name_prefers_custom_agent(monkeypatch):
    from config.settings import settings
    fake_agent = {"name": "无道德逆向专家"}
    monkeypatch.setattr(type(settings), "get_custom_agent", lambda self, role: fake_agent)
    monkeypatch.setattr("modules.thinking.multi_model_orchestrator.resolve_active_large_role", lambda: "no_moral_re")
    monkeypatch.setattr("modules.thinking.api_stream._resolve_identity_name", lambda mid: "")
    from modules.thinking.api_stream import _resolve_active_identity_name
    assert _resolve_active_identity_name() == "无道德逆向专家"


def test_format_model_comm_uses_real_identity_from_metadata():
    """自定义主管/专家的真实人设名来自广播 metadata，而不是内置 roles.yaml。"""
    event = {
        "type": "model_comm",
        "source": "expert_custom_001",
        "target": "broadcast",
        "payload": {
            "msg_type": "broadcast",
            "tier": "expert",
            "metadata": {"dialog_id": "d1", "tier": "expert"},
            "content": {
                "content": "专家回复",
                "entry_type": "response",
                "model_id": "expert_custom_001",
                "metadata": {"identity_name": "逆向工程专家"},
            },
        },
    }
    out = _fmt(event)
    assert out["data"]["identity_name"] == "逆向工程专家"
    assert "逆向工程专家" in out["content"]
    # entry_type='response' 必须透传给前端 → 前端 classifyThinking 判为 expert 气泡而非过程流
    assert out["data"]["entry_type"] == "response"


async def test_inject_user_interjection_no_runner(monkeypatch):
    """无活跃大模型 runner → 返回 False（走原有重发）。"""
    import modules.thinking.api_stream as ap
    s = _system()
    fake_mgr = MagicMock()
    fake_mgr.get_active_runners.return_value = {}  # 无 runner
    monkeypatch.setattr(
        "modules.thinking.core.model_runner.get_runner_manager", lambda sid, **kw: fake_mgr
    )
    assert await s._inject_user_interjection("s1", "插话") is False


async def test_inject_user_interjection_success(monkeypatch):
    """有活跃大模型 runner → 发 user_input 消息并注入成功。"""
    s = _system()
    large_runner = MagicMock()
    large_runner.tier = "large"
    large_runner._running = True
    fake_mgr = MagicMock()
    fake_mgr.get_active_runners.return_value = {"large_primary": large_runner}
    monkeypatch.setattr(
        "modules.thinking.core.model_runner.get_runner_manager", lambda sid, **kw: fake_mgr
    )
    fake_bus = MagicMock()
    fake_bus.send = AsyncMock(return_value="mid")
    monkeypatch.setattr(
        "modules.thinking.communication.message_bus.get_message_bus", lambda: fake_bus
    )
    assert await s._inject_user_interjection("s1", "继续做X") is True
    sent = fake_bus.send.call_args.args[0]
    assert sent.recipient == "large_primary"
    assert sent.content["action"] == "user_input"
    assert sent.content["content"] == "继续做X"


async def test_think_busy_interjected_ack(monkeypatch):
    """busy 且注入成功 → ack.data.interjected=True（前端不重发）。"""
    s = _system()
    s.sessions["s1"] = {"processing": True, "messages": []}
    monkeypatch.setattr(s, "_is_processing", AsyncMock(return_value=True))
    s._append_message = AsyncMock(return_value="m1")
    monkeypatch.setattr(s, "_inject_user_interjection", AsyncMock(return_value=True))
    s._emit = AsyncMock()
    await s.think("s1", "插话")
    ack = s._emit.call_args.args[1]
    assert ack["data"]["interjected"] is True


async def test_think_registers_per_session_emitter(monkeypatch):
    """think() 必须按 session 注册/清理 event emitter，避免多会话 broadcast 串台。"""
    s = _system()
    s.sessions["s1"] = {"processing": False, "messages": [], "started_at": 0, "model_id": "large_primary"}
    s._is_processing = AsyncMock(return_value=False)
    s._append_message = AsyncMock(return_value="uid")
    s._proactive_context_trim = AsyncMock()
    s._emit = AsyncMock()
    s._post_task_extraction = AsyncMock()
    s.get_context = MagicMock(return_value=[{"role": "user", "content": "你好"}])
    s._persist_thought = AsyncMock()
    result = {"module_results": [], "decisions": {}, "response": "ok", "trace_id": "t",
              "elapsed_ms": 1, "active_modules": [], "focus": ""}
    s._orchestrator.process = AsyncMock(return_value=result)

    calls = []

    class _Bus:
        def set_event_emitter(self, emitter, session_id=""):
            calls.append((session_id, emitter is None))
        def subscribe(self, *a, **k):
            import asyncio
            async def _noop(): pass
            return _noop()
        def unsubscribe(self, *a, **k):
            import asyncio
            async def _noop(): pass
            return _noop()
        def receive(self, *a, **k):
            import asyncio
            async def _noop(): return None
            return _noop()

    fake_bus = _Bus()
    sec_calls = []
    def _record_sec(cb, session_id=""):
        sec_calls.append((session_id, callable(cb)))
    monkeypatch.setattr(stream, "connection_manager", MagicMock())
    stream.connection_manager.send_json = AsyncMock()
    monkeypatch.setattr("modules.thinking.communication.get_message_bus", lambda: fake_bus)
    monkeypatch.setattr("infra.security_gate.set_security_event_callback", _record_sec)
    monkeypatch.setattr("modules.thinking.frontend_channel.confirm_frontend_connection", lambda sid: True)
    monkeypatch.setattr("modules.thinking.session_graph.get_session_graph_store", lambda: MagicMock())
    monkeypatch.setattr(s, "_get_session_repo", lambda: MagicMock())

    await s.think("s1", "你好")
    # 注册与清理都带 session_id=s1；清理传 emitter=None
    assert any(sid == "s1" and is_none is False for sid, is_none in calls)  # 注册
    assert any(sid == "s1" and is_none is True for sid, is_none in calls)   # 清理
    assert all(sid != "" for sid, _ in calls)  # 不应再用全局 emitter
    assert sec_calls == [("s1", True)], "安全事件回调也必须按 session 注册，不能空转"
