"""
模型身份 — 每个模型实例的独立记忆、权限、工具白名单

三层模型架构:
- large:     大模型 — 全局调度、价值观决策
- supervisor: 主管模型 — 领域任务编排、质量把控
- expert:     专家模型 — 具体子任务执行

角色人格模板从 config/prompts/roles.yaml 加载，支持外部 YAML 覆盖。
"""
from dataclasses import dataclass, field
from typing import List, Dict, Optional
from utils.logger import get_logger
from infra.tool_policy import DEFAULT_TOOL_WHITELISTS

logger = get_logger(__name__)


# 外部 YAML 覆盖层
_merged_identities: Optional[Dict[str, dict]] = None


# @link:block FnModulesThinkingIdentityGetIdentities_27d823 = Structure
def get_identities() -> Dict[str, dict]:
    """端口优先取身份表：接管 ``identities`` 端口 = 换掉角色模板的来源。

    取不到端口才回退内置 YAML 合并（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_identities`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("identities")
    if factory is None:
        return _default_identities()
    return factory()


# @link:block FnModulesThinkingIdentityDefaultIdentities_bd21de = Structure
def _default_identities() -> Dict[str, dict]:
    """获取合并后的身份字典（config/prompts/roles.yaml + 外部覆盖）"""
    global _merged_identities
    if _merged_identities is not None:
        return _merged_identities
    return _load_from_yaml()


_TEMPLATE_KEY_ALIASES: Dict[str, str] = {
    "supervisor_code": "code_supervisor",
    "supervisor_query": "query_supervisor",
    "supervisor_creative": "creative_supervisor",
    "supervisor_default": "query_supervisor",
}


# @link:block FnModulesThinkingIdentityResolveTemplateKey_2e8479 = Structure
def resolve_template_key(template_key: str) -> str:
    """将别名模板键归一化为 roles.yaml 中的真实模板键。"""
    key = (template_key or "").strip()
    return _TEMPLATE_KEY_ALIASES.get(key, key or "query_supervisor")


# @link:block FnModulesThinkingIdentityRegisterDynamicIdentity_f91917 = Structure
def register_dynamic_identity(identity_key: str, data: dict) -> None:
    """将运行期动态创建的主管/角色写入身份表，使 delegate_task 可直接按角色名检索。"""
    global _merged_identities
    if _merged_identities is None:
        _merged_identities = _load_from_yaml()
    _merged_identities[identity_key] = dict(data)


# @link:block FnModulesThinkingIdentityLoadFromYaml_80c7a0 = Structure
def _load_from_yaml() -> Dict[str, dict]:
    """从 config/prompts/roles.yaml 加载角色模板，并合并 personas.yaml 的自定义 agent"""
    try:
        from config.prompts.loader import get_loader
        loader = get_loader()
        data = loader.load("roles") or {}
        # 浅拷贝：不能直接改 loader 缓存的共享 dict（自定义 agent 会污染后续加载）
        roles = dict(data.get("roles", {}) or {})
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.warning(f"[Identity] 从 YAML 加载角色失败，使用空配置: {e}")
        roles = {}
    # 合并编排页创建的自定义 agent（personas.yaml）→ 身份模板结构，
    # 使 agent 模式调度（ModelRunnerManager.start_runner）能启动自定义角色
    try:
        from config.settings import settings as _settings
        for ca in _settings.get_custom_agents():
            role = (ca.get("role") or "").strip()
            if not role or role in roles:
                continue
            name = ca.get("name") or role
            expertise = ca.get("expertise") or []
            if isinstance(expertise, str):
                expertise = [s.strip() for s in expertise.split(",") if s.strip()]
            roles[role] = {
                "name": name,
                "tier": ca.get("tier") or "expert",
                "role": role,
                "model_id": (ca.get("model_id") or "").strip() or f"{role}_001",
                "personality": ca.get("personality") or f"你是{name}。",
                "speaking_style": ca.get("speaking_style") or "自然",
                "expertise": expertise,
                "weaknesses": [],
                "tool_whitelist": [],
            }
    except (ImportError, AttributeError, KeyError, TypeError, ValueError, OSError) as e:
        logger.debug(f"[Identity] 合并自定义 agent 失败（非致命）: {e}")
    return roles


# @link:block FnModulesThinkingIdentityLoadExternalIdentities_d85809 = Structure
def load_external_identities(directory: str = None) -> Dict[str, dict]:
    """端口优先取刷新实现：接管 ``external_identities`` 端口 = 换掉身份刷新的来源。

    取不到端口才回退内置 YAML 合并。bootstrap 注册的 provider 必须是
    ``_default_external_identities``（它交出内置函数本身）而不是本函数，否则
    端口→本函数→端口 一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("external_identities")
    if factory is None:
        return _default_external_identities()(directory)
    return factory()(directory)


