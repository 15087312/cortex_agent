"""工作流式思维内核 (WorkflowThinker)

用图状态机与工作流范式（State Graph / Workflow Engine）完全等价复刻
原 ContinuousThinker + ModelRunner 的双层认知与执行逻辑。

设计要点与对齐契约：
1. 双层上下文隔离：
   - 外层认知工作流（Round Loop）：ContextPrepNode -> ModelDecisionNode -> ControlEvaluationNode
   - 内层操作工作流（Turn ReAct Loop）：ModelInferenceNode <-> ToolExecutionNode
2. 状态机节点定义：
   - ContextPrepNode：检索向量/关键词事件记忆、提取黑板切片、拉取感知与良知、组装 Prompt
   - ModelInferenceNode：调用 LLM 获取思考与工具调用 (tool_calls)
   - ToolExecutionNode：安全门拦截、执行工具、格式化工具结果帧
   - ControlEvaluationNode：评估 continue_thinking 决策、委托事件、轮次约束、文本兜底、重复检测
   - DelegationSuspendNode：跨模型委托挂起与异步唤醒路由
3. 接口 100% 兼容 ContinuousThinker，供任何使用方无缝替换。
"""
from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from infra.error_bus import ErrorContext, get_error_bus
from modules.thinking.core.control_tools import (
    ThinkingControlDecision,
    ThinkingTaskContext,
)
from modules.thinking.core.process_collector import (
    ThinkingProcessCollector,
    ThinkingProcessSnapshot,
    create_thinking_process_collector,
)
from utils.logger import setup_logger
from utils.suspension import pausable_wait_for

logger = setup_logger(__name__)

# 防编造硬约束（原 _build_final_synthesis_prompt 的 evidence_rule，2026-11-25 前移到任务契约）。
# 放在每轮的 prompt 里，零额外模型调用；只在"无真实工具/专家结果"时约束模型不得陈述外部事实。
EVIDENCE_RULE_HINT = (
    "- 【事实边界】涉及桌面/文件/网页/系统状态等外部事实时，"
    "只能基于真实成功的工具/专家结果作答；未取得结果时明确说明尚未获取或调用失败，"
    "不得编造软件列表、文件列表、网页内容或观察结论。"
)


@dataclass
class WorkflowThinkingState:
    """思维工作流的统一状态载荷 (Blackboard / Execution Context)"""
    session_id: str
    question: str
    model_id: str = ""
    tier: str = "large"
    round_num: int = 0
    max_rounds: int = 30
    running: bool = True
    
    # 当前轮次上下文
    current_prompt: str = ""
    current_thought: str = ""
    current_duration_ms: float = 0.0
    current_result: Dict[str, Any] = field(default_factory=dict)
    
    # 控制与决策
    control_decision: Optional[ThinkingControlDecision] = None
    last_control_data: Optional[Dict[str, Any]] = None
    delegation_results: List[Dict[str, Any]] = field(default_factory=list)
    pending_delegations: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    
    # 历史累积
    history_thoughts: List[str] = field(default_factory=list)
    results: List[Dict[str, Any]] = field(default_factory=list)
    
    # 流程控制标志
    should_break: bool = False
    break_reason: str = ""
    consecutive_dup_count: int = 0
    wait_seconds_override: Optional[float] = None
    empty_summary_rejected: bool = False


class WorkflowThinker:
    """工作流式思维内核

    功能上与 ContinuousThinker 100% 保持一致，但内部完全由显式状态机与工作流节点调度驱动。
    """

    SINGLE_THINK_TIMEOUT = 120.0
    MAX_THINK_RETRIES = 3

# @link:block FnModulesThinkingCoreWorkflowThinkerInit_a2b1d9 = Structure
    def __init__(
        self,
        think_fn: Optional[Callable[[str], Awaitable[str]]] = None,
        max_rounds: int = 30,
        interval: float = 3.0,
        memory_manager: Optional[Any] = None,
        session_id: Optional[str] = None,
        model_id: str = "",
        tier: str = "large",
        task_context: Optional[ThinkingTaskContext] = None,
        prompt_builder: Optional[Callable[..., Any]] = None,
        process_collector: Optional[ThinkingProcessCollector] = None,
        blackboard: Optional[Any] = None,
        runner_ref: Optional[Any] = None,
        synthesis_fn: Optional[Callable[[str], Awaitable[str]]] = None,
    ):
        self.think_fn = think_fn
        self.synthesis_fn = synthesis_fn
        self.max_rounds = max_rounds
        self.interval = interval
        self.memory = memory_manager
        self._session_id: str = session_id or str(uuid.uuid4())
        self._model_id = model_id
        self._identity_name = ""
        self._tier = tier
        self._task_context = task_context
        self._blackboard = blackboard
        self._runner_ref = runner_ref
        self._external_prompt_builder = prompt_builder
        self._process_collector = process_collector or create_thinking_process_collector()

        self._persistent_prompts: List[str] = []
        self._transient_prompts: List[str] = []
        self._memory_focus: Optional[Dict[str, float]] = None
        self.history_thoughts: List[str] = []
        self._running = False
        self.logger = setup_logger("workflow_thinker")

        self.notebook: Optional[Any] = None
        try:
            from modules.memory.utils.task_notebook import TaskNotebook
            self.notebook = TaskNotebook(self._session_id)
        except (ImportError, OSError, RuntimeError) as _exc:
            logger.warning("[__init__] 初始化 TaskNotebook 失败，将无笔记本运行: %s", _exc)

        self._pending_delegations: Dict[str, Dict[str, Any]] = {}
        self._completed_delegations: Dict[str, Dict[str, Any]] = {}
        self._delegation_results: List[Dict[str, Any]] = []
        self._last_control_data: Optional[Dict[str, Any]] = None
        self._last_control_decision: Optional[ThinkingControlDecision] = None
        self._last_process_snapshot: Optional[ThinkingProcessSnapshot] = None
        self._context_tokens: int = 0

        # 兼容旧版传入的 MemoryManager：把本次会话 ID 同步给它
        if self.memory is not None:
            set_sid = getattr(self.memory, "set_session_id", None)
            if callable(set_sid):
                try:
                    set_sid(self._session_id)
                except Exception as e:
                    self.logger.warning(f"[WorkflowThinker] memory.set_session_id 失败: {type(e).__name__}: {e}")
        self._topology_projector: Optional[Any] = None
        try:
            from modules.thinking.core.workflow_projection import WorkflowTopologyProjector
            self._topology_projector = WorkflowTopologyProjector(self._session_id)
            self._topology_projector.set_topology(
                nodes=["prep", "inference", "control", "finalize"],
                edges=[
                    {"from": "prep", "to": "inference"},
                    {"from": "inference", "to": "control"},
                    {"from": "control", "to": "prep"},
                    {"from": "control", "to": "finalize"},
                ],
            )
        except Exception as e:
            self.logger.warning(f"[WorkflowThinker] 初始化拓扑投影器失败，将跳过拓扑事件: {type(e).__name__}: {e}")
            self._topology_projector = None

    # ── 外部属性与接口对齐 ──

# @link:block FnModulesThinkingCoreWorkflowThinkerResetForContinuation_f10737 = Structure
    def reset_for_continuation(self) -> None:
        """重置状态用于被唤醒后的继续（保留记忆和已完成委托结果）"""
        # 续跑时 continuous_think() 会清空 _pending_delegations，
        # 先把已完成/失败的委托结果归档到 _completed_delegations，避免唤醒后丢结果。
        if not hasattr(self, "_completed_delegations"):
            self._completed_delegations = {}
        for did, info in list(getattr(self, "_pending_delegations", {}).items()):
            if isinstance(info, dict) and info.get("status") in ("completed", "failed"):
                self._completed_delegations[did] = dict(info)
        # 封顶已归档委托记录，防止长会话无限累积
        while len(self._completed_delegations) > 64:
            self._completed_delegations.pop(next(iter(self._completed_delegations)))
        self.history_thoughts = self.history_thoughts[-5:] if self.history_thoughts else []
        # 记忆焦点是"当前任务"级设置：任务结束被唤醒后不再沿用
        self.set_memory_focus(None)
        self.logger.debug("[WorkflowThinker] 已重置状态用于继续任务")

