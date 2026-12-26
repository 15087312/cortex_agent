"""P1-1 证伪式回归测试：大规模多 Agent 授权预过滤召回 + 因果节点索引去除 500 条上限。

试图证伪的核心命题：
  1. “即使其他 Agent 在共享 FAISS 索引中写入海量（如 500+）与查询完全一致的向量，
      当前 Agent 的高相关记忆绝不会被挤出 Top-K。”
  2. “即使事件库超过 600 条，最早写入的因果关联事件仍能被 _causal_search 精准召回。”
  3. “删除/重建 FAISS 索引及重启重新加载后，_id_to_pos 与 IDSelectorBatch 结果与 SQLite 100% 一致。”
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from config.settings import settings
from modules.memory.causal_graph import CausalEdge, CausalGraph, CausalNode
from modules.memory.event_retrieval import EventRetrieval
from modules.memory.event_store import EventStore, MemoryEvent


class _TopicEmbedder:
    dim = 4
    _loaded = True
    _attempted = True

    def _load_model(self) -> bool:
        return True

    def embed(self, text: str):
        t = (text or "").lower()
        if "数据库" in t or "sql" in t:
            return [1.0, 0.0, 0.0, 0.0]
        if "前端" in t or "vue" in t:
            return [0.0, 1.0, 0.0, 0.0]
        return [1.0, 0.0, 0.0, 0.0]


@pytest.fixture
def isolated_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_BACKGROUND_WORKER", False, raising=False)
    store = EventStore(
        db_path=str(tmp_path / "mem.db"),
        faiss_index_path=str(tmp_path / "mem.faiss"),
        id_map_path=str(tmp_path / "mem.json"),
    )
    store._embedding_dim = 4
    graph = CausalGraph(db_path=str(tmp_path / "causal.db"))
    embedder = _TopicEmbedder()
    ret = EventRetrieval(store=store, embedder=embedder, graph=graph)
    yield store, graph, ret, tmp_path
    store.close()
    graph.close()


async def test_prefiltered_faiss_immune_to_500_other_agent_crowding(isolated_memory):
    """500 条他者 1.0 相似度记忆挤占全局索引时，自身 0.85 相似度记忆在 retrieve & retrieve_mixed 中仍 100% 召回。"""
    store, _, ret, _ = isolated_memory
    for i in range(500):
        eid = f"crowd_{i}"
        store.save_event(MemoryEvent(
            id=eid, fact=f"其他Agent数据库记录 {i}", importance=0.95, owner_id=f"expert::other_{i % 10}",
        ))
        store.add_embedding(eid, [1.0, 0.0, 0.0, 0.0])

    # 目标 Agent 自己的记忆：相似度 0.85（低于 500 条干扰项的 1.0）
    store.save_event(MemoryEvent(
        id="my_db_tip", fact="我的专属数据库死锁修复方案", importance=0.8, owner_id="expert::me",
    ))
    store.add_embedding("my_db_tip", [0.85, 0.5268, 0.0, 0.0])
    store.save_event(MemoryEvent(
        id="my_ui_tip", fact="我的专属前端渲染优化方案", importance=0.8, owner_id="expert::me",
    ))
    store.add_embedding("my_ui_tip", [0.0, 0.9, 0.4359, 0.0])

    recalled = await ret.retrieve("数据库死锁", max_results=5, owner_id="expert::me")
    assert [ev.id for ev in recalled] == ["my_db_tip"]

    mixed = await ret.retrieve_mixed({"数据库": 0.5, "前端": 0.5}, max_results=4, owner_id="expert::me")
    assert {ev.id for ev in mixed} == {"my_db_tip", "my_ui_tip"}


async def test_causal_search_recalls_event_beyond_500_limit_and_isolates_owner(isolated_memory):
    """超过 600 条新事件写入后，第 1 条最早的因果关联事件仍可被索引精准召回，且不越界泄漏他者事件。"""
    store, graph, ret, _ = isolated_memory
    n_cause = CausalNode(label="连接池耗尽", node_type="cause", keywords=["连接池"])
    n_effect = CausalNode(label="接口超时", node_type="effect", keywords=["超时"])
    graph.save_node(n_cause)
    graph.save_node(n_effect)
    graph.save_edge(CausalEdge(from_id=n_cause.id, to_id=n_effect.id, relation="causes", confidence=0.9))

    base_t = datetime(2025, 1, 1, tzinfo=timezone.utc)
    # 最早写入的目标事件（时间最早，远在最近 500 条之外）
    old_mine = MemoryEvent(
        id="ancient_causal_mine",
        fact="去年因连接池耗尽导致接口超时故障",
        importance=0.9,
        time=base_t.isoformat(),
        owner_id="expert::me",
        causal_node_ids=[n_cause.id, n_effect.id],
    )
    old_other = MemoryEvent(
        id="ancient_causal_other",
        fact="他者因连接池耗尽导致接口超时故障",
        importance=0.95,
        time=(base_t + timedelta(minutes=1)).isoformat(),
        owner_id="expert::stranger",
        causal_node_ids=[n_cause.id, n_effect.id],
    )
    store.save_event(old_mine)
    store.add_embedding(old_mine.id, [0.8, 0.6, 0.0, 0.0])
    store.save_event(old_other)
    store.add_embedding(old_other.id, [1.0, 0.0, 0.0, 0.0])

    # 再插入 620 条更新的无关事件把 ancient_causal_mine 挤出 list_events(limit=500)
    conn = store._get_conn()
    filler_rows = []
    for i in range(620):
        ts = (base_t + timedelta(days=1, minutes=i)).isoformat()
        filler_rows.append((f"fill_{i}", f"无关日常事件 {i}", "", "", "[]", 0.3, ts, "", "fact", ts, 0, 1, "expert::other", "[]"))
    conn.executemany(
        """INSERT INTO events
           (id, fact, thought, lesson, keywords, importance, time, session_id,
            type, last_accessed, access_count, mention_count, owner_id, causal_node_ids)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        filler_rows,
    )
    conn.commit()

    # 确认旧逻辑 list_events(limit=500) 确实找不到它
    recent_500_ids = {ev.id for ev in store.list_events(limit=500)}
    assert "ancient_causal_mine" not in recent_500_ids

    # 新索引化 _causal_search 精准命中，且只返回属于 expert::me 的那一条
    candidates = ret._causal_search("接口超时", owner_ids=("expert::me",))
    assert [ev.id for ev in candidates] == ["ancient_causal_mine"]


