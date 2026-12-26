"""conscience 扩展测试：补齐 _get_causal_knowledge 全分支  / think 分支"""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import modules.memory.event_reducer as er_mod
import modules.memory.causal_tree as ct_mod
import modules.thinking.conscience as cons_mod
from modules.memory.causal_graph import CausalGraph, CausalNode, CausalEdge
from modules.memory.event_reducer import EventReducer
from modules.thinking.conscience import Conscience, get_conscience


def _client(text="（内心独白）"):
    c = MagicMock()
    c.generate = AsyncMock(return_value=text)
    return c


# ── 假因果树：覆盖循环内所有分支 ────────────────────────────────────────────

class _ET:
    def __init__(self, label, confidence=0.8, parents=None, children=None, evidence=None):
        self.node = SimpleNamespace(label=label)
        self.confidence = confidence
        self.parent_chain = [SimpleNamespace(label=p) for p in (parents or [])]
        self.child_chains = [[SimpleNamespace(label=c) for c in ch] for ch in (children or [])]
        self.evidence = [SimpleNamespace(fact=f) for f in (evidence or [])]


def _make_tree(map_fn):
    class FakeTree:
        def __init__(self, graph, *, store, owner_ids, excluded_node_ids):
            assert "shared" in owner_ids and "large_primary" in owner_ids
            assert isinstance(excluded_node_ids, frozenset)

        def expand_node(self, nid):
            return map_fn(nid)

    return FakeTree


def _patch_tree(monkeypatch, map_fn):
    monkeypatch.setattr(ct_mod, "CausalTree", _make_tree(map_fn))


# ── _get_causal_knowledge：事件节点循环全分支 ────────────────────────────────

def test_get_causal_knowledge_loop_full(monkeypatch):
    """ValueError 跳过 + 重复标签跳过 + 原因链/后果链/证据（103-120, 118->100）"""
    tree_map = {
        "n1": _ET("性能", parents=["原因A"], children=[["后果B", "后果C"]],
                  evidence=["事实1", "事实2"]),
        "n2": _ET("性能"),      # 标签重复 → 跳过
        "n3": _ET("内存"),      # 无证据 → 118->100（证据空分支）
    }

    def expand(nid):
        if nid == "bad":
            raise ValueError("no node")
        return tree_map[nid]

    _patch_tree(monkeypatch, expand)
    graph = MagicMock()
    monkeypatch.setattr(CausalGraph, "get_instance", staticmethod(lambda: graph))

    c = Conscience()
    c._get_node_ids_from_events = MagicMock(return_value=["bad", "n1", "n2", "n3"])
    out = c._get_causal_knowledge("性能问题")
    assert "性能" in out
    assert "原因A" in out
    assert "后果B → 后果C" in out
    assert "事实1" in out


def test_get_causal_knowledge_fallback_full(monkeypatch):
    """事件无关联 → 回退锚点分支全字段（124-137）"""
    tree_map = {
        "a1": _ET("延期", parents=["工期紧"], children=[["加班"]], evidence=["上个月延期了"]),
        "a2": _ET("延期"),
    }
    _patch_tree(monkeypatch, tree_map.get)
    graph = MagicMock()
    graph.find_anchor_nodes = MagicMock(return_value=[
        (SimpleNamespace(id="a1"), 0.9),
        (SimpleNamespace(id="a2"), 0.8),
    ])
    monkeypatch.setattr(CausalGraph, "get_instance", staticmethod(lambda: graph))

    c = Conscience()
    c._get_node_ids_from_events = MagicMock(return_value=[])
    out = c._get_causal_knowledge("项目延期")
    assert "延期" in out
    assert "工期紧" in out
    assert "加班" in out


def test_get_node_ids_events_empty(monkeypatch):
    from modules.memory.event_retrieval import EventRetrieval

    class FakeRetrieval:
        async def retrieve(self, query, **kw):
            return None

    monkeypatch.setattr(EventRetrieval, "get_instance", staticmethod(lambda: FakeRetrieval()))
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(asyncio, "get_event_loop", lambda: loop)
    c = Conscience()
    try:
        assert c._get_node_ids_from_events("q") == []  # 169-170
    finally:
        loop.close()


# ── _extract_keywords 分支 ───────────────────────────────────────────────────

def test_extract_keywords_short_chinese(monkeypatch):
    assert set(Conscience._extract_keywords("财务")) == {"财务"}  # 198->197


def test_extract_keywords_bigram_duplicate(monkeypatch):
    kws = set(Conscience._extract_keywords("问题问题"))
    assert {"问题问题", "问题", "题问"} <= kws  # 201->199 重复 bigram 跳过


# ── think：values.txt 各分支 ─────────────────────────────────────────────────

