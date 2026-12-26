"""单次模型思考循环的委托抽象。

ContinuousThinker 负责决定模型是否要委托，但具体的系统动作（probe_start / runner 激活）
由这个 port 封装，这样 thinker 就不需要直接依赖 probe 工具。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Protocol

from utils.logger import get_logger

logger = get_logger(__name__)

# 委托任务正文不再硬切 500 字：全量透传，下级按需从黑板拉上下文。
# 消息总线只做上限保护，避免超大 payload；截断时保留头尾并注记。
DELEGATE_TASK_SOFT_CAP = 8000


# @link:block FnModulesThinkingCoreDelegationPortBuildDelegationPayload_96e412 = Structure
def build_delegation_payload(task: str, cap: int = DELEGATE_TASK_SOFT_CAP) -> str:
    """构建透传给下级的任务正文：默认全量，超限才结构化截断。"""
    text = str(task or "")
    if len(text) <= cap:
        return text
    head = text[: cap - 1000]
    tail = text[-1000:]
    return (
        f"{head}\n\n...[任务正文超长已截断中间部分，共{len(text)}字符，"
        f"下级可通过 read_context / query_delegation 从黑板拉取完整上下文]...\n\n{tail}"
    )


# 委托未显式指定超时时的兜底（delegate_task 工具已要求必填 wait_seconds）
DEFAULT_DELEGATE_THINK_TIMEOUT = 300


# @link:block FnModulesThinkingCoreDelegationPortResolveWorkdir_c3eb80 = Structure
def resolve_workdir(explicit: str = "", runner_workdir: str = "") -> str:
    """解析委托工作区，优先级：显式参数 > 当前 runner 工作区 > 全局 WORKSPACE_DIR > 空。

    空字符串表示不限制工作区（工具按进程 cwd 解析相对路径）。
    """
    wd = (explicit or "").strip()
    if wd:
        return wd
    wd = (runner_workdir or "").strip()
    if wd:
        return wd
    try:
        from config.settings import settings as _cfg
        return (_cfg.effective_workspace_dir or "").strip()
    except (ImportError, TypeError, ValueError, KeyError, AttributeError):
        return ""


@dataclass
class DelegationRequest:
    """一次思考调用中发出的模型内部委托请求。"""

    role: str
    task: str
    session_id: str = ""
    caller_model_id: str = ""
    caller_tier: str = "large"
    return_to_model_id: str = ""
    return_to_session_id: str = ""
    task_id: str = ""
    wait_seconds: Optional[int] = None
    # 工作区：下级执行命令/读写文件的默认目录（绝对路径）。空=继承当前上下文。
    workdir: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    # 仅在服务端传递一次性预扣凭证，不写入模型可见消息。
    budget_reservation: str = field(default="", repr=False)
    dispatch_id: str = field(default="", repr=False)


@dataclass
class DelegationResult:
    """分发委托请求的结果。"""

    success: bool
    probe_id: str = ""
    error: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


class DelegationPort(Protocol):
    """ContinuousThinker 用于分发委托的抽象端口。"""

# @link:block FnModulesThinkingCoreDelegationPortDelegate_7e4828 = Structure
    async def delegate(self, request: DelegationRequest) -> DelegationResult:
        ...


# @link:block Delegate_Emit = Guard · Emit
class ProbeDelegationAdapter:
    """基于 MessageBus 的委托适配器 — 通过探针消息激活目标模型"""

# @link:block FnModulesThinkingCoreDelegationPortDelegate_1aa859 = Structure
    async def delegate(self, request: DelegationRequest) -> DelegationResult:
        try:
            from modules.thinking.communication.message_bus import Message, MessageType, get_message_bus
            from modules.thinking.communication.addressing import runner_manager_channel
            from modules.thinking.probes.probe_permission import get_probe_permission_manager
            from modules.thinking.identity import get_identities
            import uuid

            identity = _resolve_role(request.role)
            if identity is None:
                return DelegationResult(
                    success=False,
                    error=f"未知委托角色: {request.role}",
                )

            target_tier, identity_key = identity

            # 编排页启停检查：已关闭的主管/专家拒绝委托（与能力表过滤一致，
            # 避免"提示词看不到、委托却接受"的脱节）
            try:
                from config.settings import settings as _active_cfg
                if not _active_cfg.get_agent_active(identity_key):
                    return DelegationResult(
                        success=False,
                        error=f"委托角色已禁用: {identity_key}（编排页激活开关）",
                    )
            except Exception as e:
                logger.debug(f"[delegation_port] 编排页启停检查失败，按启用继续: {e}")

            ppm = get_probe_permission_manager()
            error = ppm.validate_probe_start(request.caller_tier, target_tier, identity_key)
            if error:
                return DelegationResult(success=False, error=error)

            if identity_key not in get_identities():
                return DelegationResult(
                    success=False,
                    error=f"未知的身份模板: {identity_key}",
                )

            probe_id = request.dispatch_id or f"probe_{target_tier}_{identity_key}_{uuid.uuid4().hex}"
            task_id = request.task_id or f"task_{uuid.uuid4().hex}"

            # 委托链传播：父委托 / 根任务 / 断点续跑源委托 / 连续角色实例标识
            parent_delegation_id = (request.metadata or {}).get("parent_delegation_id", "") or ""
            origin_task_id = (request.metadata or {}).get("origin_task_id", "") or task_id
            resume_from_delegation_id = (request.metadata or {}).get("resume_from_delegation_id", "") or ""
            instance_id = str((request.metadata or {}).get("instance_id", "") or "").strip()
            display_name = str((request.metadata or {}).get("display_name", "") or "").strip()

            # 委托必须指定下级思考超时（delegate_task 工具 required）。缺省时兜底并告警。
            think_timeout = request.wait_seconds
            if not think_timeout:
                think_timeout = DEFAULT_DELEGATE_THINK_TIMEOUT
                import logging as _logging
                _logging.getLogger("delegation_port").warning(
                    f"委托未指定 wait_seconds，使用兜底超时 {think_timeout}s"
                )

            from modules.thinking.core.delegation_budget import get_session_budget

            budget = get_session_budget(request.session_id)
            if resume_from_delegation_id:
                origin_task_id = budget.root_for_delegation(resume_from_delegation_id) or origin_task_id
            if request.budget_reservation and not (request.metadata or {}).get("origin_task_id") and not request.task_id:
                origin_task_id = f"session:{request.session_id}"
            bus = get_message_bus()
            msg = Message(
                msg_id=f"dispatch:{probe_id}",
                msg_type=MessageType.SYSTEM,
                sender=request.caller_model_id or "delegation_adapter",
                recipient=runner_manager_channel(request.session_id),
                content={
                    "action": "probe_started",
                    "probe_id": probe_id,
                    "target_tier": target_tier,
                    "identity_key": identity_key,
                    "instance_id": instance_id,
                    "project_id": str((request.metadata or {}).get("project_id") or "default"),
                    "display_name": display_name,
                    "task_description": build_delegation_payload(request.task),
                    "task_full_length": len(str(request.task or "")),
                    "return_to_model_id": request.return_to_model_id or request.caller_model_id,
                    "return_to_session_id": request.return_to_session_id or request.session_id,
                    "task_id": task_id,
                    "caller_tier": request.caller_tier,
                    "caller_model_id": request.caller_model_id,
                    "priority": 5,
                    "ttl_seconds": 1800,
                    "think_timeout": int(think_timeout),
                    "parent_delegation_id": parent_delegation_id,
                    "origin_task_id": origin_task_id,
                    "resume_from_delegation_id": resume_from_delegation_id,
                    "workdir": (request.workdir or "").strip(),
                },
            )
            token = request.budget_reservation
            rework = bool(resume_from_delegation_id)
            if not token:
                token, reason = budget.reserve(origin_task_id, is_rework_or_resume=rework)
                if not token:
                    return DelegationResult(success=False, error=f"【预算已耗尽】{reason}")
            if not budget.bind_probe(token, origin_task_id, probe_id, rework=rework,
                                     resume_same=bool(request.dispatch_id)):
                return DelegationResult(success=False, error="委托预算凭证无效或已使用")
            try:
                await bus.send(msg)
            except Exception:
                # 订阅者有可能在入队成功后出错。已入队的任务仍会被领取，不能退款。
                if not callable(getattr(type(bus), "delivery_status", None)):
                    raise
                state = bus.delivery_status(msg.msg_id)
                if not state:
                    budget.cancel_unsent(token, probe_id)
                    raise
                if (not isinstance(state, dict) or state.get("msg_id") != msg.msg_id
                        or state.get("status") not in ("ready", "inflight", "acked")):
                    raise

            return DelegationResult(
                success=True,
                probe_id=probe_id,
                metadata={"probe_id": probe_id, "task_id": task_id, "target_tier": target_tier},
            )
        except Exception as e:
            return DelegationResult(success=False, error=str(e))


# @link:block FnModulesThinkingCoreDelegationPortCreateDelegationPort_d29f7c = Structure
def create_delegation_port() -> DelegationPort:
    """创建默认委托端口的工厂函数。"""
    return ProbeDelegationAdapter()


# ── 角色名解析：身份文件即唯一来源 ──
# 兼容旧中文别名（历史数据），仅作兜底；新增角色无需改代码，
# 只要在 roles.yaml / data/identities / 编排页自定义 Agent 里定义即可。
_LEGACY_ROLE_ALIASES: Dict[str, str] = {
    "code supervisor": "code_supervisor",
    "代码主管": "code_supervisor",
    "query supervisor": "query_supervisor",
    "查询主管": "query_supervisor",
    "创意主管": "creative_supervisor",
    "代码审查专家": "code_reviewer",
    "代码实现专家": "code_writer",
    "test_writer": "tester",
    "测试专家": "tester",
    "data_analyzer": "code_writer",
    "分析专家": "code_writer",
    "客户": "customer",
    "前端设计专家": "ui_designer",
    "创意写作专家": "code_writer",
    "情绪分析师": "code_writer",
    "记忆管理员": "code_writer",
    "总指挥": "orchestrator",
}

# 兼容旧引用：保留同名变量，内容由身份文件动态生成
ROLE_TO_IDENTITY: Dict[str, tuple[str, str]] = {}


# @link:block FnModulesThinkingCoreDelegationPortRebuildLegacyMap_8ee76f = Structure
def _rebuild_legacy_map() -> None:
    """从身份文件重建兼容映射（进程内缓存失效后重建）。"""
    try:
        from modules.thinking.identity import get_identities
        identities = get_identities()
        rebuilt: Dict[str, tuple[str, str]] = {}
        for key, ident in identities.items():
            tier = (ident.get("tier") if isinstance(ident, dict) else None) or "expert"
            rebuilt[key] = (tier, key)
            name = (ident.get("name") if isinstance(ident, dict) else "") or ""
            if name and name not in rebuilt:
                rebuilt[name] = (tier, key)
        for alias, target in _LEGACY_ROLE_ALIASES.items():
            if target in identities:
                ident = identities[target]
                tier = (ident.get("tier") if isinstance(ident, dict) else None) or "expert"
                rebuilt.setdefault(alias, (tier, target))
        ROLE_TO_IDENTITY.clear()
        ROLE_TO_IDENTITY.update(rebuilt)
    except Exception as e:
        logger.warning(f"[delegation_port] 重建角色兼容映射失败: {e}")


# @link:block FnModulesThinkingCoreDelegationPortNormalizeRoleKey_ca9ba5 = Structure
def _normalize_role_key(text: str) -> str:
    """归一化角色 key：去首尾空格，转小写，空格/连字符统一为下划线，压缩重复下划线。

    中文不受影响（无大小写/下划线概念）。归一化后仍对不上才报错，
    不做子串模糊匹配。
    """
    import re
    t = str(text or "").strip().lower()
    t = re.sub(r"[\s\-]+", "_", t)
    t = re.sub(r"_+", "_", t)
    return t


# @link:block FnModulesThinkingCoreDelegationPortResolveRole_2da04f = Structure
def _resolve_role(role_name: str) -> Optional[tuple[str, str]]:
    raw = str(role_name or "").strip()
    if not raw:
        return None
    norm = _normalize_role_key(raw)
    # 1. 身份文件精确命中（含编排页自定义 agent）：唯一真源
    try:
        from modules.thinking.identity import get_identities
        identities = get_identities()
        if raw in identities:
            ident = identities[raw]
            tier = ident.get("tier") or "expert"
            _rebuild_legacy_map()
            return tier, raw
        # 归一化后命中（Code Supervisor / code-supervisor / CODE_SUPERVISOR 同一）
        norm_index = {_normalize_role_key(k): k for k in identities}
        if norm in norm_index:
            key = norm_index[norm]
            tier = identities[key].get("tier") or "expert"
            _rebuild_legacy_map()
            return tier, key
        # name / role 字段命中（“代码主管”这类中文名，同样归一化比对）
        for key, ident in identities.items():
            if _normalize_role_key(ident.get("name") or "") == norm and norm:
                tier = ident.get("tier") or "expert"
                _rebuild_legacy_map()
                return tier, key
            if _normalize_role_key(ident.get("role") or "") == norm and norm:
                tier = ident.get("tier") or "expert"
                _rebuild_legacy_map()
                return tier, key
        # 旧别名兜底（归一化比对）
        norm_aliases = {_normalize_role_key(k): v for k, v in _LEGACY_ROLE_ALIASES.items()}
        if norm in norm_aliases:
            target = norm_aliases[norm]
            if target in identities:
                tier = identities[target].get("tier") or "expert"
                _rebuild_legacy_map()
                return tier, target
        # 无模糊兜底：子串匹配（如 code 同时命中主管/审查/实现）顺序依赖、
        #  typo 会被静默派错地方，宁可直接失败让上层报可用列表。
    except Exception as e:
        logger.warning(f"[delegation_port] 角色解析失败 role={raw!r}: {e}")
    return None
