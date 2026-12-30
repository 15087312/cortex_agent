"""ReAct 工具内循环工作流子图 (Workflow ReAct Subflow)

将原 ModelRunner._generate_with_tools 中的多层嵌套循环拆解为：
标准图状态机 + 节点流式发射 + 条件自环。
同时通过 runner_ref 100% 复用 ModelRunner 的前端推流、安全门控、
断点压缩、控制工具与委托链能力。

节点拆解：
1. ReActInferenceNode: 上下文压缩/断点保存 + 流式调用 client.chat_stream（同步推给前端通道 & 工作流事件流）
2. ReActToolDispatchNode: 分类控制/委托/主管/查询/普通工具，处理无工具退出与主管拒绝重试
3. ReActToolExecutionNode: 调用 ModelRunner._execute_react_turn_tools 执行工具与安全门控，写回 messages
"""
from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import replace
import inspect
import json
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from infra.model.base_model import ChatMessage
from infra.result_submission import INSTRUCTION, result_tools
from modules.thinking.core.result_channel import active_gate, dispatch_result
from modules.thinking.core.workflow_streaming import (
    EventType,
    NodeContext,
    StreamingNode,
    StreamingWorkflowEngine,
)
from utils.logger import setup_logger

logger = setup_logger(__name__)

_CONTROL_CALL_NAMES = frozenset({
    "continue_thinking",
    "request_skill",
    "list_skills",
    "stop_skill",
    "set_memory_focus",
    "stop_task",
    "query_delegation",
    "resume_delegation",
    "inspect_delegation",
    "spawn_agent",
    "list_agents",
    "talk_to_agent",
    "inspect_agent",
    "resume_agent",
    "read_context",
    "request_mode_change",
    "ask_user_intent",
    "narrow_my_tools",
    "reset_my_tools",
})

_ALL_CONTROL_TOOL_NAMES = _CONTROL_CALL_NAMES | frozenset({
    "delegate_task",
    "delegate_pipeline",
    "query_tool_details",
    "create_agent",
    "update_persona",
})

_CONTROL_RESULT_TOOLS = (
    "request_skill",
    "stop_skill",
    "list_skills",
    "stop_task",
    "query_delegation",
    "resume_delegation",
    "inspect_delegation",
    "spawn_agent",
    "list_agents",
    "talk_to_agent",
    "inspect_agent",
    "resume_agent",
    "read_context",
    "narrow_my_tools",
    "reset_my_tools",
    "set_memory_focus",
)


# @link:block FnModulesThinkingCoreWorkflowReactSafeEmitBg_c4a708 = Structure
def _safe_emit_bg(ctx: NodeContext, event_type: EventType, payload: Dict[str, Any]) -> None:
    """在同步流式回调中安全异步发射工作流事件"""
    if not ctx.is_live:
        return
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(ctx.emit(event_type, payload))
    except RuntimeError as _exc:
        logger.debug("[_safe_emit_bg] 忽略 RuntimeError: %s", _exc)


class ReActInferenceNode(StreamingNode):
    """ReAct 推理节点：断点/压缩维护 + 实时流式输出（同时推给前端通道与工作流事件流）"""

# @link:block FnModulesThinkingCoreWorkflowReactInit_9bc8a3 = Structure
    def __init__(
        self,
        node_id: str = "react_inference",
        client: Optional[Any] = None,
        runner_ref: Optional[Any] = None,
    ) -> None:
        super().__init__(node_id)
        self.client = client
        self.runner_ref = runner_ref

    # @link:block ReActSubflow_Infer = Think · Emit
    async def execute(self, state: Dict[str, Any], ctx: NodeContext) -> Dict[str, Any]:
        messages: List[ChatMessage] = list(state.get("messages", []))
        tools = state.get("tools_with_control", [])
        turn = state.get("turn", 0)
        max_turns = state.get("max_turns", 15)
        tier = state.get("tier", "large")
        model_id = state.get("model_id", "")
        user_prompt = state.get("user_prompt", "")
        runner = self.runner_ref
        gate = active_gate(runner)
        if gate is not None:
            tools = result_tools(tools)
        base_msg_count = int(state.get("base_msg_count") or 0)

        if runner is not None:
            runner._status = "tool_loop"
            runner._react_loop = {"turn": turn, "max": max_turns, "tool": ""}
            if messages and inspect.isfunction(getattr(type(runner), "_save_resume_context", None)):
                try:
                    runner._save_resume_context(messages, turn=turn, base_len=base_msg_count)
                except TypeError:
                    runner._save_resume_context(messages)
            if inspect.iscoroutinefunction(getattr(runner, "_maybe_summarize_context", None)):
                if await runner._maybe_summarize_context(messages, user_prompt):
                    # 摘要压缩重置了消息结构，base_len 清零以保留压缩后完整快照
                    base_msg_count = 0
                    state["base_msg_count"] = 0
                    if inspect.isfunction(getattr(type(runner), "_save_resume_context", None)):
                        try:
                            runner._save_resume_context(messages, turn=turn, base_len=0)
                        except TypeError:
                            runner._save_resume_context(messages)
            # 检查执行模式是否被外部变更
            try:
                from config.settings import settings as _mode_settings
                current_mode = _mode_settings.effective_execution_mode
                last_mode = getattr(runner, "_last_known_mode", "")
                if current_mode != last_mode:
                    if last_mode:
                        logger.info(f"[ModelRunner] {model_id} 执行模式变更: {last_mode} → {current_mode}")
                        messages.append(ChatMessage(
                            role="system",
                            content=f"[系统通知] 执行模式已从 {last_mode} 切换为 {current_mode}，请按新模式策略执行。",
                        ))
                    runner._last_known_mode = current_mode
            except Exception as e:
                logger.warning(f"[ModelRunner] 执行模式检查失败: {e}")

        partial_parts: List[str] = []
        reasoning_parts: List[str] = []
        last_emit_len = 0
        last_emitted_text = ""
        last_chunk_len = 0
        reasoning_streamed = False

