"""
多模型编排器

直接执行：安全验证 → 记忆上下文 → 专家引导(情绪+价值观+安全) →
多模型思考(Multi-Model Thinking) → 输出审查 → 记忆存储

模型不直接调用模型 → 模型调用工具 → 工具操纵探针 → 探针激活模型
"""
import time
import uuid
import asyncio
import threading
from typing import List, Dict, Optional, Any, Callable

from modules.thinking.ports import (
    ActivityNotifierPort,
    GuidancePort,
    OutputReviewPort,
    SecurityPort,
)
# 轮次状态机：声明见 modules/thinking/orchestrator.link 的 `state turn`。
# 顶层导入（pool 只依赖 infra.context_types），避免每处调用点重复 import。
from modules.thinking.context.pool import TurnState

from utils.logger import setup_logger

logger = setup_logger("multi_model_orchestrator")

# ── 全局会话注册表（供管理 API 和 probe_tools 查询）──
_session_registry: Dict[str, Dict[str, Any]] = {}
_session_registry_lock = threading.Lock()

# 每轮实际注入 AI 的【对话历史】原文（供 api_stream 附带给前端展开栏，
# 保证前端展示的会话记忆 = AI 实际发送的对话记录，同一数据源天然一致）
_session_dialog_history: Dict[str, str] = {}
_session_dialog_history_lock = threading.Lock()


# @link:block FnModulesThinkingMultiModelOrchestratorGetActiveSessions_96f86a = Structure
def get_active_sessions() -> List[Dict[str, Any]]:
    """获取所有活跃会话信息"""
    with _session_registry_lock:
        return list(_session_registry.values())


# @link:block FnModulesThinkingMultiModelOrchestratorSyncSessionState_f2ad0e = Structure
def _sync_session_state(turn_context: Any, session_id: str) -> None:
    """把轮次状态同步到会话表（只读字段，任何异常不得打断回回合）。

    管理 API 的 `/sessions` 直接读 `state` / `is_active` 两个字段；此前它们只在
    创建时写死为 "planning" + True，于是会话永远显示"规划中"。现在它们跟随
    `TurnContext.state`（声明见 modules/thinking/orchestrator.link 的 `state turn`）。
    """
    if turn_context is None:
        return
    state = getattr(turn_context, "state", None)
    if state is None:
        return
    with _session_registry_lock:
        info = _session_registry.get(session_id or "")
        if info is None:
            return
        info["state"] = getattr(state, "value", str(state))
        info["is_active"] = bool(getattr(turn_context, "is_active", False))


# @link:block FnModulesThinkingMultiModelOrchestratorAdvanceTurnState_e5162b = Structure
def _advance_turn_state(turn_context: Any, state: Any, session_id: str = "") -> None:
    """推进轮次状态机（idle → planning → executing → integrating → complete/error）。

    同一入口集中所有推进点，目的是让 L4（`state turn`）能把“声明的每条转换”对到
    一个真实调用点。`TurnContext` 的测试替身不实现 `transition_to` 时直接跳过：
    状态推进属可观测性，不得因替身缺方法而打断回合。
    """
    if turn_context is None:
        return
    transition = getattr(turn_context, "transition_to", None)
    if transition is None:
        return
    transition(state)
    _sync_session_state(turn_context, session_id)


# @link:block FnModulesThinkingMultiModelOrchestratorResolveActiveLargeRole_bbce20 = Structure
def resolve_active_large_role() -> str:
    """解析当前激活的总指挥角色 key

    优先级：orchestrator（内置总指挥）> 激活的自定义 large agent。
    与 chat_light/prompt_composer 的选人设逻辑保持一致，
    确保编排页切换总指挥后，启动身份跟随激活的 large 角色。
    """
    try:
        from config.settings import settings as _cfg
        if _cfg.get_agent_active("orchestrator"):
            return "orchestrator"
        for ca in _cfg.get_custom_agents():
            if ca.get("tier") == "large" and ca.get("role") and _cfg.get_agent_active(ca["role"]):
                return ca["role"]
    except Exception as _swallowed_err:
        logger.warning(
            "[编排器] 解析激活总指挥角色失败，降级为 orchestrator: %s: %s",
            type(_swallowed_err).__name__,
            _swallowed_err,
        )
    return "orchestrator"


# @link:block FnModulesThinkingMultiModelOrchestratorPushMentalActivity_5c494f = Structure
async def _push_mental_activity(session_id: str, inner_thoughts: str) -> None:
    """把良知内心独白作为 mental 事件推送到前端并持久化（生产唯一入口）。

    心理活动持久化为 role="mental"：前端切会话后可见历史；恢复 AI 上下文时
    按 role 过滤，不污染模型输入。纯通知失败不得影响主思考流程。
    """
    try:
        from modules.thinking.frontend_channel import push_content
        await push_content(
            session_id,
            msg_type="mental",
            event="mental",
            content=inner_thoughts,
            role="mental",
            data={"label": "心理活动"},
            persist=True,
        )
    except Exception as e:
        logger.warning(
            "[编排器] 心理活动推送失败 (非致命, session=%s): %s: %s",
            str(session_id or "")[:8],
            type(e).__name__,
            e,
        )


