"""P5.3 回归测试：默认专家名册、总指挥/主管提示词协议、获准私聊成员范围与专家委派目标传递。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from modules.database.risk_private_repo import RiskPrivateRepository
from modules.database.risk_repo import RiskRepository
from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel, RunSpec
from modules.thinking.risk.engine import run_risk_session
from modules.thinking.risk.model_caller import RealRiskModelCaller, build_roster_from_settings


def test_build_roster_includes_active_experts_without_delegation_rights():
    class _FakeSettings:
        def get_agent_active(self, key: str) -> bool:
            return key != "disabled_expert"

        def get_custom_agents(self):
            return [
                {"role": "custom_sup", "name": "自定义主管", "tier": "supervisor", "can_delegate_experts": True},
                {"role": "custom_exp", "name": "自定义专家", "tier": "expert"},
                {"role": "disabled_expert", "name": "禁用专家", "tier": "expert"},
            ]

    fake_idents = {
        "builtin_sup": {"tier": "supervisor", "name": "内置主管", "model_id": "builtin_sup"},
        "builtin_exp": {"tier": "expert", "name": "内置专家", "model_id": "builtin_exp"},
    }
    with patch("modules.thinking.identity.get_identities", return_value=fake_idents):
        roster = build_roster_from_settings(_FakeSettings())

    by_id = {m.member_id: m for m in roster}
    assert "builtin_exp" in by_id
    assert by_id["builtin_exp"].tier == "expert"
    assert by_id["builtin_exp"].can_delegate_experts is False
    assert "custom_exp" in by_id
    assert by_id["custom_exp"].tier == "expert"
    assert by_id["custom_exp"].can_delegate_experts is False
    assert "disabled_expert" not in by_id


@pytest.mark.asyncio
async def test_prompts_expose_protocol_fields_and_restrict_dm_to_approved_members(tmp_path, monkeypatch):
    from tests.unit.test_risk_main_chat_integration import _make_temp_db

    mgr = _make_temp_db(tmp_path, monkeypatch)
    rrepo = RiskRepository(mgr)
    prepo = RiskPrivateRepository(db_path=tmp_path / "priv_p53.db")

    # 仅筛选 sup_a 入选；sup_unselected 不得被私聊
    cfg = RiskSettingsModel(
        round_policy="fixed",
        rounds=1,
        max_supervisors=1,
        supervisor_ids=["sup_a"],
        private_enabled=True,
        wake_supervisor_on_dm=True,
        max_model_calls=20,
    )
    roster = (
        MemberSpec("cmd", "cmd", "large::cmd", "large", "总指挥", "orchestrator", True),
        MemberSpec("sup_a", "sup_a", "supervisor::a", "supervisor", "主管A", "sup_a", True),
        MemberSpec("sup_unselected", "sup_unselected", "supervisor::u", "supervisor", "未入选主管", "sup_u", False),
        MemberSpec("exp_1", "exp_1", "expert::1", "expert", "专家1", "exp_1", False),
    )
    spec = RunSpec(
        session_id="s_p53",
        run_id="r_p53",
        user_message_id="u_p53",
        mode="risk",
        config_version=1,
        settings=cfg,
        roster=roster,
    )

    seen_prompts = []

    class _FakeLLM:
        def __init__(self, tier: str):
            self.tier = tier

        async def chat(self, messages, tools=None, **kwargs):
            sys_txt = messages[0].content if messages else ""
            usr_txt = messages[-1].content if messages else ""
            seen_prompts.append((self.tier, sys_txt, usr_txt))
            if self.tier == "large":
                return SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps({
                        "public_post": "开场",
                        "next_question": "请分析",
                        "assigned_supervisors": ["sup_a"],
                        "checks": {"ok": True},
                        "draft_final": "最终答复",
                    }, ensure_ascii=False)),
                    usage={"total_tokens": 50},
                )
            if "你收到一条来自队友的私信" in sys_txt:
                return SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps({
                        "decision": "reply_only",
                        "reply_body": "专家收到",
                        "has_new_clue": False,
                    }, ensure_ascii=False)),
                    usage={"total_tokens": 40},
                )
            return SimpleNamespace(
                message=SimpleNamespace(content=json.dumps({
                    "public_post": "主管A报告",
                    "has_new_evidence": True,
                    "private_requests": [
                        {"to": "sup_unselected", "body": "不应送达未入选主管"},
                        {"to": "exp_1", "body": "请专家1协助核查"},
                    ],
                }, ensure_ascii=False)),
                usage={"total_tokens": 60},
            )

    caller = RealRiskModelCaller(client_provider=lambda tier: _FakeLLM(tier))
    res = await run_risk_session(
        spec=spec,
        user_input="测试专家协议与私聊成员范围",
        caller=caller,
        repo=rrepo,
        private_repo=prepo,
        final_message_id_factory=lambda _: "msg_p53",
    )
    assert res["state"] == "completed"

    # 1. 提示词协议字段核验
    open_sys, open_usr = seen_prompts[0][1], seen_prompts[0][2]
    assert "assigned_supervisors" in open_sys
    assert "sup_a" in open_usr
    sup_prompts = [(s, u) for t, s, u in seen_prompts if t == "supervisor" and "private_requests" in s]
    assert len(sup_prompts) >= 1
    assert "exp_1" in sup_prompts[0][1]

    # 2. 成员登记含专家，且私聊仅送达获准的 exp_1，未送达未入选的 sup_unselected
    members = rrepo.list_members("r_p53")
    assert any(m["member_id"] == "exp_1" and m["tier"] == "expert" for m in members)

    threads = prepo.list_threads_for_user("s_p53", "r_p53")
    assert len(threads) == 1
    pair = {threads[0]["member_lo"], threads[0]["member_hi"]}
    assert pair == {"sup_a", "exp_1"}
