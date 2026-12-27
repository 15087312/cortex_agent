"""真实 SessionRepository 测试（create_session/save_message/get_messages/clear_messages）

覆盖之前被 mock 掩盖的真实实现路径（如 _utcnow 之类运行时问题）。
"""
import os
import threading

import pytest

import modules.database.connection as conn


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from modules.database.session_repo import SessionRepository
    import modules.database.session_repo as sr
    monkeypatch.setattr(conn.config, "sqlite_path", str(tmp_path / "test_memory.db"))
    monkeypatch.setattr(conn, "_db_manager", None)
    monkeypatch.setattr(conn, "_db_manager_lock", threading.RLock())
    dm = conn.get_db_manager()
    dm.initialize()
    monkeypatch.setattr(sr, "get_db_manager", lambda: dm)
    return SessionRepository()


def test_create_session_then_list(repo):
    repo.create_session("s_test_1")
    sessions = repo.get_all_sessions()
    assert any(s["session_id"] == "s_test_1" for s in sessions)


def test_save_and_get_messages(repo):
    repo.create_session("s_test_1")
    mid = repo.save_message("s_test_1", "user", "你好")
    assert mid
    repo.save_message("s_test_1", "assistant", "收到")
    msgs = repo.get_messages("s_test_1")
    assert len(msgs) == 2
    assert any(m["content"] == "你好" for m in msgs)


def test_clear_messages(repo):
    repo.create_session("s_test_1")
    repo.save_message("s_test_1", "user", "a")
    repo.save_message("s_test_1", "assistant", "b")
    deleted = repo.clear_messages("s_test_1")
    assert deleted == 2
    assert repo.get_messages("s_test_1") == []


def test_create_session_idempotent(repo):
    # 已有会话再 create 不应抛错（走 _utcnow 更新路径）
    repo.create_session("s_test_1")
    repo.create_session("s_test_1")
    sessions = repo.get_all_sessions()
    matches = [s for s in sessions if s["session_id"] == "s_test_1"]
    assert len(matches) == 1


def test_delete_session(repo):
    repo.create_session("s_test_del")
    repo.delete_session("s_test_del")
    sessions = repo.get_all_sessions()
    assert not any(s["session_id"] == "s_test_del" for s in sessions)


def test_get_messages_include_reasoning_keeps_large_only_and_handles_bad_json(repo):
    from modules.database.session_repo import ChatMessage

    sid = "s_reasoning"
    repo.create_session(sid)
    repo.save_message(sid, "user", "问题")
    repo.save_message(sid, "thought", "普通工具轨迹", tier="large", metadata={"entry_type": "thought"})
    repo.save_message(sid, "thought", "主模型深度思考", tier="large", metadata={"source": "reasoning", "identity_name": "总指挥"})
    repo.save_message(sid, "thought", "chatonly深度思考", tier="", metadata={"source": "reasoning", "tier": "large"})
    repo.save_message(sid, "thought", "主管深度思考", tier="supervisor", metadata={"source": "reasoning"})
    repo.save_message(sid, "thought", "专家深度思考", tier="expert", metadata={"source": "reasoning"})
    repo.save_message(sid, "thought", "伪造键名", tier="large", metadata={"my_source": "reasoning"})
    repo.save_message(sid, "thought", '正文包含 "source": "reasoning"', tier="large", metadata={"entry_type": "thought"})
    repo.save_message(sid, "thought", "【委托】委托给 code_supervisor：评估", tier="large", metadata={"entry_type": "thought"})
    repo.save_message(sid, "thought", "主管最终答复", tier="supervisor", metadata={"entry_type": "response"})
    repo.save_message(sid, "thought", "主模型中途说明", tier="large", metadata={"entry_type": "interim", "identity_name": "总指挥"})
    repo.save_message(sid, "thought", "主管中途说明", tier="supervisor", metadata={"entry_type": "interim"})
    repo.save_message(sid, "assistant", "最终答案")
    repo.save_message(sid, "process", "过程聚合", tier="process")
    with repo._session() as s:
        s.add(ChatMessage(
            session_id=sid, role="thought", content="畸形元数据",
            tier="large", metadata_json='{"source": "reasoning"',
        ))

    msgs = repo.get_messages(
        sid,
        exclude_roles=("thought",),
        include_delegation=True,
        include_reasoning=True,
    )
    contents = [m["content"] for m in msgs]
    assert "问题" in contents
    assert "主模型深度思考" in contents
    assert "chatonly深度思考" in contents
    assert "主模型中途说明" in contents
    assert "【委托】委托给 code_supervisor：评估" in contents
    assert "主管最终答复" in contents
    assert "最终答案" in contents
    assert "过程聚合" in contents

    assert "普通工具轨迹" not in contents
    assert "主管深度思考" not in contents
    assert "专家深度思考" not in contents
    assert "主管中途说明" not in contents
    assert "伪造键名" not in contents
    assert '正文包含 "source": "reasoning"' not in contents
    assert "畸形元数据" not in contents
    # interim 为 thought 行，不得虚增对话 message_count
    sess = next(s for s in repo.get_all_sessions() if s["session_id"] == sid)
    assert sess["message_count"] == 2


@pytest.mark.asyncio
async def test_session_messages_endpoints_preserve_reasoning(repo, monkeypatch):
    from types import SimpleNamespace
    from modules.thinking import api_stream, chat_gateway

    sid = "s_endpoint_reasoning"
    repo.create_session(sid)
    repo.save_message(sid, "user", "问")
    repo.save_message(sid, "thought", "思考过程A", tier="large", metadata={"source": "reasoning"})
    repo.save_message(sid, "thought", "chatonly思考B", tier="", metadata={"source": "reasoning"})
    repo.save_message(sid, "thought", "主管思考C", tier="supervisor", metadata={"source": "reasoning"})
    repo.save_message(sid, "assistant", "答")

    monkeypatch.setattr(api_stream, "get_thinking_system", lambda: SimpleNamespace(_get_session_repo=lambda: repo))
    monkeypatch.setattr(chat_gateway, "_get_chat_session_repo", lambda: repo)
    monkeypatch.setattr(chat_gateway, "ensure_shared_schema", lambda: None)

    monkeypatch.setattr(chat_gateway, "_resolve_mode", lambda: "agent")
    agent_res = await chat_gateway.get_session_messages(sid)
    agent_contents = [m["content"] for m in agent_res["data"]]
    assert "思考过程A" in agent_contents
    assert "chatonly思考B" in agent_contents
    assert "主管思考C" not in agent_contents

    monkeypatch.setattr(chat_gateway, "_resolve_mode", lambda: "chatonly")
    chatonly_res = await chat_gateway.get_session_messages(sid)
    chatonly_contents = [m["content"] for m in chatonly_res["data"]]
    assert "思考过程A" in chatonly_contents
    assert "chatonly思考B" in chatonly_contents
    assert "主管思考C" not in chatonly_contents
