"""逐条检查 Risk 真实模型请求、原生工具回包、共享预算与持久化边界。"""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from infra.model.base_model import ChatMessage, ChatResponse, ToolCall
from modules.database import session_repo
from modules.database.connection import DatabaseManager, config as db_config
from modules.database.risk_repo import RiskRepository
from modules.security_system.tool_permission_controller import get_tool_permission_controller
from modules.thinking.context import preview
from modules.thinking.core.model_runner import ModelRunner
from modules.thinking.core.workflow_react import ReActSubflow
from modules.thinking.risk.budget import RiskBudgetTracker, TurnBudget, TurnBudgetExhausted
from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel, RunSpec
from modules.thinking.risk.engine import run_risk_session
from modules.thinking.risk.model_caller import (
    RealRiskModelCaller, build_roster_from_settings, make_default_autonomous_runner_fn,
    make_default_decision_fn,
)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(db_config, "sqlite_path", str(tmp_path / "risk.db"))
    mgr = DatabaseManager()
    mgr.initialize()
    monkeypatch.setattr(session_repo, "get_db_manager", lambda: mgr)
    sessions = session_repo.SessionRepository()
    monkeypatch.setattr(session_repo, "get_session_repo", lambda: sessions)
    monkeypatch.setattr("infra.security_gate.get_tool_permission_controller", get_tool_permission_controller)
    gate = AsyncMock(return_value=(True, "ok"))
    monkeypatch.setattr("infra.security_gate.get_tool_security_gate", lambda: SimpleNamespace(check=gate))
    execute = Mock(return_value=SimpleNamespace(success=True, result="evidence-9421"))
    from infra.mcp.factory import get_mcp_tool_service
    service = get_mcp_tool_service()
    monkeypatch.setattr(service, "execute", execute)
    monkeypatch.setattr(service, "check_receipt", lambda req: None)
    monkeypatch.setattr(ModelRunner, "_push_tool_event", Mock())
    cmd = MemberSpec("cmd", "cmd", "large::large_primary", "large", "总指挥", "orchestrator")
    sup = MemberSpec("sup", "sup", "supervisor::sup", "supervisor", "代码主管", "code_supervisor",
                     allowed_tools=("list_directory", "delegate_task", "write_text_file"))
    cfg = RiskSettingsModel(round_policy="fixed", rounds=1, max_supervisors=1,
                            private_enabled=False, max_model_calls=5, deep_recall="off")
    spec = RunSpec("s_native", "r_native", "u_native", "risk", 1, cfg, roster=(cmd, sup))
    yield SimpleNamespace(spec=spec, repo=RiskRepository(mgr), sessions=sessions, gate=gate, execute=execute)
    preview.clear_context_snapshot(spec.session_id)


def reply(content="", *calls, tokens=12):
    return ChatResponse(ChatMessage("assistant", content, tool_calls=list(calls) or None),
                        usage=SimpleNamespace(total_tokens=tokens))


def names(tools):
    return {schema["function"]["name"] for schema in tools}


def test_frozen_active_identity_and_policy_do_not_embed_secrets(monkeypatch):
    raw = {"lead": {"name": "当班指挥", "role": "lead", "model_id": "lead_2", "tier": "large",
                    "personality": "逐条核对交付", "speaking_style": "严谨", "expertise": ["合约"],
                    "api_key": "SHOULD_NOT_LEAK", "tool_whitelist": ["read"]},
           "other": {"tier": "large", "model_id": "other_1"}}
    monkeypatch.setattr("modules.thinking.identity.get_identities", lambda: raw)
    monkeypatch.setattr("modules.thinking.multi_model_orchestrator.resolve_active_large_role", lambda: "lead")
    lead, = build_roster_from_settings(SimpleNamespace(get_custom_agents=lambda: []))
    raw["lead"]["personality"] = "变更后的身份"
    assert lead.owner_id == "large::lead_2" and lead.allowed_tools == ("read",)
    assert all(x in lead.identity_prompt for x in ("逐条核对交付", "严谨", "合约", "总指挥验收门禁"))
    assert "SHOULD_NOT_LEAK" not in repr(lead)
    assert "delegate_task" not in lead.identity_prompt