# @link:block FnModulesThinkingCoreWorkflowReactOnReasoning_f9d08f = Structure
        def _on_reasoning(chunk: str) -> None:
            nonlocal reasoning_streamed
            if not chunk:
                return
            if gate is not None:
                return
            reasoning_streamed = True
            reasoning_parts.append(chunk)
            if runner is not None and hasattr(runner, "_push_reasoning_delta"):
                runner._push_reasoning_delta(chunk, turn)
            _safe_emit_bg(ctx, EventType.LLM_THINKING_CHUNK, {"delta": chunk, "turn": turn})

# @link:block FnModulesThinkingCoreWorkflowReactOnToken_038af4 = Structure
        def _on_token(chunk: str) -> None:
            nonlocal last_emit_len, last_emitted_text, last_chunk_len
            if not chunk:
                return
            if runner is not None and hasattr(runner, "activity") and runner.activity:
                runner.activity.touch("stream")
            partial_parts.append(chunk)
            if gate is not None:
                return
            current_full = "".join(partial_parts)
            if runner is not None:
                runner._current_streaming_content = current_full
                total = len(current_full)
                if total - last_emit_len >= 100 or "\n" in chunk:
                    delta = current_full[len(last_emitted_text):]
                    if delta and hasattr(runner, "_emit_streaming_content"):
                        runner._emit_streaming_content(delta, turn)
                        last_emitted_text = current_full
                    last_emit_len = total
                if total - last_chunk_len >= 40 or "\n" in chunk or chunk.endswith(("。", "！", "？", ".", "!", "?")):
                    piece = current_full[last_chunk_len:]
                    if piece and hasattr(runner, "_push_stream_chunk"):
                        runner._push_stream_chunk(piece, turn)
                        last_chunk_len = total
            _safe_emit_bg(ctx, EventType.LLM_TEXT_CHUNK, {"delta": chunk, "turn": turn})

        effective_max_tokens = int(
            state.get("max_tokens_override")
            or getattr(self.client, "max_tokens", 40000)
            or 40000
        )
        outbound = messages
        if gate is not None:
            instruction = "Task-specific terminal protocol supersedes continue_thinking and text output. " + INSTRUCTION
            if messages and messages[0].role == "system" and isinstance(messages[0].content, str):
                outbound = [replace(messages[0], content=messages[0].content + "\n" + instruction), *messages[1:]]
            else:
                outbound = [ChatMessage(role="system", content=instruction), *messages]
        kwargs = {
            "messages": outbound,
            "tools": tools,
            "max_tokens": effective_max_tokens,
            "max_retries": 2,
        }

        # 在真正调用模型 API 前捕获最终发送的 messages 与 tools（含摘要压缩后、动态工具变更后、
        # 模式切换系统通知后的完整 payload），确保上下文预览与真实 API 请求逐条一致。
        if tier == "large":
            _sid = str(state.get("session_id") or getattr(runner, "session_id", "") or "")
            if _sid:
                try:
                    from modules.thinking.context.preview import capture_context_snapshot
                    _sys_text = ""
                    if messages and getattr(messages[0], "role", "") == "system":
                        _sys_text = str(getattr(messages[0], "content", "") or "")
                    else:
                        _sys_text = str(state.get("system_prompt") or "")
                    capture_context_snapshot(
                        _sid,
                        _sys_text,
                        tools,
                        messages=outbound,
                        mode="agent",
                        turn=turn,
                    )
                except Exception as _snap_err:
                    logger.debug(f"[ReActInferenceNode] 捕获真实请求快照跳过: {_snap_err}")

        if self.client and hasattr(self.client, "chat_stream"):
            response = await self.client.chat_stream(
                on_token=_on_token,
                on_reasoning=_on_reasoning,
                **kwargs,
            )
        elif self.client and hasattr(self.client, "chat"):
            response = await self.client.chat(**kwargs)
        else:
            response = type("Resp", (), {
                "message": type("Msg", (), {
                    "content": "模拟生成文本",
                    "tool_calls": [],
                    "reasoning_content": "",
                })(),
                "usage": None,
            })()

        message = getattr(response, "message", None)
        content = getattr(message, "content", None) or "".join(partial_parts)
        tool_calls = getattr(message, "tool_calls", None) or []
        reasoning = getattr(message, "reasoning_content", "") or "".join(reasoning_parts)

        if gate is not None:
            if active_gate(runner) is not gate:
                raise asyncio.CancelledError
            if not content.strip() and not tool_calls:
                gate.record("empty_response", turn=turn)
            if content:
                import hashlib
                gate.record("suppressed_text", digest=hashlib.sha256(content.encode()).hexdigest())
            content = reasoning = ""
        if runner is not None:
            if hasattr(runner, "_record_usage"):
                runner._record_usage(getattr(response, "usage", None))
            if hasattr(runner, "activity") and runner.activity:
                runner.activity.touch("response")
            if content and last_chunk_len < len(content) and hasattr(runner, "_push_stream_chunk"):
                runner._push_stream_chunk(content[last_chunk_len:], turn)
                last_chunk_len = len(content)
            if tier == "large" and content and content.strip() and tool_calls and hasattr(runner, "_persist_interim_message"):
                runner._persist_interim_message(content)
            if not reasoning_streamed and hasattr(runner, "_push_reasoning"):
                runner._push_reasoning(reasoning)
            if hasattr(runner, "_persist_reasoning"):
                runner._persist_reasoning(reasoning)
            if tier in ("supervisor", "expert") and content and content.strip() and hasattr(runner, "_push_expert_output"):
                runner._push_expert_output(content)
            if tool_calls:
                tc_names = [getattr(tc, "name", "") for tc in tool_calls]
                runner._status = "tool_loop"
                runner._status_detail = ", ".join(tc_names)
                if getattr(runner, "_react_loop", None) is not None:
                    runner._react_loop["tool"] = ", ".join(tc_names)

        logger.info(
            f"[ReActInferenceNode] {model_id} 第 {turn} 轮生成完毕: "
            f"content_len={len(content)}, reasoning_len={len(reasoning)}, "
            f"tool_calls={len(tool_calls)}, max_tokens={effective_max_tokens}"
        )

        return {
            "messages": messages,
            "current_content": content,
            "empty_response": not tool_calls and not (getattr(message, "content", None) or "".join(partial_parts)).strip(),
            "current_reasoning": reasoning,
            "current_tool_calls": tool_calls,
            "last_max_tokens": effective_max_tokens,
            "turn": turn + 1,
        }


