"""跨模型委托工作流编排器 (Workflow Delegation Orchestrator)

实现 Large -> Supervisor -> Expert 的父子图任务调度，
结合 WorkflowCheckpointManager 实现挂起与事件驱动唤醒。
"""
from __future__ import annotations

import asyncio
import sqlite3
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from modules.thinking.core.workflow_checkpoint import (
    CheckpointConflict,
    CheckpointStatus,
    WorkflowCheckpoint,
    WorkflowCheckpointManager,
    get_checkpoint_manager,
)
from modules.thinking.core.workflow_streaming import (
    EventType,
    NodeContext,
    StreamingNode,
    StreamingWorkflowEngine,
)
from utils.logger import setup_logger

logger = setup_logger(__name__)


class DelegationWorkflowOrchestrator:
    """跨模型委托工作流编排协调器"""

# @link:block FnModulesThinkingCoreWorkflowOrchestrationInit_46622a = Structure
    def __init__(self, checkpoint_mgr: Optional[WorkflowCheckpointManager] = None) -> None:
        self.checkpoint_mgr = checkpoint_mgr or WorkflowCheckpointManager()

# @link:block FnModulesThinkingCoreWorkflowOrchestrationSuspendForDelegation_5fee4e = Structure
    def suspend_for_delegation(
        self,
        session_id: str,
        model_id: str,
        current_node_id: str,
        state: Dict[str, Any],
        delegation_id: str,
        target_role: str,
        task_desc: str,
        scope: str = "",
        expected_revision: int | None = None,
    ) -> WorkflowCheckpoint:
        """上级模型发起委托时，保存现场并挂起"""
        state_to_save = dict(state)
        state_to_save["delegation_meta"] = {
            "target_role": target_role,
            "task_desc": task_desc,
            "delegation_id": delegation_id,
            "suspended_at": time.time(),
        }
        cp = self.checkpoint_mgr.suspend(
            session_id=session_id,
            model_id=model_id,
            node_id=current_node_id,
            state=state_to_save,
            waiting_delegation_id=delegation_id,
            scope=scope, expected_revision=expected_revision,
        )
        logger.info(
            f"[Orchestrator] 会话[{session_id[:8]}] 模型 {model_id} 已挂起，"
            f"等待专家 {target_role} 回传 (delegation_id={delegation_id})"
        )
        return cp

# @link:block FnModulesThinkingCoreWorkflowOrchestrationResumeFromDelegation_2b0d98 = Structure
    def resume_from_delegation(
        self,
        delegation_id: str,
        result_content: str,
        source_model_id: str = "",
        *, checkpoint_id: str | None = None, expected_revision: int | None = None,
    ) -> Optional[WorkflowCheckpoint]:
        """专家完成任务产生结果时，精准唤醒挂起的工作流"""
        delegation_payload = {
            "delegation_id": delegation_id,
            "result": result_content,
            "source_model_id": source_model_id,
            "completed_at": time.time(),
        }
        target_cp_id = checkpoint_id
        if not target_cp_id:
            matches = [
                c for c in self.checkpoint_mgr.list_suspended()
                if c.waiting_delegation_id == delegation_id
            ]
            if len(matches) == 1:
                target_cp_id = matches[0].checkpoint_id
        sig_kwargs: Dict[str, Any] = {}
        if target_cp_id:
            payload_hash, sig = self.checkpoint_mgr.sign_resume(
                target_cp_id, delegation_id, delegation_payload,
            )
            sig_kwargs = {
                "signature": sig,
                "secret": self.checkpoint_mgr.resume_secret,
                "expected_payload_hash": payload_hash,
            }
        cp = self.checkpoint_mgr.resume(
            waiting_delegation_id=delegation_id,
            delegation_result=delegation_payload,
            checkpoint_id=checkpoint_id,
            expected_revision=expected_revision,
            **sig_kwargs,
        )
        if cp:
            logger.info(
                f"[Orchestrator] 成功唤醒主模型 {cp.model_id}，"
                f"回填委托结果 ({len(result_content)} 字符)"
            )
        return cp

# @link:block FnModulesThinkingCoreWorkflowOrchestrationListActiveSuspensions_56cb6f = Structure
    def list_active_suspensions(self) -> List[WorkflowCheckpoint]:
        return self.checkpoint_mgr.list_suspended()


# ─────────────────────────────────────────────────────────────────────────────
# 多角色串行接力工作流 (Delegation Pipeline / Handoff Workflow)
# ─────────────────────────────────────────────────────────────────────────────

MAX_PIPELINE_STEPS = 10
DEFAULT_STEP_WAIT_SECONDS = 120


@dataclass
class PipelineStep:
    """接力工作流中的单个角色步骤"""
    role: str
    task: str
    wait_seconds: int = DEFAULT_STEP_WAIT_SECONDS
    target_tier: str = ""
    identity_key: str = ""


@dataclass
class PipelineStepResult:
    """单个接力步骤的执行产出"""
    index: int
    role: str
    success: bool
    result: str = ""
    error: str = ""
    source_model_id: str = ""
    source_tier: str = ""
    probe_id: str = ""
    elapsed_s: float = 0.0


