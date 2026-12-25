"""P0（RunSpec 构造与主管委派权限）与 P1（按 owner 隔离记忆召回）测试。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from modules.thinking.risk.config_store import RiskConfigStore
from modules.thinking.risk.contracts import RiskSettingsModel
from modules.thinking.risk.model_caller import (
    build_risk_run_spec,
    build_roster_from_settings,
)
from modules.thinking.risk.recall import RiskMemoryRecaller


def test_build_risk_run_spec_uses_store_get(tmp_path):
    store = RiskConfigStore(path=tmp_path / "risk_settings.json")
    store.save(
        RiskSettingsModel(
            round_policy="fixed",
            rounds=3,
            max_supervisors=2,
            max_model_calls=20,
        )
    )
    spec = build_risk_run_spec(
        session_id="ses_p0",
        user_message_id="msg_u1",
        client_request_id="creq_p0",
        config_store=store,
        roster=(),
    )
    assert spec.mode == "risk"
    assert spec.config_version == 1
    assert spec.settings.rounds == 3
    assert spec.session_id == "ses_p0"
    assert spec.user_message_id == "msg_u1"
    assert spec.client_request_id == "creq_p0"


def test_build_roster_reads_real_can_delegate_experts(monkeypatch):
    fake_identities = {
        "sup_can": {
            "tier": "supervisor",
            "name": "可委派主管",
            "model_id": "sup_can_001",
            "permissions": {"can_delegate": True, "delegatable_tiers": ["expert"]},
        },
        "sup_no": {
            "tier": "supervisor",
            "name": "不可委派主管",
            "model_id": "sup_no_001",
            "permissions": {"can_delegate": False, "delegatable_tiers": []},
        },
    }
    monkeypatch.setattr("modules.thinking.identity.get_identities", lambda: fake_identities)
    fake_settings = SimpleNamespace(
        get_agent_active=lambda key: True,
        get_custom_agents=lambda: [
            {
                "role": "custom_sup_peer_only",
                "tier": "supervisor",
                "name": "无专家权自定义主管",
                "permissions": {"can_delegate": True, "delegatable_tiers": ["supervisor"]},
            },
            {
                "role": "custom_sup_expert_ok",
                "tier": "supervisor",
                "name": "有专家权自定义主管",
                "permissions": {"can_delegate": True, "delegatable_tiers": ["expert"]},
            },
        ],
    )
    roster = build_roster_from_settings(fake_settings)
    by_id = {m.member_id: m for m in roster}
    assert by_id["sup_can_001"].can_delegate_experts is True
    assert by_id["sup_no_001"].can_delegate_experts is False
    assert by_id["custom_sup_peer_only"].can_delegate_experts is False
    assert by_id["custom_sup_expert_ok"].can_delegate_experts is True


class _FakeRetriever:
    def __init__(self, events_by_owner):
        self.events_by_owner = events_by_owner
        self.calls = []

    async def retrieve(self, *, query, max_results, threshold, owner_id=None):
        self.calls.append((owner_id, query, max_results, threshold))
        return list(self.events_by_owner.get(owner_id, []))[:max_results]


@pytest.mark.asyncio
async def test_recall_owner_isolation_dedup_deep_and_private_filter():
    ev_pub_1 = SimpleNamespace(
        id="e1", owner_id="supervisor::a", type="fact", time="2026-12-01", fact="公开事实一", lesson="", source="session", metadata={}
    )
    ev_pub_2 = SimpleNamespace(
        id="e2", owner_id="supervisor::a", type="strategy", time="2026-12-02", fact="公开策略二", lesson="先核验再结论", source="session", metadata={}
    )
    ev_priv = SimpleNamespace(
        id="e_priv", owner_id="supervisor::a", type="fact", time="2026-12-03", fact="PRIVATE_SECRET_DM", lesson="", source="risk_private", metadata={"private_thread_id": "pth_1"}
    )
    ev_other_owner = SimpleNamespace(
        id="e_other", owner_id="supervisor::b", type="fact", time="2026-12-03", fact="其他主管私有记忆", lesson="", source="session", metadata={}
    )
    fake_retriever = _FakeRetriever({
        "supervisor::a": [ev_pub_1, ev_priv, ev_other_owner, ev_pub_2],
        "supervisor::b": [ev_other_owner],
    })
    cfg = RiskSettingsModel(
        recall_candidates=10,
        recall_items=5,
        memory_tokens=512,
        recall_threshold=0.10,
        deep_recall="auto",
    )
    recaller = RiskMemoryRecaller(cfg, retriever=fake_retriever)

    # 第 1 轮：主动召回（且因有效公开条数少触发 auto 深度回忆）
    r1 = await recaller.recall_for_owner(owner_id="supervisor::a", query="目标问题", round_no=1)
    assert r1.mode == "initial"
    assert r1.private_filtered_count >= 1
    assert "PRIVATE_SECRET_DM" not in r1.formatted_text
    assert "其他主管私有记忆" not in r1.formatted_text
    assert "公开事实一" in r1.formatted_text
    assert "公开策略二" in r1.formatted_text

    # 第 2 轮：增量召回（同一批事件全部去重）
    r2 = await recaller.recall_for_owner(owner_id="supervisor::a", query="新线索", round_no=2)
    assert r2.mode == "incremental"
    assert r2.items == []
    assert r2.deduped_count >= 2

    # owner b 独立召回不受 owner a 影响
    rb = await recaller.recall_for_owner(owner_id="supervisor::b", query="目标问题", round_no=1)
    assert len(rb.items) == 1
    assert "其他主管私有记忆" in rb.formatted_text

    stats = recaller.stats()
    assert stats["totals"]["private_filtered"] >= 1
    assert stats["totals"]["deduped"] >= 2
    assert "supervisor::a" in stats["by_owner"]
    assert "supervisor::b" in stats["by_owner"]


@pytest.mark.asyncio
async def test_recall_token_budget_trimming():
    long_events = [
        SimpleNamespace(
            id=f"ev_{i}",
            owner_id="large::orchestrator",
            type="fact",
            time="2026-12-01",
            fact="字" * 600,
            lesson="",
            source="session",
            metadata={},
        )
        for i in range(5)
    ]
    cfg = RiskSettingsModel(
        recall_candidates=10,
        recall_items=5,
        memory_tokens=512,
        recall_threshold=0.10,
        deep_recall="off",
    )
    recaller = RiskMemoryRecaller(cfg, retriever=_FakeRetriever({"large::orchestrator": long_events}))
    res = await recaller.recall_for_owner(owner_id="large::orchestrator", query="预算测试", round_no=1)
    assert len(res.items) == 1
    assert res.tokens_used <= 512


def test_format_board_respects_board_tokens_pins_goal_and_keeps_latest_posts():
    """证伪：board_tokens 裁剪必须置顶用户目标并保留最新轮次公帖，绝不能只留最早帖子而丢弃最新讨论。"""
    from modules.thinking.risk.model_caller import _format_board

    posts = [
        {"public_seq": 1, "round_no": 0, "kind": "goal", "sender_name": "用户", "body": "PINNED_USER_GOAL"},
    ]
    for i in range(2, 18):
        posts.append({
            "public_seq": i,
            "round_no": i // 3,
            "kind": "report",
            "sender_name": f"主管{i}",
            "body": f"ROUND_POST_{i} " + ("细节说明" * 40),
        })
    out = _format_board(posts, max_tokens=512)
    assert "PINNED_USER_GOAL" in out
    assert "ROUND_POST_17" in out
    assert "ROUND_POST_2" not in out
    assert "board_tokens=512" in out


def test_risk_config_api_reports_deep_recall_isolated_ready(tmp_path, monkeypatch):
    """核对 /config/risk 默认返回 deep_recall_isolated=True 与有效 deep_recall 策略。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from modules.thinking.risk import api as risk_api
    from modules.thinking.risk.config_store import RiskConfigStore

    cfg_store = RiskConfigStore(path=tmp_path / "risk_settings.json")
    monkeypatch.setattr(risk_api, "get_risk_config_store", lambda: cfg_store)
    app = FastAPI()
    app.include_router(risk_api.config_router)
    client = TestClient(app)

    res = client.get("/config/risk")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["capabilities"]["deep_recall_isolated"] is True
    assert data["effective_limits"]["deep_recall"] == "auto"
