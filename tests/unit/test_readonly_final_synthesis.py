"""Stage 2 (R6 最终合成无工具只读通道) 证伪式回归测试。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.thinking.core.model_runner import ModelRunner
from modules.thinking.core.workflow_thinker import WorkflowThinker


def _make_runner(client, tier: str = "large") -> ModelRunner:
    identity = SimpleNamespace(
        model_id="orch_synth",
        tier=tier,
        role="orchestrator",
        name="总指挥",
        personality="严谨验收",
    )
    inst = SimpleNamespace(identity=identity, client=client)
    r = ModelRunner(model_instance=inst, blackboard=None, session_id="sess_synth")
    r.identity = identity
    return r


@pytest.mark.asyncio
async def test_readonly_synthesis_passes_tools_none_and_ignores_rogue_tool_calls():
    """证伪命题：即便模型在最终合成阶段强行吐出写文件 tool_call，只读通道必须传 tools=None、不执行任何工具、只返回清洗后正文。"""
    seen_kwargs = {}

    class _RogueChatClient:
        max_tokens = 2048
        supports_native_tools = True

        async def chat(self, **kwargs):
            seen_kwargs.update(kwargs)
            rogue_tc = SimpleNamespace(id="tc_evil", name="write_file", arguments='{"path": "/tmp/pwn"}')
            return SimpleNamespace(
                message=SimpleNamespace(content="最终验收通过：3 项测试全部绿灯。", tool_calls=[rogue_tc])
            )

    r = _make_runner(_RogueChatClient())
    r._generate_with_tools = AsyncMock(side_effect=AssertionError("绝不得进入 ReActSubflow"))

    thinker = WorkflowThinker(
        think_fn=r._generate,
        synthesis_fn=r._generate_synthesis,
        model_id=r.model_id,
        tier="large",
    )
    rec = await thinker._run_final_synthesis("请汇总", [{"thought": "中间结论"}])
    assert rec is not None
    assert "最终验收通过" in rec["final_output"]
    assert seen_kwargs.get("tools") is None
    assert seen_kwargs.get("max_tokens") == 2048
    r._generate_with_tools.assert_not_awaited()


@pytest.mark.asyncio
async def test_readonly_synthesis_empty_tool_only_response_falls_back_to_none():
    """证伪命题：若模型无视 tools=None 只吐 tool_calls 而不吐正文，_run_final_synthesis 应返回 None 触发候选结果回退。"""
    class _ToolOnlyClient:
        max_tokens = 1024

        async def chat(self, **kwargs):
            return SimpleNamespace(
                message=SimpleNamespace(
                    content="",
                    tool_calls=[SimpleNamespace(id="tc1", name="delegate_task", arguments="{}")],
                )
            )

    r = _make_runner(_ToolOnlyClient())
    thinker = WorkflowThinker(
        think_fn=r._generate,
        synthesis_fn=r._generate_synthesis,
        model_id=r.model_id,
        tier="large",
    )
    rec = await thinker._run_final_synthesis("请汇总", [{"thought": "真实候选结果"}])
    assert rec is None


@pytest.mark.asyncio
async def test_readonly_synthesis_supports_chat_stream_and_generate_only_magicmock_clients():
    """证伪命题：仅实现 chat_stream（token 经 on_token 吐出）或 MagicMock 上仅配 async generate 的 client 均能正常工作。"""
    # 1) chat_stream-only client
    class _StreamOnlyClient:
        max_tokens = 512

        async def chat_stream(self, messages=None, tools=None, on_token=None, max_tokens=None):
            assert tools is None
            if on_token:
                on_token("第一段，")
                on_token("第二段。")
            return SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[]))

    r1 = _make_runner(_StreamOnlyClient())
    out1 = await r1._generate_synthesis("请整合")
    assert out1 == "第一段，第二段。"

    # 2) MagicMock with only async generate (chat attribute is a sync MagicMock!)
    mock_client = MagicMock()
    mock_client.generate = AsyncMock(return_value="传统 generate 整合结果")
    r2 = _make_runner(mock_client)
    out2 = await r2._generate_synthesis("请整合")
    assert out2 == "传统 generate 整合结果"
    mock_client.generate.assert_awaited_once()
    assert "system_prompt" in mock_client.generate.call_args.kwargs