class ReActToolDispatchNode(StreamingNode):
    """工具分流与控制节点：将 tool_calls 分类并判定是否应结束或继续"""

# @link:block FnModulesThinkingCoreWorkflowReactInit_d54c64 = Structure
    def __init__(self, node_id: str = "react_dispatch", runner_ref: Optional[Any] = None) -> None:
        super().__init__(node_id)
        self.runner_ref = runner_ref

    # @link:block ReActSubflow_Dispatch = Guard
    async def execute(self, state: Dict[str, Any], ctx: NodeContext) -> Dict[str, Any]:
        tool_calls = state.get("current_tool_calls") or []
        content = state.get("current_content") or ""
        reasoning = state.get("current_reasoning") or ""
        tier = state.get("tier", "large")
        turn = max(0, state.get("turn", 1) - 1)
        max_turns = state.get("max_turns", 15)
        rejection_count = state.get("rejection_count", 0)
        empty_retry_count = int(state.get("empty_retry_count") or 0)
        cur_max_tokens = int(state.get("last_max_tokens") or state.get("max_tokens_override") or 40000)
        expert_errors = list(state.get("expert_errors") or [])
        messages: List[ChatMessage] = list(state.get("messages", []))
        runner = self.runner_ref

        # 受限回合由外部调度器判定报告有效性，不触发主管委派或空响应重试。
        scoped = state.get("scoped_executor") is not None
        if not scoped and runner is not None and (gate := active_gate(runner)) is not None:
            if not tool_calls and state.get("empty_response"):
                if turn + 1 < max_turns and empty_retry_count < 1:
                    return {"messages": messages, "empty_retry_count": empty_retry_count + 1,
                            "is_finished": False, "needs_retry": True}
                runner._last_generation_failed = True
                runner._last_generation_error = "模型未返回正文或工具调用"
                return {"is_finished": True, "final_output": "模型未返回可核验的申报。", "needs_retry": False}
            decision = dispatch_result(runner, gate, tool_calls, messages, turn, max_turns)
            if decision is not None:
                return decision
        if scoped and not tool_calls:
            return {"is_finished": True, "final_output": content, "needs_retry": False}

        # 1. 无工具调用时的终止 / 主管拒绝重试 / 空响应自动扩容重试
        if not tool_calls:
            if tier == "large" and content.strip():
                if runner and getattr(runner, "_thinker", None):
                    runner._thinker.record_control_decision({"continue": False, "result_summary": content})
                return {"is_finished": True, "final_output": content, "needs_retry": False}

            if tier == "expert" and content.strip():
                if expert_errors:
                    content += "\n\n[工具调用失败记录]\n" + "\n".join(f"  - {e}" for e in expert_errors)
                if runner and getattr(runner, "_thinker", None):
                    runner._thinker.record_control_decision({"continue": False, "result_summary": content})
                return {"is_finished": True, "final_output": content, "needs_retry": False}

            max_rej = getattr(runner, "MAX_NO_TOOL_REJECTIONS", 3) if runner else 3
            if tier == "supervisor" and rejection_count < max_rej and turn < max_turns - 1:
                rejection_count += 1
                is_empty = not content.strip()
                retry_state: Dict[str, Any] = {
                    "messages": messages,
                    "rejection_count": rejection_count,
                    "needs_retry": True,
                    "is_finished": False,
                }
                if is_empty:
                    bumped_max = min(max(cur_max_tokens * 2, 40000), 128000)
                    retry_state["max_tokens_override"] = bumped_max
                    logger.warning(
                        f"[ReActToolDispatchNode] {state.get('model_id')} 第{turn}轮空响应"
                        f"（reasoning_len={len(reasoning)}, max_tokens={cur_max_tokens}->{bumped_max}），"
                        f"扩容重试 ({rejection_count}/{max_rej})"
                    )
                    messages.append(ChatMessage(
                        role="system",
                        content=(
                            f"[系统提示 第{rejection_count}次] 上一轮未输出正文或工具调用"
                            "（可能是思考过程耗尽了输出长度）。请简短思考并直接调用 "
                            "delegate_task 或 continue_thinking。"
                        ),
                    ))
                else:
                    logger.info(
                        f"[ReActToolDispatchNode] {state.get('model_id')} 第{turn}轮无工具调用，"
                        f"注入拒绝指令重试 ({rejection_count}/{max_rej})"
                    )
                    messages.append(ChatMessage(
                        role="system",
                        content=(
                            f"[系统拒绝 第{rejection_count}次] 纯文本输出不被接受。\n"
                            "你必须调用 delegate_task 或 continue_thinking 来继续。\n"
                            "不要调用其他普通工具（如 web_search 等）。\n"
                            "❌ 错误：输出纯文本或调用无关工具\n"
                            "✅ 正确：delegate_task 或 continue_thinking"
                        ),
                    ))
                return retry_state

            if not content.strip() and empty_retry_count < 2 and rejection_count == 0 and turn < max_turns - 1:
                empty_retry_count += 1
                bumped_max = min(max(cur_max_tokens * 2, 40000), 128000)
                logger.warning(
                    f"[ReActToolDispatchNode] {state.get('model_id')} 第{turn}轮空响应"
                    f"（reasoning_len={len(reasoning)}, max_tokens={cur_max_tokens}->{bumped_max}），"
                    f"自动扩容重试 ({empty_retry_count}/2)"
                )
                messages.append(ChatMessage(
                    role="system",
                    content=(
                        "[系统提示] 上一轮返回空响应（可能是思考内容耗尽了输出长度），"
                        "请精简思考并直接给出工具调用或最终回复。"
                    ),
                ))
                return {
                    "messages": messages,
                    "empty_retry_count": empty_retry_count,
                    "max_tokens_override": bumped_max,
                    "needs_retry": True,
                    "is_finished": False,
                }

            role_name = getattr(getattr(runner, "identity", None), "role", tier) if runner else tier
            task_desc = getattr(runner, "_task_description", "") if runner else ""
            if content and content.strip():
                response_text = content
            else:
                reason_hint = (
                    f"（思考过程 {len(reasoning)} 字耗尽了 max_tokens={cur_max_tokens}）"
                    if reasoning.strip()
                    else ""
                )
                logger.error(
                    f"[ReAct] {role_name} 空响应：0字正文 0工具调用"
                    f"（reasoning_len={len(reasoning)}, max_tokens={cur_max_tokens}），task={task_desc[:80]}"
                )
                response_text = (
                    f"[任务未执行] 模型返回空响应（0 字正文、0 工具调用）{reason_hint}。"
                    f"任务：{task_desc[:150]} 建议：重试一次或更换模型。"
                )
            is_empty_failure = not (content and content.strip())
            # 落入此分支的 supervisor 均属于无工具违约强退（耗尽 max_rej 或最后一轮未调工具），
            # 必须标 failed=True，防止上级误把违规纯文本当成功交付。
            is_failed = is_empty_failure or (tier == "supervisor")
            if is_failed and runner is not None:
                runner._last_generation_failed = True
                runner._last_generation_error = response_text[:500]
            if runner and getattr(runner, "_thinker", None):
                runner._thinker.record_control_decision({
                    "continue": False,
                    "result_summary": response_text,
                    "failed": is_failed,
                })
            return {
                "is_finished": True,
                "final_output": response_text,
                "needs_retry": False,
                "failed": is_failed,
            }

        # 2. 对工具进行分类
        normal_calls = []
        control_calls = []
        delegate_calls = []
        query_calls = []
        role_calls = []

        for tc in tool_calls:
            name = getattr(tc, "name", "")
            if scoped:
                # 即使模型伪造控制调用也只交给受限执行器，逐 ID 回传拒绝结果。
                normal_calls.append(tc)
            elif name in _CONTROL_CALL_NAMES:
                control_calls.append(tc)
            elif name in ("delegate_task", "delegate_pipeline"):
                delegate_calls.append(tc)
            elif name in ("create_agent", "update_persona"):
                role_calls.append(tc)
            elif name == "query_tool_details":
                query_calls.append(tc)
            else:
                normal_calls.append(tc)

        # 3. 将会产生回包的调用写入 assistant 消息（对齐 OpenAI 契约）
        result_control_calls = [tc for tc in control_calls if getattr(tc, "name", "") in _CONTROL_RESULT_TOOLS]
        all_result_calls = normal_calls + query_calls + result_control_calls + role_calls

        if all_result_calls:
            messages.append(ChatMessage(
                role="assistant",
                content=None,
                tool_calls=all_result_calls,
                reasoning_content=state.get("current_reasoning") or None,
            ))

        return {
            "messages": messages,
            "normal_calls": normal_calls,
            "control_calls": control_calls,
            "delegate_calls": delegate_calls,
            "query_calls": query_calls,
            "role_calls": role_calls,
            "needs_retry": False,
            "is_finished": False,
        }