@pytest.mark.asyncio
async def test_round_and_agent_tool_gate_share_budget_and_real_snapshot(env, monkeypatch):
    seen = []
    graphs = []
    run = ReActSubflow.run_scoped

    async def inspect_graph(self, **kw):
        graphs.append(self.engine)
        return await run(self, **kw)

    monkeypatch.setattr(ReActSubflow, "run_scoped", inspect_graph)

    class Client:
        async def chat(self, messages, tools, **kwargs):
            seen.append((messages, names(tools), env.sessions.get_context_snapshot(env.spec.session_id)))
            return [
                reply('{"public_post":"开场","assigned_supervisors":["sup"]}'),
                reply("", ToolCall("a", "list_directory", '{"path":"."}'),
                      ToolCall("b", "delegate_task"), ToolCall("c", "write_text_file")),
                reply('{"public_post":"已核实"}'),
                reply('{"public_post":"符合","checks":{"ok":true}}'),
                reply('{"draft_final":"交付完成"}'),
            ][len(seen) - 1]

    result = await run_risk_session(
        spec=env.spec, user_input="核查项目", caller=RealRiskModelCaller(client_provider=lambda tier: Client()),
        repo=env.repo, recaller=SimpleNamespace(recall_for_owner=AsyncMock(return_value=None), stats=lambda: {}),
    )
    assert result["completed_rounds"] == 1 and result["final_response"] == "交付完成"
    assert len(graphs) == 4 and all(not graph.durable_event_log for graph in graphs)
    assert result["usage"]["settled_calls"] == 5 and result["usage"]["used_tokens"] == 60
    assert "总指挥验收门禁" in seen[0][0][0].content
    assert "任务拆解" in seen[1][0][0].content
    assert seen[1][1] == {"list_directory"}
    assert not any(t for _, t, _ in seen[2:])
    messages, _, snapshot = seen[2]
    assert [m.tool_call_id for m in messages[3:]] == ["a", "b", "c"]
    assert "evidence-9421" in messages[3].content
    assert all("拒绝" in m.content for m in messages[4:])
    assert snapshot["capture_mode"] == "risk" and snapshot["turn"] == 1
    assert [row["source"] for row in snapshot["last_sent_messages"]] == [
        "system", "current_input", "tool_call", "tool_result", "tool_result", "tool_result",
    ]
    assert env.gate.await_count == env.execute.call_count == 1
    assert env.execute.call_args.args[0].metadata["session_id"] == env.spec.session_id
    assert preview.build_context_preview(env.spec.session_id)["last_request"]["capture_mode"] == "risk"


@pytest.mark.asyncio
async def test_private_decision_and_native_investigation_do_not_publish(env, monkeypatch):
    spec = env.spec
    sup = spec.roster[1]
    calls = []
    private = "PRIVATE_CANARY_92"
    capture = Mock()
    monkeypatch.setattr(preview, "capture_context_snapshot", capture)

    class Client:
        async def chat(self, messages, tools=None, **kwargs):
            calls.append(messages)
            if len(calls) == 1:
                assert not tools and private in messages[1].content
                return reply('{"decision":"investigate"}')
            assert private not in str(messages)
            assert not names(tools).intersection({"run_pytest", "exec_command", "write_text_file", "delegate_task"})
            if len(calls) < 6:
                return reply("", ToolCall(f"id{len(calls)}", "list_directory", '{"path":"."}'))
            return reply('{"private_reply":"核查完成"}')

    caller = RealRiskModelCaller(client_provider=lambda tier: Client())
    tracker = RiskBudgetTracker(max_model_calls=9, max_total_tokens=100000)
    decide = make_default_decision_fn(caller, spec, tracker, datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=20))
    ctx = SimpleNamespace(recipient=sup, sender=spec.roster[0], user_goal="核查",
                          has_assignment=True, message_body=private)
    assert (await decide(ctx))["decision"] == "investigate"
    runner = make_default_autonomous_runner_fn(caller, session_id=spec.session_id, run_id=spec.run_id)
    ok, _, rid = tracker.reserve(category="autonomous")
    assert ok
    result = await runner.run_metered(sup, "检查文件", None, "readonly_check", budget=tracker, first_reservation=rid)
    assert len(result["tool_trace"]) == 4
    assert result["tokens_used"] == 60 and tracker.snapshot()["settled_tokens"] == 72
    assert tracker.snapshot()["settled_calls"] == 6
    assert env.execute.call_count == env.gate.await_count == 4
    capture.assert_not_called()
    ModelRunner._push_tool_event.assert_not_called()


@pytest.mark.asyncio
async def test_oversized_request_refunds_and_missing_permissions_give_no_tools(env, monkeypatch):
    tracker = RiskBudgetTracker(max_model_calls=5, max_total_tokens=1000)
    ok, _, rid = tracker.reserve(estimated_tokens=512)
    assert ok
    client = SimpleNamespace(chat=AsyncMock(return_value=reply('{"public_post":"完成"}')))
    caller = RealRiskModelCaller(client_provider=lambda tier: client)
    args = dict(spec=env.spec, round_no=1, board_posts=[], interjections=[])
    with pytest.raises(TurnBudgetExhausted):
        await caller.call_commander_open(**args, user_input="x"*4000, meter=TurnBudget(tracker, rid))
    assert tracker.snapshot()["used_calls"] == 0
    client.chat.assert_not_called()
    monkeypatch.setattr("infra.security_gate.get_tool_permission_controller", lambda: None)
    await caller.call_commander_open(**args, user_input="核查")
    assert client.chat.call_args.kwargs["tools"] == []


