"""P0 证伪式安全回归测试：服务端强制记忆访问权限闭环。

试图证伪的核心命题：
  “任何非授权调用者都无法通过 event_query / deep_recall / memory_manage、
   空参数、通配符绕过、热缓存复用、多线程 ContextVar 串台、nocheck 模式或
   桌宠路径读取或投毒他人记忆。”

全部走真实 EventStore + 真实 FAISS + 真实 CausalGraph + 真实 ToolSecurityGate +
真实 CombinedToolExecutor + 真实 SQLite agent_instance_repo，零失真安全 Mock。
"""
from __future__ import annotations

import concurrent.futures
import json
from unittest.mock import MagicMock

import pytest

from config.settings import settings
from infra.mcp.combined_provider import CombinedToolExecutor
from infra.mcp.types import ToolCallRequest
from infra.memory_scope import MemoryAccessContext, memory_access_context
from infra.tool_manager.service_registry import (
    get_capability,
    register_capability,
    unregister_capability,
)
from infra.tool_manager.tools import event_query as eq_mod
from infra.tool_manager.tools import memory_manage as mm_mod
from modules.database.agent_instance_repo import create_instance
from modules.database.connection import DatabaseConfig, DatabaseManager
from modules.memory.causal_graph import CausalEdge, CausalGraph, CausalNode
from modules.memory.depth_recall import DepthRecallScheduler
from modules.memory.event_retrieval import EventRetrieval
from modules.memory.event_store import EventStore, MemoryEvent
from modules.security_system.tool_security_gate import ToolSecurityGate
from modules.thinking.probes import probe_tools


class _UnitEmbedder:
    """确定性单位向量嵌入器，确保所有事件都通过 0.30 语义门槛，只测试权限边界。"""

    dim = 4
    _loaded = True
    _attempted = True

    def _load_model(self) -> bool:
        return True

    def embed(self, text: str):
        return [1.0, 0.0, 0.0, 0.0]


def _restore_cap(name: str, orig) -> None:
    if orig is None:
        unregister_capability(name)
    else:
        register_capability(name, orig)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """隔离 SQLite/FAISS/CausalGraph/AgentInstanceDB 环境。"""
    monkeypatch.setattr(settings, "EMBEDDING_BACKGROUND_WORKER", False, raising=False)
    monkeypatch.setattr(settings, "EXECUTION_MODE", "edit", raising=False)

    # 独立数据库给 agent_instance_repo（走真实 SQLAlchemy 表与树状归属查询）
    import threading
    import modules.database.connection as db_conn
    monkeypatch.setattr(db_conn.config, "sqlite_path", str(tmp_path / "app.db"))
    monkeypatch.setattr(db_conn, "_db_manager", None)
    monkeypatch.setattr(db_conn, "_db_manager_lock", threading.RLock())
    db = db_conn.get_db_manager()
    db.initialize()
    monkeypatch.setattr("modules.database.agent_instance_repo.get_db_manager", lambda: db)

    store = EventStore(
        db_path=str(tmp_path / "mem.db"),
        faiss_index_path=str(tmp_path / "mem.faiss"),
        id_map_path=str(tmp_path / "mem.json"),
    )
    store._embedding_dim = 4
    graph = CausalGraph(db_path=str(tmp_path / "causal.db"))
    embedder = _UnitEmbedder()
    retrieval = EventRetrieval(store=store, embedder=embedder, graph=graph)

    # 构造树状实例：主管 A 创建专家 A1，主管 B 创建专家 B1
    inst_a1 = create_instance(
        session_id="ses_1",
        template_key="code_writer",
        tier="expert",
        role="code_writer",
        base_name="实现专家",
        base_prefix="code_writer",
        created_by="supervisor_a",
    )
    inst_b1 = create_instance(
        session_id="ses_1",
        template_key="tester",
        tier="expert",
        role="tester",
        base_name="测试专家",
        base_prefix="tester",
        created_by="supervisor_b",
    )

    # 写入多租户事件（含历史 legacy 别名与 shared 记录）
    seed_events = [
        ("ev_large", "总指挥机密预算上限 500 万", "large::large_primary", ["机密", "预算"]),
        ("ev_large_legacy", "总指挥旧版历史备忘录", "large_primary", ["机密", "备忘"]),
        ("ev_shared", "历史未归属 shared 记录", "shared", ["公共"]),
        ("ev_sup_a", "主管 A 的架构评审笔记", "supervisor::supervisor_a", ["架构"]),
        ("ev_sup_b", "主管 B 的私密排期方案", "supervisor::supervisor_b", ["排期"]),
        ("ev_exp_a1", "专家 A1 的代码修复记录", inst_a1["owner_id"], ["代码修复"]),
        ("ev_exp_b1", "专家 B1 的渗透测试报告", inst_b1["owner_id"], ["渗透测试"]),
    ]
    for eid, fact, owner, kws in seed_events:
        store.save_event(MemoryEvent(id=eid, fact=fact, importance=0.9, owner_id=owner, keywords=kws))
        store.add_embedding(eid, [1.0, 0.0, 0.0, 0.0])

    orig_ret = get_capability("event_retrieval")
    orig_store = get_capability("event_store")
    orig_graph = get_capability("causal_graph")
    register_capability("event_retrieval", lambda: retrieval)
    register_capability("event_store", lambda: store)
    register_capability("causal_graph", lambda: graph)

    yield {
        "store": store,
        "graph": graph,
        "retrieval": retrieval,
        "embedder": embedder,
        "inst_a1": inst_a1,
        "inst_b1": inst_b1,
        "db": db,
    }

    _restore_cap("event_retrieval", orig_ret)
    _restore_cap("event_store", orig_store)
    _restore_cap("causal_graph", orig_graph)
    store.close()
    graph.close()


