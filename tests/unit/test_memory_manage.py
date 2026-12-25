"""memory_manage 工具测试：注册/可见性 + global/pet 双作用域 + 四种 action

覆盖：工具元数据、白名单（主对话 + 桌宠）、事件写入归属、因果节点/边/置信度、
桌宠按人设隔离、异常路径、以及经 MCP 执行器的完整路由。
"""
import json
from unittest.mock import MagicMock

import pytest

from infra.memory_scope import MemoryAccessContext, memory_access_context
from infra.tool_manager.service_registry import (
    get_capability,
    register_capability,
    unregister_capability,
)
from infra.tool_manager.tool_registry import ToolRegistry
from infra.tool_manager.tools import memory_manage as mm
from modules.memory.causal_graph import CausalGraph
from modules.memory.event_store import EventStore


def _global_ctx(model_id: str = "tester_001", tier: str = "expert", session_id: str = "ses_mm"):
    return MemoryAccessContext(
        caller_tier=tier,
        caller_model_id=model_id,
        caller_role=model_id,
        caller_owner_id=f"{tier}::{model_id}",
        session_id=session_id,
        source="test",
        scope="global",
    )


def _pet_ctx(pid: int = 7):
    return MemoryAccessContext(
        caller_tier="pet",
        caller_model_id=f"pet:{pid}",
        caller_role="pet",
        caller_owner_id=f"pet:{pid}",
        source="pet_test",
        scope="pet",
    )


def _restore(name, orig):
    if orig is None:
        unregister_capability(name)
    else:
        register_capability(name, orig)


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    """独立的 event_store / causal_graph，经能力端口注入（工具不直连实现）。"""
    from config.settings import settings

    monkeypatch.setattr(settings, "EMBEDDING_BACKGROUND_WORKER", False, raising=False)
    graph = CausalGraph(db_path=str(tmp_path / "causal.db"))
    store = EventStore(
        db_path=str(tmp_path / "mem.db"),
        faiss_index_path=str(tmp_path / "mem.faiss"),
        id_map_path=str(tmp_path / "mem.json"),
    )
    orig_graph = get_capability("causal_graph")
    orig_store = get_capability("event_store")
    register_capability("causal_graph", lambda: graph)
    register_capability("event_store", lambda: store)
    yield graph, store
    _restore("causal_graph", orig_graph)
    _restore("event_store", orig_store)


@pytest.fixture
def pet_isolated(isolated):
    """在 isolated 基础上把同一对存储伪装成桌宠 7 号人设的独立库。"""
    graph, store = isolated
    pid = 7
    bank = MagicMock()
    bank.store.return_value = store
    bank.graph.return_value = graph
    pet_store = MagicMock()
    pet_store.get_active_persona_id.return_value = pid

    orig_bank = get_capability("pet_memory_bank")
    orig_pet = get_capability("pet_store")
    register_capability("pet_memory_bank", lambda: bank)
    register_capability("pet_store", lambda: pet_store)
    yield bank, pet_store, pid
    _restore("pet_memory_bank", orig_bank)
    _restore("pet_store", orig_pet)


# ── 注册与可见性 ────────────────────────────────────────────────────────────

def test_tool_registered_with_expected_metadata():
    info = ToolRegistry.get_tool("memory_manage")
    assert info is not None
    assert info.core is True
    assert info.category == "mutation"
    assert info.risk_level == "LOW"
    assert "memory" in info.tags and "causal" in info.tags


def test_visible_in_chat_and_pet_whitelists():
    from infra.tool_policy import DEFAULT_TOOL_WHITELISTS
    from modules.desktop_pet.react_loop import CustomLoop

    assert "*" in DEFAULT_TOOL_WHITELISTS["large"]  # 总指挥自动可见
    assert "memory_manage" in DEFAULT_TOOL_WHITELISTS["supervisor"]
    assert "memory_manage" in CustomLoop.PET_TOOL_WHITELIST


# ── global 作用域 ───────────────────────────────────────────────────────────

def test_remember_writes_event_with_owner_and_causal_link(isolated):
    graph, store = isolated
    with memory_access_context(_global_ctx("tester", tier="expert", session_id="ses_t1")):
        out = json.loads(mm.memory_manage(
            action="remember", fact="用户喜欢猫", thought="长期偏好",
            keywords="猫, 宠物", owner_id="tester", node_label="喜欢猫",
        ))
    assert out["success"] is True and out["scope"] == "global"
    assert out["owner_id"] == "expert::tester"

    ev = store.get_event(out["event_id"])
    assert ev.fact == "用户喜欢猫"
    assert ev.owner_id == "expert::tester" and ev.session_id == "ses_t1"
    assert ev.keywords == ["猫", "宠物"]
    assert ev.causal_node_ids == out["causal_node_ids"]
    assert graph.get_node(ev.causal_node_ids[0]).label == "喜欢猫"


