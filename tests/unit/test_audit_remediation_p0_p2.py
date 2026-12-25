"""针对外部深挖报告已核实 P0/P1/P2 缺陷的证伪式回归测试。"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


# ── 1. 记忆系统 P0/P1/P2 ──────────────────────────────────────────────


def test_embedding_default_dim_matches_minilm():
    from modules.memory.embedding import EmbeddingEngine
    eng = EmbeddingEngine()
    assert eng.dim == 384


@pytest.mark.asyncio
async def test_event_retrieval_owner_aliases_and_include_shared(tmp_path):
    from modules.memory.event_retrieval import EventRetrieval
    from modules.memory.event_store import EventStore, MemoryEvent

    store = EventStore(db_path=str(tmp_path / "ev.db"), faiss_index_path=str(tmp_path / "ev.idx"), id_map_path=str(tmp_path / "ev.json"))
    e_name = MemoryEvent(id="ev_name_1", fact="总指挥显示名写入的记忆", owner_id="总指挥", importance=0.8)
    e_canon = MemoryEvent(id="ev_canon_1", fact="规范 ID 写入的记忆", owner_id="large::large_primary", importance=0.8)
    e_shared = MemoryEvent(id="ev_shared_1", fact="公共共享记忆", owner_id="shared", importance=0.8)
    e_other = MemoryEvent(id="ev_other_1", fact="他人私有记忆", owner_id="expert::other", importance=0.8)
    for ev in (e_name, e_canon, e_shared, e_other):
        store.save_event(ev)

    r = EventRetrieval(store=store)
    r._embedder = SimpleNamespace(embed=lambda q: [1.0, 0.0])
    r._vector_search = AsyncMock(return_value=[(e_name, 0.9), (e_canon, 0.88), (e_shared, 0.85), (e_other, 0.95)])
    r._causal_search = MagicMock(return_value=[])

    # 默认 include_shared=False：严禁放行 shared 和他人
    strict = await r.retrieve("q", owner_id="large::large_primary", threshold=0.0)
    assert [e.id for e in strict] == ["ev_canon_1"]

    # 等价别名 + include_shared=True：同时命中显示名、规范 ID 与 shared，仍严格拦截他人
    merged = await r.retrieve(
        "q",
        owner_id=["总指挥", "large::large_primary"],
        include_shared=True,
        threshold=0.0,
    )
    assert {e.id for e in merged} == {"ev_name_1", "ev_canon_1", "ev_shared_1"}
    assert all(e.id != "ev_other_1" for e in merged)

    # retrieve_mixed 同样遵循别名与 include_shared
    mixed = await r.retrieve_mixed(
        {"主题": 1.0},
        owner_id=["总指挥", "large::large_primary"],
        include_shared=True,
        threshold=0.0,
    )
    assert {e.id for e in mixed} == {"ev_name_1", "ev_canon_1", "ev_shared_1"}


@pytest.mark.asyncio
async def test_risk_recall_supports_owner_aliases_without_cross_owner_or_shared():
    from modules.thinking.risk.contracts import RiskSettingsModel
    from modules.thinking.risk.recall import RiskMemoryRecaller

    ev_disp = SimpleNamespace(id="e_disp", owner_id="架构主管", type="fact", time="2026-12-01", fact="显示名记忆", lesson="", source="session", metadata={})
    ev_canon = SimpleNamespace(id="e_canon", owner_id="supervisor::arch", type="fact", time="2026-12-01", fact="规范名记忆", lesson="", source="session", metadata={})
    ev_shared = SimpleNamespace(id="e_shared", owner_id="shared", type="fact", time="2026-12-01", fact="共享记忆", lesson="", source="session", metadata={})
    ev_other = SimpleNamespace(id="e_other", owner_id="主管乙", type="fact", time="2026-12-01", fact="他人记忆", lesson="", source="session", metadata={})
    by_owner = {
        "supervisor::arch": [ev_canon, ev_shared, ev_other],
        "架构主管": [ev_disp],
    }

    class _Ret:
        async def retrieve(self, *, query, max_results, threshold, owner_id=None):
            return list(by_owner.get(owner_id, []))

    cfg = RiskSettingsModel(recall_candidates=10, recall_items=5, memory_tokens=512, deep_recall="off")
    rec = await RiskMemoryRecaller(cfg, retriever=_Ret()).recall_for_owner(
        owner_id="supervisor::arch",
        owner_aliases=("架构主管", "shared"),  # shared 必须被显式拒绝
        query="架构",
        round_no=1,
    )
    assert "规范名记忆" in rec.formatted_text
    assert "显示名记忆" in rec.formatted_text
    assert "共享记忆" not in rec.formatted_text
    assert "他人记忆" not in rec.formatted_text


def test_causal_tree_excludes_prevents_correlation_and_intersects_compare_lateral(tmp_path):
    from modules.memory.causal_graph import CausalEdge, CausalGraph, CausalNode
    from modules.memory.causal_tree import CausalTree

    g = CausalGraph(db_path=str(tmp_path / "causal.db"))
    n_shared = CausalNode(id="shared", label="共享根因")
    n_only_a = CausalNode(id="only_a", label="仅A因子")
    n_only_b = CausalNode(id="only_b", label="仅B因子")
    n_prev = CausalNode(id="prev", label="阻断措施")
    n_corr = CausalNode(id="corr", label="无关共现")
    n_a = CausalNode(id="a", label="结果A")
    n_b = CausalNode(id="b", label="结果B")
    for n in (n_shared, n_only_a, n_only_b, n_prev, n_corr, n_a, n_b):
        g.save_node(n)

    g.save_edge(CausalEdge(id="e1", from_id="shared", to_id="a", relation="causes", edge_type="causal", confidence=0.8))
    g.save_edge(CausalEdge(id="e2", from_id="only_a", to_id="a", relation="causes", edge_type="causal", confidence=0.8))
    g.save_edge(CausalEdge(id="e3", from_id="shared", to_id="b", relation="causes", edge_type="causal", confidence=0.8))
    g.save_edge(CausalEdge(id="e4", from_id="only_b", to_id="b", relation="causes", edge_type="causal", confidence=0.8))
    g.save_edge(CausalEdge(id="e5", from_id="prev", to_id="a", relation="prevents", edge_type="causal", confidence=0.9))
    g.save_edge(CausalEdge(id="e6", from_id="corr", to_id="a", relation="causes", edge_type="correlation", confidence=0.9))

    # 原始图查询默认仍返回全部边；causal_only=True 排除 prevents 与 correlation
    all_preds = {n.id for n in g.get_predecessors("a")}
    causal_preds = {n.id for n in g.get_predecessors("a", causal_only=True)}
    assert {"prev", "corr"}.issubset(all_preds)
    assert "prev" not in causal_preds and "corr" not in causal_preds

    tree = CausalTree(g)
    shared = tree.compare_lateral(["a", "b"])
    assert shared == ["共享根因"]
    assert tree.compare_lateral([]) == []


def test_depth_recall_incremental_update_respects_daily_confidence_cap(tmp_path):
    from modules.memory.causal_graph import CausalGraph, CausalNode
    from modules.memory.depth_recall import DeepRecallResult, DepthRecallScheduler
    from modules.memory.event_store import EventStore, MemoryEvent

    g = CausalGraph(db_path=str(tmp_path / "c.db"))
    store = EventStore(db_path=str(tmp_path / "e.db"), faiss_index_path=str(tmp_path / "e.idx"), id_map_path=str(tmp_path / "e.json"))
    anchor = CausalNode(id="anc", label="缓存雪崩", keywords=["缓存"], confidence=0.5)
    g.save_node(anchor)
    sched = DepthRecallScheduler(graph=g, store=store)
    res = DeepRecallResult(anchor=anchor, supporting_events=[], causal_chains=[], shared_factors=[], success=True)

    # 连续触发 40 次增量更新：受 daily_cap=0.2 约束，不得一路涨到 0.90/0.99
    for _ in range(40):
        sched._incremental_update(res, {"anc"})
    final_node = g.get_node("anc")
    assert final_node is not None
    assert final_node.confidence <= 0.701, f"anchor confidence bypassed daily cap: {final_node.confidence}"


# ── 2. 安全门控与风险分级 P1 ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_security_gate_nocheck_extreme_danger_unknown_tool_and_ttl(monkeypatch):
    from config.settings import settings
    from modules.security_system.tool_security_gate import ToolSecurityGate
    import infra.tool_manager.tools  # noqa: F401
    from infra.tool_manager.tool_registry import ToolRegistry
    from infra.tool_manager.tools import exec_command as ec_mod

    gate = ToolSecurityGate(lite_model=None)
    orig_mode = getattr(settings, "EXECUTION_MODE", "edit")
    monkeypatch.setattr("modules.security_system.tool_permission_controller.ToolPermissionController.check_execution_permission", lambda *a, **k: (True, ""))
    try:
        # 1) nocheck 下极端危险命令依然硬阻断
        object.__setattr__(settings, "EXECUTION_MODE", "nocheck")
        ok, reason = await gate.check("exec_command", {"command": "rm -rf /"}, "large", "m1")
        assert ok is False and ("危险" in reason or "阻断" in reason or "拦截" in reason)

        # 2) run_command 函数体自身也拦截极端危险命令
        rc_res = ec_mod.run_command("rm -rf /")
        assert rc_res.get("blocked") is True

        # 3) 未知未注册工具 fail-closed（按 HIGH 处理：yolo 无 LLM 拒绝）
        object.__setattr__(settings, "EXECUTION_MODE", "yolo")
        ok_unk, _ = await gate.check("totally_unknown_tool_xyz", {}, "large", "m1")
        assert ok_unk is False

        # 4) 风险分级升级验证
        assert ToolRegistry.get_tool("create_skill").risk_level == "MEDIUM"
        assert ToolRegistry.get_tool("open_app").risk_level == "MEDIUM"
        assert ToolRegistry.get_tool("open_app").category == "mutation"
        assert ToolRegistry.get_tool("mcp_register_server").risk_level == "HIGH"
        assert ToolRegistry.get_tool("mcp_replace_server").risk_level == "HIGH"

        # 5) mcp_call_tool 透传 destructiveHint=True -> 升为 HIGH（yolo 无 LLM 拒绝）
        fake_tool = SimpleNamespace(name="nuke_db", description="drop all", input_schema={}, annotations={"destructiveHint": True})
        fake_mgr = SimpleNamespace(get_all_tools=lambda: {"nuke_db": fake_tool})
        monkeypatch.setattr("infra.mcp.factory.get_server_manager", lambda: fake_mgr)
        ok_mcp, _ = await gate.check("mcp_call_tool", {"tool": "nuke_db", "params": "{}"}, "large", "m1")
        assert ok_mcp is False

        # 6) 审批缓存 TTL 过期后重新触发审查
        calls = 0
        async def _fake_review(*a, **k):
            nonlocal calls
            calls += 1
            return (True, "ok")
        gate._cache_ttl_s = 0.05
        object.__setattr__(settings, "EXECUTION_MODE", "control")
        monkeypatch.setattr(gate, "_check_user_review", _fake_review)
        assert (await gate.check("git_add", {"path": "a.py"}, "large", "m1"))[0] is True
        assert (await gate.check("git_add", {"path": "a.py"}, "large", "m1"))[0] is True
        assert calls == 1
        time.sleep(0.08)
        assert (await gate.check("git_add", {"path": "a.py"}, "large", "m1"))[0] is True
        assert calls == 2
    finally:
        object.__setattr__(settings, "EXECUTION_MODE", orig_mode)


# ── 3. 可靠性与 3 个实锤 Bug P1/P2 ───────────────────────────────────


def test_checkpoint_cas_single_winner_and_prune_preserves_suspended(tmp_path):
    from modules.thinking.core.workflow_checkpoint import CheckpointStatus, WorkflowCheckpointManager

    mgr1 = WorkflowCheckpointManager(base_dir=tmp_path)
    mgr2 = WorkflowCheckpointManager(base_dir=tmp_path)
    cp = mgr1.suspend("s_cas", "m1", "node_a", {"step": 1}, "dlg_cas")

    # 预热两个实例缓存，模拟多进程同时持旧 SUSPENDED 快照抢占唤醒
    assert mgr2.get_checkpoint(cp.checkpoint_id).status == CheckpointStatus.SUSPENDED
    r1 = mgr1.resume("dlg_cas", {"ans": "first"})
    r2 = mgr2.resume("dlg_cas", {"ans": "second"})
    assert r1 is not None and r2 is None

    # prune_expired 默认保护超 TTL 的 SUSPENDED 任务，但删除超 TTL 的 ACTIVE 任务
    cp_act = mgr1.save_checkpoint("s_act", "m1", "n1", {"v": 1}, status=CheckpointStatus.ACTIVE)
    cp_sus = mgr1.suspend("s_sus", "m1", "n1", {"v": 2}, "dlg_keep")
    old_ts = time.time() - 7200
    conn = mgr1._connect()
    try:
        conn.execute("UPDATE workflow_checkpoints SET updated_at = ?", (old_ts,))
    finally:
        conn.close()
    for k in (cp_act.checkpoint_id, cp_sus.checkpoint_id):
        if k in mgr1._memory_cache:
            mgr1._memory_cache[k].updated_at = old_ts

    deleted = mgr1.prune_expired(ttl_seconds=3600)
    assert deleted >= 1
    assert mgr1.get_checkpoint(cp_act.checkpoint_id) is None
    assert mgr1.get_checkpoint(cp_sus.checkpoint_id) is not None


def test_blackboard_new_entries_past_maxlen_and_delegations_hard_cap():
    from modules.thinking.cognition.blackboard import CognitiveBlackboard

    bb = CognitiveBlackboard(session_id="s_bb", turn_id="t_bb")
    for i in range(500):
        bb.write_thought("m1", "large", f"msg-{i}", round_num=i)
    first = bb.new_entries()
    assert len(first) == 500
    assert bb.new_entries() == []

    # 满 500 挤出旧条目后再写入 5 条：必须返回这 5 条，不得恒返空
    for i in range(500, 505):
        bb.write_thought("m1", "large", f"msg-{i}", round_num=i)
    tail = bb.new_entries()
    assert [e["content"] for e in tail] == [f"msg-{i}" for i in range(500, 505)]

    # 全 running 委托超过 2 * MAX_DELEGATIONS 硬上限时必须截断防泄漏
    for i in range(bb.MAX_DELEGATIONS * 2 + 25):
        bb.write_delegation("expert", f"task-{i}", caller_model_id="m1", target_tier="expert")
    assert len(bb.delegations) <= bb.MAX_DELEGATIONS * 2


@pytest.mark.asyncio
async def test_sse_stream_subscribes_before_replay_and_dedups_by_seq(monkeypatch):
    """证伪：_stream_sse 必须先完成 subscribe_stream 再查 DB 补发，并对已补发 seq 去重、新 seq 不丢。"""
    from modules.database import session_events as se_mod
    from modules.thinking import api_stream

    order = []
    q = asyncio.Queue()

    class _FakeCM:
        def subscribe_stream(self, sid):
            order.append("subscribe")
            return q

        def unsubscribe_stream(self, sid, sq):
            order.append("unsubscribe")

        def has_active_export(self, sid):
            return False

    class _FakeRepo:
        def list_events(self, sid, *, after_seq, limit):
            order.append("list_events")
            # 模拟补发与订阅并发：补发已涵盖 seq=2，同时队列里提前收到重复 seq=2 和新 seq=3
            q.put_nowait({"type": "message", "event": "message", "content": "dup-2", "_seq": 2})
            q.put_nowait({"type": "message", "event": "message", "content": "live-3", "_seq": 3})
            return [{"type": "message", "event": "message", "content": "replay-2", "_seq": 2}]

    class _FakeSys:
        async def start(self, sid):
            return None

    async def _fast_think(*a, **k):
        return None

    monkeypatch.setattr(api_stream, "connection_manager", _FakeCM())
    monkeypatch.setattr(api_stream, "get_thinking_system", lambda: _FakeSys())
    monkeypatch.setattr(api_stream, "_safe_think", _fast_think)
    monkeypatch.setattr(api_stream, "_cleanup_session_on_disconnect", lambda *a, **k: None)
    monkeypatch.setattr(se_mod, "get_session_event_repo", lambda: _FakeRepo())

    frames = [f async for f in api_stream._stream_sse("s_sse_race", "hello", last_event_id="1")]
    assert order[:2] == ["subscribe", "list_events"]
    assert "unsubscribe" in order
    contents = [json.loads(f["data"]).get("content") for f in frames]
    assert "replay-2" in contents
    assert "live-3" in contents
    assert "dup-2" not in contents


def test_write_idempotency_step_id_replays_mutation_once():
    """证伪：携带 session_id+step_id 的写工具二次调用命中幂等重放，且 runner_tool_executor 已接线。"""
    from pathlib import Path
    from infra.mcp.tool_service import MCPToolService
    from infra.mcp.types import ToolCallRequest, ToolCallResult, ToolSpec

    src = Path("modules/thinking/core/runner_tool_executor.py").read_text(encoding="utf-8")
    assert '"step_id": step_id' in src and '"session_id": self.session_id' in src

    exec_calls = []

    class _FakeProvider:
        def get_tool(self, name):
            return ToolSpec(name=name, description="write", parameters={}, category="mutation")

        def get_tool_definition(self, name):
            return self.get_tool(name)

        def list_tools(self):
            return [self.get_tool("demo_write")]

    class _FakeExecutor:
        def execute(self, req):
            exec_calls.append(req.params)
            return ToolCallResult(success=True, result={"ok": True}, tool_name=req.tool_name, source="local")

    class _AllowPerm:
        def check(self, *a, **k):
            return {"allowed": True}

    class _NoopSink:
        def record(self, *a, **k):
            return None

    svc = MCPToolService(
        provider=_FakeProvider(),
        executor=_FakeExecutor(),
        permission=_AllowPerm(),
        event_sink=_NoopSink(),
    )
    req = ToolCallRequest(
        tool_name="demo_write",
        params={"x": 1},
        caller_role="expert",
        caller_model_id="m1",
        source="model_runner",
        metadata={"session_id": "s_idem", "step_id": f"step_{time.time_ns()}"},
    )
    r1 = svc.execute(req)
    r2 = svc.execute(req)
    assert r1.success is True and r2.success is True
    assert len(exec_calls) == 1
    assert (r2.metadata or {}).get("idempotent_replay") is True