# @link:block FnModulesThinkingCoreWorkflowThinkerProcessDelegationResponse_11cebb = Structure
    def _process_delegation_response(
        self,
        response_msg: str,
        delegation_id: str = "",
        failed: bool = False,
    ) -> bool:
        """处理来自专家的委托回复，更新本地状态

        failed=True 表示委托本身失败（runner 创建失败/被拒），
        状态记为 failed 而非 completed，避免调用方误以为拿到了结果。
        返回 True 表示成功匹配并更新；False 表示忽略（缺少 id、已终态、陈旧返工回复或失配丢弃）。
        """
        if not delegation_id:
            self.logger.warning("[委托响应处理] 缺少 delegation_id，无法更新委托状态")
            return False
        _match_id = delegation_id
        if delegation_id not in self._pending_delegations:
            # 已归档的历史委托（如返工前的旧 delegation_id）迟到回复严禁走唯一 pending 兜底，
            # 否则会劫持当前正在等待的新返工委托。
            if delegation_id in (getattr(self, "_completed_delegations", None) or {}):
                self.logger.warning(
                    "[委托响应处理] 忽略已归档历史委托 %s 的迟到响应，防止劫持当前 pending",
                    delegation_id,
                )
                return False
            # 静默失配是委托卡死的头号元凶：回传的 delegation_id 与本地登记 key
            # 不一致时，原本直接 return，pending 永不完成、父级空等到超时。
            # 若本地恰有唯一 pending 委托，兜底匹配它并显式告警；多候选则不猜。
            _live = [
                k for k, v in self._pending_delegations.items()
                if isinstance(v, dict) and v.get("status") == "pending"
            ]
            if len(_live) == 1:
                _match_id = _live[0]
                self.logger.warning(
                    "[委托响应处理] delegation_id=%s 未命中本地记录，"
                    "按唯一 pending 兜底匹配: %s (keys=%s)",
                    delegation_id, _match_id, list(self._pending_delegations.keys()),
                )
            else:
                self.logger.warning(
                    "[委托响应处理] delegation_id=%s 未命中本地记录且无法兜底，"
                    "丢弃响应 (pending=%s)",
                    delegation_id, _live,
                )
                return False
        if _match_id in self._pending_delegations:
            existing = self._pending_delegations[_match_id]
            if isinstance(existing, dict) and existing.get("status") in ("completed", "failed"):
                self.logger.warning(
                    "[委托响应处理] 委托 %s 已处于终态 %s，忽略重复/迟到响应",
                    _match_id, existing.get("status"),
                )
                return False
            status = "failed" if failed else "completed"
            self._pending_delegations[_match_id]["status"] = status
            self._pending_delegations[_match_id]["result_received"] = not failed
            self._pending_delegations[_match_id]["reply_time"] = time.time()
            self._pending_delegations[_match_id]["response"] = response_msg
            if failed:
                self._pending_delegations[_match_id]["error"] = response_msg
            self.logger.info(f"[委托响应处理] 本地记录已更新: {_match_id} → {status}")

        # 同步黑板状态（如果存在且能匹配）——必须用与本地一致的 status，失败写 failed，
        # 否则黑板永远显示 completed，query/inspect_delegation 无法看到失败。
        blackboard = getattr(self, "_blackboard", None)
        if blackboard is not None:
            try:
                bb_status = "failed" if failed else "completed"
                blackboard.update_delegation_status(
                    delegation_id=_match_id,
                    status=bb_status,
                    metadata={"response": response_msg},
                    error=response_msg if failed else "",
                )
            except Exception as e:
                self.logger.warning(
                    f"[Blackboard] 委托状态更新失败 (delegation_id={_match_id}, status={bb_status}): {type(e).__name__}: {e}",
                    exc_info=True,
                )
        return True

# @link:block FnModulesThinkingCoreWorkflowThinkerClearMemory_85344b = Structure
    def clear_memory(self) -> None:
        """清除短期记忆和记事本（兼容旧版 MemoryManager 接口）"""
        self.set_memory_focus(None)
        history = getattr(self, "history_thoughts", None)
        if history is not None:
            history.clear()
        if self.memory is not None:
            try:
                clear_short = getattr(self.memory, "clear_short_term", None)
                if callable(clear_short):
                    clear_short()
                elif hasattr(self.memory, "clear"):
                    self.memory.clear()
            except Exception as e:
                self.logger.warning(f"[WorkflowThinker] 清除记忆异常: {type(e).__name__}: {e}")
        notebook = getattr(self, "notebook", None)
        if notebook is not None:
            try:
                notebook.clear()
            except (OSError, RuntimeError, AttributeError, ValueError) as e:
                self.logger.warning(f"[WorkflowThinker] 清除记事本异常: {type(e).__name__}: {e}")

# @link:block FnModulesThinkingCoreWorkflowThinkerClose_fcae7a = Structure
    async def close(self) -> None:
        """关闭资源"""
        self.clear_memory()
        self.clear_external_prompts()
        self.logger.info("WorkflowThinker 已关闭")

# @link:block FnModulesThinkingCoreWorkflowThinkerAenter_84d436 = Structure
    async def __aenter__(self) -> WorkflowThinker:
        return self

# @link:block FnModulesThinkingCoreWorkflowThinkerAexit_3a7a7c = Structure
    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

# @link:block FnModulesThinkingCoreWorkflowThinkerGetDialog_615a1b = Structure
    @property
    def _get_dialog(self) -> Optional[Any]:
        return self._blackboard

# @link:block FnModulesThinkingCoreWorkflowThinkerSetThinkFn_1f3416 = Structure
    def set_think_fn(self, think_fn: Callable[[str], Awaitable[str]]) -> None:
        self.think_fn = think_fn
        self.logger.info("思考函数已注入")

# @link:block FnModulesThinkingCoreWorkflowThinkerAddExternalPrompt_33a75f = Structure
    def add_external_prompt(self, prompt: str, persistent: bool = False) -> None:
        if persistent:
            self._persistent_prompts.append(prompt)
        else:
            self._transient_prompts.append(prompt)

# @link:block FnModulesThinkingCoreWorkflowThinkerGetExternalPrompts_6ef528 = Structure
    def get_external_prompts(self) -> List[str]:
        return self._persistent_prompts + self._transient_prompts

# @link:block FnModulesThinkingCoreWorkflowThinkerClearExternalPrompts_6626c3 = Structure
    def clear_external_prompts(self) -> None:
        self._persistent_prompts.clear()
        self._transient_prompts.clear()

# @link:block FnModulesThinkingCoreWorkflowThinkerSetMemoryFocus_d7450c = Structure
    def set_memory_focus(self, focus: Optional[Dict[str, float]]) -> None:
        self._memory_focus = focus

# @link:block FnModulesThinkingCoreWorkflowThinkerRecordControlDecision_071eb8 = Structure
    def record_control_decision(self, data: Dict[str, Any]) -> None:
        self._last_control_data = data

# @link:block FnModulesThinkingCoreWorkflowThinkerRecordDelegation_02b29f = Structure
    def record_delegation(self, role: str, task: str, result: Any = None) -> None:
        probe_id = ""
        task_id = ""
        if isinstance(result, dict):
            probe_id = result.get("probe_id", "") or result.get("metadata", {}).get("probe_id", "")
            task_id = result.get("task_id", "") or result.get("metadata", {}).get("task_id", "")
        else:
            meta = getattr(result, "metadata", None)
            if isinstance(meta, dict):
                probe_id = meta.get("probe_id", "")
                task_id = meta.get("task_id", "")

        delegation_key = probe_id or task_id or f"{role}::{task[:60]}"
        is_success = True
        error_msg = ""
        if isinstance(result, dict):
            is_success = result.get("success", True)
            error_msg = result.get("error", "")
        elif hasattr(result, "success"):
            is_success = bool(getattr(result, "success", True))
            error_msg = getattr(result, "error", "")

        if is_success:
            if delegation_key not in self._pending_delegations:
                self._pending_delegations[delegation_key] = {
                    "round": len(self.history_thoughts) + 1,
                    "role": role,
                    "task": task[:120],
                    "status": "pending",
                    "timestamp": time.time(),
                }
                self._delegation_results.append({"role": role, "task": task[:120], "success": True})
            else:
                self.logger.warning(f"[工作流直通委托] 重复委托 key={delegation_key}，跳过")
        else:
            self._delegation_results.append({
                "role": role,
                "task": task[:120],
                "success": False,
                "error": error_msg or "委托失败：无法找到匹配的专家角色",
            })

# @link:block FnModulesThinkingCoreWorkflowThinkerGetProcessSnapshot_fca7e7 = Structure
    def get_process_snapshot(self) -> Optional[ThinkingProcessSnapshot]:
        if self._last_process_snapshot is not None:
            return self._last_process_snapshot
        if getattr(self, "_process_collector", None):
            if hasattr(self._process_collector, "snapshot"):
                return self._process_collector.snapshot()
            if hasattr(self._process_collector, "get_snapshot"):
                return self._process_collector.get_snapshot()
        return None

# @link:block FnModulesThinkingCoreWorkflowThinkerBuildDelegationStatusSection_8ad803 = Structure
    def _build_delegation_status_section(self) -> str:
        completed = getattr(self, "_completed_delegations", None) or {}
        pending = getattr(self, "_pending_delegations", None) or {}
        merged: Dict[str, Dict[str, Any]] = {}
        merged.update(completed)
        merged.update(pending)
        if not merged:
            return ""
        lines = ["【当前委托状态与已返回结果】"]
        for did, info in merged.items():
            status = info.get("status", "pending")
            role = info.get("role", "unknown")
            task = info.get("task", "")
            line = f"- 委托 [{did}] ({role}): 状态={status}, 任务={task}"
            resp = str(info.get("response", "") or "").strip()
            if resp:
                line += f"\n  返回结果: {resp}"
            lines.append(line)
        return "\n".join(lines)

    # ── 工具函数与静态方法 ──

# @link:block FnModulesThinkingCoreWorkflowThinkerStripControlMarkers_8c03d6 = Structure
    @staticmethod
    def _strip_control_markers(text: str) -> str:
        import re
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

# @link:block FnModulesThinkingCoreWorkflowThinkerJaccardSimilarity_918a8f = Structure
    @staticmethod
    def _jaccard_similarity(s1: str, s2: str, n: int = 4) -> float:
        if len(s1) < n or len(s2) < n:
            return 0.0
        set1 = {s1[i:i + n] for i in range(len(s1) - n + 1)}
        set2 = {s2[i:i + n] for i in range(len(s2) - n + 1)}
        union = len(set1 | set2)
        return len(set1 & set2) / union if union > 0 else 0.0

# @link:block FnModulesThinkingCoreWorkflowThinkerSelectFinalResult_315c6a = Structure
    def _select_final_result(
        self,
        results: List[Dict[str, Any]],
        control_decision: Optional[ThinkingControlDecision] = None,
    ) -> str:
        if not results:
            return ""
        for r in reversed(results):
            final_out = str(r.get("final_output", "") or "").strip()
            if final_out:
                return self._strip_control_markers(final_out)
        for r in reversed(results):
            thought = str(r.get("thought", "") or "").strip()
            if thought:
                return self._strip_control_markers(thought)
        return ""

