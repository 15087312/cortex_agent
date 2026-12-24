"""Stage 3 (R13 ReAct 失败退出显式标记 + 空 result_summary 打回保护) 证伪式回归测试。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from infra.model.base_model import ChatMessage
from modules.thinking.core.workflow_react import ReActSubflow, ReActToolDispatchNode
from modules.thinking.core.workflow_streaming import NodeContext
from modules.thinking.core.workflow_thinker import WorkflowThinker, WorkflowThinkingState


@pytest.mark.asyncio
async def test_supervisor_plain_text_exhausting_max_rej_or_max_turns_marks_failed():
    """证伪命题：主管无工具纯文本耗尽 max_rej（或在最后一轮逃逸）时，绝不得以 failed=False 伪成功收口。"""
    for rej_cnt, turn_val in ((3, 2), (0, 5)):
        recorded = []
        runner = SimpleNamespace(
            _thinker=SimpleNamespace(record_control_decision=recorded.append),
            identity=SimpleNamespace(role="supervisor_code"),
            _task_description="修复接口",
            MAX_NO_TOOL_REJECTIONS=3,
            _last_generation_failed=False,
            _last_generation_error="",
        )
        node = ReActToolDispatchNode(runner_ref=runner)
        ctx = NodeContext(
            node_id="dispatch",
            session_id="s_r13",
            queue=asyncio.Queue(),
            seq_counter=lambda: 1,
            is_live=False,
        )
        out = await node.execute({
            "current_tool_calls": [],
            "current_content": "我觉得已经搞定了（纯文本未调用控制工具）",
            "current_reasoning": "",
            "tier": "supervisor",
            "turn": turn_val,
            "max_turns": 5,
            "rejection_count": rej_cnt,
            "empty_retry_count": 0,
            "messages": [],
        }, ctx)
        assert out["is_finished"] is True
        assert out["failed"] is True
        assert runner._last_generation_failed is True
        assert recorded[-1]["failed"] is True


@pytest.mark.asyncio
async def test_react_subflow_max_turns_exhaustion_marks_failed_true():
    """证伪命题：工具调用耗尽 max_turns 强退时，必须标记 failed=True 与 _last_generation_failed=True。"""
    tc = SimpleNamespace(id="call_loop", name="echo_tool", arguments="{}")

    class _AlwaysCallClient:
        max_tokens = 1024

        async def chat(self, **kwargs):
            return SimpleNamespace(
                message=SimpleNamespace(content="", tool_calls=[tc], reasoning_content=""),
                usage={},
            )

    recorded = []
    runner = SimpleNamespace(
        _thinker=SimpleNamespace(record_control_decision=recorded.append),
        _last_generation_failed=False,
        _last_generation_error="",
        GENERATE_RETRIES=1,
        GENERATE_RETRY_DELAY=0.01,
    )
    subflow = ReActSubflow(client=_AlwaysCallClient(), runner_ref=runner)
    out = await subflow.run({
        "session_id": "s_r13_mt",
        "model_id": "exp_001",
        "tier": "expert",
        "messages": [ChatMessage(role="user", content="做任务")],
        "tools_with_control": [],
        "max_turns": 1,
    })
    assert "工具调用达到上限" in out
    assert runner._last_generation_failed is True
    assert recorded[-1]["failed"] is True


@pytest.mark.asyncio
async def test_empty_result_summary_rejected_once_and_exempts_pending_and_failed():
    """证伪命题：large/supervisor 以空 result_summary 结束时首次打回，二次防循环放行；有 pending 委托或 failed=True 豁免。"""
    # 1) 首次打回，二次放行（防死循环）
    calls = {"n": 0}

    async def _think(prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            t.record_control_decision({"continue": False, "result_summary": ""})
            return "第一轮空摘要"
        assert "【系统退回】result_summary 为空" in prompt
        t.record_control_decision({"continue": False, "result_summary": "完整验收结论与测试证据"})
        return "第二轮已补全"

    t = WorkflowThinker(think_fn=_think, max_rounds=3, interval=0, model_id="sup_001", tier="supervisor")
    t.notebook = None
    results = await t.continuous_think("验收任务")
    assert calls["n"] == 2
    assert any("完整验收结论" in (r.get("final_output") or r.get("thought") or "") for r in results)

    # 2) 二次依然为空时放行，不无限死循环
    calls2 = {"n": 0}

    async def _always_empty(prompt: str) -> str:
        calls2["n"] += 1
        t2.record_control_decision({"continue": False, "result_summary": ""})
        return "空"

    t2 = WorkflowThinker(think_fn=_always_empty, max_rounds=4, interval=0, model_id="sup_002", tier="supervisor")
    t2.notebook = None
    res2 = await t2.continuous_think("测试防循环")
    think_rounds = [r for r in res2 if not r.get("is_final_synthesis")]
    assert len(think_rounds) == 2  # 首次被打回，第 2 次放行结束
    assert calls2["n"] == 3        # 2 轮思考 + 1 次无摘要兜底合成

    # 3) 存在 pending 委托（合法暂停等待）或 failed=True 时豁免打回
    for has_pending, is_failed in ((True, False), (False, True)):
        t3 = WorkflowThinker(think_fn=MagicMock(), max_rounds=3, interval=0, model_id="sup_003", tier="supervisor")
        t3.notebook = None
        t3._process_collector = MagicMock()
        if has_pending:
            t3._pending_delegations = {"d_live": {"status": "pending"}}
        t3._last_control_data = {"continue": False, "result_summary": "", "failed": is_failed, "wait_seconds": 30}
        st = WorkflowThinkingState(session_id="s", question="q", model_id="sup_003", tier="supervisor", max_rounds=3)
        st.round_num = 1
        st.current_thought = "暂停或失败"
        st.current_result = {}
        await t3._node_control_evaluation(st)
        assert st.should_break is True
        assert st.break_reason == "control_tool_stop"
        assert st.empty_summary_rejected is False
