"""Cortex 长程记忆的确定性约束。向量故意偏向错误的旧记录。"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from infra.mcp.combined_provider import _limit_event_query
from infra.memory_scope import MemoryAccessContext, memory_access_context
from infra.tool_manager.tools.event_query import event_query
from infra.tool_manager.tools.memory_manage import memory_manage
from modules.memory.event_retrieval import MAX_EXPOSURES, EventRetrieval
from modules.memory.event_store import EventStore, MemoryEvent
from modules.memory.state_store import StateStore

OWNER = "large::primary"
KEY = {"owner_id": OWNER, "namespace": "permission", "state_key": "publish"}


@pytest.fixture
def memory(tmp_path, take_over):
    store = EventStore(str(tmp_path / "events.db"), str(tmp_path / "vec"), str(tmp_path / "ids"))
    store._embedding_dim = 2
    embedder = SimpleNamespace(_loaded=False, _attempted=True, embed=lambda _: [1, 0])
    take_over("embedding_engine", lambda: embedder)
    retrieval = EventRetrieval(store, embedder, SimpleNamespace(find_anchor_nodes=lambda *a, **k: []))
    take_over("event_retrieval", lambda: retrieval)
    take_over("event_store", lambda: store)
    take_over("state_store", lambda: StateStore(store))
    yield store, retrieval, StateStore(store)
    store.close()


def test_append_only_raw_events_and_projection_replay(memory):
    store, _, states = memory
    first = states.set_state(**KEY, value=True, source_message_id="m1", expected_version=0,
                             event_time="2026-01-01T12:00:00Z")
    with store.connection() as conn:
        raw = dict(conn.execute("SELECT * FROM events WHERE id=?", (first.source_event_id,)).fetchone())
    assert raw["event_type"] == "permission.granted"
    assert raw["event_time"] != raw["time"]
    revoke = states.set_state(**KEY, revoke=True, source_message_id="m2", expected_version=1,
                              event_time="2025-01-01T10:00:00Z")
    with store.connection() as conn:
        assert raw == dict(conn.execute("SELECT * FROM events WHERE id=?", (first.source_event_id,)).fetchone())
        with pytest.raises(sqlite3.IntegrityError), conn:
            conn.execute("UPDATE events SET fact='过时的授权'")
    with pytest.raises(ValueError, match="版本冲突"):
        states.set_state(**KEY, value=True, expected_version=1)
    with pytest.raises(ValueError, match="来源消息"):
        states.set_state(**KEY, value=True, source_message_id="m1")
    assert not store.delete_event(revoke.source_event_id)
    assert store.get_event(revoke.source_event_id).event_type == "permission.revoked"
    assert store.get_event(first.source_event_id).status == "revoked"
    assert states.snapshot(OWNER) == []
    pref = states.set_state(owner_id=OWNER, namespace="preference", state_key="language", value="中文")
    assert store.get_event(pref.source_event_id).event_type == "preference.changed"
    before = states.history(**KEY)
    with store.connection(write=True) as conn:
        conn.execute("DROP TABLE memory_states")
        conn.execute("DELETE FROM event_retirements")
    states = StateStore(store)
    assert states.history(**KEY) == before
    assert states.rebuild() == 3
    assert states.snapshot(OWNER, include_revocations=True) == [revoke, pref]
    assert store.get_event(first.source_event_id).superseded_by == revoke.source_event_id
    assert store.count_events() == 3


def test_forbid_fact_replacement_and_resurrection(memory):
    store, _, _ = memory
    eid = store.add_event(fact="第一次决定")
    stale = store.get_event(eid)
    stale.fact = "重新写入不同正文"
    with pytest.raises(ValueError):
        store.save_event(stale)
    assert store.get_event(eid).fact == "第一次决定"
    assert store.delete_event(eid)
    assert store.get_event(eid) is None
    with pytest.raises(sqlite3.IntegrityError):
        store.save_event(stale)
    with store.connection() as conn:
        assert conn.execute("SELECT fact FROM events WHERE id=?", (eid,)).fetchone()[0] == "第一次决定"


async def test_scope_before_topk_even_for_history_causal_and_tool(memory):
    store, ret, _ = memory
    for i in range(24):
        scope = "task" if i % 2 else "session"
        eid = store.add_event(fact=f"private {i}", owner_id=OWNER, scope=scope, session_id="s2",
                              task_id="t2", causal_node_ids=["node"], importance=1)
        store.add_embedding(eid, [1, 0])
    mine = store.add_event(fact="owner", owner_id=OWNER, importance=0.4, causal_node_ids=["node"])
    store.add_embedding(mine, [0.8, 0.6])
    for history in (False, True):
        opts = {"owner_ids": [OWNER], "include_inactive": history, "session_id": "s1", "task_id": "t1"}
        assert [e.id for e in await ret.retrieve("测试", max_results=1, **opts)] == [mine]
        assert [e.id for e in await ret.retrieve_mixed({"测试": 1}, max_results=1, **opts)] == [mine]
        assert [e.id for e in store.list_events_by_causal_nodes(["node"], limit=1, **opts)] == [mine]
        with memory_access_context(MemoryAccessContext("large", "primary", caller_owner_id=OWNER,
                                                       session_id="s1", task_id="t1")):
            data = json.loads(await event_query("测试", include_inactive=history))
            assert [e["event_id"] for e in data["events"]] == [mine]
    assert len(store.list_event_ids_filtered(owner_ids=[OWNER], session_id="s2")) == 13
    assert len(store.list_event_ids_filtered(owner_ids=[OWNER], task_id="t2")) == 13
    assert not await ret.retrieve("测试", owner_ids=[])


async def test_latest_tombstone_even_without_vector_and_session_override(memory):
    store, ret, states = memory
    old = states.set_state(**KEY, value=True)
    store.add_embedding(old.source_event_id, [1, 0])
    local = states.set_state(**KEY, revoke=True, session_id="local", source_message_id="m2")
    assert not await ret.retrieve("发布", owner_id=OWNER, session_id="local")
    assert await ret.retrieve("发布", owner_id=OWNER, session_id="elsewhere")
    with memory_access_context(MemoryAccessContext("large", "primary", caller_owner_id=OWNER, session_id="local")):
        data = json.loads(await event_query("发布", include_inactive=True, top_k="1"))
    latest = data["events"][0]["latest_event"]
    assert latest["event_id"] == local.source_event_id and latest["status"] == "revoked"
    assert latest["source_message_id"] == "m2" and latest["event_type"] == "permission.revoked"


async def test_reverse_conflict_and_transitive_newer_evidence_cannot_cross_scope(memory):
    store, ret, _ = memory
    for i, (owner, session, target) in enumerate([(OWNER, "", ""), (OWNER, "", "e0"), (OWNER, "", "e1"),
                                                   ("expert::other", "", "e2"), (OWNER, "other", "e2")]):
        store.save_event(MemoryEvent(id=f"e{i}", owner_id=owner, session_id=session, fact=f"note {i}",
                                     scope="session" if session else "owner",
                                     conflict_with=[target] if target else [], event_time=f"2026-01-0{i+1}"))
    store.add_embedding("e0", [1, 0])
    hit, = await ret.retrieve("note", owner_id=OWNER, max_results=1)
    assert hit.id == "e0"
    assert hit.latest_event["event_id"] == "e2"
    assert store.get_event("e0").latest_event is None


def test_source_message_bound_by_runner_and_access_saturates(memory):
    store, ret, _ = memory
    with memory_access_context(MemoryAccessContext("large", "primary", caller_owner_id=OWNER,
                                                   session_id="s1", source_message_id="actual")):
        created = json.loads(memory_manage(action="set_state", data={
            "namespace": "preference", "state_key": "color", "value": "blue",
            "source_message_id": "forged", "expected_version": 0,
        }))
    ev = store.get_event(created["event_id"])
    assert ev.source_message_id == "actual"
    now = datetime.now(UTC)
    ev.access_count = MAX_EXPOSURES
    score = ret._calculate_all_scores([(ev, 1)], now)[0][1]
    ev.access_count = 10**9
    assert ret._calculate_all_scores([(ev, 1)], now)[0][1] == score


def test_tool_output_budget_keeps_full_records():
    event = {"event_id": "a", "fact": "关键信息" * 40, "latest_event": {"status": "revoked"}}
    raw = json.dumps({"events": [event] * 10, "count": 10}, ensure_ascii=False)
    result = _limit_event_query(raw, 512)
    assert len(result) <= 512
    page = json.loads(result)
    assert page["count"] == 2 and page["omitted"] == 8 and page["events"] == [event] * 2


def test_keyword_scope_and_cache_revalidate_session_revocation(memory):
    store, _, states = memory
    old = states.set_state(**KEY, value=True)
    assert store.events_are_active([old.source_event_id], session_id="local")
    states.set_state(**KEY, revoke=True, session_id="local")
    assert not store.events_are_active([old.source_event_id], session_id="local")
    assert store.events_are_active([old.source_event_id], session_id="other")
    store.add_event(owner_id=OWNER, fact="local", scope="session", session_id="local", keywords=["keyword"])
    for i in range(3):
        store.add_event(owner_id=OWNER, fact=str(i), scope="session", session_id="other",
                        importance=1.0, keywords=["keyword"])
    assert not store.search_by_keywords(["keyword"], owner_ids=[OWNER])
    rows = store.search_by_keywords(["keyword"], owner_ids=[OWNER], session_id="local", limit=1)
    assert [r.fact for r in rows] == ["local"]


async def test_store_without_prefilter_cannot_scan_other_owners():
    from unittest.mock import Mock

    legacy = SimpleNamespace(search_by_vector=Mock(side_effect=AssertionError("未经授权的全局查询")))
    retrieval = EventRetrieval(legacy, SimpleNamespace(embed=lambda text: [1.0, 0.0]), None)
    assert await retrieval.retrieve("test", owner_ids=[OWNER]) == []
    assert await retrieval.retrieve_mixed({"test": 1.0}, owner_ids=[OWNER]) == []
    legacy.search_by_vector.assert_not_called()
