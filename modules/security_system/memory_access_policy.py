"""服务端记忆访问权限策略实现（依赖倒置：仅经 infra.ports 查询身份与实例归属）。

权限矩阵（Fail-Closed）：
- 所有层级（含 large）在 owner_id 留空时默认严格仅限自身；
- large（含 commander/orchestrator）：显式传 '*' 允许全局，显式传目标 owner_id 允许跨身份读；
- supervisor：显式传自己创建的下级专家实例 ID / owner_id 时允许读（树状归属校验）；其余跨身份与 '*' 均拒绝；
- expert：严格仅限自身，禁止 '*' 与任何他人 owner_id；
- pet：强制限定当前活跃人设独立库（scope='pet'）；
- 写操作（memory_manage）：所有层级严格锁定自身 owner_id 与自身合法 scope。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from infra import ports
from infra.memory_scope import (
    PORT_MEMORY_ACCESS_POLICY,
    MemoryAccessContext,
    MemoryAccessDecision,
    build_canonical_owner_id,
    normalize_caller_tier,
    validate_requested_owner_id,
)
from utils.logger import setup_logger

logger = setup_logger("memory_access_policy")

PORT_AGENT_INSTANCES = "database.agent_instances"
_PORT_IDENTITIES = "security.identities"


def _dedup(items: List[str]) -> Tuple[str, ...]:
    seen: Dict[str, None] = {}
    for raw in items:
        s = str(raw or "").strip()
        if s and s not in seen:
            seen[s] = None
    return tuple(seen.keys())


def _get_identities_map() -> Dict[str, dict]:
    provider = ports.resolve(_PORT_IDENTITIES)
    if provider is None or not hasattr(provider, "get_identities"):
        return {}
    try:
        data = provider.get_identities()
        return data if isinstance(data, dict) else {}
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        logger.debug("[MemoryAccessPolicy] 读取身份表失败: %s", exc)
        return {}


def _resolve_self_aliases(ctx: MemoryAccessContext, tier: str, canonical_self: str) -> Tuple[str, ...]:
    """仅展开当前调用者自身的历史别名（兼容旧库 identity_name / model_id，绝不含 'shared'）。"""
    if ctx.caller_instance_id:
        # 同一模型、展示名和角色模板可供多个隔离的持续实例使用。
        # 只兼容这个实例旧数据中的裸 ID，不能把共享模板扩展成检索范围。
        raw_id = canonical_self.partition("::")[2]
        return _dedup([canonical_self, raw_id if raw_id != "shared" else ""])
    aliases: List[str] = [canonical_self]
    for a in ctx.owner_aliases:
        if a and a != "shared":
            aliases.append(a)
    if ctx.identity_name and ctx.identity_name != "shared":
        aliases.append(ctx.identity_name)

    # 兼容旧库中无 tier:: 前缀的 model_id（如 conscience.py 的 "large_primary"）
    raw_id = canonical_self.partition("::")[2] if "::" in canonical_self else ""
    if raw_id and raw_id != "shared":
        aliases.append(raw_id)
    if ctx.caller_model_id and ctx.caller_model_id != "shared":
        aliases.append(ctx.caller_model_id)
        canon_mid = build_canonical_owner_id(tier, ctx.caller_model_id)
        if canon_mid:
            aliases.append(canon_mid)

    # 通过身份模板补充该角色自身的展示名（例如 large_primary -> "总指挥"）
    identities = _get_identities_map()
    for tpl_key, tpl in identities.items():
        if not isinstance(tpl, dict):
            continue
        tpl_tier = normalize_caller_tier(str(tpl.get("tier") or ""))
        if tpl_tier != tier:
            continue
        tpl_mid = str(tpl.get("model_id") or "").strip()
        tpl_role = str(tpl.get("role") or tpl_key).strip()
        if (
            (raw_id and tpl_mid and raw_id == tpl_mid)
            or (ctx.caller_model_id and tpl_mid and ctx.caller_model_id == tpl_mid)
            or (ctx.caller_role and ctx.caller_role in (tpl_key, tpl_role))
        ):
            tpl_name = str(tpl.get("name") or "").strip()
            if tpl_name and tpl_name != "shared":
                aliases.append(tpl_name)
            if tpl_mid and tpl_mid != "shared":
                aliases.append(tpl_mid)
                canon_tpl = build_canonical_owner_id(tier, tpl_mid)
                if canon_tpl:
                    aliases.append(canon_tpl)

    return _dedup(aliases)


def _resolve_target_aliases_for_large(req_owner: str) -> Tuple[str, ...]:
    """总指挥显式指定目标 owner_id 时，展开该目标的精确别名（含实例记录与身份模板）。"""
    aliases: List[str] = [req_owner]
    if req_owner == "shared":
        return ("shared",)

    inst_port = ports.resolve(PORT_AGENT_INSTANCES)
    if inst_port is not None and hasattr(inst_port, "find_instance_by_owner_or_id"):
        try:
            inst = inst_port.find_instance_by_owner_or_id(req_owner)
            if isinstance(inst, dict):
                for field in ("owner_id", "instance_id", "display_name"):
                    val = str(inst.get(field) or "").strip()
                    if val and val != "shared":
                        aliases.append(val)
        except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
            logger.debug("[MemoryAccessPolicy] 查询目标实例别名失败: %s", exc)

    raw_tier, sep, raw_suffix = req_owner.partition("::")
    identities = _get_identities_map()
    for tpl_key, tpl in identities.items():
        if not isinstance(tpl, dict):
            continue
        tpl_tier = normalize_caller_tier(str(tpl.get("tier") or ""))
        tpl_mid = str(tpl.get("model_id") or "").strip()
        tpl_role = str(tpl.get("role") or tpl_key).strip()
        tpl_name = str(tpl.get("name") or "").strip()
        tpl_canon = build_canonical_owner_id(tpl_tier, tpl_mid) if tpl_tier and tpl_mid else ""
        matched = (
            req_owner in (tpl_canon, tpl_mid, tpl_key, tpl_role, tpl_name)
            or (sep and normalize_caller_tier(raw_tier) == tpl_tier and raw_suffix in (tpl_mid, tpl_role, tpl_key))
        )
        if matched:
            for val in (tpl_canon, tpl_mid, tpl_name):
                if val and val != "shared":
                    aliases.append(val)

    return _dedup(aliases)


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


class MemoryAccessPolicy:
    """服务端记忆访问裁决器（单入口统一逻辑，由 ToolSecurityGate 与工具层共用）。"""

    def authorize(
        self,
        *,
        action: str,
        requested_owner_id: str = "",
        requested_scope: str = "",
        ctx: MemoryAccessContext,
    ) -> MemoryAccessDecision:
        if action not in ("read", "write"):
            return MemoryAccessDecision(allowed=False, reason=f"非法记忆操作类型: {action}")

        tier = normalize_caller_tier(ctx.caller_tier)
        if not tier:
            return MemoryAccessDecision(allowed=False, reason="未知调用者层级（fail-closed）")

        req_scope = str(requested_scope or "").strip().lower()
        valid, req_owner, err = validate_requested_owner_id(requested_owner_id)
        if not valid:
            return MemoryAccessDecision(allowed=False, reason=err)

        # ── 桌宠隔离 ──
        if tier == "pet" or ctx.scope == "pet":
            if req_scope and req_scope != "pet":
                return MemoryAccessDecision(
                    allowed=False, reason="桌宠禁止访问或写入主对话全局记忆库"
                )
            pet_owner = _resolve_pet_owner(ctx)
            if not pet_owner:
                return MemoryAccessDecision(
                    allowed=False, reason="无法确认当前桌宠活跃人设身份（fail-closed）"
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

        # ── 主对话层级禁止越界访问桌宠私有库 ──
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
        self_aliases = _resolve_self_aliases(ctx, tier, canonical_self)

        # ── 写操作（memory_manage）：所有层级严格锁定自身 ──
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

        # ── 读操作（event_query / deep_recall）──
        # 1. 留空默认严格仅限自身（含 large 总指挥）
        if not req_owner:
            return MemoryAccessDecision(
                allowed=True,
                reason="self_default_read",
                scope="global",
                allow_global=False,
                allowed_owner_ids=self_aliases,
                target_owner_id=canonical_self,
            )

        # 2. 显式 '*'：仅 large 允许全局检索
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

        # 3. 显式请求自身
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

        # 4. 跨身份显式查询
        if tier == "large":
            target_owners = _resolve_target_aliases_for_large(req_owner)
            return MemoryAccessDecision(
                allowed=True,
                reason="large_explicit_target_read",
                scope="global",
                allow_global=False,
                allowed_owner_ids=target_owners,
                target_owner_id=target_owners[0] if target_owners else req_owner,
            )

        if tier == "supervisor":
            return self._authorize_supervisor_subordinate(req_owner, ctx)

        # expert 严格仅限自身
        return MemoryAccessDecision(
            allowed=False,
            reason=f"专家 {ctx.caller_model_id or canonical_self} 仅限检索自身记忆，拒绝访问 {req_owner}",
        )

    @staticmethod
    def _authorize_supervisor_subordinate(
        req_owner: str,
        ctx: MemoryAccessContext,
    ) -> MemoryAccessDecision:
        """主管显式查下级记忆：严格经 database.agent_instances 端口校验树状归属（fail-closed）。"""
        inst_port = ports.resolve(PORT_AGENT_INSTANCES)
        if inst_port is None or not hasattr(inst_port, "find_owned_subordinate"):
            return MemoryAccessDecision(
                allowed=False,
                reason=f"实例归属服务未就绪，主管跨身份查询 {req_owner} 被安全拒绝（fail-closed）",
            )
        try:
            inst: Optional[Dict[str, Any]] = inst_port.find_owned_subordinate(
                target_owner_or_id=req_owner,
                caller_model_id=ctx.caller_model_id,
                caller_role=ctx.caller_role,
                session_id=ctx.session_id,
            )
        except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
            logger.warning("[MemoryAccessPolicy] 主管下级归属查询失败，fail-closed 拒绝: %s", exc)
            return MemoryAccessDecision(
                allowed=False,
                reason=f"下级归属校验异常，拒绝访问 {req_owner}",
            )

        if not inst:
            return MemoryAccessDecision(
                allowed=False,
                reason=f"主管 {ctx.caller_model_id or ctx.caller_role} 仅可检索自身或自己创建的下级专家记忆，拒绝访问 {req_owner}",
            )

        # 主管不可借此访问非 expert 层级（防同级主管/总指挥越权）
        if normalize_caller_tier(str(inst.get("tier") or "")) != "expert":
            return MemoryAccessDecision(
                allowed=False,
                reason=f"主管仅可检索下级专家记忆，拒绝访问同级或上级目标 {req_owner}",
            )

        sub_aliases = _dedup([
            str(inst.get("owner_id") or ""),
            str(inst.get("instance_id") or ""),
        ])
        if not sub_aliases:
            return MemoryAccessDecision(allowed=False, reason=f"下级实例 {req_owner} 缺少有效 owner_id")

        return MemoryAccessDecision(
            allowed=True,
            reason="supervisor_owned_subordinate_read",
            scope="global",
            allow_global=False,
            allowed_owner_ids=sub_aliases,
            target_owner_id=sub_aliases[0],
        )


_policy_instance = MemoryAccessPolicy()


def get_memory_access_policy() -> MemoryAccessPolicy:
    return _policy_instance


def register_memory_access_policy() -> None:
    ports.register(PORT_MEMORY_ACCESS_POLICY, _policy_instance)


register_memory_access_policy()

__all__ = [
    "PORT_AGENT_INSTANCES",
    "MemoryAccessPolicy",
    "get_memory_access_policy",
    "register_memory_access_policy",
]
