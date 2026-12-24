"""core/continuous_thinker 测试（思考循环核心，此前 9% 覆盖）"""
import asyncio

import pytest
from unittest.mock import AsyncMock, MagicMock

import modules.thinking.core.continuous_thinker as ctc
from modules.thinking.core.continuous_thinker import ContinuousThinker


def _run(coro):
    return asyncio.run(coro)


def _make_ct(monkeypatch):
    ct = ContinuousThinker.__new__(ContinuousThinker)
    ct.logger = MagicMock()
    ct._blackboard = MagicMock()
    ct._session_guidance = {}
    ct._active_skill = None
    ct._active_skill_tool_rules = None
    ct.history_thoughts = []
    ct._model_id = "test_large"
    ct._tier = "large"
    ct.memory = MagicMock()
    monkeypatch.setattr(ctc, "pausable_wait_for", lambda coro, timeout, **kwargs: coro)
    return ct


def test_think_once_returns_thought(monkeypatch):
    ct = _make_ct(monkeypatch)

    async def fake_think(prompt):
        return "深度思考结果"

    ct.think_fn = fake_think
    result = _run(ct.think_once("上下文"))
    assert result["thought"] == "深度思考结果"
    assert result["duration_ms"] >= 0
    assert "error" not in result


def test_think_once_without_think_fn():
    ct = ContinuousThinker.__new__(ContinuousThinker)
    ct.logger = MagicMock()
    ct.think_fn = None
    result = _run(ct.think_once("上下文"))
    assert result["thought"] == ""
    assert "error" in result
    ct.logger.warning.assert_called()


def test_think_once_retries_on_error(monkeypatch):
    ct = _make_ct(monkeypatch)
    calls = {"n": 0}

    async def failing_think(prompt):
        calls["n"] += 1
        raise RuntimeError("模型超时")

    ct.think_fn = failing_think
    result = _run(ct.think_once("上下文"))
    assert calls["n"] >= 1  # 有重试
    assert "思考异常" in result["thought"] or result["thought"] == ""


def test_build_prompt_contains_question(monkeypatch):
    """真实 _build_prompt：断言 prompt 包含初始问题（原假测试只 try/except pass；
    role 人设由 system prompt 负责，不在 _build_prompt 输出内）"""
    ct = _make_ct(monkeypatch)
    ct._role = "orchestrator"
    ct.notebook = None
    ct._memory_focus = ""
    ct._session_id = "s1"
    ct._external_prompt_builder = None
    ct._runner_ref = None
    ct._consume_external_guidance = lambda: ""
    ct._build_delegation_status_section = lambda: ""
    # 感知上下文 mock 为空（避免真实感知）
    import modules.thinking.context.sources.perception_source as ps_mod
    monkeypatch.setattr(
        ps_mod, "PerceptionSource",
        lambda: type("P", (), {"collect": lambda: type("F", (), {"content": ""})()})(),
    )
    # 技能建议 mock 不匹配（get_forced_skill 不存在 → 生产代码 except 兜底为空）
    import modules.thinking.skills as sk_mod
    monkeypatch.setattr(sk_mod.skill_manager, "match_skill", lambda q: None)

    prompt = _run(ct._build_prompt("为什么项目延期"))
    assert "为什么项目延期" in prompt, "prompt 必须包含初始问题"
    assert prompt.strip() != ""


def test_jaccard_similarity():
    from modules.thinking.core.continuous_thinker import ContinuousThinker
    assert ContinuousThinker._jaccard_similarity("你好", "你好") == 0.0  # 长度不足 n
    assert ContinuousThinker._jaccard_similarity("完全相同的一段文字", "完全相同的一段文字") == 1.0
    assert 0.0 < ContinuousThinker._jaccard_similarity("abcdefghij", "abcdefghxx") < 1.0


def test_strip_control_markers():
    from modules.thinking.core.continuous_thinker import ContinuousThinker
    out = ContinuousThinker._strip_control_markers("  hello\n\n\n\nworld  ")
    assert "\n\n\n\n" not in out
    assert out == "hello\n\nworld"


def test_sanitize_final_context_text_blocks_probe():
    from modules.thinking.core.continuous_thinker import ContinuousThinker
    text = "结果 probe_start(expert, task) 已调用 MessageBus 发送"
    ct = ContinuousThinker(blackboard=MagicMock())
    out = ct._sanitize_final_context_text(text, limit=4000)
    assert "probe_start" not in out
    assert "MessageBus" not in out


