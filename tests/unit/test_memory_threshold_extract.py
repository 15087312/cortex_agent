"""按 owner_id 消息数阈值触发记忆总结（新方案）单元测试。"""
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import modules.database.connection as conn
import modules.database.session_repo as sr
import modules.memory.threshold_extract as te


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(conn.config, "sqlite_path", str(tmp_path / "th.db"))
    monkeypatch.setattr(conn, "_db_manager", None)
    monkeypatch.setattr(conn, "_db_manager_lock", threading.RLock())
    dm = conn.get_db_manager()
    dm.initialize()
    monkeypatch.setattr(sr, "get_db_manager", lambda: dm)
    return sr.SessionRepository()


def _save(repo, session, role, content, identity):
    meta = {"identity_name": identity} if identity else None
    return repo.save_message(session, role, content, metadata=meta)


def test_record_message_counts_per_owner(repo, monkeypatch):
    monkeypatch.setattr(te, "get_threshold", lambda: 3)
    assert te.record_message(repo, "expert::A", "msg_1") is False
    assert te.record_message(repo, "expert::A", "msg_2") is False
    assert te.record_message(repo, "expert::A", "msg_3") is True   # 达阈值
    state = repo.get_memory_extract_state("expert::A")
    assert state["pending_count"] == 3
    # 水位线（last_message_id）在总结后才推进，计数阶段只记 last_counted_id 去重
    assert state["last_counted_id"] == "msg_3"
    assert state["last_message_id"] == ""
    # 重复 id 不重复计数
    assert te.record_message(repo, "expert::A", "msg_3") is False
    assert repo.get_memory_extract_state("expert::A")["pending_count"] == 3


def test_record_message_idempotent_same_id(repo, monkeypatch):
    monkeypatch.setattr(te, "get_threshold", lambda: 100)
    # 同一 id 的重复调用不重复计数（防落库钩子被重入）
    te.record_message(repo, "large::primary", "msg_abc")
    assert te.record_message(repo, "large::primary", "msg_abc") is False
    assert repo.get_memory_extract_state("large::primary")["pending_count"] == 1


def test_extract_only_owner_messages(repo, monkeypatch):
    """总结某 owner 时只取该身份的消息，不混入别人。"""
    monkeypatch.setattr(te, "get_threshold", lambda: 2)
    from config.settings import settings as cfg
    monkeypatch.setattr(cfg, "MEMORY_SUMMARY_ENABLED", True)

    m1 = _save(repo, "s1", "assistant", "专家A的第一段长回复内容足够触发记忆提炼处理", "expert::A")
    m2 = _save(repo, "s1", "assistant", "专家B的回复内容也足够长但不该被A的总结带进去", "expert::B")
    m3 = _save(repo, "s1", "assistant", "专家A的第二段长回复内容继续补充重要信息", "expert::A")
    # 模拟落库时的计数钩子
    te.record_message(repo, "expert::A", m1)
    te.record_message(repo, "expert::B", m2)
    te.record_message(repo, "expert::A", m3)

    captured = {}

    async def fake_summarize(session_id, text, owner_id, *, source_refs):
        captured["refs"] = source_refs
        captured["text"] = text
        captured["owner"] = owner_id
        return True

    monkeypatch.setattr(te, "_summarize", fake_summarize)
    # check_and_extract 内部用 get_session_repo() 单例；钉到本用例的临时库，
    # 避免前序测试缓存的 repo 指向另一个 DB（全量跑时此处会假失败）
    monkeypatch.setattr("modules.database.session_repo.get_session_repo", lambda: repo)
    n = __import__("asyncio").run(te.check_and_extract("s1"))
    # 只有 expert::A 达到阈值(2)，B 只有 1 条
    assert n == 1
    assert captured["owner"] == "expert::A"
    assert [r["message_id"] for r in captured["refs"]] == [m1, m3]
    assert "专家A" in captured["text"]
    assert "专家B" not in captured["text"]
    # 总结后清零 + 推进水位线到该 owner 最新消息
    state = repo.get_memory_extract_state("expert::A")
    assert state["pending_count"] == 0
    assert state["last_message_id"] == m3


def test_disabled_summary_skips(repo, monkeypatch):
    from config.settings import settings as cfg
    monkeypatch.setattr(cfg, "MEMORY_SUMMARY_ENABLED", False)
    n = __import__("asyncio").run(te.check_and_extract("s1"))
    assert n == 0
