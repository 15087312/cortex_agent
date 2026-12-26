"""服务端记忆访问作用域与调用者身份上下文（基础设施层，零 modules 导入）。

安全不变式（Fail-Closed）：
1. 所有记忆读写工具（event_query / deep_recall / memory_manage）必须从本模块读取
   由服务端构造的 MemoryAccessContext，绝不信任模型参数里的身份声明。
2. 缺失上下文或未知层级一律拒绝（fail-closed）。
3. 所有层级默认严格仅限访问自身记忆（owner_id 留空 != 全局检索）：
   - large（含 commander/orchestrator）：显式传 owner_id='*' 允许全局，或传指定目标；
   - supervisor：仅允许自身，或显式指定自己创建的下级实例（经安全策略端口校验）；
   - expert：严格仅限自身；
   - pet：强制隔离在当前活跃人设独立库（scope='pet'）。
4. 写操作（memory_manage）对所有层级强制锁定为调用者自身，禁止伪造他人 owner_id 或跨界切 scope。
"""
from __future__ import annotations

import contextvars
import re
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, Iterator, Optional, Tuple

from infra import ports

PORT_MEMORY_ACCESS_POLICY = "security.memory_access_policy"

_TIER_ALIASES: Dict[str, str] = {
    "large": "large",
    "commander": "large",
    "orchestrator": "large",
    "supervisor": "supervisor",
    "expert": "expert",
    "pet": "pet",
}

# 禁止用于绕过显式 "*" 校验的模糊全局别名或危险字符
_AMBIGUOUS_GLOBAL_WORDS = frozenset({"all", "global", "any", "none", "null", "shared_all"})
_UNSAFE_OWNER_CHARS_RE = re.compile(r"[\s,;%`\"'\\/\x00-\x1f]")


def normalize_caller_tier(raw_tier: str) -> str:
    """将调用者层级归一化为 large / supervisor / expert / pet；未知值返回空串。"""
    key = str(raw_tier or "").strip().lower()
    return _TIER_ALIASES.get(key, "")


def validate_requested_owner_id(raw_owner: str) -> Tuple[bool, str, str]:
    """校验模型传入的 requested_owner_id 语法合法性。

    Returns:
        (valid, normalized_owner, error_reason)
    """
    owner = str(raw_owner or "").strip()
    if not owner:
        return True, "", ""
    if owner == "*":
        return True, "*", ""
    if "*" in owner:
        return False, "", f"非法 owner_id 通配符表达式: {owner!r}（仅允许精确 '*'）"
    if _UNSAFE_OWNER_CHARS_RE.search(owner):
        return False, "", f"非法 owner_id 字符: {owner!r}"
    if owner.lower() in _AMBIGUOUS_GLOBAL_WORDS:
        return False, "", f"禁止使用模糊全局词作为 owner_id: {owner!r}（总指挥全局检索请显式传 '*'）"
    return True, owner, ""


def build_canonical_owner_id(tier: str, identifier: str) -> str:
    """构建规范 owner_id（格式 `{tier}::{id}` 或 `pet:{pid}`）。

    若 identifier 携带了与 tier 不匹配的 `other_tier::` 前缀，返回空串（拒绝静默改写）。
    """
    norm_tier = normalize_caller_tier(tier)
    ident = str(identifier or "").strip()
    if not norm_tier or not ident:
        return ""
    if norm_tier == "pet":
        if ident.startswith("pet:"):
            return ident if len(ident) > 4 else ""
        if "::" in ident:
            return ""
        return f"pet:{ident}"
    if "::" in ident:
        prefix, _, rest = ident.partition("::")
        if normalize_caller_tier(prefix) != norm_tier or not rest.strip():
            return ""
        return f"{norm_tier}::{rest.strip()}"
    return f"{norm_tier}::{ident}"


