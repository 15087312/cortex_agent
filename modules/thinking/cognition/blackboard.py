"""
认知黑板 — 唯一的认知状态源 (Single Source of Truth)

替代现在分散的：
- SharedDialog._blackboard（delegations/tool_results/expert_findings/final_draft）
- ContinuousThinker._pending_delegations
- ContinuousThinker._last_sd_read_count（改为 _write_cursors）

设计原则：
- 所有 Agent 的读写都通过 CognitiveBlackboard
- 支持权限控制（某些字段只有特定 tier 可写）
- 支持切片（通过 snapshot_for 获取对应 tier 的视图）
"""

from sqlalchemy.exc import SQLAlchemyError
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Callable, Iterable
from collections import deque
from utils.logger import setup_logger

logger = setup_logger("cognitive_blackboard")


@dataclass
class Delegation:
    """委托任务 — 扩展为完整委托链节点

    delegation_id 使用每次委托唯一的 probe_id（可跨层级区分），
    与沿链共享的 task_id 解耦；parent/children 构成委托树。
    """
    delegation_id: str
    role: str  # supervisor_code / supervisor_query / ...
    task: str
    status: str = "pending"  # pending / running / replied / failed / stale
    error: str = ""          # 失败原因（status=failed 时填充）
    created_at: float = field(default_factory=time.time)
    metadata: Dict[str, Any] = field(default_factory=dict)
    # ── 委托链字段 ──
    caller_model_id: str = ""          # 发起委托的模型（直接父级）
    caller_tier: str = ""              # 发起方层级
    parent_delegation_id: str = ""     # 父委托的 delegation_id（链）
    return_to_model_id: str = ""       # 结果返回给谁（缺省 = caller_model_id）
    return_to_session_id: str = ""
    origin_task_id: str = ""           # 根任务 id（沿链传播）
    probe_id: str = ""                 # 本次委托唯一探针
    target_tier: str = ""              # 目标层级
    target_model_id: str = ""          # 实际激活的下级 runner model_id
    progress: str = ""                 # 进度描述（供 query_delegation 查看）
    context_summary: str = ""          # 委托相关上下文摘要
    child_delegation_ids: List[str] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)


@dataclass
class Observation:
    """观察结果（通常由 expert 写入）"""
    observation_id: str
    tier: str  # large / supervisor / expert
    content: str
    created_at: float = field(default_factory=time.time)
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ExpertFinding:
    """专家发现（由 supervisor/expert 写入）"""
    finding_id: str
    source_tier: str
    role: str  # 角色标识
    content: str
    status: str = "pending"  # pending / completed / rejected
    created_at: float = field(default_factory=time.time)
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class DialogEntry:
    """对话框条目 — 统一 UserInput / Thought / Response"""
    entry_id: str = ""
    entry_type: str = "thought"      # thought / response / user_input
    model_id: str = ""
    tier: str = ""
    content: str = ""
    round_num: int = 0
    timestamp: float = field(default_factory=time.time)
    metadata: Dict[str, Any] = field(default_factory=dict)

# @link:block FnModulesThinkingCognitionBlackboardPostInit_237e08 = Structure
    def __post_init__(self):
        import uuid
        if not self.entry_id:
            self.entry_id = f"dlg_{int(self.timestamp)}_{uuid.uuid4().hex[:6]}"

# @link:block FnModulesThinkingCognitionBlackboardToDict_3c8164 = Structure
    def to_dict(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "type": self.entry_type,
            "model_id": self.model_id,
            "tier": self.tier,
            "content": self.content,
            "round": self.round_num,
            "timestamp": self.timestamp,
            "metadata": self.metadata,
        }


@dataclass
class BlackboardSnapshot:
    """黑板快照 — 供 Agent 读取的上下文"""
    goal: str
    current_plan: List[Dict[str, Any]]
    observations: List[Observation]
    delegations: Dict[str, Delegation]
    expert_findings: Dict[str, ExpertFinding]
    runtime_state: Dict[str, Any]
    metadata: Dict[str, Any]


class CognitiveBlackboard:
    """
    认知黑板 — 多 Agent 共享的唯一状态源

    特点：
    - Thread-safe（使用 RLock）
    - 支持时间戳过滤（用于增量读取）
    - 权限隐式检查（通过方法签名）
    - 支持快照（snapshot_for）
    """

    # 观察列表容量上限：超过则清理最旧的（读取方只取最近几条，旧观察无推理价值）
    MAX_OBSERVATIONS = 100
    # 委托链节点上限：超过则清理最旧的「已完成/过期」委托，防长时间运行无界增长
    MAX_DELEGATIONS = 100