# @link:block FnModulesThinkingCoreWorkflowOrchestrationValidatePipelineSteps_9b7af2 = Structure
def validate_pipeline_steps(
    raw_steps: Any,
    caller_tier: str,
    exec_mode: str = "edit",
) -> Tuple[bool, List[PipelineStep], str]:
    """预检接力工作流的所有步骤：格式、plan 模式写拦截、角色存在性、启停状态与层级权限。

    全部通过返回 (True, normalized_steps, "")；任意一步不合法即整体拒绝，避免跑到一半才失败。
    """
    if not isinstance(raw_steps, list) or not raw_steps:
        return False, [], "steps 必须是非空数组，且每个元素包含 role 和 task"
    if len(raw_steps) > MAX_PIPELINE_STEPS:
        return False, [], f"接力步骤过多（{len(raw_steps)} > 上限 {MAX_PIPELINE_STEPS}）"

    from modules.thinking.core.delegation_port import _resolve_role
    from modules.thinking.identity import get_identities
    from modules.thinking.probes.probe_permission import get_probe_permission_manager

    ppm = get_probe_permission_manager()
    identities = get_identities()

    _active_cfg: Any
    try:
        from config.settings import settings as _active_cfg
    except ImportError as _exc:
        logger.warning(
            "[validate_pipeline_steps] 导入配置模块失败，将跳过角色激活开关检查: %s: %s",
            type(_exc).__name__,
            _exc,
        )
        _active_cfg = None

    write_keywords: List[str] = []
    if exec_mode == "plan":
        try:
            from infra.security_gate import DELEGATE_WRITE_KEYWORDS
            write_keywords = list(DELEGATE_WRITE_KEYWORDS)
        except (ImportError, TypeError, AttributeError) as _exc:
            logger.warning(
                "[validate_pipeline_steps] 加载 plan 模式写拦截词表失败，按 fail-closed 拒绝委派: %s: %s",
                type(_exc).__name__,
                _exc,
            )
            return (
                False,
                [],
                f"[安全门控拦截] plan 模式写操作词表加载失败 ({type(_exc).__name__})，为安全起见拒绝委派任务。",
            )

    from modules.thinking.core.delegation_budget import max_pipeline_role_repeats

    max_repeats = max_pipeline_role_repeats()
    role_counts: Dict[str, int] = {}
    normalized: List[PipelineStep] = []
    for idx, item in enumerate(raw_steps, start=1):
        if not isinstance(item, dict):
            return False, [], f"第 {idx} 步格式错误：必须为对象 {{role, task, wait_seconds}}"
        role = str(item.get("role") or "").strip()
        task = str(item.get("task") or "").strip()
        if not role or not task:
            return False, [], f"第 {idx} 步缺少必填字段 role 或 task"

        raw_wait = item.get("wait_seconds", DEFAULT_STEP_WAIT_SECONDS)
        try:
            import math as _math
            if isinstance(raw_wait, bool) or raw_wait is None:
                wait_seconds = DEFAULT_STEP_WAIT_SECONDS
            else:
                fw = float(raw_wait)
                wait_seconds = max(1, min(600, int(fw))) if _math.isfinite(fw) and fw > 0 else DEFAULT_STEP_WAIT_SECONDS
        except (TypeError, ValueError, OverflowError):
            wait_seconds = DEFAULT_STEP_WAIT_SECONDS

        if exec_mode == "plan" and write_keywords:
            task_lower = task.lower()
            matched = [kw for kw in write_keywords if kw in task_lower]
            if matched:
                return (
                    False,
                    [],
                    f"[安全门控拦截] 当前为 plan 模式（只读），第 {idx} 步（{role}）检测到写操作关键词: "
                    f"{', '.join(matched)}。禁止委派写操作任务。",
                )

        resolved = _resolve_role(role)
        if resolved is None:
            available_roles = sorted({
                t.get("role", "") for t in identities.values() if isinstance(t, dict) and t.get("role")
            })
            hint = "、".join(available_roles) if available_roles else "（无可用角色）"
            return (
                False,
                [],
                f"第 {idx} 步角色「{role}」不存在。可用角色：{hint}",
            )

        target_tier, identity_key = resolved
        if _active_cfg is not None:
            try:
                if not _active_cfg.get_agent_active(identity_key):
                    return False, [], f"第 {idx} 步角色已禁用: {identity_key}（编排页激活开关）"
            except (AttributeError, KeyError, OSError) as _exc:
                logger.warning("[validate_pipeline_steps] 读取角色激活状态失败: %s", _exc)

        perm_err = ppm.validate_probe_start(caller_tier, target_tier, identity_key)
        if perm_err:
            return False, [], f"第 {idx} 步权限校验失败（{role}）: {perm_err}"

        if identity_key not in identities:
            return False, [], f"第 {idx} 步未知的身份模板: {identity_key}"

        role_counts[identity_key] = role_counts.get(identity_key, 0) + 1
        if role_counts[identity_key] > max_repeats:
            return (
                False,
                [],
                f"第 {idx} 步角色「{role}」({identity_key}) 重复次数超过上限（最多 {max_repeats} 次），请精简接力步骤",
            )

        normalized.append(
            PipelineStep(
                role=role,
                task=task,
                wait_seconds=wait_seconds,
                target_tier=target_tier,
                identity_key=identity_key,
            )
        )

    return True, normalized, ""


# @link:block FnModulesThinkingCoreWorkflowOrchestrationBuildHandoffTask_84a400 = Structure
def _build_handoff_task(
    steps: List[PipelineStep],
    step_index: int,
    prior_results: List[PipelineStepResult],
) -> str:
    """为接力链中的第 step_index 步构建包含前序产出的任务描述。"""
    step = steps[step_index]
    total = len(steps)
    parts: List[str] = []

    if prior_results:
        # 紧邻上一步保留完整产出（受上限保护）；更早步骤保留摘要防止上下文膨胀
        if len(prior_results) > 1:
            earlier_lines = []
            for r in prior_results[:-1]:
                status_tag = "完成" if r.success else f"失败({r.error})"
                snippet = (r.result or r.error or "").strip()
                earlier_lines.append(f"- Step {r.index + 1} [{r.role}] ({status_tag})：{snippet}")
            parts.append("【更早前序接力摘要】\n" + "\n".join(earlier_lines))

        prev = prior_results[-1]
        prev_body = (prev.result or prev.error or "").strip()
        prev_header = (
            f"【前序接力产出（Step {prev.index + 1}/{total} · {prev.role}"
            f"{' · 失败' if not prev.success else ''}）】"
        )
        parts.append(f"{prev_header}\n{prev_body}")

    next_hint = ""
    if step_index + 1 < total:
        next_hint = (
            f"\n（提示：这是接力工作流的第 {step_index + 1}/{total} 步；"
            f"你完成后的最终结论将自动交棒给下一步「{steps[step_index + 1].role}」继续处理，"
            f"请输出结构清晰、可供下游直接使用的结果。）"
        )
    else:
        next_hint = (
            f"\n（提示：这是接力工作流的最后一步 Step {step_index + 1}/{total}；"
            f"你完成后的结论将作为整条接力链的最终成果回传上级。）"
        )

    parts.append(f"【你的接力任务（Step {step_index + 1}/{total}）】\n{step.task}{next_hint}")
    return "\n\n".join(parts)


# @link:block FnModulesThinkingCoreWorkflowOrchestrationFormatPipelineFinalReport_88ba = Structure
def _format_pipeline_final_report(
    steps: List[PipelineStep],
    results: List[PipelineStepResult],
    aborted: bool = False,
    cancelled: bool = False,
) -> str:
    """汇总整条接力链的执行结果，供一次性回传给发起上级。"""
    total = len(steps)
    chain_label = " → ".join(s.role for s in steps)
    if cancelled:
        status_line = f"【接力工作流已取消】({len(results)}/{total} 步完成) 链路：{chain_label}"
    elif aborted:
        failed = next((r for r in results if not r.success), None)
        err_hint = f"（Step {failed.index + 1} · {failed.role} 失败：{failed.error}）" if failed else ""
        status_line = f"【接力工作流中途终止】({sum(1 for r in results if r.success)}/{total} 步完成) 链路：{chain_label}{err_hint}"
    else:
        status_line = f"【接力工作流全部完成】({len(results)}/{total} 步) 链路：{chain_label}"

    sections = [status_line]
    for r in results:
        tag = "✓ 完成" if r.success else f"✗ 失败: {r.error}"
        body = (r.result or r.error or "（无输出）").strip()
        sections.append(
            f"--- Step {r.index + 1}/{total}: {r.role} ({r.source_model_id or r.role}) [{tag} · {r.elapsed_s:.1f}s] ---\n{body}"
        )
    return "\n\n".join(sections)