@dataclass(frozen=True)
class MemoryAccessContext:
    """不可变服务端调用者上下文（仅由受信任服务端边界构造并注入 ContextVar）。"""

    caller_tier: str
    caller_model_id: str
    caller_role: str = ""
    caller_owner_id: str = ""
    caller_instance_id: str = ""
    session_id: str = ""
    source: str = ""
    scope: str = "global"
    identity_name: str = ""
    owner_aliases: Tuple[str, ...] = ()
    model_name: str = ""
    task_id: str = ""
    workspace: str = ""
    project_id: str = "default"
    source_message_id: str = ""


@dataclass(frozen=True)
class MemoryAccessDecision:
    """记忆访问权限裁决结果。"""

    allowed: bool
    reason: str
    scope: str = "global"
    allow_global: bool = False
    allowed_owner_ids: Tuple[str, ...] = ()
    write_owner_id: str = ""
    target_owner_id: str = ""


_CURRENT_MEMORY_ACCESS_CTX: contextvars.ContextVar[Optional[MemoryAccessContext]] = (
    contextvars.ContextVar("cortex_memory_access_ctx", default=None)
)


def get_memory_access_context() -> Optional[MemoryAccessContext]:
    """获取当前协程/线程绑定的服务端记忆访问上下文。"""
    return _CURRENT_MEMORY_ACCESS_CTX.get()


def set_memory_access_context(
    ctx: Optional[MemoryAccessContext],
) -> contextvars.Token[Optional[MemoryAccessContext]]:
    """绑定服务端记忆访问上下文。"""
    return _CURRENT_MEMORY_ACCESS_CTX.set(ctx)


def reset_memory_access_context(
    token: contextvars.Token[Optional[MemoryAccessContext]],
) -> None:
    """恢复先前的记忆访问上下文。"""
    _CURRENT_MEMORY_ACCESS_CTX.reset(token)


@contextmanager
def memory_access_context(
    ctx: Optional[MemoryAccessContext],
) -> Iterator[Optional[MemoryAccessContext]]:
    """作用域内绑定服务端记忆访问上下文，退出时无条件复位。"""
    token = _CURRENT_MEMORY_ACCESS_CTX.set(ctx)
    try:
        yield ctx
    finally:
        _CURRENT_MEMORY_ACCESS_CTX.reset(token)


def build_context_from_tool_request(request: Any) -> Optional[MemoryAccessContext]:
    """从可信 ToolCallRequest 构造 MemoryAccessContext（绝不读取 request.params）。"""
    if request is None:
        return None
    meta = getattr(request, "metadata", None)
    raw_ctx = meta.get("_caller_context") if isinstance(meta, dict) else None

    if isinstance(raw_ctx, MemoryAccessContext):
        return raw_ctx

    ctx_dict: Dict[str, Any] = dict(raw_ctx) if isinstance(raw_ctx, dict) else {}
    raw_tier = str(
        ctx_dict.get("caller_tier") or getattr(request, "caller_role", "") or ""
    ).strip()
    tier = normalize_caller_tier(raw_tier)
    if not tier:
        return None

    caller_model_id = str(
        ctx_dict.get("caller_model_id") or getattr(request, "caller_model_id", "") or ""
    ).strip()
    caller_role = str(ctx_dict.get("caller_role") or "").strip()
    caller_instance_id = str(ctx_dict.get("caller_instance_id") or "").strip()
    session_id = str(ctx_dict.get("session_id") or "").strip()
    source = str(ctx_dict.get("source") or getattr(request, "source", "") or "").strip()
    scope = str(ctx_dict.get("scope") or ("pet" if tier == "pet" else "global")).strip().lower()
    if scope not in ("global", "pet"):
        scope = "pet" if tier == "pet" else "global"
    identity_name = str(ctx_dict.get("identity_name") or "").strip()
    model_name = str(ctx_dict.get("model_name") or "").strip()
    task_id = str(ctx_dict.get("task_id") or "").strip()

    explicit_owner = str(ctx_dict.get("caller_owner_id") or "").strip()
    if explicit_owner:
        canonical_owner = build_canonical_owner_id(tier, explicit_owner)
    else:
        ident = caller_instance_id or caller_model_id or caller_role
        canonical_owner = build_canonical_owner_id(tier, ident)

    raw_aliases = ctx_dict.get("owner_aliases") or ()
    aliases = tuple(
        str(a).strip() for a in raw_aliases if isinstance(a, str) and a.strip()
    )

    return MemoryAccessContext(
        caller_tier=tier,
        caller_model_id=caller_model_id,
        caller_role=caller_role,
        caller_owner_id=canonical_owner,
        caller_instance_id=caller_instance_id,
        session_id=session_id,
        source=source,
        scope=scope,
        identity_name=identity_name,
        owner_aliases=aliases,
        model_name=model_name,
        task_id=task_id,
        workspace=str(ctx_dict.get("workspace") or "").strip(),
        source_message_id=str(ctx_dict.get("source_message_id") or "").strip(),
        project_id=str(ctx_dict.get("project_id") or "default").strip(),
    )


