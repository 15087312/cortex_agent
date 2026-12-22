"""
ModelRunner 控制工具处理器 Mixin

从 model_runner.py 拆出，专职负责角色/人设管理、委托查询/继续/检查、上下文范围读取与工具自限。
"""
from typing import Any, Dict

from utils.logger import setup_logger

logger = setup_logger("model_runner")


class RunnerControlHandlersMixin:
    """ModelRunner 的控制工具处理器集合（通过 Mixin 混入 ModelRunner）。"""

# @link:block FnModulesThinkingCoreModelRunnerCallerTier_870e26 = Structure
    def _caller_tier(self) -> str:
        tier = getattr(self.identity, "tier", "") or getattr(self, "tier", "")
        return str(tier or "").strip().lower()

# @link:block FnModulesThinkingCoreModelRunnerCallerRole_d75336 = Structure
    def _caller_role(self) -> str:
        role = getattr(self.identity, "role", "") or getattr(self, "model_id", "")
        return str(role or "").strip()

# @link:block FnModulesThinkingCoreModelRunnerResolveRoleTier_30f0ac = Structure
    @staticmethod
    def _resolve_role_tier(role: str) -> str:
        """解析角色层级：动态/自定义身份优先，其次内置 roles.yaml。"""
        try:
            from modules.thinking.identity import get_identities
            info = get_identities().get(role) or {}
            tier = str(info.get("tier") or "").lower()
            if tier:
                return tier
        except Exception as _swallowed_err:
            logger.debug(f"[_resolve_role_tier] ignored Exception: {_swallowed_err}")
        try:
            from config.prompts.loader import get_loader
            builtin = ((get_loader().load("roles") or {}).get("roles") or {}).get(role) or {}
            return str(builtin.get("tier") or "").lower()
        except Exception as _swallowed_err:
            logger.debug(f"[_resolve_role_tier] ignored Exception: {_swallowed_err}")
        return ""

# @link:block FnModulesThinkingCoreModelRunnerHandleCreateAgent_1f6400 = Structure
    def _handle_create_agent(self, args: Dict[str, Any]) -> str:
        """create_agent：按 tier 权限创建持久化自定义角色。"""
        role = str(args.get("role") or "").strip()
        if not role:
            return "【创建角色失败】缺少必填参数 role"
        tier = str(args.get("tier") or "expert").strip().lower()
        if tier not in ("large", "supervisor", "expert"):
            return "【创建角色失败】tier 必须是 large / supervisor / expert"

        caller = self._caller_tier()
        if caller not in ("large", "supervisor"):
            return "【创建角色被拒绝】只有总指挥和主管可以创建角色；专家不可调用此工具。"
        if caller == "supervisor" and tier != "expert":
            return "【创建角色被拒绝】主管只能创建专家，不能创建总指挥或主管。"

        from config.prompts.loader import get_loader
        builtin_roles = ((get_loader().load("roles") or {}).get("roles") or {})
        if role in builtin_roles:
            return f"【创建角色失败】角色「{role}」与内置角色冲突，请换一个名字。"

        personality = str(args.get("personality") or "").strip()
        speaking_style = str(args.get("speaking_style") or "").strip()
        expertise = args.get("expertise") or []
        if isinstance(expertise, str):
            expertise = [s.strip() for s in expertise.split(",") if s.strip()]
        elif not isinstance(expertise, list):
            expertise = []

        # 可选：从内置模板继承默认值（人格/风格/擅长/模型）
        model_id = str(args.get("model_id") or "").strip()
        tpl_key = str(args.get("template_key") or "").strip()
        if tpl_key:
            from modules.thinking import identity as id_mod
            try:
                resolved = id_mod.resolve_template_key(tpl_key) if hasattr(id_mod, "resolve_template_key") else tpl_key
                tpl = id_mod.ModelIdentity.from_template(resolved)
                personality = personality or str(getattr(tpl, "personality", "") or "")
                speaking_style = speaking_style or str(getattr(tpl, "speaking_style", "") or "")
                if not expertise:
                    expertise = list(getattr(tpl, "expertise", []) or [])
                model_id = model_id or str(getattr(tpl, "model_id", "") or "")
            except Exception as e:
                logger.debug(f"[_handle_create_agent] 模板继承失败: {e}")

        responsibilities = str(args.get("responsibilities") or "").strip()
        if responsibilities:
            personality = f"{personality}\n职责：{responsibilities}".strip()
        personality = personality or f"你是{role}。"
        name = str(args.get("name") or role).strip()
        model_id = model_id or f"{role}_001"

        agent_data = {
            "role": role,
            "name": name,
            "tier": tier,
            "personality": personality,
            "speaking_style": speaking_style or "自然",
            "expertise": expertise,
            "model_id": model_id,
        }
        try:
            from config.settings import settings
            settings.set_custom_agent(role, agent_data)
            # 总指挥层只能有一个激活：新角色激活时停用同层其他 agent
            if tier == "large":
                settings.deactivate_and_set_active(role, "large", builtin_roles, True)
        except Exception as e:
            return f"【创建角色失败】持久化失败: {e}"

        # 运行期身份表立即生效（set_custom_agent 已让缓存失效，这里注册动态身份）
        try:
            from modules.thinking import identity as id_mod
            id_mod.register_dynamic_identity(role, {
                "name": name, "tier": tier, "role": role,
                "model_id": model_id, "personality": personality,
                "speaking_style": speaking_style or "自然",
                "expertise": expertise, "weaknesses": [], "tool_whitelist": [],
            })
        except Exception as e:
            logger.debug(f"[_handle_create_agent] 动态身份注册失败: {e}")

        logger.info(f"[ModelRunner] create_agent: role={role}, tier={tier}, caller={caller}")
        return (
            f"【创建角色成功】角色「{role}」({name}) 已创建，层级={tier}，model_id={model_id}。"
            f"现在可通过 delegate_task(role=\"{role}\", task=..., wait_seconds=120) 委托任务。"
        )

