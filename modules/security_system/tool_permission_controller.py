"""
工具权限控制器 — 统一管理工具可见性和执行权限

设计意图：
  之前工具权限分散在 3 个独立系统：
  - identity.py: 白名单（可见性）
  - tool_security_gate.py: 执行门控（风险+模式）
  - tool_manager.py: 角色匹配（category 权限）
  三者独立判断、互不知情，导致可见/可执行不一致。

  ToolPermissionController 是工具权限的唯一出口，
  所有权限策略集中管理，不再分散 if-else。

用法：
  ctrl = get_tool_permission_controller()

  # 可见性：模型能看到哪些工具
  visible = ctrl.get_visible_tools(tier="large", mode="edit")

  # 可执行性：由 tool_security_gate.py 统一处理（参数级危险检测 + 风险等级审批）
  # 不再在此类中重复实现
"""
from typing import List, Any, Dict, Tuple
from utils.logger import setup_logger
import threading

logger = setup_logger("tool_permission_controller")

# AI 自限范围（按会话隔离）：key=模型编号::会话::任务；缺席=未收窄。
# 由任务执行器写入，此处只做交集执行门控。任务结束必须清除，防止串台。
_AI_NARROWED: Dict[str, set] = {}
_AI_NARROWED_LOCK = threading.Lock()


# 专家层高风险工具的角色级白名单例外：默认专家看不到 HIGH/CRITICAL 工具，
# 但下列角色因职责需要（执行命令/跑测试验证）显式放行对应工具。
_EXPERT_HIGH_RISK_ALLOWED: Dict[str, frozenset] = {
    "code_writer": frozenset({"exec_command"}),
    "implementer": frozenset({"exec_command"}),
    "test_writer": frozenset({"exec_command"}),
    "tester": frozenset({"exec_command"}),
    "code_reviewer": frozenset({"exec_command"}),
    "reviewer": frozenset({"exec_command"}),
}


# @link:block FnModulesSecuritySystemToolPermissionControllerNarrowScopeKey_5add3d = Structure
def _narrow_scope_key(model_id: str, session_id: str = "", task_id: str = "") -> str:
    # §130 制作经验：隔离键必须用完整 session_id。真实会话名前缀高度相似
    # （deltest_1795...），截断到 8 位仍会碰撞 → 跨会话自限互相覆盖（fail-open）。
    return f"{model_id}::{session_id or ''}::{task_id or ''}"


# @link:block FnModulesSecuritySystemToolPermissionControllerSessionScopeKey_0c6198 = Structure
def _session_scope_key(model_id: str, session_id: str) -> str:
    """执行门控用的会话级 key（门控拿不到 task_id，故按会话维度存一份）。"""
    return f"{model_id}::{session_id or ''}::"


# @link:block FnModulesSecuritySystemToolPermissionControllerSetAiNarrowedTools_dda4fe = Structure
def set_ai_narrowed_tools(model_id: str, tools: set | None,
                          session_id: str = "", task_id: str = "") -> None:
    """登记/清除某任务的自限范围（None=恢复默认）。

    绝不能再写「模型级单值」：同一 model_id 在不同会话（expert_001 等每会话新建）
    会被后写覆盖先写，任一会话 clear 还会弹掉别人的自限 → 执行门控 fail-open。
    """
    if not model_id:
        return
    with _AI_NARROWED_LOCK:
        scoped = _narrow_scope_key(model_id, session_id, task_id)
        if tools is None:
            _AI_NARROWED.pop(scoped, None)
            if session_id:
                _AI_NARROWED.pop(_session_scope_key(model_id, session_id), None)
            else:
                _AI_NARROWED.pop(model_id, None)
        else:
            _AI_NARROWED[scoped] = set(tools)
            if session_id:
                # 按会话写，互不覆盖；显示仍读带 task_id 的精确 key
                _AI_NARROWED[_session_scope_key(model_id, session_id)] = set(tools)
            else:
                # 真的没有会话上下文时才落模型级 key（兼容旧调用方）
                _AI_NARROWED[model_id] = set(tools)