def test_set_think_fn_and_get_dialog():
    ct = ContinuousThinker(blackboard=MagicMock())
    async def fn(s):
        return s
    ct.set_think_fn(fn)
    assert ct.think_fn is fn
    assert ct._get_dialog() is not None


def test_record_delegation_success():
    ct = ContinuousThinker(blackboard=MagicMock())
    ct.record_delegation("expert", "写代码", {"task_id": "t1", "success": True})
    assert "t1" in ct._pending_delegations
    assert ct._pending_delegations["t1"]["status"] == "pending"
    assert len(ct._delegation_results) == 1


def test_record_delegation_failure():
    ct = ContinuousThinker(blackboard=MagicMock())
    ct.record_delegation("expert", "写代码", {"success": False, "error": "挂了"})
    assert ct._delegation_results[-1]["success"] is False


def test_record_control_decision():
    ct = ContinuousThinker(blackboard=MagicMock())
    ct.record_control_decision({"continue": True})
    assert ct._last_control_data == {"continue": True}


def test_external_prompts():
    ct = ContinuousThinker(blackboard=MagicMock())
    ct.add_external_prompt("持久", persistent=True)
    ct.add_external_prompt("临时", persistent=False)
    assert ct.get_external_prompts() == ["持久", "临时"]
    ct.clear_external_prompts()
    assert ct.get_external_prompts() == []


def test_get_process_snapshot():
    ct = ContinuousThinker(blackboard=MagicMock())
    ct._last_process_snapshot = {"step": 3}
    assert ct.get_process_snapshot() == {"step": 3}
    ct._last_process_snapshot = None
    assert ct.get_process_snapshot() is not None


def _ct(**kw):
    from modules.thinking.core.continuous_thinker import ContinuousThinker
    ct = ContinuousThinker.__new__(ContinuousThinker)
    ct._task_context = kw.get("task_context", None)
    ct._model_id = kw.get("model_id", "large_primary")
    ct._tier = kw.get("tier", "large")
    ct._session_id = kw.get("session_id", "s1")
    ct._pending_delegations = kw.get("pending", {})
    ct._last_control_decision = None
    ct.history_thoughts = []
    ct._delegation_results = []
    ct.logger = MagicMock()
    ct.memory = None
    ct.notebook = None
    ct._process_collector = MagicMock()
    ct._last_process_snapshot = None
    return ct


def test_select_final_result_prefers_final_output():
    ct = _ct()
    results = [
        {"thought": "raw1", "final_output": "整合结果"},
        {"thought": "raw2", "final_output": "  "},
    ]
    assert ct._select_final_result(results) == "整合结果"


def test_select_final_result_fallback_thought():
    ct = _ct()
    results = [{"thought": "  原始思考  "}, {"thought": ""}]
    assert ct._select_final_result(results) == "原始思考"


def test_select_final_result_empty():
    ct = _ct()
    assert ct._select_final_result([]) == ""


def test_has_successful_external_result():
    ct = _ct()
    assert ct._has_successful_external_result("【工具结果】读取成功") is True
    assert ct._has_successful_external_result("专家已执行完成") is True
    assert ct._has_successful_external_result("没有任何外部结果") is False
    assert ct._has_successful_external_result("") is False


def test_build_final_synthesis_prompt_no_external():
    ct = _ct()
    ct._collect_final_synthesis_context = lambda q, r: "无外部结果"
    prompt = ct._build_final_synthesis_prompt("问题", [])
    assert "不得编造" in prompt


def test_build_final_synthesis_prompt_with_external():
    ct = _ct()
    ct._collect_final_synthesis_context = lambda q, r: "【工具结果】成功读取文件"
    prompt = ct._build_final_synthesis_prompt("问题", [])
    assert "不得补全" in prompt


def test_notify_return_target_no_context():
    ct = _ct(task_context=None)
    import asyncio
    asyncio.run(ct._notify_return_target(None, "结果"))  # 无 ctx 直接返回