# @link:block FnModulesThinkingCoreWorkflowThinkerNormalizeThinkResult_bf8e40 = Structure
    def _normalize_think_result(self, res: Any) -> Dict[str, Any]:
        if isinstance(res, dict):
            return res
        if res is None:
            return {"thought": "", "is_finished": True}
        return {"thought": str(res)}

# @link:block FnModulesThinkingCoreWorkflowThinkerParseWaitSeconds_34911f = Structure
    def _parse_wait_seconds(self, thought: str) -> float:
        return self.interval

# @link:block FnModulesThinkingCoreWorkflowThinkerConsumeExternalGuidance_18edbc = Structure
    def _consume_external_guidance(self) -> str:
        """消费外部引导文本。"""
        try:
            from modules.thinking.context.manager import ContextManager
            result = ContextManager.build_external_guidance(
                persistent_prompts=getattr(self, "_persistent_prompts", []),
                transient_prompts=getattr(self, "_transient_prompts", []),
            )
            if hasattr(self, "_transient_prompts"):
                self._transient_prompts.clear()
            return result
        except Exception as e:
            self.logger.warning(
                f"[WorkflowThinker] ContextManager.build_external_guidance 失败，回退纯文本拼接: {type(e).__name__}: {e}"
            )
            persistent = getattr(self, "_persistent_prompts", [])
            transient = getattr(self, "_transient_prompts", [])
            res = "\n".join(persistent + transient).strip()
            if hasattr(self, "_transient_prompts"):
                self._transient_prompts.clear()
            return res

    # ── 节点 1：上下文准备工作流节点 (ContextPrepNode) ──
    # @link:block ThinkLoop_Retrieve = Retrieve
    async def _node_context_prep(self, state: WorkflowThinkingState) -> None:
        """从各上下文源（记忆、黑板、感知、记事本）拉取数据并拼装 Prompt"""
        state.current_prompt = await self._build_prompt(state.question, round_num=state.round_num)