# @link:block FnModulesThinkingCoreModelRunnerHandleUpdatePersona_3d41ef = Structure
    def _handle_update_persona(self, args: Dict[str, Any]) -> str:
        """update_persona：按 tier 权限修改角色人设。"""
        role = str(args.get("role") or "").strip()
        if not role:
            return "【修改人设失败】缺少必填参数 role"
        persona = str(args.get("persona", args.get("value", "")) or "")
        system_override = args.get("system_override")
        target_tier = self._resolve_role_tier(role)
        caller = self._caller_tier()
        caller_role = self._caller_role()
        own_model_id = str(getattr(self, "model_id", "") or "").strip()
        # 主管/专家可能只知道自己的 model_id（如 supervisor_code_001 / code_writer_001），
        # 这里映射到规范 role，避免"只能改自己"因名字不匹配被误拒。
        if not target_tier and role and role == own_model_id and caller_role:
            role = caller_role
            target_tier = self._resolve_role_tier(role) or caller
        if not target_tier:
            return f"【修改人设失败】角色「{role}」不存在"

        if caller == "expert":
            if role != caller_role:
                return "【修改人设被拒绝】专家只能修改自己的人设。"
        elif caller == "supervisor":
            # 主管可改专家的人设，也可改自己的人设；
            # 但不可改总指挥或其他主管（目标必须解析为自身的 supervisor 角色）
            is_self = role == caller_role and target_tier == caller
            if target_tier != "expert" and not is_self:
                return "【修改人设被拒绝】主管只能修改专家或自己的人设。"
        elif caller == "large":
            pass
        else:
            return "【修改人设被拒绝】当前角色无权修改人设。"

        try:
            from config.settings import settings
            settings.set_persona_and_override(role, persona, system_override)
        except Exception as e:
            return f"【修改人设失败】持久化失败: {e}"

        # 自定义角色的运行期身份同步更新，下一轮 prompt 无需重启
        try:
            from config.settings import settings as _cfg
            custom_roles = {str(a.get("role") or "") for a in _cfg.get_custom_agents()}
            if role in custom_roles:
                from modules.thinking import identity as id_mod
                ident = id_mod.get_identities().get(role)
                if ident:
                    id_mod.register_dynamic_identity(
                        role, {**ident, "personality": persona or str(ident.get("personality") or "")},
                    )
        except Exception as e:
            logger.debug(f"[_handle_update_persona] 动态身份同步失败: {e}")

        logger.info(f"[ModelRunner] update_persona: role={role}, caller={caller}")
        hint = "（已恢复默认人设）" if not persona.strip() else ""
        return f"【人设已更新】角色「{role}」的人设已保存，下一轮对话生效。{hint}"