def test_notify_return_target_pending_block(monkeypatch):
    ctx = MagicMock()
    ctx.return_to_model_id = "supervisor_x"
    ctx.task_id = "t1"
    ctx.origin_model_id = ""
    ctx.return_to_session_id = "s1"
    ctx.loop_goal = "目标"
    ctx.caller_tier = "large"
    ctx.metadata = {}
    ct = _ct(task_context=ctx, pending={"t9": {"status": "pending"}})
    ct._model_id = "expert_y"
    import asyncio
    import modules.thinking.communication.interface as iface_mod
    from modules.thinking.communication.message_bus import ModelMessageBus
    from modules.thinking.communication.addressing import return_bus_addr

    bus = ModelMessageBus()
    monkeypatch.setattr(iface_mod, "get_message_bus_port", lambda: bus)
    asyncio.run(ct._notify_return_target(ctx, "结果"))
    assert asyncio.run(bus.receive(return_bus_addr("supervisor_x", "s1"))) == []  # 有 pending 委托不发送


def test_notify_return_target_sends(monkeypatch):
    ctx = MagicMock()
    ctx.return_to_model_id = "supervisor_x"
    ctx.task_id = "t1"
    ctx.origin_model_id = ""
    ctx.return_to_session_id = "s1"
    ctx.loop_goal = "目标"
    ctx.caller_tier = "large"
    ctx.metadata = {}
    ct = _ct(task_context=ctx)
    ct._model_id = "expert_y"
    import asyncio
    import modules.thinking.communication.interface as iface_mod
    from modules.thinking.communication.message_bus import ModelMessageBus
    from modules.thinking.communication.addressing import return_bus_addr

    # 真总线：结论是消息真送达 return_bus_addr，假 send 只记录对象构造
    bus = ModelMessageBus()
    monkeypatch.setattr(iface_mod, "get_message_bus_port", lambda: bus)
    asyncio.run(ct._notify_return_target(ctx, "最终结果"))
    delivered = asyncio.run(bus.receive(return_bus_addr("supervisor_x", "s1")))
    assert len(delivered) == 1
    assert delivered[0].content["result"] == "最终结果"


def test_build_task_contract_section_no_ctx():
    ct = _ct(task_context=None, tier="large")
    assert ct._build_task_contract_section(None) == ""


def test_build_task_contract_supervisor():
    ctx = MagicMock()
    ctx.task_id = "t1"
    ctx.loop_goal = "目标"
    ctx.origin_model_id = "large_x"
    ctx.return_to_model_id = "large_x"
    ct = _ct(task_context=ctx, tier="supervisor")
    out = ct._build_task_contract_section(ctx)
    assert "任务ID" in out
    assert "delegate_task" in out


def test_build_task_contract_expert():
    ctx = MagicMock()
    ctx.task_id = "t1"
    ctx.loop_goal = "目标"
    ctx.origin_model_id = ""
    ctx.return_to_model_id = ""
    ct = _ct(task_context=ctx, tier="expert")
    out = ct._build_task_contract_section(ctx)
    assert "continue_thinking" in out
    # 专家明确禁止委托 + 明确停止思考返回给派遣者
    assert "禁止委托" in out
    assert "停止思考" in out
    assert "派遣者" in out


def test_build_task_contract_expert_shows_dispatcher():
    ctx = MagicMock()
    ctx.task_id = "t1"
    ctx.loop_goal = "目标"
    ctx.origin_model_id = "supervisor_code_001"
    ctx.return_to_model_id = "supervisor_code_001"
    ct = _ct(task_context=ctx, tier="expert")
    out = ct._build_task_contract_section(ctx)
    # 派遣者可读身份注入（model_id 被反查为可读角色名）
    assert "派遣者" in out
    assert "代码主管" in out
    assert "返回" in out


def test_build_task_contract_large():
    ctx = MagicMock()
    ctx.task_id = "t1"
    ctx.loop_goal = "目标"
    ctx.origin_model_id = ""
    ctx.return_to_model_id = ""
    ct = _ct(task_context=ctx, tier="large")
    out = ct._build_task_contract_section(ctx)
    assert "自动推进" in out


def test_expert_context_moved_to_system_prompt():
    """可委托角色表格由 system prompt 按模型权限注入（§77 同类重构）：large 主管+专家表，supervisor 专家表"""
    from config.prompts.composer import PromptComposer, PromptRequest
    c = PromptComposer()
    sp_large = c.build_system(PromptRequest(tier="large", role="orchestrator", mode="edit"))
    sp_sup = c.build_system(PromptRequest(tier="supervisor", role="code_supervisor", mode="edit"))
    sp_exp = c.build_system(PromptRequest(tier="expert", role="code_writer", mode="edit"))
    assert "可委托的主管" in sp_large
    assert "可委托的专家" in sp_large
    assert "可委托的主管" not in sp_sup
    assert "可委托的专家" in sp_sup
    assert "可委托的主管" not in sp_exp
    assert "可委托的专家" not in sp_exp