class _PipelineStepNode(StreamingNode):
    """StreamingWorkflowEngine 节点：执行接力链中的单个角色步骤并等待其回传。"""

# @link:block FnModulesThinkingCoreWorkflowOrchestrationInit_9f150d = Structure
    def __init__(self, runner: "DelegationPipelineRunner", step_index: int) -> None:
        super().__init__(node_id=f"step_{step_index}")
        self._runner = runner
        self._step_index = step_index

# @link:block FnModulesThinkingCoreWorkflowOrchestrationExecute_dba1e1 = Structure
    async def execute(self, state: Dict[str, Any], ctx: NodeContext) -> Dict[str, Any]:
        step = self._runner.steps[self._step_index]
        prior: List[PipelineStepResult] = list(state.get("step_results") or [])
        await ctx.emit(
            EventType.TOOL_CALL,
            {
                "pipeline_id": self._runner.pipeline_id,
                "step_index": self._step_index,
                "total_steps": len(self._runner.steps),
                "role": step.role,
            },
        )
        res = await self._runner._execute_single_step(self._step_index, prior)
        await self._runner._commit_step([*prior, res])
        await ctx.emit(
            EventType.TOOL_RESULT,
            {
                "pipeline_id": self._runner.pipeline_id,
                "step_index": self._step_index,
                "role": step.role,
                "success": res.success,
                "error": res.error,
            },
        )
        prior.append(res)
        return {
            "step_results": prior,
            "last_step_success": res.success,
            "last_source_model_id": res.source_model_id,
            "last_source_tier": res.source_tier or step.target_tier,
            "aborted": bool(not res.success and self._runner.on_error != "continue"),
        }


class DelegationPipelineRunner:
    """基于 StreamingWorkflowEngine 的跨模型串行接力编排器。

    - 支持总指挥预约多个主管接力（Large → Supervisor A → Supervisor B → Large）
    - 支持主管预约多个专家接力（Supervisor → Expert A → Expert B → Supervisor）
    - 中间步骤通过内部虚拟收件箱 `pipeline::{pipeline_id}` 承接 thinking_result，
      不唤醒上级模型；全部完成（或异常中止）时一次性发送 thinking_result 唤醒上级。
    """

# @link:block FnModulesThinkingCoreWorkflowOrchestrationInit_5fac32 = Structure
    def __init__(
        self,
        *,
        session_id: str,
        caller_model_id: str,
        caller_tier: str,
        steps: List[PipelineStep],
        on_error: str = "abort_and_report",
        return_to_session_id: str = "",
        task_id: str = "",
        parent_delegation_id: str = "",
        origin_task_id: str = "",
        pipeline_id: str = "",
        delegation_adapter: Any = None,
        bus: Any = None,
        checkpoint_mgr: Optional[WorkflowCheckpointManager] = None,
        workdir: str = "",
    ) -> None:
        self.pipeline_id = pipeline_id or f"pipeline_{uuid.uuid4().hex[:10]}"
        self.workdir = (workdir or "").strip()
        self.mailbox_id = f"pipeline::{self.pipeline_id}"
        self.session_id = session_id
        self.caller_model_id = caller_model_id
        self.caller_tier = caller_tier
        self.steps = list(steps)
        self.on_error = on_error if on_error in ("abort_and_report", "continue") else "abort_and_report"
        self.return_to_session_id = return_to_session_id or session_id
        from modules.thinking.communication.addressing import runner_bus_addr
        self._bus_addr = runner_bus_addr(self.mailbox_id, self.return_to_session_id or self.session_id)
        self.task_id = task_id or f"task_{uuid.uuid4().hex[:8]}"
        self.parent_delegation_id = parent_delegation_id
        self.origin_task_id = origin_task_id or self.task_id
        self._delegation_adapter = delegation_adapter
        self._bus = bus
        self._checkpoint_mgr = checkpoint_mgr or get_checkpoint_manager()
        self._orchestrator = DelegationWorkflowOrchestrator(self._checkpoint_mgr)

        self._wakeup_event = asyncio.Event()
        self._cancelled = False
        self._task: Optional[asyncio.Task] = None
        self._current_probe_id: str = ""
        self._completed_probe_ids: set = set()
        self._step_delivery: Any = None
        self._checkpoint: WorkflowCheckpoint | None = None
        self._recovery: WorkflowCheckpoint | None = None
        self._stopped_probe_ids: set = set()
        self._step_results: List[PipelineStepResult] = []
        self._projector: Any = None

# @link:block FnModulesThinkingCoreWorkflowOrchestrationRoleChain_d3ff67 = Structure
    @property
    def role_chain(self) -> str:
        return " → ".join(s.role for s in self.steps)

# @link:block FnModulesThinkingCoreWorkflowOrchestrationGetBus_8b683d = Structure
    def _get_bus(self):
        if self._bus is not None:
            return self._bus
        from modules.thinking.communication import get_message_bus
        return get_message_bus()

# @link:block FnModulesThinkingCoreWorkflowOrchestrationGetAdapter_4f561e = Structure
    def _get_adapter(self):
        if self._delegation_adapter is not None:
            return self._delegation_adapter
        from modules.thinking.core.delegation_port import ProbeDelegationAdapter
        return ProbeDelegationAdapter()

# @link:block FnModulesThinkingCoreWorkflowOrchestrationInitProjector_ee0be1 = Structure
    def _init_projector(self) -> None:
        try:
            from modules.thinking.core.workflow_projection import WorkflowTopologyProjector
            nodes = [
                {"id": f"step_{i}", "label": f"Step {i + 1}: {s.role}", "type": "delegation"}
                for i, s in enumerate(self.steps)
            ]
            edges = [
                {"source": f"step_{i}", "target": f"step_{i + 1}", "label": "接力"}
                for i in range(len(self.steps) - 1)
            ]
            self._projector = WorkflowTopologyProjector(session_id=self.session_id)
            self._projector.set_topology([n["id"] for n in nodes], edges)
        except Exception as e:
            logger.warning(
                "[Pipeline:%s] 拓扑投影初始化失败 (非致命): %s: %s",
                self.pipeline_id,
                type(e).__name__,
                e,
            )

# @link:block FnModulesThinkingCoreWorkflowOrchestrationProjectStep_3236d3 = Structure
    def _project_step(self, step_index: int, status: str, meta: Optional[Dict[str, Any]] = None) -> None:
        if self._projector is None:
            return
        try:
            self._projector.update_node(f"step_{step_index}", status, metadata=meta or {})
            self._projector.emit_snapshot()
        except Exception as e:
            logger.warning(
                "[Pipeline:%s] 拓扑投影更新失败 (step=%s, status=%s): %s: %s",
                self.pipeline_id,
                step_index,
                status,
                type(e).__name__,
                e,
            )