def _dedup_tuple(items: Tuple[str, ...]) -> Tuple[str, ...]:
    seen: Dict[str, None] = {}
    for item in items:
        s = str(item or "").strip()
        if s and s not in seen:
            seen[s] = None
    return tuple(seen.keys())


def _resolve_pet_owner(ctx: MemoryAccessContext) -> str:
    if ctx.caller_owner_id and ctx.caller_owner_id.startswith("pet:"):
        return ctx.caller_owner_id
    from infra.tool_manager.service_registry import get_capability

    pet_factory = get_capability("pet_store")
    if pet_factory is not None:
        try:
            pid = int(pet_factory().get_active_persona_id())
            return f"pet:{pid}"
        except (AttributeError, TypeError, ValueError, RuntimeError):
            return ""
    return ""


def _fallback_authorize(
    action: str,
    *,
    requested_owner_id: str,
    requested_scope: str,
    ctx: MemoryAccessContext,
) -> MemoryAccessDecision:
    """内置 fail-closed 最小裁决器（业务策略端口未注册时的安全兜底）。"""
    if action not in ("read", "write"):
        return MemoryAccessDecision(allowed=False, reason=f"非法记忆操作类型: {action}")

    tier = normalize_caller_tier(ctx.caller_tier)
    if not tier:
        return MemoryAccessDecision(allowed=False, reason="未知调用者层级（fail-closed）")

    req_scope = str(requested_scope or "").strip().lower()
    valid, req_owner, err = validate_requested_owner_id(requested_owner_id)
    if not valid:
        return MemoryAccessDecision(allowed=False, reason=err)

    if tier == "pet" or ctx.scope == "pet":
        if req_scope and req_scope != "pet":
            return MemoryAccessDecision(
                allowed=False, reason="桌宠调用禁止访问或写入主对话全局记忆库"
            )
        pet_owner = _resolve_pet_owner(ctx)
        if not pet_owner:
            return MemoryAccessDecision(
                allowed=False, reason="无法确定当前桌宠活跃人设身份（fail-closed）"
            )
        if req_owner and req_owner != pet_owner:
            return MemoryAccessDecision(
                allowed=False, reason=f"桌宠仅限访问当前活跃人设记忆（{pet_owner}）"
            )
        return MemoryAccessDecision(
            allowed=True,
            reason="pet_isolated",
            scope="pet",
            allow_global=False,
            allowed_owner_ids=(pet_owner,),
            write_owner_id=pet_owner,
            target_owner_id=pet_owner,
        )

    if req_scope and req_scope != "global":
        return MemoryAccessDecision(
            allowed=False, reason=f"主对话角色禁止跨界访问 scope={req_scope!r}"
        )

    ident = ctx.caller_owner_id or ctx.caller_instance_id or ctx.caller_model_id or ctx.caller_role
    canonical_self = build_canonical_owner_id(tier, ident)
    if not canonical_self:
        return MemoryAccessDecision(
            allowed=False, reason="缺少可识别的调用者标识（fail-closed）"
        )

    self_aliases = _dedup_tuple(
        (canonical_self,)
        + tuple(a for a in ctx.owner_aliases if a != "shared")
        + ((ctx.identity_name,) if ctx.identity_name and ctx.identity_name != "shared" else ())
    )
    if ctx.caller_instance_id:
        raw_id = canonical_self.partition("::")[2]
        self_aliases = _dedup_tuple((canonical_self, raw_id if raw_id != "shared" else ""))

    if action == "write":
        if req_owner == "*":
            return MemoryAccessDecision(allowed=False, reason="写入记忆禁止使用通配符 owner_id")
        if req_owner:
            req_canon = build_canonical_owner_id(tier, req_owner)
            if req_owner not in self_aliases and req_canon != canonical_self:
                return MemoryAccessDecision(
                    allowed=False,
                    reason=f"越权写入拒绝：调用者 {canonical_self} 不可冒充 {req_owner} 写入记忆",
                )
        return MemoryAccessDecision(
            allowed=True,
            reason="self_write",
            scope="global",
            allow_global=False,
            allowed_owner_ids=self_aliases,
            write_owner_id=canonical_self,
            target_owner_id=canonical_self,
        )

    # read
    if not req_owner:
        return MemoryAccessDecision(
            allowed=True,
            reason="self_default_read",
            scope="global",
            allow_global=False,
            allowed_owner_ids=self_aliases,
            target_owner_id=canonical_self,
        )

    if req_owner == "*":
        if tier == "large":
            return MemoryAccessDecision(
                allowed=True,
                reason="large_explicit_global_read",
                scope="global",
                allow_global=True,
                allowed_owner_ids=(),
                target_owner_id="*",
            )
        return MemoryAccessDecision(
            allowed=False, reason=f"{tier} 层级禁止全局检索记忆（owner_id='*'）"
        )

    req_canon_self = build_canonical_owner_id(tier, req_owner)
    if req_owner in self_aliases or req_canon_self == canonical_self:
        return MemoryAccessDecision(
            allowed=True,
            reason="self_explicit_read",
            scope="global",
            allow_global=False,
            allowed_owner_ids=self_aliases,
            target_owner_id=canonical_self,
        )

    if tier == "large":
        return MemoryAccessDecision(
            allowed=True,
            reason="large_explicit_target_read",
            scope="global",
            allow_global=False,
            allowed_owner_ids=(req_owner,),
            target_owner_id=req_owner,
        )

    # supervisor 在无业务策略端口（无实例仓库）时 fail-closed；expert 恒拒绝跨身份
    return MemoryAccessDecision(
        allowed=False,
        reason=f"{tier} 层级无权跨身份检索记忆（目标: {req_owner}）",
    )