def _fake_open(content):
    class _F:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return content

        def __call__(self, *a, **k):
            return self

    return _F()


async def test_think_values_file_exists(monkeypatch, tmp_path):
    """values.txt 存在且有内容 → 直接读取，不落到默认值（323-324, 325->331）"""
    from modules.memory.causal_graph import CausalGraph
    g = CausalGraph(db_path=str(tmp_path / "cgv.db"))
    monkeypatch.setattr(CausalGraph, "get_instance", staticmethod(lambda: g))
    monkeypatch.setattr(os.path, "exists", lambda p: True)
    monkeypatch.setattr("builtins.open", lambda *a, **k: _fake_open("我的价值观")(*a, **k))
    c = Conscience(model_client=_client("独白"))
    c._get_node_ids_from_events = MagicMock(return_value=[])
    await c.think("q")
    prompt = c._model_client.generate.call_args.args[0]
    assert "我的价值观" in prompt
    assert "诚实、负责" not in prompt


async def test_think_values_file_read_error(monkeypatch, tmp_path):
    """values.txt 读取抛异常 → 默认值（327-328）"""
    from modules.memory.causal_graph import CausalGraph
    g = CausalGraph(db_path=str(tmp_path / "cgv2.db"))
    monkeypatch.setattr(CausalGraph, "get_instance", staticmethod(lambda: g))
    monkeypatch.setattr(os.path, "exists", lambda p: True)

    def boom(*a, **k):
        raise OSError("permission denied")

    monkeypatch.setattr("builtins.open", boom)
    c = Conscience(model_client=_client("独白"))
    c._get_node_ids_from_events = MagicMock(return_value=[])
    await c.think("q")
    prompt = c._model_client.generate.call_args.args[0]
    assert "诚实、负责、安全、有益" in prompt


async def test_think_spatial_enhancement_error(monkeypatch, tmp_path):
    """空间增强配置读取抛异常 → except pass（349-350）"""
    import sys
    from modules.memory.causal_graph import CausalGraph
    g = CausalGraph(db_path=str(tmp_path / "cgv3.db"))
    monkeypatch.setattr(CausalGraph, "get_instance", staticmethod(lambda: g))
    c = Conscience(model_client=_client("独白"))
    c._get_node_ids_from_events = MagicMock(return_value=[])

    class BoomSettings:
        def __getattr__(self, name):
            raise RuntimeError("boom")

    monkeypatch.setattr(sys.modules["config.settings"], "settings", BoomSettings())
    out = await c.think("q")
    assert out == "独白"


async def test_think_outer_error(monkeypatch):
    """think 顶层异常 → 返回空串（377-379）"""
    c = Conscience(model_client=_client("x"))
    c._get_causal_knowledge = MagicMock(side_effect=RuntimeError("boom"))
    assert await c.think("q") == ""


def test_get_conscience_singleton(monkeypatch):
    monkeypatch.setattr(cons_mod, "_conscience_instance", None)
    a = get_conscience()
    b = get_conscience()
    assert a is b


# ── 心理活动人设随模型角色变化 ──

def test_role_context_follows_owner():
    """心理活动人设随 owner 角色变化（总指挥/主管/专家）"""
    c = cons_mod.Conscience()
    cases = {
        "large_primary": "总指挥",
        "sup_1": "代码主管",
        "expert_1": "实现专家",
        "expert_ui_001": "前端设计专家",
    }
    for owner, expect_name in cases.items():
        intro, persona, name = c._build_role_context(owner)
        assert name == expect_name, f"{owner} 应为人设 {expect_name}，实际 {name}"
        assert intro == f"你是{expect_name}"


def test_role_context_no_tools():
    """心理活动人设只含人设与记忆，不含工具定义"""
    c = cons_mod.Conscience()
    for owner in ("large_primary", "sup_1", "expert_1"):
        _, persona, _ = c._build_role_context(owner)
        for kw in ("工具", "tools_search", "schema", "tool_whitelist", "【能力表】"):
            assert kw not in persona, f"人设不应含工具关键词: {kw}"


def test_think_uses_role_persona(monkeypatch):
    """think 生成 prompt 使用对应角色人设"""
    c = cons_mod.Conscience()
    client = AsyncMock()
    client.generate.return_value = "（我作为实现专家想起经验X→Y）"
    c._model_client = client
    c._dialog_buffers["expert_1"] = ["[user] 帮我写代码"]
    monkeypatch.setattr(c, "_get_causal_knowledge", lambda *a, **k: "经验X→Y")
    out = asyncio.run(c.think("帮我写代码", owner_id="expert_1"))
    assert "实现专家" in out
    # 检查发送的 prompt 含实现专家人设
    prompt_arg = client.generate.call_args[0][0]
    assert "实现专家" in prompt_arg
    assert "工具" not in prompt_arg.split("【你过去的经验】")[0]