# @link:block FnModulesThinkingCoreWorkflowOrchestrationRecordHandoffEdge_691f72 = Structure
    def _record_handoff_edge(self, from_id: str, to_role: str, summary: str) -> None:
        try:
            from modules.thinking.session_graph import get_session_graph_store
            get_session_graph_store().record(
                self.session_id,
                model_id=from_id,
                identity_name=from_id,
                tier="pipeline",
                return_to_model_id=to_role,
                entry_type="handoff",
                content=f"接力移交 → {to_role}: {summary[:120]}",
                ts=time.time(),
            )
        except Exception as e:
            logger.warning(
                "[Pipeline:%s] 会话图谱记录失败 (to_role=%s): %s: %s",
                self.pipeline_id,
                to_role,
                type(e).__name__,
                e,
            )

# @link:block FnModulesThinkingCoreWorkflowOrchestrationOnBusMessage_eb883b = Structure
    def _on_bus_message(self, _msg: Any = None) -> None:
        self._wakeup_event.set()

# @link:block FnModulesThinkingCoreWorkflowOrchestrationStart_9e9bd6 = Structure
    def start(self) -> asyncio.Task:
        """在当前事件循环中异步启动接力工作流。"""
        _register_pipeline(self)
        self._task = asyncio.create_task(self.run(), name=f"delegation-pipeline-{self.pipeline_id}")
        return self._task

# @link:block FnModulesThinkingCoreWorkflowOrchestrationCancel_9ebdd6 = Structure
    def cancel(self, reason: str = "外部取消") -> None:
        """取消正在运行的接力工作流（保持纯同步；活跃子探针由 run() 异步兜底发送 probe_stopped）。"""
        self._cancelled = True
        self._wakeup_event.set()
        if self._task and not self._task.done():
            self._task.cancel()
        logger.info(f"[Pipeline:{self.pipeline_id}] 收到取消请求: {reason}")

    async def _stop_active_probe(self, probe_id: str = "", reason: str = "接力步骤超时或取消") -> None:
        """幂等向 ModelRunnerManager 发送 probe_stopped，终止超时或已取消步骤的孤儿下级 runner。"""
        pid = (probe_id or self._current_probe_id or "").strip()
        if not probe_id or pid == self._current_probe_id:
            self._current_probe_id = ""
        if not pid or pid in self._completed_probe_ids or pid in self._stopped_probe_ids:
            return
        self._stopped_probe_ids.add(pid)
        try:
            from modules.thinking.communication.addressing import runner_manager_channel
            from modules.thinking.communication.interface import Message, MessageType

            bus = self._get_bus()
            await asyncio.shield(
                bus.send(
                    Message(
                        msg_type=MessageType.SYSTEM,
                        sender=self.mailbox_id,
                        recipient=runner_manager_channel(self.session_id),
                        content={
                            "action": "probe_stopped",
                            "probe_id": pid,
                            "pipeline_id": self.pipeline_id,
                            "reason": reason,
                        },
                    )
                )
            )
            logger.info(f"[Pipeline:{self.pipeline_id}] 已发送 probe_stopped 终止子探针 {pid} ({reason})")
        except asyncio.CancelledError:
            logger.warning(
                "[Pipeline:%s] 发送 probe_stopped 被取消 (probe_id=%s)",
                self.pipeline_id,
                pid,
            )
        except Exception as _stop_err:
            logger.warning(
                "[Pipeline:%s] 发送 probe_stopped 失败 (probe_id=%s): %s: %s",
                self.pipeline_id,
                pid,
                type(_stop_err).__name__,
                _stop_err,
            )

    def _initial_state(self) -> dict[str, Any]:
        return {
            "pipeline_id": self.pipeline_id, "role_chain": self.role_chain, "root_task_id": self.origin_task_id,
            "executor_pid": os.getpid(), "steps": [asdict(step) for step in self.steps], "step_results": [],
            "task_id": self.task_id, "caller_tier": self.caller_tier, "on_error": self.on_error,
            "return_to_session_id": self.return_to_session_id, "parent_delegation_id": self.parent_delegation_id,
            "workdir": self.workdir,
        }

    def _persist_progress(self, **updates: Any) -> None:
        cp = self._checkpoint
        if not cp:
            return
        self._checkpoint = None  # 写失败时不再允许回传、清理或领取旧版本。
        self._checkpoint = self._checkpoint_mgr.suspend(
            cp.session_id, cp.model_id, cp.node_id, {**cp.state, **updates}, self.pipeline_id,
            scope=f"pipeline:{self.pipeline_id}", expected_revision=cp.revision,
        )

    async def _commit_step(self, results: list[PipelineStepResult]) -> None:
        """先持久化整步结果，再 ACK。后续步骤可超出任意一次领取租约。"""
        self._persist_progress(step_results=[asdict(res) for res in results], pending_step=None)
        if self._step_delivery is not None:
            await self._get_bus().ack(self._step_delivery)
            self._step_delivery = None