class MultiModelOrchestrator:
    """多模型编排器"""

# @link:block FnModulesThinkingMultiModelOrchestratorInit_fab4b4 = Structure
    def __init__(
        self,
        activity_notifier: Optional[ActivityNotifierPort] = None,
        security: Optional[SecurityPort] = None,
        guidance_service: Optional[GuidancePort] = None,
        output_reviewer: Optional[OutputReviewPort] = None,
    ):
        self._activity_notifier = activity_notifier
        self._security = security
        self._guidance_service = guidance_service
        self._output_reviewer = output_reviewer
        # S7: WebSocket 消息队列（per-session 串行处理）
        self._request_queues: Dict[str, asyncio.Queue] = {}
        self._queue_consumers: Dict[str, asyncio.Task] = {}

# @link:block FnModulesThinkingMultiModelOrchestratorGetActivityNotifier_d66d15 = Structure
    def _get_activity_notifier(self) -> ActivityNotifierPort:
        if self._activity_notifier is None:
            from modules.thinking.adapters import DifferenceDetectorActivityNotifier

            self._activity_notifier = DifferenceDetectorActivityNotifier()
        return self._activity_notifier

# @link:block FnModulesThinkingMultiModelOrchestratorGetSecurity_bb1ddc = Structure
    def _get_security(self) -> SecurityPort:
        if self._security is None:
            from modules.thinking.adapters import SecurityApiAdapter

            self._security = SecurityApiAdapter()
        return self._security

# @link:block FnModulesThinkingMultiModelOrchestratorGetGuidanceService_8ca3e5 = Structure
    def _get_guidance_service(self) -> GuidancePort:
        if self._guidance_service is None:
            from modules.thinking.adapters import PreGenExpertGuidanceAdapter

            self._guidance_service = PreGenExpertGuidanceAdapter()
        return self._guidance_service

# @link:block FnModulesThinkingMultiModelOrchestratorGetOutputReviewer_5a13f9 = Structure
    def _get_output_reviewer(self) -> OutputReviewPort:
        if self._output_reviewer is None:
            from modules.thinking.adapters import OutputSystemReviewAdapter

            self._output_reviewer = OutputSystemReviewAdapter()
        return self._output_reviewer

    # ------------------------------------------------------------------
    # S7: WebSocket 消息队列 (per-session 串行处理)
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingMultiModelOrchestratorGetOrCreateQueue_f0e602 = Structure
    def _get_or_create_queue(self, session_id: str) -> asyncio.Queue:
        """获取或创建会话的请求队列，并启动消费者（若未运行）"""
        if session_id not in self._request_queues:
            self._request_queues[session_id] = asyncio.Queue(maxsize=20)
            # 启动该 session 的串行消费者
            consumer_task = asyncio.ensure_future(self._session_consumer(session_id))
            self._queue_consumers[session_id] = consumer_task
            logger.info(f"[Orchestrator] 启动会话消费者: {session_id[:12]}")
        return self._request_queues[session_id]

# @link:block FnModulesThinkingMultiModelOrchestratorSessionConsumer_d55d20 = Structure
    async def _session_consumer(self, session_id: str) -> None:
        """串行处理队列中的请求，一次只处理一条，防止并发导致消息丢失"""
        queue = self._request_queues[session_id]
        idle_timeout = 300  # 5 分钟无请求则关闭消费者

        try:
            while True:
                try:
                    # 等待队列中的下一个请求，超时则退出消费者
                    request_data = await asyncio.wait_for(queue.get(), timeout=idle_timeout)

                    if request_data is None:
                        # 收到关闭信号
                        logger.info(f"[Orchestrator] 会话消费者关闭: {session_id[:12]}")
                        break

                    user_input, kwargs, result_queue = request_data

                    try:
                        # 异步调用 process()，获取结果
                        result = await self.process(user_input, session_id=session_id, **kwargs)
                        await result_queue.put(("success", result))
                    except Exception as e:
                        logger.error(f"[Orchestrator] 会话处理异常: {e}")
                        await result_queue.put(("error", str(e)))
                    finally:
                        queue.task_done()

                except asyncio.TimeoutError:
                    # 队列空闲超时，退出消费者（下次请求时重建）
                    logger.info(f"[Orchestrator] 会话消费者空闲超时，关闭: {session_id[:12]}")
                    break
                except Exception as e:
                    logger.error(f"[Orchestrator] 会话消费者异常: {e}")
                    break
        finally:
            self._request_queues.pop(session_id, None)
            self._queue_consumers.pop(session_id, None)