# @link:block FnModulesThinkingCoreWorkflowThinkerBuildPrompt_ad0654 = Structure
    async def _build_prompt(self, initial_question: str, round_num: int = 0) -> str:
        """构建当前轮 prompt — TurnContext 池化 + PromptComposer"""
        import inspect

        from config.prompts.composer import PromptComposer
        from modules.thinking.context.pool import ContextFragment, TurnContext

        pool = TurnContext()
        role = getattr(self, "_role", "orchestrator")

        if initial_question:
            pool.add(ContextFragment("task", initial_question, ("large", "supervisor", "expert"), "用户提问", 5))

        # 外部引导
        external_guidance = self._consume_external_guidance()
        if external_guidance:
            pool.add(ContextFragment("guidance", external_guidance, ("large", "supervisor"), "系统指令", 10))

        # 任务契约
        task_contract = self._build_task_contract_section(getattr(self, "_task_context", None))
        if task_contract:
            pool.add(ContextFragment("task_contract", task_contract, ("large", "supervisor", "expert"), "任务契约", 12))

        # 记事本
        notebook = getattr(self, "notebook", None)
        notebook_status = notebook.content if notebook is not None else ""
        if notebook is not None and notebook_status.strip() != "任务刚开始，请制定初步计划。":
            pool.add(ContextFragment("notebook", notebook_status, ("large",), "当前任务进度记事本", 15))

        # 历史输出
        history = getattr(self, "history_thoughts", [])
        history_output = "\n".join(history[:-1]) if len(history) > 1 else ""
        if history_output:
            pool.add(ContextFragment("history", history_output, ("large",), "历史输出（不得重复）", 20))

        # 事件记忆（全局记忆）注入
        try:
            from infra.memory_scope import (
                MemoryAccessContext,
                build_canonical_owner_id,
                normalize_caller_tier,
                resolve_memory_access,
            )
            from modules.memory.event_retrieval import get_event_retrieval

            retrieval = get_event_retrieval()
            tier = getattr(self, "_tier", "large")
            runner = getattr(self, "_runner_ref", None)
            instance_id = str(getattr(runner, "_instance_id", "") or "")
            model_id = instance_id or getattr(self, "_model_id", "")
            norm_tier = normalize_caller_tier(tier) or tier
            owner_id = build_canonical_owner_id(norm_tier, model_id) if norm_tier and model_id else None
            owner_aliases: List[str] = []
            ident_name = str(getattr(self, "_identity_name", "") or "").strip()
            if not ident_name:
                runner_ref = getattr(self, "_runner_ref", None)
                ident_obj = getattr(runner_ref, "identity", None) if runner_ref is not None else None
                ident_name = str(getattr(ident_obj, "name", "") or "").strip()
            if not ident_name and norm_tier == "large":
                try:
                    from modules.thinking.identity import get_identities
                    identities = get_identities() or {}
                    for _k, _v in identities.items():
                        if isinstance(_v, dict) and _v.get("tier") == "large" and _v.get("name"):
                            ident_name = str(_v["name"]).strip()
                            break
                except (ImportError, KeyError, AttributeError, RuntimeError):
                    pass
            if ident_name:
                owner_aliases.append(ident_name)
            if not owner_id:
                raise ValueError("缺少授权记忆身份")
            mem_ctx = MemoryAccessContext(
                caller_tier=norm_tier, caller_model_id=model_id, caller_instance_id=instance_id,
                caller_owner_id=owner_id, owner_aliases=tuple(owner_aliases), identity_name=ident_name,
                session_id=str(getattr(self, "_session_id", "") or ""),
                task_id=str(getattr(runner, "_origin_task_id", "") or getattr(runner, "_task_id", "") or ""),
                source="workflow_thinker", scope="global",
            )
            decision = resolve_memory_access("read", requested_owner_id="", ctx=mem_ctx)
            if not decision.allowed or not decision.allowed_owner_ids:
                raise ValueError("当前角色无权读取记忆")
            owner_ids = decision.allowed_owner_ids
            has_conversation = len(history) > 0
            events = []
            memory_focus = getattr(self, "_memory_focus", None)
            if memory_focus:
                try:
                    events = await asyncio.wait_for(
                        retrieval.retrieve_mixed(
                            mix=memory_focus,
                            max_results=5,
                            threshold=0.10,
                            owner_id=owner_id,
                            owner_ids=owner_ids,
                            include_shared=True, session_id=mem_ctx.session_id, task_id=mem_ctx.task_id,
                        ),
                        timeout=10,
                    )
                except TypeError:
                    events = await asyncio.wait_for(
                        retrieval.retrieve_mixed(
                            mix=memory_focus, max_results=5, threshold=0.10, owner_id=owner_id,
                        ),
                        timeout=10,
                    )
            elif has_conversation or initial_question:
                try:
                    events = await asyncio.wait_for(
                        retrieval.retrieve(
                            query=initial_question or "",
                            max_results=5,
                            threshold=0.10,
                            owner_id=owner_id,
                            owner_ids=owner_ids,
                            include_shared=True, session_id=mem_ctx.session_id, task_id=mem_ctx.task_id,
                        ),
                        timeout=10,
                    )
                except TypeError:
                    events = await asyncio.wait_for(
                        retrieval.retrieve(
                            query=initial_question or "", max_results=5, threshold=0.10, owner_id=owner_id,
                        ),
                        timeout=10,
                    )
            if events:
                self._injected_event_ids = [
                    str(getattr(ev, "id", "") or "").strip()
                    for ev in events
                    if str(getattr(ev, "id", "") or "").strip()
                ]
                parts = [
                    "【曾经发生的事】",
                    "（以下为曾经发生的事，是过去的历史事件记忆，仅供参考。"
                    "回答请优先基于当前会话的【对话历史】进行，不要把下列过去的任务当作当前任务执行）",
                ]
                # 让模型和前端能看出本轮记忆来自焦点检索，便于调参与排错
                active_focus = getattr(self, "_memory_focus", None)
                if active_focus:
                    focus_text = "、".join(
                        f"{k} {float(v):.0%}" for k, v in active_focus.items()
                    )
                    parts.append(f"（检索焦点：{focus_text}；历史记忆按各主题权重分配条数）")
                for i, ev in enumerate(events, 1):
                    date = str(getattr(ev, "time", "") or "")[:10] or "未知日期"
                    ev_type = getattr(ev, "type", "fact")
                    importance = getattr(ev, "importance", 0.0)
                    parts.append(f"  [{i}] (日期={date}, 类型={ev_type}, 重要性={importance:.1f})")
                    parts.append(f"    内容: {getattr(ev, 'fact', '')}")
                    latest = getattr(ev, "latest_event", None)
                    if latest:
                        parts.append(f"    后续记录（{latest['status']}）{latest['fact']}")
                    lesson = getattr(ev, "lesson", "")
                    if lesson:
                        parts.append(f"    经验: {lesson}")
                    keywords = getattr(ev, "keywords", None)
                    if keywords:
                        parts.append(f"    标签: {', '.join(keywords)}")
                    conflict_with = getattr(ev, "conflict_with", None)
                    if conflict_with:
                        parts.append(f"    冲突更新(关联旧记录): {', '.join(conflict_with)}")
                pool.add(ContextFragment("memory", "\n".join(parts), ("orchestrator", "supervisor", "expert"), "历史记忆", 30))
                try:
                    from modules.thinking.core.model_runner import _session_memory_context
                    _session_memory_context[self._session_id] = "\n".join(parts)
                except Exception as e:
                    self.logger.warning(f"[记忆上下文缓存] 写入失败 (非致命): {type(e).__name__}: {e}")
        except Exception as e:
            self.logger.warning(f"[事件检索] 失败，本轮无历史事件记忆: {type(e).__name__}: {e}")

        # 感知上下文
        try:
            from modules.thinking.context.sources.perception_source import PerceptionSource
            res = PerceptionSource().collect()
            frag = await res if inspect.isawaitable(res) else res
            if frag is not None and getattr(frag, "content", None):
                pool.add(frag)
        except Exception as e:
            self.logger.warning(f"[感知上下文] 收集失败: {type(e).__name__}: {e}")

        # 外部 prompt builder（黑板）
        ext_builder = getattr(self, "_external_prompt_builder", None)
        if ext_builder is not None:
            try:
                if inspect.iscoroutinefunction(ext_builder):
                    external_section = await ext_builder(round_num=round_num)
                else:
                    external_section = ext_builder(round_num=round_num)
                if external_section:
                    pool.add(ContextFragment("blackboard", str(external_section).strip(), ("large",), "协作上下文", 50))
            except Exception as e:
                self.logger.warning(
                    f"[黑板外部 prompt builder] 调用失败 (session={(self._session_id or '')[:8]}, model={self._model_id}): {type(e).__name__}: {e}",
                    exc_info=True,
                )

        # 委托状态
        delegation_status = self._build_delegation_status_section()
        if delegation_status:
            pool.add(ContextFragment("delegation", delegation_status, ("large", "supervisor"), "委托链（协作过程）", 60))

        # 技能建议
        try:
            from config.settings import settings as _sk_cfg
            if not getattr(_sk_cfg, "SKILLS_ENABLED", True):
                pass
            elif getattr(_sk_cfg, "get_system_override", lambda _r: "")(role):
                pass
            else:
                from modules.thinking.skills import get_skill_manager
                runner = getattr(self, "_runner_ref", None)
                if not (runner and getattr(runner, "_active_skill", None)):
                    forced = ""
                    get_forced = getattr(_sk_cfg, "get_forced_skill", None)
                    if callable(get_forced):
                        try:
                            forced = get_forced()
                        except Exception as e:
                            self.logger.warning(f"[技能建议] 读取 forced_skill 失败: {type(e).__name__}: {e}")
                            forced = ""
                    suggested = None
                    if forced:
                        _fs = get_skill_manager().get_skill(forced)
                        suggested = _fs if (_fs and _fs.enabled) else None
                    if not suggested and not forced:
                        suggested = get_skill_manager().match_skill(initial_question)
                    if suggested:
                        if forced:
                            pool.add(ContextFragment(
                                "skill_suggestion",
                                f"【强制技能】系统已强制使用技能「{suggested.name}」，无需手动激活。",
                                ("large",), "技能建议", 70,
                            ))
                        else:
                            pool.add(ContextFragment(
                                "skill_suggestion",
                                f"【建议技能】当前场景推荐激活「{suggested.name}」，可用 request_skill(skill_id='{suggested.id}') 激活",
                                ("large",), "技能建议", 70,
                            ))
        except Exception as e:
            self.logger.warning(f"[技能建议] 获取失败，跳过技能推荐: {type(e).__name__}: {e}")

        try:
            from config.settings import settings as _cfg
            from modules.thinking.identity import ModelIdentity

            runner = getattr(self, "_runner_ref", None)
            identity = getattr(getattr(runner, "instance", None), "identity", None)
            if (
                isinstance(identity, ModelIdentity)
                and isinstance(getattr(identity, "context_length", 0), int)
                and identity.context_length > 0
            ):
                self._context_window_size = identity.context_length
            else:
                self._context_window_size = _cfg.get_context_length(self._tier)
        except Exception as e:
            self.logger.warning(f"[WorkflowThinker] 获取上下文窗口大小失败，回退默认 128000: {type(e).__name__}: {e}")
            self._context_window_size = 128000

        composer = PromptComposer()
        prompt = composer.build(
            pool,
            role=role,
            tier=getattr(self, "_tier", "large"),
            question=initial_question,
            context_length=getattr(self, "_context_window_size", 0),
        )

        try:
            from modules.thinking.context.compression import get_compression_engine
            self._context_tokens = get_compression_engine().estimate_tokens(prompt)
        except Exception as e:
            self.logger.warning(f"[WorkflowThinker] 估算上下文 token 数失败，回退 0: {type(e).__name__}: {e}")
            self._context_tokens = 0

        return prompt

    # ── 节点 2：单步思考执行节点 (ModelInferenceNode) ──

    # @link:block ThinkStep
    async def think_once(self, prompt: str, question: str = "") -> Dict[str, Any]:
        """执行单次思考生成，带活动时钟静默超时与重试兜底"""
        # @link:block ThinkStep_Guard = Guard
        if not self.think_fn:
            self.logger.warning("未配置思考函数")
            return {"thought": "", "duration_ms": 0, "error": "思考函数未配置"}

        # 兼容 __slots__ 或只读 mock runner 的 EAFP 写法，仅忽略 AttributeError
        try:
            runner = getattr(self, "_runner_ref", None)
            if runner is not None:
                runner._current_question = question or ""
        except AttributeError as _exc:
            logger.debug("[think_once] 写入 runner._current_question 跳过: %s", _exc)

        _timeout = getattr(getattr(self, "_runner_ref", None), "THINK_TIMEOUT", None) or self.SINGLE_THINK_TIMEOUT
        _max_wall = self._think_max_wall()
        clock = self._activity_clock()

        retries = 0
        last_error = ""
        # @link:block ThinkStep_Think = Think
        while retries < self.MAX_THINK_RETRIES:
            try:
                start_time = time.time()
                if hasattr(clock, "touch"):
                    clock.touch("think_once_start")
                # 兼容 monkeypatch 的 pausable_wait_for
                import sys
                ctc_mod = sys.modules.get("modules.thinking.core.continuous_thinker")
                pwf = getattr(ctc_mod, "pausable_wait_for", pausable_wait_for)

                thought = await pwf(
                    self.think_fn(prompt),
                    timeout=_timeout,
                    activity=clock if hasattr(clock, "touch") else None,
                    max_wall=_max_wall,
                )
                duration_ms = (time.time() - start_time) * 1000
                thought_str = str(thought or "")

                # @link:block ThinkStep_Write = Write · Throttle
                if hasattr(self, "history_thoughts"):
                    self.history_thoughts.append(thought_str)
                dialog = getattr(self, "_get_dialog", None)
                if dialog and getattr(self, "_model_id", "") and thought_str:
                    try:
                        dialog.write_thought(
                            model_id=self._model_id,
                            tier=getattr(self, "_tier", "large"),
                            content=thought_str,
                            round_num=len(self.history_thoughts),
                        )
                    except Exception as _dlg_err:
                        self.logger.warning(f"[SharedDialog] 写入失败 (非致命): {type(_dlg_err).__name__}: {_dlg_err}")
                return {"thought": thought_str, "duration_ms": duration_ms}
            except asyncio.TimeoutError:
                retries += 1
                last_error = f"单次思考静默超时（>{_timeout}s）"
                self.logger.warning(f"[工作流思考] {last_error} (第 {retries}/{self.MAX_THINK_RETRIES} 次)")
                if retries < self.MAX_THINK_RETRIES:
                    self._notify_timeout_retry(retries)
                    self._request_resume()
                    await asyncio.sleep(0.5)
                else:
                    try:
                        get_error_bus().report_error(
                            asyncio.TimeoutError(last_error),
                            ErrorContext(module="workflow_thinker", function="think_once"),
                        )
                    except (RuntimeError, AttributeError) as _exc:
                        logger.warning("[think_once] 上报超时错误至 ErrorBus 失败: %s", _exc)
                    if hasattr(self, "history_thoughts"):
                        self.history_thoughts.append("[思考超时]")
                    dialog = getattr(self, "_get_dialog", None)
                    if dialog and getattr(self, "_model_id", ""):
                        try:
                            dialog.write_thought(
                                model_id=self._model_id,
                                tier=getattr(self, "_tier", "large"),
                                content="[思考超时]",
                                round_num=len(getattr(self, "history_thoughts", [])),
                            )
                        except Exception as _dlg_err:
                            self.logger.warning(f"[SharedDialog] 超时写入失败 (非致命): {type(_dlg_err).__name__}: {_dlg_err}")
                    # 兜底产出 result_summary：否则 _write_final_result 无 summary 可写，
                    # 编排器拿不到任何结果 → 用户看到「没反应」。这是 0.1.0 有、
                    # workflow 引擎早期重构时丢失的关键容错。
                    _runner = getattr(self, "_runner_ref", None)
                    if _runner is not None:
                        _runner._last_generation_failed = True
                        _runner._last_generation_error = last_error[:500]
                    self.record_control_decision({
                        "continue": False,
                        "result_summary": f"[思考超时] 本轮思考超过 {_timeout}s 未完成。请重试或更换模型。",
                        "failed": True,
                    })
                    return {
                        "thought": "[思考超时]",
                        "duration_ms": 0,
                        "error": last_error,
                        "is_finished": True,
                    }
            except Exception as e:
                retries += 1
                last_error = str(e)
                self.logger.warning(f"[工作流思考] 第 {retries} 次尝试失败: {e}")
                if retries >= self.MAX_THINK_RETRIES:
                    break
                # 若工具链已有已完成进展，瞬态异常重试也启用断点续思考，避免重复执行有副作用的工具
                try:
                    from modules.thinking.core.resume_checkpoint import has_completed_tool_progress
                    _runner = getattr(self, "_runner_ref", None)
                    _cp = getattr(_runner, "_resume_context", None) if _runner is not None else None
                    if _cp and has_completed_tool_progress(_cp):
                        self._request_resume()
                except (ImportError, AttributeError, RuntimeError) as _exc:
                    logger.warning("[think_once] 检查断点续思考进度失败: %s", _exc)
                await asyncio.sleep(0.5)

        # @link:block ThinkStep_Emit = Emit
        # 异常耗尽重试后同样兜底 result_summary，并标记 failed=True 保留断点供上级续跑。
        _runner = getattr(self, "_runner_ref", None)
        if _runner is not None:
            _runner._last_generation_failed = True
            _runner._last_generation_error = last_error[:500]
        self.record_control_decision({
            "continue": False,
            "result_summary": f"[思考异常] 本轮思考失败：{last_error[:200]}。请重试或更换模型。",
            "failed": True,
        })
        return {
            "thought": f"思考异常: {last_error}",
            "duration_ms": 0,
            "error": last_error,
            "is_finished": True,
        }

