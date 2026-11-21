"""记忆总结内合并的经验反馈（确认/反驳）测试。

原良知反馈每轮单独调用模型，现并入 EventReducer.reduce 的同一次 LLM 调用，
触发时机完全沿用记忆总结（阈值机制）。覆盖节点白名单、置信度调整、
邻居扩散以及 prompt 携带已有经验。
"""
import json

import pytest

from modules.memory.causal_graph import CausalEdge, CausalNode, CausalGraph
from modules.memory.event_reducer import EventReducer


class _Client:
    def __init__(self, payload):
        self.payload = payload
        self.prompts = []

    async def generate(self, prompt, **kwargs):
        self.prompts.append(prompt)
        return json.dumps(self.payload, ensure_ascii=False)


def _reducer(client, graph):
    return EventReducer(model_client=client, graph=graph, max_tokens=512)


@pytest.mark.asyncio
async def test_feedback_applied_in_same_summarize_call(tmp_path):
    graph = CausalGraph(db_path=str(tmp_path / "fb1.db"))
    confirmed = CausalNode(label="确认经验", confidence=0.5)
    contradicted = CausalNode(label="反驳经验", confidence=0.8)
    graph.save_node(confirmed)
    graph.save_node(contradicted)
    payload = {
        "events": [], "causal_nodes": [], "causal_edges": [],
        "feedback": {"confirmed_nodes": [confirmed.id], "contradicted_nodes": [contradicted.id]},
    }
    reducer = _reducer(_Client(payload), graph)
    existing = [
        {"id": confirmed.id, "label": "确认经验", "keywords": []},
        {"id": contradicted.id, "label": "反驳经验", "keywords": []},
    ]
    events = await reducer.reduce("s1", "这是一段足够长的对话内容" * 5, owner_id="m1", existing_nodes=existing)

    assert events == []
    assert graph.get_node(confirmed.id).confidence == pytest.approx(0.55, abs=1e-6)
    assert graph.get_node(contradicted.id).confidence == pytest.approx(0.7, abs=1e-6)


@pytest.mark.asyncio
async def test_feedback_neighbor_boost(tmp_path):
    graph = CausalGraph(db_path=str(tmp_path / "fb2.db"))
    parent = CausalNode(label="原因", confidence=0.4)
    child = CausalNode(label="结果", confidence=0.5)
    graph.save_node(parent)
    graph.save_node(child)
    graph.save_edge(CausalEdge(from_id=parent.id, to_id=child.id, relation="causes"))
    payload = {
        "events": [], "causal_nodes": [], "causal_edges": [],
        "feedback": {"confirmed_nodes": [child.id], "contradicted_nodes": []},
    }
    reducer = _reducer(_Client(payload), graph)
    await reducer.reduce(
        "s2", "这是一段足够长的对话内容" * 5, owner_id="m1",
        existing_nodes=[{"id": child.id, "label": "结果", "keywords": []}],
    )

    assert graph.get_node(child.id).confidence == pytest.approx(0.55, abs=1e-6)
    assert graph.get_node(parent.id).confidence == pytest.approx(0.42, abs=1e-6)


@pytest.mark.asyncio
async def test_feedback_ignores_unknown_ids(tmp_path):
    graph = CausalGraph(db_path=str(tmp_path / "fb3.db"))
    node = CausalNode(label="真实经验", confidence=0.5)
    graph.save_node(node)
    payload = {
        "events": [], "causal_nodes": [], "causal_edges": [],
        "feedback": {"confirmed_nodes": ["hallucinated_id"], "contradicted_nodes": []},
    }
    reducer = _reducer(_Client(payload), graph)
    await reducer.reduce(
        "s3", "这是一段足够长的对话内容" * 5, owner_id="m1",
        existing_nodes=[{"id": node.id, "label": "真实经验", "keywords": []}],
    )

    assert graph.get_node(node.id).confidence == 0.5


@pytest.mark.asyncio
async def test_prompt_includes_existing_experience(tmp_path):
    graph = CausalGraph(db_path=str(tmp_path / "fb4.db"))
    node = CausalNode(label="链接不直观", confidence=0.5)
    graph.save_node(node)
    payload = {"events": [], "causal_nodes": [], "causal_edges": [], "feedback": {}}
    client = _Client(payload)
    reducer = EventReducer(model_client=client, graph=graph, max_tokens=512)
    await reducer.reduce(
        "s4", "这是一段足够长的对话内容" * 5, owner_id="m1",
        existing_nodes=[{"id": node.id, "label": "链接不直观", "keywords": []}],
    )

    assert len(client.prompts) == 1
    assert node.id in client.prompts[0]
    assert "链接不直观" in client.prompts[0]


def test_parse_response_supports_feedback():
    reducer = EventReducer(model_client=None)
    parsed = reducer._parse_response(json.dumps({
        "events": [], "causal_nodes": [], "causal_edges": [],
        "feedback": {"confirmed_nodes": ["a"], "contradicted_nodes": ["b"]},
    }))
    assert parsed["feedback"] == {"confirmed_nodes": ["a"], "contradicted_nodes": ["b"]}

    legacy = reducer._parse_response(json.dumps({
        "events": [], "causal_nodes": [], "causal_edges": [],
        "confirmed": ["c"], "contradicted": [],
    }))
    assert legacy["feedback"] == {"confirmed_nodes": ["c"], "contradicted_nodes": []}