# @link:block FnModulesThinkingMultiModelOrchestratorProcessAsync_78739a = Structure
    async def process_async(
        self,
        user_input: str,
        context: List[Dict] = None,
        short_term_memory: List[str] = None,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        session_id: Optional[str] = None,
        model_id: str = "large_primary",
    ) -> Dict:
        """异步处理入口 — 通过队列确保同一会话的请求串行处理（防止 WebSocket 消息丢失）

        Args:
            model_id: 大模型标识（如 large_primary, large_coder），用于隔离记忆/guidance

        Returns:
            与 process() 相同的返回格式
        """
        if not session_id:
            session_id = f"session_{uuid.uuid4().hex[:12]}"

        queue = self._get_or_create_queue(session_id)
        result_queue: asyncio.Queue = asyncio.Queue()

        # 将请求入队
        kwargs = {
            "context": context,
            "short_term_memory": short_term_memory,
            "event_callback": event_callback,
            "model_id": model_id,
        }
        await queue.put((user_input, kwargs, result_queue))

        # 等待处理结果（超时 300 秒）
        try:
            result_type, result_data = await asyncio.wait_for(
                result_queue.get(),
                timeout=300.0
            )
        except asyncio.TimeoutError:
            logger.error(
                f"[Orchestrator] 会话处理超时 (300s): {session_id[:12]}, "
                f"consumer 可能异常"
            )
            raise RuntimeError(
                "处理超时：会话可能已异常退出"
            )

        if result_type == "success":
            return result_data
        else:
            raise RuntimeError(f"处理失败: {result_data}")

    # ------------------------------------------------------------------
    # 公共 API
    # ------------------------------------------------------------------

    # @link:block Orchestrate
    async def process(
        self,
        user_input: str,
        context: List[Dict] = None,
        short_term_memory: List[str] = None,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        session_id: Optional[str] = None,
        model_id: str = "large_primary",
        risk_spec: Optional[Any] = None,
        risk_caller: Optional[Any] = None,
        risk_event_emitter: Optional[Any] = None,
        risk_repo: Optional[Any] = None,
        risk_recaller: Optional[Any] = None,
        risk_private_repo: Optional[Any] = None,
        risk_decision_fn: Optional[Any] = None,
        risk_autonomous_runner_fn: Optional[Any] = None,
    ) -> Dict:
        """
        处理用户输入 — 主入口（纯异步）

        Args:
            model_id: 大模型标识，用于隔离记忆、guidance 和身份配置

        Returns:
            调度结果 dict:
            {response, focus, active_modules, sleep_modules, degraded,
             module_results, decisions, resource_status, security_passed,
             elapsed_ms, trace_id}
        """
        self._current_model_id = model_id
        if context is None:
            context = []
        if short_term_memory is None:
            short_term_memory = []

        # S5 修复：确保 session_id 非空
        if not session_id:
            session_id = f"session_{uuid.uuid4().hex[:12]}"
            logger.info(f"[编排器] 自动生成 session_id: {session_id}")

        start_time = time.time()
        trace_id = str(uuid.uuid4())
        # 透传事件回调（后续被 ContinuousThinker 使用）
        logger.info(f"[编排器] 接收输入 (len={len(user_input or '')})")

        # 通知差异检测器有活动
        try:
            self._get_activity_notifier().notify_activity()
        except Exception as e:
            logger.warning(
                "[编排器] 活动通知失败 (非致命, session=%s): %s: %s",
                str(session_id or "")[:8],
                type(e).__name__,
                e,
            )

        # @link:block Orch_Guard = Guard
        # ---- 1. 安全验证 ----
        security_passed, security_error = await self._validate_security(user_input)
        if not security_passed:
            logger.warning(f"[安全拦截] {security_error}")
            return self._build_security_error(security_error, start_time)

        # @link:block Orch_Risk = Guard · Retrieve · Think · Emit
        # ---- 1.5 Risk 模式策略分支（安全验证通过后执行；对齐 agent 模式：先跑良知/情绪引导并注入多轮历史） ----
        if risk_spec is not None:
            from modules.thinking.risk.engine import run_risk_session
            from modules.thinking.risk.model_caller import RealRiskModelCaller

            expert_guidance = await self._run_expert_pipeline(
                user_input, owner_id=model_id, session_id=session_id
            )
            inner_thoughts = (expert_guidance or {}).get("inner_thoughts", "") if isinstance(expert_guidance, dict) else ""
            if inner_thoughts:
                try:
                    from modules.thinking.probes.probe_tools import set_session_guidance
                    set_session_guidance(session_id or "", {"inner_thoughts": inner_thoughts}, model_id=model_id)
                except Exception as _g_err:
                    logger.debug("[Risk] 会话良知引导注入跳过: %s", _g_err)
                await _push_mental_activity(session_id or "", inner_thoughts)

            caller = risk_caller or RealRiskModelCaller()

            async def _risk_review(text: str) -> str:
                return await self._review_output(text, user_input, expert_guidance, None)

            risk_res = await run_risk_session(
                spec=risk_spec,
                user_input=user_input,
                caller=caller,
                repo=risk_repo,
                emit_event=risk_event_emitter,
                output_reviewer=_risk_review,
                defer_finalize=True,
                recaller=risk_recaller,
                private_repo=risk_private_repo,
                decision_fn=risk_decision_fn,
                autonomous_runner_fn=risk_autonomous_runner_fn,
                history=context,
                conscience_guidance=inner_thoughts,
            )
            final_response = str(risk_res.get("final_response") or "")
            elapsed_ms = (time.time() - start_time) * 1000
            return {
                "response": final_response,
                "focus": "risk",
                "active_modules": ["risk"],
                "sleep_modules": [],
                "degraded": False,
                "module_results": [
                    {
                        "module": "risk",
                        "success": risk_res.get("state") == "completed",
                        "output": {
                            "run_id": risk_res.get("run_id", ""),
                            "state": risk_res.get("state", ""),
                            "stop_reason": risk_res.get("stop_reason", ""),
                            "completed_rounds": risk_res.get("completed_rounds", 0),
                            "attempted_rounds": risk_res.get("attempted_rounds", 0),
                        },
                        "latency_ms": elapsed_ms,
                    }
                ],
                "decisions": {
                    "priority_weights": {},
                    "related_memory": [],
                    "context_related": [],
                    "probe_signals": [],
                },
                "resource_status": {},
                "security_passed": True,
                "elapsed_ms": elapsed_ms,
                "trace_id": trace_id,
                "risk_pending_finalization": risk_res.get("pending_finalization"),
                "risk_conflict": risk_res.get("state") == "conflict",
            }

        # ---- 2. 设置执行模式 ----
        try:
            from modules.thinking.context.controller import get_context_controller
            from config.settings import settings as _cfg
            get_context_controller().set_mode(_cfg.effective_execution_mode)
        except Exception as e:
            logger.warning(f"Orchestrator 设置执行模式失败: {e}")

        # @link:block Orch_Retrieve = Retrieve
        # ---- 3. 专家引导 (情绪 + 价值观) ----
        # 由激活的 Skill 决定是否运行，目前默认始终运行
        expert_guidance = await self._run_expert_pipeline(
            user_input, owner_id=model_id, session_id=session_id
        )

        # ---- 3.5 技能匹配：不自动注入 ----
        # 关键词匹配只是猜测（match_skill 靠字面加权，min_score 默认 1），
        # 把它当作确定结果会把技能全文套到模型身上，而模型并不知道为什么。
        # 因此这里不再产出 skill_id；真正的「建议」由 _build_prompt 里的
        # skill_suggestion 上下文片段发出（模型可自行 request_skill 激活），
        # 用户显式设置的 forced_skill 仍由下游 ModelRunnerManager 直接生效。
        skill_id = ""

        # @link:block Orch_Think = Think
        # ---- 4. 多模型思考 (核心) ----
        thinking_result = await self._execute_multi_model_thinking(
            user_input=user_input,
            session_id=session_id,
            expert_guidance=expert_guidance,
            event_callback=event_callback,
            skill_id=skill_id,
            context=context,  # 传递对话历史用于短期记忆
            model_id=model_id,
        )

        raw_response = thinking_result.get("response", "")
        thinking_history = thinking_result.get("thinking_history", [])
        thinking_turns = thinking_result.get("thinking_turns", 0)
        probe_signals = thinking_result.get("probe_signals", [])
        blackboard = thinking_result.get("blackboard")

        # @link:block Orch_Review = Think
        # ---- 5. 输出审查 (专家系统) ----
        final_response = await self._review_output(raw_response, user_input, expert_guidance, blackboard)

        # 状态机 integrating → complete：本轮结束（失败路径已由 ERROR 占位，不覆盖）
        turn_context = thinking_result.get("turn_context")
        if turn_context is not None and getattr(turn_context, "state", None) == TurnState.INTEGRATING:
            _advance_turn_state(turn_context, TurnState.COMPLETE, session_id)

        # 因果置信度反馈已合并进记忆总结（threshold_extract），按消息数阈值触发，
        # 不再在每轮回复后单独调用模型。
        elapsed_ms = (time.time() - start_time) * 1000

        # @link:block Orch_Emit = Emit
        # ---- 组装返回 ----
        return {
            "response": final_response,
            "focus": "multi_model",
            "active_modules": ["thinking"],
            "sleep_modules": [],
            "degraded": False,
            "module_results": [
                {
                    "module": "thinking",
                    "success": True,
                    "output": {
                        "response": raw_response,
                        "thinking_history": thinking_history,
                        "thinking_turns": thinking_turns,
                        "probe_signals": probe_signals,
                    },
                    "latency_ms": elapsed_ms,
                }
            ],
            "decisions": {
                "priority_weights": {},
                "related_memory": [],
                "context_related": [],
                "probe_signals": probe_signals,
            },
            "resource_status": {},
            "security_passed": True,
            "elapsed_ms": elapsed_ms,
            "trace_id": trace_id,
        }

    # ------------------------------------------------------------------
    # 1. 安全验证
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingMultiModelOrchestratorValidateSecurity_7da413 = Structure
    async def _validate_security(self, user_input: str):
        return self._get_security().validate_input(user_input)