# @link:block FnModulesThinkingCoreWorkflowOrchestrationExecuteSingleStep_b24a58 = Structure
    async def _execute_single_step(
        self,
        step_index: int,
        prior_results: List[PipelineStepResult],
    ) -> PipelineStepResult:
        from modules.thinking.core.delegation_port import DelegationRequest

        step = self.steps[step_index]
        started_at = time.time()
        self._project_step(step_index, "running", {"role": step.role})

        enriched_task = _build_handoff_task(self.steps, step_index, prior_results)
        step_task_id = f"{self.pipeline_id}_s{step_index}"
        request = DelegationRequest(
            role=step.role,
            task=enriched_task,
            session_id=self.session_id,
            caller_model_id=self.caller_model_id,
            caller_tier=self.caller_tier,
            return_to_model_id=self.mailbox_id,
            return_to_session_id=self.return_to_session_id,
            task_id=step_task_id,
            wait_seconds=step.wait_seconds,
            workdir=getattr(self, "workdir", "") or "",
            metadata={
                "parent_delegation_id": self.pipeline_id,
                "origin_task_id": self.origin_task_id,
                "pipeline_id": self.pipeline_id,
                "pipeline_step_index": step_index,
                "pipeline_total_steps": len(self.steps),
                "workdir": getattr(self, "workdir", "") or "",
            },
        )

        # 按步骤原子扣减会话级全局预算；启动失败/异常时退还，避免未执行步骤白烧预算
        from modules.thinking.core.delegation_budget import get_session_budget
        _budget = get_session_budget(self.session_id)
        pending = self._checkpoint.state.get("pending_step") if self._checkpoint else None
        if pending:
            started_at = float(pending["started_at"])
            probe_id = pending["probe_id"]
            _reservation = pending["reservation_id"]
            sent = pending["sent"]
            # 进程可能在队列提交之后、更新检查点之前退出。
            if not sent:
                sent = bool(self._get_bus().delivery_status(f"dispatch:{probe_id}"))
        else:
            _reservation, reason = _budget.reserve(self.origin_task_id)
            if not _reservation:
                err = f"【预算已耗尽】{reason}"
                self._project_step(step_index, "failed", {"error": err})
                return PipelineStepResult(step_index, step.role, False, error=err, source_tier=step.target_tier,
                                          elapsed_s=time.time() - started_at)
            probe_id = f"probe_pipeline_{uuid.uuid4().hex}"
            sent = False
            pending = {"probe_id": probe_id, "reservation_id": _reservation, "started_at": started_at, "sent": False}
            try:
                self._persist_progress(pending_step=pending)
            except (sqlite3.Error, OSError, RuntimeError, ValueError):
                _budget.cancel_unsent(_reservation)
                raise
        if not sent:
            request.budget_reservation = _reservation
            request.dispatch_id = probe_id
            try:
                dlg_result = await self._get_adapter().delegate(request)
                error = "" if dlg_result.success else (dlg_result.error or "派发失败")
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            if error:
                _budget.cancel_unsent(_reservation)
                err = f"启动角色「{step.role}」失败: {error}"
                self._project_step(step_index, "failed", {"error": err})
                return PipelineStepResult(step_index, step.role, False, error=err, source_tier=step.target_tier,
                                          elapsed_s=time.time() - started_at)
            probe_id = dlg_result.probe_id or dlg_result.metadata.get("probe_id", "") or probe_id
            self._persist_progress(pending_step={**pending, "probe_id": probe_id, "sent": True})
        self._current_probe_id = probe_id
        if self._cancelled:
            await self._stop_active_probe(probe_id, reason="接力工作流已取消")
            self._project_step(step_index, "failed", {"error": "已取消"})
            return PipelineStepResult(
                index=step_index,
                role=step.role,
                success=False,
                error="接力工作流已取消",
                probe_id=probe_id,
                source_tier=step.target_tier,
                elapsed_s=time.time() - started_at,
            )
        logger.info(
            f"[Pipeline:{self.pipeline_id}] 启动 Step {step_index + 1}/{len(self.steps)} "
            f"role={step.role} probe_id={probe_id} (不唤醒上级)"
        )

        # 等待该步子 Runner 通过 MessageBus 回传 thinking_result 到 pipeline::{pipeline_id}
        bus = self._get_bus()
        # 给下级内部超时（wait_seconds + 重试）留一定宽限，避免早于子模型自身超时误判
        outer_deadline = started_at + max(float(step.wait_seconds) + 30.0, 5.0)
        while True:
            if self._cancelled:
                await self._stop_active_probe(probe_id, reason="接力工作流已取消")
                self._project_step(step_index, "failed", {"error": "已取消"})
                return PipelineStepResult(
                    index=step_index,
                    role=step.role,
                    success=False,
                    error="接力工作流已取消",
                    probe_id=probe_id,
                    source_tier=step.target_tier,
                    elapsed_s=time.time() - started_at,
                )

            # 先消费队列中已到达的消息（同时兼容带 session 后缀的真实回传地址与旧裸地址）
            msgs = await bus.receive(self._bus_addr, limit=20)
            if self._bus_addr != self.mailbox_id:
                msgs = list(msgs) + list(await bus.receive(self.mailbox_id, limit=20))
            for msg in msgs:
                content = getattr(msg, "content", None)
                if not isinstance(content, dict) or content.get("action") != "thinking_result":
                    continue
                msg_dlg_id = str(content.get("delegation_id") or "")
                msg_task_id = str(content.get("task_id") or "")
                if msg_dlg_id in self._completed_probe_ids:
                    continue
                matched = (
                    (probe_id and msg_dlg_id == probe_id)
                    or (step_task_id and msg_task_id == step_task_id)
                    or (not msg_dlg_id and not msg_task_id)
                )
                if not matched:
                    continue

                if getattr(msg, "delivery_token", ""):
                    self._step_delivery = msg
                self._completed_probe_ids.add(probe_id)
                if self._current_probe_id == probe_id:
                    self._current_probe_id = ""
                result_text = str(content.get("result") or "")
                source_model_id = str(content.get("source_model_id") or content.get("from_model_id") or "")
                source_tier = str(content.get("source_tier") or step.target_tier)
                is_timeout = bool(content.get("timeout"))
                is_failed = bool(content.get("failed") or is_timeout)

                if is_failed:
                    err_text = str(content.get("error") or result_text or "步骤执行超时/失败")
                    self._project_step(step_index, "failed", {"error": err_text[:200]})
                    return PipelineStepResult(
                        index=step_index,
                        role=step.role,
                        success=False,
                        result=result_text,
                        error=err_text,
                        source_model_id=source_model_id,
                        source_tier=source_tier,
                        probe_id=probe_id,
                        elapsed_s=time.time() - started_at,
                    )

                self._project_step(step_index, "completed", {"source_model_id": source_model_id})
                if step_index + 1 < len(self.steps):
                    self._record_handoff_edge(
                        source_model_id or step.role,
                        self.steps[step_index + 1].role,
                        result_text,
                    )
                logger.info(
                    f"[Pipeline:{self.pipeline_id}] Step {step_index + 1}/{len(self.steps)} "
                    f"({step.role}) 完成 ({len(result_text)} 字)，准备交棒"
                )
                return PipelineStepResult(
                    index=step_index,
                    role=step.role,
                    success=True,
                    result=result_text,
                    source_model_id=source_model_id,
                    source_tier=source_tier,
                    probe_id=probe_id,
                    elapsed_s=time.time() - started_at,
                )

            remaining = outer_deadline - time.time()
            if remaining <= 0:
                err_msg = f"Step {step_index + 1} ({step.role}) 等待结果超时（>{step.wait_seconds}s）"
                await self._stop_active_probe(probe_id, reason=err_msg)
                self._project_step(step_index, "failed", {"error": err_msg})
                return PipelineStepResult(
                    index=step_index,
                    role=step.role,
                    success=False,
                    error=err_msg,
                    probe_id=probe_id,
                    source_tier=step.target_tier,
                    elapsed_s=time.time() - started_at,
                )

            self._wakeup_event.clear()
            try:
                await asyncio.wait_for(self._wakeup_event.wait(), timeout=min(remaining, 1.0))
            except asyncio.TimeoutError:
                continue

# @link:block FnModulesThinkingCoreWorkflowOrchestrationBuildWorkflowEngine_60b775 = Structure
    def _build_workflow_engine(self) -> StreamingWorkflowEngine:
        """构建线性接力工作流图：step_0 → step_1 → ... → step_{N-1}（含失败提前中止条件边）。"""
        engine = StreamingWorkflowEngine(session_id=self.session_id)
        total = len(self.steps)
        for i in range(total):
            engine.add_node(_PipelineStepNode(self, i))
            if i + 1 < total:
                next_id = f"step_{i + 1}"

# @link:block FnModulesThinkingCoreWorkflowOrchestrationRoute_2b3d3b = Structure
                def _route(state: Dict[str, Any], _next: str = next_id) -> Optional[str]:
                    if state.get("aborted") or self._cancelled:
                        return None
                    return _next

                engine.add_conditional_edge(f"step_{i}", _route)
        engine.set_entry_point(f"step_{len(self._step_results)}")
        return engine