# @link:block FnModulesSecuritySystemToolPermissionControllerGetAiNarrowedTools_acfdbb = Structure
def get_ai_narrowed_tools(model_id: str, session_id: str = "",
                          task_id: str = "") -> set | None:
    with _AI_NARROWED_LOCK:
        scoped = _AI_NARROWED.get(_narrow_scope_key(model_id, session_id, task_id))
        if scoped is not None:
            return set(scoped)
        if session_id:
            sess = _AI_NARROWED.get(_session_scope_key(model_id, session_id))
            return set(sess) if sess is not None else None
        # 兼容旧写入：纯模型编号 key（过渡期，仅无会话调用方使用）
        legacy = _AI_NARROWED.get(model_id)
        return set(legacy) if legacy is not None else None


# @link:block FnModulesSecuritySystemToolPermissionControllerClearAiNarrowedTools_14c3 = Structure
def clear_ai_narrowed_tools(model_id: str, session_id: str = "",
                            task_id: str = "") -> None:
    """任务结束时清除自限（会话隔离，防止串台）。"""
    if not model_id:
        return
    with _AI_NARROWED_LOCK:
        _AI_NARROWED.pop(_narrow_scope_key(model_id, session_id, task_id), None)
        if not session_id:
            _AI_NARROWED.pop(model_id, None)
            return
        # 同模型同会话的其他任务残留（含会话级 key）一并清除；
        # 绝不弹模型级 key——那可能属于别的会话。
        prefix = _session_scope_key(model_id, session_id)
        for k in [k for k in _AI_NARROWED if k.startswith(prefix)]:
            _AI_NARROWED.pop(k, None)


class _FallbackPermissions:
    """权限类型取不到时的兜底（空权限 = 拒绝全部类别）。

    仅在「权限查询已抛异常」且「identity 模块未加载、连 ModelPermissions 类型
    都拿不到」的双重故障下使用。语义与 ModelPermissions(allowed_tool_categories=[])
    一致：fail-closed。之所以不直接 import ModelPermissions，是为了不让
    security_system → thinking 的模块边重新出现。
    """

    __slots__ = ("allowed_tool_categories",)

# @link:block FnModulesSecuritySystemToolPermissionControllerInit_1333bb = Structure
    def __init__(self, allowed_tool_categories=None):
        self.allowed_tool_categories = list(allowed_tool_categories or [])

# @link:block FnModulesSecuritySystemToolPermissionControllerCanUseToolCategory_8a638c = Structure
    def can_use_tool_category(self, category: str) -> bool:
        return category in self.allowed_tool_categories

# @link:block FnModulesSecuritySystemToolPermissionControllerRepr_a4284c = Structure
    def __repr__(self) -> str:
        return f"_FallbackPermissions(allowed_tool_categories={self.allowed_tool_categories!r})"


class _NullModelFactory:
    """模型工厂缺席时的空实现（thinking 未加载）。

    与「工厂存在但查不到实例」保持同一语义：get/list_by_tier 都返回空，
    于是权限查询自然走到 template_key / tier 默认表回退，而不是抛异常被
    外层误判为查询失败。
    """

# @link:block FnModulesSecuritySystemToolPermissionControllerGet_ebc1e5 = Structure
    @staticmethod
    def get(_model_id):
        return None

# @link:block FnModulesSecuritySystemToolPermissionControllerListByTier_8867ab = Structure
    @staticmethod
    def list_by_tier(_tier):
        return []

# @link:block FnModulesSecuritySystemToolPermissionControllerListAll_591a00 = Structure
    @staticmethod
    def list_all():
        return []


class ToolPermissionController:
    """工具权限控制器 — 单例"""

# @link:block FnModulesSecuritySystemToolPermissionControllerInit_3ca867 = Structure
    def __init__(self):
        self._lock = threading.Lock()
        logger.info("ToolPermissionController 初始化")

    # ── 可见性 ──────────────────────────────────────────────────────────

    # @link:block PermVisible = Retrieve · Guard
    def get_visible_tools(self, tier: str, mode: str, role: str = "",
                          skill_tool_rules: Any = None) -> List[str]:
        """返回模型可见的工具列表

        权限决定策略：
        1. 从 identity.py 获取基础白名单
        2. 展开 tag: 前缀
        3. 按 tier 风险过滤（专家不能看 HIGH 工具）
        4. 技能工具规则（激活的 Skill ToolRules 重排/排除）
        5. 过滤"不可用"工具（未注册 / 被禁用）——防止模型误调用必然失败的工具
        """
        from infra.tool_manager.tool_registry import ToolRegistry

        # 1. 从 identity.py 获取基础白名单
        whitelist = self._get_base_whitelist(tier, role)

        # 2. 展开 tag:
        expanded = self._expand_tags(whitelist)

        # 3. 按 tier 风险过滤（专家不能看 HIGH 工具）
        tier_filtered = self._apply_tier_filter(expanded, tier, ToolRegistry, role)

        # 4. 技能工具规则（重排/排除 — 当技能激活时作为主要过滤源）
        if skill_tool_rules:
            tier_filtered = self._apply_skill_rules(tier_filtered, skill_tool_rules, ToolRegistry)

        # 5. 过滤"不可用"工具：未注册（白名单写了但实际不存在）或被禁用（管理端运行时开关）——
        #    这类工具模型即使调用也必然失败，直接不显示，避免误调用
        return [t for t in tier_filtered if ToolRegistry.is_tool_available(t)]