# @link:block FnModulesThinkingCognitionBlackboardInit_350541 = Structure
    def __init__(self, session_id: str, turn_id: str, blackboard_id: Optional[str] = None):
        self._session_id = session_id
        self._turn_id = turn_id
        import uuid as _uuid
        self._blackboard_id = blackboard_id or f"bb_{_uuid.uuid4().hex[:12]}"
        self._lock = threading.RLock()

        # ── 认知状态字段 ──
        self.goal: str = ""
        self.current_plan: List[Dict[str, Any]] = []
        self.active_tasks: List[Dict[str, Any]] = []
        self.observations: List[Observation] = []
        self.risks: List[Dict[str, Any]] = []
        self.memory_refs: List[str] = []
        # 已从 observations 头部清理掉的条数（用于增量读取 cursor 的逻辑索引→物理索引映射）
        self._deleted_obs: int = 0

        # ── 黑板区块 ──
        self.delegations: Dict[str, Delegation] = {}
        self.expert_findings: Dict[str, ExpertFinding] = {}
        self.decisions: List[Dict[str, Any]] = []

        # ── 运行时状态 ──
        self.runtime_state: Dict[str, Any] = {}
        self.final_response: Optional[str] = None

        # ── 安全拦截信号 ──
        self._security_block: Optional[Dict[str, Any]] = None

        # ── 增量读取追踪（替代 _last_sd_read_count）──
        self._write_cursors: Dict[str, int] = {}  # tier → 最后读取到的 index

        # ── 对话历史 (替代 SharedDialog) ──
        self._dialog_entries: deque = deque(maxlen=500)
        self._dialog_total_count: int = 0
        self._last_read_index: int = 0
        self._last_read_seq: int = 0
        self._change_callbacks: List[Callable[[str], None]] = []

        # ── 断点续思考上下文（工具循环 messages 结构化快照，随黑板按 session+blackboard_id 落库）──
        self.resume_context: Optional[Any] = None
        # 按 delegation_id（或 model_id）隔离的断点快照表，避免主管/总指挥覆盖专家断点
        self.resume_checkpoints: Dict[str, Any] = {}

        logger.debug(
            f"[CognitiveBlackboard] 创建: session={session_id[:8]}, turn={turn_id[:8]}"
        )

    # ── 生命周期 ──

# @link:block FnModulesThinkingCognitionBlackboardClearTurnState_258551 = Structure
    def clear_turn_state(self) -> None:
        """新一轮开始时清空状态"""
        with self._lock:
            self.goal = ""
            self.current_plan = []
            self.active_tasks = []
            self.observations = []
            self.risks = []
            self.delegations.clear()
            self.expert_findings.clear()
            self.decisions = []
            self.runtime_state = {}
            self.final_response = None
            self._write_cursors.clear()
            self._dialog_entries.clear()
            self._dialog_total_count = 0
            self._last_read_index = 0
            self._last_read_seq = 0
            self.resume_context = None
            self.resume_checkpoints.clear()
        logger.info(f"[CognitiveBlackboard] turn={self._turn_id[:8]} 已清空")

    # ── 写入接口 ──

# @link:block FnModulesThinkingCognitionBlackboardSetGoal_e05a2f = Structure
    def set_goal(self, goal: str) -> None:
        """设置对话目标"""
        with self._lock:
            self.goal = goal

# @link:block FnModulesThinkingCognitionBlackboardSetPlan_990f20 = Structure
    def set_plan(self, plan: List[Dict[str, Any]]) -> None:
        """更新执行计划"""
        with self._lock:
            self.current_plan = plan

