"""Falsification-first tests for Risk parity (evidence_rule/images/contextPressure), turn-end memory extraction, and mutation tool coverage."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest


# ── 1. Mutation tool coverage ──
@pytest.mark.asyncio
async def test_mutation_tools_cover_side_effect_tools_and_exclude_readonly(tmp_path):
    from infra.tool_manager import ToolManager
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.plugins.cortexflow import start_cortexflow_plugin, stop_cortexflow_plugin
    from modules.security_system.tool_security_gate import ToolSecurityGate

    ToolManager()
    await start_cortexflow_plugin(db_path=tmp_path / "cf.db", sync_host_model=False)
    try:
        mut = ToolRegistry.get_mutation_tools()
        must_be_mut = {
            "write_text_file",
            "cortexflow_create_workflow",
            "cortexflow_update_workflow",
            "cortexflow_delete_workflow",
            "cortexflow_rollback_workflow",
            "cortexflow_run",
            "cortexflow_resume",
            "cortexflow_cancel",
            "browser_execute",
            "browser_click",
            "browser_type",
            "browser_select",
            "browser_open",
            "ui_find_and_click",
            "ui_type_at_element",
            "http_post",
        }
        missing = must_be_mut - mut
        assert not missing, f"副作用工具漏出 get_mutation_tools: {missing}"

        readonly = {"browser_snapshot", "browser_text", "browser_wait", "ui_hover_element", "cortexflow_list_versions"}
        false_pos = readonly & mut
        assert not false_pos, f"只读工具不应被误标为 mutation: {false_pos}"

        hp = ToolRegistry.get_tool("http_post")
        assert hp is not None and hp.risk_level == "MEDIUM" and hp.category == "mutation"

        gate = ToolSecurityGate(lite_model=None)
        for tname in ("cortexflow_create_workflow", "cortexflow_delete_workflow", "browser_execute", "ui_find_and_click", "http_post"):
            assert gate._is_eligible_workspace_write_grant(tname, "/ws/proj") is False
    finally:
        await stop_cortexflow_plugin()


@pytest.mark.asyncio
async def test_plan_mode_blocks_workflow_and_http_post_mutations(tmp_path):
    from infra.tool_manager import ToolManager
    from modules.plugins.cortexflow import start_cortexflow_plugin, stop_cortexflow_plugin
    from modules.security_system.tool_security_gate import ToolSecurityGate

    ToolManager()
    await start_cortexflow_plugin(db_path=tmp_path / "cf.db", sync_host_model=False)
    try:
        gate = ToolSecurityGate(lite_model=None)
        with (
            patch.object(ToolSecurityGate, "_execution_mode", new="plan"),
            patch("modules.security_system.tool_permission_controller.get_tool_permission_controller") as mp,
        ):
            mp.return_value.check_execution_permission.return_value = (True, "ok")
            mp.return_value.policy_version = "v1"
            for tname in ("cortexflow_create_workflow", "cortexflow_delete_workflow", "http_post", "browser_execute"):
                ok, reason = await gate.check(tname, {}, "large", "large_primary", session_id="sp")
                assert ok is False, f"plan 模式必须拦截 {tname}"
                assert "plan" in reason
    finally:
        await stop_cortexflow_plugin()


# ── 2. Risk mode: evidence_rule + image passthrough ──
@pytest.mark.asyncio
async def test_risk_prompts_include_evidence_rule_and_images_passthrough():
    from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel, RunSpec
    from modules.thinking.risk.model_caller import RealRiskModelCaller, make_default_decision_fn
    from modules.thinking.turn_images import clear_session_turn_images, set_session_turn_images, clear_turn_images

    seen_calls: list[tuple[str, list]] = []

    class FakeClient:
        def __init__(self, tier: str):
            self.tier = tier

        async def chat(self, messages, **kwargs):
            seen_calls.append((self.tier, messages))
            return SimpleNamespace(
                message=SimpleNamespace(content='{"public_post":"ok","draft_final":"ok","need_supervisors":true,"assigned_supervisors":["sup_1"],"decision":"decline"}'),
                usage=SimpleNamespace(total_tokens=12),
            )

    caller = RealRiskModelCaller(client_provider=lambda tier: FakeClient(tier))
    sup = MemberSpec(member_id="sup_1", instance_id="i1", owner_id="supervisor::s1", tier="supervisor", display_name="主管1", role="code")
    spec = RunSpec(
        session_id="risk_img_sess",
        run_id="rrun_1",
        user_message_id="u_1",
        mode="risk",
        config_version=1,
        settings=RiskSettingsModel(),
        roster=(sup,),
    )
    img_data = "data:image/png;base64,iVBORw0KGgo="
    set_session_turn_images("risk_img_sess", [img_data], description="截图显示一个登录按钮")
    clear_turn_images()
    try:
        def _img_switch(tier: str) -> bool:
            return tier == "large"

        with patch("modules.thinking.attachment_handler.is_image_enabled_for_tier", side_effect=_img_switch):
            await caller.call_commander_open(spec=spec, round_no=1, user_input="看图", board_posts=[], interjections=[])
            await caller.call_supervisor_report(spec=spec, supervisor=sup, round_no=1, question="查", board_posts=[])
            await caller.call_commander_review(spec=spec, round_no=1, question="查", reports=[], missing_members=[], board_posts=[])
            await caller.call_commander_finalize(spec=spec, user_input="看图", board_posts=[], stop_reason="done")

            budget = SimpleNamespace(
                reserve=lambda **kw: (True, "", "r1"),
                mark_dispatched=lambda _id: None,
                settle=lambda _id, actual_tokens=0: None,
            )
            decide = make_default_decision_fn(caller, spec, budget, datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=30))
            ctx = SimpleNamespace(
                recipient=sup,
                sender=sup,
                user_goal="看图",
                has_assignment=True,
                message_body="看看",
            )
            await decide(ctx)
    finally:
        clear_session_turn_images("risk_img_sess")
        clear_turn_images()

    assert len(seen_calls) == 5
    for idx, (tier, msgs) in enumerate(seen_calls):
        sys_text = msgs[0].content or ""
        user_msg = msgs[1]
        assert "事实边界" in sys_text, f"call #{idx} ({tier}) 缺少 EVIDENCE_RULE_HINT"
        if tier == "large":
            assert user_msg.images == [img_data], f"large 应直传原图 (call #{idx})"
        else:
            assert not user_msg.images, f"supervisor 未开图像直连不应传原图 (call #{idx})"
            assert "截图显示一个登录按钮" in (user_msg.content or ""), f"supervisor 应回退文字描述 (call #{idx})"


# ── 3. Risk contextPressure updates on budget.updated & turn end ──
@pytest.mark.asyncio
async def test_risk_emits_live_and_terminal_context_pressure(tmp_path, monkeypatch):
    from modules.database.connection import DatabaseManager, config as db_config
    from modules.database.risk_repo import RiskRepository
    from modules.thinking.risk.engine import run_risk_session
    from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel, RunSpec
    from modules.thinking.risk.model_caller import ModelTurnResult

    monkeypatch.setattr(db_config, "sqlite_path", str(tmp_path / "risk_cp.db"))
    mgr = DatabaseManager()
    mgr.initialize()
    repo = RiskRepository(mgr)

    emitted: list[dict] = []

    class FakeCaller:
        async def call_commander_open(self, **kwargs):
            return ModelTurnResult(public_post="直接回答", need_supervisors=False, draft_final="直接回答", tokens_used=1234)

    sup = MemberSpec(member_id="sup_1", instance_id="i1", owner_id="supervisor::s1", tier="supervisor", display_name="主管1", role="code")
    spec = RunSpec(
        session_id="risk_cp_sess",
        run_id="rrun_cp",
        user_message_id="u_cp",
        mode="risk",
        config_version=1,
        settings=RiskSettingsModel(round_policy="adaptive", min_rounds=0),
        roster=(sup,),
    )

    async def _emit(ev: dict):
        emitted.append(ev)

    res = await run_risk_session(
        spec=spec,
        user_input="你好",
        caller=FakeCaller(),
        repo=repo,
        emit_event=_emit,
        defer_finalize=True,
    )
    assert any(ev.get("event") == "budget.updated" and (ev.get("data") or {}).get("used_tokens") == 1234 for ev in emitted)
    assert res["usage"]["used_tokens"] == 1234


# ── 4. Turn-end memory extraction (serial, idempotent, retry on failure, respects toggle) ──
@pytest.mark.asyncio
async def test_extract_turn_memory_serial_dedup_retry_and_disabled(monkeypatch):
    import modules.memory.threshold_extract as te
    from config.settings import settings as cfg

    te._in_flight_owners.clear()
    te._pending_turn_queues.clear()
    te._extracted_turn_ids.clear()

    # 1) 开关关闭时不调用总结
    monkeypatch.setattr(cfg, "MEMORY_SUMMARY_ENABLED", False)
    calls: list[tuple[str, str, list]] = []

    async def fake_sum(sid, text, owner, *, source_refs=None):
        calls.append((sid, text, source_refs or []))
        return True

    monkeypatch.setattr(te, "_summarize", fake_sum)
    assert await te.extract_turn_memory("s1", "large::large_primary", user_text="u", assistant_text="a", assistant_msg_id="m0") is False
    assert calls == []

    # 2) 开启后单轮即抽 + 同 assistant_msg_id 去重
    monkeypatch.setattr(cfg, "MEMORY_SUMMARY_ENABLED", True)
    assert await te.extract_turn_memory("s1", "large::large_primary", user_text="我喜欢简洁", assistant_text="好的，以后简洁回答", user_msg_id="u1", assistant_msg_id="a1") is True
    assert await te.extract_turn_memory("s1", "large::large_primary", user_text="我喜欢简洁", assistant_text="好的，以后简洁回答", user_msg_id="u1", assistant_msg_id="a1") is False
    assert len(calls) == 1
    assert "我喜欢简洁" in calls[0][1] and "以后简洁回答" in calls[0][1]
    assert [r["message_id"] for r in calls[0][2]] == ["u1", "a1"]

    # 3) 失败时释放去重标记，允许下次重试
    async def fail_once(sid, text, owner, *, source_refs=None):
        calls.append((sid, "fail", []))
        return False

    monkeypatch.setattr(te, "_summarize", fail_once)
    assert await te.extract_turn_memory("s1", "large::large_primary", user_text="u2", assistant_text="a2", assistant_msg_id="a2") is False
    monkeypatch.setattr(te, "_summarize", fake_sum)
    assert await te.extract_turn_memory("s1", "large::large_primary", user_text="u2", assistant_text="a2", assistant_msg_id="a2") is True

    # 4) 同 owner 并发到达时串行排队，不丢第二轮、不重叠调用
    active = 0
    max_active = 0
    gate_ev = asyncio.Event()
    order: list[str] = []

    async def slow_sum(sid, text, owner, *, source_refs=None):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        order.append(source_refs[-1]["message_id"])
        if len(order) == 1:
            await gate_ev.wait()
        await asyncio.sleep(0.01)
        active -= 1
        return True

    monkeypatch.setattr(te, "_summarize", slow_sum)
    t1 = asyncio.create_task(te.extract_turn_memory("s1", "large::large_primary", user_text="u3", assistant_text="a3", assistant_msg_id="a3"))
    await asyncio.sleep(0.01)
    t2 = asyncio.create_task(te.extract_turn_memory("s1", "large::large_primary", user_text="u4", assistant_text="a4", assistant_msg_id="a4"))
    await asyncio.sleep(0.01)
    gate_ev.set()
    await asyncio.gather(t1, t2)
    assert max_active == 1
    assert order == ["a3", "a4"]
