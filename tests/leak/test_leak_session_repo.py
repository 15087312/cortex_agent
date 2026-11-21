"""SessionRepository 真实 SQLite 反复读写/删除的资源有界性（安全回归）。"""
import threading

import pytest

import modules.database.connection as conn
import modules.database.session_repo as sr

pytestmark = pytest.mark.leak


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(conn.config, "sqlite_path", str(tmp_path / "leak.db"))
    monkeypatch.setattr(conn, "_db_manager", None)
    monkeypatch.setattr(conn, "_db_manager_lock", threading.RLock())
    dm = conn.get_db_manager()
    dm.initialize()
    monkeypatch.setattr(sr, "get_db_manager", lambda: dm)
    return sr.SessionRepository()


def test_context_summary_upsert_and_session_delete_bounded(repo):
    for i in range(50):
        sid = f"s{i}"
        repo.create_session(sid)
        mid = repo.save_message(sid, "user", "x")
        repo.save_context_summary(sid, "摘要", summarized_until_id=mid, mode="ratio")
        assert repo.get_context_summary(sid) is not None
        assert repo.delete_session(sid) is True
        assert repo.get_context_summary(sid) is None

    sessions = repo.get_all_sessions(limit=100)
    assert sessions == []
    # NullPool：每个 with session 结束即关闭连接；反复操作后 DB 引擎仍可用
    assert repo.get_context_summary("missing") is None