def resolve_memory_access(
    action: str,
    *,
    requested_owner_id: str = "",
    requested_scope: str = "",
    ctx: Optional[MemoryAccessContext] = None,
) -> MemoryAccessDecision:
    """统一服务端记忆访问裁决入口（优先走已注册业务策略端口，否则走 fail-closed 兜底）。"""
    effective_ctx = ctx if ctx is not None else get_memory_access_context()
    if effective_ctx is None:
        return MemoryAccessDecision(
            allowed=False,
            reason="缺少服务端调用者身份上下文，拒绝访问记忆（fail-closed）",
        )
    policy = ports.resolve(PORT_MEMORY_ACCESS_POLICY)
    if policy is not None and hasattr(policy, "authorize"):
        return policy.authorize(
            action=action,
            requested_owner_id=requested_owner_id,
            requested_scope=requested_scope,
            ctx=effective_ctx,
        )
    return _fallback_authorize(
        action,
        requested_owner_id=requested_owner_id,
        requested_scope=requested_scope,
        ctx=effective_ctx,
    )


__all__ = [
    "PORT_MEMORY_ACCESS_POLICY",
    "MemoryAccessContext",
    "MemoryAccessDecision",
    "normalize_caller_tier",
    "validate_requested_owner_id",
    "build_canonical_owner_id",
    "get_memory_access_context",
    "set_memory_access_context",
    "reset_memory_access_context",
    "memory_access_context",
    "build_context_from_tool_request",
    "resolve_memory_access",
]
