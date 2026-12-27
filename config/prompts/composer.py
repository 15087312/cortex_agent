# @link:block
"""Prompt 组装器 — 所有 prompt 的唯一出口"""
from dataclasses import dataclass, field
from typing import Optional, List

from utils.logger import get_logger
logger = get_logger(__name__)


@dataclass
class PromptRequest:
    """一次 prompt 组装请求"""
    tier: str = "large"
    role: str = "orchestrator"
    mode: str = "edit"
    skill_id: Optional[str] = None
    tool_count: int = 0
    tools_enabled: bool = True
    conscience_guidance: str = ""   # 良知系统内心独白
    custom_system: str = ""         # 高级覆盖：完全控制 system prompt（非空则忽略其它组装）

    # 动态数据
    task: str = ""
    notebook: str = ""
    history_output: str = ""
    values: str = ""
    blackboard: str = ""
    messages: str = ""
    delegation: str = ""
    perception: str = ""
    guidance: str = ""
    skill_suggestion: str = ""
    round_num: int = 0


@dataclass
class RoleInfo:
    key: str = ""
    name: str = ""
    tier: str = "expert"
    model_id: str = ""
    personality: str = ""
    speaking_style: str = ""
    expertise: List[str] = field(default_factory=list)
    weaknesses: List[str] = field(default_factory=list)
    tool_whitelist: List[str] = field(default_factory=list)


class PromptComposer:
    """唯一的 prompt 组装入口"""

# @link:block FnConfigPromptsComposerInit_d6fe93 = Structure
    def __init__(self):
        from config.prompts.loader import get_loader
        self._loader = get_loader()

# @link:block FnConfigPromptsComposerBase_bac108 = Structure
    @property
    def _base(self):
        return self._loader.load("base") or {}

