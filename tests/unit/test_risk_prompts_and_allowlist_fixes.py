"""证伪式回归测试：Risk 工具白名单继承、提示词协议真相、私聊线程前文、脱敏回执与 risk_board_read。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from modules.database.risk_private_repo import RiskPrivateRepository
from modules.database.risk_repo import RiskRepository
from modules.thinking.risk.autonomous_executor import (
    make_tool_enabled_autonomous_runner_fn,
    resolve_role_tool_allowlist,
)
from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel, RunSpec
from modules.thinking.risk.engine import run_risk_session
from modules.thinking.risk.model_caller import (
    RealRiskModelCaller,
    _extract_member_allowed_tools,
    build_roster_from_settings,
)


def test_empty_tool_whitelist_inherits_default_instead_of_zero_tools():
    """复现 roles.yaml 默认 tool_whitelist: [] 被误解析为 () 并清空所有只读工具的缺陷。"""
    assert _extract_member_allowed_tools({"tool_whitelist": []}) is None
    assert _extract_member_allowed_tools({"allowed_tools": []}) is None
    assert _extract_member_allowed_tools({"tool_whitelist": ""}) is None
    assert _extract_member_allowed_tools({"tool_whitelist": ["read", "git_status"]}) == ("read", "git_status")
    # 畸形非列表/非字符串类型仍 fail-closed
    assert _extract_member_allowed_tools({"tool_whitelist": 123}) == ()

    class _FakeSettings:
        def get_agent_active(self, key: str) -> bool:
            return True

        def get_custom_agents(self):
            return []

    fake_idents = {
        "code_supervisor": {
            "tier": "supervisor",
            "name": "代码主管",
            "model_id": "supervisor_code_001",
            "tool_whitelist": [],
        },
        "query_supervisor": {
            "tier": "supervisor",
            "name": "查询主管",
            "model_id": "supervisor_query_001",
            "tool_whitelist": [],
        },
    }
    with patch("modules.thinking.identity.get_identities", return_value=fake_idents):
        roster = build_roster_from_settings(_FakeSettings())

    code_sup = next(m for m in roster if m.member_id == "supervisor_code_001")
    assert code_sup.allowed_tools is None

    # code_supervisor 未设显式 allowed_tools 时回退到 READONLY_TOOL_ALLOWLIST（运行期仍由 ToolSecurityGate 二次门控）
    allow = resolve_role_tool_allowlist(code_sup, check_kind="readonly_check")
    assert "read" in allow
    assert "list_directory" in allow
    assert "web_search" in allow
    # 副作用工具依然强制拦截
    assert "exec_command" not in allow
    assert "run_command" not in allow
    assert "memory_manage" not in allow


@pytest.mark.asyncio
async def test_risk_prompts_receipts_thread_history_and_privacy(tmp_path, monkeypatch):
    """验证：提示词讲清机制真相、收信人看到双人前文、总指挥只看到脱敏投递回执（无正文/无 thread_id）。"""
    from tests.unit.test_risk_main_chat_integration import _make_temp_db

    mgr = _make_temp_db(tmp_path, monkeypatch)
    rrepo = RiskRepository(mgr)
    prepo = RiskPrivateRepository(db_path=tmp_path / "priv_fix.db")

    secret_dm_1 = "CANARY_DM_MSG_ONE_9911"
    secret_dm_2 = "CANARY_DM_MSG_TWO_8822"

    cfg = RiskSettingsModel(
        round_policy="fixed",
        rounds=2,
        max_supervisors=2,
        supervisor_ids=["sup_a", "sup_b"],
        private_enabled=True,
        wake_supervisor_on_dm=True,
        private_exchanges_per_pair=2,
        max_model_calls=30,
    )
    roster = (
        MemberSpec("cmd", "cmd", "large::cmd", "large", "总指挥", "orchestrator", True),
        MemberSpec("sup_a", "sup_a", "supervisor::sup_a", "supervisor", "代码主管", "code_supervisor", True),
        MemberSpec("sup_b", "sup_b", "supervisor::sup_b", "supervisor", "查询主管", "query_supervisor", True),
    )
    spec = RunSpec(
        session_id="s_fix",
        run_id="r_fix",
        user_message_id="u_fix",
        mode="risk",
        config_version=1,
        settings=cfg,
        roster=roster,
    )

    prompts = []
    decision_prompts = []
    sup_a_round_prompts = []
    review_prompts = []
    sup_a_calls = {"n": 0}
    dm_calls = {"n": 0}

    class _FakeLLM:
        def __init__(self, tier: str):
            self.tier = tier

        async def chat(self, messages, tools=None, **kwargs):
            sys_txt = messages[0].content if messages else ""
            usr_txt = messages[-1].content if messages else ""
            prompts.append((self.tier, sys_txt, usr_txt))
            if "你收到一条来自队友的私信" in sys_txt:
                dm_calls["n"] += 1
                decision_prompts.append((sys_txt, usr_txt))
                if dm_calls["n"] == 1:
                    return SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps({
                            "decision": "reply_only",
                            "reply_body": secret_dm_2,
                            "has_new_clue": True,
                        }, ensure_ascii=False)),
                        usage={"total_tokens": 30},
                    )
                return SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps({
                        "decision": "reply_only",
                        "reply_body": "",
                        "has_new_clue": False,
                    }, ensure_ascii=False)),
                    usage={"total_tokens": 20},
                )
            if self.tier == "large":
                if "正在评审第" in sys_txt:
                    review_prompts.append((sys_txt, usr_txt))
                return SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps({
                        "need_supervisors": True,
                        "public_post": "开场/评审",
                        "next_question": "继续核查",
                        "assigned_supervisors": ["sup_a", "sup_b"],
                        "checks": {"goal_covered": True},
                        "draft_final": "最终答复",
                    }, ensure_ascii=False)),
                    usage={"total_tokens": 40},
                )
            if "代码主管" in sys_txt:
                sup_a_calls["n"] += 1
                sup_a_round_prompts.append((sys_txt, usr_txt))
                reqs = [{"to": "sup_b", "body": secret_dm_1}] if sup_a_calls["n"] == 1 else []
                return SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps({
                        "public_post": "代码主管报告",
                        "has_new_evidence": True,
                        "private_requests": reqs,
                    }, ensure_ascii=False)),
                    usage={"total_tokens": 40},
                )
            return SimpleNamespace(
                message=SimpleNamespace(content=json.dumps({
                    "public_post": "查询主管报告",
                    "has_new_evidence": True,
                    "private_requests": [],
                }, ensure_ascii=False)),
                usage={"total_tokens": 40},
            )

    caller = RealRiskModelCaller(client_provider=lambda tier: _FakeLLM(tier))
    res = await run_risk_session(
        spec=spec,
        user_input="测试私聊与黑板机制",
        caller=caller,
        repo=rrepo,
        private_repo=prepo,
        final_message_id_factory=lambda _: "msg_fix",
    )
    assert res["state"] == "completed"

    # 1. 四个阶段的系统提示词必须讲清 Risk 原生机制（不误导模型找 send_message 工具）
    open_sys = next(s for t, s, _ in prompts if t == "large" and "总指挥" in s)
    assert "public_post" in open_sys
    sup_sys = sup_a_round_prompts[0][0]
    assert "parallel" in sup_sys and "sequential" in sup_sys
    assert "private_requests" in sup_sys
    assert "无需调用" in sup_sys or "不需要调用" in sup_sys

    # 2. 第二条私聊唤醒（回到 sup_a）必须看到同一双人线程前文 secret_dm_1
    assert len(decision_prompts) == 2
    assert secret_dm_1 in decision_prompts[1][1]
    assert secret_dm_2 in decision_prompts[1][1]

    # 3. 总指挥评审应收到非正文投递回执，且严禁出现私聊正文或 thread_id
    assert len(review_prompts) >= 1
    rev_sys, rev_usr = review_prompts[0]
    assert "投递回执" in rev_usr
    assert "代码主管" in rev_usr and "查询主管" in rev_usr
    assert "messages_posted=2" in rev_usr or "共 2 条消息" in rev_usr
    assert secret_dm_1 not in rev_usr
    assert secret_dm_2 not in rev_usr
    assert "rth_" not in rev_usr
    assert "goal_covered" in rev_sys

    # 4. 第 2 轮代码主管应能看到自己第 1 轮私聊的脱敏投递状态，且不含对方私聊正文
    assert len(sup_a_round_prompts) == 2
    assert "投递回执" in sup_a_round_prompts[1][1]
    assert secret_dm_2 not in sup_a_round_prompts[1][1]


@pytest.mark.asyncio
async def test_autonomous_executor_supports_scoped_risk_board_read(tmp_path, monkeypatch):
    """自主核查提供作用域受限的 risk_board_read，可读取当前 run 的 risk_public_posts 而非其他 run 或私聊。"""
    from tests.unit.test_risk_main_chat_integration import _make_temp_db

    mgr = _make_temp_db(tmp_path, monkeypatch)
    rrepo = RiskRepository(mgr)
    rrepo.create_run(
        session_id="s_b", run_id="r_this", client_request_id="c1",
        mode="risk", config_version=1, config_snapshot={},
    )
    rrepo.create_run(
        session_id="s_b", run_id="r_other", client_request_id="c2",
        mode="risk", config_version=1, config_snapshot={},
    )
    rrepo.append_public_post(
        run_id="r_this", round_no=1, sender_id="sup_a", sender_name="代码主管",
        sender_tier="supervisor", kind="report", body="VISIBLE_IN_THIS_RUN",
    )
    rrepo.append_public_post(
        run_id="r_other", round_no=1, sender_id="sup_x", sender_name="他人主管",
        sender_tier="supervisor", kind="report", body="SECRET_OTHER_RUN",
    )

    seen_user_prompts = []

    class _FakeCaller:
        def __init__(self):
            self.n = 0

        async def _invoke(self, tier, sys_prompt, user_prompt):
            seen_user_prompts.append((sys_prompt, user_prompt))
            self.n += 1
            if self.n == 1:
                return json.dumps({
                    "action": "tool_call",
                    "tool": "risk_board_read",
                    "params": {"run_id": "r_other", "limit": 20},
                }), {"total_tokens": 10}
            return json.dumps({
                "action": "final",
                "public_evidence": "已读取公共黑板",
                "private_reply": "ok",
                "has_new_clue": False,
            }), {"total_tokens": 10}

    sup = MemberSpec("sup_b", "sup_b", "supervisor::sup_b", "supervisor", "查询主管", "query_supervisor", True)
    runner = make_tool_enabled_autonomous_runner_fn(
        _FakeCaller(),
        session_id="s_b",
        public_repo=rrepo,
        run_id="r_this",
        security_check=lambda *args: __import__("asyncio").sleep(0, result=(True, "ok")),
    )
    out = await runner(sup, "确认当前 run 黑板是否已有代码主管发言", None, "readonly_check")
    assert out["tool_trace"][0]["tool"] == "risk_board_read"
    assert out["tool_trace"][0]["status"] == "ok"
    assert "risk_board_read" in seen_user_prompts[0][0]
    # 即使模型企图传 run_id="r_other"，服务端强制锁定 r_this，绝不越权读取其他 run
    assert "VISIBLE_IN_THIS_RUN" in seen_user_prompts[1][1]
    assert "SECRET_OTHER_RUN" not in seen_user_prompts[1][1]


@pytest.mark.asyncio
async def test_sequential_vs_parallel_dispatch_for_supervisors_and_experts(tmp_path, monkeypatch):
    """验证 sequential 模式下后位主管/专家立即可见前位同轮发帖，parallel 模式使用轮前快照；未授权专家不得入选。"""
    from tests.unit.test_risk_main_chat_integration import _make_temp_db

    mgr = _make_temp_db(tmp_path, monkeypatch)
    rrepo = RiskRepository(mgr)

    for mode in ("sequential", "parallel"):
        cfg = RiskSettingsModel(
            round_policy="fixed",
            rounds=1,
            max_supervisors=2,
            max_experts=1,
            dispatch_mode=mode,
            max_parallel=2,
            supervisor_ids=["sup_a", "sup_b"],
            private_enabled=False,
            max_model_calls=20,
        )
        roster = (
            MemberSpec("cmd", "cmd", "large::cmd", "large", "总指挥", "orchestrator", True),
            MemberSpec("sup_a", "sup_a", "supervisor::a", "supervisor", "代码主管", "code_supervisor", True),
            MemberSpec("sup_b", "sup_b", "supervisor::b", "supervisor", "查询主管", "query_supervisor", True),
            MemberSpec("exp_1", "exp_1", "expert::1", "expert", "审查专家", "code_reviewer", False),
            MemberSpec("exp_blocked", "exp_blocked", "expert::2", "expert", "超额专家", "tester", False),
        )
        spec = RunSpec(
            session_id=f"s_{mode}",
            run_id=f"r_{mode}",
            user_message_id=f"u_{mode}",
            mode="risk",
            config_version=1,
            settings=cfg,
            roster=roster,
        )

        seen_by_member = {}

        class _FakeLLM:
            def __init__(self, tier: str):
                self.tier = tier

            async def chat(self, messages, tools=None, **kwargs):
                sys_txt = messages[0].content if messages else ""
                usr_txt = messages[-1].content if messages else ""
                if self.tier == "large":
                    return SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps({
                            "need_supervisors": True,
                            "public_post": "开场",
                            "next_question": "请测试可见性",
                            "dispatch_mode": mode,
                            "assigned_supervisors": ["sup_a", "sup_b"],
                            "assigned_experts": ["exp_1", "exp_blocked"],
                            "checks": {"goal_covered": True},
                            "draft_final": "完成",
                        }, ensure_ascii=False)),
                        usage={"total_tokens": 20},
                    )
                if "代码主管" in sys_txt:
                    seen_by_member["sup_a"] = usr_txt
                    return SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps({
                            "public_post": "SUP_A_MARKER",
                            "has_new_evidence": True,
                        }, ensure_ascii=False)),
                        usage={"total_tokens": 20},
                    )
                if "查询主管" in sys_txt:
                    seen_by_member["sup_b"] = usr_txt
                    return SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps({
                            "public_post": "SUP_B_MARKER",
                            "has_new_evidence": True,
                        }, ensure_ascii=False)),
                        usage={"total_tokens": 20},
                    )
                if "审查专家" in sys_txt:
                    seen_by_member["exp_1"] = usr_txt
                    return SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps({
                            "public_post": "EXP_1_MARKER",
                            "has_new_evidence": True,
                        }, ensure_ascii=False)),
                        usage={"total_tokens": 20},
                    )
                seen_by_member["exp_blocked"] = usr_txt
                return SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps({"public_post": "SHOULD_NOT_RUN"}, ensure_ascii=False)),
                    usage={"total_tokens": 10},
                )

        caller = RealRiskModelCaller(client_provider=lambda tier: _FakeLLM(tier))
        res = await run_risk_session(
            spec=spec,
            user_input="测试顺序/并发",
            caller=caller,
            repo=rrepo,
            final_message_id_factory=lambda _: f"msg_{mode}",
        )
        assert res["state"] == "completed"
        assert "exp_1" in seen_by_member
        assert "exp_blocked" not in seen_by_member
        if mode == "sequential":
            assert "SUP_A_MARKER" in seen_by_member["sup_b"]
            assert "SUP_A_MARKER" in seen_by_member["exp_1"]
            assert "SUP_B_MARKER" in seen_by_member["exp_1"]
        else:
            assert "SUP_A_MARKER" not in seen_by_member["sup_b"]
            assert "SUP_A_MARKER" not in seen_by_member["exp_1"]


@pytest.mark.asyncio
async def test_risk_dm_tools_enforce_participant_isolation_and_limits(tmp_path):
    """验证 risk_dm_list/read/send 严格隔离参与者，拒绝第三者枚举/读取，并受配对与往返上限约束。"""
    prepo = RiskPrivateRepository(db_path=tmp_path / "dm_tools.db")
    sup_a = MemberSpec("sup_a", "sup_a", "supervisor::a", "supervisor", "代码主管", "code_supervisor", True)
    sup_b = MemberSpec("sup_b", "sup_b", "supervisor::b", "supervisor", "查询主管", "query_supervisor", True)
    outsider = MemberSpec("cmd", "cmd", "large::cmd", "large", "总指挥", "orchestrator", True)
    members = {"sup_a": sup_a, "sup_b": sup_b, "cmd": outsider}

    th = prepo.get_or_create_thread(session_id="s_dm", run_id="r_dm", member_a="sup_a", member_b="sup_b")
    prepo.post_message(thread_id=th["thread_id"], sender_id="sup_a", body="PRIVATE_PAIR_SECRET_77")

    class _StepCaller:
        def __init__(self, actions):
            self._actions = list(actions)
            self.prompts = []

        async def _invoke(self, tier, sys_prompt, user_prompt):
            self.prompts.append((sys_prompt, user_prompt))
            return json.dumps(self._actions.pop(0), ensure_ascii=False), {"total_tokens": 10}

    # 1) 参与者 sup_b 可以 list -> read -> send
    caller_b = _StepCaller([
        {"action": "tool_call", "tool": "risk_dm_list", "params": {}},
        {"action": "tool_call", "tool": "risk_dm_read", "params": {"thread_id": th["thread_id"]}},
        {"action": "tool_call", "tool": "risk_dm_send", "params": {"to": "sup_a", "body": "ACK_FROM_B"}},
        {"action": "final", "private_reply": "done", "has_new_clue": False},
    ])
    runner_b = make_tool_enabled_autonomous_runner_fn(
        caller_b,
        session_id="s_dm",
        private_repo=prepo,
        members_by_id=members,
        private_enabled=True,
        run_id="r_dm",
        max_tool_steps=4,
    )
    out_b = await runner_b(sup_b, "检查并回复私聊", None, "readonly_check")
    assert [t["status"] for t in out_b["tool_trace"]] == ["ok", "ok", "ok"]
    assert "PRIVATE_PAIR_SECRET_77" in caller_b.prompts[2][1]
    msgs = prepo.read_messages_for_member(thread_id=th["thread_id"], member_id="sup_a")
    assert any(m["body"] == "ACK_FROM_B" for m in msgs)

    # 2) 第三人（总指挥）调用 list 拿不到他人线程，强行 read 返回 denied 且绝不泄露正文
    caller_out = _StepCaller([
        {"action": "tool_call", "tool": "risk_dm_list", "params": {}},
        {"action": "tool_call", "tool": "risk_dm_read", "params": {"thread_id": th["thread_id"]}},
        {"action": "final", "private_reply": "denied", "has_new_clue": False},
    ])
    runner_out = make_tool_enabled_autonomous_runner_fn(
        caller_out,
        session_id="s_dm",
        private_repo=prepo,
        members_by_id=members,
        private_enabled=True,
        run_id="r_dm",
        max_tool_steps=3,
    )
    out_cmd = await runner_out(outsider, "越权读取", None, "readonly_check")
    assert out_cmd["tool_trace"][0]["status"] == "ok"
    assert '"count": 0' in caller_out.prompts[1][1]
    assert out_cmd["tool_trace"][1]["status"] == "denied"
    assert out_cmd["tool_trace"][1]["reason"] == "member_not_participant"
    assert all("PRIVATE_PAIR_SECRET_77" not in p[1] for p in caller_out.prompts)