# @link:block FnModulesThinkingCoreWorkflowOrchestrationRun_368a5a = Structure
    async def run(self) -> str:
        """执行整条接力工作流，完成后一次性通过 MessageBus 唤醒发起上级。"""
        bus = self._get_bus()
        await bus.subscribe(self._bus_addr, self._on_bus_message)
        if self._bus_addr != self.mailbox_id:
            await bus.subscribe(self.mailbox_id, self._on_bus_message)
        self._init_projector()

        scoped_cp_id = ""
        try:
            recovery = self._recovery
            if recovery:
                self._step_results = [PipelineStepResult(**row) for row in recovery.state["step_results"]]
                self._completed_probe_ids.update(res.probe_id for res in self._step_results if res.probe_id)
            previous = self._step_results[-1] if self._step_results else None
            final_state: Dict[str, Any] = {
                "pipeline_id": self.pipeline_id, "step_results": list(self._step_results),
                "aborted": bool(previous and not previous.success and self.on_error != "continue"),
                "last_source_model_id": previous.source_model_id if previous else "",
                "last_source_tier": previous.source_tier if previous else "",
            }
            cp = self._orchestrator.suspend_for_delegation(
                session_id=self.session_id, model_id=self.caller_model_id, current_node_id="delegate_pipeline",
                state={**recovery.state, "executor_pid": os.getpid()} if recovery else self._initial_state(),
                delegation_id=self.pipeline_id, target_role=self.role_chain,
                task_desc=f"接力工作流 ({len(self.steps)} 步): {self.role_chain}",
                scope=f"pipeline:{self.pipeline_id}", expected_revision=recovery.revision if recovery else 0,
            )
            self._checkpoint = cp
            scoped_cp_id = cp.checkpoint_id
        except (sqlite3.Error, OSError, RuntimeError, ValueError):
            await bus.unsubscribe(self._bus_addr, self._on_bus_message)
            if self._bus_addr != self.mailbox_id:
                await bus.unsubscribe(self.mailbox_id, self._on_bus_message)
            _unregister_pipeline(self.pipeline_id)
            raise

        try:
            try:
                if (len(self._step_results) < len(self.steps) and not final_state["aborted"]
                        and not (recovery and recovery.status == CheckpointStatus.ACTIVE)):
                    engine = self._build_workflow_engine()
                    async for ev in engine.run_stream(final_state):
                        if ev.event == EventType.NODE_ERROR.value:
                            raise RuntimeError(ev.payload.get("error") or "接力步骤异常")
                        if ev.event == EventType.WORKFLOW_END.value:
                            fs = ev.payload.get("final_state")
                            if isinstance(fs, dict):
                                final_state = fs
            except asyncio.CancelledError:
                self._cancelled = True
                logger.info(f"[Pipeline:{self.pipeline_id}] 接力工作流任务被取消")
            except Exception as e:
                logger.warning(f"[Pipeline:{self.pipeline_id}] 接力工作流运行异常: {e}")
                final_state["aborted"] = True
                err_results = list(final_state.get("step_results") or [])
                err_results.append(
                    PipelineStepResult(
                        index=len(err_results),
                        role=self.steps[min(len(err_results), len(self.steps) - 1)].role,
                        success=False,
                        error=str(e),
                    )
                )
                final_state["step_results"] = err_results
            finally:
                try:
                    await bus.unsubscribe(self._bus_addr, self._on_bus_message)
                    if self._bus_addr != self.mailbox_id:
                        await bus.unsubscribe(self.mailbox_id, self._on_bus_message)
                except (KeyError, RuntimeError) as _exc:
                    logger.warning("[run] 取消订阅消息总线失败: %s", _exc)
                _unregister_pipeline(self.pipeline_id)

            if self._checkpoint is None:
                scoped_cp_id = ""
                raise CheckpointConflict("接力工作流未能持久化进度")
            cp = self._checkpoint
            results: List[PipelineStepResult] = list(final_state.get("step_results") or [])
            self._step_results = results
            aborted = bool(final_state.get("aborted"))
            report = _format_pipeline_final_report(
                self.steps, results, aborted=aborted, cancelled=self._cancelled
            )

            last_model = str(final_state.get("last_source_model_id") or "") or self.mailbox_id
            last_tier = str(final_state.get("last_source_tier") or (self.steps[-1].target_tier if self.steps else "supervisor"))

            if recovery and recovery.state.get("last_delegation_result"):
                report = recovery.state["last_delegation_result"]["result"]
                aborted = bool(recovery.state.get("report_failed"))
            self._persist_progress(report_failed=bool(aborted or self._cancelled))
            if not self._checkpoint:
                scoped_cp_id = ""
                raise CheckpointConflict("接力工作流未能保存报告状态")
            cp = self._checkpoint
            claimed = self._orchestrator.resume_from_delegation(
                delegation_id=self.pipeline_id, result_content=report, source_model_id=last_model,
                checkpoint_id=scoped_cp_id, expected_revision=cp.revision,
            )
            if claimed is None:
                scoped_cp_id = ""
                logger.info("[Pipeline:%s] 此版本已由其他执行者领取，跳过重复回传", self.pipeline_id)
                return report
            cp = claimed

            # 一次性唤醒最初发起接力的上级模型（总指挥或主管）
            try:
                from modules.thinking.communication.interface import Message, MessageType
                from modules.thinking.communication.addressing import return_bus_addr

                await bus.send(
                    Message(
                        msg_type=MessageType.SYSTEM,
                        sender=last_model,
                        recipient=return_bus_addr(
                            self.caller_model_id,
                            self.return_to_session_id or self.session_id,
                        ),
                        content={
                            "action": "thinking_result",
                            "delegation_id": self.pipeline_id,
                            "task_id": self.task_id,
                            "from_model_id": last_model,
                            "to_model_id": self.caller_model_id,
                            "source_model_id": last_model,
                            "source_tier": last_tier,
                            "source_role": self.role_chain,
                            "result": report,
                            "session_id": self.return_to_session_id,
                            "caller_tier": self.caller_tier,
                            "pipeline_id": self.pipeline_id,
                            "pipeline_completed": not aborted and not self._cancelled,
                            "failed": bool(aborted or self._cancelled),
                        },
                    )
                )
                logger.info(
                    f"[Pipeline:{self.pipeline_id}] 接力完成，已一次性回传唤醒上级 {self.caller_model_id} "
                    f"({len(results)}/{len(self.steps)} 步)"
                )
            except Exception as e:
                # 未确认提交时保留包含最终报告的检查点供核对。
                scoped_cp_id = ""
                logger.warning(f"[Pipeline:{self.pipeline_id}] 回传上级失败: {e}")
                raise

            return report
        finally:
            if self._current_probe_id:
                await asyncio.shield(self._stop_active_probe(reason="接力工作流结束/取消兜底"))
            if scoped_cp_id and self._checkpoint is not None:
                try:
                    self._checkpoint_mgr.delete_checkpoint(scoped_cp_id, expected_revision=cp.revision)
                except Exception as _cp_del_err:
                    logger.warning(
                        "[Pipeline:%s] 清理检查点失败 (cp=%s): %s: %s",
                        self.pipeline_id,
                        scoped_cp_id,
                        type(_cp_del_err).__name__,
                        _cp_del_err,
                    )