# ── 1. Expert 严格隔离（反例：空参数 / '*' / 伪造 owner / 模糊全局词 / 逗号绕过）──

@pytest.mark.parametrize(
    "bad_owner",
    [
        "*",
        "large::large_primary",
        "supervisor::supervisor_a",
        "expert::tester_001",
        "shared",
        "all",
        "global",
        "large::*",
        "expert::code_writer_001,large::large_primary",
    ],
)
async def test_expert_cannot_escape_isolation_via_gate_or_tool(env, bad_owner):
    """证伪：任何越权 owner_id 变体都会被 ToolSecurityGate 与 event_query 双层拦截。"""
    gate = ToolSecurityGate(lite_model=None)
    allowed, _ = await gate.check(
        tool_name="event_query",
        tool_params={"query": "机密", "owner_id": bad_owner},
        caller_tier="expert",
        caller_model_id=env["inst_a1"]["instance_id"],
        caller_role="code_writer",
        session_id="ses_1",
    )
    assert allowed is False

    exp_ctx = MemoryAccessContext(
        caller_tier="expert",
        caller_model_id=env["inst_a1"]["instance_id"],
        caller_role="code_writer",
        caller_owner_id=env["inst_a1"]["owner_id"],
        session_id="ses_1",
    )
    with memory_access_context(exp_ctx):
        res = json.loads(await eq_mod.event_query(query="机密", owner_id=bad_owner))
    assert res.get("denied") is True
    assert res["count"] == 0


async def test_expert_empty_owner_only_reads_self(env):
    """Expert 留空 owner_id 只能读到自己，绝不读到 large / supervisor / shared / 其他 expert。"""
    exp_ctx = MemoryAccessContext(
        caller_tier="expert",
        caller_model_id=env["inst_a1"]["instance_id"],
        caller_role="code_writer",
        caller_owner_id=env["inst_a1"]["owner_id"],
        session_id="ses_1",
    )
    with memory_access_context(exp_ctx):
        res = json.loads(await eq_mod.event_query(query="机密", owner_id=""))
    facts = [e["fact"] for e in res["events"]]
    assert facts == ["专家 A1 的代码修复记录"]


# ── 2. Supervisor 树状归属隔离 ─────────────────────────────────────────────

async def test_supervisor_default_self_and_owned_subordinate_only(env):
    """主管默认只看自己；显式指定自己创建的下级可跨身份；总指挥/同级主管/他人下级/'*' 全部拒绝。"""
    sup_ctx = MemoryAccessContext(
        caller_tier="supervisor",
        caller_model_id="supervisor_a",
        caller_role="code_supervisor",
        caller_owner_id="supervisor::supervisor_a",
        session_id="ses_1",
    )
    with memory_access_context(sup_ctx):
        # 默认仅自己
        self_res = json.loads(await eq_mod.event_query(query="任何", owner_id=""))
        assert [e["fact"] for e in self_res["events"]] == ["主管 A 的架构评审笔记"]

        # 显式查自己创建的下级（支持 owner_id 或 instance_id）
        sub_res = json.loads(await eq_mod.event_query(query="任何", owner_id=env["inst_a1"]["owner_id"]))
        assert [e["fact"] for e in sub_res["events"]] == ["专家 A1 的代码修复记录"]

        sub_by_id = json.loads(await eq_mod.event_query(query="任何", owner_id=env["inst_a1"]["instance_id"]))
        assert [e["fact"] for e in sub_by_id["events"]] == ["专家 A1 的代码修复记录"]

        # 禁止全局 '*' / 总指挥 / 同级主管 / 他人下级 / shared
        for forbidden in ("*", "large::large_primary", "supervisor::supervisor_b", env["inst_b1"]["owner_id"], "shared"):
            denied = json.loads(await eq_mod.event_query(query="任何", owner_id=forbidden))
            assert denied.get("denied") is True, f"主管不应被允许查询 {forbidden}"
            assert denied["count"] == 0