# @link:block FnModulesThinkingMultiModelOrchestratorBuildSecurityError_e8ff6c = Structure
    @staticmethod
    def _build_security_error(error: str, start_time: float) -> dict:
        return {
            "response": f"[安全拦截] {error}",
            "focus": "security_blocked",
            "active_modules": [],
            "sleep_modules": [],
            "degraded": False,
            "module_results": [],
            "decisions": {"priority_weights": {}, "related_memory": [], "context_related": []},
            "resource_status": {},
            "security_passed": False,
            "elapsed_ms": (time.time() - start_time) * 1000,
        }

    # ------------------------------------------------------------------
    # 3. 专家引导
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingMultiModelOrchestratorRunExpertPipeline_d3d319 = Structure
    async def _run_expert_pipeline(self, user_input: str, owner_id: str = "large_primary", session_id: str = "") -> dict:
        if session_id:
            try:
                return await self._get_guidance_service().run(user_input, owner_id=owner_id, session_id=session_id)
            except TypeError:
                pass
        return await self._get_guidance_service().run(user_input, owner_id=owner_id)

    # ------------------------------------------------------------------
    # 3.5 技能匹配
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingMultiModelOrchestratorMatchSkill_92696f = Structure
    def _match_skill(self, user_input: str) -> str:
        """根据用户输入自动匹配技能，返回 skill_id 或空字符串

        强制技能优先：用户设置了 forced_skill 时直接使用它，不做自动匹配。
        """
        try:
            from config.settings import settings as _cfg
            forced = _cfg.get_forced_skill()
            if forced:
                logger.info(f"[编排器] 强制技能生效: {forced}")
                return forced
        except Exception as e:
            logger.warning(
                "[编排器] 读取强制技能失败 (非致命): %s: %s",
                type(e).__name__,
                e,
            )
        try:
            from modules.thinking.skills import get_skill_manager
            skill = get_skill_manager().match_skill(user_input, role=resolve_active_large_role())
            if skill:
                logger.info(f"[编排器] 技能匹配: {skill.id} ({skill.name})")
                return skill.id
        except Exception as e:
            logger.warning(
                "[编排器] 技能匹配失败 (非致命): %s: %s",
                type(e).__name__,
                e,
            )
        return ""

    # ------------------------------------------------------------------
    # 5. 多模型思考 (核心)
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingMultiModelOrchestratorBuildProbeStartedContent_2ff199 = Structure
    def _build_probe_started_content(
        self, user_input: str, session_id: str, skill_id: str = ""
    ) -> dict:
        """构造 probe_started 命令内容（大模型激活）

        identity_key 必须跟随编排页激活的总指挥角色（resolve_active_large_role），
        不能硬编码 orchestrator——否则切换总指挥后启动会被启停开关拒绝。
        """
        return {
            "action": "probe_started",
            "probe_id": "probe_user_input",
            "target_tier": "large",
            "identity_key": resolve_active_large_role(),
            "task_description": user_input,
            "return_to_model_id": "",
            "return_to_session_id": session_id,
            "priority": 10,
            "ttl_seconds": 3600,
            "caller_tier": "system",
            "skill_id": skill_id,
        }