# @link:block FnModulesThinkingCoreModelRunnerHandleQueryDelegation_1ba276 = Structure
    async def _handle_query_delegation(self, args: Dict[str, Any]) -> str:
        """query_delegation：查看委托进度 + 截取上下文（context_limit 必填）"""
        try:
            did = str(args.get("delegation_id", "") or "").strip()
            raw_limit = args.get("context_limit")
            try:
                limit = int(raw_limit) if raw_limit not in (None, "") else 0
                if limit:
                    limit = max(100, min(3000, limit))
            except Exception:
                limit = 0
            if not did:
                return "【查询失败】缺少 delegation_id 参数。"
            if not limit:
                return "【查询失败】缺少 context_limit 参数（必须指定上下文截取长度，范围 100-3000）。"
            bb = getattr(self, "blackboard", None)
            if bb is None or not hasattr(bb, "build_delegation_context"):
                return "【查询失败】当前上下文无黑板委托记录。"
            text = bb.build_delegation_context(did, limit)
            chain = bb.get_delegation_chain(did)
            if not text:
                # 列出当前所有委托供参考
                existing = []
                try:
                    with bb._lock:
                        existing = list(bb.delegations.keys())
                except Exception as _swallowed_err:
                    logger.debug(f"[_handle_query_delegation] ignored Exception: {_swallowed_err}")
                hint = "、".join(existing[:10]) if existing else "（无）"
                return f"【未找到委托】delegation_id={did} 不存在。当前黑板委托：{hint}"
            if chain:
                chain_txt = " → ".join(
                    f"{d.get('delegation_id')}({d.get('status')})" for d in chain
                )
                text += f"\n委托链: {chain_txt}"
            return text
        except Exception as e:
            logger.debug(f"[ModelRunner] query_delegation 异常 (非致命): {e}")
            return f"【查询异常】{e}"

# @link:block FnModulesThinkingCoreModelRunnerHandleResumeDelegation_d9cea3 = Structure
    async def _handle_resume_delegation(self, args: Dict[str, Any]) -> str:
        """resume_delegation：继续一个委托

        未传 return_to_model_id 时默认返回原委托者（委托链记录的 return_to/caller）。
        """
        try:
            from modules.thinking.core.delegation_port import (
                ProbeDelegationAdapter, DelegationRequest,
            )
            did = str(args.get("delegation_id", "") or "").strip()
            new_task = str(args.get("task", "") or "").strip()
            return_to = str(args.get("return_to_model_id", "") or "").strip()
            wait_seconds = args.get("wait_seconds")
            try:
                wait_seconds = max(1, min(600, int(wait_seconds))) if wait_seconds else None
            except Exception:
                wait_seconds = None
            if not did:
                return "【继续失败】缺少 delegation_id 参数。"
            bb = getattr(self, "blackboard", None)
            if bb is None or not hasattr(bb, "get_delegation"):
                return "【继续失败】当前上下文无黑板委托记录。"
            d = bb.get_delegation(did)
            if not d:
                return f"【继续失败】未找到委托 {did}。"
            role = d.get("role", "")
            if not role:
                return f"【继续失败】委托 {did} 缺少目标角色。"
            # 默认返回原委托者（委托链记录的 return_to，其次 caller）
            final_return_to = return_to or d.get("return_to_model_id") or d.get("caller_model_id") or self.model_id
            final_task = new_task or d.get("task") or ""
            request = DelegationRequest(
                role=role,
                task=final_task,
                session_id=self.session_id,
                caller_model_id=self.model_id,
                caller_tier=self.tier,
                return_to_model_id=final_return_to,
                return_to_session_id=self._return_to_session_id,
                task_id=getattr(self, "_origin_task_id", "") or self._task_id,
                wait_seconds=wait_seconds,
                workdir=str(d.get("workdir", "") or getattr(self, "workdir", "") or "").strip(),
                metadata={
                    "parent_delegation_id": d.get("parent_delegation_id", "") or getattr(self, "_delegation_id", ""),
                    "origin_task_id": d.get("origin_task_id", "") or getattr(self, "_origin_task_id", "") or self._task_id,
                    "workdir": str(d.get("workdir", "") or getattr(self, "workdir", "") or "").strip(),
                },
            )
            dlg_result = await ProbeDelegationAdapter().delegate(request)
            if not dlg_result.success:
                return f"【继续失败】{dlg_result.error}"
            new_probe = dlg_result.metadata.get("probe_id", "")
            # 更新原委托链：标记继续中 + 记录新委托
            if hasattr(bb, "update_delegation_progress"):
                bb.update_delegation_progress(
                    did,
                    progress=f"已被 {self.model_id} 继续，新委托 {new_probe}",
                    status="running",
                )
            if hasattr(bb, "persist"):
                bb.persist()
            logger.info(
                f"[ModelRunner] 继续委托: {did} → {role} (return_to={final_return_to}, new_probe={new_probe})"
            )
            return (
                f"【已继续委托】{did} → 重新委派「{role}」，新委托 {new_probe}。\n"
                f"结果将返回: {final_return_to}\n"
                f"指令: {final_task[:200]}"
            )
        except Exception as e:
            logger.debug(f"[ModelRunner] resume_delegation 异常 (非致命): {e}")
            return f"【继续异常】{e}"