# @link:block FnModulesThinkingCoreWorkflowThinkerThink_0655be = Structure
    async def think(self, question: str) -> Dict[str, Any]:
        """执行单次端到端思考，自动装配默认 think_fn（兼容历史接口）"""
        if self.think_fn is None:
            try:
                import modules.thinking.model_factory as mf_mod
                factory = mf_mod.get_model_factory()
                client = factory.get_client(self._tier) if factory else None
                if client and hasattr(client, "generate"):
                    self.think_fn = client.generate
                else:
                    return {"thought": "无法获取模型，跳过思考处理", "duration_ms": 0}
            except Exception as e:
                self.logger.warning(f"[think] 动态获取模型工厂失败: {e}")
                return {"thought": "无法获取模型，跳过思考处理", "duration_ms": 0}

        prompt = await self._build_prompt(question)
        return await self.think_once(prompt, question)

    # @link:block ThinkLoop_Think = Think
    async def _node_model_inference(self, state: WorkflowThinkingState) -> None:
        """执行模型推理节点"""
        raw_result = await self.think_once(state.current_prompt, state.question)
        state.current_result = self._normalize_think_result(raw_result)
        state.current_result["round"] = state.round_num
        state.current_thought = str(state.current_result.get("thought", "") or "").strip()
        state.current_duration_ms = float(state.current_result.get("duration_ms", 0) or 0)
        state.results.append(state.current_result)

    # ── 节点 3：控制流与状态转移判定节点 (ControlEvaluationNode) ──
    # @link:block ThinkLoop_Guard = Guard · Write
    async def _node_control_evaluation(self, state: WorkflowThinkingState) -> None:
        """评估控制工具、委托事件、去重、终止条件"""
        # 1. 从 _last_control_data 读取控制决策
        control_decision = None
        if self._last_control_data is not None:
            control_decision = ThinkingControlDecision.from_payload(self._last_control_data)
            self._last_control_decision = control_decision
            self._last_control_data = None
        elif self._last_control_decision and self._last_control_decision.should_continue:
            control_decision = self._last_control_decision

        # 2. 检测文本或决策终止信号
        text_stop = (
            '"continue": false' in state.current_thought
            or '"continue":false' in state.current_thought
            or 'continue_thinking: false' in state.current_thought
        )

        should_cont = True
        if control_decision is not None:
            should_cont = control_decision.should_continue
        elif text_stop:
            should_cont = False

        state.current_result["continue_thinking"] = should_cont
        state.control_decision = control_decision

        # 2. 检查跨模型委托（仅存在至少一条成功发起的委托时才挂起等待，避免纯失败记录误触发挂起并覆盖决策）
        if self._delegation_results:
            has_ok_deleg = any(
                not isinstance(d, dict) or d.get("success", True)
                for d in self._delegation_results
            )
            n_deleg = len(self._delegation_results)
            self._delegation_results.clear()
            if has_ok_deleg:
                self.logger.info(f"第 {state.round_num} 轮：检测到 {n_deleg} 个委托，挂起当前流等待结果")
                preserved_wait = (
                    control_decision.wait_seconds
                    if control_decision is not None and control_decision.wait_seconds is not None
                    else (
                        self._last_control_decision.wait_seconds
                        if self._last_control_decision is not None
                        else None
                    )
                )
                self._last_control_decision = ThinkingControlDecision(
                    should_continue=False,
                    wait_seconds=preserved_wait,
                    reason="已委托任务给专家/主管，等待异步结果返回",
                )
                state.should_break = True
                state.break_reason = "delegation"
                return
            self.logger.info(f"第 {state.round_num} 轮：忽略 {n_deleg} 条失败委托记录，不挂起等待")

        # 2.5 空 result_summary 单次打回保护（仅 large/supervisor，豁免 failed=True、有 pending 委托暂停及最后一轮）
        _has_real_pending = any(
            isinstance(v, dict) and v.get("status") == "pending"
            for k, v in (self._pending_delegations or {}).items()
            if k != "natural_delegation"
        )
        if (
            self._tier in ("large", "supervisor")
            and control_decision is not None
            and not control_decision.should_continue
            and not control_decision.failed
            and not (control_decision.result_summary or "").strip()
            and not _has_real_pending
            and state.round_num < state.max_rounds
            and not state.empty_summary_rejected
        ):
            self.logger.warning(
                f"第 {state.round_num} 轮：{self._tier} 调用 continue_thinking(false) 但 result_summary 为空，打回 1 次要求补全验收结论"
            )
            state.empty_summary_rejected = True
            self._last_control_decision = None
            state.control_decision = None
            state.current_result["continue_thinking"] = True
            self.add_external_prompt(
                "【系统退回】result_summary 为空，严禁以空摘要结束任务。"
                "请逐条对照验收标准，补充完整结论与核验证据后再调用 continue_thinking(continue=false, result_summary=...)。",
                persistent=False,
            )
            cleaned = self._strip_control_markers(state.current_thought)
            self._process_collector.record_step(
                round_num=state.round_num,
                content=cleaned,
                duration_ms=state.current_duration_ms,
                metadata={"has_control_decision": True, "empty_summary_rejected": True},
            )
            if self.notebook is not None:
                self.notebook.append(cleaned, is_finished=False)
            return

        # 3. 记录记事本与过程收集器
        # @link:block ThinkLoop_Write = Guard · Write
        cleaned = self._strip_control_markers(state.current_thought)
        self._process_collector.record_step(
            round_num=state.round_num,
            content=cleaned,
            duration_ms=state.current_duration_ms,
            metadata={"has_control_decision": control_decision is not None},
        )
        is_finished = bool(control_decision and not control_decision.should_continue)
        if self.notebook is not None:
            self.notebook.append(cleaned, is_finished=is_finished)

        # 4. 终止条件判定：显式 continue=false
        if control_decision is not None and not control_decision.should_continue:
            self.logger.info(f"第 {state.round_num} 轮：continue_thinking(false) 终止")
            state.should_break = True
            state.break_reason = "control_tool_stop"
            return

        # 5. 文本形式的 fallback 兜底（仅在无显式 continue_thinking 控制决策时生效，防止思考文本引述覆盖 continue=true）
        if control_decision is None and text_stop:
            self.logger.info(f"第 {state.round_num} 轮：文本 continue_thinking(false) 终止")
            state.should_break = True
            state.break_reason = "text_fallback_stop"
            return

        # 6. 重复思考死循环熔断（对比上一轮 results[-2] 与本轮，不与自己比较）
        # 跳过控制回执/合成占位符（如「【思考控制】继续思考」「【委托】…」），
        # 否则模型连续调用 continue_thinking(true) 时会把控制回执误判为重复思考而误熔断。
        _cur_thought = (state.current_thought or "").strip()
        _is_synthetic_thought = (
            _cur_thought.startswith("【思考控制】")
            or _cur_thought.startswith("【委托】")
        )
        if len(state.results) >= 2 and not _is_synthetic_thought:
            prev_thought = str(state.results[-2].get("thought", "") or "").strip()
            if prev_thought and state.current_thought:
                sim = self._jaccard_similarity(prev_thought, state.current_thought)
                avg_len = (len(prev_thought) + len(state.current_thought)) / 2
                dup_threshold = 0.30 if avg_len < 80 else (0.40 if avg_len < 200 else 0.50)
                if sim > dup_threshold:
                    state.consecutive_dup_count += 1
                    self.logger.info(
                        f"第 {state.round_num} 轮：检测到重复思考 (sim={sim:.2f}, 阈值={dup_threshold})，"
                        f"连续第 {state.consecutive_dup_count} 次"
                    )
                    if state.consecutive_dup_count >= 2:
                        self.logger.warning(f"第 {state.round_num} 轮：连续产生高度重复思考，触发安全熔断")
                        state.should_break = True
                        state.break_reason = "duplicate_break"
                        return
                    state.wait_seconds_override = 15.0
                else:
                    state.consecutive_dup_count = 0

# @link:block FnModulesThinkingCoreWorkflowThinkerSanitizeFinalContextText_0a75d1 = Structure
    def _sanitize_final_context_text(self, text: str, limit: int = 4000) -> str:
        """构建最终整合可见上下文时的安全清洗。"""
        import re
        cleaned = self._strip_control_markers(str(text or ""))
        # 函数调用标记只删调用本身（原 [^\n]* 会吃到行尾，把调用后的正常结论一起删掉）；
        # 纯说明性行（MessageBus / SharedDialog / probe_started）仍按整行清理。
        blocked_patterns = (
            r'probe_start\([^)]*\)',
            r'probe_started[^\n]*',
            r'MessageBus[^\n]*',
            r'SharedDialog[^\n]*',
            r'continue_thinking\([^)]*\)',
            r'delegate_task\([^)]*\)',
        )
        for pattern in blocked_patterns:
            cleaned = re.sub(pattern, '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\n{3,}', '\n\n', cleaned).strip()
        return cleaned

