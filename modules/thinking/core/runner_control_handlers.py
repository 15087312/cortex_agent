"""
ModelRunner 控制工具处理器 Mixin

从 model_runner.py 拆出，专职负责角色/人设管理、委托查询/继续/检查、上下文范围读取与工具自限。
"""
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Dict, List

from utils.logger import setup_logger

logger = setup_logger("model_runner")


class RunnerControlHandlersMixin:
    """ModelRunner 的控制工具处理器集合（通过 Mixin 混入 ModelRunner）。"""

    if TYPE_CHECKING:
        _return_to_session_id: str
        _task_id: str
        identity: Any
        model_id: str
        session_id: str
        tier: str
        def _visible_tool_whitelist(self) -> List[str]: ...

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
            logger.warning(f"[_resolve_role_tier] 读取动态身份表失败 (role={role}): {_swallowed_err}")
        try:
            from config.prompts.loader import get_loader
            builtin = ((get_loader().load("roles") or {}).get("roles") or {}).get(role) or {}
            return str(builtin.get("tier") or "").lower()
        except Exception as _swallowed_err:
            logger.warning(f"[_resolve_role_tier] 读取内置角色表失败 (role={role}): {_swallowed_err}")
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
        from config.settings import settings as _cfg
        builtin_roles = ((get_loader().load("roles") or {}).get("roles") or {})
        norm_role = role.lower().replace("-", "_")
        builtin_norm = {
            str(k).lower().replace("-", "_")
            for k in builtin_roles
        } | {
            str(v.get("role") or "").lower().replace("-", "_")
            for v in builtin_roles.values()
            if isinstance(v, dict) and v.get("role")
        } | {
            str(v.get("name") or "").strip().lower()
            for v in builtin_roles.values()
            if isinstance(v, dict) and v.get("name")
        }
        if role in builtin_roles or norm_role in builtin_norm:
            return f"【创建角色失败】角色「{role}」与内置角色冲突（含别名），请换一个名字。"
        try:
            existing_custom = _cfg.get_custom_agents() or []
        except Exception as _exc:
            logger.warning(
                "[_handle_create_agent] 读取已有自定义角色失败 (role=%s): %s",
                role,
                _exc,
                exc_info=True,
            )
            return f"【创建角色失败】读取已有自定义角色失败: {_exc}"
        for ca in existing_custom:
            ca_role = str(ca.get("role") or "").strip()
            ca_norm = ca_role.lower().replace("-", "_")
            if ca_role and (ca_role == role or ca_norm == norm_role):
                return f"【创建角色失败】自定义角色「{ca_role}」已存在，请勿覆盖（如需调整请走受权修改流程）。"

        personality = str(args.get("personality") or "").strip()
        speaking_style = str(args.get("speaking_style") or "").strip()
        expertise = args.get("expertise") or []
        if isinstance(expertise, str):
            expertise = [s.strip() for s in expertise.split(",") if s.strip()]
        elif not isinstance(expertise, list):
            expertise = []

        # 可选：从内置模板继承默认值（人格/风格/擅长/模型）；禁止主管借高权限模板继承 reserved model_id
        model_id = str(args.get("model_id") or "").strip()
        tpl_key = str(args.get("template_key") or "").strip()
        if tpl_key:
            from modules.thinking import identity as id_mod
            try:
                resolved = id_mod.resolve_template_key(tpl_key) if hasattr(id_mod, "resolve_template_key") else tpl_key
                tpl = id_mod.ModelIdentity.from_template(resolved)
                tpl_tier = str(getattr(tpl, "tier", "") or "").lower()
                if caller == "supervisor" and tpl_tier in ("large", "supervisor"):
                    return f"【创建角色被拒绝】主管不得继承高层级模板「{resolved}」。"
                personality = personality or str(getattr(tpl, "personality", "") or "")
                speaking_style = speaking_style or str(getattr(tpl, "speaking_style", "") or "")
                if not expertise:
                    expertise = list(getattr(tpl, "expertise", []) or [])
                if not (caller == "supervisor" and tpl_tier in ("large", "supervisor")):
                    model_id = model_id or str(getattr(tpl, "model_id", "") or "")
            except Exception as e:
                logger.warning(f"[_handle_create_agent] 模板继承失败 (template_key={tpl_key}): {e}")

        reserved_mids = {
            str(v.get("model_id") or "").strip()
            for v in builtin_roles.values()
            if isinstance(v, dict) and v.get("model_id")
        }
        if model_id and model_id in reserved_mids and role not in builtin_roles:
            return f"【创建角色被拒绝】model_id「{model_id}」为内置保留标识，禁止复用。"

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
            logger.warning(f"[_handle_create_agent] 持久化自定义角色失败 (role={role}): {e}", exc_info=True)
            return f"【创建角色失败】持久化失败: {e}"

        # 运行期身份表立即生效（set_custom_agent 已让缓存失效，这里注册动态身份）
        runtime_sync_warn = ""
        try:
            from modules.thinking import identity as id_mod
            id_mod.register_dynamic_identity(role, {
                "name": name, "tier": tier, "role": role,
                "model_id": model_id, "personality": personality,
                "speaking_style": speaking_style or "自然",
                "expertise": expertise, "weaknesses": [], "tool_whitelist": [],
            })
        except Exception as e:
            logger.warning(f"[_handle_create_agent] 动态身份注册失败 (role={role}): {e}", exc_info=True)
            runtime_sync_warn = "\n⚠️ 注意：运行期动态身份注册失败，可能需要重新加载后方可委托。"

        logger.info(f"[ModelRunner] create_agent: role={role}, tier={tier}, caller={caller}")
        return (
            f"【创建角色成功】角色「{role}」({name}) 已创建，层级={tier}，model_id={model_id}。"
            f"现在可通过 delegate_task(role=\"{role}\", task=..., wait_seconds=120) 委托任务。"
            f"{runtime_sync_warn}"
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

        # 防止主管/专家通过 update_persona 持久化写入 system_override 抹除安全规则、只读模式与验收义务
        if caller != "large" and system_override is not None:
            return "【修改人设被拒绝】仅总指挥或系统设置可修改 system_override，防止绕过安全与验收规则。"

        try:
            from config.settings import settings
            settings.set_persona_and_override(role, persona, system_override)
        except Exception as e:
            logger.warning(f"[_handle_update_persona] 持久化人设失败 (role={role}): {e}", exc_info=True)
            return f"【修改人设失败】持久化失败: {e}"

        # 自定义角色的运行期身份同步更新，下一轮 prompt 无需重启
        runtime_sync_warn = ""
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
            logger.warning(f"[_handle_update_persona] 动态身份同步失败 (role={role}): {e}", exc_info=True)
            runtime_sync_warn = "（注意：运行期动态身份同步失败，可能需要重新加载后生效）"

        logger.info(f"[ModelRunner] update_persona: role={role}, caller={caller}")
        hint = "（已恢复默认人设）" if not persona.strip() else ""
        return f"【人设已更新】角色「{role}」的人设已保存，下一轮对话生效。{hint}{runtime_sync_warn}"

# @link:block FnModulesThinkingCoreModelRunnerHandleQueryDelegation_1ba276 = Structure
    async def _handle_query_delegation(self, args: Dict[str, Any]) -> str:
        """query_delegation：查看委托进度 + 截取上下文（context_limit 必填）"""
        try:
            did = str(args.get("delegation_id", "") or "").strip()
            raw_limit = args.get("context_limit")
            limit: int
            if raw_limit is None or raw_limit == "":
                limit = 0
            else:
                try:
                    limit = int(raw_limit)
                except (TypeError, ValueError):
                    limit = 0
            if limit:
                limit = max(100, min(3000, limit))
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
                lock = getattr(bb, "_lock", None)
                delegations = getattr(bb, "delegations", None)
                if isinstance(delegations, Mapping):
                    if lock is not None and hasattr(lock, "__enter__") and hasattr(lock, "__exit__"):
                        with lock:
                            existing = list(delegations.keys())
                    else:
                        existing = list(delegations.keys())
                hint = "、".join(existing[:10]) if existing else "（无）"
                return f"【未找到委托】delegation_id={did} 不存在。当前黑板委托：{hint}"
            if chain:
                chain_txt = " → ".join(
                    f"{d.get('delegation_id')}({d.get('status')})" for d in chain
                )
                text += f"\n委托链: {chain_txt}"
            return text
        except Exception as e:
            logger.warning(f"[ModelRunner] query_delegation 异常 (非致命): {e}", exc_info=True)
            return f"【查询异常】{e}"

# @link:block FnModulesThinkingCoreModelRunnerHandleResumeDelegation_d9cea3 = Structure
    async def _handle_resume_delegation(self, args: Dict[str, Any]) -> str:
        """resume_delegation：从断点继续一个委托

        未传 return_to_model_id 时默认返回原委托者（委托链记录的 return_to/caller）。
        会透传 resume_from_delegation_id 让新启动的下级自动加载原委托保存的 ReAct 断点记忆，
        并将原委托标记为 superseded、将新委托登记到 thinker._pending_delegations 以便自动挂起等待。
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
                wait_seconds = max(1, min(600, int(wait_seconds))) if wait_seconds else 300
            except (TypeError, ValueError):
                wait_seconds = 300
            if not did:
                return "【继续失败】缺少 delegation_id 参数。"
            bb = getattr(self, "blackboard", None)
            if bb is None or not hasattr(bb, "get_delegation"):
                return "【继续失败】当前上下文无黑板委托记录。"
            d = bb.get_delegation(did)
            if not d:
                return f"【继续失败】未找到委托 {did}。"
            # 归属与层级校验：防越权接管他人委托或伪造 return_to_model_id 劫持回传结果
            caller_tier = str(
                getattr(getattr(self, "identity", None), "tier", "")
                or getattr(self, "tier", "")
                or ""
            ).strip().lower()
            if caller_tier == "expert":
                return "【继续被拒绝】专家无权续跑委托。"
            d_session = str(d.get("return_to_session_id") or d.get("session_id") or "").strip()
            if d_session and self.session_id and d_session != self.session_id:
                return f"【继续被拒绝】不得跨会话续跑委托 {did}。"
            orig_caller = str(d.get("caller_model_id") or "").strip()
            orig_return_to = str(d.get("return_to_model_id") or "").strip()
            orig_target_owner = orig_return_to or orig_caller or self.model_id
            if caller_tier != "large":
                if self.model_id not in (orig_caller, orig_return_to):
                    return f"【继续被拒绝】主管仅可续跑自己名下的委托（{did} 归属 {orig_caller or orig_return_to}）。"
                if return_to and return_to not in (self.model_id, orig_target_owner):
                    return f"【继续被拒绝】主管不得将委托 {did} 的回传目标改派为无关模型（{return_to}）。"
            role = d.get("role", "")
            if not role:
                return f"【继续失败】委托 {did} 缺少目标角色。"
            # 默认返回原委托者（委托链记录的 return_to，其次 caller）
            final_return_to = return_to or orig_target_owner
            final_task = new_task or d.get("task") or ""
            _meta_workdir = (d.get("metadata") or {}).get("workdir", "") if isinstance(d.get("metadata"), dict) else ""
            _workdir = str(d.get("workdir", "") or _meta_workdir or getattr(self, "workdir", "") or "").strip()
            has_checkpoint = bool(
                hasattr(bb, "get_resume_checkpoint") and bb.get_resume_checkpoint(did)
            )
            origin_tid = str(
                d.get("origin_task_id")
                or getattr(self, "_origin_task_id", "")
                or getattr(self, "_task_id", "")
                or ""
            ).strip()
            from modules.thinking.core.delegation_budget import get_session_budget
            _budget = get_session_budget(getattr(self, "session_id", ""))
            origin_tid = _budget.root_for_delegation(did) or origin_tid
            _reservation, _b_err = _budget.reserve(
                origin_tid, is_rework_or_resume=True, count=1
            )
            if not _reservation:
                return f"【预算已耗尽】{_b_err}。禁止继续续跑，请基于已有结果如实汇总并收口。"

            request = DelegationRequest(
                role=role,
                task=final_task,
                session_id=self.session_id,
                caller_model_id=self.model_id,
                caller_tier=self.tier,
                return_to_model_id=final_return_to,
                return_to_session_id=self._return_to_session_id,
                task_id=getattr(self, "_origin_task_id", "") or getattr(self, "_task_id", ""),
                wait_seconds=wait_seconds,
                workdir=_workdir,
                metadata={
                    "parent_delegation_id": d.get("parent_delegation_id", "") or getattr(self, "_delegation_id", ""),
                    "origin_task_id": origin_tid,
                    "resume_from_delegation_id": did,
                    "project_id": getattr(self, "project_id", "default"),
                    "workdir": _workdir,
                },
            )
            request.budget_reservation = _reservation
            try:
                dlg_result = await ProbeDelegationAdapter().delegate(request)
            except Exception:
                _budget.cancel_unsent(_reservation)
                raise
            if not dlg_result.success:
                _budget.cancel_unsent(_reservation)
                return f"【继续失败】{dlg_result.error}"
            new_probe = dlg_result.metadata.get("probe_id", "")
            target_tier = dlg_result.metadata.get("target_tier", "")
            # 更新原委托链：标记已被续跑替代，避免旧失败状态持续误导总指挥
            if hasattr(bb, "update_delegation_status"):
                bb.update_delegation_status(
                    did,
                    "superseded",
                    metadata={"resumed_by": new_probe},
                )
            if hasattr(bb, "update_delegation_progress"):
                bb.update_delegation_progress(
                    did,
                    progress=f"已被 {self.model_id} 断点续跑，新委托 {new_probe}",
                    status="superseded",
                )
            # 在黑板登记新委托链节点（含 resumed_from 元数据）
            if hasattr(self, "_record_delegation_chain"):
                self._record_delegation_chain(
                    role=role,
                    task=final_task,
                    probe_id=new_probe,
                    origin_task_id=origin_tid,
                    target_tier=target_tier,
                    wait_seconds=wait_seconds,
                )
                if new_probe and hasattr(bb, "update_delegation_status"):
                    bb.update_delegation_status(
                        new_probe,
                        "running",
                        metadata={"resumed_from": did, "has_resume_checkpoint": has_checkpoint},
                    )
            # 若结果返回给当前调用方，登记到 thinker._pending_delegations 以便自动挂起等待下级完成
            if final_return_to == self.model_id:
                thinker = getattr(self, "_thinker", None)
                if thinker is not None and hasattr(thinker, "record_delegation"):
                    thinker.record_delegation(role, final_task, dlg_result)
                self._status = "waiting_delegation"
                self._status_detail = f"续跑 {role}"
            if hasattr(bb, "persist"):
                bb.persist()
            cp_note = "已携带上一次断点记忆（已完成工具结果与推理）" if has_checkpoint else "未找到消息断点，将基于黑板上下文继续"
            logger.info(
                f"[ModelRunner] 继续委托: {did} → {role} (return_to={final_return_to}, new_probe={new_probe}, checkpoint={has_checkpoint})"
            )
            return (
                f"【已继续委托】{did} → 续跑「{role}」，新委托 {new_probe}（{cp_note}）。\n"
                f"结果将返回: {final_return_to}\n"
                f"指令: {final_task[:200]}"
            )
        except Exception as e:
            logger.warning(f"[ModelRunner] resume_delegation 异常 (非致命): {e}", exc_info=True)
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
            except (TypeError, ValueError):
                limit = 20
            try:
                max_len = int(args.get("max_len", 500) or 500)
                max_len = max(100, min(2000, max_len))
            except (TypeError, ValueError):
                max_len = 500
            if not did:
                return "【查询失败】缺少 delegation_id 参数。"

            bb = getattr(self, "blackboard", None)
            if bb is None or not hasattr(bb, "get_delegation"):
                return "【查询失败】当前上下文无黑板委托记录。"
            d = bb.get_delegation(did)
            if not d:
                # 回退查询上一轮落库黑板快照，支持跨轮追问上一轮委托过程
                try:
                    from modules.database.blackboard_repo import load_latest_blackboard
                    prev_snap = load_latest_blackboard(
                        self.session_id,
                        exclude_blackboard_id=getattr(bb, "blackboard_id", ""),
                    )
                    prev_delegs = (prev_snap or {}).get("delegations") or {}
                    if did in prev_delegs:
                        pd = prev_delegs[did]
                        p_target = pd.get("target_model_id") or pd.get("role", "")
                        p_parts = [
                            f"【上一轮委托 {did}】状态={pd.get('status')} 角色={pd.get('role')} target_model={p_target}"
                        ]
                        if pd.get("task"):
                            p_parts.append(f"任务: {pd['task']}")
                        p_resp = (pd.get("metadata") or {}).get("response") or (pd.get("metadata") or {}).get("result") or ""
                        if p_resp:
                            p_parts.append(f"返回结果: {p_resp}")
                        p_entries = [
                            e for e in ((prev_snap or {}).get("dialog_entries") or [])
                            if e.get("model_id") == p_target
                        ][-limit:]
                        if p_entries:
                            p_lines = []
                            for e in p_entries:
                                c = str(e.get("content", ""))
                                if len(c) > max_len:
                                    c = c[:max_len] + "...[截断]"
                                p_lines.append(f"[{e.get('type', '?')} 轮{e.get('round', 0)} {e.get('model_id', '')}] {c}")
                            p_parts.append("【上一轮执行过程】\n" + "\n".join(p_lines))
                        return "\n".join(p_parts)
                except Exception as _prev_err:
                    logger.warning(f"[inspect_delegation] 读取上一轮黑板失败 (delegation_id={did}): {_prev_err}")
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
                logger.warning(f"[inspect_delegation] 状态查询失败 (delegation_id={did}): {_e}")

            # 从黑板读取该模型的具体过程（思考/回复/对话）
            process_lines = []
            if bb and target and hasattr(bb, "read_dialog_by_model"):
                entries = bb.read_dialog_by_model(target, limit=limit)
                if not entries and callable(getattr(bb, "read_dialog", None)):
                    # 可能 target_model_id 尚未落库，回退按 role 匹配 tier 过滤
                    try:
                        entries = [e for e in bb.read_dialog(limit=500)
                                   if e.get("tier") == d.get("tier") and e.get("model_id") == target]
                        entries = entries[-limit:]
                    except Exception as _e:
                        logger.warning(f"[inspect_delegation] 回退读取黑板对话失败 (delegation_id={did}): {_e}", exc_info=True)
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
            logger.warning(f"[ModelRunner] inspect_delegation 异常 (非致命): {e}", exc_info=True)
            return f"【查询异常】{e}"

# @link:block FnModulesThinkingCoreModelRunnerHandleReadContext_2cb8a4 = Structure
    async def _handle_read_context(self, args: Dict[str, Any]) -> str:
        """read_context：读取黑板指定轮次范围的对话记忆，并设置后续默认读取范围"""
        try:
            try:
                round_start = int(args.get("round_start", 0) or 0)
            except (TypeError, ValueError):
                round_start = 0
            try:
                round_end = int(args.get("round_end", 0) or 0)
            except (TypeError, ValueError):
                round_end = 0
            try:
                limit = int(args.get("context_limit", 3000) or 3000)
                limit = max(500, min(10000, limit))
            except (TypeError, ValueError):
                limit = 3000
            bb = getattr(self, "blackboard", None)
            if bb is None or not hasattr(bb, "read_dialog"):
                return "【读取失败】当前上下文无黑板。"
            # 记录范围供后续上下文构建使用
            self._dialog_round_start = round_start
            self._dialog_round_end = round_end
            dialog = bb.read_dialog(round_start=round_start, round_end=round_end)
            has_non_user = any(e.get("tier") != "user" for e in dialog)
            if not dialog or (round_start == 0 and round_end == 0 and not has_non_user):
                # 当前新黑板尚无团队记录时，回退读取上一轮持久化黑板快照
                try:
                    from modules.database.blackboard_repo import load_latest_blackboard
                    prev_snap = load_latest_blackboard(
                        self.session_id,
                        exclude_blackboard_id=getattr(bb, "blackboard_id", ""),
                    )
                    if prev_snap:
                        prev_parts = []
                        prev_goal = str(prev_snap.get("goal") or "").strip()
                        if prev_goal:
                            prev_parts.append(f"上一轮目标: {prev_goal}")
                        prev_entries = (prev_snap.get("dialog_entries") or [])[-30:]
                        if prev_entries:
                            p_lines = [
                                f"[轮{e.get('round', 0)} {e.get('type', 'thought')} {e.get('model_id', '')}] {e.get('content', '')}"
                                for e in prev_entries
                                if str(e.get("content", "") or "").strip()
                            ]
                            if p_lines:
                                prev_parts.append("【上一轮对话记录】\n" + "\n".join(p_lines))
                        prev_findings = prev_snap.get("expert_findings") or {}
                        if prev_findings:
                            f_lines = [
                                f"- [{f.get('role', '?')}] {f.get('content', '')}"
                                for f in list(prev_findings.values())[-10:]
                                if isinstance(f, dict) and str(f.get("content", "") or "").strip()
                            ]
                            if f_lines:
                                prev_parts.append("【上一轮专家发现】\n" + "\n".join(f_lines))
                        prev_obs = [
                            o for o in (prev_snap.get("observations") or [])
                            if isinstance(o, dict) and o.get("tier") == "expert" and str(o.get("content", "") or "").strip()
                        ][-10:]
                        if prev_obs:
                            prev_parts.append(
                                "【上一轮专家分析结果】\n" + "\n\n".join(str(o.get("content", "")).strip() for o in prev_obs)
                            )
                        if prev_parts:
                            prev_text = "\n\n".join(prev_parts)
                            if len(prev_text) > limit:
                                prev_text = prev_text[:limit] + f"...[已截断，共{len(prev_text)}字符]"
                            return f"【上一轮黑板记录】\n{prev_text}"
                except Exception as _prev_err:
                    logger.warning(f"[read_context] 读取上一轮黑板快照失败 (session_id={self.session_id}): {_prev_err}")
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
            logger.warning(f"[ModelRunner] read_context 异常 (非致命): {e}", exc_info=True)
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
            logger.warning(f"[ModelRunner] narrow_my_tools 异常 (非致命): {e}", exc_info=True)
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

    # ── 连续角色实例工具（树状归属隔离：只能操作自己创建的实例）──

    def _can_manage_target_tier(self, target_tier: str) -> bool:
        caller = self._caller_tier()
        if caller == "large":
            return target_tier in ("supervisor", "expert")
        if caller == "supervisor":
            return target_tier == "expert"
        return False

    async def _dispatch_instance_task(
        self,
        *,
        inst: Dict[str, Any],
        task: str,
        wait_seconds: int,
        workdir: str = "",
        resume_from_delegation_id: str = "",
        msg_kind: str = "task",
    ) -> tuple[bool, str, str]:
        """向连续实例派发/续跑任务：记录专属对话框 + 通过 DelegationPort 唤醒同 instance_id。"""
        from modules.database.agent_instance_repo import append_message, update_instance
        from modules.thinking.core.delegation_port import (
            DelegationRequest,
            ProbeDelegationAdapter,
            resolve_workdir,
        )

        inst_id = inst["instance_id"]
        role = inst.get("role") or inst.get("template_key", "")
        display_name = inst.get("display_name") or inst_id
        _wd = resolve_workdir(workdir, getattr(self, "workdir", "") or "")
        origin_tid = str(getattr(self, "_origin_task_id", "") or getattr(self, "_task_id", "") or "").strip()
        is_rework = bool(resume_from_delegation_id or msg_kind == "resume")
        from modules.thinking.core.delegation_budget import get_session_budget
        _budget = get_session_budget(getattr(self, "session_id", ""))
        if resume_from_delegation_id:
            origin_tid = _budget.root_for_delegation(resume_from_delegation_id) or origin_tid
        previous_session = inst.get("last_session_id") or inst.get("session_id")
        if is_rework and previous_session and previous_session != self.session_id:
            import sqlite3
            from infra.memory_scope import build_canonical_owner_id
            from infra.tool_manager.service_registry import get_capability

            factory = get_capability("collab_store")
            try:
                if not factory or not resume_from_delegation_id:
                    return False, "", "缺少跨会话交接证据"
                original = factory().handoff_task(
                    workspace=_wd, project_id=getattr(self, "project_id", "default"),
                    partner_id=build_canonical_owner_id(inst.get("tier", ""), inst_id),
                    delegation_id=resume_from_delegation_id, responsibility=role,
                )
                if not original or original != (_budget.root_for_delegation(resume_from_delegation_id) or original):
                    return False, "", "请先核实当前职责和原交接要求"
                origin_tid = original
            except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
                logger.warning("跨会话交接核实失败 (%s)", type(exc).__name__)
                return False, "", "无法核实跨会话交接"
        _reservation, _b_err = _budget.reserve(
            origin_tid, is_rework_or_resume=is_rework, count=1
        )
        if not _reservation:
            return False, "", f"【预算已耗尽】{_b_err}"

        meta: Dict[str, Any] = {
            "parent_delegation_id": getattr(self, "_delegation_id", ""),
            "origin_task_id": origin_tid,
            "instance_id": inst_id,
            "project_id": getattr(self, "project_id", "default"),
            "display_name": display_name,
            "workdir": _wd,
        }
        if resume_from_delegation_id:
            meta["resume_from_delegation_id"] = resume_from_delegation_id

        request = DelegationRequest(
            role=role,
            task=task,
            session_id=self.session_id,
            caller_model_id=self.model_id,
            caller_tier=self.tier,
            return_to_model_id=self.model_id,
            return_to_session_id=self._return_to_session_id,
            task_id=getattr(self, "_task_id", ""),
            wait_seconds=wait_seconds,
            workdir=_wd,
            metadata=meta,
        )
        request.budget_reservation = _reservation
        try:
            dlg_result = await ProbeDelegationAdapter().delegate(request)
        except Exception:
            _budget.cancel_unsent(_reservation)
            raise
        if not dlg_result.success:
            _budget.cancel_unsent(_reservation)
            return False, "", dlg_result.error or "派发失败"

        probe_id = dlg_result.metadata.get("probe_id", "")
        target_tier = dlg_result.metadata.get("target_tier", inst.get("tier", "expert"))
        caller_model_name = str(getattr(self.identity, "model_name", "") or "").strip()
        append_message(
            session_id=self.session_id,
            instance_id=inst_id,
            sender_id=self.model_id,
            recipient_id=inst_id,
            sender_role=self._caller_role(),
            recipient_role=str(inst.get("role_id") or role),
            model_name=caller_model_name,
            task_id=origin_tid,
            direction="in",
            kind=msg_kind,
            content=task,
            delegation_id=probe_id,
        )
        update_instance(
            inst_id,
            status="running",
            last_task=task[:500],
            last_delegation_id=probe_id,
            last_session_id=self.session_id,
        )
        if hasattr(self, "_record_delegation_chain"):
            self._record_delegation_chain(
                role=role,
                task=f"[{display_name}] {task}",
                probe_id=probe_id,
                origin_task_id=origin_tid,
                target_tier=target_tier,
                wait_seconds=wait_seconds,
            )
        thinker = getattr(self, "_thinker", None)
        if thinker is not None and hasattr(thinker, "record_delegation"):
            thinker.record_delegation(display_name, task, dlg_result)
        self._status = "waiting_delegation"
        self._status_detail = f"等待 {display_name}"
        return True, probe_id, ""

    async def _handle_spawn_agent(self, args: Dict[str, Any]) -> str:
        """spawn_agent：从角色模板创建 1~5 个持久化连续实例（自动中文编号）。"""
        caller = self._caller_tier()
        if caller not in ("large", "supervisor"):
            return "【创建实例被拒绝】专家无权创建下级实例。"
        template_key = str(args.get("template_key", "") or "").strip()
        if not template_key:
            return "【创建实例失败】缺少 template_key 参数。"
        try:
            count = max(1, min(5, int(args.get("count") or 1)))
        except (TypeError, ValueError):
            count = 1
        custom_name = str(args.get("display_name", "") or "").strip()
        initial_task = str(args.get("task", "") or "").strip()
        workdir = str(args.get("workdir", "") or "").strip()
        try:
            wait_seconds = max(1, min(600, int(args.get("wait_seconds") or 300)))
        except (TypeError, ValueError):
            wait_seconds = 300

        import re as _re
        from modules.database.agent_instance_repo import create_instance
        from modules.thinking.core.delegation_port import _resolve_role
        from modules.thinking.identity import get_identities

        resolved = _resolve_role(template_key)
        if resolved is None:
            return f"【创建实例失败】未知角色模板「{template_key}」。"
        target_tier, canonical_key = resolved
        if not self._can_manage_target_tier(target_tier):
            return (
                f"【创建实例被拒绝】当前层级（{caller}）无权创建 {target_tier} 级别实例「{canonical_key}」。"
            )
        tpl = get_identities().get(canonical_key) or {}
        base_name = str(tpl.get("name") or canonical_key).strip()
        base_model_id = str(tpl.get("model_id") or canonical_key).strip()
        base_prefix = _re.sub(r"_\d{3}$", "", base_model_id) or canonical_key
        role = str(tpl.get("role") or canonical_key).strip()
        tpl_model_name = str(tpl.get("model_name") or "").strip()
        persistence_scope = str(args.get("persistence_scope") or "persistent").strip().lower()
        if persistence_scope not in ("persistent", "session"):
            persistence_scope = "persistent"

        created: List[Dict[str, Any]] = []
        for _ in range(count):
            inst = create_instance(
                session_id=self.session_id,
                template_key=canonical_key,
                tier=target_tier,
                role=role,
                role_id=role,
                model_name=tpl_model_name,
                base_name=base_name,
                base_prefix=base_prefix,
                created_by=self.model_id,
                created_by_role=self._caller_role(),
                persistence_scope=persistence_scope,
                display_name=custom_name if count == 1 else "",
            )
            created.append(inst)

        if count == 1 and initial_task:
            inst = created[0]
            ok, probe_id, err = await self._dispatch_instance_task(
                inst=inst,
                task=initial_task,
                wait_seconds=wait_seconds,
                workdir=workdir,
                msg_kind="task",
            )
            if not ok:
                return f"【实例已创建但启动失败】{inst['display_name']} ({inst['instance_id']}): {err}"
            return (
                f"【已创建并启动实例】{inst['display_name']} (instance_id={inst['instance_id']}, "
                f"template={canonical_key}, delegation_id={probe_id})\n"
                f"已派发初始任务并等待结果返回。"
            )

        lines = [f"【已创建 {len(created)} 个连续实例（归属 {self.model_id}）】"]
        for inst in created:
            lines.append(
                f"- {inst['display_name']} (instance_id={inst['instance_id']}, template={canonical_key}, status=idle)"
            )
        lines.append("可通过 talk_to_agent(instance_id=..., message=..., mode='task') 派发任务或对话。")
        return "\n".join(lines)

    async def _handle_list_agents(self, args: Dict[str, Any]) -> str:
        """list_agents：列出当前调用者名下创建的连续实例（默认包含跨会话 persistent 实例）。"""
        from modules.database.agent_instance_repo import count_messages, list_instances

        template_key = str(args.get("template_key", "") or "").strip()
        include_archived = bool(args.get("include_archived", False))
        scope = str(args.get("scope", "all") or "all").strip().lower()
        cross_session = scope != "current_session"
        instances = list_instances(
            self.session_id,
            created_by=self.model_id,
            created_by_role=self._caller_role(),
            template_key=template_key,
            include_archived=include_archived,
            cross_session=cross_session,
        )
        if not instances:
            return "【名下暂无实例】你尚未创建任何连续角色实例，可调用 spawn_agent(template_key=..., count=...) 创建。"

        live_by_id: Dict[str, Dict[str, Any]] = {}
        mgr = getattr(self, "manager", None)
        if mgr and hasattr(mgr, "list_runners"):
            try:
                for r in mgr.list_runners():
                    live_by_id[str(r.get("model_id", ""))] = r
            except (AttributeError, TypeError, RuntimeError) as _exc:
                logger.warning("[runner_control_handlers] 列举在线 runner 跳过: %s", _exc)

        lines = [f"【你名下的连续实例（共 {len(instances)} 个）】"]
        for inst in instances:
            iid = inst["instance_id"]
            live = live_by_id.get(iid)
            status = live.get("status") if live else inst["status"]
            msg_cnt = count_messages(iid, session_id=self.session_id, cross_session=cross_session)
            cp_tag = " [有断点可 resume_agent]" if inst.get("has_resume_checkpoint") else ""
            model_tag = f", model={inst['model_name']}" if inst.get("model_name") else ""
            task_preview = f" | 最近任务: {inst['last_task'][:60]}" if inst.get("last_task") else ""
            lines.append(
                f"- {inst['display_name']} (instance_id={iid}, role={inst.get('role_id') or inst['template_key']}"
                f"{model_tag}, status={status}, 消息={msg_cnt}){cp_tag}{task_preview}"
            )
        return "\n".join(lines)

    async def _handle_talk_to_agent(self, args: Dict[str, Any]) -> str:
        """talk_to_agent：与自己创建的实例对话/派活/留笔记（硬校验树状归属，支持跨会话延续）。"""
        from modules.database.agent_instance_repo import append_message, check_ownership

        inst_id = str(args.get("instance_id", "") or "").strip()
        message = str(args.get("message", "") or "").strip()
        mode = str(args.get("mode", "task") or "task").strip().lower()
        workdir = str(args.get("workdir", "") or "").strip()
        try:
            wait_seconds = max(1, min(600, int(args.get("wait_seconds") or 300)))
        except (TypeError, ValueError):
            wait_seconds = 300

        if not inst_id or not message:
            return "【对话失败】缺少 instance_id 或 message 参数。"
        allowed, inst, err = check_ownership(
            inst_id,
            self.model_id,
            session_id=self.session_id,
            caller_role=self._caller_role(),
            cross_session=True,
        )
        if not allowed or inst is None:
            return f"【拒绝访问】{err}"

        display_name = inst["display_name"]
        origin_tid = str(getattr(self, "_origin_task_id", "") or getattr(self, "_task_id", "") or "").strip()
        if mode == "note":
            append_message(
                session_id=self.session_id,
                instance_id=inst_id,
                sender_id=self.model_id,
                recipient_id=inst_id,
                sender_role=self._caller_role(),
                recipient_role=str(inst.get("role_id") or inst.get("role") or ""),
                model_name=str(getattr(self.identity, "model_name", "") or "").strip(),
                task_id=origin_tid,
                direction="in",
                kind="note",
                content=message,
            )
            mgr = getattr(self, "manager", None)
            if mgr and hasattr(mgr, "get_active_runners") and inst_id in mgr.get_active_runners():
                try:
                    from modules.thinking.communication.addressing import runner_bus_addr
                    from modules.thinking.communication.interface import (
                        Message,
                        MessageType,
                        get_message_bus_port,
                    )
                    bus = get_message_bus_port()
                    await bus.send(Message(
                        msg_type=MessageType.SYSTEM,
                        sender=self.model_id,
                        recipient=runner_bus_addr(inst_id, self.session_id),
                        content={"action": "new_message", "content": f"【来自上级的便签】{message}"},
                    ))
                except Exception as _bus_err:
                    logger.warning(f"[talk_to_agent] 投递便签至活跃实例跳过 (inst_id={inst_id}): {_bus_err}")
            return f"【已留言给 {display_name}】({inst_id}) 已写入其专属对话框，供其参考。"

        mgr = getattr(self, "manager", None)
        if mgr and hasattr(mgr, "get_active_runners") and inst_id in mgr.get_active_runners():
            return (
                f"【实例正在运行】{display_name} ({inst_id}) 当前仍在执行上一任务。"
                f"如需补充提醒请改用 mode='note'，或等待其返回结果后再派发新任务。"
            )

        ok, probe_id, dispatch_err = await self._dispatch_instance_task(
            inst=inst,
            task=message,
            wait_seconds=wait_seconds,
            workdir=workdir,
            msg_kind="task",
        )
        if not ok:
            return f"【唤醒失败】{display_name} ({inst_id}): {dispatch_err}"
        return (
            f"【已唤醒 {display_name}】({inst_id}, delegation_id={probe_id})\n"
            f"已将消息写入其专属对话框，对方会带着历史对话与长期记忆继续处理，等待结果返回。"
        )

    async def _handle_inspect_agent(self, args: Dict[str, Any]) -> str:
        """inspect_agent：查看自己名下实例的专属对话框历史、状态与断点情况。"""
        from modules.database.agent_instance_repo import check_ownership, get_messages

        inst_id = str(args.get("instance_id", "") or "").strip()
        if not inst_id:
            return "【查询失败】缺少 instance_id 参数。"
        try:
            limit = max(1, min(50, int(args.get("limit") or 20)))
        except (TypeError, ValueError):
            limit = 20
        try:
            max_len = max(100, min(2000, int(args.get("max_len") or 600)))
        except (TypeError, ValueError):
            max_len = 600

        allowed, inst, err = check_ownership(
            inst_id,
            self.model_id,
            session_id=self.session_id,
            caller_role=self._caller_role(),
            cross_session=True,
        )
        if not allowed or inst is None:
            return f"【拒绝访问】{err}"

        parts = [
            f"【实例 {inst['display_name']} ({inst_id})】"
            f"角色={inst.get('role_id') or inst['template_key']} | "
            f"底层模型={inst.get('model_name') or '默认'} | "
            f"状态={inst['status']} | 断点={'有' if inst.get('has_resume_checkpoint') else '无'}"
        ]
        if inst.get("last_task"):
            parts.append(f"最近任务: {inst['last_task'][:300]}")
        if inst.get("last_summary"):
            parts.append(f"最近结论: {inst['last_summary'][:300]}")

        msgs = get_messages(inst_id, session_id=self.session_id, cross_session=True, limit=limit)
        if not msgs:
            parts.append("【专属对话框】暂无消息记录。")
        else:
            lines = []
            for m in msgs:
                arrow = "上级→" if m.get("direction") == "in" else ("←实例" if m.get("direction") == "out" else "系统")
                txt = str(m.get("content", ""))
                if len(txt) > max_len:
                    txt = txt[:max_len] + "...[截断]"
                meta_tags = [t for t in (m.get("session_id"), m.get("task_id"), m.get("model_name")) if t]
                tag_suffix = f" ({' | '.join(meta_tags)})" if meta_tags else ""
                lines.append(f"[{arrow} {m.get('kind', 'chat')}{tag_suffix}] {txt}")
            parts.append("【专属对话框】\n" + "\n".join(lines))
        return "\n".join(parts)

    async def _handle_resume_agent(self, args: Dict[str, Any]) -> str:
        """resume_agent：从断点记忆与专属对话框记忆续跑自己名下失败/中断的实例。"""
        from modules.database.agent_instance_repo import check_ownership

        inst_id = str(args.get("instance_id", "") or "").strip()
        instruction = str(args.get("instruction", "") or "").strip()
        try:
            wait_seconds = max(1, min(600, int(args.get("wait_seconds") or 300)))
        except (TypeError, ValueError):
            wait_seconds = 300

        if not inst_id:
            return "【续跑失败】缺少 instance_id 参数。"
        allowed, inst, err = check_ownership(
            inst_id,
            self.model_id,
            session_id=self.session_id,
            caller_role=self._caller_role(),
            cross_session=True,
        )
        if not allowed or inst is None:
            return f"【拒绝访问】{err}"

        mgr = getattr(self, "manager", None)
        if mgr is not None and hasattr(mgr, "get_active_runners"):
            try:
                if inst_id in (mgr.get_active_runners() or {}):
                    return f"【续跑被拒绝】{inst['display_name']} ({inst_id}) 仍在运行中，请勿并发重复拉起；如需补充指示请使用 talk_to_agent。"
            except Exception as _exc:
                logger.warning(
                    "[_handle_resume_agent] 检查活跃实例失败 (inst_id=%s): %s",
                    inst_id,
                    _exc,
                    exc_info=True,
                )
                return f"【续跑失败】无法确认实例活跃状态，请稍后重试: {_exc}"

        resume_did = str(inst.get("last_delegation_id") or "").strip()
        task_text = instruction or str(inst.get("last_task") or "").strip() or "从中断处继续完成任务"
        ok, probe_id, dispatch_err = await self._dispatch_instance_task(
            inst=inst,
            task=task_text,
            wait_seconds=wait_seconds,
            resume_from_delegation_id=resume_did,
            msg_kind="resume",
        )
        if not ok:
            return f"【续跑失败】{inst['display_name']} ({inst_id}): {dispatch_err}"
        return (
            f"【已从断点续跑 {inst['display_name']}】({inst_id}, "
            f"原委托={resume_did or '无'}, 新委托={probe_id})\n"
            f"已携带专属对话框历史与断点记忆继续执行，等待结果返回。"
        )