# @link:block FnModulesSecuritySystemToolPermissionControllerGetBaseWhitelist_798f5f = Structure
    def _get_base_whitelist(self, tier: str, role: str = "") -> List[str]:
        """获取基础白名单

        优先级：持久化角色工具覆盖（personas.yaml role_tools）> YAML identity > DEFAULT_TOOL_WHITELISTS
        """
        from infra.tool_policy import DEFAULT_TOOL_WHITELISTS

        # 0. 持久化角色工具权限覆盖（编排页可改）：whitelist 非空则整体替换，blacklist 剔除
        try:
            from config.settings import settings
            rt = settings.get_role_tools(role)
            if rt:
                wl = rt.get("whitelist")
                if wl and isinstance(wl, list) and len(wl) > 0:
                    if "*" in wl:
                        # "*" 全部：展开为实际工具名，保证黑名单可剔除
                        from infra.tool_manager.tool_registry import ToolRegistry
                        base = [
                            n for n, info in ToolRegistry._tools.items()
                            if info.source != "security"
                        ]
                    else:
                        base = list(wl)
                else:
                    base = self._identity_whitelist(tier, role, DEFAULT_TOOL_WHITELISTS)
                bl = rt.get("blacklist") or []
                if bl and isinstance(bl, list):
                    # 先展开 "*" 与 "tag:..." 再剔除黑名单，否则后续 _expand_tags 会把黑名单工具加回
                    base = self._expand_tags(base)
                    bl_set = set(bl)
                    base = [t for t in base if t not in bl_set]
                return base
        except Exception as e:
            # 配置被忽略且回退白名单可能更宽松，必须告警（§133 权限回退）
            logger.warning(f"[权限] 角色工具覆盖读取失败，回退默认白名单（配置被忽略）: {e}", exc_info=True)

        return self._identity_whitelist(tier, role, DEFAULT_TOOL_WHITELISTS)

# @link:block FnModulesSecuritySystemToolPermissionControllerIdentityWhitelist_f1764b = Structure
    @staticmethod
    def _identity_whitelist(tier: str, role: str, default_whitelists) -> List[str]:
        """从 YAML identity 获取白名单，回退 DEFAULT_TOOL_WHITELISTS"""
        from infra.security_gate import get_identities

        try:
            all_ids = get_identities()
            if role:
                for key, idata in all_ids.items():
                    wt = idata.get("tool_whitelist")
                    if wt and isinstance(wt, list) and len(wt) > 0:
                        if (
                            idata.get("tier") == tier
                            and (key == role or idata.get("role") == role or key.endswith(f"_{role}"))
                        ):
                            return list(wt)
            else:
                for key, idata in all_ids.items():
                    wt = idata.get("tool_whitelist")
                    if wt and isinstance(wt, list) and len(wt) > 0:
                        if idata.get("tier") == tier:
                            return list(wt)
        except Exception as e:
            logger.warning(f"[权限] 身份白名单读取失败，回退默认白名单: {e}", exc_info=True)

        if tier == "large":
            return list(default_whitelists.get("large", []))
        elif tier == "supervisor":
            return list(default_whitelists.get("supervisor", []))
        expert_key = f"expert_{role}" if role else ""
        if expert_key in default_whitelists:
            return list(default_whitelists[expert_key])
        if role in default_whitelists:
            return list(default_whitelists[role])
        return []

