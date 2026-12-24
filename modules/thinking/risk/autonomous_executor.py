"""Risk 模式主管/专家自主任务的受限工具执行器（P7）。

将自主任务从纯 LLM 文本分析升级为受权限约束的真实工具执行（复用 ToolManager / MCP 边界）：
- 默认仅允许只读查询类工具（READONLY_TOOL_ALLOWLIST）。
- 永久禁止自主任务通过工具委派/创建/接管同级主管或绕过 Risk 调度层级。
- 写文件、命令执行、删除、对外发送等副作用工具在只读自检或未授权场景下强制拒绝。
- 单次自主任务工具步数有严格上限（默认 3 步），避免无限循环与 token 失控。
- 保持与既有 JSON 输出（无 action 字段）100% 向后兼容。
"""
from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from modules.thinking.risk.contracts import MemberSpec
from utils.logger import setup_logger

logger = setup_logger("risk_autonomous_executor")

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)

# 只读检查默认允许的安全工具白名单
READONLY_TOOL_ALLOWLIST: frozenset[str] = frozenset({
    "read_file",
    "view_file",
    "list_dir",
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
    "search_memory",
    "blackboard_history",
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
    "edit_file",
    "replace_file_content",
    "delete_file",
    "remove_file",
    "exec_command",
    "run_command",
    "bash",
    "shell",
    "git_commit",
    "git_push",
    "git_reset",
    "send_email",
    "send_message",
    "http_post",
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


def _extract_tokens(usage: Any) -> Optional[int]:
    if not isinstance(usage, dict):
        return None
    total = usage.get("total_tokens")
    if isinstance(total, (int, float)) and total > 0:
        return int(total)
    prompt = usage.get("prompt_tokens") or 0
    completion = usage.get("completion_tokens") or 0
    if isinstance(prompt, (int, float)) and isinstance(completion, (int, float)):
        s = int(prompt) + int(completion)
        return s if s > 0 else None
    return None


def authorize_autonomous_tool(
    tool_name: str,
    *,
    actor: MemberSpec,
    check_kind: str = "readonly_check",
    allowed_tools: Optional[frozenset[str]] = None,
) -> Tuple[bool, str]:
    """校验自主任务是否允许调用指定工具（fail-closed）。"""
    name = str(tool_name or "").strip()
    if not name:
        return False, "empty_tool_name"
    if actor.tier not in ("large", "supervisor", "expert"):
        return False, "invalid_actor_tier"
    if name in _ALWAYS_FORBIDDEN_TOOLS:
        return False, "delegation_or_control_tool_forbidden"

    is_readonly = str(check_kind or "").strip().lower() in (
        "",
        "readonly_check",
        "readonly_self_check",
    )
    if is_readonly and name in _SIDE_EFFECT_TOOLS:
        return False, "side_effect_tool_forbidden_in_readonly_mode"

    effective_allow = allowed_tools if allowed_tools is not None else READONLY_TOOL_ALLOWLIST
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


def make_tool_enabled_autonomous_runner_fn(
    caller: Any,
    *,
    tool_executor: Optional[ToolExecutorFn] = None,
    security_check: Optional[SecurityCheckFn] = None,
    allowed_tools: Optional[frozenset[str]] = None,
    max_tool_steps: int = 3,
    observation_max_chars: int = 2000,
) -> Callable[[MemberSpec, str, Optional[MemberSpec], str], Awaitable[Dict[str, Any]]]:
    """构建支持受限真实工具执行的自主任务执行回调。

    - 模型可输出 `{"action":"tool_call","tool":"...","params":{...}}` 请求工具执行；
    - 或输出 `{"action":"final","public_evidence":"...","commander_report":"...","private_reply":"...","has_new_clue":false}` 结束；
    - 若模型直接输出不带 `action` 的结果 JSON，按 final 兼容处理。
    """
    exec_fn = tool_executor or _default_tool_executor
    allowlist = allowed_tools if allowed_tools is not None else READONLY_TOOL_ALLOWLIST
    step_cap = max(1, min(int(max_tool_steps or 3), 5))

    async def _run(
        supervisor: MemberSpec,
        objective: str,
        target_expert: Optional[MemberSpec],
        check_kind: str,
    ) -> Dict[str, Any]:
        actor = target_expert if target_expert is not None else supervisor
        tier = actor.tier if actor.tier in ("large", "supervisor", "expert") else "supervisor"
        invoke_fn = getattr(caller, "_invoke", None)
        if invoke_fn is None:
            return {
                "public_evidence": "",
                "commander_report": "",
                "private_reply": "",
                "has_new_clue": False,
                "tokens_used": 0,
                "tool_trace": [],
            }

        allowed_list = ", ".join(sorted(allowlist))
        sys_prompt = (
            f"你是「{actor.display_name}」（层级：{tier}），正在执行一次受限自主核查（类型：{check_kind}）。"
            f"你最多可以调用 {step_cap} 次受限只读工具，允许的工具仅限：{allowed_list}。"
            "禁止请求委派/创建同级主管或有副作用工具，禁止复述任何私聊原文。"
            "请仅输出 JSON：\n"
            '1) 调用工具：{"action":"tool_call","tool":"工具名","params":{...}}\n'
            '2) 完成核查：{"action":"final","public_evidence":"可公开的脱敏证据（可选）",'
            '"commander_report":"向总指挥的简短汇报（可选）",'
            '"private_reply":"回复队友的私信摘要","has_new_clue":false}'
        )

        observations: List[str] = []
        tool_trace: List[Dict[str, Any]] = []
        total_tokens = 0
        saw_tokens = False

        for step in range(step_cap + 1):
            parts = [f"核查目标：{objective}"]
            if observations:
                parts.append("已执行的工具观测结果：\n" + "\n".join(observations))
            if step == step_cap:
                parts.append("已达到工具调用步数上限，请立即输出 action=final 的最终结论 JSON。")
            user_prompt = "\n\n".join(parts)

            raw, usage = await invoke_fn(tier, sys_prompt, user_prompt)
            step_tok = _extract_tokens(usage)
            if step_tok is not None:
                total_tokens += step_tok
                saw_tokens = True

            parsed = _parse_json_obj(raw)
            if not isinstance(parsed, dict):
                return {
                    "public_evidence": "",
                    "commander_report": "",
                    "private_reply": "",
                    "has_new_clue": False,
                    "tokens_used": total_tokens if saw_tokens else None,
                    "tool_trace": tool_trace,
                }

            action = str(parsed.get("action") or "").strip().lower()
            is_tool_call = action == "tool_call" or (not action and bool(parsed.get("tool")))
            if not is_tool_call or step == step_cap:
                return {
                    "public_evidence": str(parsed.get("public_evidence") or "").strip(),
                    "commander_report": str(parsed.get("commander_report") or "").strip(),
                    "private_reply": str(parsed.get("private_reply") or "").strip(),
                    "has_new_clue": bool(parsed.get("has_new_clue", False)),
                    "tokens_used": total_tokens if saw_tokens else None,
                    "tool_trace": tool_trace,
                }

            tool_name = str(parsed.get("tool") or "").strip()
            raw_params = parsed.get("params")
            params = raw_params if isinstance(raw_params, dict) else {}

            allowed, reason_code = authorize_autonomous_tool(
                tool_name,
                actor=actor,
                check_kind=check_kind,
                allowed_tools=allowlist,
            )
            if not allowed:
                tool_trace.append({
                    "step": step + 1,
                    "tool": tool_name,
                    "status": "denied",
                    "reason": reason_code,
                })
                observations.append(f"[步骤{step + 1}] 工具 {tool_name} 被拒绝（{reason_code}）。")
                continue

            if security_check is not None:
                try:
                    sec_ok, sec_reason = await security_check(tool_name, params, actor)
                except Exception as sec_exc:
                    sec_ok, sec_reason = False, f"security_check_error:{type(sec_exc).__name__}"
                if not sec_ok:
                    tool_trace.append({
                        "step": step + 1,
                        "tool": tool_name,
                        "status": "denied",
                        "reason": sec_reason or "security_denied",
                    })
                    observations.append(f"[步骤{step + 1}] 工具 {tool_name} 被安全策略拦截（{sec_reason or 'security_denied'}）。")
                    continue

            try:
                res = await exec_fn(tool_name, params, actor)
                res_dict = res if isinstance(res, dict) else {"result": res}
                ok_flag = bool(res_dict.get("success", True))
                obs = _format_observation(res_dict, max_chars=observation_max_chars)
                tool_trace.append({
                    "step": step + 1,
                    "tool": tool_name,
                    "status": "ok" if ok_flag else "error",
                    "reason": "" if ok_flag else str(res_dict.get("error") or "tool_error"),
                })
                observations.append(f"[步骤{step + 1}] 工具 {tool_name} 返回：{obs}")
            except Exception as exc:
                logger.debug("[risk_autonomous_executor] 工具 %s 执行失败: %s", tool_name, exc)
                tool_trace.append({
                    "step": step + 1,
                    "tool": tool_name,
                    "status": "error",
                    "reason": type(exc).__name__,
                })
                observations.append(f"[步骤{step + 1}] 工具 {tool_name} 执行失败（{type(exc).__name__}）。")

        return {
            "public_evidence": "",
            "commander_report": "",
            "private_reply": "",
            "has_new_clue": False,
            "tokens_used": total_tokens if saw_tokens else None,
            "tool_trace": tool_trace,
        }

    return _run
