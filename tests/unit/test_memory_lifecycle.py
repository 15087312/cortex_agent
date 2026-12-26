"""滚动摘要连续性、生命周期预过滤及主动查询溯源。"""

import json
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from infra.memory_lifecycle import effective_status
from infra.memory_scope import MemoryAccessContext, memory_access_context
from infra.model.base_model import ChatMessage, ChatResponse
from infra.tool_manager.tools.event_query import event_query
from modules.memory.event_retrieval import EventRetrieval
from modules.memory.event_store import EventStore, MemoryEvent
from modules.thinking.context import dialog_memory
from modules.thinking.context.controller import get_context_controller
from modules.thinking.core.model_runner import ModelRunner


@pytest.fixture
def runner(monkeypatch):
    r = ModelRunner.__new__(ModelRunner)
    r.tier, r.model_id, r.session_id = "large", "primary", "s1"
    r._thinker = r.blackboard = None
    r._activity_clock = MagicMock()
    r.instance = SimpleNamespace(client=SimpleNamespace(max_tokens=64, chat=AsyncMock()))
    r._persist_context_summary = MagicMock()
    monkeypatch.setattr(ModelRunner, "context_window_size", property(lambda self: 416))
    monkeypatch.setattr(dialog_memory, "context_config", lambda: {"mode": "ratio", "ratio": 0.5})
    return r


def _reply(text, reason="stop"):
    return ChatResponse(ChatMessage("assistant", text), finish_reason=reason)


async def test_db_to_summary_preserves_middle_and_tail_and_checks_each_budget(runner, monkeypatch):
    middle, tail = "中间撤销邮件权限", "撤销发布权限，偏好改为中文"
    original = "较长内容。" * 740 + middle + "继续记录。" * 740 + tail
    repo = MagicMock()
    repo.get_context_summary.return_value = None
    repo.get_messages_after.return_value = [
        {"id": "m1", "role": "user", "content": original, "created_at": "2026-01-01"},
        {"id": "m2", "role": "assistant", "content": "收到", "created_at": "2026-01-02"},
    ]
    monkeypatch.setattr("modules.database.session_repo.get_session_repo", lambda: repo)
    history = runner._load_structured_history()
    repo.get_messages_after.assert_called_once_with("s1", after_created_at=None, after_id="", limit=0)
    assert history[0].content == original
    chunks = []

    def respond(messages, max_tokens):
        text = messages[0].content
        assert get_context_controller().count_messages_tokens([messages[0].to_dict()]) + max_tokens <= 416
        assert all(word in text for word in ("权限授予", "撤销", "偏好变更", "硬性约束", "最新决定"))
        if "[user] " in text:
            chunks.append(text.split("[user] ", 1)[1].split("\n[assistant]")[0])
        return _reply("摘要" + "".join(word for word in (middle, tail) if word in text))

    runner.instance.client.chat.side_effect = respond
    recent = ChatMessage("user", "继续", db_id="m3")
    messages = [ChatMessage("system", "系统"), *history, recent]
    assert await runner._maybe_summarize_context(messages, "继续")
    assert len(chunks) > 1 and "".join(chunks) == original
    assert messages[-1] is recent
    assert middle in messages[1].content and tail in messages[1].content
    stored = messages[1].content.split("\n", 1)[1]
    assert stored.startswith("摘要" + middle + tail)
    assert stored.splitlines()[-2:] == [middle + "继续记录", tail]
    runner._persist_context_summary.assert_called_once_with(
        stored, "m2", "2026-01-02", expected_base=("", ""),
        covered=[("m1", "user", original), ("m2", "assistant", "收到")],
    )


