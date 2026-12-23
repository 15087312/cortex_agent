"""上下文预览 / 容量投影 — 零 mock 的真实 SQLite 端到端测试。

不用 monkeypatch 任何业务函数：建真表、写真消息、走真 FastAPI 端点，
并通过“改数据库 → 预览跟着变”与“真实调用 API 录制 → 对比 last_request”验证一致性。
"""
import asyncio
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import modules.database.connection as conn
import modules.database.session_projections as sp
import modules.database.session_repo as sr
from modules.thinking import chat_gateway, projections


@pytest.fixture
def real_env(tmp_path, monkeypatch):
    db_path = tmp_path / "real_context.db"
    monkeypatch.setattr(conn.config, "sqlite_path", str(db_path))
    monkeypatch.setattr(conn, "_db_manager", None)
    monkeypatch.setattr(conn, "_db_manager_lock", threading.RLock())
    dm = conn.get_db_manager()
    dm.initialize()
    monkeypatch.setattr(sr, "_session_repo", None)
    monkeypatch.setattr(sp, "_projection_repo", None)
    yield dm


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(chat_gateway.router)
    return TestClient(app)


def _save(session_id, role, content):
    return sr.get_session_repo().save_message(session_id, role, content)


def test_preview_reads_real_db_and_changes_with_it(real_env, client):
    sid = "real-preview-session"
    sr.get_session_repo().create_session(sid)
    _save(sid, "user", "这是第一条真实问题")
    _save(sid, "assistant", "这是第一条真实回答")
    _save(sid, "thought", "这条过程消息不该进模型上下文")

    r = client.get(f"/stream/sessions/{sid}/context-preview")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["history_total"] == 2  # thought 被过滤（真值来自 DB）
    assert data["history_included"] == 2
    contents = [m["content"] for m in data["messages"]]
    assert "这是第一条真实问题" in contents
    assert "这是第一条真实回答" in contents
    assert not any("这条过程消息" in c for c in contents)
    assert data["estimated_tokens"] > 0

    # 反向验证：再写一条真实消息，预览必须变化（不是缓存的假绿数据）
    _save(sid, "user", "这是后补的第二条问题")
    data2 = client.get(f"/stream/sessions/{sid}/context-preview").json()["data"]
    assert data2["history_total"] == 3
    assert "这是后补的第二条问题" in [m["content"] for m in data2["messages"]]
    assert data2["estimated_tokens"] > data["estimated_tokens"]


def test_turn_end_capacity_preserves_real_value(real_env, client):
    """回合末 runner 已销毁时，容量投影不能归零（真机曾全为 0）。"""
    sid = "real-capacity-session"
    projections.emit_projection(sid, "contextPressure", {"tokens": 4321, "window": 128000, "ratio": 0.0338})
    projections.emit_projection(sid, "runners", {
        "context_tokens": 4321, "context_window_size": 128000,
        "large_model": {"context_tokens": 4321, "context_window_size": 128000},
    })

    # 无任何 runner：模拟回合结束后 runner 被清理
    runners = projections.emit_runner_state(sid)
    assert runners["context_tokens"] == 4321
    pressure = next(p["value"] for p in projections.current_projections(sid)
                    if p["key"] == "contextPressure")
    assert pressure["tokens"] == 4321  # 核心：不归零
    assert pressure["window"] > 0
    assert pressure["ratio"] == round(4321 / pressure["window"], 4)

    # 显式传入本轮心跳值：即使此前没有投影也要保留 token（窗口取当前真实配置）
    sid2 = "real-capacity-fallback"
    projections.emit_runner_state(sid2, fallback_tokens=5678, fallback_window=65536)
    pressure2 = next(p["value"] for p in projections.current_projections(sid2)
                     if p["key"] == "contextPressure")
    assert pressure2["tokens"] == 5678
    assert pressure2["window"] > 0
    assert pressure2["ratio"] == round(5678 / pressure2["window"], 4)