# @link:block FnModulesThinkingCoreWorkflowThinkerCollectFinalSynthesisContext_d84fef = Structure
    def _collect_final_synthesis_context(
        self,
        question: str,
        results: List[Dict[str, Any]],
    ) -> str:
        """收集本模型可见的安全上下文，用于最终整合。"""
        parts: List[str] = []

        recent_steps = []
        for item in results[-6:]:
            if not isinstance(item, dict):
                continue
            content = self._sanitize_final_context_text(item.get("thought", ""), limit=700)
            if content:
                recent_steps.append(content)
        if recent_steps:
            parts.append("【本次内部思考摘要】\n" + "\n---\n".join(recent_steps))

        delegation_status = self._sanitize_final_context_text(
            self._build_delegation_status_section(),
            limit=1200,
        )
        if delegation_status:
            parts.append("【委托状态摘要】\n" + delegation_status)

        notebook_content = self.notebook.content if self.notebook is not None else ""
        notebook_status = self._sanitize_final_context_text(
            notebook_content,
            limit=1200,
        )
        if notebook_status:
            parts.append("【记事本状态】\n" + notebook_status)

        return "\n\n".join(parts)

# @link:block FnModulesThinkingCoreWorkflowThinkerBuildTaskContractSection_1a1a98 = Structure
    def _build_task_contract_section(self, task_context: Optional[ThinkingTaskContext]) -> str:
        """构建本次连续思考循环的任务契约。"""
        ctx = task_context or getattr(self, "_task_context", None)
        if not ctx:
            return ""

        tier = getattr(self, "_tier", "large")

# @link:block FnModulesThinkingCoreWorkflowThinkerReadable_6134b9 = Structure
        def _readable(mid: str) -> str:
            if not mid:
                return ""
            try:
                from modules.thinking.identity import get_identities
                for key, idata in get_identities().items():
                    if idata.get("model_id") == mid:
                        return f"{idata.get('name', key)}({key})"
            except Exception as _swallowed_err:
                self.logger.warning(
                    f"[_readable] 读取身份表失败 (model_id={mid}): {type(_swallowed_err).__name__}: {_swallowed_err}"
                )
            return mid

        if tier == "supervisor":
            control_hint = (
                "⚠️ 【硬性规则】你是项目主管，必须通过工具调用来控制、委托和验收，不能输出纯文本分析！\n"
                "- 分析完毕后，【必须】使用 delegate_task / delegate_pipeline 向专家委托任务，并在任务中写明完成与验收标准。\n"
                "- 禁止输出'我需要...'、'应该...'等自然语言分析；系统只接收工具调用。\n"
                "- 你的每一轮输出都会被检查：如果没有工具调用，会被拒绝并要求重新尝试。\n"
                "- 【检查与验收义务】收到专家产出后严禁直接转发或敷衍交差，必须逐条对照任务标准核验：未达标则再次委托专家返工、调用检查/验收专家（code_reviewer / tester / customer）独立验收，或用自身只读工具亲自核验。\n"
                "- 【结束门禁】仅在全部任务标准验收通过（或客观受阻已如实列明缺口）后，才调用 continue_thinking(continue=false, result_summary=...) 提交验收结果与核验证据给总指挥。"
            )
        elif tier == "expert":
            dispatcher = _readable(ctx.origin_model_id) or "上级"
            return_to = _readable(ctx.return_to_model_id) or "派遣你的上级"
            control_hint = (
                "- 你调用的每个工具，系统自动把结果追加给你继续，不需要主动结束。\n"
                f"- 【你的派遣者】你是被「{dispatcher}」派遣来执行本次任务的执行专家，不是独立决策者。\n"
                f"- 【结果返回】任务完成后，停止思考，用 continue_thinking(continue=false, result_summary=...) 把完整结果返回给「{return_to}」；不要反复调用工具空转，也不要自己去找用户。\n"
                "- 【权限边界】你的可用工具由系统按你的身份分配（列表内的工具就是你的全部权限）：只能调用列表内工具，禁止调用主管/总指挥才有的工具或任务范围之外的操作。\n"
                "- 【禁止委托】你没有委托权限，不要调用 delegate_task 或试图指挥其他专家/主管——只管好你自己的任务。"
            )
        else:  # large
            control_hint = (
                "- 【自动推进】: 调用普通工具后系统会自动把结果返回给你继续处理，无需手动暂停或等待下一轮。\n"
                "- 【继续思考】continue_thinking: continue=true 重建全局上下文（你会看到更新后的记忆、发现、进度）；"
                "continue=false 结束任务并返回 result_summary 给用户。\n"
                "- 【委托】delegate_task / delegate_pipeline: 委托给主管→专家执行（请写明可验证的验收标准）。调用后思考暂停，等待后你会被唤醒并看到新的黑板状态。\n"
                "- 【总指挥终审验收门禁】结束并提交给用户前，必须逐条核验是否完全满足用户原始要求：若不满足或缺乏证据，禁止提前结束，必须再次呼叫对应主管返工、调用检查/验收专家（code_reviewer / tester / customer）复核，或使用自身工具亲自验收；确认全部达标（或如实说明客观缺口与原因）后再回复用户。\n"
                "- 【回查上一轮协作】若用户追问上一轮主管或专家的分析细节而当前上下文未包含，可先调用 read_context 或 inspect_delegation 查看上一轮黑板记录。\n"
                "- 不要把内部工具名、委托协议、控制标记写进自然语言回复。"
            )

        contract = (
            "【本次连续思考循环契约】\n"
            f"- 任务ID：{ctx.task_id}\n"
            f"- 循环目标：{ctx.loop_goal}\n"
            f"- 发起模型：{(_readable(ctx.origin_model_id) or ctx.origin_model_id or 'unknown') if self._tier == 'expert' else (ctx.origin_model_id or 'unknown')}\n"
            f"- 结果返回给：{(_readable(ctx.return_to_model_id) or ctx.return_to_model_id or '用户/主流程') if self._tier == 'expert' else (ctx.return_to_model_id or '用户/主流程')}\n"
            + control_hint
            + "\n" + EVIDENCE_RULE_HINT
        )
        # 可观测：真机可通过日志确认防编造规则确实注入了本轮 prompt（防假绿）
        logger.info(
            f"[TaskContract] evidence_rule 已注入 tier={tier} "
            f"session={str(getattr(self, '_session_id', ''))[:8]} len={len(contract)}"
        )
        return contract

# @link:block FnModulesThinkingCoreWorkflowThinkerHasSuccessfulExternalResult_598555 = Structure
    def _has_successful_external_result(self, text: str) -> bool:
        """判断安全上下文中是否存在真实外部工具/专家结果。"""
        markers = (
            "【委托工具执行结果:",
            "专家已执行完成",
            "【工具结果】",
            "任务结果 from ",
            "【已收到的反馈】",
            "状态=completed",
            "【所有委托任务已完成】",
            "status': 'success'",
            '"status": "success"',
            "'success': True",
            '"success": true',
        )
        lowered = str(text or "").lower()
        return any(marker.lower() in lowered for marker in markers)

# @link:block FnModulesThinkingCoreWorkflowThinkerBuildFinalSynthesisPrompt_938dfc = Structure
    def _build_final_synthesis_prompt(
        self,
        question: str,
        results: List[Dict[str, Any]],
        control_decision: Optional[ThinkingControlDecision] = None,
    ) -> str:
        """构建最终总结 prompt，不回溯原始思考过程，避免暴露内部实现。"""
        ctx = self._task_context
        result_summary = control_decision.result_summary if control_decision else ""
        safe_context = self._collect_final_synthesis_context(question, results)
        has_external_result = self._has_successful_external_result(safe_context)
        evidence_rule = (
            "5. 如果任务需要读取桌面、文件、网页、系统状态或其他外部事实，但安全上下文中没有真实成功的工具/专家结果，"
            "必须明确说明尚未获取到结果或工具调用失败，不得编造软件列表、文件列表、网页内容或观察结论。\n"
            if not has_external_result else
            "5. 只能基于安全上下文中的真实工具/专家结果作答，不得补全或编造未出现的项目。\n"
        )
        return (
            "你正在进行一次单模型内部 ReAct 思考的最终输出整理。请基于任务目标、候选结论和安全上下文，生成一次干净、完整、面向接收方的最终结果。\n"
            "要求：\n"
            "1. 不要暴露内部实现、工具调用协议、探针、MessageBus、Blackboard、continue_thinking、delegate_task 等内部细节。\n"
            "2. 不要原样输出委托指令、工具失败日志或中间思考过程。\n"
            "3. 只输出最终可交付结果；不要解释你如何思考、如何调用工具或如何组织多模型协作。\n"
            "4. 如果结果返回给其他模型，输出应帮助该模型继续执行任务；如果返回给用户，输出应直接可读。\n"
            f"{evidence_rule}\n"
            f"原始任务：{question}\n"
            f"本轮目标：{ctx.loop_goal if ctx else question}\n"
            f"结果接收方：{ctx.return_to_model_id if ctx and ctx.return_to_model_id else '用户/主流程'}\n"
            f"候选结论：{result_summary}\n\n"
            f"安全上下文：\n{safe_context}\n\n"
            "请输出最终结果："
        )

