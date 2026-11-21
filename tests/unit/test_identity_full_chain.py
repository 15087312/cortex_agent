"""全链路测试：身份名随消息落库 + 切人设后历史发言者保持原样。

覆盖 bug：消息经 frontend_channel 统一推送出口落库时没带 identity_name，
导致切换人设后历史消息统一回退成当前人设名。

链路（用真实 SQLite，仅 mock 掉连接/人设解析/WS）：
  人设A发言 → _persist_message(role=assistant) → 真实 SQLite 落库
  → 切换人设B → 人设B发言 → 再落库
  → SessionRepository.get_messages 读回 → 校验两条消息各自保留当时的人设名
"""
import asyncio
import threading
from unittest.mock import MagicMock

import pytest

import modules.database.connection as conn
import modules.database.session_repo as sr
import modules.thinking.frontend_channel as fc


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(conn.config, "sqlite_path", str(tmp_path / "identity.db"))
    monkeypatch.setattr(conn, "_db_manager", None)
    monkeypatch.setattr(conn, "_db_manager_lock", threading.RLock())
    dm = conn.get_db_manager()
    dm.initialize()
    monkeypatch.setattr(sr, "get_db_manager", lambda: dm)
    return sr.SessionRepository()


def _speak(sid, role, content, active_identity):
    """模拟经统一出口落库一次发言（不在 agent 内存会话 → 走 chatonly DB 分支）。"""
    system = MagicMock()
    system.sessions = {}
    monkeypatch_set = (
        (fc._api_stream, "get_thinking_system", lambda: system),
        (fc._api_stream, "_main_event_loop", lambda: None),
        (fc._api_stream, "_resolve_active_identity_name", lambda: active_identity),
        ("modules.database.session_repo", "get_session_repo", lambda: _REPO),
    )
    saved = []
    for obj, name, val in monkeypatch_set:
        if isinstance(obj, str):
            import importlib
            obj = importlib.import_module(obj)
        saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, val)
    try:
        return asyncio.run(fc._persist_message(sid, role, content))
    finally:
        for obj, name, val in saved:
            setattr(obj, name, val)


# 测试内共享的 repo（由 fixture 注入）
_REPO = None


def test_full_chain_identity_survives_persona_switch(repo, monkeypatch):
    global _REPO
    _REPO = repo
    repo.create_session("ses-identity-chain")

    # 人设 A 发言
    _speak("ses-identity-chain", "user", "问题一", "无道德逆向专家")
    _speak("ses-identity-chain", "assistant", "回答一", "无道德逆向专家")

    # 切换到人设 B 后发言（同一会话）
    _speak("ses-identity-chain", "user", "问题二", "总指挥")
    _speak("ses-identity-chain", "assistant", "回答二", "总指挥")

    # 读回历史
    rows = repo.get_messages("ses-identity-chain", limit=100)
    by_content = {r["content"]: r for r in rows}

    assert by_content["回答一"]["metadata"]["identity_name"] == "无道德逆向专家"
    assert by_content["回答二"]["metadata"]["identity_name"] == "总指挥"
    # user 消息不带身份名
    assert by_content["问题一"]["metadata"].get("identity_name", "") == ""
    assert by_content["问题二"]["metadata"].get("identity_name", "") == ""