# @link:block FnModulesThinkingCoreModelRunnerHandleInspectDelegation_f6ac97 = Structure
    async def _handle_inspect_delegation(self, args: Dict[str, Any]) -> str:
        """inspect_delegation：深入查看某委托下级的【具体执行过程】——思考/工具结果/回复。

        通过委托定位 target_model_id，再从黑板按该 model_id 过滤对话记录，
        让上级能看到下级究竟做了什么（而非仅 query_delegation 的状态摘要）。
        """
        try:
            did = str(args.get("delegation_id", "") or "").strip()
            try:
                limit = int(args.get("limit", 20) or 20)
                limit = max(1, min(50, limit))
            except Exception:
                limit = 20
            try:
                max_len = int(args.get("max_len", 500) or 500)
                max_len = max(100, min(2000, max_len))
            except Exception:
                max_len = 500
            if not did:
                return "【查询失败】缺少 delegation_id 参数。"

            bb = getattr(self, "blackboard", None)
            if bb is None or not hasattr(bb, "get_delegation"):
                return "【查询失败】当前上下文无黑板委托记录。"
            d = bb.get_delegation(did)
            if not d:
                return f"【未找到委托】delegation_id={did} 不存在。"
            target = d.get("target_model_id") or d.get("role", "")

            # 先给委托概览
            parts = [f"【委托 {did}】状态={d.get('status')} 角色={d.get('role')} target_model={target}"]
            if d.get("status") == "failed" or d.get("error"):
                parts.append(f"❌ 失败原因: {d.get('error') or '（未记录，可查下方执行过程）'}")
            if d.get("task"):
                parts.append(f"任务: {d['task']}")

            # 实时 runner 状态 + 失败详情（让上级看到下级是否仍在运行/已失败）
            try:
                mgr = getattr(self, "manager", None)
                runners = mgr.list_runners() if mgr and hasattr(mgr, "list_runners") else []
                live = [r for r in runners if r.get("model_id") == target or r.get("role") == d.get("role")]
                if live:
                    for r in live[:3]:
                        parts.append(
                            f"【实时状态】{r.get('model_id', target)} "
                            f"状态={r.get('status')} 详情={r.get('status_detail', '')} "
                            f"轮次={r.get('round', 0)}"
                        )
                elif d.get("status") in ("failed", "error"):
                    parts.append(f"【实时状态】下级 runner 已结束，失败原因: {d.get('error', '未知')}")
                else:
                    parts.append("【实时状态】未找到正在运行的下级 runner（可能已结束或尚未启动）。")
            except Exception as _e:
                logger.debug(f"[inspect_delegation] 状态查询失败: {_e}")

            # 从黑板读取该模型的具体过程（思考/回复/对话）
            process_lines = []
            if bb and target and hasattr(bb, "read_dialog_by_model"):
                entries = bb.read_dialog_by_model(target, limit=limit)
                if not entries:
                    # 可能 target_model_id 尚未落库，回退按 role 匹配 tier 过滤
                    try:
                        entries = [e for e in bb.read_dialog(limit=500)
                                   if e.get("tier") == d.get("tier") and e.get("model_id") == target]
                        entries = entries[-limit:]
                    except Exception:
                        entries = []
                for e in entries:
                    et = e.get("type", "?")
                    m = e.get("model_id", "")
                    r = e.get("round", 0)
                    content = str(e.get("content", ""))
                    if len(content) > max_len:
                        content = content[:max_len] + "...[截断]"
                    process_lines.append(f"[{et} 轮{r} {m}] {content}")
            if process_lines:
                parts.append("【执行过程】\n" + "\n".join(process_lines))
            else:
                parts.append("【执行过程】该委托暂无黑板上记录到的思考/回复（可能尚未开始或未写板）。")
            return "\n".join(parts)
        except Exception as e:
            logger.debug(f"[ModelRunner] inspect_delegation 异常 (非致命): {e}")
            return f"【查询异常】{e}"