class ReActToolExecutionNode(StreamingNode):
    """工具安全审查与实际执行节点：优先复用 ModelRunner._execute_react_turn_tools"""

# @link:block FnModulesThinkingCoreWorkflowReactInit_64cbd8 = Structure
    def __init__(self, node_id: str = "react_tool_exec", runner_ref: Optional[Any] = None) -> None:
        super().__init__(node_id)
        self.runner_ref = runner_ref

    # @link:block ReActSubflow_Exec = Guard · Tool · Write
    async def execute(self, state: Dict[str, Any], ctx: NodeContext) -> Dict[str, Any]:
        messages: List[ChatMessage] = list(state.get("messages", []))
        normal_calls = state.get("normal_calls") or []
        delegate_calls = state.get("delegate_calls") or []
        control_calls = state.get("control_calls") or []
        query_calls = state.get("query_calls") or []
        role_calls = state.get("role_calls") or []
        expert_errors = list(state.get("expert_errors") or [])
        turn = max(0, state.get("turn", 1) - 1)
        content = state.get("current_content") or ""

        executor = state.get("scoped_executor")
        if executor is not None:
            if state["turn"] >= state["max_turns"]:
                raise RuntimeError("模型在最终回合仍请求调用工具")
            for call in normal_calls:
                result = await executor(call, turn)
                messages.append(ChatMessage(
                    role="tool", name=call.name, tool_call_id=call.id, content=result,
                ))
            return {"messages": messages, "normal_calls": []}

        # 1. 真实运行路径：复用 ModelRunner 完整的安全门控、前端推送与控制工具链
        if self.runner_ref is not None and inspect.iscoroutinefunction(
            getattr(self.runner_ref, "_execute_react_turn_tools", None)
        ):
            mcp = state.get("mcp")
            if mcp is None:
                from infra.mcp.factory import get_mcp_tool_service
                mcp = get_mcp_tool_service()

            for tc in normal_calls:
                await ctx.emit(EventType.TOOL_CALL, {
                    "call_id": getattr(tc, "id", None) or getattr(tc, "name", ""),
                    "tool": getattr(tc, "name", ""),
                })

            early_return = await self.runner_ref._execute_react_turn_tools(
                messages=messages,
                content=content,
                turn=turn,
                mcp=mcp,
                query_calls=query_calls,
                control_calls=control_calls,
                delegate_calls=delegate_calls,
                role_calls=role_calls,
                normal_calls=normal_calls,
                expert_errors=expert_errors,
            )

            for tc in normal_calls:
                await ctx.emit(EventType.TOOL_RESULT, {
                    "call_id": getattr(tc, "id", None) or getattr(tc, "name", ""),
                    "tool": getattr(tc, "name", ""),
                })

            # 工具执行完毕立即落盘断点：即使下一轮 LLM 推理超时也不丢失本轮已完成工具结果
            if messages and inspect.isfunction(getattr(type(self.runner_ref), "_save_resume_context", None)):
                try:
                    self.runner_ref._save_resume_context(
                        messages,
                        turn=turn,
                        base_len=int(state.get("base_msg_count") or 0),
                    )
                except TypeError:
                    self.runner_ref._save_resume_context(messages)

            if early_return is not None:
                return {
                    "messages": messages,
                    "expert_errors": expert_errors,
                    "is_finished": True,
                    "final_output": early_return,
                }

            next_state: Dict[str, Any] = {
                "messages": messages,
                "expert_errors": expert_errors,
                "normal_calls": [],
                "control_calls": [],
                "delegate_calls": [],
                "query_calls": [],
                "role_calls": [],
            }

            # 动态挂载本轮通过 query_tool_details 查询的非核心工具 schema（须在角色可见白名单内），
            # 或在 narrow_my_tools / reset_my_tools 后立即刷新本轮 tools_with_control
            try:
                has_narrow_change = any(
                    getattr(tc, "name", "") in ("narrow_my_tools", "reset_my_tools")
                    for tc in control_calls
                )
                if has_narrow_change and hasattr(self.runner_ref, "_visible_tool_whitelist"):
                    from infra.security_gate import get_tool_permission_controller
                    from config.settings import settings as _settings
                    vis_now = self.runner_ref._visible_tool_whitelist()
                    refreshed = mcp.get_tools_for_api(vis_now, core_only=True)
                    existing_ctl = [
                        t for t in (state.get("tools_with_control") or [])
                        if isinstance(t, dict) and t.get("function", {}).get("name") in _ALL_CONTROL_TOOL_NAMES
                    ]
                    if getattr(self.runner_ref, "_narrowed_tools", None) is not None or any(
                        getattr(tc, "name", "") == "narrow_my_tools" for tc in control_calls
                    ):
                        ctl_names = {t["function"]["name"] for t in existing_ctl}
                        if "reset_my_tools" not in ctl_names:
                            from infra.security_gate import get_control_tools as _get_ct
                            _rst = _get_ct().get("reset_my_tools")
                            if _rst:
                                existing_ctl.append(_rst)
                    next_state["tools_with_control"] = list(refreshed) + existing_ctl
                elif query_calls:
                    from infra.tool_manager.tool_registry import ToolRegistry
                    vis_set = (
                        set(self.runner_ref._visible_tool_whitelist())
                        if hasattr(self.runner_ref, "_visible_tool_whitelist")
                        else None
                    )
                    cur_tools = list(state.get("tools_with_control") or [])
                    existing_names = {
                        t.get("function", {}).get("name")
                        for t in cur_tools
                        if isinstance(t, dict)
                    }
                    added = False
                    for tc in query_calls:
                        raw_args = getattr(tc, "arguments", "") or ""
                        q_args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else (
                            raw_args if isinstance(raw_args, dict) else {}
                        )
                        tname = str(q_args.get("tool_name", "")).strip()
                        if not tname or tname in existing_names:
                            continue
                        if vis_set is not None and tname not in vis_set:
                            continue
                        tinfo = ToolRegistry.get_tool(tname)
                        if tinfo is not None:
                            cur_tools.append({
                                "type": "function",
                                "function": {
                                    "name": tinfo.name,
                                    "description": tinfo.description,
                                    "parameters": tinfo.to_json_schema(),
                                },
                            })
                            existing_names.add(tname)
                            added = True
                    if added:
                        next_state["tools_with_control"] = cur_tools
            except Exception as _dyn_err:
                logger.debug(f"[ReActSubflow] 动态刷新 tools_with_control 跳过: {_dyn_err}")

            return next_state

        # 2. 独立测试兜底路径（无完整 ModelRunner 实例时）
        from infra.tool_manager.tool_registry import ToolRegistry

        if role_calls:
            # 角色/人设管理依赖 ModelRunner 的 tier 权限上下文；缺 runner 时不能静默吞掉
            for tc in role_calls:
                messages.append(ChatMessage(
                    role="tool",
                    content=f"【{tc.name} 不可用】当前上下文缺少 ModelRunner，无法执行角色管理",
                    tool_call_id=getattr(tc, "id", None) or tc.name,
                ))
            return {"messages": messages, "role_calls": []}

        if delegate_calls:
            for tc in delegate_calls:
                args = json.loads(tc.arguments) if isinstance(tc.arguments, str) and tc.arguments.strip() else {}
                role = args.get("role", "")
                task = args.get("task", "")
                await ctx.emit(EventType.TOOL_CALL, {"call_id": getattr(tc, "id", tc.name), "tool": "delegate_task", "args": args})
                if self.runner_ref and getattr(self.runner_ref, "_thinker", None):
                    self.runner_ref._thinker.record_delegation(role, task, {"task_id": getattr(tc, "id", "del_1"), "success": True})
            return {
                "is_finished": True,
                "final_output": f"【已委托给专家】{', '.join(getattr(tc, 'name', '') for tc in delegate_calls)}",
            }

        for tc in normal_calls:
            call_id = getattr(tc, "id", None) or tc.name
            tool_name = tc.name
            args = json.loads(tc.arguments) if isinstance(tc.arguments, str) and tc.arguments.strip() else {}

            await ctx.emit(EventType.TOOL_CALL, {
                "call_id": call_id,
                "tool": tool_name,
                "args": args,
            })

            start_time = time.time()
            try:
                func = ToolRegistry.get_func(tool_name)
                if func is None:
                    res_str = f"【错误】找不到工具 {tool_name}"
                else:
                    res = func(**args)
                    if asyncio.iscoroutine(res):
                        res = await res
                    res_str = str(res)
                status = "ok"
            except Exception as e:
                res_str = f"【工具执行异常】{e}"
                status = "error"

            duration_ms = (time.time() - start_time) * 1000
            await ctx.emit(EventType.TOOL_RESULT, {
                "call_id": call_id,
                "tool": tool_name,
                "result": res_str[:500],
                "duration_ms": duration_ms,
                "status": status,
            })

            messages.append(ChatMessage(
                role="tool",
                content=res_str[:4000],
                tool_call_id=call_id,
            ))

        return {
            "messages": messages,
            "normal_calls": [],
        }


