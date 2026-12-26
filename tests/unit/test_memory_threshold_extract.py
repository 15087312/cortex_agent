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


def test_extract_page_is_oldest_authorized_and_anchor_cannot_be_other_owner(repo):
    mine = [_save(repo, "s1", "assistant", "首条", "expert::A")]
    other = _save(repo, "s1", "assistant", "其他专家", "expert::B")
    mine += [_save(repo, "s2", "assistant", str(i), "expert::A") for i in range(4)]
    first = repo.get_mem_messages_for_owner("expert::A", after_message_id=other, limit=2)
    assert [m["id"] for m in first] == mine[:2]
    page = repo.get_mem_messages_for_owner("expert::A", after_message_id=first[-1]["id"], limit=2)
    assert [m["id"] for m in page] == mine[2:4]
    assert all(m["session_id"] == "s2" for m in page)


async def test_no_extraction_watermark_on_corrupt_output_or_partial_storage(repo, monkeypatch, tmp_path):
    import json

    from config.settings import settings
    from modules.memory import event_reducer
    from modules.memory.event_store import EventStore

    monkeypatch.setattr(te, "get_threshold", lambda: 2)
    monkeypatch.setattr(settings, "MEMORY_SUMMARY_ENABLED", True)
    monkeypatch.setattr(sr, "get_session_repo", lambda: repo)
    client = SimpleNamespace(model_name="local", generate=AsyncMock())
    monkeypatch.setattr(event_reducer, "get_memory_model_client", lambda: client)
    monkeypatch.setattr(event_reducer, "get_reducer", lambda: SimpleNamespace())
    store = EventStore(str(tmp_path / "events"), str(tmp_path / "vec"), str(tmp_path / "ids"))
    monkeypatch.setattr(EventStore, "get_instance", staticmethod(lambda: store))
    monkeypatch.setattr(event_reducer.EventReducer, "_get_graph", lambda self: MagicMock())
    monkeypatch.setattr("modules.memory.embedding.get_embedding_engine", lambda: SimpleNamespace(
        _loaded=False, _attempted=True, embed=lambda text: None,
    ))
    owner = "expert::A"
    first = _save(repo, "first", "assistant", "本轮决定改用中文。此前的英文偏好已经取消，所有新报告都适用。", owner)
    last = _save(repo, "second", "assistant", "新的交接任务是逐项核对报告中的交付文件和公开来源引用。", owner)
    te.record_message(repo, owner, first)
    te.record_message(repo, owner, last)
    raw = json.dumps({"events": [
        {"fact": "所有新报告改用中文", "source_index": 1, "source_message_id": "forged"},
        {"fact": "核对交付文件和来源", "source_index": 2},
        {"fact": "需要检查所有报告的内容", "source_index": 999},
    ]})
    client.generate.side_effect = ['{"events":[', '{}', '{"events":[{}]}', raw, raw]
    for _ in range(3):
        assert await te.check_and_extract("second") == 0
        assert repo.get_memory_extract_state(owner)["last_message_id"] == ""
    save = store.save_event

    def partial_failure(event):
        if event.source_message_id == last:
            raise OSError("disk unavailable")
        return save(event)

    monkeypatch.setattr(store, "save_event", partial_failure)
    assert await te.check_and_extract("second") == 0
    assert repo.get_memory_extract_state(owner)["pending_count"] == 2
    monkeypatch.setattr(store, "save_event", save)
    assert await te.check_and_extract("second") == 1
    assert repo.get_memory_extract_state(owner)["last_message_id"] == last
    assert "[消息 1]" in client.generate.await_args.args[0]
    records = {row.fact: row for row in store.list_events()}
    origin = records["所有新报告改用中文"]
    assert origin.source_message_id == first and origin.event_time == repo.get_messages("first")[0]["created_at"]
    assert origin.session_id == "first" and origin.mention_count == 1
    assert records["核对交付文件和来源"].source_message_id == last
    ambiguous = records["需要检查所有报告的内容"]
    assert not ambiguous.source_message_id and ambiguous.mention_count == 1
    assert {ref.get("message_id") for ref in ambiguous.source_refs if ref.get("message_id")} == {first, last}
    store.close()