# @link:block FnModulesThinkingCoreModelRunnerHandleReadContext_2cb8a4 = Structure
    async def _handle_read_context(self, args: Dict[str, Any]) -> str:
        """read_context：读取黑板指定轮次范围的对话记忆，并设置后续默认读取范围"""
        try:
            try:
                round_start = int(args.get("round_start", 0) or 0)
            except Exception:
                round_start = 0
            try:
                round_end = int(args.get("round_end", 0) or 0)
            except Exception:
                round_end = 0
            try:
                limit = int(args.get("context_limit", 3000) or 3000)
                limit = max(500, min(10000, limit))
            except Exception:
                limit = 3000
            bb = getattr(self, "blackboard", None)
            if bb is None or not hasattr(bb, "read_dialog"):
                return "【读取失败】当前上下文无黑板。"
            # 记录范围供后续上下文构建使用
            self._dialog_round_start = round_start
            self._dialog_round_end = round_end
            dialog = bb.read_dialog(round_start=round_start, round_end=round_end)
            if not dialog:
                return f"【无对话记录】轮次范围 {round_start}~{round_end} 无记录。"
            lines = []
            for e in dialog:
                r = e.get("round", 0)
                t = e.get("type", "thought")
                m = e.get("model_id", "")
                content = str(e.get("content", ""))
                lines.append(f"[轮{r} {t} {m}] {content}")
            text = "\n".join(lines)
            if len(text) > limit:
                text = text[:limit] + f"...[已截断，共{len(text)}字符]"
            return f"【对话记录 轮{round_start}~{round_end}】\n{text}"
        except Exception as e:
            logger.debug(f"[ModelRunner] read_context 异常 (非致命): {e}")
            return f"【读取异常】{e}"

# @link:block FnModulesThinkingCoreModelRunnerHandleNarrowMyTools_12821a = Structure
    def _handle_narrow_my_tools(self, args: Dict[str, Any]) -> str:
        """narrow_my_tools：AI 自限本轮可见工具（只能减不能加）。"""
        try:
            keep = args.get("keep_only") or []
            if not isinstance(keep, list) or not keep:
                return "【收窄失败】keep_only 必须是非空工具名列表。"
            requested = [str(t).strip() for t in keep if str(t).strip()]
            if not requested:
                return "【收窄失败】keep_only 为空，至少保留 1 个工具。"
            # 用户设置为最高标准：取当前未收窄时的全量可见
            prev = getattr(self, "_narrowed_tools", None)
            self._narrowed_tools = None
            try:
                base = self._visible_tool_whitelist()
            finally:
                self._narrowed_tools = prev
            base_set = set(base)
            requested_set = set(requested)
            ignored = sorted(requested_set - base_set)
            effective = sorted(requested_set & base_set)
            if not effective:
                return (
                    "【收窄失败】你申请的工具全部超出用户允许范围，已忽略。"
                    f"超出部分：{', '.join(ignored) if ignored else '（无）'}。"
                    f"当前用户允许：{', '.join(sorted(base_set))[:500]}"
                )
            self._narrowed_tools = set(effective)
            try:
                from infra.security_gate import set_ai_narrowed_tools as _set_narrowed
                _set_narrowed(self.model_id, set(effective), self.session_id, self._task_id)
            except Exception as e:
                logger.warning(f"[ModelRunner] 自限登记失败: {e}")
                return f"【收窄异常】登记失败: {e}"
            msg = f"【已收窄】本轮可见工具 → {', '.join(effective)}。"
            if ignored:
                msg += f"超出用户范围已自动忽略：{', '.join(ignored)}（只能减不能加）。"
            return msg
        except Exception as e:
            logger.debug(f"[ModelRunner] narrow_my_tools 异常 (非致命): {e}")
            return f"【收窄异常】{e}"

# @link:block FnModulesThinkingCoreModelRunnerHandleResetMyTools_441f0e = Structure
    def _handle_reset_my_tools(self) -> str:
        """reset_my_tools：恢复到用户设置的默认值。"""
        self._narrowed_tools = None
        try:
            from infra.security_gate import set_ai_narrowed_tools as _set_narrowed
            _set_narrowed(self.model_id, None, self.session_id, self._task_id)
        except Exception as e:
            logger.warning(f"[ModelRunner] 自限恢复失败: {e}")
        try:
            base = self._visible_tool_whitelist()
            return f"【已恢复】可见工具回到用户设置默认值，共 {len(base)} 个。"
        except Exception as e:
            logger.warning(f"[ModelRunner] 可见工具读取失败: {e}")
            return "【已恢复】可见工具回到用户设置默认值。"