def test_agent_react_capture_matches_exact_api_payload_and_persists(real_env, client):
    """Agent 模式 ReActInferenceNode 发送 API 前捕获的快照与真实入参逐条一致，且重启后可从 SQLite 恢复。"""
    from infra.model.base_model import ChatMessage, ChatResponse, ToolCall
    from modules.thinking.context import preview
    from modules.thinking.core.workflow_react import ReActInferenceNode
    from modules.thinking.core.workflow_streaming import NodeContext

    sid = "real-agent-api-parity"
    sr.get_session_repo().create_session(sid)
    preview.clear_context_snapshot(sid)

    captured_api_calls = []

    class _RecordingClient:
        max_tokens = 4096

        async def chat_stream(self, *, messages, tools=None, on_token=None, on_reasoning=None, **kwargs):
            captured_api_calls.append({"messages": list(messages), "tools": list(tools or [])})
            return ChatResponse(message=ChatMessage(role="assistant", content="已完成检查"))

    tools_payload = [{
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取文件",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目标文件的绝对路径"},
                    "start_line": {"type": "integer", "description": "起始行号"},
                    "end_line": {"type": "integer", "description": "结束行号"},
                },
                "required": ["path"],
            },
        },
    }]
    api_messages = [
        ChatMessage(role="system", content="你是真实总指挥系统提示词"),
        ChatMessage(role="system", content="【更早对话摘要】\n之前已完成架构排查", is_context_summary=True),
        ChatMessage(role="user", content="请检查配置文件"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="call_1", name="read_file", arguments='{"path":"/tmp/a.py"}')],
        ),
        ChatMessage(role="tool", content="line1: ok", tool_call_id="call_1"),
        ChatMessage(role="user", content="【当前任务】\n请给出最终结论\n【当前时间】2026-12-22 23:55"),
    ]

    node = ReActInferenceNode("inference", client=_RecordingClient(), runner_ref=None)
    ctx = NodeContext("inference", sid, asyncio.Queue(), lambda: 1)
    asyncio.run(node.execute(
        {
            "session_id": sid,
            "tier": "large",
            "model_id": "large_main",
            "system_prompt": api_messages[0].content,
            "messages": api_messages,
            "tools_with_control": tools_payload,
            "turn": 2,
        },
        ctx,
    ))

    assert len(captured_api_calls) == 1
    sent_msgs = captured_api_calls[0]["messages"]

    # 1. 立即查询接口：last_request 必须与真正传给 client.chat_stream 的 messages 逐条一致
    r = client.get(f"/stream/sessions/{sid}/context-preview")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["system_source"] == "captured"
    assert data["capture_mode"] == "agent"
    lr = data["last_request"]
    assert lr is not None
    assert lr["turn"] == 2
    assert lr["tool_names"] == ["read_file"]
    assert len(lr["messages"]) == len(sent_msgs)
    assert [m["role"] for m in lr["messages"]] == [m.role for m in sent_msgs]
    assert lr["messages"][0]["content"] == sent_msgs[0].content
    assert lr["messages"][1]["source"] == "summary"
    assert lr["messages"][3]["source"] == "tool_call"
    assert "read_file" in lr["messages"][3]["content"]
    assert lr["messages"][4]["source"] == "tool_result"
    assert lr["messages"][4]["tool_call_id"] == "call_1"
    assert lr["messages"][5]["source"] == "current_input"
    assert "【当前时间】2026-12-22 23:55" in lr["messages"][5]["content"]

    # 2. 工具 schema token 必须包含完整 parameters（远大于仅 description "读取文件"）
    from modules.thinking.context.controller import get_context_controller
    desc_only_tokens = get_context_controller().count_tokens("读取文件")
    assert lr["tools_tokens"] > desc_only_tokens * 3
    assert lr["total_tokens"] == lr["estimated_tokens"] + lr["tools_tokens"]

    # 3. 模拟后端重启（清空内存缓存）→ 仍能从 SQLite 恢复完整真实快照
    preview._snapshots.clear()
    data_after_restart = client.get(f"/stream/sessions/{sid}/context-preview").json()["data"]
    assert data_after_restart["system_source"] == "captured"
    assert data_after_restart["last_request"] is not None
    assert len(data_after_restart["last_request"]["messages"]) == len(sent_msgs)
    assert data_after_restart["last_request"]["messages"][0]["content"] == "你是真实总指挥系统提示词"

    # 4. 清理快照后内存与 SQLite 均清除
    preview.clear_context_snapshot(sid)
    data_cleared = client.get(f"/stream/sessions/{sid}/context-preview").json()["data"]
    assert data_cleared["system_source"] == "composer"
    assert data_cleared["last_request"] is None


def test_chatonly_capture_matches_exact_api_payload_and_respects_assistant_name(real_env, client):
    """chatonly 模式发送 API 前捕获真实 system_prompt 与 messages，且不误填 assistant.name。"""
    from infra.model.base_model import ChatMessage, ChatResponse
    from modules.thinking.chat_light.model_runner import ModelRunner as LightModelRunner
    from modules.thinking.context import preview

    sid = "real-chatonly-api-parity"
    sr.get_session_repo().create_session(sid)
    _save(sid, "user", "你好")
    sr.get_session_repo().save_message(sid, "assistant", "你好呀", metadata={"identity_name": "总指挥"})
    preview.clear_context_snapshot(sid)

    captured_calls = []

    class _LightRecordingClient:
        async def chat_stream(self, *, messages, on_token=None, **kwargs):
            captured_calls.append(list(messages))
            return ChatResponse(message=ChatMessage(role="assistant", content="纯对话回复"))

    runner = LightModelRunner(client=_LightRecordingClient())
    asyncio.run(runner.run(
        messages=[
            {"role": "system", "content": "以下是从历史记忆中检索到的相关信息：\n\n用户喜欢简洁回答"},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "你好呀"},
            {"role": "user", "content": "今天天气怎么样"},
        ],
        system_prompt="CHATONLY-REAL-SYSTEM\n\n【你回忆起的过往经验】\n记得上次聊过天气",
        session_id=sid,
    ))

    assert len(captured_calls) == 1
    sent = captured_calls[0]

    data = client.get(f"/stream/sessions/{sid}/context-preview").json()["data"]
    assert data["system_source"] == "captured"
    assert data["capture_mode"] == "chatonly"
    lr = data["last_request"]
    assert lr is not None
    assert len(lr["messages"]) == len(sent)
    assert [m["role"] for m in lr["messages"]] == [m.role for m in sent]
    assert lr["messages"][0]["content"] == sent[0].content
    assert lr["messages"][1]["source"] == "memory"
    assert lr["tools_tokens"] == 0
    # chatonly 模式真实不传 assistant.name，下一轮预估也应保持 name == ""
    assistant_entries = [m for m in data["messages"] if m["role"] == "assistant"]
    assert assistant_entries and all(m["name"] == "" for m in assistant_entries)
    preview.clear_context_snapshot(sid)