# @link:block FnModulesThinkingMultiModelOrchestratorExecuteMultiModelThinking_e0185f = Structure
    def _init_thinking_session(
        self, user_input: str, session_id: str, context: Optional[List[Dict]]
    ) -> tuple:
        """初始化 TurnContext + CognitiveBlackboard，并注册到全局会话表与安全门控。"""
        turn_context = None
        blackboard = None
        try:
            from modules.thinking.context.pool import TurnContext
            from modules.thinking.cognition.blackboard import CognitiveBlackboard
            turn_context = TurnContext(session_id=session_id or "", user_input=user_input)
            blackboard = CognitiveBlackboard(
                session_id=session_id or "",
                turn_id=turn_context.turn_id,
            )
            blackboard.set_goal(user_input)
            with _session_registry_lock:
                _session_registry[session_id or ""] = {
                    "session_id": session_id or "",
                    "state": turn_context.state.value,
                    "is_active": turn_context.is_active,
                    "turn_id": turn_context.turn_id,
                    "blackboard": blackboard,
                    "turn_context": turn_context,
                    "started_at": time.time(),
                }
        except Exception as e:
            logger.warning(
                "[编排器] 会话初始化失败 (session=%s): %s: %s",
                str(session_id or "")[:8],
                type(e).__name__,
                e,
                exc_info=True,
            )
            blackboard = None
            turn_context = None

        if context:
            prev_user_time = 0.0
            for msg in reversed(context[:-1]):
                if msg.get("role") == "user" and msg.get("timestamp"):
                    prev_user_time = msg["timestamp"]
                    break
            if prev_user_time > 0:
                if turn_context:
                    turn_context.last_user_message_time = prev_user_time
                if blackboard:
                    blackboard.runtime_state["last_user_message_time"] = prev_user_time

        if blackboard:
            try:
                from infra.security_gate import get_tool_security_gate
                get_tool_security_gate().set_active_blackboard(blackboard)
            except Exception as e:
                logger.warning("注入 Blackboard 到 SecurityGate 失败，安全判定可能缺少上下文: %s", e, exc_info=True)
        return turn_context, blackboard

    async def _start_runner_manager(
        self,
        session_id: str,
        blackboard: Any,
        turn_context: Any,
        timings: dict,
        start: float,
    ) -> Any:
        """获取并启动会话级 ModelRunnerManager。"""
        runner_manager = None
        try:
            from modules.thinking.core.model_runner import get_runner_manager
            t_before = time.time()
            runner_manager = get_runner_manager(
                session_id or "",
                blackboard=blackboard,
                turn_context=turn_context,
            )
            await runner_manager.start_listening()
            with _session_registry_lock:
                if (session_id or "") in _session_registry:
                    _session_registry[session_id or ""]["runner_manager"] = runner_manager
            t3 = time.time() - start
            timings["ModelRunnerManager"] = (t3 - timings.get("SessionLifecycle", (0,))[0], "模型运行管理器启动")
            logger.info(
                f"[ModelRunnerManager] 已启动: "
                f"session={str(session_id)[:8] if session_id else '?'} (+{time.time() - t_before:.3f}s)"
            )
        except Exception as e:
            logger.warning(f"[ModelRunnerManager] 启动失败 (非致命): {e}")
        return runner_manager

    async def _inject_blackboard_context(
        self,
        session_id: str,
        blackboard: Any,
        context: Optional[List[Dict]],
        expert_guidance: dict,
        model_id: str,
    ) -> None:
        """向黑板注入会话历史与良知内心独白，并同步推送前端心理活动。"""
        if blackboard and context:
            history_lines = []
            for msg in context[-12:]:
                role = msg.get("role", "unknown")
                content = msg.get("content", "")
                if content and isinstance(content, str):
                    history_lines.append(f"[{role}]: {content[:500]}")
            if history_lines:
                history_text = "【对话历史】\n" + "\n".join(history_lines)
                try:
                    blackboard.add_observation(
                        tier="system",
                        content=history_text,
                        metadata={"context_type": "conversation_history"},
                    )
                except Exception as _obs_err:
                    logger.warning(
                        "[编排器] 写入对话历史到黑板失败 (非致命, session=%s): %s: %s",
                        str(session_id or "")[:8],
                        type(_obs_err).__name__,
                        _obs_err,
                    )
                try:
                    with _session_dialog_history_lock:
                        _session_dialog_history[session_id or ""] = history_text
                except Exception as _cache_err:
                    logger.warning(
                        "[编排器] 缓存会话对话历史失败 (非致命, session=%s): %s: %s",
                        str(session_id or "")[:8],
                        type(_cache_err).__name__,
                        _cache_err,
                    )
                logger.info(f"[编排器] 注入对话历史到黑板: {len(history_lines)} 条, {len(history_text)} 字符")
        else:
            logger.info(f"[编排器] 无对话历史 (blackboard={bool(blackboard)}, context={len(context) if context else 0})")

        inner_thoughts = expert_guidance.get("inner_thoughts", "") if expert_guidance else ""
        if inner_thoughts:
            if blackboard:
                blackboard.add_observation(
                    tier="system",
                    content=inner_thoughts,
                    metadata={"context_type": "conscience_guidance"},
                )
            try:
                from modules.thinking.probes.probe_tools import set_session_guidance
                set_session_guidance(session_id or "", {"inner_thoughts": inner_thoughts}, model_id=model_id)
            except Exception as e:
                logger.warning(
                    "[编排器] 会话引导注入失败 (非致命, session=%s): %s: %s",
                    str(session_id or "")[:8],
                    type(e).__name__,
                    e,
                )
            await _push_mental_activity(session_id or "", inner_thoughts)

    async def _wait_for_large_model(
        self,
        session_id: str,
        blackboard: Any,
        bus: Any,
        orch_channel: str,
        timings: dict,
    ) -> tuple:
        """订阅 orch_channel 并轮询等待大模型完成（含 pending 委托宽限期）。"""
        t_wait_start = time.time()
        final_response = ""
        POLL_INTERVAL = 15
        done_event = asyncio.Event()
        logger.info(f"[编排器] 等待 thinking_complete: channel={orch_channel} session={session_id}")

        async def _on_orchestrator_msg(_msg):
            try:
                msgs = await bus.receive(orch_channel, limit=100)
                for m in msgs:
                    content = m.content if hasattr(m, "content") else {}
                    if (
                        isinstance(content, dict)
                        and content.get("action") == "thinking_complete"
                        and content.get("tier") == "large"
                        and content.get("session_id") == session_id
                    ):
                        done_event.set()
                        return
            except Exception as e:
                logger.warning(f"[编排器] 消息回调异常: {e}")

        def _has_pending_delegations() -> bool:
            try:
                with _session_registry_lock:
                    info = _session_registry.get(session_id or "")
                if info:
                    mgr = info.get("runner_manager")
                    if mgr:
                        for r in mgr.get_active_runners().values():
                            if r.tier == "large" and r._thinker:
                                pending = getattr(r._thinker, "_pending_delegations", None) or {}
                                if any(isinstance(v, dict) and v.get("status") == "pending" for v in pending.values()):
                                    return True
            except Exception as e:
                logger.warning(
                    "[编排器] 检查 pending_delegations 失败 (session=%s): %s: %s",
                    str(session_id or "")[:8],
                    type(e).__name__,
                    e,
                )
            return False

        completed = False
        MAX_WALL_TIME = 86400
        PENDING_PLACEHOLDER_GRACE = 120.0
        pending_placeholder_since: Optional[float] = None

        try:
            await bus.subscribe(orch_channel, _on_orchestrator_msg)
            stale = await bus.receive(orch_channel)
            while stale:
                for stale_msg in stale:
                    content = stale_msg.content if hasattr(stale_msg, "content") else {}
                    if (
                        isinstance(content, dict)
                        and content.get("action") == "thinking_complete"
                        and content.get("tier") == "large"
                        and content.get("session_id") == session_id
                    ):
                        done_event.set()
                        break
                if done_event.is_set():
                    break
                stale = await bus.receive(orch_channel)

            while not completed and (time.time() - t_wait_start) < MAX_WALL_TIME:
                try:
                    await asyncio.wait_for(done_event.wait(), timeout=POLL_INTERVAL)
                    completed = True
                    break
                except asyncio.TimeoutError:
                    pass  # 正常 15s 轮询心跳，继续检查黑板状态与 pending 委托

                elapsed = time.time() - t_wait_start
                if blackboard and blackboard.final_response:
                    if _has_pending_delegations():
                        if pending_placeholder_since is None:
                            pending_placeholder_since = time.time()
                        _grace_elapsed = time.time() - pending_placeholder_since
                        if _grace_elapsed < PENDING_PLACEHOLDER_GRACE:
                            logger.info(
                                f"[编排器] 黑板有 final_response 但仍有 pending 委托，"
                                f"视为占位信号，继续等待子任务 "
                                f"(+{elapsed:.0f}s, 宽限 {_grace_elapsed:.0f}/{PENDING_PLACEHOLDER_GRACE:.0f}s)"
                            )
                        else:
                            final_response = blackboard.final_response
                            completed = True
                            logger.warning(
                                f"[编排器] 等待 pending 委托超过宽限期 "
                                f"({_grace_elapsed:.0f}s)，采纳黑板 final_response 完成本轮 "
                                f"(+{elapsed:.0f}s)；若非预期请检查委托回传链路"
                            )
                            break
                    else:
                        final_response = blackboard.final_response
                        completed = True
                        logger.info(f"[编排器] 从黑板获取到 final_response (+{elapsed:.0f}s)")
                        break
                elif _has_pending_delegations():
                    pending_placeholder_since = None
                    logger.info(f"[编排器] 大模型等待委托中，延长等待 (+{elapsed:.0f}s)")

            t_wait_elapsed = time.time() - t_wait_start
            timings["WaitLargeModel"] = (t_wait_elapsed, "等待大模型完成" + (" (完成)" if completed else " (超时或中止)"))
            logger.info(f"[等待大模型] {('完成信号已收到' if completed else '等待超时')} (+{t_wait_elapsed:.2f}s)")

            if not final_response and blackboard and blackboard.final_response:
                final_response = blackboard.final_response
        finally:
            try:
                await bus.unsubscribe(orch_channel, _on_orchestrator_msg)
            except Exception as e:
                logger.warning(f"[编排器] 取消订阅失败，回调可能残留到下一轮 session={session_id}: {e}", exc_info=True)

        return final_response, completed, time.time() - t_wait_start

    @staticmethod
    def _log_thinking_timings(session_id: str, timings: dict, t_total: float) -> None:
        logger.info(f"\n【性能统计】会话 {session_id[:12]}:")
        for _key, (elapsed, desc) in sorted(timings.items(), key=lambda x: x[1][0]):
            pct = (elapsed / t_total * 100) if t_total > 0 else 0
            logger.info(f"  • {desc:20s} {elapsed:7.3f}s ({pct:5.1f}%)")
        logger.info(f"  最慢步骤: {max(timings.items(), key=lambda x: x[1][0])[0]}")

    async def _execute_multi_model_thinking(
        self,
        user_input: str,
        session_id: str,
        expert_guidance: dict,
        event_callback,
        skill_id: str = "",
        context: List[Dict] = None,
        model_id: str = "large_primary",
    ) -> Dict:
        """执行多模型思考 — 统一探针驱动流程"""
        start = time.time()
        timings: dict = {"开始": (0, "多模型思考启动")}
        turn_context = None
        blackboard = None

        try:
            turn_context, blackboard = self._init_thinking_session(user_input, session_id, context)
            if turn_context is not None:
                t1 = time.time() - start
                timings["SessionLifecycle"] = (t1, "会话初始化完成")
                logger.debug(
                    f"[编排器] 会话就绪: session={session_id[:12]}, turn={turn_context.turn_id[:8]} (+{t1:.2f}s)"
                )

            runner_manager = await self._start_runner_manager(session_id, blackboard, turn_context, timings, start)
            await self._inject_blackboard_context(session_id, blackboard, context, expert_guidance, model_id)

            from modules.thinking.communication.message_bus import Message, MessageType, get_message_bus
            from modules.thinking.communication.addressing import orch_channel as _orch_channel, runner_manager_channel
            bus = get_message_bus()
            try:
                if runner_manager and blackboard:
                    root_id = str(getattr(turn_context, "turn_id", "") or uuid.uuid4().hex)
                    command = self._build_probe_started_content(user_input, session_id or "", skill_id)
                    command.update(task_id=root_id, origin_task_id=root_id)
                    probe_start_msg = Message(
                        msg_type=MessageType.SYSTEM,
                        sender="orchestrator",
                        recipient=runner_manager_channel(str(session_id)),
                        content=command,
                    )
                    await bus.send(probe_start_msg)
                    logger.info(f"[编排器] 直接激活大模型: session={str(session_id)[:8]}")
                else:
                    logger.warning("[编排器] runner_manager 或 blackboard 不可用，跳过直接激活")
            except Exception as e:
                logger.warning(f"[编排器] 直接激活大模型失败 (非致命): {e}")

            _advance_turn_state(turn_context, TurnState.PLANNING, session_id or "")
            if blackboard:
                blackboard.write_user_input(user_input)
            _advance_turn_state(turn_context, TurnState.EXECUTING, session_id or "")

            orch_channel = _orch_channel(session_id or "")
            final_response, completed, t_wait_elapsed = await self._wait_for_large_model(
                session_id, blackboard, bus, orch_channel, timings
            )

            if not final_response:
                if completed:
                    logger.warning("[编排器] 大模型已发送完成信号但无 final_response")
                    final_response = "[系统通知] 思考已完成，但没有生成可见回复。请补充更具体的需求后重试。"
                else:
                    logger.warning(
                        f"[编排器] 警告：无法获取到任何回复 "
                        f"(completed={completed}, 已等待{t_wait_elapsed:.0f}s)"
                    )
                    final_response = "[系统通知] 思考超时，请重试。"

            t_total = time.time() - start
            timings["总耗时"] = (t_total, "完整流程耗时")
            self._log_thinking_timings(session_id, timings, t_total)
            # 确保本轮结束时黑板快照落库（含 dialog_entries/delegations/expert_findings/observations），
            # 供下一轮跨轮追问通过 read_context / inspect_delegation 回查。
            if blackboard is not None and hasattr(blackboard, "persist"):
                try:
                    blackboard.persist()
                except Exception as _persist_err:
                    logger.warning(
                        "[编排器] 本轮黑板收尾持久化失败 (非致命, session=%s): %s: %s",
                        str(session_id or "")[:8],
                        type(_persist_err).__name__,
                        _persist_err,
                    )

            _advance_turn_state(turn_context, TurnState.INTEGRATING, session_id or "")

            return {
                "response": final_response,
                "thinking_history": [],
                "thinking_turns": 0,
                "probe_signals": [],
                "blackboard": blackboard,
                "turn_context": turn_context,
            }
        except Exception as e:
            logger.error(f"多模型思考失败: {e}")
            _advance_turn_state(turn_context, TurnState.ERROR, session_id or "")
            return {
                "response": f"[思考失败] {e}",
                "thinking_history": [],
                "thinking_turns": 0,
                "probe_signals": [],
                "blackboard": None,
                "turn_context": turn_context,
            }
        finally:
            try:
                from modules.thinking.core.model_runner import remove_runner_manager
                await remove_runner_manager(session_id or "")
            except Exception as e:
                logger.warning(f"[编排器] runner_manager 清理失败，下一轮可能复用旧状态 session={session_id}: {e}", exc_info=True)