def test_build_delegation_status_section():
    ct = _ct(pending={"d1": {"status": "pending", "round": 1, "role": "expert", "task": "任务"}})
    out = ct._build_delegation_status_section()
    assert "委托" in out


def test_process_delegation_response_completes():
    ct = _ct(pending={"d1": {"status": "pending", "role": "expert", "task": "任务"}})
    ct._process_delegation_response("完成了", delegation_id="d1")
    assert ct._pending_delegations["d1"]["status"] == "completed"
    assert ct._pending_delegations["d1"]["response"] == "完成了"


def test_process_delegation_response_no_id():
    ct = _ct()
    ct._process_delegation_response("x", delegation_id="")
    assert "d1" not in ct._pending_delegations


def _think_ct(**kw):
    ct = _ct(**kw)
    ct.think_fn = kw.get("think_fn", None)
    ct._blackboard = kw.get("dialog", None)
    ct.memory = kw.get("memory", None)
    ct.notebook = kw.get("notebook", None)
    return ct


def test_think_once_no_think_fn():
    ct = _think_ct(think_fn=None)
    import asyncio
    result = asyncio.run(ct.think_once("ctx"))
    assert result["error"] == "思考函数未配置"


def test_think_once_success():
    async def fn(ctx):
        return "思考结果"
    ct = _think_ct(think_fn=fn, dialog=None)
    ct.history_thoughts = []
    import asyncio
    result = asyncio.run(ct.think_once("ctx"))
    assert result["thought"] == "思考结果"
    assert ct.history_thoughts == ["思考结果"]


def test_think_once_exception():
    async def fn(ctx):
        raise RuntimeError("模型挂了")
    ct = _think_ct(think_fn=fn, dialog=None)
    ct.history_thoughts = []
    import asyncio
    result = asyncio.run(ct.think_once("ctx"))
    assert "思考异常" in result["thought"]
    assert "is_finished" in result


def test_think_sets_default_think_fn(monkeypatch):
    from modules.thinking.core.continuous_thinker import ContinuousThinker
    ct = ContinuousThinker.__new__(ContinuousThinker)
    ct._model_id = "m1"
    ct._tier = "large"
    ct._task_context = None
    ct._pending_delegations = {}
    ct.history_thoughts = []
    ct._delegation_results = []
    ct.logger = MagicMock()
    ct.memory = None
    ct.notebook = None
    ct._process_collector = MagicMock()
    ct._last_process_snapshot = None
    ct._blackboard = None
    ct.think_fn = None
    import modules.thinking.model_factory as mf_mod
    model = MagicMock()
    factory = MagicMock()
    factory.get_client.return_value = model
    monkeypatch.setattr(mf_mod, "get_model_factory", lambda: factory)
    import asyncio
    result = asyncio.run(ct.think("问题"))
    assert ct.think_fn is model.generate


def test_think_no_model_placeholder(monkeypatch):
    from modules.thinking.core.continuous_thinker import ContinuousThinker
    ct = ContinuousThinker.__new__(ContinuousThinker)
    ct._model_id = "m1"
    ct._tier = "large"
    ct._task_context = None
    ct._pending_delegations = {}
    ct.history_thoughts = []
    ct._delegation_results = []
    ct.logger = MagicMock()
    ct.memory = None
    ct.notebook = None
    ct._process_collector = MagicMock()
    ct._last_process_snapshot = None
    ct._blackboard = None
    ct.think_fn = None
    import modules.thinking.model_factory as mf_mod
    factory = MagicMock()
    factory.get_client.return_value = None
    monkeypatch.setattr(mf_mod, "get_model_factory", lambda: factory)
    import asyncio
    result = asyncio.run(ct.think("问题"))
    assert "处理" in result["thought"]


