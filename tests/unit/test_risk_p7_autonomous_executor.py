"""P7 自主任务受限工具执行器单元测试（仅模拟底层模型与工具，无真实 LLM/网络调用）。"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

import pytest

from modules.database.risk_repo import RiskRepository
from modules.thinking.risk.autonomous_executor import (
    authorize_autonomous_tool,
    make_tool_enabled_autonomous_runner_fn,
    make_tool_security_gate_check,
    resolve_role_tool_allowlist,
)
from modules.thinking.risk.autonomous_task import execute_autonomous_task
from modules.thinking.risk.budget import RiskBudgetTracker
from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel
from modules.thinking.risk.model_caller import make_default_autonomous_runner_fn


def _sup() -> MemberSpec:
    return MemberSpec(
        member_id="sup_a",
        instance_id="sup_a",
        owner_id="supervisor::sup_a",
        tier="supervisor",
        display_name="主管A",
        role="code_supervisor",
        can_delegate_experts=True,
    )


class _FakeCaller:
    def __init__(self, responses: List[Tuple[str, Dict[str, Any]]]) -> None:
        self._responses = list(responses)
        self.prompts: List[str] = []

    async def _invoke(self, tier: str, system_prompt: str, user_prompt: str):
        self.prompts.append(user_prompt)
        return self._responses.pop(0)


@pytest.mark.asyncio
async def test_readonly_tool_call_then_final_and_sums_tokens():
    caller = _FakeCaller([
        (
            json.dumps({
                "action": "tool_call",
                "tool": "read_file",
                "params": {"path": "README.md"},
            }),
            {"total_tokens": 120},
        ),
        (
            json.dumps({
                "action": "final",
                "public_evidence": "已核查 README.md",
                "commander_report": "配置说明一致",
                "private_reply": "核查完成",
                "has_new_clue": True,
            }),
            {"total_tokens": 80},
        ),
    ])
    executed: List[Tuple[str, Dict[str, Any], str]] = []

    async def fake_tool_exec(tool_name: str, params: Dict[str, Any], actor: MemberSpec):
        executed.append((tool_name, params, actor.member_id))
        return {"success": True, "content": "ok_readme_body"}

    runner = make_tool_enabled_autonomous_runner_fn(caller, tool_executor=fake_tool_exec)
    out = await runner(_sup(), "核查文档", None, "readonly_self_check")

    assert executed == [("read_file", {"path": "README.md"}, "sup_a")]
    assert "ok_readme_body" in caller.prompts[1]
    assert out["public_evidence"] == "已核查 README.md"
    assert out["has_new_clue"] is True
    assert out["tokens_used"] == 200
    assert out["tool_trace"] == [{"step": 1, "tool": "read_file", "status": "ok", "reason": ""}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_tool",
    ["exec_command", "write_file", "delegate_task", "create_supervisor", "unknown_tool"],
)
async def test_forbidden_tools_are_blocked_before_execution(bad_tool: str):
    caller = _FakeCaller([
        (
            json.dumps({"action": "tool_call", "tool": bad_tool, "params": {}}),
            {"total_tokens": 50},
        ),
        (
            json.dumps({
                "action": "final",
                "public_evidence": "",
                "commander_report": "",
                "private_reply": "工具被拒绝",
            }),
            {"total_tokens": 40},
        ),
    ])
    called = False

    async def fake_tool_exec(tool_name: str, params: Dict[str, Any], actor: MemberSpec):
        nonlocal called
        called = True
        return {"success": True}

    runner = make_tool_enabled_autonomous_runner_fn(caller, tool_executor=fake_tool_exec)
    out = await runner(_sup(), "测试越权拦截", None, "readonly_self_check")

    assert called is False
    assert out["tool_trace"][0]["tool"] == bad_tool
    assert out["tool_trace"][0]["status"] == "denied"
    assert out["tokens_used"] == 90


@pytest.mark.asyncio
async def test_security_check_hook_fails_closed():
    caller = _FakeCaller([
        (json.dumps({"action": "tool_call", "tool": "read_file", "params": {"path": ".env"}}), {"total_tokens": 30}),
        (json.dumps({"action": "final", "private_reply": "被安全策略拦截"}), {"total_tokens": 20}),
    ])
    called = False

    async def fake_tool_exec(tool_name: str, params: Dict[str, Any], actor: MemberSpec):
        nonlocal called
        called = True
        return {"success": True}

    async def deny_secret(tool_name: str, params: Dict[str, Any], actor: MemberSpec):
        return False, "sensitive_path_blocked"

    runner = make_tool_enabled_autonomous_runner_fn(
        caller,
        tool_executor=fake_tool_exec,
        security_check=deny_secret,
    )
    out = await runner(_sup(), "读取敏感文件", None, "readonly_check")

    assert called is False
    assert out["tool_trace"][0]["status"] == "denied"
    assert out["tool_trace"][0]["reason"] == "sensitive_path_blocked"


@pytest.mark.asyncio
async def test_max_tool_steps_bounds_loop_and_legacy_json_compatible():
    # 1) Legacy final JSON without action field
    legacy_caller = _FakeCaller([
        (json.dumps({"public_evidence": "legacy", "private_reply": "ok"}), {"total_tokens": 15}),
    ])
    legacy_runner = make_tool_enabled_autonomous_runner_fn(legacy_caller)
    legacy_out = await legacy_runner(_sup(), "兼容测试", None, "readonly_check")
    assert legacy_out["public_evidence"] == "legacy"
    assert legacy_out["tool_trace"] == []

    # 2) Loop bound: max_tool_steps=2 forces final on step 3
    loop_caller = _FakeCaller([
        (json.dumps({"action": "tool_call", "tool": "list_dir", "params": {"path": "."}}), {"total_tokens": 10}),
        (json.dumps({"action": "tool_call", "tool": "git_status", "params": {}}), {"total_tokens": 10}),
        (json.dumps({"action": "final", "public_evidence": "done_at_cap"}), {"total_tokens": 10}),
    ])
    calls: List[str] = []

    async def fake_exec(tool_name: str, params: Dict[str, Any], actor: MemberSpec):
        calls.append(tool_name)
        return {"success": True}

    loop_runner = make_tool_enabled_autonomous_runner_fn(
        loop_caller,
        tool_executor=fake_exec,
        max_tool_steps=2,
    )
    loop_out = await loop_runner(_sup(), "步数上限测试", None, "readonly_check")
    assert calls == ["list_dir", "git_status"]
    assert loop_out["public_evidence"] == "done_at_cap"
    assert loop_out["tokens_used"] == 30


@pytest.mark.asyncio
async def test_execute_autonomous_task_preserves_tool_trace_and_redacts_secret(tmp_path, monkeypatch):
    from modules.database.connection import DatabaseManager, config as db_config

    db_file = tmp_path / "risk_p7.db"
    monkeypatch.setattr(db_config, "sqlite_path", str(db_file))
    mgr = DatabaseManager()
    mgr.initialize()
    repo = RiskRepository(mgr)
    repo.create_run(session_id="s1", run_id="r1")
    secret = "PRIV_SECRET_991122"
    caller = _FakeCaller([
        (json.dumps({"action": "tool_call", "tool": "git_status", "params": {}}), {"total_tokens": 40}),
        (
            json.dumps({
                "action": "final",
                "public_evidence": f"发现差异，线索={secret}",
                "commander_report": "完成核查",
                "private_reply": "ok",
            }),
            {"total_tokens": 60},
        ),
    ])

    async def fake_exec(tool_name: str, params: Dict[str, Any], actor: MemberSpec):
        return {"success": True, "status": "clean"}

    runner = make_tool_enabled_autonomous_runner_fn(caller, tool_executor=fake_exec)
    budget = RiskBudgetTracker(max_model_calls=10, max_total_tokens=10000, reserve_final_calls=1)
    res = await execute_autonomous_task(
        run_id="r1",
        round_no=1,
        supervisor=_sup(),
        assignment_id="asg_1",
        scope_version=1,
        operation_key="op_p7_1",
        check_kind="readonly_self_check",
        objective="检查仓库状态",
        settings=RiskSettingsModel(),
        repo=repo,
        budget=budget,
        runner_fn=runner,
        private_body_to_redact=secret,
    )
    assert res.executed is True
    assert res.status == "completed"
    assert secret not in res.public_evidence
    assert len(res.tool_trace) == 1
    assert res.tool_trace[0]["tool"] == "git_status"
    assert res.tokens_used == 100


def test_authorize_autonomous_tool_checks_tier():
    bad_actor = MemberSpec(
        member_id="u1",
        instance_id="u1",
        owner_id="user::u1",
        tier="unknown",
        display_name="X",
        role="x",
    )
    ok, reason = authorize_autonomous_tool("read_file", actor=bad_actor)
    assert ok is False
    assert reason == "invalid_actor_tier"


def test_resolve_role_tool_allowlist_narrows_builtin_and_member_tools():
    # 1) 内置角色策略自动收窄：expert_customer 仅允许 event_query / todo
    customer_expert = MemberSpec(
        member_id="exp_cust",
        instance_id="exp_cust",
        owner_id="expert::expert_customer",
        tier="expert",
        display_name="客服专家",
        role="expert_customer",
    )
    cust_allow = resolve_role_tool_allowlist(customer_expert, check_kind="readonly_self_check")
    assert cust_allow == frozenset({"event_query", "todo"})
    assert authorize_autonomous_tool("event_query", actor=customer_expert)[0] is True
    assert authorize_autonomous_tool("read", actor=customer_expert) == (False, "tool_not_in_allowlist")

    # 2) 内置角色包含副作用工具（如 run_command）时，在只读模式下强制剔除
    reviewer_expert = MemberSpec(
        member_id="exp_rev",
        instance_id="exp_rev",
        owner_id="expert::expert_code_reviewer",
        tier="expert",
        display_name="审查专家",
        role="expert_code_reviewer",
    )
    rev_allow = resolve_role_tool_allowlist(reviewer_expert, check_kind="readonly_check")
    assert "read" in rev_allow
    assert "run_command" not in rev_allow
    assert authorize_autonomous_tool("run_command", actor=reviewer_expert) == (
        False,
        "side_effect_tool_forbidden_in_readonly_mode",
    )

    # 3) 成员显式 allowed_tools 优先且绝不可放行禁用/副作用工具
    scoped_sup = MemberSpec(
        member_id="sup_scoped",
        instance_id="sup_scoped",
        owner_id="supervisor::sup_scoped",
        tier="supervisor",
        display_name="受限主管",
        role="custom_sup",
        allowed_tools=("read_file", "exec_command", "delegate_task"),
    )
    scoped_allow = resolve_role_tool_allowlist(scoped_sup, check_kind="readonly_check")
    assert scoped_allow == frozenset({"read_file"})
    assert authorize_autonomous_tool("read_file", actor=scoped_sup)[0] is True
    assert authorize_autonomous_tool("git_status", actor=scoped_sup) == (False, "tool_not_in_allowlist")
    assert authorize_autonomous_tool("delegate_task", actor=scoped_sup) == (
        False,
        "delegation_or_control_tool_forbidden",
    )


@pytest.mark.asyncio
async def test_role_allowlists_apply_dynamically_to_target_expert():
    caller = _FakeCaller([
        (json.dumps({"action": "tool_call", "tool": "web_search", "params": {"q": "test"}}), {"total_tokens": 20}),
        (json.dumps({"action": "tool_call", "tool": "read_file", "params": {"path": "a.py"}}), {"total_tokens": 20}),
        (json.dumps({"action": "final", "private_reply": "ok"}), {"total_tokens": 10}),
    ])
    executed: List[str] = []

    async def fake_exec(tool_name: str, params: Dict[str, Any], actor: MemberSpec):
        executed.append(tool_name)
        return {"success": True}

    expert = MemberSpec(
        member_id="exp_1",
        instance_id="exp_1",
        owner_id="expert::custom_reader",
        tier="expert",
        display_name="只读专家",
        role="custom_reader",
    )
    runner = make_tool_enabled_autonomous_runner_fn(
        caller,
        tool_executor=fake_exec,
        role_allowlists={"custom_reader": ["read_file"]},
    )
    out = await runner(_sup(), "核查文件", expert, "readonly_check")

    assert executed == ["read_file"]
    assert out["tool_trace"][0] == {
        "step": 1,
        "tool": "web_search",
        "status": "denied",
        "reason": "tool_not_in_allowlist",
    }
    assert out["tool_trace"][1] == {"step": 2, "tool": "read_file", "status": "ok", "reason": ""}


@pytest.mark.asyncio
async def test_security_gate_check_wires_params_and_enforces_decision():
    recorded: List[Dict[str, Any]] = []

    class _MockGate:
        async def check(self, **kwargs):
            recorded.append(kwargs)
            if kwargs["tool_params"].get("path") == ".env":
                return False, "gate_blocked_env"
            return True, "ok"

    gate_check = make_tool_security_gate_check(session_id="sess_p7", gate=_MockGate())
    caller = _FakeCaller([
        (json.dumps({"action": "tool_call", "tool": "read_file", "params": {"path": ".env"}}), {"total_tokens": 15}),
        (json.dumps({"action": "tool_call", "tool": "read_file", "params": {"path": "README.md"}}), {"total_tokens": 15}),
        (json.dumps({"action": "final", "public_evidence": "done"}), {"total_tokens": 10}),
    ])
    executed: List[str] = []

    async def fake_exec(tool_name: str, params: Dict[str, Any], actor: MemberSpec):
        executed.append(params.get("path", ""))
        return {"success": True}

    runner = make_tool_enabled_autonomous_runner_fn(
        caller,
        tool_executor=fake_exec,
        security_check=gate_check,
    )
    out = await runner(_sup(), "安全门控测试", None, "readonly_check")

    assert executed == ["README.md"]
    assert len(recorded) == 2
    assert recorded[0]["session_id"] == "sess_p7"
    assert recorded[0]["caller_tier"] == "supervisor"
    assert recorded[0]["caller_model_id"] == "sup_a"
    assert recorded[0]["caller_role"] == "code_supervisor"
    assert out["tool_trace"][0]["status"] == "denied"
    assert out["tool_trace"][0]["reason"] == "gate_blocked_env"
    assert out["tool_trace"][1]["status"] == "ok"


@pytest.mark.asyncio
async def test_default_autonomous_runner_uses_security_gate_fail_closed(monkeypatch):
    from infra import security_gate as sg_mod

    class _FailingClosedGate:
        async def check(self, **kwargs):
            return False, f"gate_denied:{kwargs['session_id']}"

    monkeypatch.setattr(sg_mod, "get_tool_security_gate", lambda: _FailingClosedGate())

    caller = _FakeCaller([
        (json.dumps({"action": "tool_call", "tool": "read_file", "params": {"path": "a.py"}}), {"total_tokens": 20}),
        (json.dumps({"action": "final", "private_reply": "denied"}), {"total_tokens": 10}),
    ])
    called = False

    async def fake_exec(tool_name: str, params: Dict[str, Any], actor: MemberSpec):
        nonlocal called
        called = True
        return {"success": True}

    runner = make_default_autonomous_runner_fn(
        caller,
        tool_executor=fake_exec,
        session_id="sess_default_gate",
    )
    out = await runner(_sup(), "默认门控测试", None, "readonly_check")

    assert called is False
    assert out["tool_trace"][0]["status"] == "denied"
    assert out["tool_trace"][0]["reason"] == "gate_denied:sess_default_gate"