@pytest.mark.parametrize("failure", ["blank", "length", "merge", "exception", "budget"])
async def test_map_or_reduce_failure_never_crosses_watermark(runner, monkeypatch, failure):
    if failure == "budget":
        monkeypatch.setattr(ModelRunner, "context_window_size", property(lambda self: 5))

    def respond(messages, max_tokens):
        if "[分段摘要]" in messages[0].content:
            return _reply("" if failure == "merge" else "合并")
        if runner.instance.client.chat.await_count == 2:
            if failure == "exception":
                raise RuntimeError("provider")
            if failure == "blank":
                return _reply(" ")
            if failure == "length":
                return _reply("部分结果", "length")
        return _reply("分段")

    runner.instance.client.chat.side_effect = respond
    messages = [
        ChatMessage("system", "系统"),
        ChatMessage("system", "上次摘要", is_context_summary=True),
        ChatMessage("user", "长消息" * 1300, db_id="m1"),
        ChatMessage("user", "继续", db_id="m2"),
    ]
    monkeypatch.setattr(dialog_memory, "budget_trim", lambda rows: rows[-1:])
    assert not await runner._maybe_summarize_context(messages, "继续")
    assert messages[1].is_context_summary and "上次摘要" in messages[1].content
    runner._persist_context_summary.assert_not_called()
    # 同一工具循环稍后再次触发，临时裁剪出的缺口仍禁止越过。
    messages.extend([ChatMessage("assistant", "工具结果" * 500), ChatMessage("user", "继续")])
    runner._summarize = AsyncMock(return_value="本轮局部摘要")
    assert await runner._maybe_summarize_context(messages, "继续")
    runner._persist_context_summary.assert_not_called()


def test_lifecycle_migration_idempotent(tmp_path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE events(id TEXT PRIMARY KEY, fact TEXT, importance REAL, time TEXT, session_id TEXT)"
        )
        conn.execute("INSERT INTO events VALUES ('legacy','旧事实',0.5,'2020-01-01','s1')")
    store = EventStore(str(db), str(tmp_path / "vec"), str(tmp_path / "ids"))
    for _ in range(2):
        event = store.get_event("legacy")
        assert (event.status, event.superseded_by, event.valid_until) == ("active", "", "")
        store.close()


def test_expiry_is_exclusive_and_in_utc():
    at = datetime(2026, 8, 1, tzinfo=UTC)
    for end in ("2026-08-01", "2026-08-01T08:00:00+08:00", "invalid"):
        assert effective_status(MemoryEvent(valid_until=end), at) == "expired"
    assert effective_status(MemoryEvent(valid_until="2026-08-01T00:00:01Z"), at) == "active"


async def test_top1_excludes_inactive_before_faiss_and_query_retains_provenance(tmp_path, take_over):
    store = EventStore(str(tmp_path / "mem.db"), str(tmp_path / "idx"), str(tmp_path / "map"))
    store._embedding_dim = 2
    owner = "large::primary"
    for i, status in enumerate(["superseded", "revoked", "expired", "active"] * 2):
        event = MemoryEvent(
            id=f"old{i}",
            fact="旧偏好",
            importance=1,
            owner_id=owner,
            status=status,
            superseded_by="new" if status == "superseded" else "",
            valid_until="2020-01-01" if status == "active" else "",
            embedding=[1, 0],
            causal_node_ids=["node"],
            keywords=["偏好"],
        )
        store.save_event(event)
        store.add_embedding(event.id, event.embedding)
    refs = [{"message_id": "m99"}]
    store.save_event(
        MemoryEvent(
            id="new",
            fact="当前偏好",
            owner_id=owner,
            importance=0.3,
            valid_until="2999-01-01",
            session_id="s1",
            task_id="t1",
            source_refs=refs,
            embedding=[0.8, 0.6],
            causal_node_ids=["node"],
            keywords=["偏好"],
        )
    )
    store.add_embedding("new", [0.8, 0.6])
    ret = EventRetrieval(
        store, SimpleNamespace(embed=lambda _: [1, 0]), SimpleNamespace(find_anchor_nodes=lambda *a, **k: [])
    )
    assert [ev.id for ev in await ret.retrieve("偏好", max_results=1)] == ["new"]
    assert [ev.id for ev in await ret.retrieve_mixed({"偏好": 1}, max_results=1)] == ["new"]
    assert [ev.id for ev in store.list_events_by_causal_nodes(["node"], limit=1)] == ["new"]
    assert [ev.id for ev in store.search_by_keywords(["偏好"], limit=1)] == ["new"]
    assert store.get_event("old0").exposure_count == 0
    take_over("event_retrieval", lambda: ret)
    with memory_access_context(MemoryAccessContext("large", "primary", caller_owner_id=owner)):
        current = json.loads(await event_query("偏好", top_k="1", include_inactive="false"))
        history = json.loads(await event_query("偏好", include_inactive=True))
    expected = {
        "event_id": "new",
        "source_refs": refs,
        "session_id": "s1",
        "task_id": "t1",
        "status": "active",
        "superseded_by": "",
        "valid_until": "2999-01-01",
    }
    assert current["count"] == 1
    assert {k: current["events"][0][k] for k in expected} == expected
    all_events = {e["event_id"]: e for e in history["events"]}
    assert all_events["old0"]["superseded_by"] == "new"
    assert all_events["old1"]["status"] == "revoked"
    assert all_events["old3"]["status"] == "expired"
    store.close()