# ── 全局活跃接力流水线登记表（供 stop_task / 会话结束清理）──
_active_pipelines: Dict[str, DelegationPipelineRunner] = {}


# @link:block FnModulesThinkingCoreWorkflowOrchestrationRegisterPipeline_66b2ce = Structure
def _register_pipeline(runner: DelegationPipelineRunner) -> None:
    _active_pipelines[runner.pipeline_id] = runner


# @link:block FnModulesThinkingCoreWorkflowOrchestrationUnregisterPipeline_253af3 = Structure
def _unregister_pipeline(pipeline_id: str) -> None:
    _active_pipelines.pop(pipeline_id, None)


# @link:block FnModulesThinkingCoreWorkflowOrchestrationCancelDelegationPipeline_17d19 = Structure
def cancel_delegation_pipeline(
    pipeline_id: str,
    reason: str = "用户/上级中止",
    *,
    session_id: Optional[str] = None,
) -> bool:
    """按 pipeline_id（或 pipeline::xxx）取消活跃接力工作流；提供 session_id 时强制校验同会话归属。"""
    key = pipeline_id.replace("pipeline::", "", 1) if pipeline_id.startswith("pipeline::") else pipeline_id
    runner = _active_pipelines.get(key)
    if runner is None:
        return False
    if session_id and getattr(runner, "session_id", "") != session_id:
        logger.warning(
            "[DelegationPipeline] 拒绝跨会话取消 pipeline=%s (owner=%s, caller_session=%s)",
            key, getattr(runner, "session_id", ""), session_id,
        )
        return False
    runner.cancel(reason=reason)
    return True


# @link:block FnModulesThinkingCoreWorkflowOrchestrationCancelSessionPipelines_de868e = Structure
def cancel_session_pipelines(session_id: str, reason: str = "会话结束") -> int:
    """取消指定会话下所有仍在运行的接力工作流。"""
    targets = [r for r in list(_active_pipelines.values()) if r.session_id == session_id]
    for r in targets:
        r.cancel(reason=reason)
    return len(targets)


