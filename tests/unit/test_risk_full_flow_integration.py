"""Risk 模式完整主链路集成测试（记忆召回 + 双人私聊自主工作 + 预算优先级 + 终态提交）。

模拟底层 LLM 请求与检索器数据源。
仓储（RiskRepository / SessionRepository / RiskPrivateRepository）、
记忆召回器（RiskMemoryRecaller）、私聊协调器（PrivateTurnCoordinator）、
预算账本（RiskBudgetTracker）与编排主入口（StreamThinkingSystem.think）均为真实实现。
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from modules.database.risk_private_repo import RiskPrivateRepository
from modules.database.risk_repo import RiskRepository
from modules.database.session_repo import SessionRepository
from modules.thinking.risk.budget import RiskBudgetTracker
from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel, RunSpec
from modules.thinking.risk.model_caller import RealRiskModelCaller
from modules.thinking.risk.recall import RiskMemoryRecaller
from modules.thinking.stream_thinking_system import StreamThinkingSystem


def _install_fake_db_manager(tmp_path, monkeypatch):
    """复用既有临时 SQLite 夹具初始化 RiskRepository 与 SessionRepository。"""
    from tests.unit.test_risk_main_chat_integration import _make_temp_db

    mgr = _make_temp_db(tmp_path, monkeypatch)
    srepo = SessionRepository()
    srepo._db = mgr
    srepo.create_session("sess_full_e2e")
    return srepo, RiskRepository(mgr)


class _FakeMemoryEvent:
    def __init__(self, eid: str, owner_id: str, summary: str, source: str = "dialog", importance: float = 0.8):
        self.id = eid
        self.owner_id = owner_id
        self.fact = summary
        self.content = summary
        self.type = "fact"
        self.source = source
        self.importance = importance
        self.time = "2026-12-24T00:00:00"
        self.metadata = {"source": source}


class _FakeRetriever:
    """按 owner_id 返回混合事件（含无归属事件与私聊来源事件，验证严格过滤）。"""

    def __init__(self):
        self.calls = []
        self._all = [
            _FakeMemoryEvent("ev_cmd_1", "large::orchestrator", "总指挥专属记忆：项目目标为稳定上线"),
            _FakeMemoryEvent("ev_cmd_2", "large::orchestrator", "总指挥增量记忆：第2轮需复核回滚方案"),
            _FakeMemoryEvent("ev_sup_a", "supervisor::sup_a", "主管A专属记忆：接口超时阈值为5秒"),
            _FakeMemoryEvent("ev_sup_b", "supervisor::sup_b", "主管B专属记忆：数据库主从延迟小于1秒"),
            _FakeMemoryEvent("ev_unowned", "", "无归属污染记忆：绝不允许被任何角色召回"),
            _FakeMemoryEvent("ev_private_src", "supervisor::sup_a", "私聊来源记忆：绝不允许进入公共召回", source="risk_private"),
        ]

    async def retrieve(self, query, max_results=10, threshold=0.06, min_importance=0.0, types=None, owner_id=None, start_time="", end_time=""):
        self.calls.append({"query": query, "owner_id": owner_id, "max_results": max_results})
        return [
            e for e in self._all
            if e.owner_id == owner_id or e.owner_id == "" or e.source == "risk_private"
        ]


def _make_chat_response(payload: dict, tokens: int = 120):
    return SimpleNamespace(
        message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)),
        usage={"total_tokens": tokens},
    )


def _default_roster() -> tuple[MemberSpec, ...]:
    return (
        MemberSpec(
            member_id="orchestrator",
            instance_id="orchestrator",
            owner_id="large::orchestrator",
            tier="large",
            display_name="总指挥",
            role="orchestrator",
            can_delegate_experts=True,
        ),
        MemberSpec(
            member_id="sup_a",
            instance_id="sup_a",
            owner_id="supervisor::sup_a",
            tier="supervisor",
            display_name="主管A",
            role="sup_a",
            can_delegate_experts=True,
        ),
        MemberSpec(
            member_id="sup_b",
            instance_id="sup_b",
            owner_id="supervisor::sup_b",
            tier="supervisor",
            display_name="主管B",
            role="sup_b",
            can_delegate_experts=False,
        ),
    )


@pytest.mark.asyncio
async def test_risk_full_flow_recall_dm_autonomy_and_finalize(tmp_path, monkeypatch):
    """用户只发送一次任务：记忆召回 -> 主动私聊 -> 自主调查与脱敏汇报 -> 再次回复收敛 -> 评审 -> 正式提交。"""
    priv_repo = RiskPrivateRepository(db_path=str(tmp_path / "risk_private.db"))
    session_repo, risk_repo = _install_fake_db_manager(tmp_path, monkeypatch)
    retriever = _FakeRetriever()

    canary = "SECRET_CANARY_XYZ987"
    captured_prompts: dict[str, list[str]] = {"large": [], "supervisor": []}
    large_step = {"n": 0}
    sup_step = {"n": 0}

    class _FakeLLMClient:
        def __init__(self, tier: str):
            self.tier = tier

        async def chat(self, messages, tools=None, **kwargs):
            user_prompt = messages[-1].content if messages else ""
            captured_prompts[self.tier].append(user_prompt)

            if self.tier == "large":
                large_step["n"] += 1
                idx = large_step["n"]
                if idx == 1:
                    return _make_chat_response({
                        "public_post": "第1轮启动：请核查接口超时与数据库延迟。",
                        "next_question": "请主管A与主管B分别核查各自负责的稳定性指标。",
                        "assigned_supervisors": ["sup_a", "sup_b"],
                        "evidence_refs": [],
                    })
                if idx == 2:
                    return _make_chat_response({
                        "public_post": "第1轮评审完成，证据已收到，继续第2轮复核。",
                        "next_question": "第2轮：请确认回滚方案与最终上线建议。",
                        "checks": {"goal_covered": False},
                        "has_blocking_issues": False,
                        "has_new_evidence": True,
                        "draft_final": "第1轮阶段草稿",
                    })
                if idx == 3:
                    return _make_chat_response({
                        "public_post": "第2轮评审通过，准备收尾。",
                        "next_question": "",
                        "checks": {"goal_covered": True},
                        "has_blocking_issues": False,
                        "has_new_evidence": False,
                        "draft_final": "最终综合建议（评审草稿）",
                    })
                return _make_chat_response({
                    "draft_final": "已完成两轮多智能体协作评估：接口与数据库指标正常，可按灰度方案上线。",
                })

            sup_step["n"] += 1
            if "主管A" in (messages[0].content if messages else "") and sup_step["n"] <= 2:
                return _make_chat_response({
                    "public_post": "主管A报告：接口超时阈值已确认为5秒。",
                    "evidence_refs": ["api_timeout_cfg"],
                    "open_items": [],
                    "has_new_evidence": True,
                    "private_requests": [
                        {"to": "sup_b", "body": f"请协助核查数据库延迟，内部线索标记 {canary}"}
                    ],
                })
            return _make_chat_response({
                "public_post": "主管报告：稳定性与回滚预案核查完毕，无阻塞风险。",
                "evidence_refs": ["db_lag_metric"],
                "open_items": [],
                "has_new_evidence": True,
            })

    fake_large = _FakeLLMClient("large")
    fake_sup = _FakeLLMClient("supervisor")
    caller = RealRiskModelCaller(client_provider=lambda tier: fake_large if tier == "large" else fake_sup)

    decision_calls = []

    async def _fake_decision_fn(ctx):
        decision_calls.append({
            "recipient": ctx.recipient.member_id,
            "has_new_clue": ctx.has_new_clue,
            "is_plain_reply": ctx.is_plain_reply,
        })
        if ctx.is_plain_reply:
            return {"decision": "reply_only", "reply_body": "", "has_new_clue": False, "reason": "no_more_clues"}
        return {
            "decision": "investigate",
            "check_kind": "readonly_check",
            "objective": f"核查延迟并确认 {canary}",
            "operation_key": "check_db_lag",
            "reason": "需要核查数据库主从延迟",
        }

    runner_calls = []

    async def _fake_runner_fn(supervisor, objective, target_expert, check_kind):
        runner_calls.append({"supervisor": supervisor.member_id, "objective": objective, "check_kind": check_kind})
        return {
            "public_evidence": f"已核查数据库延迟为0.4秒（过滤前标记：{canary}）",
            "commander_report": f"主管B自主核查完成：延迟正常（过滤前标记：{canary}）",
            "private_reply": "已核查完成，数据库延迟0.4秒，无异常。",
            "has_new_clue": False,
            "tokens_used": 90,
        }

    cfg = RiskSettingsModel(
        round_policy="fixed",
        rounds=2,
        max_supervisors=2,
        max_parallel=2,
        private_enabled=True,
        wake_supervisor_on_dm=True,
        private_exchanges_per_pair=4,
        max_model_calls=30,
        deep_recall="off",
    )
    recaller = RiskMemoryRecaller(cfg, retriever=retriever, deep_recall_ok=False)
    spec = RunSpec(
        session_id="sess_full_e2e",
        run_id="rrun_full_e2e",
        user_message_id="umsg_e2e",
        mode="risk",
        config_version=1,
        settings=cfg,
        roster=_default_roster(),
        generation=1,
        client_request_id="creq_full_e2e",
    )

    from tests.unit.test_risk_main_chat_integration import _stub_background_models
    _stub_background_models(monkeypatch)
    sts = StreamThinkingSystem()
    sts._session_repo = session_repo
    sts._orchestrator._validate_security = AsyncMock(return_value=(True, ""))
    sts._orchestrator._review_output = AsyncMock(side_effect=lambda raw, *a, **kw: raw)

    emitted_events = []

    async def _collect_event(ev):
        emitted_events.append(ev)

    with patch("modules.database.risk_repo.get_risk_repo", return_value=risk_repo), \
         patch("modules.database.session_repo.get_session_repo", return_value=session_repo), \
         patch("modules.thinking.frontend_channel.confirm_frontend_delivery", AsyncMock(return_value=True)):
        final_text = await sts.think(
            "sess_full_e2e",
            "请评估本次上线方案的稳定性风险",
            callback=_collect_event,
            mode="risk",
            risk_spec=spec,
            risk_caller=caller,
            risk_repo=risk_repo,
            risk_recaller=recaller,
            risk_private_repo=priv_repo,
            risk_decision_fn=_fake_decision_fn,
            risk_autonomous_runner_fn=_fake_runner_fn,
        )

    assert "已完成两轮多智能体协作评估" in final_text

    # 1. 记忆召回：按 owner 独立注入，拒绝无归属和私聊来源记忆
    assert len(captured_prompts["large"]) == 4
    assert "总指挥专属记忆" in captured_prompts["large"][0]
    assert "无归属污染记忆" not in captured_prompts["large"][0]
    assert "私聊来源记忆" not in captured_prompts["large"][0]
    assert "主管A专属记忆" not in captured_prompts["large"][0]
    assert any("主管A专属记忆" in p for p in captured_prompts["supervisor"])
    assert any("主管B专属记忆" in p for p in captured_prompts["supervisor"])
    for p in captured_prompts["supervisor"]:
        assert "无归属污染记忆" not in p
        assert "私聊来源记忆" not in p

    owner_call_counts = {}
    for c in retriever.calls:
        owner_call_counts[c["owner_id"]] = owner_call_counts.get(c["owner_id"], 0) + 1
    assert owner_call_counts.get("large::orchestrator", 0) >= 2
    assert owner_call_counts.get("supervisor::sup_a", 0) >= 2
    assert owner_call_counts.get("supervisor::sup_b", 0) >= 2

    # 2. 私聊唤醒、自主调查与防泄漏
    assert len(decision_calls) == 1
    assert decision_calls[0]["recipient"] == "sup_b"
    assert len(runner_calls) == 1
    assert canary not in runner_calls[0]["objective"]

    public_posts = risk_repo.list_recent_public_posts("rrun_full_e2e", limit=200)
    assert any(p["kind"] == "evidence" for p in public_posts)
    for p in public_posts:
        assert canary not in str(p.get("body") or "")

    private_events = [e for e in emitted_events if e.get("event") == "private.exchanged"]
    assert len(private_events) == 1
    for ev in emitted_events:
        assert canary not in json.dumps(ev, ensure_ascii=False)

    # 3. 终态与真实消息 ID 唯一关联 + recall_stats 持久化
    run_rec = risk_repo.get_run("rrun_full_e2e")
    assert run_rec["state"] == "completed"
    assert run_rec["completed_rounds"] == 2
    assert run_rec["final_message_id"]
    saved_msgs = session_repo.get_recent_messages("sess_full_e2e", limit=20)
    assert any(m["id"] == run_rec["final_message_id"] and m["role"] == "assistant" for m in saved_msgs)
    assert isinstance(run_rec.get("recall_stats"), dict)
    assert run_rec["recall_stats"].get("totals", {}).get("private_filtered", 0) > 0


def test_budget_priority_and_default_shortfall_warning():
    """默认配置 62 vs 48 必须提示预算不足；运行期私聊/自主调用不得挤占主讨论与收尾预留。"""
    default_cfg = RiskSettingsModel()
    est = default_cfg.estimate_calls()
    assert est["base_discussion_calls"] == 13
    assert est["reserve_final_calls"] == 1
    assert est["max_private_calls"] == 48
    assert est["estimated_total_upper"] == 62
    assert est["headroom_after_base"] == 34
    assert est["budget_shortfall_for_full_private"] == 14
    assert "优先预留" in est["private_budget_warning"]

    tracker = RiskBudgetTracker(max_model_calls=10, max_total_tokens=100000, reserve_final_calls=1)
    tracker.set_remaining_required_calls(9)
    ok1, _, r1 = tracker.reserve(category="autonomous", estimated_tokens=500)
    assert ok1 is True
    tracker.settle(r1, actual_tokens=500)

    ok2, reason2, _ = tracker.reserve(category="private", estimated_tokens=500)
    assert ok2 is False
    assert reason2 == "call_budget_exhausted"

    ok3, _, r3 = tracker.reserve(category="required", estimated_tokens=500)
    assert ok3 is True
    tracker.settle(r3, actual_tokens=500)


@pytest.mark.asyncio
async def test_recaller_strictly_rejects_empty_owner_and_private_source():
    """RiskMemoryRecaller 严格拒绝空 owner_id 和私聊来源记忆。"""
    retriever = _FakeRetriever()
    recaller = RiskMemoryRecaller(
        RiskSettingsModel(deep_recall="off"),
        retriever=retriever,
        deep_recall_ok=False,
    )
    res = await recaller.recall_for_owner(owner_id="supervisor::sup_a", query="接口超时", round_no=1)
    assert "主管A专属记忆" in res.formatted_text
    assert "无归属污染记忆" not in res.formatted_text
    assert "私聊来源记忆" not in res.formatted_text
    assert "主管B专属记忆" not in res.formatted_text
    stats = recaller.stats()
    assert stats["totals"]["private_filtered"] >= 2