async def test_revocation_invalidates_cached_evidence_and_blocks_stale_writeback(tmp_path):
    import time

    from modules.memory.causal_graph import CausalGraph, CausalNode
    from modules.memory.causal_tree import CausalTree
    from modules.memory.depth_recall import DeepRecallResult, DepthRecallScheduler

    store = EventStore(str(tmp_path / "mem.db"), str(tmp_path / "idx"), str(tmp_path / "map"))
    graph = CausalGraph(db_path=str(tmp_path / "graph.db"))
    node = CausalNode(label="发布")
    graph.save_node(node)
    event_id = store.add_event(fact="可发布", causal_node_ids=[node.id])
    tree = CausalTree(graph, store)
    assert tree.expand_node(node.id).evidence[0].event_id == event_id
    cached = DeepRecallResult(success=True, supporting_events=[store.get_event(event_id)])
    scheduler = DepthRecallScheduler(graph, tree, store)
    scheduler._hot_cache["发布:1:0.2"] = (cached, time.time())
    old = store.get_event(event_id)
    old.status = "revoked"
    store.save_event(old)
    assert not tree.expand_node(node.id).evidence
    graph.find_anchor_nodes = MagicMock(return_value=[])
    assert (await scheduler.deep_recall("发布", min_confidence=0.2)).fallback
    assert not store.link_causal_nodes(event_id, ["other"])
    assert store.get_event(event_id).status == "revoked"
    graph.close()
    store.close()


async def test_nonempty_summary_dropping_revocation_is_repaired_before_commit(runner):
    grant = "允许你在周一发布"
    change = "撤销发布权限，偏好改为中文"
    runner._summarize = AsyncMock(return_value="用户允许发布")
    messages = [
        ChatMessage("system", "系统"),
        ChatMessage("system", grant, is_context_summary=True),
        ChatMessage("user", "记录。" * 900 + change, db_id="m1"),
        ChatMessage("tool", "授予删除权限"),
        ChatMessage("user", "继续", db_id="m2"),
    ]
    assert await runner._maybe_summarize_context(messages, "继续")
    stored, until, _ = runner._persist_context_summary.call_args.args
    assert stored.endswith(grant + "\n" + change) and until == "m1"
    assert "删除" not in stored
    assert messages[1].content.endswith(stored)


async def test_unverifiable_oversized_key_information_cannot_advance(runner):
    runner._summarize = AsyncMock(return_value="只保留部分条款")
    messages = [
        ChatMessage("system", "系统"),
        ChatMessage("user", "\n".join(f"禁止执行{i}号操作" for i in range(200)), db_id="m1"),
        ChatMessage("user", "继续", db_id="m2"),
    ]
    assert not await runner._maybe_summarize_context(messages, "继续")
    runner._persist_context_summary.assert_not_called()