def recover_delegation_pipeline(
    session_id: str, model_id: str, pipeline_id: str, root_task_id: str,
    checkpoint_mgr: WorkflowCheckpointManager, *, bus: Any = None, delegation_adapter: Any = None,
    receipt_verifier: Any = None,
    current_authority_granted: bool = False,
    retry_credential: Any = None,
    decision_time: float | None = None,
) -> DelegationPipelineRunner | None:
    """只从当前父任务明确等待的接力 ID 接管，避免扫描并启动不相关任务。

    若检查点记录了 `pending_operation_id`，在恢复派发前先经五步回执核验：
    - `reuse_receipt`：记录历史回执跳过重发；
    - `execute_once`：仅在确认未执行、未被禁重试、重试凭证有效且当前授权有效时继续；
    - `deny` / 任一安全暂停（`pause_*` / `hold_unknown`）：保持检查点 SUSPENDED 并写回
      缺失/阻断步骤证据，且历史暂停决策以只追加形式保留在 `decision_history` 中。
    """
    import time as _time
    import uuid as _uuid
    from infra.mcp.operation_store import _is_finite_number, validate_retry_binding
    from infra.runtime_sqlite import owner_alive

    if pipeline_id in _active_pipelines:
        return None
    cp = checkpoint_mgr.get_checkpoint(f"{session_id}_{model_id}::pipeline:{pipeline_id}", strict=True)
    if (not cp or cp.node_id != "delegate_pipeline" or not cp.state.get("steps")
            or cp.state.get("root_task_id") != root_task_id or cp.state.get("pipeline_id") != pipeline_id
            or cp.status not in (CheckpointStatus.SUSPENDED, CheckpointStatus.ACTIVE)
            or owner_alive(int(cp.state.get("executor_pid", 0)))):
        return None
    state = dict(cp.state)
    pending_op = str(state.get("pending_operation_id") or "").strip()
    if pending_op:
        now = _time.time() if decision_time is None else float(decision_time)
        try:
            raw_rep = receipt_verifier(pending_op, state) if receipt_verifier else None
            as_dict = getattr(raw_rep, "to_dict", None)
            rep = dict(as_dict() if callable(as_dict) else raw_rep or {})
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            logger.warning("[Pipeline:%s] 回执服务不可用 (%s)", pipeline_id, type(exc).__name__)
            rep = {}
        rec_action = str(rep.get("recommended_action") or "hold_unknown")
        request_hash = str(state.get("pending_request_hash") or "")
        # 核验器给出的建议不能覆盖矛盾证据，也不能代替当前授权。
        if (("operation_id" in rep and rep["operation_id"] != pending_op)
                or ("request_hash" in rep and rep["request_hash"] != request_hash)):
            rec_action = "reconcile_mismatch"
        elif rec_action in ("execute_once", "reuse_receipt"):
            reuse = rec_action == "reuse_receipt"
            expected = "accepted" if reuse else "not_accepted"
            if rep.get("evidence_outcome", expected) != expected:
                rec_action = "hold_unknown"
            if reuse and (rep.get("missing_or_blocked_steps") or rep.get("can_reuse_history", True) is not True):
                rec_action = "hold_unknown"
            if not reuse and rep.get("confirmed_not_executed", True) is not True:
                rec_action = "hold_unknown"
            # 完整报告需逐项自洽。权威查无记录时不会存在可下载的原件。
            if "steps" in rep:
                steps = rep["steps"]
                required = ("existence", "retrievability", "authenticity", "binding", "timeliness")
                statuses = (("passed",) * 5 if reuse else
                            ("failed", "not_applicable", "not_applicable", "not_applicable", "passed"))
                if not isinstance(steps, dict) or any(
                    not isinstance(steps.get(name), dict) or steps[name].get("status") != status
                    for name, status in zip(required, statuses, strict=True)
                ):
                    rec_action = "hold_unknown"
        can_new = rep.get("can_initiate_new") is True and rep.get("safe_to_retry", True) is True
        cred_reason = ""
        if rec_action == "execute_once":
            for cred in (retry_credential, rep.get("retry_credential")):
                if cred is None:
                    continue
                ok, cred_reason = validate_retry_binding(pending_op, request_hash, cred, now=now)
                if not ok:
                    break
            exp = rep.get("retry_expires_at")
            if exp is not None and (not _is_finite_number(exp) or now >= exp):
                cred_reason = "retry_credential_expired"
        invalid_credential = bool(cred_reason)

        prior_history = list(state.get("decision_history") or [])
        parent_dec_id = str(prior_history[-1].get("decision_id") or "") if prior_history else ""
        dec_id = "pdec_" + _uuid.uuid4().hex
        state["last_receipt_verification"] = rep
        state.update(recovery_decision=rec_action, requires_reauthorization=False,
                     retry_step="", stale_on_wakeup=False)
        if rec_action == "reuse_receipt":
            state["reused_operation_ids"] = sorted({*(state.get("reused_operation_ids") or []), pending_op})
            state["pending_operation_id"] = ""
            prior_history.append({
                "decision_id": dec_id,
                "parent_decision_id": parent_dec_id,
                "operation_id": pending_op,
                "decision": "reuse_receipt",
                "evidence_outcome": str(rep.get("evidence_outcome") or "accepted"),
                "can_initiate_new": False,
                "recorded_at": now,
            })
            state["decision_history"] = prior_history
        elif rec_action == "execute_once" and current_authority_granted is True and can_new and not invalid_credential:
            state["pending_operation_id"] = ""
            prior_history.append({
                "decision_id": dec_id,
                "parent_decision_id": parent_dec_id,
                "operation_id": pending_op,
                "decision": "execute_once",
                "evidence_outcome": str(rep.get("evidence_outcome") or "not_accepted"),
                "can_initiate_new": True,
                "recorded_at": now,
            })
            state["decision_history"] = prior_history
        else:
            # deny / pause_retry_fetch / pause_reverify / reconcile_mismatch / pause_wait_receipt / hold_unknown / pause_retry_expired
            is_retry_forbidden = rec_action == "execute_once" and not can_new
            is_denied = rec_action == "deny" or (rec_action == "execute_once" and current_authority_granted is not True) or is_retry_forbidden
            if rec_action == "execute_once" and invalid_credential and not is_denied:
                decision = "pause_retry_expired" if "expired" in cred_reason else "pause_retry_forbidden"
            else:
                decision = "deny" if is_denied else rec_action
            _default_retry_map = {
                "pause_retry_fetch": ("fetch_receipt_blob", True),
                "pause_wait_receipt": ("verify_timeliness", True),
                "pause_reverify": ("verify_receipt_evidence", True),
                "hold_unknown": ("query_receipt_index", True),
                "reconcile_mismatch": ("reconcile_binding", False),
            }
            def_step, def_stale = _default_retry_map.get(decision, ("", False))
            requires_reauth = bool(is_denied or invalid_credential)
            state["recovery_decision"] = decision
            state["requires_reauthorization"] = requires_reauth
            state["retry_step"] = "" if requires_reauth else str(rep.get("retry_step") or def_step)
            state["stale_on_wakeup"] = False if requires_reauth else bool(rep.get("stale_on_wakeup", def_stale))
            prior_history.append({
                "decision_id": dec_id,
                "parent_decision_id": parent_dec_id,
                "operation_id": pending_op,
                "decision": decision,
                "evidence_outcome": str(rep.get("evidence_outcome") or ("not_accepted" if rec_action == "execute_once" else "unknown")),
                "can_initiate_new": False,
                "reason": cred_reason if invalid_credential else ("retry_forbidden_by_evidence" if is_retry_forbidden else ""),
                "missing_or_blocked_steps": list(rep.get("missing_or_blocked_steps") or ([] if not invalid_credential else ["retry_credential"])),
                "recorded_at": now,
            })
            state["decision_history"] = prior_history
            checkpoint_mgr.save_checkpoint(
                cp.session_id,
                cp.model_id,
                cp.node_id,
                state=state,
                status=CheckpointStatus.SUSPENDED,
                waiting_delegation_id=cp.waiting_delegation_id,
                scope=f"pipeline:{pipeline_id}",
                expected_revision=cp.revision,
            )
            logger.info(
                "[Pipeline:%s] 恢复前五步回执核验未通过 (op=%s, action=%s, retry_step=%s, requires_reauth=%s, missing=%s)，保持 SUSPENDED",
                pipeline_id, pending_op, state["recovery_decision"], state["retry_step"],
                state["requires_reauthorization"], rep.get("missing_or_blocked_steps"),
            )
            return None
    from dataclasses import replace as _dc_replace

    runner = DelegationPipelineRunner(
        session_id=session_id, caller_model_id=model_id, caller_tier=state["caller_tier"],
        steps=[PipelineStep(**row) for row in state["steps"]], on_error=state["on_error"],
        task_id=state["task_id"], parent_delegation_id=state["parent_delegation_id"],
        return_to_session_id=state["return_to_session_id"], workdir=state["workdir"],
        origin_task_id=root_task_id, pipeline_id=pipeline_id, checkpoint_mgr=checkpoint_mgr,
        bus=bus, delegation_adapter=delegation_adapter,
    )
    runner._recovery = cp if not pending_op else _dc_replace(cp, state=state)
    runner.start()
    return runner


def reconcile_suspended_checkpoints(
    checkpoint_mgr: Optional[WorkflowCheckpointManager] = None,
) -> List[WorkflowCheckpoint]:
    """启动期对账挂起检查点：调用 list_suspended() 发现遗留断点并恢复已中断的接力管线。"""
    mgr = checkpoint_mgr or get_checkpoint_manager()
    suspended = mgr.list_suspended()
    if not suspended:
        return []
    logger.info("[Orchestrator] 启动期发现 %d 个挂起检查点待对账", len(suspended))
    for cp in suspended:
        if cp.node_id == "delegate_pipeline":
            pid = str(cp.state.get("pipeline_id") or "")
            root_id = str(cp.state.get("root_task_id") or "")
            if pid and root_id:
                try:
                    recover_delegation_pipeline(cp.session_id, cp.model_id, pid, root_id, mgr)
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                    logger.warning("[Orchestrator] 恢复接力管线 %s 失败: %s", pid, exc)
    return suspended


# @link:block FnModulesThinkingCoreWorkflowOrchestrationStartDelegationPipeline_136c4c = Structure
def start_delegation_pipeline(
    *,
    session_id: str,
    caller_model_id: str,
    caller_tier: str,
    steps: List[PipelineStep],
    on_error: str = "abort_and_report",
    return_to_session_id: str = "",
    task_id: str = "",
    parent_delegation_id: str = "",
    origin_task_id: str = "",
    delegation_adapter: Any = None,
    bus: Any = None,
    workdir: str = "",
) -> DelegationPipelineRunner:
    """创建并异步启动一条跨模型接力工作流。"""
    runner = DelegationPipelineRunner(
        session_id=session_id,
        caller_model_id=caller_model_id,
        caller_tier=caller_tier,
        steps=steps,
        on_error=on_error,
        return_to_session_id=return_to_session_id,
        task_id=task_id,
        parent_delegation_id=parent_delegation_id,
        origin_task_id=origin_task_id,
        delegation_adapter=delegation_adapter,
        bus=bus,
        workdir=workdir,
    )
    runner.start()
    return runner