async def test_delete_rebuild_and_reload_keep_id_to_pos_consistent(isolated_memory):
    """删除中间事件触发 FAISS 重建 + 关闭重新加载后，预过滤搜索仍返回精确事件无错位。"""
    store, graph, ret, tmp_path = isolated_memory
    for i in range(5):
        eid = f"e_{i}"
        store.save_event(MemoryEvent(id=eid, fact=f"事件 {i}", importance=0.8, owner_id=f"expert::u{i}"))
        store.add_embedding(eid, [1.0, 0.0, 0.0, 0.0])

    # 删除中间两条触发两次索引重建
    assert store.delete_event("e_1") is True
    assert store.delete_event("e_3") is True

    # 验证被删者不再命中，剩余者位次精确对齐
    res_u4 = await ret.retrieve("查询", max_results=5, owner_id="expert::u4")
    assert [ev.id for ev in res_u4] == ["e_4"]
    res_u1 = await ret.retrieve("查询", max_results=5, owner_id="expert::u1")
    assert res_u1 == []

    # 模拟进程重启重新加载 SQLite + FAISS
    store.close()
    reloaded = EventStore(
        db_path=str(tmp_path / "mem.db"),
        faiss_index_path=str(tmp_path / "mem.faiss"),
        id_map_path=str(tmp_path / "mem.json"),
    )
    reloaded._embedding_dim = 4
    ret2 = EventRetrieval(store=reloaded, embedder=_TopicEmbedder(), graph=graph)
    try:
        res_reload = await ret2.retrieve("查询", max_results=5, owner_id="expert::u2")
        assert [ev.id for ev in res_reload] == ["e_2"]
    finally:
        reloaded.close()