@pytest.mark.asyncio
async def test_cancel_during_tool_releases_unspent_followup(env):
    tracker = RiskBudgetTracker(max_model_calls=5, max_total_tokens=100000)
    ok, _, rid = tracker.reserve()
    assert ok
    client = SimpleNamespace(chat=AsyncMock(return_value=reply("", ToolCall("t1", "list_directory", '{"path":"."}'))))
    caller = RealRiskModelCaller(client_provider=lambda tier: client)
    env.gate.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await caller.call_supervisor_report(spec=env.spec, supervisor=env.spec.roster[1], round_no=1,
                                            question="核实", board_posts=[], meter=TurnBudget(tracker, rid))
    assert tracker.snapshot()["used_calls"] == tracker.snapshot()["settled_calls"] == 1
    env.execute.assert_not_called()

@pytest.mark.asyncio
async def test_parallel_reports_compete_for_single_spare_call(env):
    other = replace(env.spec.roster[1], member_id="other", instance_id="other", owner_id="supervisor::other")
    cfg = env.spec.settings.model_copy(update={"max_supervisors": 2, "max_model_calls": 6})
    spec = replace(env.spec, settings=cfg, roster=(*env.spec.roster, other))
    barrier = asyncio.Barrier(2)

    class Client:
        def __init__(self, tier):
            self.tier = tier

        async def chat(self, messages, tools, **kwargs):
            if self.tier == "large":
                return reply('{"public_post":"核验","draft_final":"已汇总"}')
            if len(messages) == 2:
                assert names(tools) == {"list_directory"}
                await barrier.wait()
                return reply("", ToolCall("a", "list_directory", '{"path":"."}'))
            assert not tools
            return reply('{"public_post":"完成"}')

    result = await run_risk_session(
        spec=spec, user_input="核查", caller=RealRiskModelCaller(client_provider=Client),
        repo=env.repo, recaller=SimpleNamespace(recall_for_owner=AsyncMock(return_value=None), stats=lambda: {}),
    )
    assert result["completed_rounds"] == 1 and result["final_response"] == "已汇总"
    assert env.execute.call_count == 1
    assert result["usage"]["settled_calls"] == 6
    assert result["usage"]["used_tokens"] == 72


@pytest.mark.asyncio
async def test_expert_tier_plan_and_private_cannot_run_tests(env, monkeypatch):
    from config.settings import settings
    tester = MemberSpec("qa", "qa", "expert::qa", "expert", "测试专家", "tester")
    spec = replace(env.spec, roster=(*env.spec.roster, tester))
    seen = []
    tiers = []

    class Client:
        def __init__(self, tier):
            tiers.append(tier)

        async def chat(self, messages, tools, **kwargs):
            seen.append(names(tools))
            assert "边界测试" in messages[0].content
            return reply('{"public_post":"核查完成"}')

    caller = RealRiskModelCaller(client_provider=Client)
    mode = "edit"
    monkeypatch.setattr(type(settings), "effective_execution_mode", property(lambda _: mode))
    args = dict(spec=spec, supervisor=tester, round_no=1, question="核查", board_posts=[])
    await caller.call_supervisor_report(**args)
    private = make_default_autonomous_runner_fn(caller, session_id=spec.session_id)
    await private(spec.roster[1], "查证", tester, "readonly_check")
    mode = "plan"
    await caller.call_supervisor_report(**args)
    assert tiers == ["expert"] * 3
    assert "run_pytest" in seen[0] and "run_pytest" not in seen[1] | seen[2]
    assert not set.union(*seen).intersection({"exec_command", "run_command", "write_text_file"})


@pytest.mark.asyncio
async def test_tool_round_never_streams_interim_text_or_uncounted_retry(env):
    streamed = []

    class Client:
        async def chat_stream(self, messages, tools, on_token, max_retries):
            assert max_retries == 1
            if len(messages) == 2:
                on_token("中间内容")
                return reply("", ToolCall("a", "list_directory", '{"path":"."}'))
            final = '{"need_supervisors":false,"draft_final":"最终答复"}'
            on_token(final)
            return reply(final)

    caller = RealRiskModelCaller(client_provider=lambda tier: Client())
    result = await caller.call_commander_open(spec=env.spec, round_no=1, user_input="检查",
                                               board_posts=[], interjections=[], on_delta=streamed.append)
    assert result.tokens_used == 24
    assert "".join(streamed) == result.draft_final == "最终答复"