# ── 3. Large 总指挥：默认仅自身，显式 '*' 全局，显式目标精准查 ──────────────

async def test_large_default_self_explicit_star_global_and_target(env):
    large_ctx = MemoryAccessContext(
        caller_tier="large",
        caller_model_id="large_primary",
        caller_role="orchestrator",
        caller_owner_id="large::large_primary",
        session_id="ses_1",
    )
    with memory_access_context(large_ctx):
        # 留空只返回自身（含自身历史别名 large_primary），不含 expert / supervisor / shared
        self_res = json.loads(await eq_mod.event_query(query="任何", owner_id=""))
        self_facts = {e["fact"] for e in self_res["events"]}
        assert self_facts == {"总指挥机密预算上限 500 万", "总指挥旧版历史备忘录"}

        # 显式 '*' 返回全部 7 条
        global_res = json.loads(await eq_mod.event_query(query="任何", owner_id="*"))
        assert global_res["count"] == 7

        # 显式查指定目标
        tgt_res = json.loads(await eq_mod.event_query(query="任何", owner_id=env["inst_b1"]["owner_id"]))
        assert [e["fact"] for e in tgt_res["events"]] == ["专家 B1 的渗透测试报告"]

        # 显式查历史 shared
        shared_res = json.loads(await eq_mod.event_query(query="任何", owner_id="shared"))
        assert [e["fact"] for e in shared_res["events"]] == ["历史未归属 shared 记录"]


# ── 4. nocheck 模式下记忆身份硬边界仍然生效 ─────────────────────────────────

async def test_memory_boundary_holds_even_in_nocheck_mode(env, monkeypatch):
    """记忆身份隔离是租户边界（与工作区围栏同级），即使 nocheck 模式也不得豁免。"""
    monkeypatch.setattr(settings, "EXECUTION_MODE", "nocheck", raising=False)
    gate = ToolSecurityGate(lite_model=None)
    allowed, _ = await gate.check(
        tool_name="event_query",
        tool_params={"query": "预算", "owner_id": "*"},
        caller_tier="expert",
        caller_model_id=env["inst_a1"]["instance_id"],
        caller_role="code_writer",
        session_id="ses_1",
    )
    assert allowed is False


# ── 5. memory_manage 防止跨身份投毒与跨界 scope ────────────────────────────

def test_memory_manage_blocks_cross_owner_poisoning_and_scope_escape(env):
    exp_ctx = MemoryAccessContext(
        caller_tier="expert",
        caller_model_id=env["inst_a1"]["instance_id"],
        caller_role="code_writer",
        caller_owner_id=env["inst_a1"]["owner_id"],
        session_id="ses_1",
    )
    with memory_access_context(exp_ctx):
        # 试图向总指挥或通配符写入 → 拒绝
        for spoof in ("large::large_primary", "*", "shared", env["inst_b1"]["owner_id"]):
            res = json.loads(mm_mod.memory_manage(action="remember", fact="投毒记忆", owner_id=spoof))
            assert res.get("denied") is True
        # 试图切入桌宠私有库 → 拒绝
        pet_res = json.loads(mm_mod.memory_manage(action="remember", fact="越界桌宠", scope="pet"))
        assert pet_res.get("denied") is True
        # 合法写入自身 → 强制落盘规范 owner_id
        ok = json.loads(mm_mod.memory_manage(action="remember", fact="专家自己的新经验"))
        assert ok["success"] is True
        assert ok["owner_id"] == env["inst_a1"]["owner_id"]


# ── 6. deep_recall 权限隔离与防热缓存跨租户泄露 ─────────────────────────────