# @link:block FnConfigPromptsComposerRoles_b07e0c = Structure
    @property
    def _roles(self):
        return self._loader.load("roles") or {}

    # @link:block Composer_Emit = Emit
    def build(self, pool, role: str, tier: str, question: str = "", context_length: int = 0) -> str:
        """从 TurnContext 池构建轮次上下文（不含系统提示词）

        系统提示词由 model_runner._build_system_prompt_for_mode() 
        单独注入，避免在 system + user 消息中重复出现。

        context_length: 模型输入上下文长度（token），pool 按其 90% 作为软限
        （不硬裁剪，仅告警）。
        """
        from modules.thinking.context.pool import TurnContext
        if isinstance(pool, TurnContext):
            round_ctx = pool.view(role, max_tokens=int(context_length * 0.9)) if context_length else pool.view(role)
        else:
            round_ctx = ""
        task_block = f"【当前任务】\n{question}" if question else ""
        parts = [round_ctx, task_block]
        return "\n\n".join(p for p in parts if p)

    # @link:block Composer_BuildSystem = Emit
    def build_system(self, req: PromptRequest) -> str:
        """构建 system prompt"""
        # 高级覆盖：完全控制系统提示词（优先于所有组装逻辑）
        override = (req.custom_system or "").strip()
        if not override:
            try:
                from config.settings import settings as _s
                override = _s.get_system_override(req.role)
            except Exception as e:
                # 用户配置的 system override 被静默丢弃 → LLM 按默认提示词运行
                logger.warning(f"[PromptComposer] 读取 role={req.role} 的系统提示词覆盖失败: {e}", exc_info=True)
                override = ""
        if override:
            return override

        parts = []

        # 良知引导（最顶部）— 作为 LLM 自己的回忆注入，而非独立身份
        if req.conscience_guidance:
            parts.append(f"【你回忆起的过往经验】\n{req.conscience_guidance}")

        role = self._get_role(req.role)
        parts.append(self._build_identity(role, tool_hint=req.tools_enabled))
        parts.extend(self._build_rules(req, scoped=not req.tools_enabled))
        if req.skill_id:
            parts.append(self._build_skill(req.skill_id))
        if req.tools_enabled:
            parts.append(self._build_capability_table(role, req.tier))
            parts.append(self._build_tool_section(req))
        else:
            parts.append(
                "【当前无可用工具】本轮未向你提供任何可调用工具。"
                "禁止输出 <tool_call>、<tool_calls>、<invoke>、<todos> 等工具调用标记或假装执行工具，"
                "仅用纯自然语言直接给出审阅结论与建议。"
            )
        parts.append(self._build_values_section(tools_enabled=req.tools_enabled))

        return "\n\n".join(p for p in parts if p)

    def build_member_system(self, role: RoleInfo, *, mode: str) -> str:
        """由外部调度的单次发言，共享角色、验收和安全约束，工具与输出协议由调用方提供。"""
        from config.settings import settings
        req = PromptRequest(tier=role.tier, role=role.key, mode=mode)
        parts = [settings.get_system_override(role.key) or self._build_identity(role, tool_hint=False)]
        if role.expertise:
            parts.append("【专长】" + "、".join(role.expertise))
        if role.weaknesses:
            parts.append("【能力边界】" + "、".join(role.weaknesses))
        parts.extend(self._build_rules(req, scoped=True))
        return "\n\n".join(parts)

    # @link:block Composer_GetRole = Think
    def _get_role(self, role_key: str) -> RoleInfo:
        roles = self._roles.get("roles", {})
        data = roles.get(role_key)
        # 自定义 agent（personas.yaml 编排页创建）不在 roles.yaml → 从 get_identities() 取，
        # 否则自定义角色的人设/人格/擅长永不进入 system prompt（§27.18 连带缺口）
        if data is None:
            try:
                from modules.thinking.identity import get_identities
                custom = get_identities().get(role_key)
                if custom:
                    data = custom
            except Exception as e:
                logger.warning(f"[_get_role] 自定义身份读取失败 role={role_key}: {e}", exc_info=True)
        # 按 roles.yaml 中的 role 字段兜底匹配（如 role="test_writer" 对应键 tester），
        # 避免误落回 orchestrator（tier="large"）身份导致专家获得总指挥提示词。
        if data is None:
            for _rv in roles.values():
                if isinstance(_rv, dict) and _rv.get("role") == role_key:
                    data = _rv
                    break
        if data is None:
            data = roles.get("orchestrator", {})
        expertise = data.get("expertise", []) or []
        if isinstance(expertise, str):
            expertise = [s.strip() for s in expertise.split(",") if s.strip()]
        return RoleInfo(
            key=role_key,
            name=data.get("name", "助手"),
            tier=data.get("tier", "expert"),
            model_id=data.get("model_id", ""),
            personality=data.get("personality", ""),
            speaking_style=data.get("speaking_style", ""),
            expertise=expertise,
            weaknesses=data.get("weaknesses", []) or [],
            tool_whitelist=data.get("tool_whitelist", []) or [],
        )

    # @link:block Composer_BuildIdentity = Think
    def _build_identity(self, role: RoleInfo, *, tool_hint: bool = True) -> str:
        tier = self._base.get("tiers", {}).get(role.tier, {})
        identity_text = tier.get("identity", "")
        personality = role.personality
        # 自定义人设（按角色覆盖，设置页可配置，运行时生效）
        try:
            from config.settings import settings
            custom = settings.get_persona(role.key)
            if custom:
                personality = custom
        except Exception as _swallowed_err:
            logger.debug(f"[_build_identity] ignored Exception: {_swallowed_err}")
        lines = []
        if identity_text:
            lines.append(identity_text)
        if personality and personality.strip():
            lines.append(f"【人格】{personality}")
        if role.speaking_style:
            lines.append(f"【风格】{role.speaking_style}")
        if not tool_hint:
            return "\n".join(lines)
        lines.append(
            "【工具使用】所有工具在用户本地电脑上执行。"
            "只能调用系统已列出的工具，禁止编造、推测或假设存在未列出的工具名。"
            "每个工具的可用参数以 schema 为准，严禁自行发明不存在的参数名。"
            "不确定有哪些工具时，使用 ★ tools_search ★ 列出所有可用工具及其参数。"
            "当用户要求执行操作时，先思考是否有可用工具能完成。"
        )
        return "\n".join(lines)

    # @link:block Composer_BuildRules = Think
    def _build_rules(self, req: PromptRequest, *, scoped: bool = False) -> List[str]:
        result = []
        base = self._base

        safety = base.get("safety", [])
        if safety:
            lines = ["【安全规则 — 强制执行】"]
            for i, r in enumerate(safety, 1):
                lines.append(f"{i}. {r}")
            result.append("\n".join(lines))

        perception = base.get("perception", [])
        if perception and not scoped:
            lines = ["【被动感知系统】"]
            for r in perception:
                lines.append(r)
            result.append("\n".join(lines))

        mode_constraints = base.get("modes", {}).get(req.mode, [])
        if mode_constraints:
            lines = [f"【执行模式: {req.mode.upper()}】"]
            lines.extend(mode_constraints)
            result.append("\n".join(lines))

        network = base.get("network", [])
        if network:
            lines = ["【网络内容处理规则】"]
            lines.extend(network)
            result.append("\n".join(lines))

        if scoped:
            result.extend(base.get("turn_acceptance", {}).get(req.tier, []))
            return result

        output_rules = base.get("output", {}).get(req.tier, [])
        if output_rules:
            lines = ["【输出规则】"]
            for r in output_rules:
                lines.append(f"- {r}")
            result.append("\n".join(lines))

        exec_reqs = base.get("execution", {}).get(req.tier, [])
        if exec_reqs:
            lines = ["【执行要求】"]
            for i, r in enumerate(exec_reqs, 1):
                lines.append(f"{i}. {r}")
            result.append("\n".join(lines))

        if req.tier == "supervisor":
            phases = base.get("supervisor_phases") or {}
            if isinstance(phases, dict) and phases:
                def _phase_sort_key(item):
                    k = str(item[0])
                    return (0, int(k)) if k.isdigit() else (1, k)

                lines = ["【主管执行阶段】"]
                for k, v in sorted(phases.items(), key=_phase_sort_key):
                    if v:
                        lines.append(f"{k}. {v}")
                if len(lines) > 1:
                    result.append("\n".join(lines))

        return result

