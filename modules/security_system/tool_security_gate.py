"""
工具安全门控 — 所有工具调用经过统一安全审查

设计意图：
  所有工具调用必须经过此门控。根据工具风险等级和执行模式，
  决定是直接放行、LLM 审批还是用户确认。

  多层防护链（从外到内）：
  1. check() — 外层包装：缓存相同调用 + 分发到 _check_impl
  2. _check_impl() — 实际审查：极端危险阻断 → 模式检查 → 风险等级检查
  3. _check_extreme_danger() — 硬阻断（rm -rf / 等）
  4. LLM 审批（HIGH 风险工具）
  5. 用户确认（control 模式）

  缓存设计（2026-06 新增）：
  完全相同的 tool_name + params 第二次调用直接返回缓存结果，
  避免同一命令重复触发 LLM 审批。缓存仅在当前会话有效，重启后清空。

 风险分级：
- LOW:    查询类工具，直接放行
- MEDIUM: 文件修改/白名单命令，快速路径检查
- HIGH:   exec_command/kill_process/git_push 等，需要审批
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, Callable, Dict, Optional, Tuple
from utils.logger import setup_logger
from modules.security_system.audit_logger import SecurityAuditLogger
import modules.security_system.memory_access_policy  # noqa: F401 — 注册服务端记忆访问策略端口

logger = setup_logger("tool_security_gate")

# 模块级事件回调 — stream 系统启动时注入
_security_event_callback: Optional[Callable[[Dict[str, Any]], None]] = None


# @link:block FnModulesSecuritySystemToolSecurityGateSetSecurityEventCallback_3ca5f8 = Structure
def set_security_event_callback(callback: Callable[[Dict[str, Any]], None]):
    """设置安全事件回调（由 stream 系统调用）"""
    global _security_event_callback
    _security_event_callback = callback


# @link:block FnModulesSecuritySystemToolSecurityGateEmitSecurityEvent_67e74e = Structure
def _emit_security_event(
    event_type: str,
    tool_name: str,
    caller_model_id: str,
    success: bool,
    detail: str = "",
    duration_ms: int = 0,
    request_id: str = "",
    extra_fields: Optional[Dict[str, Any]] = None,
):
    """推送安全事件到 stream"""
    if not _security_event_callback:
        # 不再静默：无回调说明安全系统事件通道未接通，交互类事件会退化为
        # 「卡片不出现 + 审批超时自动拒绝」，至少留下可诊断的告警。
        logger.warning(f"安全事件回调未设置，事件丢弃: {event_type}/{tool_name}")
        return
    try:
        payload = {
            "caller": caller_model_id,
            "detail": detail,
            "duration_ms": duration_ms,
            "request_id": request_id,
        }
        if extra_fields:
            payload.update(extra_fields)
        event = {
            "event_type": "security",
            "source": "tool_security_gate",
            "target": tool_name,
            "action": event_type,
            "success": success,
            "payload": payload,
        }
        _security_event_callback(event)
    except Exception as e:
        # 回调抛错 = 审批/交互卡片不出现，请求只能等审批超时（§133 结论层）。
        logger.warning(f"[安全门控] 安全事件回调失败，审批卡片可能不出现: {e}", exc_info=True)
        # 仅直接投递给门面订阅分发器（不重入 _raw_emitter，避免无限递归）
        try:
            from infra import security_gate as _sg
            dispatcher = getattr(_sg, "_security_event_dispatcher", None)
            if callable(dispatcher):
                dispatcher(event)
        except Exception as e2:
            logger.error(f"[安全门控] 安全事件门面兜底分发也失败: {e2}", exc_info=True)


# ── 从 ToolRegistry 动态读取风险等级和写操作工具（消除硬编码集合） ──

# @link:block FnModulesSecuritySystemToolSecurityGateGetHighRiskTools_8e9c3d = Structure
def _get_high_risk_tools() -> set:
    """HIGH + CRITICAL 风险工具（需要审批）"""
    from infra.tool_manager.tool_registry import ToolRegistry
    return ToolRegistry.get_tools_by_risk("HIGH") | ToolRegistry.get_tools_by_risk("CRITICAL")

# @link:block FnModulesSecuritySystemToolSecurityGateGetMediumRiskTools_239816 = Structure
def _get_medium_risk_tools() -> set:
    """MEDIUM 风险工具（快速路径检查）"""
    from infra.tool_manager.tool_registry import ToolRegistry
    return ToolRegistry.get_tools_by_risk("MEDIUM")

# @link:block FnModulesSecuritySystemToolSecurityGateGetMutationTools_ce87f0 = Structure
def _get_mutation_tools() -> set:
    """写操作工具（category 为 mutation 或 admin 的工具）"""
    from infra.tool_manager.tool_registry import ToolRegistry
    return ToolRegistry.get_mutation_tools()

def _get_low_risk_tools() -> set:
    """LOW 风险工具（明确注册为只读/低风险的工具集合）"""
    from infra.tool_manager.tool_registry import ToolRegistry
    return ToolRegistry.get_tools_by_risk("LOW")


# 已知控制工具（不入 ToolRegistry，但由 runner_tool_executor 内部受控处理）
_KNOWN_CONTROL_TOOLS: frozenset[str] = frozenset({
    "delegate_task", "delegate_pipeline", "continue_thinking",
    "query_tool_details", "request_skill", "stop_skill", "list_skills",
    "stop_task", "query_delegation", "resume_delegation", "inspect_delegation",
    "spawn_agent", "list_agents", "talk_to_agent", "inspect_agent", "resume_agent",
    "read_context", "narrow_my_tools", "reset_my_tools", "set_memory_focus",
    "ask_user", "finish_task", "submit_final_answer",
})


def _resolve_mcp_target_risk(tool_params: Dict[str, Any]) -> Optional[str]:
    """透传 mcp_call_tool 目标远程工具的真实风险分级（destructiveHint / risk_level）。"""
    target_name = str(
        (tool_params or {}).get("tool")
        or (tool_params or {}).get("tool_name")
        or (tool_params or {}).get("name")
        or ""
    ).strip()
    if not target_name:
        return None
    try:
        from infra.mcp.factory import get_server_manager
        from infra.mcp.types import derive_mcp_risk_and_category

        mgr = get_server_manager()
        all_tools = mgr.get_all_tools() if hasattr(mgr, "get_all_tools") else {}
        tdef = all_tools.get(target_name) if isinstance(all_tools, dict) else None
        if tdef is None:
            return None
        annotations = getattr(tdef, "annotations", None) or {}
        if isinstance(annotations, dict) and (
            annotations.get("destructiveHint") is True
            or annotations.get("destructive_hint") is True
        ):
            return "HIGH"
        risk, _ = derive_mcp_risk_and_category(annotations)
        if str(risk).upper() in ("HIGH", "CRITICAL"):
            return "HIGH"
        if str(risk).upper() == "MEDIUM":
            return "MEDIUM"
    except (ImportError, RuntimeError, TypeError, KeyError):
        return None
    return None


def _is_unannotated_mcp_tool(tool_name: str, tool_params: Dict[str, Any]) -> bool:
    """判断外部 MCP 工具是否未声明 readOnlyHint=True（未声明时 edit/yolo 强制审查，禁止静默放行）。"""
    try:
        from infra.mcp.factory import get_server_manager
        mgr = get_server_manager()
        all_tools = mgr.get_all_tools() if hasattr(mgr, "get_all_tools") else {}
        if not isinstance(all_tools, dict):
            all_tools = {}
    except (ImportError, RuntimeError, TypeError, AttributeError):
        all_tools = {}

    def _is_readonly_declared(tdef: Any) -> bool:
        anns = getattr(tdef, "annotations", None) or {}
        if not isinstance(anns, dict):
            return False
        if anns.get("destructiveHint") is True or anns.get("destructive_hint") is True:
            return False
        return anns.get("readOnlyHint") is True or anns.get("read_only_hint") is True

    if tool_name == "mcp_call_tool":
        target_name = str(
            (tool_params or {}).get("tool")
            or (tool_params or {}).get("tool_name")
            or (tool_params or {}).get("name")
            or ""
        ).strip()
        if not target_name:
            return True
        tdef = all_tools.get(target_name)
        if tdef is None:
            return True
        return not _is_readonly_declared(tdef)

    if tool_name in all_tools:
        # 同名本地内置工具优先（与 CombinedToolProvider 保持一致）
        try:
            from infra.tool_manager.tool_registry import ToolRegistry
            local_info = ToolRegistry.get_tool(tool_name) if hasattr(ToolRegistry, "get_tool") else None
            if local_info is not None and getattr(local_info, "source", "") != "mcp":
                return False
        except (ImportError, RuntimeError, TypeError, AttributeError):
            pass
        return not _is_readonly_declared(all_tools[tool_name])
    return False


_ALLOWED_APPROVAL_SCOPES = frozenset({"once", "session_tool", "session_workspace_write"})
_WORKSPACE_WRITE_GRANT_EXCLUDED = frozenset({
    "exec_command", "run_command", "run_script", "run_python",
    "kill_process", "git_push", "http_post",
    "cortexflow_create_workflow", "cortexflow_update_workflow",
    "cortexflow_delete_workflow", "cortexflow_rollback_workflow",
    "cortexflow_run", "cortexflow_resume", "cortexflow_cancel",
    "browser_execute",
})


def _resolve_effective_risk(tool_name: str, tool_params: Dict[str, Any]) -> str:
    """判定工具真实有效风险等级；未知/未注册工具 fail-closed 按 HIGH 处理。"""
    if tool_name in _get_high_risk_tools():
        return "HIGH"
    if tool_name == "mcp_call_tool":
        remote_risk = _resolve_mcp_target_risk(tool_params)
        if remote_risk == "HIGH":
            return "HIGH"
        return "MEDIUM"
    if tool_name in _get_medium_risk_tools():
        return "MEDIUM"
    if tool_name in _get_low_risk_tools() or tool_name in _KNOWN_CONTROL_TOOLS:
        return "LOW"
    return "HIGH"


# Plan 模式下 delegate_task 的写操作关键词（供 model_runner 和 security_gate 共用）
DELEGATE_WRITE_KEYWORDS = {
    "写入", "创建文件", "修改文件", "删除文件", "执行命令",
    "安装", "部署", "推送", "提交代码", "编写代码", "写文件",
    "新建文件", "编辑文件", "delete file", "execute command",
    "install", "deploy", "push --force", "git push",
    "commit", "edit file", "run command", "rm -rf",
    "write file", "create file", "modify file",
    "compile", "build", "write a", "write the",
}

# 用户审查超时（秒）
USER_REVIEW_TIMEOUT = 120

# ── 绝对危害性检测 — 无论何种模式都硬阻断 ──
import re as _re
_EXTREME_DANGER_PATTERNS_RAW = [
    # Unix destructive（兼容 -rf/-fr/-rfv、分开参数 -r -f、GNU 长参数 --recursive --force）
    r'\brm\s+(?:(?:-[a-zA-Z]*[rR][a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*[rR][a-zA-Z]*|(?:-[rRf]|--recursive|--force|--no-preserve-root)\s+){1,4})\s*/',
    r'\brm\s+(?:(?:-[a-zA-Z]*[rR][a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*[rR][a-zA-Z]*|(?:-[rRf]|--recursive|--force)\s+){1,4})\s*~',
    r'\brm\s+(?:(?:-[a-zA-Z]*[rR][a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*[rR][a-zA-Z]*|(?:-[rRf]|--recursive|--force)\s+){1,4})\s*\.\s*$',
    r':\(\)\s*\{.*\|.*\}',                         # fork bomb :(){ :|:& };:
    r'\bmkfs\.',                                   # mkfs
    r'\bdd\s+if=/dev/',                            # dd if=/dev/zero etc
    r'>\s*/dev/sd',                                # overwrite disk
    r'nc\s+-l',                                    # reverse shell listener
    r'ncat\s+-l',                                  # reverse shell listener
    # Windows destructive
    r'del\s+/[sS]\s+/[qQ]\s+[A-Z]:\\',            # del /s /q C:\
    r'rd\s+/[sS]\s+/[qQ]\s+[A-Z]:\\',             # rd /s /q C:\
    r'\bformat\s+[A-Z]:',                          # format C:
    r'Remove-Item\s+.*-Recurse\s+.*-Force\s+[A-Z]:\\',  # PowerShell rm -rf
    r'Clear-RecycleBin\s.*-Force',                  # Empty recycle bin
    r'Invoke-Expression.*IEX.*Net\.WebClient',     # PowerShell download+execute
    r'New-Object\s+Net\.WebClient.*DownloadString', # PowerShell download
    r'powershell.*-enc\s+[A-Za-z0-9+/=]{20,}',     # Encoded PowerShell
]
_EXTREME_DANGER_RE = [_re.compile(p, _re.IGNORECASE) for p in _EXTREME_DANGER_PATTERNS_RAW]


# @link:block FnModulesSecuritySystemToolSecurityGateCheckExtremeDanger_29caa8 = Structure
def _check_extreme_danger(tool_name: str, tool_params: Dict[str, Any]) -> Optional[str]:
    """绝对危害性检测 — 匹配则硬阻断，无论执行模式

    检查 exec_command/run_command 的 command 参数，
    以及 run_script/run_python 的 code 参数。
    """
    # 提取要检查的文本
    texts = []
    if tool_name in ("exec_command", "run_command"):
        cmd = tool_params.get("command", "")
        if cmd:
            texts.append(cmd)
    elif tool_name in ("run_script", "run_python"):
        code = tool_params.get("code", "")
        if code:
            texts.append(code)

    for text in texts:
        for pattern in _EXTREME_DANGER_RE:
            if pattern.search(text):
                return f"极端危险操作被拦截: 匹配模式 '{pattern.pattern}'"
    return None


class ToolSecurityGate:
    """工具安全门控 — 统一审查所有工具调用"""

    # 用户审批等待上限（秒）。模式切换审批也复用本门控的 pending_reviews，
    # 由 model_runner 通过本类属性读取，避免两处各写一个超时常量。
    REVIEW_TIMEOUT = USER_REVIEW_TIMEOUT

    # 类级别 pending_reviews，供 @classmethod resolve_review 访问
    _pending_reviews: Dict[str, asyncio.Future] = {}
    # request_id → session_id：前端断开时按会话批量拒绝待审批（防止 future 永久挂起）
    _pending_review_sessions: Dict[str, str] = {}

# @link:block FnModulesSecuritySystemToolSecurityGateInit_d78379 = Structure
    def __init__(self, lite_model=None):
        self._lite_model = lite_model
        self._model_available = lite_model is not None
        self._audit = SecurityAuditLogger()
        self._active_blackboard = None  # 向后兼容（无 session_id 时兜底）
        self._active_blackboards: Dict[str, Any] = {}  # 按 session_id 隔离的黑板引用，防并发会话互踩
        self._cache_ttl_s: float = 300.0
        self._check_cache: Dict[str, Tuple[Tuple[bool, str], float]] = {}  # 带 TTL 的相同调用批准缓存
        # 会话级授权缓存：
        #   _session_tool_grants: (exec_mode, ws_dir, policy_ver, session_id, tool_name) -> reason
        #   _session_ws_write_grants: (exec_mode, ws_dir, policy_ver, session_id) -> reason
        self._session_tool_grants: Dict[Tuple[str, str, str, str, str], str] = {}
        self._session_ws_write_grants: Dict[Tuple[str, str, str, str], str] = {}
        logger.info(
            f"ToolSecurityGate 初始化 (LLM={'可用' if self._model_available else '不可用'})"
        )

    def clear_session_grants(self, session_id: str) -> int:
        """清理指定会话的审批放行缓存（工具级 + 工作区写入级）。"""
        if not session_id:
            return 0
        removed = 0
        for k in [k for k in self._session_tool_grants if k[3] == session_id]:
            self._session_tool_grants.pop(k, None)
            removed += 1
        for ws_key in [k for k in self._session_ws_write_grants if k[3] == session_id]:
            self._session_ws_write_grants.pop(ws_key, None)
            removed += 1
        return removed

    def _is_eligible_workspace_write_grant(self, tool_name: str, ws_dir: str) -> bool:
        """判断当前工具调用是否可享受「本会话放行工作区写入」授权。"""
        if not ws_dir:
            return False
        if tool_name in _WORKSPACE_WRITE_GRANT_EXCLUDED:
            return False
        if tool_name in _get_high_risk_tools():
            return False
        if tool_name == "mcp_call_tool":
            return False
        try:
            from infra.tool_manager.tool_registry import ToolRegistry
            tinfo = ToolRegistry.get_tool(tool_name) if hasattr(ToolRegistry, "get_tool") else None
            if tinfo is not None and getattr(tinfo, "category", "") in ("execute", "browser", "control"):
                return False
        except (ImportError, RuntimeError, TypeError, AttributeError):
            pass
        return tool_name in _get_mutation_tools()

    def _has_session_grant(
        self,
        *,
        exec_mode: str,
        ws_dir: str,
        policy_ver: str,
        session_id: str,
        tool_name: str,
    ) -> Optional[str]:
        """检查会话级授权缓存（永远不绕过私聊隔离/工作区/记忆/极端危险/黑板封锁）。"""
        if not session_id:
            return None
        tkey = (exec_mode, ws_dir, policy_ver, session_id, tool_name)
        if tkey in self._session_tool_grants:
            return self._session_tool_grants[tkey]
        if self._is_eligible_workspace_write_grant(tool_name, ws_dir):
            wkey = (exec_mode, ws_dir, policy_ver, session_id)
            if wkey in self._session_ws_write_grants:
                return self._session_ws_write_grants[wkey]
        return None

    def _record_session_grant(
        self,
        *,
        scope: str,
        exec_mode: str,
        ws_dir: str,
        policy_ver: str,
        session_id: str,
        tool_name: str,
        reason: str,
    ) -> None:
        if not session_id:
            return
        if scope == "session_tool":
            if len(self._session_tool_grants) >= 1024:
                self._session_tool_grants.clear()
            self._session_tool_grants[(exec_mode, ws_dir, policy_ver, session_id, tool_name)] = (
                f"本会话已放行工具 {tool_name}: {reason}"
            )
        elif scope == "session_workspace_write" and self._is_eligible_workspace_write_grant(tool_name, ws_dir):
            if len(self._session_ws_write_grants) >= 256:
                self._session_ws_write_grants.clear()
            self._session_ws_write_grants[(exec_mode, ws_dir, policy_ver, session_id)] = (
                f"本会话已放行工作区写入 ({ws_dir}): {reason}"
            )

# @link:block FnModulesSecuritySystemToolSecurityGateSetActiveBlackboard_e2f89b = Structure
    def set_active_blackboard(self, blackboard, session_id: str = "") -> None:
        """注入当前活跃的 Blackboard（按 session_id 隔离，避免并发会话互相覆盖安全封锁态）"""
        sid = session_id or getattr(blackboard, "session_id", "") or ""
        if sid:
            if blackboard is None:
                self._active_blackboards.pop(sid, None)
            else:
                self._active_blackboards[sid] = blackboard
        self._active_blackboard = blackboard

# @link:block FnModulesSecuritySystemToolSecurityGateExecutionMode_e882ef = Structure
    @property
    def _execution_mode(self) -> str:
        """获取当前执行模式（陪伴模式强制 plan）"""
        try:
            from config.settings import settings
            return settings.effective_execution_mode
        except ImportError as e:
            logger.warning(f"[安全门控] 执行模式读取失败，回退 edit: {e}", exc_info=True)
            return "edit"

    # @link:block GateCheck
    async def check(
        self,
        tool_name: str,
        tool_params: Dict[str, Any],
        caller_tier: str,
        caller_model_id: str,
        dialog_context: str = "",
        caller_role: str = "",
        session_id: str = "",
    ) -> Tuple[bool, str]:
        """审查工具调用请求（带相同调用缓存）

        session_id: 关联审批请求到所属会话，前端断开时可批量拒绝（reject_session_reviews）。
        """
        from infra.user_state import restriction
        blocked = restriction(tool_name, session_id)
        if blocked:
            return False, blocked

        # ── Risk 私聊存储与只读端点系统级硬隔离（先于缓存与 nocheck，不可绕过）──
        from infra.private_isolation import check_private_data_isolation
        priv_ok, priv_reason = check_private_data_isolation(tool_name, tool_params)
        if not priv_ok:
            _emit_security_event("私聊隔离拦截", tool_name, caller_model_id, False, priv_reason)
            try:
                self._audit.log(
                    event_type="tool_blocked", level="CRITICAL",
                    content=tool_name, result=False,
                    metadata={"caller_model_id": caller_model_id, "reason": priv_reason},
                )
            except (OSError, RuntimeError, ValueError) as _audit_err:
                logger.warning(f"[安全门控] 私聊隔离审计写入失败: {_audit_err}", exc_info=True)
            return False, priv_reason

        # 归档只认有效清单。禁用旧的相同调用及会话放行缓存，避免撤权后复用。
        if tool_name == "archive_report":
            from infra.report_authorization import check_request
            from infra.tool_manager.tool_registry import ToolRegistry
            from infra.tool_manager.tools.dev_tools import archive_report
            if ToolRegistry.get_func(tool_name) is not archive_report:
                return False, "归档工具身份不匹配"
            valid, reason = await asyncio.to_thread(check_request, tool_params, caller_model_id, caller_tier, session_id)
            if not valid:
                return False, reason
            return await self._check_impl(
                tool_name, tool_params, caller_tier, caller_model_id, dialog_context, caller_role, session_id,
            )

        # 相同调用缓存：完全相同的 tool_name + params + 执行模式 + 工作区 跳过重复审批。
        # 关键：key 必须带会话与调用者，否则 A 会话批准过的危险调用会让 B 会话直接命中
        # 缓存跳过审批（跨会话 fail-open）。文件头「缓存仅当前会话有效」靠这里落实。
        from infra.workspace import get_workspace_dir
        ws_dir = get_workspace_dir()
        # 动态安全状态必须参与缓存判定：优先按 session_id 取隔离黑板，防跨会话 fail-open/误封锁
        bb_blocked = False
        active_bb = (
            self._active_blackboards.get(session_id)
            if session_id and session_id in self._active_blackboards
            else self._active_blackboard
        )
        if active_bb is not None:
            has_block = getattr(active_bb, "has_security_block", None)
            if callable(has_block):
                try:
                    bb_blocked = bool(has_block())
                except Exception:
                    bb_blocked = True
        try:
            from modules.security_system.tool_permission_controller import _AI_NARROWED, get_tool_permission_controller
            narrowed_sig = sorted(_AI_NARROWED.get(caller_role or caller_tier, set()) or []) if isinstance(_AI_NARROWED, dict) else []
            policy_ver = str(getattr(get_tool_permission_controller(), "policy_version", "") or "")
        except Exception:
            narrowed_sig = []
            policy_ver = ""
        cache_key = (
            f"{self._execution_mode}|{ws_dir}|{session_id}|{caller_model_id}|{caller_role}|{caller_tier}"
            f"|bb={int(bb_blocked)}|pv={policy_ver}|nr={','.join(narrowed_sig)}"
            f"|{tool_name}|{json.dumps(tool_params, sort_keys=True, ensure_ascii=False)}"
        )
        # ── 会话级授权缓存命中前仍必须先过：私聊隔离 / 工作区边界 / 记忆边界 / 极端危险 / 角色权限 / 黑板封锁 ──
        if session_id and not bb_blocked:
            ws_ok_pre = True
            try:
                from infra.workspace import check_workspace_boundary
                ws_ok_pre, _ = check_workspace_boundary(tool_name, tool_params)
            except Exception:
                ws_ok_pre = False
            if ws_ok_pre and not _check_extreme_danger(tool_name, tool_params):
                grant_reason = self._has_session_grant(
                    exec_mode=self._execution_mode,
                    ws_dir=ws_dir,
                    policy_ver=policy_ver,
                    session_id=session_id,
                    tool_name=tool_name,
                )
                if grant_reason:
                    # 若为记忆工具仍走完整 _check_impl 校验身份边界，不走缓存直通
                    if tool_name not in ("event_query", "deep_recall", "memory_manage"):
                        try:
                            from modules.security_system.tool_permission_controller import get_tool_permission_controller
                            perm_ok, _ = get_tool_permission_controller().check_execution_permission(
                                tool_name, caller_tier, caller_model_id, caller_role, session_id=session_id,
                            )
                        except Exception:
                            perm_ok = False
                        if perm_ok:
                            return True, grant_reason

        cached_entry = self._check_cache.get(cache_key)
        # @link:block Gate_Guard = Guard
        if cached_entry is not None and not bb_blocked:
            cached_res, expires_at = cached_entry
            if time.time() < expires_at:
                return cached_res
            self._check_cache.pop(cache_key, None)

        # @link:block Gate_Think = Think
        result = await self._check_impl(
            tool_name, tool_params, caller_tier, caller_model_id, dialog_context, caller_role, session_id,
        )
        # 等待审批时可能收到撤销插话。
        if result[0] and (blocked := restriction(tool_name, session_id)):
            return False, blocked
        # 仅缓存明确批准的结果（绝不缓存超时/冲突/断连等瞬时拒绝，防永久死锁）；并限制缓存上限与 TTL
        if result[0]:
            if len(self._check_cache) >= 2048:
                self._check_cache.clear()
            self._check_cache[cache_key] = (result, time.time() + self._cache_ttl_s)
        # @link:block Gate_Emit = Emit
        return result

    # @link:block GateChain = Guard · Think · Emit
    async def _check_impl(
        self,
        tool_name: str,
        tool_params: Dict[str, Any],
        caller_tier: str,
        caller_model_id: str,
        dialog_context: str = "",
        caller_role: str = "",
        session_id: str = "",
    ) -> Tuple[bool, str]:
        """审查工具调用请求（实际实现，不带缓存）"""
        # ── Risk 私聊存储与只读端点硬隔离（先于工作区检查与 nocheck，绝不放行）──
        from infra.private_isolation import check_private_data_isolation
        priv_ok, priv_reason = check_private_data_isolation(tool_name, tool_params)
        if not priv_ok:
            _emit_security_event("私聊隔离拦截", tool_name, caller_model_id, False, priv_reason)
            try:
                self._audit.log(
                    event_type="tool_blocked", level="CRITICAL",
                    content=tool_name, result=False,
                    metadata={"caller_model_id": caller_model_id, "reason": priv_reason},
                )
            except (OSError, RuntimeError, ValueError) as _audit_err:
                logger.warning(f"[安全门控] 私聊隔离审计写入失败: {_audit_err}", exc_info=True)
            return False, priv_reason

        # ── 工作区目录围栏（用户指定了工作区文件夹时生效；为空则不限制）──
        from infra.workspace import check_workspace_boundary
        ws_ok, ws_reason = check_workspace_boundary(tool_name, tool_params)
        if not ws_ok:
            _emit_security_event("工作区拦截", tool_name, caller_model_id, False, ws_reason)
            try:
                self._audit.log(
                    event_type="tool_blocked", level="HIGH",
                    content=tool_name, result=False,
                    metadata={"caller_model_id": caller_model_id, "reason": ws_reason},
                )
            except Exception as _swallowed_err:
                logger.warning(f"[安全门控] 工作区拦截审计写入失败: {_swallowed_err}", exc_info=True)
            return False, ws_reason

        # ── 记忆访问身份边界（硬边界，不受 nocheck/yolo 豁免）──
        if tool_name in ("event_query", "deep_recall", "memory_manage"):
            mem_ok, mem_reason = self._check_memory_access(
                tool_name=tool_name,
                tool_params=tool_params,
                caller_tier=caller_tier,
                caller_model_id=caller_model_id,
                caller_role=caller_role,
                session_id=session_id,
            )
            if not mem_ok:
                _emit_security_event("记忆权限拦截", tool_name, caller_model_id, False, mem_reason)
                try:
                    self._audit.log(
                        event_type="tool_blocked", level="HIGH",
                        content=tool_name, result=False,
                        metadata={
                            "caller_model_id": caller_model_id,
                            "caller_tier": caller_tier,
                            "reason": mem_reason,
                        },
                    )
                except (OSError, RuntimeError, ValueError, TypeError) as _audit_err:
                    logger.warning(f"[安全门控] 记忆权限拦截审计写入失败: {_audit_err}", exc_info=True)
                return False, mem_reason

        exec_mode = self._execution_mode

        # ── 绝对危害性硬阻断 — 无论何种模式（含 nocheck）都拦截 ──
        extreme_reason = _check_extreme_danger(tool_name, tool_params)
        if extreme_reason:
            _emit_security_event("极端危险拦截", tool_name, caller_model_id, False, extreme_reason)
            try:
                self._audit.log(
                    event_type="tool_blocked", level="CRITICAL",
                    content=tool_name, result=False,
                    metadata={"caller_model_id": caller_model_id, "reason": extreme_reason},
                )
            except Exception as audit_err:
                logger.error(f"[审计] 写入失败: {audit_err}")
            return False, extreme_reason

        # ── 完全不审查模式（nocheck）：跳过角色/风险分级审查（但私聊隔离/工作区/极端危险仍硬阻断） ──
        if exec_mode == "nocheck":
            try:
                self._audit.log(
                    event_type="tool_approved", level="LOW",
                    content=tool_name, result=True,
                    metadata={"caller_model_id": caller_model_id, "caller_tier": caller_tier,
                              "reason": "nocheck 模式：完全不审查，直接放行", "execution_mode": "nocheck"},
                )
            except Exception as _swallowed_err:
                logger.warning(f"[安全门控] 安全事件上报失败: {_swallowed_err}", exc_info=True)
            return True, "nocheck 模式：完全不审查，直接放行"

        # ── 角色类别权限检查 — 基于 ModelPermissions（large/supervisor/expert 各模型允许的工具类别） ──
        try:
            from modules.security_system.tool_permission_controller import get_tool_permission_controller
            perm_ctrl = get_tool_permission_controller()
            perm_allowed, perm_reason = perm_ctrl.check_execution_permission(
                tool_name, caller_tier, caller_model_id, caller_role,
                session_id=session_id,
            )
            if not perm_allowed:
                _emit_security_event("角色类别拦截", tool_name, caller_model_id, False, perm_reason)
                try:
                    self._audit.log(
                        event_type="tool_blocked", level="HIGH",
                        content=tool_name, result=False,
                        metadata={"caller_model_id": caller_model_id, "reason": perm_reason},
                    )
                except Exception as _swallowed_err:
                    logger.warning(f"[安全门控] 安全决策审计写入失败: {_swallowed_err}", exc_info=True)
                return False, perm_reason
        except Exception as perm_err:
            # fail-closed：角色类别权限检查异常必须拒绝，不能让工具绕过安全拦截。
            # 原为 `except Exception: pass`（静默放行 = 权限系统故障时所有工具绕过校验）。
            logger.error(f"[安全门控] 角色类别权限检查异常，安全拒绝: {perm_err}")
            try:
                _emit_security_event(
                    "权限检查异常", tool_name, caller_model_id, False,
                    f"权限检查异常，安全拒绝: {perm_err}",
                )
            except Exception as _swallowed_err:
                logger.warning(f"[安全门控] 安全事件上报失败: {_swallowed_err}", exc_info=True)
            return False, f"权限检查异常，安全拒绝: {perm_err}"

        # ── 安全最高指示：Blackboard 有安全拦截信号时，拒绝所有写操作 ──
        if tool_name in _get_mutation_tools():
            try:
                # 优先按 session_id 取隔离黑板，防并发会话互相覆盖安全封锁态（fail-open）
                bb = (
                    self._active_blackboards.get(session_id)
                    if session_id and session_id in self._active_blackboards
                    else getattr(self, '_active_blackboard', None)
                )
                if bb and bb.has_security_block():
                    block = bb.get_security_block()
                    reason = (
                        f"安全系统已拦截: {block.get('description', '检测到安全风险')}。"
                        f"请遵循最高指示后再继续。"
                    )
                    _emit_security_event("安全拦截", tool_name, caller_model_id, False, reason)
                    return False, reason
            except Exception as block_err:
                # fail-closed：安全拦截检查异常时拒绝写操作，不能绕过最高安全指示
                logger.error(f"[安全门控] 安全拦截检查异常，拒绝写操作: {block_err}")
                try:
                    self._audit.log(
                        event_type="tool_blocked", level="CRITICAL",
                        content=tool_name, result=False,
                        metadata={"caller_model_id": caller_model_id, "reason": f"安全拦截检查异常: {block_err}"},
                    )
                except Exception as _swallowed_err:
                    logger.warning(f"[安全门控] 安全决策审计写入失败: {_swallowed_err}", exc_info=True)
                return False, f"安全拦截检查异常，安全拒绝: {block_err}"

        # ── plan 模式：所有写操作直接拒绝 ──
        if exec_mode == "plan" and tool_name in _get_mutation_tools():
            reason = f"当前为 plan 模式（只读），禁止执行 {tool_name}"
            _emit_security_event("plan拦截", tool_name, caller_model_id, False, reason)
            try:
                self._audit.log(
                    event_type="tool_blocked", level="MEDIUM",
                    content=tool_name, result=False,
                    metadata={"caller_model_id": caller_model_id, "reason": reason, "execution_mode": "plan"},
                )
            except Exception as audit_err:
                logger.error(f'[审计] 写入失败: {audit_err}')
            return False, reason

        # ── plan 模式：delegate_task 检查 task 参数中的写操作关键词 ──
        if exec_mode == "plan" and tool_name == "delegate_task":
            task = str(tool_params.get("task", "")).lower()
            matched = [kw for kw in DELEGATE_WRITE_KEYWORDS if kw in task]
            if matched:
                reason = (
                    f"plan 模式下禁止委派写操作任务。"
                    f"检测到写操作关键词: {', '.join(matched[:3])}。"
                    f"如需执行写操作，请切换到 edit 或 yolo 模式。"
                )
                _emit_security_event("plan委派拦截", tool_name, caller_model_id, False, reason)
                return False, reason

        effective_risk = _resolve_effective_risk(tool_name, tool_params)

        # ── control 模式：所有非 LOW（含未知未注册工具）需用户确认 ──
        if exec_mode == "control":
            if effective_risk in ("HIGH", "MEDIUM"):
                if tool_name != "archive_report":
                    _emit_security_event("等待用户审批", tool_name, caller_model_id, True, "control 模式，需用户确认")
                allowed, reason = await self._check_user_review(
                    tool_name, tool_params, caller_tier, caller_model_id, session_id
                )
                try:
                    self._audit.log(
                        event_type="tool_approved" if allowed else "tool_blocked",
                        level=effective_risk,
                        content=tool_name,
                        result=allowed,
                        metadata={"caller_model_id": caller_model_id, "caller_tier": caller_tier,
                                 "reason": reason, "execution_mode": "control"},
                    )
                except Exception as _swallowed_err:
                    logger.warning(f"[安全门控] 安全决策审计写入失败: {_swallowed_err}", exc_info=True)
                return allowed, reason
            else:
                # 仅明确注册为 LOW 或已知控制工具直接放行
                try:
                    self._audit.log(
                        event_type="tool_approved", level="LOW",
                        content=tool_name, result=True,
                        metadata={"caller_model_id": caller_model_id, "caller_tier": caller_tier,
                                 "reason": "LOW 风险工具，control 模式直接放行", "execution_mode": "control"},
                    )
                except Exception as _swallowed_err:
                    logger.warning(f"[安全门控] 安全决策审计写入失败: {_swallowed_err}", exc_info=True)
                return True, "LOW 风险工具，control 模式直接放行"

        if effective_risk == "HIGH":
            _emit_security_event("审查中", tool_name, caller_model_id, True, "HIGH 风险，评估中...")
            start = time.time()
            allowed, reason = await self._check_high_risk(
                tool_name, tool_params, caller_tier, caller_model_id, dialog_context, session_id
            )
            duration_ms = int((time.time() - start) * 1000)
            _emit_security_event(
                "审批通过" if allowed else "审批拒绝",
                tool_name, caller_model_id, allowed, reason, duration_ms,
            )
            try:
                self._audit.log(
                    event_type="tool_approved" if allowed else "tool_blocked",
                    level="HIGH",
                    content=tool_name,
                    result=allowed,
                    metadata={"caller_model_id": caller_model_id, "caller_tier": caller_tier, "reason": reason},
                )
            except Exception as e:
                logger.warning(f"审计日志记录失败 (非致命): {e}")
            return allowed, reason
        elif effective_risk == "MEDIUM":
            # MEDIUM 工具：edit/yolo 模式下，写操作工具及未声明 readOnlyHint 的外部 MCP 工具必须审查
            is_unannotated_mcp = _is_unannotated_mcp_tool(tool_name, tool_params)
            needs_review = (
                exec_mode in ("edit", "yolo")
                and (tool_name in _get_mutation_tools() or is_unannotated_mcp)
            )
            if needs_review:
                if self._model_available:
                    llm_ok, llm_reason = await self._check_llm_review(
                        tool_name, tool_params, caller_tier, caller_model_id, dialog_context
                    )
                    if not llm_ok:
                        allowed, reason = False, llm_reason
                    elif exec_mode == "edit":
                        # edit 模式：LLM 通过后再用户确认
                        allowed, reason = await self._check_user_review(
                            tool_name, tool_params, caller_tier, caller_model_id, session_id
                        )
                    else:
                        # yolo 模式：LLM 通过即可
                        allowed, reason = True, llm_reason
                else:
                    # LLM 不可用：edit 降级为用户确认，yolo 保守拒绝（fail-closed）
                    if exec_mode == "edit":
                        allowed, reason = await self._check_user_review(
                            tool_name, tool_params, caller_tier, caller_model_id, session_id
                        )
                    else:
                        allowed, reason = False, (
                            f"yolo 模式下安全专家不可用，拒绝未声明只读的外部 MCP 工具 {tool_name}"
                            if is_unannotated_mcp
                            else "yolo 模式下安全专家不可用，拒绝 MEDIUM 写操作"
                        )
            else:
                allowed, reason = True, "MEDIUM 风险工具，直接放行"
            try:
                self._audit.log(
                    event_type="tool_approved" if allowed else "tool_blocked",
                    level="MEDIUM",
                    content=tool_name,
                    result=allowed,
                    metadata={"caller_model_id": caller_model_id, "caller_tier": caller_tier, "reason": reason},
                )
            except Exception as e:
                logger.warning(f"审计日志记录失败 (非致命): {e}")
            return allowed, reason
        else:
            try:
                self._audit.log(
                    event_type="tool_approved",
                    level="LOW",
                    content=tool_name,
                    result=True,
                    metadata={"caller_model_id": caller_model_id, "caller_tier": caller_tier, "reason": "LOW 风险工具，直接放行"},
                )
            except Exception as e:
                logger.warning(f"审计日志记录失败 (非致命): {e}")
            return True, "LOW 风险工具，直接放行"

    @staticmethod
    def _check_memory_access(
        *,
        tool_name: str,
        tool_params: Dict[str, Any],
        caller_tier: str,
        caller_model_id: str,
        caller_role: str,
        session_id: str,
    ) -> Tuple[bool, str]:
        """校验 event_query / deep_recall / memory_manage 的服务端记忆访问权限。"""
        from infra.memory_scope import (
            MemoryAccessContext,
            build_canonical_owner_id,
            get_memory_access_context,
            normalize_caller_tier,
            resolve_memory_access,
        )

        active_ctx = get_memory_access_context()
        norm_tier = normalize_caller_tier(caller_tier)
        if (
            active_ctx is not None
            and normalize_caller_tier(active_ctx.caller_tier) == norm_tier
            and (not caller_model_id or active_ctx.caller_model_id == caller_model_id)
        ):
            ctx = active_ctx
        else:
            ident = caller_model_id or caller_role
            ctx = MemoryAccessContext(
                caller_tier=norm_tier or caller_tier,
                caller_model_id=caller_model_id,
                caller_role=caller_role,
                caller_owner_id=build_canonical_owner_id(norm_tier, ident),
                session_id=session_id,
                scope="pet" if norm_tier == "pet" else "global",
            )
        action = "write" if tool_name == "memory_manage" else "read"
        req_owner = str((tool_params or {}).get("owner_id") or "")
        req_scope = str((tool_params or {}).get("scope") or "") if tool_name == "memory_manage" else ""
        decision = resolve_memory_access(
            action,
            requested_owner_id=req_owner,
            requested_scope=req_scope,
            ctx=ctx,
        )
        return decision.allowed, decision.reason

# @link:block FnModulesSecuritySystemToolSecurityGateCheckHighRisk_800cb3 = Structure
    async def _check_high_risk(
        self,
        tool_name: str,
        tool_params: Dict[str, Any],
        caller_tier: str,
        caller_model_id: str,
        dialog_context: str,
        session_id: str = "",
    ) -> Tuple[bool, str]:
        """HIGH 风险工具 — 根据执行模式选择审批方式"""
        exec_mode = self._execution_mode

        # yolo 模式：只走 LLM 审核，跳过用户确认
        if exec_mode == "yolo":
            if self._model_available:
                return await self._check_llm_review(
                    tool_name, tool_params, caller_tier, caller_model_id, dialog_context
                )
            else:
                return False, "yolo 模式下安全专家不可用，拒绝 HIGH 风险操作"

        # edit 模式：先 LLM 审批，通过后再用户确认（AND 逻辑）
        if exec_mode == "edit":
            if self._model_available:
                llm_ok, llm_reason = await self._check_llm_review(
                    tool_name, tool_params, caller_tier, caller_model_id, dialog_context
                )
                if not llm_ok:
                    return False, llm_reason  # LLM 拒绝直接拦截，不进用户审批
            # LLM 通过（或不可用）后，必须用户确认
            return await self._check_user_review(
                tool_name, tool_params, caller_tier, caller_model_id, session_id
            )

        # 兜底（非 yolo/edit/plan）：LLM 可用则 LLM 审批，不可用拒绝
        if self._model_available:
            return await self._check_llm_review(
                tool_name, tool_params, caller_tier, caller_model_id, dialog_context
            )
        logger.warning("[安全门控] LLM 不可用，拒绝 HIGH 风险操作")
        return False, "安全专家不可用，拒绝 HIGH 风险操作"

# @link:block FnModulesSecuritySystemToolSecurityGateCheckUserReview_6fa1a2 = Structure
    async def _check_user_review(
        self,
        tool_name: str,
        tool_params: Dict[str, Any],
        caller_tier: str,
        caller_model_id: str,
        session_id: str = "",
    ) -> Tuple[bool, str]:
        """用户审查模式 — 推送到 CLI，等待用户审批

        防重叠：同一会话同一工具已有待审批时 fail-closed 拒绝本次调用（绝不放行）；
        不同会话各自独立审批，互不阻塞。
        session_id: 记录审批归属会话，前端断开时由 reject_session_reviews 批量拒绝。
        """
        if tool_name == "archive_report":
            from infra.report_authorization import check_request
            return await asyncio.to_thread(check_request, tool_params, caller_model_id, caller_tier, session_id)

        # 防重叠：仅同一会话的重复请求才提示等待；不同会话必须各自独立审批。
        # 绝不能在别人有待审批时直接放行——旧实现 return True 等于让 B 会话
        # 借 A 会话的待审批越权执行（fail-open）。这里一律 fail-closed。
        for rid, fut in list(self._pending_reviews.items()):
            if fut.done() or not rid.startswith(f"review_{tool_name}_"):
                continue
            owner_session = self._pending_review_sessions.get(rid, "")
            if owner_session and session_id and owner_session != session_id:
                continue  # 别的会话的审批与本次无关，继续创建自己的审批
            logger.warning(
                f"[安全门控] {tool_name} 已有待审批 (id={rid})，本次请求 fail-closed 拒绝"
            )
            return False, "同一工具正在等待用户审批，请等待处理完成后再试"

        request_id = uuid.uuid4().hex[:12]
        request_id = f"review_{tool_name}_{request_id}"
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._pending_reviews[request_id] = future
        if session_id:
            self._pending_review_sessions[request_id] = session_id

        from utils.suspension import Suspension
        suspended = False
        try:
            params_summary = ", ".join(f"{k}={repr(v)[:100]}" for k, v in tool_params.items())
            if len(params_summary) > 300:
                params_summary = params_summary[:300] + "..."

            from infra.workspace import get_workspace_dir
            cur_ws = get_workspace_dir()
            can_ws_write = self._is_eligible_workspace_write_grant(tool_name, cur_ws)
            _emit_security_event(
                "等待用户审批",
                tool_name, caller_model_id, True,
                f"调用者: {caller_model_id} ({caller_tier})\n参数: {params_summary}",
                request_id=request_id,
                extra_fields={
                    "session_id": session_id or "",
                    "can_grant_workspace_write": can_ws_write,
                    "workspace_dir": cur_ws if can_ws_write else "",
                },
            )

            logger.info(f"[安全门控] {tool_name} 等待用户审批 (id={request_id})")

            # 挂起全局计时器：审批等待期间所有思考/轮次超时暂停
            Suspension.suspend()
            suspended = True
            # 等待用户显式审批；带超时兜底：事件丢失 / 无会话 HTTP 审批 / 用户不答时，
            # 超时自动拒绝并释放 Suspension，避免 Future 永久 pending + 全局计时冻结。
            # 历史问题：曾为 timeout=None 且 USER_REVIEW_TIMEOUT 定义后从未使用（已修）。
            result = await asyncio.wait_for(future, timeout=self.REVIEW_TIMEOUT)
            approved = result.get("approved", False) is True
            reason = result.get("reason", "用户决定")
            scope = str(result.get("scope") or "once").strip()
            if scope not in _ALLOWED_APPROVAL_SCOPES:
                scope = "once"
            if approved:
                if session_id and scope in ("session_tool", "session_workspace_write"):
                    try:
                        from modules.security_system.tool_permission_controller import get_tool_permission_controller
                        pv = str(getattr(get_tool_permission_controller(), "policy_version", "") or "")
                    except Exception:
                        pv = ""
                    self._record_session_grant(
                        scope=scope,
                        exec_mode=self._execution_mode,
                        ws_dir=cur_ws,
                        policy_ver=pv,
                        session_id=session_id,
                        tool_name=tool_name,
                        reason=str(reason),
                    )
                logger.info(f"[安全门控] {tool_name} 用户批准 (scope={scope}): {reason}")
                # 避免"用户批准: 用户批准"重复（前端 reason 可能已带前缀）
                msg = reason if str(reason).startswith("用户批准") else f"用户批准: {reason}"
                return True, msg
            else:
                logger.warning(f"[安全门控] {tool_name} 用户拒绝: {reason}")
                msg = reason if str(reason).startswith("用户拒绝") else f"用户拒绝: {reason}"
                return False, msg
        except asyncio.TimeoutError:
            logger.warning(f"[安全门控] {tool_name} 用户审查超时，自动拒绝")
            return False, "用户审查超时，自动拒绝"
        finally:
            if suspended:
                Suspension.resume()
            self._pending_reviews.pop(request_id, None)
            self._pending_review_sessions.pop(request_id, None)

# @link:block FnModulesSecuritySystemToolSecurityGateCheckLlmReview_0ed40a = Structure
    async def _check_llm_review(
        self,
        tool_name: str,
        tool_params: Dict[str, Any],
        caller_tier: str,
        caller_model_id: str,
        dialog_context: str,
    ) -> Tuple[bool, str]:
        """LLM 审批模式 — 安全专家 LLM 评估"""
        if not self._model_available:
            logger.warning("[安全门控] 安全专家不可用，降级拒绝")
            return False, "安全专家不可用，降级拒绝"

        try:
            prompt = self._build_review_prompt(
                tool_name, tool_params, caller_tier, caller_model_id, dialog_context
            )
            result = await self._lite_model.generate(
                prompt,
                max_tokens=2048,
                temperature=0.1,
                # 安全审查是独立单次调用，不能用小模型默认的 code_writer 人设（会诱导
                # 模型按代码专家身份作答）；用专用安全审查 system prompt。
                system_prompt=(
                    "你是工具调用安全审查专家，只做风险评估。\n"
                    "规则：\n"
                    "1. 不执行任何工具，不回复用户，不发起对话。\n"
                    "2. 只评估用户消息中给出的工具调用请求。\n"
                    "3. 严格按用户消息中要求的 JSON 格式输出判断结果。\n"
                    "4. 只输出要求的内容，不要多余文字。"
                ),
            )
            return self._parse_review_result(result, tool_name)
        except Exception as e:
            logger.error(f"[安全门控] 安全专家异常，降级拒绝: {e}")
            return False, "安全专家异常，降级拒绝"

# @link:block FnModulesSecuritySystemToolSecurityGateResolveReview_9ec697 = Structure
    @classmethod
    def resolve_review(
        cls,
        request_id: str,
        approved: bool,
        reason: str = "",
        session_id: str = "",
        scope: str = "once",
    ) -> bool:
        """CLI 调用此方法来解决用户审查请求。

        ``session_id`` 非空时校验审批归属：A 会话不能批准/拒绝 B 会话的待审批
        （request_id 泄露也不至于越权）。归属未知（HTTP 无会话审批）时允许处理。
        ``scope`` 支持 ``once`` / ``session_tool`` / ``session_workspace_write``（仅在批准时生效）。
        返回是否真正处理了一个待审批。
        """
        owner = cls._pending_review_sessions.get(request_id, "")
        if session_id and owner and owner != session_id:
            logger.warning(
                f"[安全门控] 会话 {session_id[:8]} 试图处理不属于它的审批 {request_id}，已忽略"
            )
            return False
        norm_scope = str(scope or "once").strip()
        if norm_scope not in _ALLOWED_APPROVAL_SCOPES:
            norm_scope = "once"
        future = cls._pending_reviews.get(request_id)
        if future and not future.done():
            future.set_result({
                "approved": approved,
                "reason": reason or ("用户批准" if approved else "用户拒绝"),
                "scope": norm_scope if approved else "once",
            })
            return True
        return False

# @link:block FnModulesSecuritySystemToolSecurityGateRejectSessionReviews_99981a = Structure
    @classmethod
    def reject_session_reviews(cls, session_id: str, reason: str = "前端连接已断开，审批已自动拒绝") -> int:
        """前端断开时批量拒绝该会话所有待审批（工具审批 + 模式切换审批）。

        解决：用户关闭/刷新前端后，_check_user_review 的 future 永远无人 resolve，
        asyncio.wait_for(future, timeout=None) 永久挂起，且 Suspension 全局计时器被
        suspend 后永远不 resume → 整个系统计时冻结。断开即拒绝让思考流程继续。
        """
        if not session_id:
            return 0
        rejected = 0
        for rid, sid in list(cls._pending_review_sessions.items()):
            if sid != session_id:
                continue
            future = cls._pending_reviews.get(rid)
            if future and not future.done():
                future.set_result({"approved": False, "reason": reason})
                rejected += 1
        if rejected:
            logger.warning(
                f"[安全门控] 会话 {session_id[:8]} 断开，自动拒绝 {rejected} 个待审批"
            )
        return rejected

# @link:block FnModulesSecuritySystemToolSecurityGateBuildReviewPrompt_0ab8f4 = Structure
    @staticmethod
    def _build_review_prompt(
        tool_name: str,
        tool_params: Dict[str, Any],
        caller_tier: str,
        caller_model_id: str,
        dialog_context: str,
    ) -> str:
        """构建安全专家审批提示词"""
        params_str = ", ".join(f"{k}={repr(v)}" for k, v in tool_params.items())
        params_display = params_str if len(params_str) < 500 else params_str[:500] + "..."

        context_section = ""
        if dialog_context:
            context_section = f"\n模型最近的对话上下文：\n{dialog_context[:2000]}"

        return (
            "你是一个安全审查专家。你需要评估以下工具调用请求的风险。\n\n"
            f"调用者: {caller_model_id} (层级: {caller_tier})\n"
            f"工具: {tool_name}\n"
            f"参数: {params_display}\n"
            f"{context_section}\n\n"
            "评估标准：\n"
            "- 这个操作是否与当前对话上下文中的任务相关？\n"
            "- 操作的目标是否合理（如修改的文件是否是项目文件）？\n"
            "- 是否有越权或滥用风险？\n"
            "- 命令/代码是否包含危险模式？\n\n"
            "严格返回JSON格式（不要额外文字）：\n"
            '{"approved": true/false, "reason": "简短的中文原因", '
            '"guidance": "如果拒绝，告诉调用者应该怎么调整（用什么工具、改什么参数）"}'
        )

# @link:block FnModulesSecuritySystemToolSecurityGateParseReviewResult_132781 = Structure
    @staticmethod
    def _parse_review_result(result: str, tool_name: str) -> Tuple[bool, str]:
        """解析安全专家审批结果"""
        import json
        import re

        text = result.strip()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            match = re.search(r'\{[\s\S]*?\}', text, re.DOTALL)
            if match:
                try:
                    parsed = json.loads(match.group(0))
                except json.JSONDecodeError:
                    logger.warning(f"[安全门控] 无法解析 LLM 输出: {text[:200]}")
                    return False, f"安全专家无法解析审批结果，{tool_name} 被拒绝"
            else:
                logger.warning(f"[安全门控] 无法解析 LLM 输出: {text[:200]}")
                return False, f"安全专家无法解析审批结果，{tool_name} 被拒绝"

        if not isinstance(parsed, dict):
            logger.warning(f"[安全门控] LLM 审批输出非 JSON 对象: {text[:200]}")
            return False, f"安全专家审批输出格式异常，{tool_name} 被拒绝"

        # 严格校验布尔 True，防止字符串 "false" 按 truthy 放行（fail-closed）
        approved = parsed.get("approved", False) is True
        reason = parsed.get("reason", "无原因")
        guidance = parsed.get("guidance", "")

        if approved:
            logger.info(f"[安全门控] {tool_name} 审批通过: {reason}")
            return True, reason
        else:
            msg = f"安全专家拒绝 {tool_name}: {reason}"
            if guidance:
                msg += f"\n建议: {guidance}"
            logger.warning(f"[安全门控] {msg}")
            return False, msg


# 全局单例
_tool_security_gate: Optional[ToolSecurityGate] = None


# @link:block FnModulesSecuritySystemToolSecurityGateGetToolSecurityGate_44c6ba = Structure
def get_tool_security_gate() -> ToolSecurityGate:
    """获取工具安全门控单例"""
    global _tool_security_gate
    if _tool_security_gate is None:
        lite_model = None
        try:
            from infra.model.small_model_client import SmallModelClient
            from config.settings import settings
            lite_model = SmallModelClient(
                api_key=settings.SMALL_MODEL_API_KEY or settings.LARGE_MODEL_API_KEY,
                api_url=settings.SMALL_MODEL_API_URL or settings.LARGE_MODEL_API_URL,
            )
        except Exception as e:
            logger.debug(f"获取模型失败，安全门控将无 LLM 审批: {e}")
        _tool_security_gate = ToolSecurityGate(lite_model=lite_model)
    return _tool_security_gate


async def close_tool_security_gate() -> None:
    """关闭工具安全门控持有的单例 LLM 客户端（防止退出时 aiohttp 会话泄漏）。"""
    global _tool_security_gate
    gate = _tool_security_gate
    if gate is None:
        return
    model = getattr(gate, "_lite_model", None)
    closer = getattr(model, "close", None)
    if callable(closer):
        try:
            res = closer()
            if hasattr(res, "__await__"):
                await res
        except Exception as e:
            logger.debug(f"关闭安全门控 LLM 客户端失败: {e}")