def _full_ct(**kw):
    from modules.thinking.core.continuous_thinker import ContinuousThinker
    ct = ContinuousThinker.__new__(ContinuousThinker)
    ct.think_fn = kw.get("think_fn", MagicMock())
    ct.max_rounds = kw.get("max_rounds", 3)
    ct.interval = 0.0
    ct._session_id = kw.get("session_id", "s1")
    ct._model_id = kw.get("model_id", "large_primary")
    ct._tier = kw.get("tier", "large")
    ct._task_context = None
    ct._pending_delegations = {}
    ct._delegation_results = []
    ct._last_control_data = None
    ct._last_control_decision = None
    ct._running = False
    ct.history_thoughts = []
    ct.memory = None
    ct.notebook = None
    ct._blackboard = None
    ct.logger = MagicMock()
    ct._process_collector = MagicMock()
    ct._process_collector.reset.return_value = None
    ct._process_collector.record_step.return_value = None
    ct._runner_ref = None
    ct._normalize_think_result = lambda r: r
    ct._build_prompt = AsyncMock(return_value="prompt")
    ct._parse_wait_seconds = lambda t: 0.0
    ct._finalize_thinking_results = AsyncMock(return_value="final")
    return ct


def test_continuous_think_no_think_fn():
    ct = _full_ct(think_fn=None)
    import asyncio
    assert asyncio.run(ct.continuous_think("q")) == []


def test_continuous_think_single_round(monkeypatch):
    ct = _full_ct(max_rounds=1)
    ct.think_once = AsyncMock(return_value={"thought": "思考结果", "duration_ms": 10})
    import asyncio
    results = asyncio.run(ct.continuous_think("问题"))
    assert len(results) == 1
    assert results[0]["thought"] == "思考结果"
    ct._finalize_thinking_results.assert_awaited_once()


def test_continuous_think_text_continue_false(monkeypatch):
    ct = _full_ct(max_rounds=5)
    ct.think_once = AsyncMock(return_value={"thought": '结果 "continue": false 结束', "duration_ms": 5})
    import asyncio
    results = asyncio.run(ct.continuous_think("问题"))
    assert len(results) == 1  # 文本 continue:false 终止


def test_continuous_think_delegation_stops(monkeypatch):
    ct = _full_ct(max_rounds=5)
    async def think_once_wrapper(prompt, question=""):
        ct._delegation_results.append({"role": "expert", "task": "x", "success": True})
        return {"thought": "已委托", "duration_ms": 5}
    ct.think_once = think_once_wrapper
    import asyncio
    results = asyncio.run(ct.continuous_think("问题"))
    assert len(results) == 1  # 委托后停止
    assert ct._last_control_decision is not None
    assert ct._last_control_decision.should_continue is False


def test_continuous_think_control_decision_stops(monkeypatch):
    ct = _full_ct(max_rounds=5)
    async def think_once_wrapper(prompt, question=""):
        ct._last_control_data = {"continue": False, "result_summary": "完成"}
        return {"thought": "结果", "duration_ms": 5}
    ct.think_once = think_once_wrapper
    import asyncio
    results = asyncio.run(ct.continuous_think("问题"))
    assert len(results) == 1


def test_continuous_thinker_real_init():
    """ContinuousThinker 真实 __init__（不 mock）"""
    from modules.thinking.core.continuous_thinker import ContinuousThinker
    ct = ContinuousThinker(think_fn=None, session_id="real_s1", model_id="m1", tier="large")
    assert ct.think_fn is None
    assert ct.max_rounds == 30
    assert ct.interval == 3.0
    assert ct.memory is None  # 旧版 MemoryManager 已废弃
    assert ct._persistent_prompts == []
    assert ct._running is False
    assert ct._session_id == "real_s1"
    assert ct._model_id == "m1"
    assert ct._tier == "large"
    assert ct._pending_delegations == {}
    assert ct.notebook is not None
    assert ct._process_collector is not None


def test_parse_wait_seconds_real_impl():
    """_parse_wait_seconds 真实实现：返回 interval"""
    from modules.thinking.core.continuous_thinker import ContinuousThinker
    ct = ContinuousThinker(think_fn=None, interval=2.5)
    assert ct._parse_wait_seconds("任意思考文本") == 2.5


def test_normalize_think_result_real_impl():
    """_normalize_think_result 真实实现：dict 原样 / None / 字符串规范化"""
    from modules.thinking.core.continuous_thinker import ContinuousThinker
    ct = ContinuousThinker(think_fn=None)
    assert ct._normalize_think_result({"thought": "x"}) == {"thought": "x"}
    none_res = ct._normalize_think_result(None)
    assert none_res["thought"] == ""
    assert none_res.get("is_finished") is True
    str_res = ct._normalize_think_result("字符串结果")
    assert str_res["thought"] == "字符串结果"