# @link:block FnModulesThinkingCognitionBlackboardAddObservation_114492 = Structure
    def add_observation(
        self,
        tier: str,
        content: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        """添加观察结果（超过 MAX_OBSERVATIONS 时清理最旧的 observation）"""
        import uuid
        observation_id = f"obs_{uuid.uuid4().hex[:8]}"
        obs = Observation(
            observation_id=observation_id,
            tier=tier,
            content=content,
            metadata=metadata or {},
        )
        with self._lock:
            self.observations.append(obs)
            # 清理旧 observation：只保留最近 MAX_OBSERVATIONS 条。
            # 读取方（slice_for_large/system prompt/expert）只取最近 5 条，
            # 删除最旧的不影响推理，可防止长轮次思考时观察列表无限膨胀。
            overflow = len(self.observations) - self.MAX_OBSERVATIONS
            if overflow > 0:
                del self.observations[:overflow]
                self._deleted_obs += overflow
                logger.debug(
                    f"[CognitiveBlackboard] 清理旧 observation {overflow} 条 "
                    f"(当前 {len(self.observations)}/{self.MAX_OBSERVATIONS})"
                )
        # 落库追溯（内存溢出清理后旧观察仍可查询，不阻塞/不影响内存逻辑）
        try:
            from modules.database.blackboard_repo import save_observation
            save_observation(self._session_id, obs)
        except (SQLAlchemyError, ImportError, OSError, RuntimeError) as exc:
            logger.warning("[CognitiveBlackboard] 观察仅保存在内存中 id=%s (%s)", observation_id, type(exc).__name__)
        logger.debug(f"[CognitiveBlackboard] 添加观察: {observation_id}")
        return observation_id

# @link:block FnModulesThinkingCognitionBlackboardWriteDelegation_a0a0fa = Structure
    def write_delegation(
        self,
        role: str,
        task: str,
        metadata: Optional[Dict] = None,
        *,
        delegation_id: Optional[str] = None,
        caller_model_id: str = "",
        caller_tier: str = "",
        parent_delegation_id: str = "",
        return_to_model_id: str = "",
        return_to_session_id: str = "",
        origin_task_id: str = "",
        probe_id: str = "",
        target_tier: str = "",
    ) -> str:
        """创建委托（通常由 large 调用），记录完整委托链字段

        delegation_id 缺省用 probe_id（唯一），再缺省生成 dlg_xxx。
        入库只存任务摘要（防超长任务胀库）：超 2000 字截头保留并注记全文长度，
        全文以下级收到的总线载荷 + 黑板对话为准，按需拉取。
        """
        import uuid
        did = delegation_id or probe_id or f"dlg_{uuid.uuid4().hex[:8]}"
        task_text = str(task or "")
        task_full_length = len(task_text)
        if task_full_length > 2000:
            from utils.logger import get_logger as _get_logger
            _get_logger(__name__).debug(
                f"[CognitiveBlackboard] 委托任务超长 {task_full_length} 字符，入库截断存摘要"
            )
            task_text = (
                f"{task_text[:2000]}\n...[任务摘要截断，全文{task_full_length}字符，"
                f"下级通过 read_context / query_delegation 按需拉取]..."
            )
        merged_metadata = dict(metadata or {})
        merged_metadata.setdefault("task_full_length", task_full_length)
        delegation = Delegation(
            delegation_id=did,
            role=role,
            task=task_text,
            metadata=merged_metadata,
            caller_model_id=caller_model_id,
            caller_tier=caller_tier,
            parent_delegation_id=parent_delegation_id,
            return_to_model_id=return_to_model_id or caller_model_id,
            return_to_session_id=return_to_session_id,
            origin_task_id=origin_task_id,
            probe_id=probe_id or did,
            target_tier=target_tier,
            updated_at=time.time(),
        )
        with self._lock:
            # 维护父子链
            if parent_delegation_id and parent_delegation_id in self.delegations:
                parent = self.delegations[parent_delegation_id]
                if did not in parent.child_delegation_ids:
                    parent.child_delegation_ids.append(did)
            self.delegations[did] = delegation
            # 防无界增长：超限时清理最旧的「已完成/过期」委托
            overflow = len(self.delegations) - self.MAX_DELEGATIONS
            if overflow > 0:
                self._trim_delegations(overflow)
        logger.debug(f"[CognitiveBlackboard] 创建委托: {did} → {role}")
        return did

# @link:block FnModulesThinkingCognitionBlackboardTrimDelegations_6ae86c = Structure
    def _trim_delegations(self, count: int) -> None:
        """清理最旧的已完成/过期委托；若活跃委托超硬上限（2×MAX_DELEGATIONS）也强制淘汰防泄漏。"""
        removable = sorted(
            [
                k for k, d in self.delegations.items()
                if d.status in ("replied", "stale", "completed", "failed", "superseded")
            ],
            key=lambda k: self.delegations[k].updated_at,
        )[:count]
        for k in removable:
            del self.delegations[k]
        hard_cap = self.MAX_DELEGATIONS * 2
        if len(self.delegations) > hard_cap:
            extra = len(self.delegations) - hard_cap
            oldest_active = sorted(
                self.delegations.keys(),
                key=lambda k: self.delegations[k].updated_at,
            )[:extra]
            for k in oldest_active:
                del self.delegations[k]
            logger.warning(
                f"[CognitiveBlackboard] 活跃委托超过硬上限 ({hard_cap})，已强制淘汰 {len(oldest_active)} 条最旧记录"
            )

# @link:block FnModulesThinkingCognitionBlackboardClearDelegations_3e70fc = Structure
    def clear_delegations(self, keep: int = 0) -> int:
        """清理全部已完成/过期委托（可保留最近 keep 条），返回清理数"""
        with self._lock:
            removable = [
                k for k, d in self.delegations.items()
                if d.status in ("replied", "stale", "completed", "failed", "superseded")
            ]
            removable.sort(key=lambda k: self.delegations[k].updated_at)
            if keep:
                removable = removable[:-keep] if keep else removable
            for k in removable:
                del self.delegations[k]
            return len(removable)

# @link:block FnModulesThinkingCognitionBlackboardUpdateDelegationStatus_17e98b = Structure
    def update_delegation_status(
        self,
        delegation_id: str,
        status: str,
        metadata: Optional[Dict[str, Any]] = None,
        error: str = "",
    ) -> bool:
        """更新委托状态（只有对应角色的回复才能触发）。

        status=failed 时可用 error 记录失败原因，供 query/inspect_delegation 查看。
        """
        with self._lock:
            delegation = self.delegations.get(delegation_id)
            if not delegation:
                return False
            delegation.status = status
            if status == "failed":
                delegation.error = error or str((metadata or {}).get("error") or "")
            if metadata:
                delegation.metadata.update(metadata)
        logger.debug(f"[CognitiveBlackboard] 委托 {delegation_id} 状态更新: {status}")
        return True

# @link:block FnModulesThinkingCognitionBlackboardUpdateDelegationProgress_b06a6a = Structure
    def update_delegation_progress(
        self,
        delegation_id: str,
        progress: str = "",
        status: Optional[str] = None,
        target_model_id: str = "",
        context_summary: str = "",
    ) -> bool:
        """更新委托进度 / 状态 / 目标模型 / 上下文摘要（供 query_delegation 查看）"""
        with self._lock:
            delegation = self.delegations.get(delegation_id)
            if not delegation:
                return False
            if progress:
                delegation.progress = progress
            if context_summary:
                delegation.context_summary = context_summary
            if status:
                delegation.status = status
            if target_model_id:
                delegation.target_model_id = target_model_id
            delegation.updated_at = time.time()
        logger.debug(f"[CognitiveBlackboard] 委托 {delegation_id} 进度更新: {progress[:60]}")
        return True

# @link:block FnModulesThinkingCognitionBlackboardGetDelegation_a1c5d5 = Structure
    def get_delegation(self, delegation_id: str) -> Optional[Dict[str, Any]]:
        """获取单个委托（序列化视图，供工具返回）"""
        with self._lock:
            d = self.delegations.get(delegation_id)
            if not d:
                return None
            from dataclasses import asdict
            view = asdict(d)
            view["status"] = d.status
            return view

# @link:block FnModulesThinkingCognitionBlackboardGetDelegationChain_d56f9d = Structure
    def get_delegation_chain(self, delegation_id: str) -> List[Dict[str, Any]]:
        """获取委托链：从根（父）到叶子（子）的完整序列化列表"""
        from dataclasses import asdict
        with self._lock:
            # 回溯到根
            chain: List[Dict[str, Any]] = []
            node = self.delegations.get(delegation_id)
            if not node:
                return chain
            ancestors = []
            cur = node
            while cur.parent_delegation_id and cur.parent_delegation_id in self.delegations:
                cur = self.delegations[cur.parent_delegation_id]
                ancestors.append(cur)
            for a in reversed(ancestors):
                chain.append(asdict(a))
            chain.append(asdict(node))
            # 向下收集子委托
            stack = list(node.child_delegation_ids)
            seen = set()
            while stack:
                cid = stack.pop(0)
                if cid in seen or cid not in self.delegations:
                    continue
                seen.add(cid)
                child = self.delegations[cid]
                chain.append(asdict(child))
                stack.extend(child.child_delegation_ids)
            return chain

# @link:block FnModulesThinkingCognitionBlackboardBuildDelegationContext_fec4b7 = Structure
    def build_delegation_context(
        self,
        delegation_id: str,
        context_limit: int = 2000,
    ) -> str:
        """构建委托进度 + 上下文文本（供 query_delegation 查看），按 context_limit 截取"""
        from dataclasses import asdict
        with self._lock:
            d = self.delegations.get(delegation_id)
            if not d:
                return ""
            parts = []
            parts.append(f"【委托 {delegation_id}】状态={d.status}")
            if d.status == "failed" or d.error:
                parts.append(f"❌ 失败原因: {d.error or '（见结果字段）'}")
            parts.append(f"目标角色: {d.role}  target_model={d.target_model_id or '待激活'}")
            parts.append(f"调用方: {d.caller_model_id or '未知'} ({d.caller_tier or '?'})")
            if d.return_to_model_id:
                parts.append(f"结果返回: {d.return_to_model_id}")
            if d.progress:
                parts.append(f"进度: {d.progress}")
            parts.append(f"任务: {d.task}")
            if d.context_summary:
                parts.append(f"上下文: {d.context_summary}")
            resp = d.metadata.get("response") or d.metadata.get("result") or ""
            if resp:
                parts.append(f"结果: {resp}")
            if d.child_delegation_ids:
                parts.append(f"子委托: {', '.join(d.child_delegation_ids)}")
            text = "\n".join(parts)
            if context_limit and context_limit > 0 and len(text) > context_limit:
                text = text[:context_limit] + f"...[已截断，共{len(text)}字符]"
            return text

# @link:block FnModulesThinkingCognitionBlackboardWriteExpertFinding_9cef8c = Structure
    def write_expert_finding(
        self,
        source_tier: str,
        role: str,
        content: str,
        status: str = "completed",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        """专家发现（由 supervisor/expert 调用）"""
        import uuid
        finding_id = f"find_{uuid.uuid4().hex[:8]}"
        finding = ExpertFinding(
            finding_id=finding_id,
            source_tier=source_tier,
            role=role,
            content=content,
            status=status,
            metadata=metadata or {},
        )
        with self._lock:
            self.expert_findings[finding_id] = finding
        logger.debug(f"[CognitiveBlackboard] 专家发现: {finding_id} from {role}")
        return finding_id

# @link:block FnModulesThinkingCognitionBlackboardSetRuntimeState_2b876b = Structure
    def set_runtime_state(self, state: Dict[str, Any]) -> None:
        """更新运行时状态"""
        with self._lock:
            self.runtime_state.update(state)

# @link:block FnModulesThinkingCognitionBlackboardSetFinalResponse_9f763e = Structure
    def set_final_response(self, content: str) -> None:
        """设置最终回复"""
        with self._lock:
            self.final_response = content
        logger.info(
            f"[CognitiveBlackboard] 最终回复已设置: {len(content)} 字符"
        )
        # 最终回复是终态，落库保证可恢复
        self.persist()

# @link:block FnModulesThinkingCognitionBlackboardSetSecurityBlock_3bc04f = Structure
    def set_security_block(self, category: str, description: str, risk_level: str = "high") -> None:
        """设置安全拦截信号（由 SecurityMonitor 调用）"""
        with self._lock:
            self._security_block = {
                "category": category,
                "description": description,
                "risk_level": risk_level,
            }
        logger.warning(f"[CognitiveBlackboard] 安全拦截: {category} - {description[:80]}")

# @link:block FnModulesThinkingCognitionBlackboardHasSecurityBlock_95b727 = Structure
    def has_security_block(self) -> bool:
        """是否有安全拦截信号"""
        with self._lock:
            return self._security_block is not None

# @link:block FnModulesThinkingCognitionBlackboardGetSecurityBlock_3d3884 = Structure
    def get_security_block(self) -> Optional[Dict[str, Any]]:
        """获取安全拦截信息"""
        with self._lock:
            return self._security_block

# @link:block FnModulesThinkingCognitionBlackboardClearSecurityBlock_1bdf70 = Structure
    def clear_security_block(self) -> None:
        """清除安全拦截信号"""
        with self._lock:
            self._security_block = None

    # ── 对话框写入（替代 SharedDialog）──

# @link:block FnModulesThinkingCognitionBlackboardOnChange_b51793 = Structure
    def on_change(self, callback: Callable[[str], None]) -> None:
        """注册变更回调 — 每次写入新 dialog entry 时调用"""
        self._change_callbacks.append(callback)

# @link:block FnModulesThinkingCognitionBlackboardNotifyChange_b31794 = Structure
    def _notify_change(self) -> None:
        for cb in self._change_callbacks:
            try:
                cb(self._session_id)
            except Exception as e:
                logger.debug(f"[CognitiveBlackboard] 变更回调异常: {e}")

# @link:block FnModulesThinkingCognitionBlackboardBroadcast_c09d21 = Structure
    def _broadcast(self, entry: DialogEntry) -> None:
        """通过 MessageBus 广播到所有订阅者（fire-and-forget）"""
        try:
            import asyncio
            from modules.thinking.communication.message_bus import (
                Message, MessageType, get_message_bus,
            )
            bus = get_message_bus()
            msg = Message(
                msg_type=MessageType.BROADCAST,
                sender=entry.model_id,
                recipient="broadcast",
                content={
                    "dialog_id": self._session_id,
                    "entry_type": entry.entry_type,
                    "model_id": entry.model_id,
                    "tier": entry.tier,
                    "content": entry.content,
                    "round": entry.round_num,
                    "timestamp": entry.timestamp,
                    "metadata": entry.metadata,
                },
                # 带 session_id：让 MessageBus._emit_event 精确匹配 per-session emitter，
                # 避免多会话并行时 broadcast 走全局 emitter 串台到别的会话。
                metadata={
                    "dialog_id": self._session_id,
                    "session_id": self._session_id,
                    "tier": entry.tier,
                },
            )
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(bus.broadcast(msg))
            except RuntimeError as _swallowed_err:
                logger.debug(f"[_broadcast] ignored RuntimeError: {_swallowed_err}")
        except Exception as e:
            logger.warning(f"[CognitiveBlackboard] 黑板条目广播失败，模型回复可能不出现在 UI session={self._session_id}: {e}", exc_info=True)

    # @link:block BB_WriteThought = Guard · Write · Emit
    def write_thought(
        self, model_id: str, tier: str, content: str,
        round_num: int = 0, metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[DialogEntry]:
        """写入模型思考过程"""
        content_str = str(content)
        if not content_str.strip():
            return None  # 空内容不写入
        entry = DialogEntry(
            entry_type="thought", model_id=model_id, tier=tier,
            content=content_str, round_num=round_num,
            metadata=metadata or {},
        )
        with self._lock:
            self._dialog_entries.append(entry)
            self._dialog_total_count += 1
        self._notify_change()
        self._broadcast(entry)
        return entry

    # @link:block BB_WriteResponse = Write · Emit
    def write_response(
        self, model_id: str, tier: str, content: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> DialogEntry:
        """写入模型最终回复"""
        content_str = str(content)
        entry = DialogEntry(
            entry_type="response", model_id=model_id, tier=tier,
            content=content_str, metadata=metadata or {},
        )
        with self._lock:
            self._dialog_entries.append(entry)
            self._dialog_total_count += 1
        self._notify_change()
        self._broadcast(entry)
        return entry

# @link:block FnModulesThinkingCognitionBlackboardWriteUserInput_fc07dd = Structure
    def write_user_input(self, content: str) -> DialogEntry:
        """写入用户输入"""
        content_str = str(content)
        entry = DialogEntry(
            entry_type="user_input", model_id="user", tier="user",
            content=content_str,
        )
        with self._lock:
            self._dialog_entries.append(entry)
            self._dialog_total_count += 1
        self._notify_change()
        self._broadcast(entry)
        return entry

    # ── 对话框读取（替代 SharedDialog）──

    # @link:block BB_ReadDialog = Retrieve
    def read_dialog(
        self,
        limit: int = 200,
        round_start: int = 0,
        round_end: int = 0,
    ) -> List[Dict[str, Any]]:
        """读取对话框记录

        默认模式（round_start=0 且 round_end=0）从时间尾部逆向收集最近 10 个
        独立轮次槽位 `(model_id, round_num)` 的条目并按时间正序返回：
        - 单模型跑 1~19 轮时自然保留近 10 轮（排除远古轮次）；
        - 多 runner / 重派专家（如第 1 次跑到 31 轮、第 2 次从 0 轮起）时，
          尾部最新运行的 0~N 轮一定完整保留，绝不会被历史高轮次 `max_round - 9` 误过滤导致“隐身”。
        显式传入 round_start 或 round_end 时按指定轮次范围过滤。
        """
        with self._lock:
            entries = list(self._dialog_entries)
            if not entries:
                return []
            if round_start > 0 or round_end > 0:
                max_round = max(e.round_num for e in entries)
                end = round_end if round_end > 0 else max_round
                start = round_start if round_start > 0 else max(0, end - 9)
                filtered = [e for e in entries if start <= e.round_num <= end]
            else:
                seen_slots: set[tuple[str, int]] = set()
                picked: List[Any] = []
                for e in reversed(entries):
                    slot = (e.model_id, e.round_num)
                    if slot not in seen_slots:
                        if len(seen_slots) >= 10:
                            break
                        seen_slots.add(slot)
                    picked.append(e)
                picked.reverse()
                filtered = picked[-limit:] if limit > 0 else picked
            return [e.to_dict() for e in filtered]

    # ── 按 delegation_id 隔离的断点续思考快照存取 ──

    def set_resume_checkpoint(self, key: str, checkpoint: Any) -> None:
        """按 delegation_id（或 model_id）保存断点快照，同时更新兼容字段 resume_context。"""
        with self._lock:
            k = str(key or "").strip()
            if k:
                self.resume_checkpoints[k] = checkpoint
            self.resume_context = checkpoint

    def get_resume_checkpoint(self, key: str = "") -> Optional[Any]:
        """按 key 读取断点快照；未指定 key 时回退兼容字段 resume_context。"""
        with self._lock:
            k = str(key or "").strip()
            if k:
                cp = self.resume_checkpoints.get(k)
                if cp is not None:
                    return cp
                # 兼容旧数据：若单槽 resume_context 的 delegation_id 或 model_id 命中该 key 也返回
                if isinstance(self.resume_context, dict):
                    if (
                        str(self.resume_context.get("delegation_id") or "") == k
                        or str(self.resume_context.get("model_id") or "") == k
                    ):
                        return self.resume_context
                return None
            return self.resume_context

    def clear_resume_checkpoint(self, key: str = "") -> None:
        """清理指定 key 的断点快照（不影响其他委托的断点）。"""
        with self._lock:
            k = str(key or "").strip()
            if k:
                self.resume_checkpoints.pop(k, None)
                if isinstance(self.resume_context, dict):
                    if (
                        str(self.resume_context.get("delegation_id") or "") == k
                        or str(self.resume_context.get("model_id") or "") == k
                    ):
                        self.resume_context = None
            else:
                self.resume_context = None

# @link:block FnModulesThinkingCognitionBlackboardReadDialogByModel_d28ebd = Structure
    def read_dialog_by_model(
        self,
        model_id: str,
        limit: int = 30,
        entry_types: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        """读取指定 model_id 的对话记录（思考/回复/用户输入），供委托过程查看工具使用。

        model_id: 目标模型的 model_id（精确匹配，如专家 runner 的 model_id）。
        entry_types: 可选，过滤条目类型（thought/response/user_input），默认全部。
        limit: 最多返回的条目数（取最新的）。
        """
        if not model_id:
            return []
        wanted = set(entry_types) if entry_types else None
        with self._lock:
            filtered = [
                e.to_dict() for e in self._dialog_entries
                if e.model_id == model_id and (wanted is None or e.entry_type in wanted)
            ]
        return filtered[-limit:]

# @link:block FnModulesThinkingCognitionBlackboardNewEntries_ebbd3d = Structure
    def new_entries(self) -> List[Dict[str, Any]]:
        """获取自上次读取以来的新条目（基于单调计数器，解决 deque 满 500 挤出后恒返回空）。"""
        with self._lock:
            delta = self._dialog_total_count - self._last_read_seq
            if delta <= 0:
                return []
            self._last_read_seq = self._dialog_total_count
            self._last_read_index = len(self._dialog_entries)
            entries = list(self._dialog_entries)
            take = min(delta, len(entries))
            return [e.to_dict() for e in entries[-take:]] if take > 0 else []

# @link:block FnModulesThinkingCognitionBlackboardGetLatestResponse_f937b2 = Structure
    def get_latest_response(
        self, tier: Optional[str] = None, after_timestamp: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """获取最新的一条 response 类型记录"""
        with self._lock:
            for e in reversed(list(self._dialog_entries)):
                if after_timestamp is not None and e.timestamp < after_timestamp:
                    break
                if e.entry_type == "response" and (tier is None or e.tier == tier):
                    return e.to_dict()
        return None

# @link:block FnModulesThinkingCognitionBlackboardGetLatestThought_3b74b8 = Structure
    def get_latest_thought(
        self, tier: Optional[str] = None, after_timestamp: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """获取最新的一条 thought 类型记录"""
        with self._lock:
            for e in reversed(list(self._dialog_entries)):
                if after_timestamp is not None and e.timestamp < after_timestamp:
                    break
                if e.entry_type == "thought" and (tier is None or e.tier == tier):
                    return e.to_dict()
        return None

# @link:block FnModulesThinkingCognitionBlackboardFormatForModel_a25428 = Structure
    def format_for_model(
        self, limit: int = 15, exclude_tier: Optional[str] = None,
        after_index: Optional[int] = None,
    ) -> str:
        """将对话框内容格式化为模型可读的文本"""
        with self._lock:
            entries = list(self._dialog_entries)
        if after_index is not None:
            entries = entries[after_index:]
        if exclude_tier:
            entries = [e for e in entries if e.tier != exclude_tier]
        entries = [
            e for e in entries
            if e.metadata.get("visibility") != "hidden"
            and e.metadata.get("final_visible") is not False
        ]
        entries = entries[-limit:]

        tier_labels = {
            "large": "[总指挥]", "supervisor": "[主管]",
            "expert": "[专家]", "user": "[用户]",
        }

        lines = []
        if entries:
            lines.append("【共享对话框 — 其他模型的最新输出】")
            for e in entries:
                label = tier_labels.get(e.tier, f"[{e.tier}]")
                text = e.content
                # 最高指示置顶 + 醒目标记
                if e.metadata.get("must_follow"):
                    lines.append(f"⚡【最高指示 — 必须遵循】{text}")
                elif e.entry_type == "user_input":
                    lines.append(f"{label} [用户新输入]: {text}")
                else:
                    lines.append(f"{label} {e.model_id}: {text}")
        return "\n".join(lines)

# @link:block FnModulesThinkingCognitionBlackboardSize_985c90 = Structure
    def size(self) -> int:
        """对话框条目数量"""
        with self._lock:
            return len(self._dialog_entries)

    # ── 读取接口 ──

# @link:block FnModulesThinkingCognitionBlackboardSnapshotFor_6bb0ee = Structure
    def snapshot_for(
        self,
        tier: str,
        cursor: int = 0,
    ) -> BlackboardSnapshot:
        """
        为指定 tier 生成快照（含权限过滤）

        cursor：增量读取位置（用于只读新增条目）
        """
        with self._lock:
            # 增量读取起点：cursor 为逻辑索引，补偿已清理的头部 observation
            _obs_start = max(0, cursor - self._deleted_obs)
            # 基础字段所有人都能读
            snapshot_dict: dict = {
                "goal": self.goal,
                "current_plan": self.current_plan.copy(),
                "runtime_state": self.runtime_state.copy(),
                "metadata": {
                    "turn_id": self._turn_id,
                    "session_id": self._session_id,
                    "snapshot_time": time.time(),
                },
            }

            # 按 tier 过滤可见内容
            if tier == "large":
                # Large 看到全部
                snapshot_dict["observations"] = self.observations[_obs_start:]
                snapshot_dict["delegations"] = self.delegations.copy()
                snapshot_dict["expert_findings"] = self.expert_findings.copy()
            elif tier == "supervisor":
                # Q-17: Supervisor只看到自己的发现，不能访问expert的私密发现
                snapshot_dict["observations"] = [
                    o for o in self.observations[_obs_start:]
                    if o.tier in ("expert", "supervisor")
                ]
                snapshot_dict["delegations"] = self.delegations.copy()
                # Only show findings from supervisor tier or marked as shared
                snapshot_dict["expert_findings"] = {
                    k: v for k, v in self.expert_findings.items()
                    if v.source_tier == "supervisor" or v.metadata.get("shared", False)
                }
            elif tier == "expert":
                # Expert 只看到最近的观察和执行历史
                snapshot_dict["observations"] = self.observations[_obs_start:][-5:]
                snapshot_dict["delegations"] = {}
                snapshot_dict["expert_findings"] = {}
            else:
                snapshot_dict["observations"] = []
                snapshot_dict["delegations"] = {}
                snapshot_dict["expert_findings"] = {}

            return BlackboardSnapshot(**snapshot_dict)

# @link:block FnModulesThinkingCognitionBlackboardGetObservationsSince_1af521 = Structure
    def get_observations_since(self, cursor: int) -> List[Observation]:
        """获取自 cursor 之后的新观察（cursor 为逻辑索引，自动补偿已清理的头部）"""
        with self._lock:
            start = max(0, cursor - self._deleted_obs)
            return self.observations[start:]

# @link:block FnModulesThinkingCognitionBlackboardGetStatus_ee25f1 = Structure
    def get_status(self) -> dict:
        """获取黑板状态摘要"""
        with self._lock:
            return {
                "turn_id": self._turn_id[:8],
                "goal_set": bool(self.goal),
                "plan_steps": len(self.current_plan),
                "observations_count": len(self.observations),
                "delegations_count": len(self.delegations),
                "findings_count": len(self.expert_findings),
                "has_final_response": bool(self.final_response),
                "dialog_entries": len(self._dialog_entries),
            }

    # ── 持久化：按 (session_id, blackboard_id) 落库 ──

# @link:block FnModulesThinkingCognitionBlackboardBlackboardId_9fb421 = Structure
    @property
    def blackboard_id(self) -> str:
        return self._blackboard_id

# @link:block FnModulesThinkingCognitionBlackboardToStateDict_a8c668 = Structure
    def to_state_dict(self) -> Dict[str, Any]:
        """序列化黑板完整状态（供 DB 持久化 / 断点恢复）"""
        from dataclasses import asdict
        with self._lock:
            return {
                "session_id": self._session_id,
                "turn_id": self._turn_id,
                "blackboard_id": self._blackboard_id,
                "goal": self.goal,
                "current_plan": self.current_plan,
                "active_tasks": self.active_tasks,
                "observations": [asdict(o) for o in self.observations],
                "risks": self.risks,
                "memory_refs": self.memory_refs,
                "delegations": {k: asdict(v) for k, v in self.delegations.items()},
                "expert_findings": {k: asdict(v) for k, v in self.expert_findings.items()},
                "decisions": self.decisions,
                "runtime_state": self.runtime_state,
                "final_response": self.final_response,
                "dialog_entries": [d.to_dict() for d in self._dialog_entries],
                "resume_context": self.resume_context,
                "resume_checkpoints": dict(self.resume_checkpoints),
            }

# @link:block FnModulesThinkingCognitionBlackboardRestore_48ecaf = Structure
    def _restore(self, data: Dict[str, Any]) -> None:
        """从序列化状态恢复黑板内容"""
        from dataclasses import asdict
        with self._lock:
            self.goal = data.get("goal", "")
            self.current_plan = data.get("current_plan", []) or []
            self.active_tasks = data.get("active_tasks", []) or []
            for raw in data.get("observations", []) or []:
                self.observations.append(Observation(
                    observation_id=raw.get("observation_id", ""),
                    tier=raw.get("tier", ""),
                    content=raw.get("content", ""),
                    created_at=raw.get("created_at", time.time()),
                    metadata=raw.get("metadata", {}) or {},
                ))
            self.risks = data.get("risks", []) or []
            self.memory_refs = data.get("memory_refs", []) or []
            for k, raw in (data.get("delegations", {}) or {}).items():
                self.delegations[k] = Delegation(
                    delegation_id=raw.get("delegation_id", ""),
                    role=raw.get("role", ""),
                    task=raw.get("task", ""),
                    status=raw.get("status", "pending"),
                    error=raw.get("error", ""),
                    created_at=raw.get("created_at", time.time()),
                    metadata=raw.get("metadata", {}) or {},
                    caller_model_id=raw.get("caller_model_id", ""),
                    caller_tier=raw.get("caller_tier", ""),
                    parent_delegation_id=raw.get("parent_delegation_id", ""),
                    return_to_model_id=raw.get("return_to_model_id", ""),
                    return_to_session_id=raw.get("return_to_session_id", ""),
                    origin_task_id=raw.get("origin_task_id", ""),
                    probe_id=raw.get("probe_id", ""),
                    target_tier=raw.get("target_tier", ""),
                    target_model_id=raw.get("target_model_id", ""),
                    progress=raw.get("progress", ""),
                    context_summary=raw.get("context_summary", ""),
                    child_delegation_ids=raw.get("child_delegation_ids", []) or [],
                    updated_at=raw.get("updated_at", time.time()),
                )
            for k, raw in (data.get("expert_findings", {}) or {}).items():
                self.expert_findings[k] = ExpertFinding(
                    finding_id=raw.get("finding_id", ""),
                    source_tier=raw.get("source_tier", ""),
                    role=raw.get("role", ""),
                    content=raw.get("content", ""),
                    status=raw.get("status", "pending"),
                    created_at=raw.get("created_at", time.time()),
                    metadata=raw.get("metadata", {}) or {},
                )
            self.decisions = data.get("decisions", []) or []
            self.runtime_state = data.get("runtime_state", {}) or {}
            self.final_response = data.get("final_response")
            for raw in data.get("dialog_entries", []) or []:
                self._dialog_entries.append(DialogEntry(
                    entry_id=raw.get("entry_id", ""),
                    entry_type=raw.get("type", "thought"),
                    model_id=raw.get("model_id", ""),
                    tier=raw.get("tier", ""),
                    content=raw.get("content", ""),
                    round_num=raw.get("round", 0),
                    timestamp=raw.get("timestamp", time.time()),
                    metadata=raw.get("metadata", {}) or {},
                ))
                self._dialog_total_count += 1
            self.resume_context = data.get("resume_context")
            raw_cps = data.get("resume_checkpoints")
            if isinstance(raw_cps, dict):
                self.resume_checkpoints = dict(raw_cps)

# @link:block FnModulesThinkingCognitionBlackboardPersist_d336d3 = Structure
    def persist(self) -> None:
        """按 (session_id, blackboard_id) 落库黑板快照（失败不阻塞）"""
        try:
            from modules.database.blackboard_repo import save_blackboard
            save_blackboard(self.to_state_dict())
        except (SQLAlchemyError, ImportError, OSError, RuntimeError) as e:
            # 黑板快照是中断回复的恢复源；落库失败必须可见
            logger.warning(f"[persist] 黑板快照落库失败 session={self._session_id}: {e}", exc_info=True)

# @link:block FnModulesThinkingCognitionBlackboardLoad_e64ce2 = Structure
    @classmethod
    def load(cls, session_id: str, blackboard_id: str) -> Optional["CognitiveBlackboard"]:
        """按 (session_id, blackboard_id) 恢复黑板快照"""
        try:
            from modules.database.blackboard_repo import load_blackboard
            data = load_blackboard(session_id, blackboard_id)
        except (SQLAlchemyError, ImportError, OSError, RuntimeError) as e:
            logger.warning(f"[CognitiveBlackboard] 读取黑板快照失败 session={session_id} bb={blackboard_id}: {e}", exc_info=True)
            data = None
        if not data:
            return None
        bb = cls(
            session_id=data.get("session_id", session_id),
            turn_id=data.get("turn_id", ""),
            blackboard_id=blackboard_id,
        )
        bb._restore(data)
        return bb