# @link:block FnModulesThinkingCoreWorkflowThinkerRunFinalSynthesis_c2a248 = Structure
    async def _run_final_synthesis(
        self,
        question: str,
        results: List[Dict[str, Any]],
        control_decision: Optional[ThinkingControlDecision] = None,
    ) -> Optional[Dict[str, Any]]:
        """连续思考循环结束后进行一次最终整合，净化输出并生成唯一可发布结果（优先走无工具只读合成通道）。"""
        synth_fn = getattr(self, "synthesis_fn", None) or getattr(self, "think_fn", None)
        if not synth_fn:
            return None
        prompt = self._build_final_synthesis_prompt(question, results, control_decision)
        try:
            start_time = time.time()
            final_text = await synth_fn(prompt)
            duration_ms = (time.time() - start_time) * 1000
            # 用带正则的清洗（清 probe_start/continue_thinking/MessageBus 等内部协议），
            # 不能用只压换行的 _strip_control_markers——后者会原样输出控制标记给用户。
            final_text = self._sanitize_final_context_text(str(final_text or ""))
            if not final_text.strip():
                self.logger.warning("[最终总结] 合成返回空正文，回退候选结果")
                return None
            record = {
                "thought": final_text,
                "final_output": final_text,
                "timestamp": time.time(),
                "duration_ms": duration_ms,
                "is_final_synthesis": True,
            }
            if final_text:
                self.history_thoughts.append(final_text)
                if self.notebook is not None:
                    self.notebook.append(final_text, is_finished=True)
                if self._get_dialog and self._model_id:
                    try:
                        try:
                            self._get_dialog.write_thought(
                                model_id=self._model_id,
                                tier=self._tier,
                                content=final_text,
                                round_num=len(self.history_thoughts),
                                metadata={"phase": "final_synthesis"},
                            )
                        except TypeError as _te:
                            if "metadata" not in str(_te):
                                raise
                            self._get_dialog.write_thought(
                                model_id=self._model_id,
                                tier=self._tier,
                                content=final_text,
                                round_num=len(self.history_thoughts),
                            )
                    except Exception as e:
                        self.logger.warning(f"[Blackboard] 最终总结写入失败 (非致命): {type(e).__name__}: {e}")
                self._process_collector.record_step(
                    round_num=len(results) + 1,
                    content=final_text,
                    duration_ms=duration_ms,
                    metadata={"phase": "final_synthesis"},
                )
            return record
        except Exception as e:
            self.logger.warning(f"[最终总结] 失败，将直接回退候选结果: {e}")
            return None

# @link:block FnModulesThinkingCoreWorkflowThinkerNotifyReturnTarget_5b894a = Structure
    async def _notify_return_target(
        self,
        task_context: Optional[ThinkingTaskContext],
        final_result: str,
    ) -> None:
        """思考循环结束后，把结果返回给应该继续任务的模型。"""
        ctx = task_context or self._task_context
        if not ctx or not ctx.return_to_model_id or not final_result.strip():
            return
        if ctx.return_to_model_id == self._model_id:
            return
        real_pending = {
            k: v for k, v in self._pending_delegations.items()
            if k != "natural_delegation" and v.get("status") == "pending"
        }
        if real_pending:
            self.logger.debug(
                f"[思考结果回传] 跳过：仍有 {len(real_pending)} 个待处理委托"
            )
            return
        try:
            from modules.thinking.communication.interface import (
                Message,
                MessageType,
                get_message_bus_port,
            )

            bus = get_message_bus_port()
            from modules.thinking.communication.addressing import return_bus_addr
            _runner_ref = getattr(self, "_runner_ref", None)
            _probe_id = getattr(_runner_ref, "_delegation_id", "") or ""
            _fr_stripped = str(final_result or "").strip()
            _is_failed = bool(
                getattr(_runner_ref, "_last_generation_failed", False)
                or (self._last_control_decision and getattr(self._last_control_decision, "failed", False))
                or _fr_stripped.startswith((
                    "[模型调用失败:",
                    "[系统] 模型 API 服务暂时繁忙",
                    "[思考超时]",
                    "[思考异常]",
                    "[任务未执行]",
                ))
            )
            _has_cp = bool(getattr(_runner_ref, "_resume_context", None))
            await bus.send(Message(
                msg_type=MessageType.SYSTEM,
                sender=self._model_id or ctx.origin_model_id or "workflow_thinker",
                acknowledges=getattr(_runner_ref, "_dispatch_receipt", None),
                recipient=return_bus_addr(
                    ctx.return_to_model_id,
                    ctx.return_to_session_id or self._session_id,
                ),
                content={
                    "action": "thinking_result",
                    "task_id": ctx.task_id,
                    "delegation_id": _probe_id or ctx.task_id,
                    "from_model_id": self._model_id or ctx.origin_model_id,
                    "to_model_id": ctx.return_to_model_id,
                    "source_model_id": self._model_id or ctx.origin_model_id,
                    "source_tier": self._tier,
                    "source_role": ctx.metadata.get("identity_key", "") if ctx else "",
                    "loop_goal": ctx.loop_goal,
                    "result": final_result,
                    "failed": _is_failed,
                    "has_resume_checkpoint": _has_cp,
                    "session_id": ctx.return_to_session_id or self._session_id,
                    "caller_tier": ctx.caller_tier,
                },
            ))
            self.logger.info(
                f"[思考结果回传] {self._model_id} → {ctx.return_to_model_id} "
                f"task={ctx.task_id}"
            )
        except Exception as e:
            # 这是 §130 识别的"委托后没反应"根因边界：回传失败会让父级等 300s
            self.logger.warning(f"[思考结果回传] 失败，父级可能等待到超时: {e}", exc_info=True)

    # ── 节点 4：收尾节点 (FinalizeNode) ──
    # @link:block ThinkLoop_Emit = Emit
    async def _finalize_thinking_results(
        self,
        question: str,
        results: List[Dict[str, Any]],
        error: Optional[Exception] = None,
    ) -> str:
        """收尾：整合最终结果、生成过程快照、写回 GCM 并通知返回目标"""
        real_pending = {
            k: v for k, v in self._pending_delegations.items()
            if k != "natural_delegation" and v.get("status") == "pending"
        }
        final_synthesis: Optional[Dict[str, Any]] = None
        from modules.thinking.core.result_channel import active_gate, finalize_result
        runner = getattr(self, "_runner_ref", None)
        gate = active_gate(runner)
        if gate is not None:
            if real_pending:
                return ""
            decision: ThinkingControlDecision = finalize_result(runner, error=error is not None)
            self._last_control_decision = decision
            final_summary = decision.result_summary
        elif self._tier == "large" and real_pending:
            self.logger.info(f"[最终整合] 大模型有 {len(real_pending)} 个待处理委托，跳过最终合成")
        elif self._last_control_decision and self._last_control_decision.result_summary:
            self.logger.info("[最终整合] 模型已提供 result_summary，跳过最终合成")
            final_synthesis = {
                "thought": self._last_control_decision.result_summary,
                "final_output": self._last_control_decision.result_summary,
                "timestamp": time.time(),
                "duration_ms": 0,
                "is_final_synthesis": True,
            }
            results.append(final_synthesis)
        elif (
            results
            and (getattr(self, "synthesis_fn", None) or getattr(self, "think_fn", None))
            and error is None
            and getattr(self, "_last_break_reason", "") != "delegation"
        ):
            # 强制收口但模型未给 result_summary（max_rounds 耗尽 / duplicate_break /
            # 文本兜底等）：用一次兜底合成净化内部标记并产出可交付结果。
            # 有 pending 委托 或 break_reason=delegation 时跳过——子任务仍在跑，
            # 提前合成会把中间思考当最终结果（占位结果腰斩下级 runner）。
            self.logger.info(
                f"[最终整合] 无 result_summary，触发兜底合成 "
                f"tier={self._tier} results={len(results)} "
                f"session={str(getattr(self, '_session_id', ''))[:8]}"
            )
            final_synthesis = await self._run_final_synthesis(question, results)
            if final_synthesis:
                results.append(final_synthesis)
            else:
                self.logger.warning("[最终整合] 兜底合成失败，回退候选结果")

        if gate is None:
            final_summary = self._select_final_result(results, self._last_control_decision)
        metadata: Dict[str, Any] = {
            "rounds": len(results),
            "has_final_synthesis": final_synthesis is not None,
        }
        if error is not None:
            metadata["error"] = str(error)

        if getattr(self, "_process_collector", None) is not None:
            self._last_process_snapshot = self._process_collector.complete(
                final_result=final_summary,
                control_decision=self._last_control_decision,
                metadata=metadata,
            )

        await self._notify_return_target(self._task_context, final_summary)
        return final_summary

    # ── 主工作流调度器 (Workflow Orchestrator) ──
# @link:block FnModulesThinkingCoreWorkflowThinkerContinuousThink_04ec70 = Structure
    async def continuous_think(
        self,
        question: str,
        max_rounds: Optional[int] = None,
        callback: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
        task_context: Optional[ThinkingTaskContext] = None,
        clear_pending: bool = True,
    ) -> List[Dict[str, Any]]:
        """工作流式连续思考主调度入口

        基于 DAG 节点循环驱动状态跃迁：
        InitState -> [ ContextPrepNode -> ModelInferenceNode -> ControlEvaluationNode ] x Rounds -> FinalizeNode
        """
        if not self.think_fn:
            self.logger.warning("未设置思考函数")
            return []

        rounds = max_rounds if max_rounds is not None else self.max_rounds
        self._running = True

        previous_task_context = self._task_context
        if task_context is not None:
            self._task_context = task_context
        self._last_control_decision = None
        if clear_pending:
            self._pending_delegations.clear()
        else:
            # 唤醒续跑时保留仍处于 pending 状态的并行委托，仅清除已归档终态记录
            for _dk in [
                k for k, v in list(self._pending_delegations.items())
                if not isinstance(v, dict) or v.get("status") != "pending"
            ]:
                self._pending_delegations.pop(_dk, None)
        self._delegation_results.clear()
        self._last_control_data = None
        self._process_collector.reset(
            session_id=self._session_id,
            model_id=self._model_id,
            tier=self._tier,
            task_context=self._task_context,
        )

        state = WorkflowThinkingState(
            session_id=self._session_id,
            question=question,
            model_id=self._model_id,
            tier=self._tier,
            max_rounds=rounds,
        )

        self.logger.info(
            f"[工作流思维内核] 会话[{self._session_id[:8]}] 启动: max_rounds={rounds}"
        )

        projector = getattr(self, "_topology_projector", None)