def test_causal_node_edge_and_boost(isolated):
    graph, _ = isolated
    with memory_access_context(_global_ctx("o", tier="supervisor")):
        a = json.loads(mm.memory_manage(
            action="causal_node", node_label="需求变更", node_type="cause", owner_id="o"))
        b = json.loads(mm.memory_manage(
            action="causal_node", node_label="项目延期", node_type="effect"))
        # 同名复用，不重复建点
        assert json.loads(mm.memory_manage(
            action="causal_node", node_label="需求变更"))["node_id"] == a["node_id"]

        edge = json.loads(mm.memory_manage(
            action="causal_edge", from_label="需求变更", to_label="项目延期",
            relation="causes", owner_id="o"))
        assert edge["success"] is True and edge["relation"] == "causes"
        assert edge["from_node_id"] == a["node_id"]
        assert edge["to_node_id"] == b["node_id"]

        boosted = json.loads(mm.memory_manage(
            action="boost", node_label="项目延期", delta=0.05))
        assert boosted["confidence"] > 0.5
        # 成环应被因果图拒绝
        cycle = json.loads(mm.memory_manage(
            action="causal_edge", from_label="项目延期", to_label="需求变更"))
        assert "error" in cycle and "环路" in cycle["error"]


# ── pet 作用域 ──────────────────────────────────────────────────────────────

def test_pet_scope_routes_to_current_persona_bank(pet_isolated):
    bank, pet_store, pid = pet_isolated
    with memory_access_context(_pet_ctx(pid)):
        out = json.loads(mm.memory_manage(
            action="remember", scope="pet", fact="桌宠自己记住的事", node_label="猫"))
    assert out["scope"] == "pet"
    assert out["owner_id"] == f"pet:{pid}"
    bank.store.assert_called_once_with(pid)
    bank.graph.assert_called_once_with(pid)

    ev = bank.store.return_value.get_event(out["event_id"])
    assert ev.owner_id == f"pet:{pid}" and ev.session_id == f"pet:{pid}"


def test_pet_scope_rejects_spoofed_model_supplied_owner(pet_isolated):
    """P0 安全边界：桌宠传入伪造的他人 owner_id 时必须 fail-closed 拒绝，绝不静默放行。"""
    _, _, pid = pet_isolated
    with memory_access_context(_pet_ctx(pid)):
        out = json.loads(mm.memory_manage(
            action="remember", scope="pet", fact="另一件小事", owner_id="不该生效"))
    assert out.get("denied") is True and "error" in out


# ── 异常路径 ────────────────────────────────────────────────────────────────

def test_error_paths(isolated):
    # 无服务端上下文时 fail-closed 拒绝
    no_ctx_out = json.loads(mm.memory_manage(action="remember", fact="无上下文"))
    assert no_ctx_out.get("denied") is True

    with memory_access_context(_global_ctx("o", tier="supervisor")):
        assert "error" in json.loads(mm.memory_manage(action="unknown"))
        assert "error" in json.loads(mm.memory_manage(action="remember", fact=""))
        assert "error" in json.loads(mm.memory_manage(action="causal_node"))
        assert "error" in json.loads(mm.memory_manage(action="causal_edge", from_label="a"))
        assert "error" in json.loads(mm.memory_manage(
            action="boost", node_label="不存在", delta=0.1))
        # 非法 scope 必须 fail-closed 拒绝（不再静默回退 global）
        out = json.loads(mm.memory_manage(
            action="remember", fact="非法作用域", scope="weird", owner_id="o"))
        assert out.get("denied") is True and "error" in out


def test_missing_capability_degrades_gracefully(monkeypatch):
    orig_graph = get_capability("causal_graph")
    orig_store = get_capability("event_store")
    unregister_capability("causal_graph")
    unregister_capability("event_store")
    try:
        with memory_access_context(_global_ctx("o", tier="large")):
            out = json.loads(mm.memory_manage(action="remember", fact="没人接住"))
        assert "error" in out and "能力" in out["error"]
    finally:
        _restore("causal_graph", orig_graph)
        _restore("event_store", orig_store)


# ── MCP 执行器端到端路由 ────────────────────────────────────────────────────

def test_executor_routes_to_memory_manage(isolated, monkeypatch):
    from infra.mcp.combined_provider import CombinedToolExecutor
    from infra.mcp.types import ToolCallRequest

    monkeypatch.setattr(
        mm, "get_capability",
        lambda name: {
            "event_store": lambda: isolated[1],
            "causal_graph": lambda: isolated[0],
        }.get(name),
    )
    executor = CombinedToolExecutor(MagicMock(get_tool=lambda name: None))
    result = executor.execute(ToolCallRequest(
        tool_name="memory_manage",
        params={"action": "remember", "fact": "经执行器写入"},
        caller_role="expert",
        caller_model_id="route",
    ))
    assert result.success, result.error
    payload = json.loads(result.result)
    assert payload["event_id"]
    assert isolated[1].get_event(payload["event_id"]).owner_id == "expert::route"
