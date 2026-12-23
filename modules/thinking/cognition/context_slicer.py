"""
上下文切片器 — 为每个 tier 生成定制化上下文

替代 SharedDialog.format_for_model() 的全量读取。

核心思想：
- Large 看到：完整的目标 + 计划 + 所有发现
- Supervisor 看到：具体的任务描述 + 目标背景 + 工具列表
- Expert 看到：具体的执行步骤 + 工具状态 + 最近5条历史

这样每个 Agent 的 prompt 都是精心裁剪的，不会淹没在无关信息中。
"""

from typing import Any, Dict, List, Optional
from .blackboard import CognitiveBlackboard
from utils.logger import setup_logger

logger = setup_logger("context_slicer")


class ContextSlicer:
    """上下文切片器 — 为不同 tier 生成定制化上下文

    round_start/round_end 控制黑板对话读取的轮次范围（默认近 10 轮，
    可由工具调用参数自行决定读取 x 轮到 y 轮）。
    """

# @link:block FnModulesThinkingCognitionContextSlicerSliceForLarge_b2c7e6 = Structure
    def slice_for_large(
        self,
        bb: CognitiveBlackboard,
        round_start: int = 0,
        round_end: int = 0,
        active_runners: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """
        为 Large 模型生成上下文

        包含：
        - 系统级观察（委托引导、专家引导等）
        - 目标
        - 当前计划
        - 最近的风险
        - 委托状态
        - 专家发现
        - 用户最新输入
        - 对话记录（按轮次范围）
        """
        parts = []

        # 对话记录（按轮次范围，默认近 10 轮）
        dialog = bb.read_dialog(round_start=round_start, round_end=round_end)
        if dialog:
            dlg_text = self._format_dialog(dialog)
            parts.append(f"【对话记录】\n{dlg_text}")

        # 对话历史已由 _build_system_prompt_for_mode 前置到 system prompt
        # 此处只收集系统观察（委托引导、良知引导等）
        system_observations = [
            o for o in bb.observations
            if o.tier == "system"
            and o.metadata.get("context_type") != "conversation_history"
        ]
        if system_observations:
            obs_text = "\n\n".join(o.content for o in system_observations[-5:])
            parts.append(obs_text)

        # 1. 目标
        if bb.goal:
            parts.append(f"【总体目标】\n{bb.goal}")

        # 2. 当前计划
        if bb.current_plan:
            plan_text = self._format_plan(bb.current_plan)
            parts.append(f"【当前计划】\n{plan_text}")

        # 3. 最近的风险
        if bb.risks:
            risk_text = self._format_risks(bb.risks)
            parts.append(f"【风险摘要】\n{risk_text}")

        # 3.5 当前活跃执行者（防止总指挥在主管/专家仍在运行时误判提前终止）
        live_sub_runners = self._filter_live_runners(active_runners, exclude_tiers=("large",))
        if live_sub_runners:
            active_text = self._format_active_runners(live_sub_runners)
            parts.append(
                f"【当前活跃执行者（仍在运行中）】\n{active_text}\n"
                "⚠️ 注意：以上下级执行者仍在运行中，请勿仅凭历史失败记录提前停止任务或仓促下结论。"
            )

        # 4. 委托状态
        if bb.delegations:
            dlg_status = self._format_delegations(bb.delegations)
            parts.append(f"【委托状态】\n{dlg_status}")

        # 5. 专家发现
        seen_team_texts = set()
        if bb.expert_findings:
            findings_text = self._format_findings(bb.expert_findings)
            parts.append(f"【专家发现】\n{findings_text}")
            for f in bb.expert_findings.values():
                fc = f.get("content", "") if isinstance(f, dict) else getattr(f, "content", "")
                if str(fc or "").strip():
                    seen_team_texts.add(str(fc).strip())

        # 6. 专家分析观察（写入 blackboard.observations 且 tier=='expert' 的结果）
        expert_observations = [
            o for o in bb.observations
            if getattr(o, "tier", "") == "expert"
            and str(getattr(o, "content", "") or "").strip()
            and not (
                live_sub_runners
                and (
                    (isinstance(getattr(o, "metadata", None), dict) and o.metadata.get("failed"))
                    or "[模型调用失败:" in str(getattr(o, "content", ""))
                )
            )
        ][-10:]
        if expert_observations:
            exp_obs_text = "\n\n".join(
                str(o.content).strip() for o in expert_observations
            )
            parts.append(f"【专家分析结果】\n{exp_obs_text}")
            for o in expert_observations:
                seen_team_texts.add(str(o.content).strip())

        # 7. 本轮团队协作记录（独立于【对话记录】，多轮原生 tool-chat 去重时不会被误删）
        if dialog:
            team_entries = [
                e for e in dialog
                if e.get("tier") in ("supervisor", "expert")
                and str(e.get("content", "") or "").strip()
                and str(e.get("content", "")).strip() not in seen_team_texts
            ]
            if team_entries:
                # 保留全部主管/专家最终回复 + 最近 5 条过程思考，按原时间顺序输出
                thought_indices = [
                    idx for idx, e in enumerate(team_entries)
                    if e.get("type") != "response"
                ]
                keep_thought_idx = set(thought_indices[-5:])
                selected_team = [
                    e for idx, e in enumerate(team_entries)
                    if e.get("type") == "response" or idx in keep_thought_idx
                ]
                if selected_team:
                    parts.append(f"【团队协作记录】\n{self._format_dialog(selected_team)}")

        return "\n\n".join(parts)

# @link:block FnModulesThinkingCognitionContextSlicerSliceForSupervisor_fea5a4 = Structure
    def slice_for_supervisor(
        self,
        bb: CognitiveBlackboard,
        delegation_id: Optional[str] = None,
        round_start: int = 0,
        round_end: int = 0,
        active_runners: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """
        为 Supervisor 模型生成上下文

        包含：
        - 具体的任务描述
        - 背景目标
        - 活跃专家与委托状态
        - 可用工具
        """
        parts = []

        # 对话记录（按轮次范围，默认近 10 轮）
        dialog = bb.read_dialog(round_start=round_start, round_end=round_end)
        if dialog:
            dlg_text = self._format_dialog(dialog)
            parts.append(f"【对话记录】\n{dlg_text}")

        # 任务描述
        if delegation_id and delegation_id in bb.delegations:
            delegation = bb.delegations[delegation_id]
            parts.append(f"【任务】\n{delegation.task}")
            if delegation.metadata.get("context"):
                parts.append(f"【任务背景】\n{delegation.metadata['context']}")

        # 目标背景
        if bb.goal:
            parts.append(f"【总体目标】\n{bb.goal}")

        # 活跃专家与委托状态（便于主管判断续跑或等待）
        live_experts = self._filter_live_runners(active_runners, exclude_tiers=("large", "supervisor"))
        if live_experts:
            parts.append(f"【当前活跃执行者（仍在运行中）】\n{self._format_active_runners(live_experts)}")

        if bb.delegations:
            parts.append(f"【委托状态】\n{self._format_delegations(bb.delegations)}")

        # 专家发现与专家分析结果（供主管汇总反馈给总指挥）
        if bb.expert_findings:
            findings_text = self._format_findings(bb.expert_findings)
            parts.append(f"【专家发现】\n{findings_text}")

        expert_observations = [
            o for o in bb.observations
            if getattr(o, "tier", "") == "expert"
            and str(getattr(o, "content", "") or "").strip()
            and not (
                live_experts
                and (
                    (isinstance(getattr(o, "metadata", None), dict) and o.metadata.get("failed"))
                    or "[模型调用失败:" in str(getattr(o, "content", ""))
                )
            )
        ][-10:]
        if expert_observations:
            exp_obs_text = "\n\n".join(
                str(o.content).strip() for o in expert_observations
            )
            parts.append(f"【专家分析结果】\n{exp_obs_text}")

        # 工具列表
        if bb.runtime_state.get("available_tools"):
            tools = bb.runtime_state["available_tools"]
            tool_text = self._format_tools(tools)
            parts.append(f"【可用工具】\n{tool_text}")

        return "\n\n".join(parts)

# @link:block FnModulesThinkingCognitionContextSlicerSliceForExpert_2238ac = Structure
    def slice_for_expert(
        self,
        bb: CognitiveBlackboard,
        task_description: str = "",
        cursor: int = 0,
        round_start: int = 0,
        round_end: int = 0,
    ) -> str:
        """
        为 Expert 模型生成上下文

        包含：
        - 具体执行步骤
        - 当前工具状态
        - 最近5条执行历史
        """
        parts = []

        # 对话记录（按轮次范围，默认近 10 轮）
        dialog = bb.read_dialog(round_start=round_start, round_end=round_end)
        if dialog:
            dlg_text = self._format_dialog(dialog)
            parts.append(f"【对话记录】\n{dlg_text}")

        # 执行任务
        if task_description:
            parts.append(f"【执行任务】\n{task_description}")
        elif bb.current_plan:
            task_text = self._format_plan(bb.current_plan)
            parts.append(f"【执行步骤】\n{task_text}")

        # 工具状态
        if bb.runtime_state:
            state_text = self._format_runtime_state(bb.runtime_state)
            parts.append(f"【工具状态】\n{state_text}")

        # 执行历史
        recent_obs = bb.get_observations_since(cursor)[-5:] if cursor >= 0 else bb.observations[-5:]
        if recent_obs:
            history_text = self._format_observations(recent_obs)
            parts.append(f"【执行历史】\n{history_text}")

        return "\n\n".join(parts)

    # ── 格式化辅助方法 ──

# @link:block FnModulesThinkingCognitionContextSlicerFormatDialog_eeb56d = Structure
    def _format_dialog(self, dialog: List[Dict[str, Any]]) -> str:
        """格式化对话记录（按轮次）"""
        lines = []
        for e in dialog:
            r = e.get("round", 0)
            t = e.get("type", "thought")
            m = e.get("model_id", "")
            content = str(e.get("content", ""))
            lines.append(f"[轮{r} {t} {m}] {content}")
        return "\n".join(lines) if lines else "(无对话)"

# @link:block FnModulesThinkingCognitionContextSlicerFormatPlan_30fd9c = Structure
    def _format_plan(self, plan: List[Dict[str, Any]]) -> str:
        """格式化计划步骤"""
        lines = []
        for i, step in enumerate(plan, 1):
            step_str = str(step.get("description", step))
            lines.append(f"{i}. {step_str}")
        return "\n".join(lines) if lines else "(无计划)"

    def _filter_live_runners(
        self,
        active_runners: Optional[List[Dict[str, Any]]],
        exclude_tiers: tuple = ("large",),
    ) -> List[Dict[str, Any]]:
        """筛选仍在运行/等待中的下级执行者"""
        if not active_runners:
            return []
        live = []
        for r in active_runners:
            if not isinstance(r, dict):
                continue
            tier = str(r.get("tier", "") or "")
            status = str(r.get("status", "") or "")
            if tier in exclude_tiers:
                continue
            if status in ("stopped", "completed", "error", "failed"):
                continue
            live.append(r)
        return live

    def _format_active_runners(self, runners: List[Dict[str, Any]]) -> str:
        """格式化当前仍在运行中的执行者"""
        lines = []
        for r in runners:
            mid = r.get("model_id", "?")
            tier = r.get("tier", "?")
            status = r.get("status", "?")
            did = r.get("delegation_id", "")
            extra = f", delegation_id={did}" if did else ""
            lines.append(f"- {mid} (tier={tier}, status={status}{extra})")
        return "\n".join(lines) if lines else "(无活跃执行者)"

# @link:block FnModulesThinkingCognitionContextSlicerFormatDelegations_688dd1 = Structure
    def _format_delegations(self, delegations: Dict[str, Any]) -> str:
        """格式化委托状态"""
        lines = []
        for dlg_id, dlg in delegations.items():
            if isinstance(dlg, dict):
                status = dlg.get("status", "?")
                role = dlg.get("role", "?")
                task = dlg.get("task", "?")
                target = dlg.get("target_model_id", "") or ""
                progress = dlg.get("progress", "") or ""
                meta = dlg.get("metadata", {}) or {}
            else:
                status = dlg.status
                role = dlg.role
                task = dlg.task
                target = getattr(dlg, "target_model_id", "") or ""
                progress = getattr(dlg, "progress", "") or ""
                meta = getattr(dlg, "metadata", {}) or {}
            head = f"- [{status}] {role}: {task}"
            parts_line = [head]
            id_meta = f"id={dlg_id}" + (f", target={target}" if target else "")
            parts_line.append(f"({id_meta})")
            if status == "superseded" and meta.get("resumed_by"):
                parts_line.append(f"[已由 {meta['resumed_by']} 续跑]")
            elif status == "failed" and meta.get("has_resume_checkpoint"):
                parts_line.append("[保留有断点，可用 resume_delegation 续跑]")
            if progress:
                parts_line.append(f"| 最新进展: {str(progress)[:160]}")
            lines.append(" ".join(parts_line))
        return "\n".join(lines) if lines else "(无委托)"

# @link:block FnModulesThinkingCognitionContextSlicerFormatRisks_910994 = Structure
    def _format_risks(self, risks: List[Dict[str, Any]]) -> str:
        """格式化风险"""
        lines = []
        for risk in risks:
            severity = risk.get("severity", "medium")
            description = risk.get("description", "未知风险")
            lines.append(f"- 【{severity}】{description}")
        return "\n".join(lines) if lines else "(无风险)"

# @link:block FnModulesThinkingCognitionContextSlicerFormatFindings_db688f = Structure
    def _format_findings(self, findings: Dict[str, Any]) -> str:
        """格式化专家发现"""
        lines = []
        for finding_id, finding in list(findings.items())[-10:]:  # 保留最近10条
            role = finding.get("role", "?") if isinstance(finding, dict) else finding.role
            content = finding.get("content", "?") if isinstance(finding, dict) else finding.content
            lines.append(f"- [{role}] {content}")
        return "\n".join(lines) if lines else "(无发现)"

# @link:block FnModulesThinkingCognitionContextSlicerFormatTools_1d814e = Structure
    def _format_tools(self, tools: Dict[str, Any]) -> str:
        """格式化工具列表"""
        lines = []
        for tool_name, tool_info in list(tools.items())[:5]:  # 只显示前5个
            lines.append(f"- {tool_name}")
        return "\n".join(lines) if lines else "(无工具)"

# @link:block FnModulesThinkingCognitionContextSlicerFormatRuntimeState_472fe2 = Structure
    def _format_runtime_state(self, state: Dict[str, Any]) -> str:
        """格式化运行时状态"""
        lines = []
        for key, value in state.items():
            if key == "available_tools":
                continue  # 单独处理
            lines.append(f"- {key}: {value}")
        return "\n".join(lines) if lines else "(无状态)"

# @link:block FnModulesThinkingCognitionContextSlicerFormatObservations_c2eb69 = Structure
    def _format_observations(self, observations: List[Any]) -> str:
        """格式化观察结果"""
        lines = []
        for obs in observations[-5:]:  # 最近5条
            tier = obs.tier if hasattr(obs, "tier") else obs.get("tier", "?")
            content = obs.content if hasattr(obs, "content") else obs.get("content", "?")
            lines.append(f"- [{tier}] {content}")
        return "\n".join(lines) if lines else "(无历史)"
