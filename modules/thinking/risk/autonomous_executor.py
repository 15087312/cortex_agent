"""Risk 模式主管/专家自主任务的受限工具执行器（P7）。

将自主任务从纯 LLM 文本分析升级为受权限约束的真实工具执行（复用 ToolManager / MCP 边界）：
- 默认仅允许只读查询类工具（READONLY_TOOL_ALLOWLIST）。
- 永久禁止自主任务通过工具委派/创建/接管同级主管或绕过 Risk 调度层级。
- 写文件、命令执行、删除、对外发送等副作用工具在只读自检或未授权场景下强制拒绝。
- 共用原生 ReAct 子图，逐次计费，私聊来源的调用绝不写通用快照或事件。
- 保持与既有 JSON 输出（无 action 字段）100% 向后兼容。
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
import re
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

from modules.thinking.risk.contracts import MemberSpec
from infra.model.base_model import ChatMessage, ChatResponse, ToolCall
from modules.thinking.risk.budget import RiskBudgetTracker, TurnBudget, TurnBudgetExhausted
from modules.thinking.risk.member_turn import MemberTools, member_prompt, run_member_turn, scope_tool_params
from utils.logger import setup_logger

logger = setup_logger("risk_autonomous_executor")

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)

# 只读检查默认允许的安全工具白名单（覆盖统一工具命名与 infra.tool_policy 中的只读查询工具）
READONLY_TOOL_ALLOWLIST: frozenset[str] = frozenset({
    "read_file",
    "read",
    "view_file",
    "list_dir",
    "list_directory",
    "directory_tree",
    "list_files",
    "grep_search",
    "search_files",
    "search_code",
    "get_file_info",
    "file_info",
    "git_status",
    "git_diff",
    "git_log",
    "web_search",
    "web_fetch",
    "query_knowledge",
    "knowledge_search",
    "knowledge_list",
    "memory_match",
    "event_query",
    "blackboard_history",
    "todo",
})

# 任何自主任务都禁止通过工具直接触发的层级/控制类工具
_ALWAYS_FORBIDDEN_TOOLS: frozenset[str] = frozenset({
    "delegate_task",
    "spawn_supervisor",
    "create_supervisor",
    "takeover_supervisor",
    "stop_supervisor",
    "pause_supervisor",
    "resume_supervisor",
})

# 有副作用工具：在 readonly_check / readonly_self_check 模式下强制拒绝
_SIDE_EFFECT_TOOLS: frozenset[str] = frozenset({
    "write_file",
    "write_text_file",
    "edit_file",
    "replace_file_content",
    "delete_file",
    "remove_file",
    "exec_command",
    "run_command",
    "run_pytest",
    "npm_run",
    "npm_install",
    "bash",
    "shell",
    "git_commit",
    "git_push",
    "git_reset",
    "send_email",
    "send_message",
    "http_post",
    "causal_graph_edit",
    "memory_manage",
    "knowledge_ingest",
    "knowledge_delete",
    "knowledge_reindex",
    "create_tool",
    "edit_tool",
    "delete_tool",
    "create_skill",
    "open_app",
})

ToolExecutorFn = Callable[[str, Dict[str, Any], MemberSpec], Awaitable[Dict[str, Any]]]
SecurityCheckFn = Callable[[str, Dict[str, Any], MemberSpec], Awaitable[Tuple[bool, str]]]


def _parse_json_obj(raw_text: str) -> Optional[Dict[str, Any]]:
    text = (raw_text or "").strip()
    if not text:
        return None
    m = _JSON_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    if text.startswith("{") and text.endswith("}"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return data
        except (ValueError, TypeError):
            pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])
            if isinstance(data, dict):
                return data
        except (ValueError, TypeError):
            pass
    return None


def _normalize_tool_names(tools: Iterable[str]) -> frozenset[str]:
    return frozenset(str(t).strip() for t in tools if str(t or "").strip())


def resolve_role_tool_allowlist(
    actor: MemberSpec,
    *,
    check_kind: str = "readonly_check",
    base_allowlist: Optional[frozenset[str]] = None,
    role_allowlists: Optional[Dict[str, Iterable[str]]] = None,
    use_default_role_whitelists: bool = True,
) -> frozenset[str]:
    """按成员/角色动态解析自主任务允许的工具集合（始终 fail-closed 收窄）。

    优先级：
    1. `actor.allowed_tools`（成员名册冻结的显式白名单）；
    2. `role_allowlists`（按 `member_id` -> `role` -> `tier` 匹配）；
    3. `infra.tool_policy.DEFAULT_TOOL_WHITELISTS`（按精确 `actor.role` 匹配，含 `"*"` 不收窄）；
    4. 基础只读白名单 `base_allowlist`（默认 `READONLY_TOOL_ALLOWLIST`）。

    无论来源如何，永久剔除 `_ALWAYS_FORBIDDEN_TOOLS`；在只读模式下强制剔除 `_SIDE_EFFECT_TOOLS`
    且限定为 `base_allowlist` 的子集，防止任何角色配置在只读核查中越权放行副作用工具。
    """
    # check_kind 是模型提供的任务标签，不能提升权限。调用方也只能收窄只读集合。
    base = READONLY_TOOL_ALLOWLIST
    if base_allowlist is not None:
        base = base.intersection(base_allowlist)
    candidate: Optional[frozenset[str]] = None
    actor_tools = actor.allowed_tools
    if actor_tools is not None:
        candidate = _normalize_tool_names(actor_tools)
    elif role_allowlists:
        for key in (actor.member_id, actor.role, actor.tier):
            if key and key in role_allowlists:
                candidate = _normalize_tool_names(role_allowlists[key])
                break
    if candidate is None and use_default_role_whitelists and actor.role:
        try:
            from infra.tool_policy import DEFAULT_TOOL_WHITELISTS
            raw_wl = DEFAULT_TOOL_WHITELISTS.get(actor.role)
            if raw_wl is not None and "*" not in raw_wl:
                candidate = _normalize_tool_names(raw_wl)
        except ImportError as exc:
            logger.warning("[risk_autonomous_executor] 默认工具策略不可用: %s", exc)
            return frozenset()

    if candidate is not None and "*" not in candidate:
        base = base.intersection(candidate)
    return base.difference(_ALWAYS_FORBIDDEN_TOOLS, _SIDE_EFFECT_TOOLS)


def make_tool_security_gate_check(
    *,
    session_id: str = "",
    gate: Any = None,
) -> SecurityCheckFn:
    """将项目全局 ToolSecurityGate 包装为自主任务 `security_check` 钩子（fail-closed）。"""
    async def _check(
        tool_name: str,
        params: Dict[str, Any],
        actor: MemberSpec,
    ) -> Tuple[bool, str]:
        resolved_gate = gate
        if resolved_gate is None:
            from infra.security_gate import get_tool_security_gate
            resolved_gate = get_tool_security_gate()
        caller_tier = actor.tier if actor.tier in ("large", "supervisor", "expert") else "supervisor"
        ok, reason = await resolved_gate.check(
            tool_name=tool_name,
            tool_params=params or {},
            caller_tier=caller_tier,
            caller_model_id=actor.member_id,
            dialog_context="",
            caller_role=actor.policy_role or actor.role or caller_tier,
            session_id=session_id,
        )
        return bool(ok), str(reason or "")

    return _check


def authorize_autonomous_tool(
    tool_name: str,
    *,
    actor: MemberSpec,
    check_kind: str = "readonly_check",
    allowed_tools: Optional[frozenset[str]] = None,
    role_allowlists: Optional[Dict[str, Iterable[str]]] = None,
    use_default_role_whitelists: bool = True,
) -> Tuple[bool, str]:
    """校验自主任务是否允许调用指定工具（fail-closed）。"""
    name = str(tool_name or "").strip()
    if not name:
        return False, "empty_tool_name"
    if actor.tier not in ("large", "supervisor", "expert"):
        return False, "invalid_actor_tier"
    if name in _ALWAYS_FORBIDDEN_TOOLS:
        return False, "delegation_or_control_tool_forbidden"

    if name in _SIDE_EFFECT_TOOLS:
        return False, "side_effect_tool_forbidden_in_readonly_mode"

    effective_allow = resolve_role_tool_allowlist(
        actor,
        check_kind=check_kind,
        base_allowlist=allowed_tools,
        role_allowlists=role_allowlists,
        use_default_role_whitelists=use_default_role_whitelists,
    )
    if name not in effective_allow:
        return False, "tool_not_in_allowlist"
    return True, "ok"


async def _default_tool_executor(
    tool_name: str,
    params: Dict[str, Any],
    actor: MemberSpec,
) -> Dict[str, Any]:
    """通过既有 ToolManager（统一 MCP 路由）执行单个已授权工具。"""
    from infra.tool_manager.tool_manager import tool_manager

    caller_role = actor.tier if actor.tier in ("large", "supervisor", "expert") else "supervisor"
    return await tool_manager.call_tool(
        tool_name=tool_name,
        params=params or {},
        caller_role=caller_role,
        caller_model_id=actor.member_id,
    )


def _format_observation(result: Dict[str, Any], max_chars: int = 2000) -> str:
    try:
        text = json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(result)
    if len(text) > max_chars:
        return text[:max_chars] + "...(truncated)"
    return text


@dataclass(frozen=True)
class AutonomousToolRunner:
    """独立调用保留原有四参数接口，在 Risk 任务内由调用方提供逐步计费上下文。"""
    run_metered: Callable[..., Awaitable[Dict[str, Any]]]

    async def __call__(self, supervisor, objective, target_expert, check_kind):
        return await self.run_metered(supervisor, objective, target_expert, check_kind)


AutonomousBudgetExhausted = TurnBudgetExhausted


class _PrivateMemberTools(MemberTools):
    """只使用普通工具门控和 MCP，回包只留在当前子图内，不进入会话事件。"""

    status = "ok"

    def _push_tool_call(self, tc, args):
        pass

    def _push_tool_result(self, tc, result, *, status="ok", **kwargs):
        self.status = status

    def _push_todo_update(self):
        pass


class _TextAdapter:
    """兼容只实现 _invoke 的外部文本适配器。真实 chat 客户端绝不解析文本工具指令。"""

    def __init__(self, invoke, tier):
        self.invoke = invoke
        self.tier = tier

    async def chat(self, messages, **kwargs):
        prompt = "\n\n".join(m.content or "" for m in messages if m.role in ("user", "tool"))
        raw, usage = await self.invoke(self.tier, messages[0].content, prompt)
        obj = _parse_json_obj(raw) or {}
        msg = ChatMessage(role="assistant", content=raw)
        if obj.get("action") == "tool_call" or (not obj.get("action") and obj.get("tool")):
            msg.tool_calls = [ToolCall(
                id=f"legacy_{len(messages)}", name=str(obj.get("tool") or ""),
                arguments=json.dumps(obj.get("params") or {}, ensure_ascii=False),
            )]
        return ChatResponse(message=msg, usage=usage)


def _local_schema(name, fields):
    return {"type": "function", "function": {
        "name": name, "description": "仅当前 Risk 运行范围内可用",
        "parameters": {"type": "object", "properties": {
            key: {"type": kind} for key, kind in fields.items()
        }},
    }}


def make_tool_enabled_autonomous_runner_fn(
    caller: Any,
    *,
    tool_executor: Optional[ToolExecutorFn] = None,
    security_check: Optional[SecurityCheckFn] = None,
    use_security_gate: bool = False,
    session_id: str = "",
    public_repo: Optional[Any] = None,
    private_repo: Optional[Any] = None,
    members_by_id: Optional[Dict[str, MemberSpec]] = None,
    private_enabled: bool = True,
    private_coord: Optional[Any] = None,
    run_id: str = "",
    allowed_tools: Optional[frozenset[str]] = None,
    role_allowlists: Optional[Dict[str, Iterable[str]]] = None,
    use_default_role_whitelists: bool = True,
    max_tool_steps: Optional[int] = None,
    observation_max_chars: int = 2000,
) -> Callable[[MemberSpec, str, Optional[MemberSpec], str], Awaitable[Dict[str, Any]]]:
    """构建支持受限真实工具执行的自主任务执行回调。

    - 核查使用原生 function calling，只在提交最终报告时输出 JSON。
    - `use_security_gate=True` 且未显式提供 `security_check` 时，默认接入 `ToolSecurityGate`（fail-closed）。
    """
    exec_fn = tool_executor or _default_tool_executor
    effective_security_check = security_check
    if effective_security_check is None and (use_security_gate or tool_executor is None):
        effective_security_check = make_tool_security_gate_check(session_id=session_id)
    base_allow = allowed_tools if allowed_tools is not None else READONLY_TOOL_ALLOWLIST

    async def _run(
        supervisor: MemberSpec,
        objective: str,
        target_expert: Optional[MemberSpec],
        check_kind: str,
        *,
        budget: Optional[RiskBudgetTracker] = None,
        first_reservation: str = "",
        cancel_event: Optional[asyncio.Event] = None,
    ) -> Dict[str, Any]:
        actor = target_expert if target_expert is not None else supervisor
        tier = actor.tier if actor.tier in ("large", "supervisor", "expert") else "supervisor"
        step_cap = max(1, int(max_tool_steps or (budget.max_model_calls if budget else 12)))
        get_client = getattr(caller, "_get_client", None)
        native = callable(get_client)
        client = get_client(tier) if callable(get_client) else _TextAdapter(caller._invoke, tier)
        actor_allowlist = resolve_role_tool_allowlist(
            actor,
            check_kind=check_kind,
            base_allowlist=base_allow,
            role_allowlists=role_allowlists,
            use_default_role_whitelists=use_default_role_whitelists,
        )
        can_read_risk_board = bool(
            public_repo is not None
            and str(run_id or "").strip()
            and callable(getattr(public_repo, "list_recent_public_posts", None))
        )
        can_use_risk_dm = bool(
            private_enabled
            and private_coord is None
            and private_repo is not None
            and str(run_id or "").strip()
            and callable(getattr(private_repo, "list_threads_for_member", None))
            and callable(getattr(private_repo, "read_messages_for_member", None))
        )
        can_send_risk_dm = bool(
            can_use_risk_dm
            and members_by_id
            and callable(getattr(private_repo, "get_or_create_thread", None))
            and callable(getattr(private_repo, "post_message", None))
        )
        # 真实核查只获得脱敏目标，消息收发由 PrivateTurnCoordinator 在双人线程内完成。
        # 独立调用仍支持显式注入私聊仓库，不把私聊工具注册到全局。
        if native:
            actor_allowlist = actor_allowlist.difference({"blackboard_history"})
            runner = _PrivateMemberTools(actor, session_id, run_id, objective)
            tools = runner.schemas(actor_allowlist)
        else:
            tools = [_local_schema(name, {}) for name in sorted(actor_allowlist)]
        if can_read_risk_board:
            tools.append(_local_schema("risk_board_read", {"limit": "integer"}))
        if can_use_risk_dm:
            tools.append(_local_schema("risk_dm_list", {}))
            tools.append(_local_schema("risk_dm_read", {
                "thread_id": "string", "after_seq": "integer", "limit": "integer",
            }))
        if can_send_risk_dm:
            tools.append(_local_schema("risk_dm_send", {"to": "string", "body": "string"}))
        allowed_list = ", ".join(t["function"]["name"] for t in tools) or "（无可用工具）"
        board_hint = (
            "其中 risk_board_read（参数可选 {\"limit\":20}，服务端强制锁定当前 run）可直接只读查看当前 Risk 公共黑板（risk_public_posts，不含私聊）；"
            if can_read_risk_board else ""
        )
        dm_hint = (
            "risk_dm_list（无参数）仅列出你本人参与的双人私聊线程；"
            "risk_dm_read（参数 {\"thread_id\":\"...\",\"after_seq\":0,\"limit\":20}）仅可读取你本人参与的线程；"
            + (
                "risk_dm_send（参数 {\"to\":\"对方member_id\",\"body\":\"内容\"}）仅可向本轮获准成员发送隔离私聊（不触发递归唤醒）。"
                if can_send_risk_dm else ""
            )
            + "严禁把任何私聊原文写入 public_evidence 或 commander_report。"
            if can_use_risk_dm else
            "私聊收发已由 Risk 编排器原生完成，本核查只负责用只读工具核实客观事实，禁止复述任何私聊原文。"
        )
        sys_prompt = (
            f"你是「{actor.display_name}」（层级：{tier}），正在执行一次受限自主核查（类型：{check_kind}）。"
            f"你最多可以调用 {step_cap} 次受限只读工具，允许的工具仅限：{allowed_list}。"
            f"{board_hint}"
            f"{dm_hint}"
            "禁止请求委派/创建同级主管或有副作用工具。"
            "需要核查时请用原生工具调用。完成后仅输出 JSON："
            '{"public_evidence":"可公开的脱敏证据（可选）",'
            '"commander_report":"向总指挥的简短汇报（可选）",'
            '"private_reply":"回复队友的私信摘要","has_new_clue":false}'
        )
        tool_trace: List[Dict[str, Any]] = []

        async def handle(call, params, turn):
            step = len(tool_trace)
            tool_name = call.name

            def finish(status, reason="", observation=""):
                tool_trace.append({
                    "step": step + 1, "tool": tool_name, "status": status, "reason": reason,
                })
                return observation or f"工具 {tool_name} {status}（{reason}）"

            # 服务端作用域锁定的 Risk 公共黑板只读工具（仅当前 run 的 risk_public_posts，绝不读私聊或其他 run）
            if tool_name == "risk_board_read" and can_read_risk_board:
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError()
                try:
                    raw_limit = params.get("limit", 20)
                    lim = 20 if isinstance(raw_limit, bool) else max(1, min(int(raw_limit or 20), 50))
                except (TypeError, ValueError):
                    lim = 20
                try:
                    rows = public_repo.list_recent_public_posts(str(run_id).strip(), limit=lim)
                    items = [
                        {
                            "public_seq": p.get("public_seq"),
                            "round_no": p.get("round_no"),
                            "sender_id": p.get("sender_id"),
                            "sender_name": p.get("sender_name"),
                            "kind": p.get("kind"),
                            "body": str(p.get("body") or "")[:400],
                        }
                        for p in (rows or [])
                    ]
                    obs = _format_observation(
                        {"success": True, "run_id": str(run_id).strip(), "count": len(items), "posts": items},
                        max_chars=observation_max_chars,
                    )
                    return finish("ok", "", obs)
                except Exception as exc:
                    return finish("error", type(exc).__name__)

            # 服务端参与者隔离的双人私聊工具（仅限当前 run 与本人参与的线程；绝不暴露给第三人或全局 ToolRegistry）
            if tool_name == "risk_dm_list" and can_use_risk_dm:
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError()
                try:
                    threads = private_repo.list_threads_for_member(str(run_id).strip(), actor.member_id)
                    items = [
                        {
                            "thread_id": t.get("thread_id"),
                            "member_lo": t.get("member_lo"),
                            "member_hi": t.get("member_hi"),
                            "last_seq": t.get("last_seq", 0),
                            "state": t.get("state", "open"),
                        }
                        for t in (threads or [])
                    ]
                    obs = _format_observation(
                        {"success": True, "count": len(items), "threads": items},
                        max_chars=observation_max_chars,
                    )
                    return finish("ok", "", obs)
                except Exception as exc:
                    return finish("error", type(exc).__name__)

            if tool_name == "risk_dm_read" and can_use_risk_dm:
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError()
                tid = str(params.get("thread_id") or "").strip()
                if not tid:
                    return finish("denied", "missing_thread_id")
                try:
                    raw_after = params.get("after_seq", 0)
                    after_seq = 0 if isinstance(raw_after, bool) else max(0, int(raw_after or 0))
                    raw_lim = params.get("limit", 20)
                    lim = 20 if isinstance(raw_lim, bool) else max(1, min(int(raw_lim or 20), 50))
                except (TypeError, ValueError):
                    after_seq, lim = 0, 20
                try:
                    threads = private_repo.list_threads_for_member(run_id, actor.member_id)
                    if not any(t.get("thread_id") == tid for t in threads):
                        return finish("denied", "member_not_participant")
                    msgs = private_repo.read_messages_for_member(
                        thread_id=tid,
                        member_id=actor.member_id,
                        after_seq=after_seq,
                        limit=lim,
                    )
                    items = [
                        {
                            "seq": m.get("seq"),
                            "round_no": m.get("round_no", 0),
                            "sender_id": m.get("sender_id"),
                            "body": str(m.get("body") or "")[:400],
                        }
                        for m in (msgs or [])
                    ]
                    obs = _format_observation(
                        {"success": True, "thread_id": tid, "count": len(items), "messages": items},
                        max_chars=observation_max_chars,
                    )
                    return finish("ok", "", obs)
                except PermissionError:
                    return finish("denied", "member_not_participant")
                except Exception as exc:
                    return finish("error", type(exc).__name__)

            if tool_name == "risk_dm_send" and can_send_risk_dm:
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError()
                to_id = str(params.get("to") or "").strip()
                dm_body = str(params.get("body") or "").strip()[:4000]
                peer = (members_by_id or {}).get(to_id)
                if not dm_body:
                    return finish("denied", "empty_dm_body")
                if peer is None or peer.member_id == actor.member_id or peer.tier not in ("large", "supervisor", "expert"):
                    return finish("denied", "invalid_dm_recipient")
                try:
                    th = private_repo.get_or_create_thread(
                        session_id=session_id,
                        run_id=str(run_id).strip(),
                        member_a=actor.member_id,
                        member_b=peer.member_id,
                        retention_days=7,
                    )
                    msg, _ = private_repo.post_message(
                        thread_id=str(th["thread_id"]),
                        sender_id=actor.member_id,
                        body=dm_body,
                        round_no=0,
                    )
                    obs = _format_observation(
                        {
                            "success": True,
                            "thread_id": th["thread_id"],
                            "message_id": msg["message_id"],
                            "to": peer.member_id,
                            "seq": msg["seq"],
                        },
                        max_chars=observation_max_chars,
                    )
                    return finish("ok", "", obs)
                except PermissionError:
                    return finish("denied", "sender_not_participant")
                except Exception as exc:
                    return finish("error", type(exc).__name__)

            allowed, reason_code = authorize_autonomous_tool(
                tool_name,
                actor=actor,
                check_kind=check_kind,
                allowed_tools=base_allow,
                role_allowlists=role_allowlists,
                use_default_role_whitelists=use_default_role_whitelists,
            )
            if not allowed:
                return finish("denied", reason_code)
            if native and tool_executor is None and security_check is None:
                # 不走 ToolManager 的通用调用记录，复用 Runner 对 owner、审批和回执的处理。
                obs = await runner.execute(call, params, turn)
                return finish(runner.status, observation=obs[:observation_max_chars])
            denial = scope_tool_params(tool_name, params, actor, session_id)
            if denial:
                return finish("denied", denial)
            if effective_security_check is not None:
                try:
                    sec_ok, sec_reason = await effective_security_check(tool_name, params, actor)
                except Exception as exc:
                    return finish("denied", f"security_check_error:{type(exc).__name__}")
                if not sec_ok:
                    return finish("denied", sec_reason or "security_denied")
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError()
            try:
                res = await exec_fn(tool_name, params, actor)
                result = res if isinstance(res, dict) else {"result": res}
                obs = _format_observation(result, max_chars=observation_max_chars)
                if not result.get("success", True):
                    return finish("error", str(result.get("error") or "tool_error"), obs)
                return finish("ok", observation=obs)
            except Exception as exc:
                return finish("error", type(exc).__name__)

        def denied(call):
            tool_trace.append({"step": len(tool_trace) + 1, "tool": call.name,
                               "status": "denied", "reason": "tool_not_in_allowlist"})

        from modules.thinking.risk.model_caller import _evidence_rule_hint, _prepare_turn_images_for_tier
        prompt, images = _prepare_turn_images_for_tier(tier, f"核查目标：{objective}", session_id)
        system = member_prompt(actor, sys_prompt + "\n" + _evidence_rule_hint())
        raw, tokens = await run_member_turn(
            client=client, actor=actor, tools=tools, handler=handle, max_tools=step_cap,
            messages=[ChatMessage(role="system", content=system),
                      ChatMessage(role="user", content=prompt, images=images)],
            meter=TurnBudget(budget, first_reservation, cancel_event) if budget else None,
            on_denied=denied,
        )
        parsed = _parse_json_obj(raw) or {}
        return {
            "public_evidence": str(parsed.get("public_evidence") or "").strip(),
            "commander_report": str(parsed.get("commander_report") or "").strip(),
            "private_reply": str(parsed.get("private_reply") or "").strip(),
            "has_new_clue": bool(parsed.get("has_new_clue", False)),
            "tokens_used": tokens,
            "tool_trace": tool_trace,
        }

    return AutonomousToolRunner(_run)