def test_legacy_db_backfills_event_causal_nodes_on_open(tmp_path, monkeypatch):
    """旧版无 event_causal_nodes 表的 SQLite 在首次打开时自动幂等回填因果节点索引。"""
    monkeypatch.setattr(settings, "EMBEDDING_BACKGROUND_WORKER", False, raising=False)
    db_path = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE events (
            id TEXT PRIMARY KEY, fact TEXT NOT NULL, thought TEXT DEFAULT '',
            lesson TEXT DEFAULT '', keywords TEXT DEFAULT '[]', importance REAL DEFAULT 0.5,
            time TEXT NOT NULL, session_id TEXT DEFAULT '', type TEXT DEFAULT 'fact',
            last_accessed TEXT DEFAULT '', access_count INTEGER DEFAULT 0,
            mention_count INTEGER DEFAULT 1, owner_id TEXT DEFAULT 'shared',
            causal_node_ids TEXT DEFAULT '[]', created_at TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.execute(
        "INSERT INTO events (id, fact, time, owner_id, causal_node_ids) VALUES (?, ?, ?, ?, ?)",
        ("leg_1", "旧库因果事件", "2024-01-01T00:00:00+00:00", "expert::old", '["cn_a", "cn_b"]'),
    )
    conn.commit()
    conn.close()

    store = EventStore(
        db_path=db_path,
        faiss_index_path=str(tmp_path / "leg.faiss"),
        id_map_path=str(tmp_path / "leg.json"),
    )
    try:
        hits = store.list_events_by_causal_nodes(["cn_b"], owner_ids=("expert::old",))
        assert [ev.id for ev in hits] == ["leg_1"]
        assert store.list_events_by_causal_nodes(["cn_b"], owner_ids=("expert::other",)) == []
    finally:
        store.close()


def test_causal_top_k_excludes_invisible_nodes_before_embedding(isolated_memory, take_over):
    store, graph, retrieval, _ = isolated_memory
    me = "expert::me"
    cases = [
        {"owner_id": "expert::other"},
        {"scope": "session", "session_id": "old"},
        {"scope": "task", "task_id": "other"},
        {"valid_until": "2000-01-01T00:00:00Z"},
        {"status": "revoked"},
        {"importance": 0.1},
        {"type": "strategy"},
    ]
    for i, metadata in enumerate(cases):
        node = CausalNode(label=f"数据库超时-专属{i}")
        graph.save_node(node)
        params = {"owner_id": me, "importance": 0.8, **metadata}
        store.add_event(fact=node.label, causal_node_ids=[node.id], **params)
    visible = CausalNode(label="连接池等待")
    graph.save_node(visible)
    target = store.add_event(fact=visible.label, owner_id=me, importance=0.8, causal_node_ids=[visible.id])
    batches = []

    class Recorder(_TopicEmbedder):
        def embed_batch(self, texts):
            batches.append(texts)
            return [[0.7, 0.0, 0.0, 0.0] for _ in texts]

    take_over("embedding_engine", Recorder)
    found = retrieval._causal_search(
        "数据库超时", owner_ids=(me,), session_id="now", task_id="now", types=["fact"], min_importance=0.5,
    )
    assert [event.id for event in found] == [target]
    assert batches == [[visible.label]]
    assert retrieval._causal_search("数据库超时", owner_ids=()) == []
    assert len(batches) == 1
    # 显式回溯只放开生命周期限制，不能放开其他主体、会话或任务的范围。
    history = retrieval._causal_search(
        "数据库超时", owner_ids=(me,), include_inactive=True, types=["fact"], min_importance=0.5,
    )
    assert {ev.fact for ev in history} == {visible.label, "数据库超时-专属3", "数据库超时-专属4"}


async def test_deep_recall_rechecks_private_causes_after_cache_warmup(isolated_memory, take_over):
    from modules.memory.depth_recall import DepthRecallScheduler

    store, graph, retrieval, _ = isolated_memory
    effect = CausalNode(label="数据库超时")
    cause = CausalNode(label="独享前因")
    private = CausalNode(label="独享前因的前因")
    for node in (effect, cause, private):
        graph.save_node(node)
    graph.save_edge(CausalEdge(from_id=cause.id, to_id=effect.id, confidence=0.9))
    graph.save_edge(CausalEdge(from_id=private.id, to_id=cause.id, confidence=0.9))
    me = "expert::me"
    store.add_event(fact="证据", owner_id=me, keywords=[effect.label], causal_node_ids=[effect.id])
    source = store.add_event(fact="临时可见", owner_id=me, causal_node_ids=[cause.id], importance=0.3)
    store.add_event(fact="他人", owner_id="other", causal_node_ids=[cause.id, private.id])

    class KeywordOnly(_TopicEmbedder):
        def embed_batch(self, texts):
            return [None] * len(texts)

    take_over("embedding_engine", KeywordOnly)
    scheduler = DepthRecallScheduler(graph=graph, store=store, retrieval=retrieval)

    async def recall():
        return await scheduler.deep_recall("为什么数据库超时", owner_ids=(me,), session_id="s", max_results=1)

    first = await recall()
    assert first.success and cause.label in first.format()
    assert private.label not in first.format()
    assert [ev.fact for ev in first.supporting_events] == ["证据"]
    assert await recall() is first
    assert store.delete_event(source)
    second = await recall()
    assert second is not first and second.success
    assert cause.label not in second.format()
    assert not graph.get_neighbors(
        effect.id, hops=2, excluded_node_ids=frozenset({cause.id}),
    )


@pytest.mark.parametrize("use_anchor_fallback", [False, True])
async def test_conscience_limits_evidence_on_shared_nodes(isolated_memory, take_over, use_anchor_fallback):
    from modules.thinking.conscience import Conscience

    store, graph, _, _ = isolated_memory
    shared = CausalNode(label="数据库超时")
    private = CausalNode(label="私有原因")
    for node in (shared, private):
        graph.save_node(node)
    graph.save_edge(CausalEdge(from_id=private.id, to_id=shared.id, confidence=0.95))
    graph.save_edge(CausalEdge(from_id=shared.id, to_id=private.id, confidence=0.95))
    store.add_event(fact="可读证据", owner_id="expert::me", causal_node_ids=[shared.id], importance=0.4)
    store.add_event(fact="私有证据", owner_id="stranger", causal_node_ids=[shared.id, private.id], importance=1.0)
    store.add_event(fact="私有会话", owner_id="expert::me", scope="session", session_id="elsewhere",
                    causal_node_ids=[shared.id], importance=0.95)
    take_over("event_store", lambda: store)
    take_over("causal_graph", lambda: graph)

    class Retrieval:
        async def retrieve(self, query, **kwargs):
            assert kwargs["owner_id"] == "expert::me" and kwargs["include_shared"]
            return [] if use_anchor_fallback else [MemoryEvent(causal_node_ids=[shared.id])]

    take_over("event_retrieval", Retrieval)
    result = await Conscience()._get_causal_knowledge_async("为什么数据库超时", owner_id="expert::me")
    assert "可读证据" in result
    assert "私有" not in result