# @link:block FnModulesThinkingMultiModelOrchestratorIsUserVisibleResponse_ce66f4 = Structure
    @staticmethod
    def _is_user_visible_response(entry: Dict[str, Any]) -> bool:
        """判断 CognitiveBlackboard 条目是否适合作为最终用户回复。"""
        if not entry:
            return False
        metadata = entry.get("metadata") or {}
        if metadata.get("internal_protocol") or metadata.get("final_visible") is False:
            return False
        content = str(entry.get("content", "")).strip()
        if not content:
            return False
        blocked_markers = (
            "delegate_task",
            "continue_thinking",
            "probe_start",
            "probe_started",
        )
        return not any(marker in content for marker in blocked_markers)

    # ------------------------------------------------------------------
    # 6. 输出审查
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingMultiModelOrchestratorReviewOutput_fbec75 = Structure
    async def _review_output(self, raw_response: str, user_input: str = "", expert_guidance: dict = None, blackboard=None) -> str:
        """输出清洗 + 安全信号检查"""
        # 先做输出清洗
        cleaned = await self._get_output_reviewer().review(raw_response, user_input)

        # 检查 Blackboard 中的安全拦截信号
        try:
            if blackboard and blackboard.has_security_block():
                block = blackboard.get_security_block()
                if block:
                    logger.warning(
                        f"[安全拦截] {block.get('category', '')}: {block.get('description', '')[:100]}"
                    )
                    return (
                        f"[安全审查拦截] {block.get('description', '检测到安全风险')}\n"
                        f"风险级别: {block.get('risk_level', 'high')}\n"
                        f"如需继续，请检查操作是否安全后重试。"
                    )
        except Exception as e:
            logger.warning("检查安全拦截信号失败: %s", e)

        return cleaned

    # ------------------------------------------------------------------
    # 工具方法
    # ------------------------------------------------------------------