# @link:block FnModulesThinkingCoreWorkflowThinkerEmitTopo_178fec = Structure
        def _emit_topo(method_name: str, *args: Any, **kwargs: Any) -> None:
            if projector is None:
                return
            try:
                getattr(projector, method_name)(*args, **kwargs)
            except (AttributeError, TypeError, RuntimeError) as _exc:
                logger.warning("[_emit_topo] 发射拓扑事件 %s 失败: %s", method_name, _exc)

        try:
            for r in range(rounds):
                if not self._running:
                    self.logger.info("[工作流思维内核] 收到外部中断信号")
                    break

                state.round_num = r + 1

                # 1. 节点 1：上下文准备工作流节点
                _emit_topo("on_node_start", "prep")
                await self._node_context_prep(state)
                _emit_topo("on_node_end", "prep")

                # 2. 节点 2：模型推理与工具决策节点
                _emit_topo("on_node_start", "inference")
                await self._node_model_inference(state)
                _emit_topo("on_node_end", "inference", duration_ms=state.current_duration_ms)

                # 3. 节点 3：控制流评估节点
                _emit_topo("on_node_start", "control")
                await self._node_control_evaluation(state)
                if state.break_reason == "delegation":
                    _did = next(
                        (
                            k for k, v in self._pending_delegations.items()
                            if isinstance(v, dict) and v.get("status") == "pending"
                        ),
                        "",
                    )
                    _emit_topo("on_node_suspended", "control", delegation_id=_did)
                else:
                    _emit_topo("on_node_end", "control")

                # 触发每轮异步回调
                if callback:
                    try:
                        await callback(state.current_result)
                    except Exception as e:
                        self.logger.warning(f"[工作流思维内核] 轮次回调异常: {e}")

                # 检查分支终止条件
                if state.should_break:
                    self.logger.info(f"[工作流思维内核] 触发分支转移或终止，原因: {state.break_reason}")
                    break

                # 计算轮间等待秒数并通知 runner 更新循环状态
                # @link:block ThinkLoop_Throttle = Throttle
                wait_seconds = self.interval
                if state.control_decision and state.control_decision.wait_seconds is not None:
                    wait_seconds = float(state.control_decision.wait_seconds)
                elif any(
                    isinstance(v, dict) and v.get("status") == "pending"
                    for v in self._pending_delegations.values()
                ):
                    wait_seconds = max(wait_seconds, 8.0)
                if state.wait_seconds_override is not None:
                    wait_seconds = max(wait_seconds, state.wait_seconds_override)
                    state.wait_seconds_override = None

                runner = getattr(self, "_runner_ref", None)
                if runner is not None:
                    updater = getattr(runner, "_update_loop_state", None)
                    if updater:
                        try:
                            updater(think_round=state.round_num, think_max=rounds, think_wait=wait_seconds)
                        except Exception as _swallowed_err:
                            self.logger.warning(
                                f"[continuous_think] 更新循环状态失败: {type(_swallowed_err).__name__}: {_swallowed_err}"
                            )

                if r < rounds - 1 and self._running and wait_seconds > 0:
                    await asyncio.sleep(wait_seconds)

            # 4. 节点 4：收尾处理
            # 把本轮终止原因留给收尾逻辑：委托挂起必须跳过兜底合成
            self._last_break_reason = state.break_reason or ""
            _emit_topo("on_node_start", "finalize")
            await self._finalize_thinking_results(question, state.results)
            _emit_topo("on_node_end", "finalize")

        except Exception as e:
            self.logger.error(f"[工作流思维内核] 连续思考异常: {e}")
            try:
                await self._finalize_thinking_results(question, state.results, error=e)
            except Exception as finalize_err:
                self.logger.error(f"[工作流思维内核] 异常后收尾也失败: {finalize_err}")
        finally:
            if task_context is not None:
                self._task_context = previous_task_context
            self._running = False

        return state.results

    # ── 兼容性与辅助 API ──

# @link:block FnModulesThinkingCoreWorkflowThinkerActivityClock_62542f = Structure
    def _activity_clock(self):
        """取本次思考共享的活动时钟：优先用 runner 的，否则按会话创建。"""
        clock = getattr(self, "_clock_ref", None)
        if clock is None:
            runner = getattr(self, "_runner_ref", None)
            clock = getattr(runner, "activity", None)
            if clock is None:
                try:
                    from utils.activity import get_activity_clock
                    clock = get_activity_clock(getattr(self, "_session_id", "") or "")
                except Exception as e:
                    self.logger.warning(f"[WorkflowThinker] 获取活动时钟失败，回退 None: {type(e).__name__}: {e}")
                    return None
            self._clock_ref = clock
        return clock

# @link:block FnModulesThinkingCoreWorkflowThinkerThinkMaxWall_343c93 = Structure
    def _think_max_wall(self) -> Optional[float]:
        """整体墙钟上限（防止无限循环），0/未配置表示不限制。"""
        try:
            from config.settings import settings as _s
            value = float(getattr(_s, "MODEL_THINK_MAX_WALL", 0) or 0)
            return value or None
        except (ImportError, TypeError, ValueError) as e:
            self.logger.warning(f"[WorkflowThinker] 读取 MODEL_THINK_MAX_WALL 失败，回退不限时: {type(e).__name__}: {e}")
            return None

# @link:block FnModulesThinkingCoreWorkflowThinkerNotifyTimeoutRetry_938de0 = Structure
    def _notify_timeout_retry(self, round_num: int) -> None:
        self.logger.debug(f"[WorkflowThinker] 超时重试记录: round={round_num}")

# @link:block FnModulesThinkingCoreWorkflowThinkerRequestResume_d68409 = Structure
    def _request_resume(self) -> None:
        """请求 runner 从断点续思考（保留已完成的思考/工具结果，而非从头重试）"""
        runner = getattr(self, "_runner_ref", None)
        if runner is None:
            return
        try:
            runner._resume_requested = True
            cp = getattr(runner, "_resume_context", None)
            if not cp:
                bb = getattr(runner, "blackboard", None)
                cp = getattr(bb, "resume_context", None) if bb is not None else None
            if cp:
                msg_count = len(cp.get("messages", [])) if isinstance(cp, dict) else len(cp)
                self.logger.info(
                    f"[WorkflowThinker] 超时/异常重试将从断点续思考 ({msg_count} 条上下文消息)"
                )
        except Exception as e:
            self.logger.warning(
                f"[WorkflowThinker] 断点续思考设置失败 (session={(self._session_id or '')[:8]}, model={self._model_id}): {type(e).__name__}: {e}",
                exc_info=True,
            )

# @link:block FnModulesThinkingCoreWorkflowThinkerDeepThink_fc9d02 = Structure
    def deep_think(self, question: str, max_rounds: int = 10) -> List[Dict[str, Any]]:
        """同步版本的深度思考 — 兼容事件循环内/外调用"""
        import concurrent.futures

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.continuous_think(question, max_rounds))
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(
                asyncio.run,
                self.continuous_think(question, max_rounds),
            ).result()

# @link:block FnModulesThinkingCoreWorkflowThinkerProduceIntermediateResponse_8f4d70 = Structure
    def produce_intermediate_response(self, max_length: int = 500) -> str:
        """从已完成的思考轮次中提取当前最佳中间回复

        用于中途回复场景：大模型在主管/专家仍在工作时，
        可以先给用户一个初步答案。

        策略：
        1. 取最近一轮有实质内容的思考
        2. 提取"回答"或"结论"相关段落
        3. 截断到 max_length 并加 [preliminary] 标记
        """
        if not self.history_thoughts:
            return ""

        max_chars = max(max_length // 4, 50) * 2
        import re

        for thought in reversed(self.history_thoughts):
            thought = thought.strip()
            if len(thought) < 30:
                continue

            patterns = [
                r'(?:【回答】|【结论】|【建议】|【初步回复】|【当前答案】)\s*(.+?)(?:\n\n|\n【|$)',
                r'(?:回答[：:]|结论[：:]|建议[：:]|初步回复[：:])\s*(.+?)(?:\n\n|\n(?:回答|结论|建议|初步)|$)',
            ]
            for pat in patterns:
                matches = re.findall(pat, thought, re.DOTALL)
                if matches:
                    combined = " ".join(m.strip() for m in matches if m.strip())
                    if len(combined) > 20:
                        return f"[preliminary] {combined[:max_chars]}"

            cleaned = re.sub(r'【[^】]+】', '', thought)
            cleaned = re.sub(r'<tool_use>.*?</tool_use>', '', cleaned, flags=re.DOTALL)
            paragraphs = [p.strip() for p in cleaned.split('\n\n') if len(p.strip()) > 20]
            if paragraphs:
                last = paragraphs[-1]
                if len(last) > 30:
                    return f"[preliminary] {last[:max_chars]}"

        return ""

# @link:block FnModulesThinkingCoreWorkflowThinkerWriteFinalResponse_851cd6 = Structure
    def write_final_response(self, content: str) -> None:
        """向共享对话框写入最终回复（供外部调用者使用）"""
        if self._get_dialog and self._model_id and content:
            try:
                self._get_dialog.write_response(
                    model_id=self._model_id,
                    tier=self._tier,
                    content=content,
                    metadata={
                        "identity_name": getattr(getattr(self, "identity", None), "name", "")
                        or getattr(getattr(self, "identity", None), "role", ""),
                    },
                )
            except Exception as e:
                self.logger.warning(f"[Blackboard] 最终回复写入失败 (非致命): {type(e).__name__}: {e}")
        notebook = getattr(self, "notebook", None)
        if notebook is not None and content:
            notebook.append(content, is_finished=True)