class ReActSubflow:
    """ReAct 工具循环工作流管理器

    组装：ReActInferenceNode -> ReActToolDispatchNode -> ReActToolExecutionNode -> 回环到 InferenceNode
    """

# @link:block FnModulesThinkingCoreWorkflowReactInit_8525a0 = Structure
    def __init__(self, client: Any, runner_ref: Optional[Any] = None) -> None:
        self.client = client
        self.runner_ref = runner_ref
        self.engine = StreamingWorkflowEngine()

        self.infer_node = ReActInferenceNode("inference", client=self.client, runner_ref=self.runner_ref)
        self.dispatch_node = ReActToolDispatchNode("dispatch", runner_ref=self.runner_ref)
        self.exec_node = ReActToolExecutionNode("execution", runner_ref=self.runner_ref)

        self._build_graph()

# @link:block FnModulesThinkingCoreWorkflowReactBuildGraph_a15f00 = Structure
    def _build_graph(self) -> None:
        self.engine.add_node(self.infer_node)
        self.engine.add_node(self.dispatch_node)
        self.engine.add_node(self.exec_node)

        self.engine.set_entry_point("inference")
        self.engine.add_edge("inference", "dispatch")

# @link:block FnModulesThinkingCoreWorkflowReactRouteAfterDispatch_60d056 = Structure
        def route_after_dispatch(state: Dict[str, Any]) -> Optional[str]:
            if state.get("is_finished"):
                return None
            if state.get("needs_retry"):
                return "inference"
            if (
                state.get("normal_calls")
                or state.get("delegate_calls")
                or state.get("control_calls")
                or state.get("query_calls")
                or state.get("role_calls")
            ):
                return "execution"
            return None

        self.engine.add_conditional_edge("dispatch", route_after_dispatch)