# @link:block FnModulesThinkingIdentityDefaultExternalIdentities_2d9591 = Structure
def _default_external_identities():
    """内置 provider：交出刷新**函数本身**，不调用它（端口取到的是可调用物）。"""
    return _builtin_load_external_identities


# @link:block FnModulesThinkingIdentityBuiltinLoadExternalIdentities_80a790 = Structure
def _builtin_load_external_identities(directory: str = None) -> Dict[str, dict]:
    """加载外部 YAML 配置并合并"""
    global _merged_identities
    try:
        from modules.thinking.identity_loader import load_and_merge
        _merged_identities = load_and_merge(_load_from_yaml(), directory)
        logger.debug(f"[Identity] 外部身份加载完成: {len(_merged_identities)} 个")
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.warning(f"[Identity] 外部身份加载失败: {e}")
        _merged_identities = _load_from_yaml()
    return _merged_identities


# ── 默认工具白名单（按层级 + 角色）──
# 常量已下沉到 infra/tool_policy：security_system 也需要按层级查白名单，
# 若继续从这里导入会形成 security_system → thinking 的实依赖（双向成环）。
# 此处保留模块级名字，既有 `from modules.thinking.identity import ...` 不受影响。


# ── 专家启动模式 ──

DEFAULT_STARTUP_MODES: Dict[str, str] = {
    "large": "on_demand",
    "expert_customer": "on_demand",
    "expert_emotion": "on_demand",
}


# ── 默认技能（启动时自动注入 system prompt）──

DEFAULT_SKILL_IDS: Dict[str, str] = {
    "ui_designer": "ui_design",
}


# @link:block FnModulesThinkingIdentityGetStartupMode_a9216f = Structure
def get_startup_mode(template_key: str) -> str:
    return DEFAULT_STARTUP_MODES.get(template_key, "on_demand")


# ── 权限配置 ──

@dataclass
class ModelPermissions:
    """模型权限 — 集中管理一个模型的所有能力边界"""
    can_start_probes: bool = False
    can_stop_probes: bool = False
    controllable_tiers: List[str] = field(default_factory=list)
    can_write_memory: bool = False
    can_inject_persona: bool = False
    allowed_tool_categories: List[str] = field(default_factory=lambda: ["query"])
    requires_tool_approval: bool = False
    can_delegate: bool = False
    delegatable_tiers: List[str] = field(default_factory=list)
    max_instances: int = 1
    max_concurrent_runners: int = 1

# @link:block FnModulesThinkingIdentityCanControlTier_b6c966 = Structure
    def can_control_tier(self, target_tier: str) -> bool:
        return target_tier in self.controllable_tiers

# @link:block FnModulesThinkingIdentityCanDelegateTo_b4c9c6 = Structure
    def can_delegate_to(self, target_tier: str) -> bool:
        return self.can_delegate and target_tier in self.delegatable_tiers

# @link:block FnModulesThinkingIdentityCanUseToolCategory_b8a8d0 = Structure
    def can_use_tool_category(self, category: str) -> bool:
        return category in self.allowed_tool_categories


