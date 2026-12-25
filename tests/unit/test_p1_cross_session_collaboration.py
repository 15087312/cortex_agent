"""P1-4 证伪式回归测试：四维身份记忆 + 跨会话/换模型协作连续性与树状隔离。

试图证伪的核心命题：
  1. “将稳定 role_id、持久 instance_id、底层 model_name、task_id/session_id 显式存入记忆后，
      切换底层模型或新开会话窗口，历史合作经验与授权对话线程不会丢失。”
  2. “跨会话延续绝不破坏树状授权边界：主管 B 在新会话仍不能列出/读取/唤醒主管 A 创建的持久实例，
      且 persistence_scope='session' 的临时实例严禁跨会话访问。”
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import modules.database.agent_instance_repo as inst_repo
import modules.database.connection as db_conn
from config.settings import settings
from infra.memory_scope import MemoryAccessContext, memory_access_context
from infra.tool_manager.service_registry import (
    get_capability,
    register_capability,
    unregister_capability,
)
from infra.tool_manager.tools import event_query as eq_mod
from infra.tool_manager.tools import memory_manage as mm_mod
from modules.memory.causal_graph import CausalGraph
from modules.memory.event_reducer import EventReducer
from modules.memory.event_retrieval import EventRetrieval
from modules.memory.event_store import EventStore
from modules.thinking.core.model_runner import ModelRunner


class _FixedEmb:
    dim = 4
    _loaded = True
    _attempted = True

    def _load_model(self) -> bool:
        return True

    def embed(self, text: str):
        t = (text or "").lower()
        if "幂等" in t or "扣款" in t:
            return [0.0, 1.0, 0.0, 0.0]
        return [1.0, 0.0, 0.0, 0.0]


def _restore_cap(name: str, orig) -> None:
    if orig is None:
        unregister_capability(name)
    else:
        register_capability(name, orig)


@pytest.fixture
def collab_env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_BACKGROUND_WORKER", False, raising=False)
    monkeypatch.setattr(db_conn.config, "sqlite_path", str(tmp_path / "collab.db"))
    monkeypatch.setattr(db_conn, "_db_manager", None)
    monkeypatch.setattr(db_conn, "_db_manager_lock", threading.RLock())
    dm = db_conn.get_db_manager()
    dm.initialize()
    monkeypatch.setattr(inst_repo, "get_db_manager", lambda: dm)

    store = EventStore(
        db_path=str(tmp_path / "mem.db"),
        faiss_index_path=str(tmp_path / "mem.faiss"),
        id_map_path=str(tmp_path / "mem.json"),
    )
    store._embedding_dim = 4
    graph = CausalGraph(db_path=str(tmp_path / "causal.db"))
    emb = _FixedEmb()
    ret = EventRetrieval(store=store, embedder=emb, graph=graph)

    orig_ret = get_capability("event_retrieval")
    orig_store = get_capability("event_store")
    orig_graph = get_capability("causal_graph")
    register_capability("event_retrieval", lambda: ret)
    register_capability("event_store", lambda: store)
    register_capability("causal_graph", lambda: graph)

    yield {"dm": dm, "store": store, "graph": graph, "ret": ret, "emb": emb}

    _restore_cap("event_retrieval", orig_ret)
    _restore_cap("event_store", orig_store)
    _restore_cap("causal_graph", orig_graph)
    store.close()
    graph.close()


def _make_runner(*, model_id: str, tier: str, role: str, session_id: str, model_name: str, task_id: str):
    runner = object.__new__(ModelRunner)
    runner.model_id = model_id
    runner.tier = tier
    runner.session_id = session_id
    runner._return_to_session_id = session_id
    runner._task_id = task_id
    runner._origin_task_id = task_id
    runner.identity = SimpleNamespace(
        tier=tier,
        role=role,
        name=role,
        model_id=model_id,
        model_name=model_name,
    )
    runner.manager = None
    runner._thinker = None
    runner.blackboard = None
    runner.workdir = ""
    return runner


async def test_cross_session_and_model_swap_preserves_memory_and_dialog_thread(collab_env):
    """Session 1 用模型 M1 创建持久实例并写入记忆与对话 → Session 2 换模型 M2 完整继承且可审计模型与任务归属。"""
    store = collab_env["store"]
    emb = collab_env["emb"]

    # ── Session 1 (底层模型 deepseek-reasoner) ──
    sup_s1 = _make_runner(
        model_id="supervisor_code_v1",
        tier="supervisor",
        role="code_supervisor",
        session_id="ses_window_1",
        model_name="deepseek-reasoner",
        task_id="task_sprint_1",
    )
    spawn_out = await sup_s1._handle_spawn_agent({"template_key": "code_writer", "count": 1})
    assert "已创建 1 个连续实例" in spawn_out
    listed_s1 = inst_repo.list_instances("ses_window_1", created_by="supervisor_code_v1")
    assert len(listed_s1) == 1
    inst = listed_s1[0]
    inst_id = inst["instance_id"]
    assert inst["role_id"] == "code_writer"
    assert inst["created_by_role"] == "code_supervisor"
    assert inst["persistence_scope"] == "persistent"

    # 在 Session 1 留协作笔记（带 task_id + model_name）
    await sup_s1._handle_talk_to_agent({
        "instance_id": inst_id,
        "message": "支付模块禁止使用浮点金额，必须用 Decimal。",
        "mode": "note",
    })

    # 专家实例在 Session 1 使用 deepseek-chat 写入记忆（四维身份完整落库）
    exp_ctx_s1 = MemoryAccessContext(
        caller_tier="expert",
        caller_model_id=inst_id,
        caller_role="code_writer",
        caller_owner_id=inst["owner_id"],
        caller_instance_id=inst_id,
        session_id="ses_window_1",
        model_name="deepseek-chat",
        task_id="task_sprint_1",
    )
    with memory_access_context(exp_ctx_s1):
        w_out = json.loads(mm_mod.memory_manage(
            action="remember",
            fact="支付模块金额计算统一采用 Decimal 避免精度漂移",
            lesson="涉及金额严禁 float",
            keywords="支付,Decimal",
        ))
    assert w_out["success"] is True
    ev1 = store.get_event(w_out["event_id"])
    store.add_embedding(ev1.id, emb.embed(ev1.fact))
    assert ev1.role_id == "code_writer"
    assert ev1.instance_id == inst_id
    assert ev1.model_name == "deepseek-chat"
    assert ev1.task_id == "task_sprint_1"
    assert ev1.session_id == "ses_window_1"

    # ── Session 2 (新窗口 + 换底层模型 claude-sonnet-4，连上级 model_id 也换成 v2，但 role 稳定) ──
    sup_s2 = _make_runner(
        model_id="supervisor_code_v2",
        tier="supervisor",
        role="code_supervisor",
        session_id="ses_window_2",
        model_name="claude-sonnet-4",
        task_id="task_sprint_2",
    )
    list_text = await sup_s2._handle_list_agents({})
    assert inst_id in list_text

    # 新窗口继续留笔记并查跨会话对话框，验证同一 thread_id 与双任务/双模型追溯
    await sup_s2._handle_talk_to_agent({
        "instance_id": inst_id,
        "message": "本轮重构结算单，延续上一轮 Decimal 约束。",
        "mode": "note",
    })
    inspect_text = await sup_s2._handle_inspect_agent({"instance_id": inst_id})
    assert "支付模块禁止使用浮点金额" in inspect_text
    assert "本轮重构结算单" in inspect_text
    assert "task_sprint_1" in inspect_text and "task_sprint_2" in inspect_text
    assert "deepseek-reasoner" in inspect_text and "claude-sonnet-4" in inspect_text

    msgs = inst_repo.get_messages(inst_id, cross_session=True)
    assert len(msgs) == 2
    assert msgs[0]["thread_id"] == msgs[1]["thread_id"] and msgs[0]["thread_id"].startswith("thread::")

    # 专家实例在 Session 2 换用 gemini-2.5-pro 检索历史记忆，无缝命中 Session 1 沉淀经验
    exp_ctx_s2 = MemoryAccessContext(
        caller_tier="expert",
        caller_model_id=inst_id,
        caller_role="code_writer",
        caller_owner_id=inst["owner_id"],
        caller_instance_id=inst_id,
        session_id="ses_window_2",
        model_name="gemini-2.5-pro",
        task_id="task_sprint_2",
    )
    with memory_access_context(exp_ctx_s2):
        q_out = json.loads(await eq_mod.event_query(query="支付金额"))
    assert q_out["count"] == 1
    assert q_out["events"][0]["role_id"] == "code_writer"
    assert q_out["events"][0]["model_name"] == "deepseek-chat"

    # EventReducer 写入也能显式持久化四维身份
    fake_llm = AsyncMock()
    fake_llm.model_name = "gemini-2.5-pro"
    fake_llm.generate.return_value = json.dumps({
        "events": [{
            "fact": "结算单新增幂等键校验防止重复扣款",
            "lesson": "所有写接口强制幂等",
            "keywords": ["结算单", "幂等"],
            "importance": "high",
            "type": "strategy",
        }]
    }, ensure_ascii=False)
    reducer = EventReducer(model_client=fake_llm, store=store, embedder=emb)
    reduced = await reducer.reduce(
        "ses_window_2",
        "这是一段关于结算单新增幂等键校验防止重复扣款的完整复盘讨论记录，长度超过五十个字符。" * 2,
        owner_id=inst["owner_id"],
        role_id="code_writer",
        instance_id=inst_id,
        model_name="gemini-2.5-pro",
        task_id="task_sprint_2",
    )
    assert len(reduced) == 1
    ev2 = store.get_event(reduced[0].id)
    assert (ev2.role_id, ev2.instance_id, ev2.model_name, ev2.task_id) == (
        "code_writer", inst_id, "gemini-2.5-pro", "task_sprint_2"
    )
    by_role = store.list_events_by_identity(role_id="code_writer", owner_ids=(inst["owner_id"],))
    assert {e.model_name for e in by_role} == {"deepseek-chat", "gemini-2.5-pro"}


async def test_cross_session_respects_tree_isolation_and_session_only_scope(collab_env):
    """反例：同级主管 B 跨会话无权访问主管 A 的持久实例；session 级实例禁止跨会话访问。"""
    sup_a = _make_runner(
        model_id="sup_a",
        tier="supervisor",
        role="code_supervisor",
        session_id="ses_1",
        model_name="m1",
        task_id="t1",
    )
    await sup_a._handle_spawn_agent({"template_key": "code_writer", "count": 1, "persistence_scope": "persistent"})
    await sup_a._handle_spawn_agent({"template_key": "tester", "count": 1, "persistence_scope": "session"})

    all_a = inst_repo.list_instances("ses_1", created_by="sup_a")
    persist_inst = next(i for i in all_a if i["persistence_scope"] == "persistent")
    session_inst = next(i for i in all_a if i["persistence_scope"] == "session")

    # 1. 同级另一个主管（不同 role & model_id）在 ses_2 既看不到也不能 inspect/talk
    sup_b = _make_runner(
        model_id="sup_b",
        tier="supervisor",
        role="query_supervisor",
        session_id="ses_2",
        model_name="m2",
        task_id="t2",
    )
    assert persist_inst["instance_id"] not in await sup_b._handle_list_agents({})
    denied_inspect = await sup_b._handle_inspect_agent({"instance_id": persist_inst["instance_id"]})
    assert "拒绝访问" in denied_inspect
    denied_talk = await sup_b._handle_talk_to_agent({
        "instance_id": persist_inst["instance_id"], "message": "越权探测", "mode": "note",
    })
    assert "拒绝访问" in denied_talk

    # 2. 同会话内同角色多开的另一个主管（sup_a_sibling）也绝不能劫持 sup_a 的实例
    sup_a_sibling = _make_runner(
        model_id="sup_a_sibling",
        tier="supervisor",
        role="code_supervisor",
        session_id="ses_1",
        model_name="m1",
        task_id="t1",
    )
    assert persist_inst["instance_id"] not in await sup_a_sibling._handle_list_agents({})
    denied_sibling = await sup_a_sibling._handle_inspect_agent({"instance_id": persist_inst["instance_id"]})
    assert "拒绝访问" in denied_sibling

    # 3. 原主管 A 在新会话 ses_2 试图访问 session 级临时实例 → 必须被拒绝
    sup_a_s2 = _make_runner(
        model_id="sup_a",
        tier="supervisor",
        role="code_supervisor",
        session_id="ses_2",
        model_name="m2",
        task_id="t2",
    )
    denied_temp = await sup_a_s2._handle_inspect_agent({"instance_id": session_inst["instance_id"]})
    assert "拒绝访问" in denied_temp and "仅限原会话" in denied_temp