# @link:block FnModulesThinkingCoreWorkflowReactRouteAfterExecution_554eee = Structure
        def route_after_execution(state: Dict[str, Any]) -> Optional[str]:
            if state.get("is_finished"):
                return None
            if state.get("turn", 0) >= state.get("max_turns", 15):
                return None
            return "inference"

        self.engine.add_conditional_edge("execution", route_after_execution)

    async def run_scoped(
        self, *, messages: List[ChatMessage], tools: List[Dict[str, Any]],
        tier: str, model_id: str, max_turns: int,
        executor: Callable[[Any, int], Awaitable[str]],
    ) -> str:
        """单次结构化发言。复用原生工具子图，隔离 Agent 的总线、断点、委托与重试。"""
        if self.runner_ref is not None or not callable(executor):
            raise ValueError("受限回合要求独立客户端和受限工具执行器")
        result = await self.engine.run_isolated({
            "messages": messages, "tools_with_control": tools, "turn": 0,
            "tier": tier, "model_id": model_id, "max_turns": max_turns,
            "scoped_executor": executor,
        })
        return result["final_output"]

# @link:block FnModulesThinkingCoreWorkflowReactRun_33c0cd = Structure
    async def run(self, initial_state: Dict[str, Any]) -> str:
        """运行 ReAct 子图（含重试与上限保护），返回最终产出文本"""
        runner = self.runner_ref
        if runner is not None:
            runner._last_generation_failed = False
            runner._last_generation_error = ""
        raw_retries = getattr(runner, "GENERATE_RETRIES", 1) if runner else 1
        max_retries = raw_retries if isinstance(raw_retries, int) and raw_retries > 0 else 1
        raw_delay = getattr(runner, "GENERATE_RETRY_DELAY", 1.0) if runner else 1.0
        retry_delay = float(raw_delay) if isinstance(raw_delay, (int, float)) else 1.0
        last_error: Optional[Exception] = None

        for attempt in range(max_retries):
            try:
                final_state: Dict[str, Any] = {}
                async with aclosing(self.engine.run_stream(dict(initial_state))) as stream:
                    async for ev in stream:
                        if ev.event == EventType.WORKFLOW_END.value:
                            final_state = ev.payload.get("final_state") or {}
                        elif ev.event == EventType.NODE_ERROR.value:
                            err_msg = ev.payload.get("error", "ReAct 节点执行失败")
                            raise RuntimeError(err_msg)

                if final_state.get("is_finished"):
                    return final_state.get("final_output", "") or final_state.get("current_content", "")

                # 未显式 finished 且达到 max_turns
                if final_state.get("turn", 0) >= final_state.get("max_turns", 15):
                    logger.warning(f"[ReActSubflow] {initial_state.get('model_id')} 工具调用达到最大轮次")
                    expert_errors = final_state.get("expert_errors") or []
                    if initial_state.get("tier") == "expert" and expert_errors:
                        msg = "[工具调用达到上限]\n\n[工具调用失败记录]\n" + "\n".join(f"  - {e}" for e in expert_errors)
                    else:
                        msg = "[工具调用达到上限，返回当前结果]"
                    if runner is not None:
                        runner._last_generation_failed = True
                        runner._last_generation_error = msg[:500]
                    if runner and getattr(runner, "_thinker", None):
                        runner._thinker.record_control_decision({
                            "continue": False,
                            "result_summary": msg,
                            "failed": True,
                        })
                    return msg

                return final_state.get("final_output", "") or final_state.get("current_content", "")

            except Exception as e:
                last_error = e
                if attempt < max_retries - 1:
                    await asyncio.sleep(retry_delay * (2 ** attempt))
                else:
                    if runner is not None:
                        runner._status = "error"
                        runner._status_detail = str(e)[:300]
                        runner._last_generation_failed = True
                        runner._last_generation_error = str(e)[:500]
                        logger.error(f"[ReActSubflow] {runner.model_id} 工具调用失败: {e}")

        if last_error and "503" in str(last_error):
            err_out = "[系统] 模型 API 服务暂时繁忙（503），请稍后重试。"
        elif last_error is not None:
            err_out = f"[模型调用失败: {last_error}]"
        else:
            return ""
        if runner is not None:
            runner._last_generation_failed = True
            runner._last_generation_error = err_out[:500]
        if runner and getattr(runner, "_thinker", None):
            runner._thinker.record_control_decision({
                "continue": False,
                "result_summary": err_out,
                "failed": True,
            })
        return err_out