# @link:block FnConfigPromptsComposerBuildSkill_c0e971 = Structure
    def _build_skill(self, skill_id: str) -> str:
        try:
            from modules.thinking.skills import get_skill_manager
            skill = get_skill_manager().get_skill(skill_id)
            if skill:
                return skill.to_prompt_block()
        except Exception as e:
            logger.warning(f"Skill '{skill_id}' 指令加载失败: {e}")
        return ""

    # @link:block Composer_BuildCapability = Think
    def _build_capability_table(self, role: RoleInfo, tier: str) -> str:
        if tier == "supervisor":
            return self._build_expert_table()
        elif tier == "large":
            tables = [self._build_supervisor_table(), self._build_expert_table()]
            return "\n\n".join(t for t in tables if t)
        return ""

# @link:block FnConfigPromptsComposerMergedRoles_6fbf81 = Structure
    def _merged_roles(self):
        """roles.yaml（composer 注入的 loader 优先）+ 编排页自定义 agent。

        过滤 active=false 的角色：编排页关闭的主管/专家不进入能力表
        （可委托列表实时反映启用状态，关闭即从 system prompt 移除）。
        """
        roles = dict(self._roles.get("roles", {}) or {})
        try:
            from config.settings import settings as _settings
            _is_active = getattr(_settings, "get_agent_active", None) or (lambda r: True)
            # 编排页启停状态（默认 True）；roles.yaml 内置与自定义 agent 统一过滤
            for key in list(roles.keys()):
                if not _is_active(key):
                    del roles[key]
            for ca in _settings.get_custom_agents():
                role = (ca.get("role") or "").strip()
                if not role or role in roles:
                    continue
                if not _is_active(role):
                    continue
                roles[role] = {
                    "name": ca.get("name") or role,
                    "tier": ca.get("tier") or "expert",
                    "role": role,
                    "model_id": (ca.get("model_id") or "").strip() or f"{role}_001",
                    "personality": ca.get("personality") or f"你是{ca.get('name') or role}。",
                    "speaking_style": ca.get("speaking_style") or "自然",
                    "expertise": ca.get("expertise") or [],
                    "weaknesses": [],
                    "tool_whitelist": [],
                }
        except Exception as _swallowed_err:
            logger.debug(f"[_merged_roles] ignored Exception: {_swallowed_err}")
        return roles

# @link:block FnConfigPromptsComposerBuildExpertTable_758344 = Structure
    def _build_expert_table(self) -> str:
        roles = self._merged_roles()
        experts = [(k, r) for k, r in roles.items() if r.get("tier") == "expert"]
        if not experts:
            return ""
        lines = ["【可委托的专家】", "你可以通过 delegate_task(role=..., task=...) 委托以下专家："]
        for key, r in experts:
            lines.append(f"  {key}: {r.get('expertise', [])}")
        lines.append("选择专家时，根据任务类型匹配最合适的 role。")
        return "\n".join(lines)

# @link:block FnConfigPromptsComposerBuildSupervisorTable_373744 = Structure
    def _build_supervisor_table(self) -> str:
        roles = self._merged_roles()
        sups = [(k, r) for k, r in roles.items() if r.get("tier") == "supervisor"]
        if not sups:
            return ""
        lines = ["【可委托的主管】", "你可以通过 delegate_task(role=..., task=...) 委托以下主管："]
        for key, r in sups:
            lines.append(f"  {key}: {r.get('expertise', [])}")
        lines.append("根据任务类型选择最合适的主管。")
        return "\n".join(lines)

# @link:block FnConfigPromptsComposerBuildToolSection_6b8a70 = Structure
    def _build_tool_section(self, req: PromptRequest) -> str:
        base = self._base
        rules = base.get("tool_rules", {})
        common = rules.get("common", [])
        tier_rules = rules.get(req.tier, [])
        lines = ["【工具调用规则】"]
        for r in common:
            lines.append(f"- {r}")
        for r in tier_rules:
            lines.append(f"- {r}")
        return "\n".join(lines)

    # @link:block Composer_BuildValues = Think
    def _build_values_section(self, *, tools_enabled: bool = True) -> str:
        base = self._base
        values = base.get("values", {})
        core = values.get("core", [])
        behavior = values.get("behavior", [])

        parts = []
        if core:
            lines = ["【核心价值观约束 - 必须遵守】"]
            for i, r in enumerate(core, 1):
                lines.append(f"{i}. {r}")
            parts.append("\n".join(lines))
        if behavior:
            filtered = behavior if tools_enabled else [r for r in behavior if "tools_search" not in str(r)]
            lines = ["【行为准则 - 必须遵循】"]
            for i, r in enumerate(filtered, 1):
                lines.append(f"{i}. {r}")
            parts.append("\n".join(lines))
        return "\n\n".join(parts)

    # @link:block Composer_Reload = Guard
    def reload(self):
        self._loader.reload()