DEFAULT_PERMISSIONS: Dict[str, ModelPermissions] = {
    # ── 大模型 ──
    "large": ModelPermissions(
        can_start_probes=True, can_stop_probes=True,
        controllable_tiers=["supervisor", "expert"],
        can_write_memory=True, can_inject_persona=True,
        allowed_tool_categories=["query", "mutation", "admin", "perception", "memory"],
        can_delegate=True, delegatable_tiers=["supervisor", "expert"],
        max_instances=1, max_concurrent_runners=1,
    ),
    "orchestrator": ModelPermissions(  # alias for large
        can_start_probes=True, can_stop_probes=True,
        controllable_tiers=["supervisor", "expert"],
        can_write_memory=True, can_inject_persona=True,
        allowed_tool_categories=["query", "mutation", "admin", "perception", "memory"],
        can_delegate=True, delegatable_tiers=["supervisor", "expert"],
        max_instances=1, max_concurrent_runners=1,
    ),

    # ── 主管 ──
    "supervisor_code": ModelPermissions(
        can_start_probes=True, can_stop_probes=True,
        controllable_tiers=["expert"],
        can_write_memory=True, can_inject_persona=True,
        allowed_tool_categories=["query", "mutation", "admin"],
        can_delegate=True, delegatable_tiers=["expert"],
        max_instances=2, max_concurrent_runners=2,
    ),
    "code_supervisor": ModelPermissions(  # alias
        can_start_probes=True, can_stop_probes=True,
        controllable_tiers=["expert"],
        can_write_memory=True, can_inject_persona=True,
        allowed_tool_categories=["query", "mutation", "admin"],
        can_delegate=True, delegatable_tiers=["expert"],
        max_instances=2, max_concurrent_runners=2,
    ),
    "supervisor_query": ModelPermissions(
        can_start_probes=True, can_stop_probes=True,
        controllable_tiers=["expert"],
        can_write_memory=True, can_inject_persona=True,
        allowed_tool_categories=["query"],
        can_delegate=True, delegatable_tiers=["expert"],
        max_instances=2, max_concurrent_runners=2,
    ),
    "query_supervisor": ModelPermissions(  # alias
        can_start_probes=True, can_stop_probes=True,
        controllable_tiers=["expert"],
        can_write_memory=True, can_inject_persona=True,
        allowed_tool_categories=["query"],
        can_delegate=True, delegatable_tiers=["expert"],
        max_instances=2, max_concurrent_runners=2,
    ),
    "supervisor_creative": ModelPermissions(
        can_start_probes=True, can_stop_probes=True,
        controllable_tiers=[],
        can_write_memory=True, can_inject_persona=True,
        allowed_tool_categories=["query"],
        max_instances=2, max_concurrent_runners=2,
    ),
    "creative_supervisor": ModelPermissions(  # alias
        can_start_probes=True, can_stop_probes=True,
        controllable_tiers=[],
        can_write_memory=True, can_inject_persona=True,
        allowed_tool_categories=["query"],
        max_instances=2, max_concurrent_runners=2,
    ),

    # ── 专家 ──
    "expert_reviewer": ModelPermissions(requires_tool_approval=True, max_instances=2, max_concurrent_runners=2),
    "code_reviewer": ModelPermissions(requires_tool_approval=True, max_instances=2, max_concurrent_runners=2),  # alias
    "expert_implementer": ModelPermissions(allowed_tool_categories=["query", "mutation", "admin"], requires_tool_approval=True, max_instances=3, max_concurrent_runners=3),
    "code_writer": ModelPermissions(allowed_tool_categories=["query", "mutation", "admin"], requires_tool_approval=True, max_instances=3, max_concurrent_runners=3),  # alias
    "expert_tester": ModelPermissions(allowed_tool_categories=["query", "mutation", "admin"], requires_tool_approval=True, max_instances=2, max_concurrent_runners=2),
    "tester": ModelPermissions(allowed_tool_categories=["query", "mutation", "admin"], requires_tool_approval=True, max_instances=2, max_concurrent_runners=2),  # alias
    "expert_analyzer": ModelPermissions(),
    "expert_customer": ModelPermissions(),
    "expert_ui_designer": ModelPermissions(allowed_tool_categories=["query", "mutation"]),
    "expert_creative_writer": ModelPermissions(max_instances=2, max_concurrent_runners=2),
    "expert_emotion": ModelPermissions(can_write_memory=True),
}


# @link:block FnModulesThinkingIdentityGetPermissions_f16f61 = Structure
def get_permissions(template_key: str) -> ModelPermissions:
    if template_key in DEFAULT_PERMISSIONS:
        return DEFAULT_PERMISSIONS[template_key]
    if template_key.startswith("supervisor"):
        return DEFAULT_PERMISSIONS["supervisor_code"]
    if template_key.startswith("expert"):
        return ModelPermissions()
    return ModelPermissions()


# ── ModelIdentity ──

_DEFAULT_MAX_TOKENS_BY_TIER: Dict[str, int] = {
    "large": 40000,
    "supervisor": 40000,
    "expert": 40000,
}


@dataclass
class ModelIdentity:
    """模型身份 — 每个模型实例的独立配置"""

    model_id: str = ""
    name: str = ""
    tier: str = "expert"
    role: str = ""
    personality: str = ""
    speaking_style: str = ""
    expertise: List[str] = field(default_factory=list)
    weaknesses: List[str] = field(default_factory=list)
    capability: str = ""
    tool_whitelist: List[str] = field(default_factory=list)
    model_name: str = ""
    max_tokens: int = 40000
    temperature: float = 0.2
    reasoning_effort: str = ""  # 推理强度：low/medium/high（留空使用模型默认）
    startup: str = "on_demand"
    default_skill: str = ""
    permissions: "ModelPermissions" = field(default_factory=lambda: ModelPermissions())
    metadata: Dict = field(default_factory=dict)
    api_key: Optional[str] = None
    api_url: Optional[str] = None
    context_length: int = 0  # 输入上下文长度（token 数）；0 = 用模型层级全局配置