async def test_short_revocation_and_late_page_commit(repo, monkeypatch):
    from config.settings import settings

    monkeypatch.setattr(te, "get_threshold", lambda: 1)
    monkeypatch.setattr(settings, "MEMORY_SUMMARY_ENABLED", True)
    monkeypatch.setattr(sr, "get_session_repo", lambda: repo)
    owner = "expert::A"
    first = _save(repo, "s", "user", "撤销发送权限。", owner)
    te.record_message(repo, owner, first)

    async def extract(session_id, text, owner_id, *, source_refs):
        assert "撤销发送权限" in text and source_refs[0]["message_id"] == first
        te.record_message(repo, owner, _save(repo, "s", "user", "改用中文。", owner))
        return True

    monkeypatch.setattr(te, "_summarize", extract)
    assert await te.check_and_extract("s") == 1
    assert not repo.reset_memory_extract_count(owner, last_message_id="stale", expected_anchor="", processed=1)
    state = repo.get_memory_extract_state(owner)
    assert state["last_message_id"] == first and state["pending_count"] == 1


async def test_deleted_anchor_does_not_rescan_and_empty_messages_clear_pending(repo, monkeypatch):
    from config.settings import settings

    monkeypatch.setattr(te, "get_threshold", lambda: 1)
    monkeypatch.setattr(settings, "MEMORY_SUMMARY_ENABLED", True)
    monkeypatch.setattr(sr, "get_session_repo", lambda: repo)

    owner = "owner::A"
    m1 = _save(repo, "s1", "user", "早期消息不应被重扫。", owner)
    m2 = _save(repo, "s2", "user", "锚点消息在被删除的会话中。", owner)
    te.record_message(repo, owner, m1)
    te.record_message(repo, owner, m2)
    assert repo.reset_memory_extract_count(owner, last_message_id=m2, processed=2, expected_anchor="")

    m3 = _save(repo, "s1", "user", "锚点之后的新消息。", owner)
    te.record_message(repo, owner, m3)
    repo.delete_session("s2")

    pending = repo.get_mem_messages_for_owner(owner, after_message_id=m2)
    assert [m["id"] for m in pending] == [m3]

    # 当所有待提炼消息都被删除时，check_and_extract 必须清掉卡死的 pending_count
    ghost_owner = "owner::Z"
    gm = _save(repo, "s_ghost", "user", "即将删除的消息。", ghost_owner)
    te.record_message(repo, ghost_owner, gm)
    repo.delete_session("s_ghost")
    assert ghost_owner in repo.pending_memory_owners(1)
    assert await te.check_and_extract("s_ghost") == 0
    assert ghost_owner not in repo.pending_memory_owners(1)
    assert repo.get_memory_extract_state(ghost_owner)["pending_count"] == 0


def test_normalize_owner_lazy_loads_identities_and_resolves_unique_instance(repo, monkeypatch):
    from infra import ports
    from modules.database.chat_models import AgentInstanceRecord

    monkeypatch.setattr(sr, "get_session_repo", lambda: repo)
    # 模拟冷启动：先清除端口注册表中的 security.identities，再验证真实惰性自举
    orig_resolve = ports.resolve
    seen = {"first": True}

    def fake_resolve(name):
        if name == "security.identities" and seen["first"]:
            seen["first"] = False
            return None
        return orig_resolve(name)

    monkeypatch.setattr(ports, "resolve", fake_resolve)
    assert te._normalize_extracted_owner("总指挥") == "large::large_primary"

    with repo._session() as s:
        s.add(AgentInstanceRecord(
            instance_id="exp_u1", session_id="s1", template_key="code_writer",
            display_name="唯一专家", tier="expert", role="code_writer", owner_id="expert::exp_u1",
        ))
        s.add(AgentInstanceRecord(
            instance_id="exp_d1", session_id="s1", template_key="code_writer",
            display_name="重名专家", tier="expert", role="code_writer", owner_id="expert::exp_d1",
        ))
        s.add(AgentInstanceRecord(
            instance_id="exp_d2", session_id="s1", template_key="code_writer",
            display_name="重名专家", tier="expert", role="code_writer", owner_id="expert::exp_d2",
        ))
    assert te._normalize_extracted_owner("唯一专家") == "expert::exp_u1"
    # 重名存在歧义时 fail-closed，绝不跨实例错配
    assert te._normalize_extracted_owner("重名专家") == "重名专家"