# ── 内心独白提示词：无历史经验时不编造（§76） ─────────────────────────────

async def test_think_no_knowledge_uses_guess_not_fabricate(monkeypatch):
    """无历史经验 → 提示词明确"不编造、仅推测"（不是"回忆过去"）"""
    from modules.thinking.conscience import Conscience, CONSCIENCE_SYSTEM_PROMPT
    from unittest.mock import AsyncMock, MagicMock

    c = Conscience(model_client=None)
    c._get_causal_knowledge = MagicMock(return_value="（暂无相关因果经验）")
    c._build_persona = MagicMock(return_value="人设")
    c._build_values = MagicMock(return_value="价值观")
    c._get_recent_dialog = MagicMock(return_value="最近对话")
    c._model_client = MagicMock()
    c._model_client.generate = AsyncMock(return_value="（推测未来）")
    c.add_to_dialog = MagicMock()
    c._extract_causal = MagicMock(return_value=None)
    out = await c.think("当前问题", owner_id="large_primary")
    gen_args = c._model_client.generate.call_args.args[0]
    assert "不要编造" in gen_args
    assert "推测" in gen_args
    assert "根据当前情境进行推测" in gen_args
    # 不应诱导回忆虚构过去
    assert "回忆过去的经验" not in gen_args
    assert c._model_client.generate.call_args.kwargs["system_prompt"] == CONSCIENCE_SYSTEM_PROMPT


async def test_think_with_knowledge_uses_recall(monkeypatch):
    """有历史经验 → 提示词走"回忆经验"分支"""
    from modules.thinking.conscience import Conscience
    from unittest.mock import AsyncMock, MagicMock

    c = Conscience(model_client=None)
    c._get_causal_knowledge = MagicMock(return_value="【经验】以前 X 导致 Y")
    c._build_persona = MagicMock(return_value="人设")
    c._build_values = MagicMock(return_value="价值观")
    c._get_recent_dialog = MagicMock(return_value="最近对话")
    c._model_client = MagicMock()
    c._model_client.generate = AsyncMock(return_value="（想起过去）")
    c.add_to_dialog = MagicMock()
    c._extract_causal = MagicMock(return_value=None)
    await c.think("当前问题", owner_id="large_primary")
    gen_args = c._model_client.generate.call_args.args[0]
    assert "回忆过去的经验" in gen_args
    assert "我记得" in gen_args


# ── 心理活动专用模型配置 ────────────────────────────────────────────────

def test_mental_model_client_uses_dedicated_config(monkeypatch):
    from config.settings import settings
    monkeypatch.setattr(settings, "MENTAL_MODEL_API_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setattr(settings, "MENTAL_MODEL_NAME", "dots/mental-test")
    monkeypatch.setattr(settings, "MENTAL_MODEL_API_KEY", "sk-mental")
    monkeypatch.setattr(settings, "MENTAL_MODEL_PROVIDER", "openrouter")
    monkeypatch.setattr(settings, "MENTAL_MODEL_API_FORMAT", "openai")
    monkeypatch.setattr(settings, "MENTAL_MODEL_MAX_TOKENS", 777)
    monkeypatch.setattr(settings, "MENTAL_MODEL_TEMPERATURE", 0.4)
    monkeypatch.setattr(cons_mod, "_mental_client", None)
    monkeypatch.setattr(cons_mod, "_mental_client_key", None)

    c = cons_mod.get_mental_model_client()

    assert c is not None
    assert c.model_name == "dots/mental-test"
    assert c.max_tokens == 777
    assert c.temperature == 0.4
    assert c._api_format == "openai"


def test_mental_model_client_falls_back_to_small(monkeypatch):
    from config.settings import settings
    for key in (
        "MENTAL_MODEL_API_URL", "MENTAL_MODEL_NAME", "MENTAL_MODEL_API_KEY",
    ):
        monkeypatch.setattr(settings, key, "")
    monkeypatch.setattr(settings, "SMALL_MODEL_API_URL", "http://small.local/v1")
    monkeypatch.setattr(settings, "SMALL_MODEL_NAME", "small-test")
    monkeypatch.setattr(settings, "SMALL_MODEL_API_KEY", "sk-small")
    monkeypatch.setattr(settings, "SMALL_MODEL_PROVIDER", "")
    monkeypatch.setattr(cons_mod, "_mental_client", None)
    monkeypatch.setattr(cons_mod, "_mental_client_key", None)

    c = cons_mod.get_mental_model_client()

    assert c is not None
    assert c.model_name == "small-test"
