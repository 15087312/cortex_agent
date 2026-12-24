"""L2 层（数据库 / 记忆 / 知识库 / 可观测性 / 错误总线 / 看门狗）函数级审计修复回归测试。"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


# ── 1. OTel Tracer 脱敏 / 序列化 / Span 生命周期 ─────────────────────────────

def test_otel_scrub_nested_lists_and_normalized_keys():
    from infra.observability.otel_tracer import (
        AgentTracer,
        SpanRecord,
        TraceStore,
        scrub_attributes,
    )

    raw = {
        "X-API-Key": "super-secret-value-12345",
        "access-token": "tok-abcdef1234567890",
        "Cookie": "sessionid=abcdef1234567890",
        "private.key": "-----BEGIN PRIVATE KEY-----",
        "nested_list": [
            {"Authorization": "Bearer abcdefghijkl1234567890"},
            {"note": "google key AIzaSyD1234567890abcdefghij12345"},
            "ghp_1234567890abcdefghijklmnop",
        ],
        "non_serializable": object(),
    }
    cleaned = scrub_attributes(raw)
    assert cleaned["X-API-Key"] == "***REDACTED***"
    assert cleaned["access-token"] == "***REDACTED***"
    assert cleaned["Cookie"] == "***REDACTED***"
    assert cleaned["private.key"] == "***REDACTED***"
    assert cleaned["nested_list"][0]["Authorization"] == "***REDACTED***"
    assert "AIzaSyD" not in cleaned["nested_list"][1]["note"]
    assert "ghp_1234567890" not in cleaned["nested_list"][2]

    store = TraceStore(db_path=":memory:")
    rec = SpanRecord(
        trace_id="t1",
        span_id="s1",
        parent_span_id="",
        name="call sk-1234567890abcdef",
        kind="client",
        start_time=1000.0,
        end_time=1001.0,
        duration_ms=1000.0,
        attributes=raw,
    )
    store.record(rec)
    trace = store.get_trace("t1")
    assert trace is not None
    assert "sk-1234567890abcdef" not in trace["spans"][0]["name"]


def test_otel_span_opens_around_body_not_finally():
    from contextlib import contextmanager
    from infra.observability.otel_tracer import AgentTracer, TraceStore

    events = []

    class FakeOtelSpan:
        def __init__(self):
            self.attrs = {}

        def set_attribute(self, k, v):
            self.attrs[k] = v

    class FakeOtelTracer:
        @contextmanager
        def start_as_current_span(self, name):
            events.append(("enter", name))
            sp = FakeOtelSpan()
            try:
                yield sp
            finally:
                events.append(("exit", name, dict(sp.attrs)))

    tracer = AgentTracer(store=TraceStore(":memory:"), enabled=True)
    tracer._otel_tracer = FakeOtelTracer()

    with tracer.span("op.test") as h:
        events.append(("body",))
        h.set_attribute("ok", True)

    assert events[0] == ("enter", "op.test")
    assert events[1] == ("body",)
    assert events[2][0] == "exit"
    assert events[2][2]["ok"] is True


# ── 2. SessionEvents & SessionProjections ────────────────────────────────────

def _make_temp_db_manager(tmp_path: Path):
    from modules.database.connection import DatabaseManager, config as db_config

    db_file = str(tmp_path / "l2_test.db")
    old_path = db_config.sqlite_path
    db_config.sqlite_path = db_file
    mgr = DatabaseManager()
    mgr.initialize()
    return mgr, old_path, db_config


def test_session_events_valid_json_truncation_utc_and_bump_seq(tmp_path):
    from modules.database.session_events import SessionEventRepository, _MAX_DATA_CHARS

    mgr, old_path, db_config = _make_temp_db_manager(tmp_path)
    try:
        repo = SessionEventRepository()
        repo._db = mgr

        big_data = {"blob": "x" * (_MAX_DATA_CHARS + 1000)}
        seq = repo.append("s_trunc", type="tool", event="result", data=big_data)
        assert seq == 1

        events = repo.list_events("s_trunc", after_seq=0)
        assert len(events) == 1
        assert events[0]["data"].get("_truncated") is True
        assert abs(events[0]["timestamp"] - time.time()) < 10.0

        bumped = repo.bump_seq_at_least("s_trunc", 5000)
        assert bumped == 5000
        assert repo.next_seq("s_trunc") == 5001
    finally:
        mgr.close()
        db_config.sqlite_path = old_path


def test_session_projections_atomic_higher_seq_wins_and_o1_allocate(tmp_path):
    from modules.database.session_events import SessionEventRepository
    from modules.database.session_projections import ProjectionRepository, _dumps

    # 超长投影值必须是合法 JSON
    dumped = _dumps({"huge": "y" * 25000})
    parsed = json.loads(dumped)
    assert parsed["_truncated"] is True

    mgr, old_path, db_config = _make_temp_db_manager(tmp_path)
    try:
        ev_repo = SessionEventRepository()
        ev_repo._db = mgr
        proj_repo = ProjectionRepository()
        proj_repo._db = mgr

        with patch("modules.database.session_events.get_session_event_repo", return_value=ev_repo):
            r1 = proj_repo.upsert("s_proj", "todos", {"v": 10}, seq=10)
            assert r1["seq"] == 10
            # 低 seq 不得覆盖高 seq
            r2 = proj_repo.upsert("s_proj", "todos", {"v": 5}, seq=5)
            assert r2["seq"] == 10
            assert r2["value"] == {"v": 10}

            # 模拟超大时间戳水位，验证 _allocate_seq 为 O(1) 不会死循环
            proj_repo.upsert("s_proj", "runners", {"v": 1}, seq=1_700_000_000_000)
            t0 = time.monotonic()
            r3 = proj_repo.upsert("s_proj", "runners", {"v": 2})
            elapsed = time.monotonic() - t0
            assert elapsed < 1.0
            assert r3["seq"] == 1_700_000_000_001
    finally:
        mgr.close()
        db_config.sqlite_path = old_path


# ── 3. DatabaseManager.close() & DiskCache & Blackboard & SessionRepo ───────

def test_db_manager_close_resets_tables_created(tmp_path):
    mgr, old_path, db_config = _make_temp_db_manager(tmp_path)
    try:
        assert mgr._tables_created is True
        mgr.close()
        assert mgr._tables_created is False
        mgr.initialize()
        assert mgr._tables_created is True
    finally:
        mgr.close()
        db_config.sqlite_path = old_path


def test_disk_cache_get_stats(tmp_path):
    import diskcache
    from modules.database.disk_cache import DiskCache

    cache = DiskCache.__new__(DiskCache)
    cache._memory_store = {}
    cache._memory_max_items = 5000
    cache._cache = diskcache.Cache(str(tmp_path / "dc"))
    try:
        cache.set("k1", "v1")
        assert cache.get("k1") == "v1"
        st = cache.get_stats()
        assert isinstance(st, dict)
        assert "hits" in st and "misses" in st
    finally:
        cache.close()


def test_blackboard_repo_save_observation_uses_utc(tmp_path):
    from modules.database import blackboard_repo

    mgr, old_path, db_config = _make_temp_db_manager(tmp_path)
    try:
        with patch.object(blackboard_repo, "get_db_manager", return_value=mgr):
            ts = 1700000000.0  # 2023-11-14T22:13:20 UTC
            obs = SimpleNamespace(
                observation_id="obs1",
                tier="large",
                content="utc check",
                created_at=ts,
                metadata={"k": 1},
            )
            assert blackboard_repo.save_observation("s_bb", obs) is True
            rows = blackboard_repo.query_observations(session_id="s_bb")
            assert len(rows) == 1
            expected = datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None).isoformat()
            assert rows[0]["created_at"] == expected
    finally:
        mgr.close()
        db_config.sqlite_path = old_path


def test_session_repo_after_id_fallback_and_copy_metadata(tmp_path):
    from modules.database.session_repo import SessionRepository

    mgr, old_path, db_config = _make_temp_db_manager(tmp_path)
    try:
        repo = SessionRepository()
        repo._db = mgr
        repo.create_session("s1")
        repo.create_session("s2")
        m1 = repo.save_message("s1", "user", "hello", metadata={"identity_name": "alice"})
        m2 = repo.save_message("s1", "assistant", "world", metadata={"identity_name": "alice"})

        # 无效 after_created_at 应回落到 after_id
        after = repo.get_messages_after("s1", after_created_at="not-a-date", after_id=m1)
        assert [m["id"] for m in after] == [m2]

        # copy_messages_to_session 保留 metadata 且累加 message_count
        repo.save_message("s2", "user", "existing")
        copied = repo.copy_messages_to_session("s1", "s2")
        assert copied == 2
        s2_summary = repo.get_session_summary("s2")
        assert s2_summary["message_count"] == 3
        s2_msgs = repo.get_recent_messages("s2", limit=10)
        assert any(m["metadata"].get("identity_name") == "alice" for m in s2_msgs)
    finally:
        mgr.close()
        db_config.sqlite_path = old_path


# ── 4. ErrorBus & ProcessRegistry ────────────────────────────────────────────

def test_error_bus_stack_no_mutation_and_asyncio_restore():
    from infra.error_bus import ErrorContext, GlobalErrorBus

    bus = GlobalErrorBus.__new__(GlobalErrorBus)
    bus.logger = MagicMock()
    bus._ws_callback = MagicMock()
    bus._original_loop_exception_handler = None
    bus._has_asyncio_handler = False

    try:
        raise ValueError("boom")
    except ValueError as e:
        saved_err = e

    # 在 except 块外调用 _build_report 仍应捕获 error.__traceback__
    extra = {"k": "v"}
    ctx = ErrorContext(module="m", function="f", extra=extra)
    report = bus._build_report(saved_err, ctx)
    assert "ValueError: boom" in report.stack
    bus.report_error(saved_err, ctx)
    assert extra == {"k": "v"}  # 不得原地污染调用方 dict

    # setup + restore 当原始 handler 为 None 时也应恢复为 None
    loop = asyncio.new_event_loop()
    try:
        assert loop.get_exception_handler() is None
        bus.setup_asyncio_handler(loop)
        assert loop.get_exception_handler() is not None
        bus.restore_asyncio_handler(loop)
        assert loop.get_exception_handler() is None
    finally:
        loop.close()


def test_process_registry_reaps_killed_child():
    import subprocess
    from infra import process_registry

    proc = MagicMock()
    proc.poll.return_value = None
    proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="x", timeout=0.1), 0]

    process_registry.register("test_child", proc)
    process_registry.shutdown_all_children(timeout=0.1)
    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()
    assert proc.wait.call_count == 2


# ── 5. EventStore / CausalGraph / CausalTree / EventReducer ──────────────────

def test_event_store_rlock_and_delete_removes_embedding(tmp_path):
    from modules.memory.event_store import EventStore, MemoryEvent

    store = EventStore(
        db_path=str(tmp_path / "ev.db"),
        faiss_index_path=str(tmp_path / "ev.index"),
        id_map_path=str(tmp_path / "ev_map.json"),
    )
    # RLock 同线程可重入
    with store._write_lock:
        with store._write_lock:
            pass

    ev = MemoryEvent(fact="测试事件删除同步移除向量", owner_id="u1")
    with patch.object(store, "_start_embedding_worker"):
        eid = store.save_event(ev)
    with patch.object(store, "remove_embedding") as mock_rm:
        assert store.delete_event(eid) is True
        mock_rm.assert_called_once_with(eid)


def test_causal_graph_list_all_edges_and_tree_no_cache_mutation(tmp_path):
    from modules.memory.causal_graph import CausalEdge, CausalGraph, CausalNode
    from modules.memory.causal_tree import CausalTree

    graph = CausalGraph(db_path=str(tmp_path / "cg.db"))
    n1 = graph.save_node(CausalNode(label="A"))
    n2 = graph.save_node(CausalNode(label="B"))
    n3 = graph.save_node(CausalNode(label="C"))
    graph.save_edge(CausalEdge(from_id=n1, to_id=n2, relation="causes", confidence=0.8))
    graph.save_edge(CausalEdge(from_id=n2, to_id=n3, relation="causes", confidence=0.9))

    edges = graph.list_all_edges(node_ids=[n1], time_window="7d")
    assert len(edges) == 1
    assert edges[0].from_id == n1 and edges[0].to_id == n2

    tree = CausalTree(graph)
    hyp = CausalEdge(from_id=n1, to_id=n3, relation="causes", confidence=0.7)
    r1 = tree.what_if(n1, hypothetical_edge=hyp)
    r2 = tree.what_if(n1, hypothetical_edge=hyp)
    # 第二次调用不得把节点重复插进缓存的链中
    assert [len(c.nodes) for c in r1] == [len(c.nodes) for c in r2]
    # min_confidence 参与缓存 key
    low = tree.trace_down(n1, min_confidence=0.1)
    high = tree.trace_down(n1, min_confidence=0.95)
    assert len(low) >= 1
    assert all(len(c.edges) == 0 for c in high)


def test_event_reducer_daily_boost_units_and_exact_label(tmp_path):
    from modules.memory.causal_graph import CausalGraph, CausalNode
    from modules.memory.event_reducer import EventReducer

    graph = CausalGraph(db_path=str(tmp_path / "er.db"))
    graph.save_node(CausalNode(label="网络超时问题", confidence=0.5))
    nid_exact = graph.save_node(CausalNode(label="超时", confidence=0.5))

    reducer = EventReducer(graph=graph)
    # 连续两次更新同一节点：daily_count 按 0.02 累加，两次都应生效
    reducer._save_causal_graph([{"label": "超时", "node_type": "cause"}], [])
    n_after_1 = graph.get_node(nid_exact)
    assert abs(n_after_1.confidence - 0.52) < 1e-6
    assert abs(n_after_1.confidence_daily_count - 0.02) < 1e-6

    reducer._save_causal_graph([{"label": "超时", "node_type": "cause"}], [])
    n_after_2 = graph.get_node(nid_exact)
    assert abs(n_after_2.confidence - 0.54) < 1e-6
    assert abs(n_after_2.confidence_daily_count - 0.04) < 1e-6


# ── 6. KnowledgeStore & KnowledgeIngestor ────────────────────────────────────

def test_knowledge_store_transient_fts_error_does_not_disable_fts(tmp_path):
    from modules.knowledge.store import KnowledgeStore

    store = KnowledgeStore(
        db_path=str(tmp_path / "k.db"),
        index_path=str(tmp_path / "k.index"),
        id_map_path=str(tmp_path / "k_map.json"),
    )
    store._get_conn()
    if not store._fts:
        pytest.skip("SQLite build has no FTS5")

    real_conn = store._get_conn()
    fake_conn = MagicMock()
    call_count = {"n": 0}

    def side_effect(sql, params=()):
        call_count["n"] += 1
        if "chunks_fts" in sql:
            raise sqlite3.OperationalError("transient fts error")
        return real_conn.execute(sql, params)

    fake_conn.execute.side_effect = side_effect
    with patch.object(store, "_get_conn", return_value=fake_conn):
        res = store.search_keyword("测试查询")
        assert isinstance(res, list)
    # 瞬时错误后 _fts 仍应保持 True
    assert store._fts is True
    store.close()


def test_knowledge_ingestor_blocks_symlink_escape(tmp_path):
    from modules.knowledge.ingestor import IngestResult, KnowledgeIngestor
    from modules.knowledge.store import KnowledgeStore

    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP SECRET", encoding="utf-8")
    link = allowed_dir / "leak.md"
    os.symlink(outside, link)

    store = KnowledgeStore(
        db_path=str(tmp_path / "k2.db"),
        index_path=str(tmp_path / "k2.index"),
        id_map_path=str(tmp_path / "k2_map.json"),
    )
    ing = KnowledgeIngestor(store=store, roots=str(allowed_dir))
    res = IngestResult()
    ing._ingest_one(link, res)
    assert len(res.skipped) == 1
    assert "白名单" in res.skipped[0]["reason"]
    store.close()