# @link:block FnModulesSecuritySystemToolPermissionControllerExpandTags_ca5969 = Structure
    def _expand_tags(self, whitelist: List[str]) -> List[str]:
        """展开 tag: 前缀与 * 通配符（保持顺序并去重）"""
        from infra.tool_manager.tool_registry import ToolRegistry

        result: list = []
        seen: set = set()
        for item in whitelist:
            if item == "*":
                for name, info in ToolRegistry._tools.items():
                    if info.source != "security" and name not in seen:
                        seen.add(name)
                        result.append(name)
            elif item.startswith("tag:"):
                tag = item[4:]
                for name in ToolRegistry.get_tools_by_tag(tag):
                    if name not in seen:
                        seen.add(name)
                        result.append(name)
            else:
                if item not in seen:
                    seen.add(item)
                    result.append(item)
        return result

# @link:block FnModulesSecuritySystemToolPermissionControllerApplyTierFilter_c34138 = Structure
    def _apply_tier_filter(self, tools: List[str], tier: str,
                           registry, role: str = "") -> List[str]:
        """按 tier 过滤（专家默认不能看 HIGH 风险工具；白名单角色例外）

        role 命中 _EXPERT_HIGH_RISK_ALLOWED 时，该角色被显式放行对应的高风险工具
        （如 code_writer/tester 需要 exec_command 执行命令验证）。
        """
        if tier != "expert":
            return tools
        allowed_high = _EXPERT_HIGH_RISK_ALLOWED.get(role, frozenset())
        result: List[str] = []
        for t in tools:
            info = registry.get_tool(t)
            if not info:
                continue
            if info.risk_level not in ("HIGH", "CRITICAL") or t in allowed_high:
                result.append(t)
        return result