# @link:block FnModulesThinkingIdentityFromTemplate_9992e2 = Structure
    @classmethod
    def from_template(cls, template_key: str, **overrides) -> "ModelIdentity":
        """从 YAML 模板创建身份，支持字段覆盖"""
        resolved_key = resolve_template_key(template_key)
        identities = get_identities()
        template = identities.get(template_key) or identities.get(resolved_key)
        if not template:
            raise ValueError(f"未知身份模板: {template_key}")

        tier = template.get("tier", "expert")
        role = template.get("role", "")

        # 工具白名单
        whitelist = list(template.get("tool_whitelist", []))
        if not whitelist:
            if tier == "large":
                whitelist = DEFAULT_TOOL_WHITELISTS["large"]
            elif tier == "supervisor":
                whitelist = DEFAULT_TOOL_WHITELISTS["supervisor"]
            else:
                whitelist = DEFAULT_TOOL_WHITELISTS.get(f"expert_{role}", [])
                if not whitelist:
                    whitelist = DEFAULT_TOOL_WHITELISTS.get(role, [])

        # 模型名，从 YAML 的 model_names 段读取
        model_names = get_identities().get("_model_names", {})
        resolved_model_name = template.get("model_name", "") or model_names.get(tier, "")
        default_max_tokens = _DEFAULT_MAX_TOKENS_BY_TIER.get(tier, 40000)

        data = {
            "model_id": template["model_id"],
            "name": template["name"],
            "tier": tier,
            "role": role,
            "personality": template["personality"],
            "speaking_style": template["speaking_style"],
            "expertise": list(template.get("expertise", [])),
            "weaknesses": list(template.get("weaknesses", [])),
            "capability": template.get("capability", ""),
            "tool_whitelist": whitelist,
            "model_name": resolved_model_name,
            "max_tokens": template.get("max_tokens") or default_max_tokens,
            "temperature": template.get("temperature", 0.2),
            "startup": get_startup_mode(template_key),
            "default_skill": DEFAULT_SKILL_IDS.get(template_key, ""),
            "permissions": get_permissions(template_key),
            "metadata": {},
        }
        if "api_key" in template:
            data["api_key"] = template["api_key"]
        if "api_url" in template:
            data["api_url"] = template["api_url"]
        data.update(overrides)
        # 持久化模型参数覆盖（编排页可改）：temperature/max_tokens 等
        try:
            from config.settings import settings as _cfg
            mp = _cfg.get_model_params(template_key)
            if mp:
                data.update({k: v for k, v in mp.items() if v is not None})
        except (ImportError, AttributeError, KeyError, TypeError, ValueError, OSError) as _swallowed_err:
            logger.debug(f"[from_template] ignored Exception: {_swallowed_err}")
        return cls(**data)

# @link:block FnModulesThinkingIdentityTierLabel_268d20 = Structure
    def _tier_label(self) -> str:
        labels = {"large": "大模型层", "supervisor": "主管模型层", "expert": "专家模型层"}
        return labels.get(self.tier, self.tier)

# @link:block FnModulesThinkingIdentityToDict_4559fa = Structure
    def to_dict(self) -> dict:
        return {
            "model_id": self.model_id,
            "name": self.name,
            "tier": self.tier,
            "role": self.role,
            "expertise": self.expertise,
            "weaknesses": self.weaknesses,
            "speaking_style": self.speaking_style,
            "tool_whitelist": self.tool_whitelist,
            "permissions": {
                "can_start_probes": self.permissions.can_start_probes,
                "can_stop_probes": self.permissions.can_stop_probes,
                "can_write_memory": self.permissions.can_write_memory,
                "can_delegate": self.permissions.can_delegate,
                "allowed_tool_categories": self.permissions.allowed_tool_categories,
            },
        }


# ── 门面注册（供 security_system 取用，避免其 import 本模块）──────────────
class _IdentityProvider:
    """把身份/权限查询能力暴露给 security_system（经 infra 门面）。"""

    ModelPermissions = ModelPermissions

# @link:block FnModulesThinkingIdentityGetIdentities_c14854 = Structure
    @staticmethod
    def get_identities() -> Dict[str, dict]:
        return get_identities()

# @link:block FnModulesThinkingIdentityGetPermissions_8b06bc = Structure
    @staticmethod
    def get_permissions(template_key: str):
        return get_permissions(template_key)


# @link:block FnModulesThinkingIdentityRegisterIdentityPort_956272 = Structure
def _register_identity_port() -> None:
    """登记身份端口。

    这里刻意只 import `infra.ports`，而**不** import `infra.security_gate`。
    security_gate 的 `_identity_provider()` 会在身份端口缺席时惰性 import 本模块；
    若本模块在导入期又反向 import security_gate，就会与 identity_loader 一起闭合
    成 infra.security_gate → identity → identity_loader → identity 的环。
    端口名是字符串契约，直接写字面量即可，无需从门面取常量。
    """
    try:
        from infra import ports as _ports
        _ports.register("security.identities", _IdentityProvider())
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.warning(f"端口注册失败 security.identities: {e}", exc_info=True)


_register_identity_port()