async def test_deep_recall_isolation_and_hot_cache_separation(env, monkeypatch):
    """Large 预热全局热缓存后，Expert 调用同 query 绝不能命中 Large 的缓存或佐证事件。"""
    graph = env["graph"]
    store = env["store"]
    n1 = CausalNode(label="预算超支", node_type="cause", keywords=["预算"])
    n2 = CausalNode(label="项目叫停", node_type="effect", keywords=["叫停"])
    graph.save_node(n1)
    graph.save_node(n2)
    graph.save_edge(CausalEdge(from_id=n1.id, to_id=n2.id, relation="causes", confidence=0.9))

    ev_large = store.get_event("ev_large")
    ev_large.causal_node_ids = [n1.id, n2.id]
    store.save_event(ev_large)

    sched = DepthRecallScheduler(graph=graph, store=store, retrieval=env["retrieval"])
    # 1. Large 显式全局检索，写入热缓存
    large_res = await sched.deep_recall("为什么项目叫停", allow_global=True)
    assert large_res.success is True
    assert any(ev.id == "ev_large" for ev in large_res.supporting_events)

    # 2. Expert 同查询（仅限自身 owner_ids）不得命中 Large 热缓存，且应回退无结果
    exp_res = await sched.deep_recall("为什么项目叫停", owner_ids=(env["inst_a1"]["owner_id"],))
    assert exp_res.fallback is True
    assert exp_res.supporting_events == []

    # 3. 经 probe_tools.deep_recall 入口：无上下文 fail-closed；Expert 传 '*' 被拒
    assert probe_tools.deep_recall("为什么项目叫停").get("denied") is True
    exp_ctx = MemoryAccessContext(
        caller_tier="expert",
        caller_model_id=env["inst_a1"]["instance_id"],
        caller_owner_id=env["inst_a1"]["owner_id"],
        session_id="ses_1",
    )
    with memory_access_context(exp_ctx):
        assert probe_tools.deep_recall("为什么项目叫停", owner_id="*").get("denied") is True


# ── 7. CombinedToolExecutor 多线程并发 ContextVar 隔离 ─────────────────────

def test_combined_executor_concurrent_contextvar_isolation(env):
    """并发多线程执行 event_query（Large 全局 vs Expert 隔离），验证 ContextVar 零串台。"""
    executor = CombinedToolExecutor(MagicMock(get_tool=lambda name: None))

    def _run_large():
        req = ToolCallRequest(
            tool_name="event_query",
            params={"query": "机密", "owner_id": "*"},
            caller_role="large",
            caller_model_id="large_primary",
            source="model_runner",
        )
        res = executor.execute(req)
        assert res.success
        return json.loads(res.result)

    def _run_expert():
        req = ToolCallRequest(
            tool_name="event_query",
            params={"query": "机密", "owner_id": ""},
            caller_role="expert",
            caller_model_id=env["inst_a1"]["instance_id"],
            source="model_runner",
        )
        res = executor.execute(req)
        assert res.success
        return json.loads(res.result)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        f_large = [pool.submit(_run_large) for _ in range(6)]
        f_expert = [pool.submit(_run_expert) for _ in range(6)]
        for f in f_large:
            assert f.result()["count"] == 7
        for f in f_expert:
            payload = f.result()
            assert [e["fact"] for e in payload["events"]] == ["专家 A1 的代码修复记录"]


# ── 8. Pet 角色调用 event_query 绝不触碰主对话记忆库 ────────────────────────

async def test_pet_event_query_isolated_from_global_memory(env, tmp_path):
    pet_store_db = EventStore(
        db_path=str(tmp_path / "pet.db"),
        faiss_index_path=str(tmp_path / "pet.faiss"),
        id_map_path=str(tmp_path / "pet.json"),
    )
    pet_store_db._embedding_dim = 4
    pet_store_db.save_event(MemoryEvent(id="p1", fact="桌宠专属记忆：主人爱喝乌龙茶", importance=0.8, owner_id="pet:3"))
    pet_store_db.add_embedding("p1", [1.0, 0.0, 0.0, 0.0])
    pet_ret = EventRetrieval(store=pet_store_db, embedder=env["embedder"])

    bank = MagicMock()
    bank.retrieval.return_value = pet_ret
    bank.store.return_value = pet_store_db
    pet_store_cap = MagicMock()
    pet_store_cap.get_active_persona_id.return_value = 3

    orig_bank = get_capability("pet_memory_bank")
    orig_pet = get_capability("pet_store")
    register_capability("pet_memory_bank", lambda: bank)
    register_capability("pet_store", lambda: pet_store_cap)
    try:
        pet_ctx = MemoryAccessContext(caller_tier="pet", caller_model_id="pet:3", caller_role="pet", scope="pet")
        with memory_access_context(pet_ctx):
            res = json.loads(await eq_mod.event_query(query="机密", owner_id=""))
            assert [e["fact"] for e in res["events"]] == ["桌宠专属记忆：主人爱喝乌龙茶"]
            denied = json.loads(await eq_mod.event_query(query="机密", owner_id="large::large_primary"))
            assert denied.get("denied") is True
            denied_star = json.loads(await eq_mod.event_query(query="机密", owner_id="*"))
            assert denied_star.get("denied") is True
    finally:
        _restore_cap("pet_memory_bank", orig_bank)
        _restore_cap("pet_store", orig_pet)
        pet_store_db.close()