# @link:block FnModulesSecuritySystemToolPermissionControllerApplySkillRules_86dd54 = Structure
    def _apply_skill_rules(self, tools: List[str], rules, registry) -> List[str]:
        """应用技能工具规则（重排 + 排除 + 限制模式）"""
        # 兼容 dict 与 dataclass：Skill.tool_rules 当前是 raw dict
        if isinstance(rules, dict):
            rules = type("_SkillRules", (), {
                "restrict_to": bool(rules.get("restrict_to")),
                "allow_tools": rules.get("allow_tools") or [],
                "block_tools": rules.get("block_tools") or [],
                "block_tags": rules.get("block_tags") or [],
                "block_categories": rules.get("block_categories") or [],
            })
        prioritized = list(tools)

        # restrict_to: 限制到 allow_tools + 核心系统工具
        if rules.restrict_to and rules.allow_tools:
            # 核心系统工具（所有模式都必须保留）
            core_system = {"tools_search",
                           "calc", "memory_match", "todo"}
            restricted = set(rules.allow_tools) | core_system
            prioritized = [t for t in prioritized if t in restricted]

        if rules.allow_tools and not rules.restrict_to:
            # 非限制模式：只重排，不删除
            skill_tools = [t for t in tools if t in rules.allow_tools]
            other = [t for t in tools if t not in rules.allow_tools]
            prioritized = skill_tools + other
        if rules.block_tools:
            prioritized = [t for t in prioritized if t not in rules.block_tools]
        if rules.block_tags:
            blocked = set()
            for name, info in registry._tools.items():
                if any(tag in info.tags for tag in rules.block_tags):
                    blocked.add(name)
            prioritized = [t for t in prioritized if t not in blocked]
        if getattr(rules, 'block_categories', None):
            blocked_cats = set(rules.block_categories)
            prioritized = [
                t for t in prioritized
                if not (registry.get_tool(t) and registry.get_tool(t).category in blocked_cats)
            ]
        return prioritized

    # ── 策略版本指纹（供执行缓存失效与回执审计绑定）────────────────────

    @property
    def policy_version(self) -> str:
        """返回当前工具权限策略的 16 位 SHA-256 指纹（涵盖禁用工具、角色覆盖与 AI 自限集合）。"""
        import hashlib
        import json

        disabled: List[str] = []
        try:
            from infra.tool_manager.tool_registry import ToolRegistry
            disabled = sorted(str(t) for t in getattr(ToolRegistry, "_disabled_tools", ()))
        except (ImportError, AttributeError, TypeError):
            disabled = []

        role_tools: Dict[str, Any] = {}
        try:
            from config.settings import settings
            raw_yaml = settings._load_personas_yaml() if hasattr(settings, "_load_personas_yaml") else {}
            rt = raw_yaml.get("role_tools", {}) if isinstance(raw_yaml, dict) else {}
            if isinstance(rt, dict):
                role_tools = {
                    str(k): {
                        "whitelist": sorted(str(x) for x in (v.get("whitelist") or [])),
                        "blacklist": sorted(str(x) for x in (v.get("blacklist") or [])),
                    }
                    for k, v in rt.items()
                    if isinstance(v, dict)
                }
        except (ImportError, AttributeError, TypeError, ValueError):
            role_tools = {}
        except OSError:
            role_tools = {}

        with _AI_NARROWED_LOCK:
            narrowed = {
                str(k): sorted(str(x) for x in v)
                for k, v in _AI_NARROWED.items()
            }

        payload = json.dumps(
            {"disabled": disabled, "role_tools": role_tools, "narrowed": narrowed},
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    # ── 执行权限检查（角色类别权限）────────────────────────────────────

    # @link:block PermCheck = Guard · Retrieve
    def check_execution_permission(self, tool_name: str, caller_tier: str,
                                    caller_model_id: str = "",
                                    caller_role: str = "",
                                    session_id: str = "") -> Tuple[bool, str]:
        """检查调用者是否有权限执行指定工具

        基于 ModelPermissions.allowed_tool_categories 判断：
        - large: 允许 query/mutation/admin
        - supervisor: 允许 query/mutation
        - expert: 通常只允许 query

        Args:
            tool_name: 工具名
            caller_tier: 调用者层级 (large/supervisor/expert)
            caller_model_id: 调用者 model_id（用于精确查找）
            caller_role: 调用者角色（回退查找用）

        Returns:
            (allowed, reason)
        """
        from infra.tool_manager.tool_registry import ToolRegistry

        tool_info = ToolRegistry.get_tool(tool_name)
        # AI 自限（只能减不能加）：本轮已收窄则不在子集内的直接拒绝，
        # 控制工具本身不受限，避免把自己锁死无法恢复。
        # 自限范围按会话读取（会话级 key），绝不能用模型级单值——跨会话同 model_id
        # 会互相覆盖/提前清除，导致执行门控 fail-open。
        try:
            if tool_info and tool_name not in (
                "narrow_my_tools", "reset_my_tools", "continue_thinking",
                "query_tool_details", "query_delegation", "resume_delegation",
                "inspect_delegation", "read_context",
            ):
                _narrowed = (
                    get_ai_narrowed_tools(caller_model_id, session_id)
                    if caller_model_id else None
                )
                if _narrowed is not None and tool_name not in set(_narrowed):
                    return False, (
                        f"该工具已被本轮自限收窄排除: {tool_name}。"
                        f"如需恢复请调用 reset_my_tools。"
                    )
        except Exception as e:
            logger.warning(f"[权限] 自限范围读取失败 tool={tool_name}: {e}")
        if not tool_info:
            return True, ""  # 控制工具（delegate_task 等）不在 registry 中，默认允许

        permissions = self._get_caller_permissions(caller_model_id, caller_tier, caller_role)
        if permissions is not None:
            if not permissions.can_use_tool_category(tool_info.category):
                return False, (
                    f"当前模型无权调用 {tool_info.category} 类别工具: {tool_name}。"
                    f"允许的类别: {permissions.allowed_tool_categories}"
                )

        return True, ""

# @link:block FnModulesSecuritySystemToolPermissionControllerGetCallerPermissions_f7db = Structure
    @staticmethod
    def _get_caller_permissions(caller_model_id: str, caller_tier: str,
                                 caller_role: str = ""):
        """获取调用者的 ModelPermissions

        从旧 tool_manager._get_caller_permissions 迁移而来。
        查找顺序: model_id 精确查找 → tier 回退查找 → template_key 回退。
        """
        try:
            from infra.security_gate import get_model_factory
            from infra.security_gate import get_permissions

            factory = get_model_factory()
            if factory is None:
                # 模型工厂未登记（thinking 未加载）：跳过实例查找，走下方 template_key
                # 回退。不能直接让 factory.get 抛 AttributeError —— 那会被外层
                # except 捕获成「权限查询异常」，把「未启用」误判成「查询失败」而拒绝全部。
                factory = _NullModelFactory()

            # 优先通过 model_id 精确查找
            if caller_model_id:
                instance = factory.get(caller_model_id)
                if instance and hasattr(instance.identity, 'permissions'):
                    return instance.identity.permissions

            # 回退: 通过 tier 查找同层级的实例（优先匹配相同 role）
            tier = caller_tier
            if caller_role and (caller_role.startswith("expert")
                                 or caller_role.startswith("supervisor")):
                tier = caller_role.split("_")[0]
            else:
                tier = caller_tier if caller_tier in ("large", "supervisor", "expert") else ""

            if tier:
                instances = factory.list_by_tier(tier)
                if caller_role:
                    for inst in instances:
                        if getattr(getattr(inst, "identity", None), "role", "") == caller_role:
                            identity = inst.identity
                            if hasattr(identity, 'permissions'):
                                return identity.permissions
                elif instances:
                    identity = instances[0].identity
                    if hasattr(identity, 'permissions'):
                        return identity.permissions

            # 尝试从 YAML 配置的 identity.permissions 读取（先精确匹配 caller_role，再回退 caller_tier）
            try:
                from infra.security_gate import get_identities
                from infra.security_gate import get_model_permissions_cls as _get_mp_cls
                ModelPermissions = _get_mp_cls()
                all_ids = get_identities() if ModelPermissions is not None else {}
                tier_fallback_cats = None
                for key, idata in all_ids.items():
                    perm_dict = idata.get("permissions")
                    if perm_dict and isinstance(perm_dict, dict):
                        cats = perm_dict.get("allowed_tool_categories", [])
                        if cats and isinstance(cats, list):
                            if caller_role and (key == caller_role or key.endswith(f"_{caller_role}")):
                                return ModelPermissions(allowed_tool_categories=cats)
                            if tier_fallback_cats is None and not caller_role and caller_tier and idata.get("tier") == caller_tier:
                                tier_fallback_cats = cats
                if tier_fallback_cats is not None:
                    return ModelPermissions(allowed_tool_categories=tier_fallback_cats)
            except Exception as yaml_err:
                # 单层 YAML 解析失败不致命（外层还有 template_key 回退），但必须留痕
                logger.warning(
                    f"[权限] YAML 身份权限解析失败 (回退 template_key，可能放宽): "
                    f"role={caller_role} tier={caller_tier}: {yaml_err}"
                )

            # 最后回退: 通过 template_key 查找 DEFAULT_PERMISSIONS
            # 注：身份模块未加载时 get_permissions 返回 None（而非抛出），
            # 此处必须判空 —— 否则 None.allowed_tool_categories 抛异常，会被外层
            # 误判成「权限查询失败」而拒绝全部工具（把「未启用」当成「故障」）。
            if caller_role:
                permissions = get_permissions(caller_role)
                if permissions is not None and permissions.allowed_tool_categories:
                    return permissions

            if caller_tier:
                permissions = get_permissions(caller_tier)
                if permissions is not None and permissions.allowed_tool_categories:
                    return permissions

        except Exception as perm_err:
            # fail-closed：权限查询**发生异常**时必须返回空权限（拒绝全部），而不是
            # 返回 None。原 `except: pass` → return None → check_execution_permission
            # 对 None 放行，即权限系统故障时所有工具绕过类别校验（fail-open）。
            logger.error(f"[权限] 权限查询异常，按空权限（拒绝全部）处理: {perm_err}")
            from infra.security_gate import get_model_permissions_cls as _get_mp_cls
            _mp = _get_mp_cls()
            if _mp is None:
                # 连锁失败：查询已出错，且身份模块也没加载，连类型都取不到。
                # 用本模块自带的构造器兜底，仍返回「空权限」维持 fail-closed。
                # 绝不返回 None —— 那会把「故障」变成「放行」。
                return _FallbackPermissions(allowed_tool_categories=[])
            return _mp(allowed_tool_categories=[])
        return None

    # ── 控制工具可见性 ──────────────────────────────────────────────────

# @link:block FnModulesSecuritySystemToolPermissionControllerGetControlTools_9c79cc = Structure
    def get_control_tools(
        self,
        tier: str,
        mode: str,
        delegation_available: bool,
        *,
        skills_enabled: bool = True,
        has_delegations: bool = True,
        is_narrowed: bool = True,
    ) -> List[Dict[str, Any]]:
        """返回该 tier+mode 可用的控制工具名列表

        支持按运行时状态（技能总开关、是否已有下级委托、是否处于工具自限、nocheck 模式）动态裁剪，
        避免每轮无条件挂载当前状态无法使用的控制工具。默认参数保持全量兼容单测。
        """
        from infra.security_gate import get_control_tools as _get_ct
        _ct = _get_ct()
        CONTINUE_THINKING_TOOL = _ct["continue_thinking"]
        QUERY_TOOL_DETAILS_TOOL = _ct["query_tool_details"]
        DELEGATE_TASK_TOOL = _ct["delegate_task"]
        DELEGATE_PIPELINE_TOOL = _ct.get("delegate_pipeline")
        STOP_TASK_TOOL = _ct["stop_task"]
        CREATE_AGENT_TOOL = _ct["create_agent"]
        UPDATE_PERSONA_TOOL = _ct["update_persona"]
        REQUEST_SKILL_TOOL = _ct["request_skill"]
        LIST_SKILLS_TOOL = _ct["list_skills"]
        STOP_SKILL_TOOL = _ct["stop_skill"]
        REQUEST_MODE_CHANGE_TOOL = _ct["request_mode_change"]
        ASK_USER_INTENT_TOOL = _ct["ask_user_intent"]
        QUERY_DELEGATION_TOOL = _ct["query_delegation"]
        RESUME_DELEGATION_TOOL = _ct["resume_delegation"]
        INSPECT_DELEGATION_TOOL = _ct["inspect_delegation"]
        READ_CONTEXT_TOOL = _ct["read_context"]
        NARROW_MY_TOOLS_TOOL = _ct["narrow_my_tools"]
        RESET_MY_TOOLS_TOOL = _ct["reset_my_tools"]
        SET_MEMORY_FOCUS_TOOL = _ct["set_memory_focus"]

        tools = [CONTINUE_THINKING_TOOL, QUERY_TOOL_DETAILS_TOOL, NARROW_MY_TOOLS_TOOL]
        if is_narrowed:
            tools.append(RESET_MY_TOOLS_TOOL)

        if delegation_available and tier in ("large", "supervisor"):
            tools.append(DELEGATE_TASK_TOOL)
            if DELEGATE_PIPELINE_TOOL is not None:
                tools.append(DELEGATE_PIPELINE_TOOL)
            # 连续角色实例工具（仅对 large/supervisor 开放，保持树状归属隔离）
            for _inst_tool in ("spawn_agent", "list_agents", "talk_to_agent", "inspect_agent", "resume_agent"):
                _schema = _ct.get(_inst_tool)
                if _schema is not None:
                    tools.append(_schema)
            if has_delegations:
                tools.append(STOP_TASK_TOOL)
                tools.append(QUERY_DELEGATION_TOOL)
                tools.append(RESUME_DELEGATION_TOOL)
                # 深入查看下级具体执行过程（large/supervisor 可查自己下属专家的过程）
                tools.append(INSPECT_DELEGATION_TOOL)
            # 读取黑板记忆/委托上下文（large/supervisor 有记忆与委托链，expert 不直接读）
            tools.append(READ_CONTEXT_TOOL)
        if delegation_available and tier in ("large", "supervisor"):
            # 可见性只按 tier 粗粒度控制；create_agent 的 tier 限制与
            # update_persona 的目标限制由 ModelRunner 在执行层二次校验（fail-closed）
            tools.append(CREATE_AGENT_TOOL)
            tools.append(UPDATE_PERSONA_TOOL)
        if tier == "large":
            if skills_enabled:
                tools.extend([
                    REQUEST_SKILL_TOOL,
                    LIST_SKILLS_TOOL,
                    STOP_SKILL_TOOL,
                ])
            if mode != "nocheck":
                tools.append(REQUEST_MODE_CHANGE_TOOL)
            tools.extend([
                ASK_USER_INTENT_TOOL,
                # 记忆焦点会改变后续每轮自动注入的历史事件，只给 large
                SET_MEMORY_FOCUS_TOOL,
            ])
        return tools


# 模块级单例
_instance = None
_init_lock = threading.Lock()


# @link:block FnModulesSecuritySystemToolPermissionControllerGetToolPermissionControll = Structure
def get_tool_permission_controller() -> ToolPermissionController:
    """端口优先取工具权限裁决器：接管 ``tool_permission_controller`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_tool_permission_controller`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("tool_permission_controller")
    if factory is None:
        return _default_tool_permission_controller()
    return factory()


# @link:block FnModulesSecuritySystemToolPermissionControllerDefaultToolPermissionCont = Structure
def _default_tool_permission_controller() -> ToolPermissionController:
    global _instance
    if _instance is None:
        with _init_lock:
            if _instance is None:
                _instance = ToolPermissionController()
    return _instance
