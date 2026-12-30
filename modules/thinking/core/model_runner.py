"""
ModelRunner + ModelRunnerManager — 多模型并发执行引擎

每个模型实例(ModelInstance)被包装为 ModelRunner，拥有独立的：
- ContinuousThinker 思考循环
- CognitiveBlackboard 认知状态和通信通道
- MessageBus 消息订阅
- 工具调用执行能力

ModelRunnerManager 管理所有 runner 的生命周期，监听 probe_start/probe_stop
命令来创建/销毁 runner。

核心设计模式：模型不直接调用模型 → 模型调用工具 → 工具操纵探针 → 探针激活模型
"""
import asyncio
import sqlite3
import math
import os
import time
import uuid
import threading
import json
from pathlib import Path
from typing import Dict, Any, List, Optional
from sqlalchemy.exc import SQLAlchemyError

from infra.tool_output import ARTIFACT_ROOT, tool_result_budget, truncate_text

from utils.logger import setup_logger
from utils.suspension import pausable_wait_for
from infra.tool_manager.tool_registry import ToolRegistry
from modules.thinking.core.control_tools import (
    ThinkingTaskContext,
)

logger = setup_logger("model_runner")


# @link:block FnModulesThinkingCoreModelRunnerEnvFloat_ec4029 = Structure
def _env_float(name: str, default: float) -> float:
    """从环境变量读取超时（秒），无效值回退默认值。"""
    try:
        return float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


# 等待用户作答的上限（秒），可通过 CORTEX_USER_INTERACTION_TIMEOUT 调整。
# 0 或负数表示不限时（保留旧语义）；默认 30 分钟，避免交互事件静默断链时
# Future 永久 pending + Suspension 全局计时冻结。
USER_INTERACTION_TIMEOUT = _env_float("CORTEX_USER_INTERACTION_TIMEOUT", 1800.0)

# 任务增强提示词 — 首次思考时注入，引导模型严格验收后再结束并输出结果
_TASK_ENHANCEMENT_PROMPT = (
    "\n\n【重要提示 - 验收与完成标准】\n"
    "✓ 必须逐条对照用户原始要求/本层任务标准进行检查与验收，未达标严禁结束或提交\n"
    "✓ 若结果不完整、未验证或不符合要求，必须再次呼叫主管/专家返工，或调用检查/验收专家（如 code_reviewer/tester/customer），或使用自身可用工具亲自验收\n"
    "✓ 仍有待处理的关键委托且未验收完成时，不得提前结束草率交差（若客观受阻，须如实说明未完成项与原因）\n"
    "✓ 全部验收通过后，调用 continue_thinking(result_summary=<含实际核验证据的完整结果>, continue=False) 结束任务\n"
    "✓ result_summary 中要包含用户/上级实际需要的全部信息与验收结论，不要跳过\n"
    "\n现在开始执行任务："
)


# @link:block FnModulesThinkingCoreModelRunnerGetToolSecurityGate_98eade = Structure
def get_tool_security_gate():
    """延迟导入工具安全门控（经 infra 门面，避免 thinking → security_system 模块边）"""
    from infra.security_gate import get_tool_security_gate as _get
    return _get()


from modules.thinking.core.runner_control_handlers import RunnerControlHandlersMixin
from modules.thinking.core.runner_tool_executor import RunnerToolExecutorMixin
from modules.thinking.core.runner_wakeup import RunnerWakeupMixin
from modules.thinking.core.runner_context_prompt import RunnerContextPromptMixin


class ModelRunner(
    RunnerToolExecutorMixin,
    RunnerControlHandlersMixin,
    RunnerWakeupMixin,
    RunnerContextPromptMixin,
):
    """独立的模型思考循环

    每个 ModelRunner 包装一个 ModelInstance，在后台运行思考循环：
    1. 检查 MessageBus 是否有指向本模型的消息
    2. 从 CognitiveBlackboard 获取其他模型的上下文
    3. 构建 prompt → 调用 model.generate()
    4. 提取并执行工具调用
    5. 写入 CognitiveBlackboard
    6. 循环直到被停止
    """

    MAX_ROUNDS = 10       # 最多思考轮次
    MAX_IDLE_ROUNDS = 5   # 连续无消息最大空闲轮次
    MAX_WAKEUP_CYCLES_SUPERVISOR = 8   # 主管外层唤醒/返工上限，防止无限验收打回死循环
    MAX_WAKEUP_CYCLES_LARGE = 12       # 总指挥外层唤醒/返工上限
    THINK_INTERVAL = 2.0  # 轮间间隔

    THINK_TIMEOUT = 300.0  # 单次思考轮次的“静默”超时（秒）：AI 无产出超过该时长才判定卡死，有产出自动重新计时；可被 settings.MODEL_THINK_TIMEOUT / 上级委托覆盖
    THINK_MAX_WALL = 0.0   # 单次思考轮次的整体墙钟上限（秒），0=不限制；可被 settings.MODEL_THINK_MAX_WALL 覆盖
    TOOL_CALL_TIMEOUT = 600.0  # 单个工具调用超时（秒），独立计时，不计入 AI 静默时间；可被 settings.TOOL_CALL_TIMEOUT 覆盖

    PROGRESS_INTERVAL = 300.0  # 主管/大模型等待时，每隔N秒自动收集进度并唤醒

# @link:block FnModulesThinkingCoreModelRunnerInit_d1c761 = Structure
    def __init__(
        self,
        model_instance: Any,        # ModelInstance
        blackboard: Any,            # CognitiveBlackboard
        session_id: str = "",
        manager: Any = None,        # ModelRunnerManager
        turn_context: Any = None,   # TurnContext
    ):
        self.instance = model_instance
        self.identity = model_instance.identity
        self.model_id = self.identity.model_id
        self.tier = self.identity.tier

        self.blackboard = blackboard
        self.turn_context = turn_context

        self.session_id = session_id or str(uuid.uuid4())
        self.manager = manager

        # 消息总线收发地址（session 隔离）：同名 model_id 在跨会话时会重复，
        # 用裸 model_id 作队列 key 会让不同会话的同名 runner 串台——子结果被
        # 别的会话的父级抢先消费，本会话永远等不到。统一走 addressing 工具。
        from modules.thinking.communication.addressing import runner_bus_addr
        self._bus_addr = runner_bus_addr(self.model_id, self.session_id)

        # 思考超时可配置：settings.MODEL_THINK_TIMEOUT 或上级委托时覆盖（不再硬编码）
        try:
            from config.settings import settings as _s
            self.THINK_TIMEOUT = float(getattr(_s, "MODEL_THINK_TIMEOUT", self.THINK_TIMEOUT))
            self.THINK_MAX_WALL = float(getattr(_s, "MODEL_THINK_MAX_WALL", self.THINK_MAX_WALL) or 0)
            self.TOOL_CALL_TIMEOUT = float(getattr(_s, "TOOL_CALL_TIMEOUT", self.TOOL_CALL_TIMEOUT))
        except (ImportError, TypeError, ValueError, KeyError, AttributeError) as _swallowed_err:
            logger.warning(f"[__init__] ignored Exception: {_swallowed_err}", exc_info=True)

        # 身份模板键（由 start_runner 设置）
        self.identity_key: str = ""

        # 断点续思考：保存工具循环累积的 messages 快照；超时后从断点继续而非从头重试
        self._resume_context: Optional[Any] = None
        self._resume_requested = False
        self._resume_from_delegation_id: str = ""
        self._last_generation_failed: bool = False
        self._last_generation_error: str = ""
        self._session_images_applied: bool = False
        # 滚动摘要：_load_structured_history 读取到的已持久化摘要文本 + 水位线
        self._loaded_context_summary: str = ""
        self._loaded_context_summary_until_id: str = ""
        self._loaded_context_summary_until_created_at: str = ""

        # 流式内容 → MessageBus 广播的节流/聚合状态。
        # 过去每个换行/100 字符就广播一次，专家多行输出时 1 秒能刷 20+ 条广播日志。
        # 现在按时间窗聚合：窗口内只合并成一条，尾部由一次性定时器补发，不丢内容。
        self._stream_bc_interval = 0.5          # 广播最小间隔（秒）
        self._stream_bc_parts: list = []        # 窗口内累积的增量
        self._stream_bc_turn: int = -1          # 当前轮次（换轮清空缓冲）
        self._stream_bc_last_ts: float = 0.0    # 上次实际广播时间
        self._stream_bc_timer: Any = None       # 尾部补发的一次性定时器
        self.workdir: str = ""

        # 委托链身份：本 runner 对应的委托节点（probe_id）与根任务
        self._delegation_id: str = ""
        self._origin_task_id: str = ""
        # 连续角色实例标识与专属对话框记忆（由 ModelRunnerManager 唤醒时挂载）
        self._instance_id: str = ""
        self._instance_dialog_history: List[Dict[str, Any]] = []

        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._task_description = ""
        self._task_id = ""
        self._last_known_mode = ""  # 记录当前执行模式，用于检测外部变更
        self._return_to_model_id = ""
        self._return_to_session_id = ""
        self._started_at: float = 0.0  # 启动时间戳，用于进度汇报
        # 运行状态机（供前端状态面板）：idle/thinking/tool_loop/waiting_delegation/completed/error
        self._status: str = "idle"
        self._status_detail: str = ""  # 状态附加信息（工具名 / 委托角色 / 错误信息）
        # 委托 5 秒合并窗口：同一 (role, task) 在窗口内重复调用 → 复用首次结果，不重复启动子 runner
        self._delegate_coalesce: Dict[str, tuple] = {}  # key → (timestamp, DelegationResult)
        # 三层循环独立状态（供前端精确判定/显示）
        #  React 工具循环（_generate_with_tools 内 chat→tool→execute 循环）
        self._react_loop: Optional[dict] = None     # {"turn","max","tool"}
        #  continue_think 循环（ContinuousThinker.continuous_think 每轮思考）
        self._think_loop_state: Optional[dict] = None     # {"round","max","wait"}
        self._pending_guidance: List[str] = []
        self._thinker: Optional[Any] = None  # ContinuousThinker, 延迟创建
        self._active_skill: Any = None  # 当前激活的技能（Skill 实例）
        self._active_skill_tool_rules: Any = None  # 技能的工具范围规则
        # AI 自限工具范围：None=未收窄（用户设置为准）；set=本轮只允许的子集（只能减不能加）
        self._narrowed_tools: Optional[set] = None
        self._wakeup_event: Optional[asyncio.Event] = None  # 纯异步事件驱动唤醒
        self._wakeup_loop: Optional[asyncio.AbstractEventLoop] = None

        logger.info(
            f"[ModelRunner] 创建: {self.model_id} (tier={self.tier}) "
            f"session={self.session_id[:8]} turn={turn_context.turn_id[:8] if turn_context else '?'}"
        )

# @link:block FnModulesThinkingCoreModelRunnerActivity_380e45 = Structure
    @property
    def activity(self):
        """共享的活动时钟（按 session 复用）：AI 有产出就重新计时（见 utils.activity）"""
        clock = getattr(self, "_activity_clock", None)
        if clock is None:
            from utils.activity import get_activity_clock
            clock = get_activity_clock(self.session_id)
            self._activity_clock = clock
        return clock

# @link:block FnModulesThinkingCoreModelRunnerContextTokens_8ac40e = Structure
    @property
    def context_tokens(self) -> int:
        """当前 prompt 估算 token 数"""
        if self._thinker:
            return getattr(self._thinker, '_context_tokens', 0)
        return 0

# @link:block FnModulesThinkingCoreModelRunnerContextWindowSize_e41f28 = Structure
    @property
    def context_window_size(self) -> int:
        """上下文窗口大小 — 优先 thinker 运行时值，否则以模型层级的输入上下文长度为标准"""
        if self._thinker:
            ws = getattr(self._thinker, "_context_window_size", 0)
            if isinstance(ws, int) and ws > 0:
                return ws
        identity = getattr(self.instance, "identity", None)
        from modules.thinking.identity import ModelIdentity
        if isinstance(identity, ModelIdentity) and isinstance(getattr(identity, "context_length", 0), int) and identity.context_length > 0:
            return identity.context_length
        from config.settings import settings as _cfg
        return _cfg.get_context_length(self.tier)

# @link:block FnModulesThinkingCoreModelRunnerSupervisor_0347b7 = Structure
    @property
    def supervisor(self) -> str:
        """所属主管的 model_id（由 _return_to_model_id 追踪）"""
        return self._return_to_model_id

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingCoreModelRunnerStart_68ca37 = Structure
    async def start(
        self,
        task_description: str,
        *,
        task_id: str = "",
        return_to_model_id: str = "",
        return_to_session_id: str = "",
        result_contract=None,
    ) -> None:
        """启动思考循环（asyncio Task，非阻塞）"""
        if self._running:
            logger.warning(f"[ModelRunner] {self.model_id} 已在运行中")
            return

        # 清理旧的 ContinuousThinker 实例，为新请求做准备
        if self._thinker is not None:
            logger.info(f"[ModelRunner] {self.model_id} 清理旧的思考器实例")
            await self._thinker.close()
            self._thinker = None

        self._task_description = task_description
        self._task_id = task_id or f"task_{uuid.uuid4().hex[:12]}"
        from modules.thinking.core.result_channel import bind_result_gate
        self._result_gate = bind_result_gate(self, result_contract)
        self._last_generation_failed = False
        self._operation_sequence = 0
        self._operation_namespace = ""
        self._return_to_model_id = return_to_model_id
        self._return_to_session_id = return_to_session_id or self.session_id
        self._running = True
        self._started_at = time.time()
        self._status = "thinking"
        self._status_detail = ""
        if getattr(self, "_instance_id", ""):
            from modules.thinking.context.structured_memory import track_instance_work
            track_instance_work(self, outcome="started")
        self._task = asyncio.create_task(
            self._run_task(),
            name=f"runner_{self.model_id}",
        )
        logger.info(
            f"[ModelRunner] 启动: {self.model_id} task={task_description[:80]}"
        )

# @link:block FnModulesThinkingCoreModelRunnerStop_87d127 = Structure
    async def stop(self) -> None:
        """停止思考循环"""
        if not self._running:
            try:
                self._clear_narrowing()
            except (RuntimeError, ValueError, TypeError, AttributeError) as e:
                logger.warning(f"[ModelRunner] 自限清除失败: {e}")
            return
        self._running = False
        try:
            self._clear_narrowing()
        except (RuntimeError, ValueError, TypeError, AttributeError) as e:
            logger.warning(f"[ModelRunner] 自限清除失败: {e}")
        if self._thinker:
            await self._thinker.close()
        self._signal_wakeup()
        _bc_timer = getattr(self, "_stream_bc_timer", None)
        if _bc_timer is not None:
            try:
                _bc_timer.cancel()
            except (RuntimeError, AttributeError) as _exc:
                logger.debug("[ModelRunner.stop] 取消流式广播定时器失败: %s", _exc)
            self._stream_bc_timer = None
        if hasattr(self, '_task') and self._task and not self._task.done():
            self._task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=5)
            except (asyncio.CancelledError, asyncio.TimeoutError) as e:
                logger.debug(f"[ModelRunner] 停止等待任务取消（预期内）: {type(e).__name__}")
        logger.info(f"[ModelRunner] 停止: {self.model_id}")

    # ------------------------------------------------------------------
    # 外部注入 (供 probe_tools 使用)
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingCoreModelRunnerInjectGuidance_7955f4 = Structure
    def inject_guidance(self, guidance_text: str) -> None:
        """注入引导提示词（persona_inject 工具调用结果）"""
        self._pending_guidance.append(guidance_text)
        logger.debug(
            f"[ModelRunner] {self.model_id} 收到引导注入: {guidance_text[:60]}..."
        )

# @link:block FnModulesThinkingCoreModelRunnerUpdateLoopState_040f34 = Structure
    def _update_loop_state(self, think_round: int = 0, think_max: int = 0, think_wait: float = 0.0) -> None:
        """由 ContinuousThinker 每轮思考后调用：
        - 记录 continue_think 循环状态（当前轮次 / 上限 / 等待秒数）
        - 清除已结束的 React 工具循环状态（本轮 think_once 已完成）
        """
        if think_round > 0:
            self._think_loop_state = {"round": think_round, "max": think_max, "wait": round(think_wait, 1)}
        self._react_loop = None

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingCoreModelRunnerRunTask_b35bca = Structure
    async def _run_task(self) -> None:
        """异步思考循环。崩溃时自动清理 runner 注册。"""
        try:
            await self._think_loop()
        except asyncio.CancelledError:
            logger.info(f"[ModelRunner] {self.model_id} 思考循环被取消")
            self._status = "cancelled"
        except Exception as e:
            logger.error(f"[ModelRunner] {self.model_id} 思考循环崩溃: {e}")
            self._status = "error"
            self._status_detail = str(e)[:300]
            # 前端可见 + 落库：runner 马上会被删除，错误事件持久保留在会话历史
            self._push_runner_error_event(str(e)[:300])
            # 通知父级：否则父级委托一直 pending 到超时，且拿不到失败原因
            await self._notify_failure_to_parent(str(e)[:300])
        finally:
            self._running = False
            self._thinker = None
            try:
                self._clear_narrowing()
            except (RuntimeError, ValueError, TypeError, AttributeError) as _swallowed_err:
                logger.warning(f"[_run_task] ignored Exception: {_swallowed_err}", exc_info=True)
            # 正常结束或崩溃后都要清理：否则后续用户输入会认为 large 仍在运行
            if self.manager and self.model_id:
                with self.manager._lock:
                    if self.model_id in self.manager._runners:
                        del self.manager._runners[self.model_id]
                        self.manager._count_by_tier[self.tier] = max(
                            0, self.manager._count_by_tier.get(self.tier, 0) - 1
                        )
                        logger.info(
                            f"[ModelRunner] {self.model_id} 结束清理完成"
                        )

    def _continue_from_wakeup(self, wakeup: str) -> None:
        """正常领取和进程退出后接管使用同一续跑上下文。"""
        # 保留原始任务描述，避免唤醒提示词把用户原始问题覆盖掉
        if not getattr(self, "_original_task_description", ""):
            self._original_task_description = self._task_description
        # 重置状态，用唤醒消息重启循环
        if self._thinker is None:
            raise RuntimeError("缺少工作流思考器")
        self._thinker.reset_for_continuation()
        # 生成智能唤醒提示词：告知当前进度、已完成的委托和选择
        awakening_prompt = self._build_awakening_prompt(wakeup)
        self._thinker.add_external_prompt(
            "【唤醒指令】已收到下级反馈，请结合【原始任务】与【已收到的反馈】立即做出决策。"
        )
        self._task_description = (
            f"【原始任务】\n{self._original_task_description}\n\n{awakening_prompt}"
        )

    # 注意：此方法被 _think_loop 以 await 调用（line 563），
    # 若改为 sync 函数必须同步修改调用处的 await，否则抛出
    # "object NoneType can't be used in 'await' expression"
    # @link:block RunnerLoop
    async def _think_loop(self) -> None:
        """通用思考循环（含等待唤醒）— large/supervisor 委托后等待结果再重启

        大模型/主管发出委托后退出思考循环，进入等待状态。当收到专家/主管的
        任务结果或用户新输入时，重新启动循环继续处理。专家单次执行后立即退出。
        """
        # 延迟创建思考内核（统一使用 WorkflowThinker 状态机）
        max_rounds_for_tier = getattr(self._thinker, "max_rounds", self.MAX_ROUNDS) if self._thinker is not None else self.MAX_ROUNDS
        if self._thinker is None:
            from modules.thinking.core.workflow_thinker import WorkflowThinker
            logger.info(f"[ModelRunner] {self.model_id} 使用工作流思考内核 (WorkflowThinker)")

            # supervisor/expert tier 限制轮次（快速委托或执行，不要深度思考）
            max_rounds_for_tier = self.MAX_ROUNDS
            if self.tier == "supervisor":
                # 主管：6轮，覆盖 1目标分析 + 2规划委托 + 3等待 + 4检查验收及打回返工/调验收专家
                max_rounds_for_tier = 6
            elif self.tier == "expert":
                # 专家：单一职责，最多1轮，执行后立即返回结果
                max_rounds_for_tier = 1

            # 若测试桩仅替换了 _generate（未替换 _generate_synthesis），则保持 synthesis_fn=None 回退走 think_fn，
            # 避免绕过单测 monkeypatch；正常生产运行一律走无工具只读合成通道 _generate_synthesis。
            _gen_overridden = (
                getattr(self._generate, "__func__", None) is not _ORIG_MODEL_RUNNER_GENERATE
                and getattr(self._generate_synthesis, "__func__", None) is _ORIG_MODEL_RUNNER_SYNTHESIS
            )
            self._thinker = WorkflowThinker(
                think_fn=self._generate,
                max_rounds=max_rounds_for_tier,
                interval=0,
                memory_manager=None,
                session_id=self.session_id,
                model_id=self.model_id,
                tier=self.tier,
                task_context=ThinkingTaskContext(
                    task_id=self._task_id or f"task_{uuid.uuid4().hex[:12]}",
                    loop_goal=self._task_description,
                    origin_model_id=self.model_id,
                    return_to_model_id=self._return_to_model_id,
                    return_to_session_id=self._return_to_session_id or self.session_id,
                    caller_tier=self.tier,
                    metadata={"identity_key": self.identity_key},
                ),
                prompt_builder=self._build_runner_prompt,
                blackboard=self.blackboard,
                runner_ref=self,
                synthesis_fn=None if _gen_overridden else self._generate_synthesis,
            )
            self._thinker._identity_name = str(getattr(getattr(self, "identity", None), "name", "") or "").strip()

        logger.info(
            f"[ModelRunner] {self.model_id} 开始思考循环 "
            f"(max_rounds={max_rounds_for_tier})"
        )

        # 大模型与主管支持多次循环（委托后被唤醒），受 MAX_WAKEUP_CYCLES 硬上限保护防无限返工死循环
        max_wakeups = (
            self.MAX_WAKEUP_CYCLES_SUPERVISOR
            if self.tier == "supervisor"
            else (self.MAX_WAKEUP_CYCLES_LARGE if self.tier == "large" else 1)
        )
        wakeup_cycles = 0
        self._wakeup_cycles = 0
        self._wakeup_budget_exhausted = False
        was_cancelled = False
        owned_checkpoint = None
        can_release = False
        cp_manager = None
        try:
            if not self._running:
                return
            # 事件驱动唤醒：纯 asyncio.Event + 绑定当前循环（跨线程安全 call_soon_threadsafe），零线程池占用
            self._wakeup_loop = asyncio.get_running_loop()
            self._wakeup_event = asyncio.Event()
            try:
                from modules.thinking.communication.interface import get_message_bus_port
                _bus = get_message_bus_port()
                await _bus.subscribe(self._get_bus_addr(), self._on_wakeup_message)
            except asyncio.CancelledError:
                was_cancelled = True
                raise
            except Exception as e:
                logger.warning(f"[ModelRunner] {self.model_id} MessageBus 订阅失败，回退轮询: {e}")

            # 同一个根任务重投时，从挂起点继续等待。新任务不得消费旧任务的结果。
            recovering = None
            task_id = getattr(self, "_task_id", "")
            did = getattr(self, "_delegation_id", "")
            self._checkpoint_scope = f"runner:{task_id}:{did}" if task_id else ""
            if self.tier != "expert" and task_id:
                from modules.thinking.core.workflow_checkpoint import CheckpointStatus, get_checkpoint_manager
                cp_manager = get_checkpoint_manager()
                base = f"{self.session_id}_{self.model_id}"
                saved = cp_manager.get_checkpoint(f"{base}::{self._checkpoint_scope}", strict=True)
                if saved is None:
                    legacy = cp_manager.get_checkpoint(base, strict=True)
                    if legacy and legacy.state.get("task_id") == task_id and legacy.state.get("delegation_id", did) == did:
                        self._checkpoint_scope = ""
                        saved = legacy
                if saved and saved.state.get("task_id") == task_id and saved.state.get("pending_delegations"):
                    self._thinker._pending_delegations = saved.state["pending_delegations"]
                    self._thinker.history_thoughts = list(saved.state.get("history_thoughts") or [])
                    self._origin_task_id = saved.state.get("root_task_id") or task_id
                    self._operation_sequence = int(saved.state.get("operation_sequence", 0))
                    self._operation_namespace = saved.state.get("operation_namespace") or ""
                    self._task_description = saved.state.get("task_description") or self._task_description
                    wakeup_cycles = int(saved.state.get("wakeup_cycles") or 0)
                    if saved.status == CheckpointStatus.SUSPENDED:
                        from modules.thinking.core.workflow_orchestration import recover_delegation_pipeline
                        for key, step in self._thinker._pending_delegations.items():
                            if key.startswith("pipeline_") and step.get("status") == "pending":
                                recover_delegation_pipeline(self.session_id, self.model_id, key,
                                                            self._origin_task_id, cp_manager)
                        recovering = saved
                        self._signal_wakeup()
                    elif saved.status == CheckpointStatus.ACTIVE:
                        owned_checkpoint = cp_manager.reclaim_runner(saved.checkpoint_id, saved.revision)
                        if owned_checkpoint is None:
                            was_cancelled = True
                            return
                        can_release = True
                        wakeup_cycles += 1
                        self._wakeup_cycles = wakeup_cycles
                        self._continue_from_wakeup(str(owned_checkpoint.state["last_delegation_result"]))
            while self._running:
                try:
                    # 增强任务描述（总指挥/主管首轮及唤醒续跑均保留验收与完成标准）
                    if self.tier in ("large", "supervisor"):
                        task_desc = self._task_description + _TASK_ENHANCEMENT_PROMPT
                        self._task_enhanced = True
                    else:
                        task_desc = self._task_description

                    # @link:block RunnerLoop_Think = Think
                    if recovering is not None:
                        results: list[Any] = []
                    elif wakeup_cycles == 0:
                        results = await self._thinker.continuous_think(task_desc)
                    else:
                        results = await self._thinker.continuous_think(task_desc, clear_pending=False)
                    logger.info(
                        f"[ModelRunner] {self.model_id} 思考循环结束 "
                        f"(共 {len(results)} 轮)"
                    )
                # @link:block RunnerLoop_Write = Write
                except asyncio.CancelledError:
                    was_cancelled = True
                    if self._thinker:
                        self._thinker._running = False
                    logger.info(f"[ModelRunner] {self.model_id} 思考循环被取消")
                    # 续跑中的协程意外中断时，不能将部分结果当成任务终态。
                    if not (owned_checkpoint and self._running and task_id):
                        await self._save_partial_result()
                    return
                except Exception as e:
                    logger.error(f"[ModelRunner] {self.model_id} 思考循环异常: {e}")
                    import traceback
                    logger.error(traceback.format_exc())
                    # 通知父级失败，防止此处 break 吞掉异常导致父级一直 pending 到超时
                    await self._notify_failure_to_parent(str(e)[:300])
                    break

                # 已挂起任务不重复提交上一次生成的结果。
                if recovering is None:
                    await self._write_final_result()

                # @link:block RunnerLoop_Guard = Guard
                # 专家：单次执行后立即退出
                if self.tier == "expert":
                    break

                # 主管和大模型：仅当仍有 status == "pending" 的委托时才等待唤醒（避免已完成残留挂死 300s）
                has_pending = self._count_pending_delegations() > 0
                if not has_pending:
                    break

                if wakeup_cycles >= max_wakeups:
                    logger.warning(
                        f"[ModelRunner] {self.model_id} 达到最大唤醒/返工上限 ({max_wakeups})，强制收口避免无限循环"
                    )
                    self._wakeup_budget_exhausted = True
                    await self._notify_timeout_to_parent()
                    break

                # 工作流检查点挂起落盘（防止进程重启后委托上下文丢失）
                from modules.thinking.core.workflow_checkpoint import get_checkpoint_manager
                cp_manager = cp_manager or get_checkpoint_manager()
                pending_map = getattr(self._thinker, "_pending_delegations", None) or {}
                waiting_id = next((
                    k for k, v in pending_map.items() if isinstance(v, dict) and v.get("status") == "pending"
                ), "") or f"deleg_{self.session_id}"
                if recovering is not None:
                    waiting_id = recovering.waiting_delegation_id or waiting_id
                    owned_checkpoint, recovering = recovering, None
                else:
                    try:
                        owned_checkpoint = cp_manager.suspend(
                            session_id=self.session_id, model_id=self.model_id, node_id="control",
                            state={
                                "task_id": task_id, "delegation_id": did, "root_task_id": getattr(self, "_origin_task_id", "") or task_id,
                                "task_description": self._task_description, "wakeup_cycles": wakeup_cycles,
                                "operation_sequence": getattr(self, "_operation_sequence", 0),
                                "operation_namespace": getattr(self, "_operation_namespace", ""),
                                "pending_delegations": pending_map,
                                "history_thoughts": list(getattr(self._thinker, "history_thoughts", []) or []),
                            },
                            waiting_delegation_id=waiting_id, scope=self._checkpoint_scope,
                            expected_revision=owned_checkpoint.revision if owned_checkpoint else 0,
                        )
                        can_release = True
                    except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
                        logger.error("[ModelRunner] 无法取得检查点，停止本次执行: %s", exc)
                        owned_checkpoint = None
                        was_cancelled = True
                        break

                # 等待超时由工具（continue_thinking wait_seconds）自行设置，拒绝 bool/NaN/inf/越界值
                wait_timeout = 300.0
                try:
                    import math as _math
                    if self._thinker is not None and self._thinker._last_control_decision is not None:
                        _ws = getattr(self._thinker._last_control_decision, "wait_seconds", None)
                        if _ws is not None and not isinstance(_ws, bool):
                            _fw = float(_ws)
                            if _math.isfinite(_fw) and _fw > 0:
                                wait_timeout = max(1.0, min(600.0, _fw))
                except (TypeError, ValueError, OverflowError) as _swallowed_err:
                    logger.warning(f"[_think_loop] 忽略非法 wait_seconds: {_swallowed_err}")
                progress_interval = self.PROGRESS_INTERVAL
                self._wait_checkpoint = owned_checkpoint
                self._final_delivery = None
                try:
                    wakeup = await self._wait_for_wakeup_event(
                        timeout=wait_timeout, progress_interval=progress_interval,
                    )
                finally:
                    owned_checkpoint = self._wait_checkpoint
                    self._wait_checkpoint = None
                if owned_checkpoint is None:
                    was_cancelled = True
                    break
                waiting_id = owned_checkpoint.waiting_delegation_id or waiting_id
                if not self._running:
                    break
                if wakeup is None:
                    # 超时也须赢得同一版本的领取，否则会与已完成的执行者重复回传。
                    timeout_msg = "等待委托结果超时"
                    _ph, _sig = cp_manager.sign_resume(owned_checkpoint.checkpoint_id, waiting_id, timeout_msg)
                    owned_checkpoint = cp_manager.resume(
                        waiting_id, timeout_msg, checkpoint_id=owned_checkpoint.checkpoint_id,
                        expected_revision=owned_checkpoint.revision,
                        signature=_sig, secret=cp_manager.resume_secret, expected_payload_hash=_ph,
                    )
                    if owned_checkpoint is None:
                        was_cancelled = True
                        break
                    can_release = True
                    _pending = getattr(self._thinker, "_pending_delegations", None) or {}
                    _failed_n = 0
                    for _k, _v in _pending.items():
                        if isinstance(_v, dict) and _v.get("status") == "pending":
                            _v["status"] = "failed"
                            _v["error"] = "等待委托结果超时"
                            _v["reply_time"] = time.time()
                            _failed_n += 1
                    if _failed_n:
                        logger.warning(
                            f"[ModelRunner] {self.model_id} 等待超时，"
                            f"已将 {_failed_n} 条 pending 委托标记为 failed"
                        )
                    await self._notify_timeout_to_parent()
                    break

                # 只有领取成功者可以继续生成、发送回执或清理检查点。
                try:
                    _w_str = str(wakeup)
                    _ph, _sig = cp_manager.sign_resume(owned_checkpoint.checkpoint_id, waiting_id, _w_str)
                    owned_checkpoint = cp_manager.resume(
                        waiting_id, _w_str, checkpoint_id=owned_checkpoint.checkpoint_id,
                        expected_revision=owned_checkpoint.revision,
                        pending_delegations=getattr(self._thinker, "_pending_delegations", {}) or {},
                        signature=_sig, secret=cp_manager.resume_secret, expected_payload_hash=_ph,
                    )
                except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
                    logger.error("[ModelRunner] 检查点领取失败，保留挂起版本: %s", exc)
                    owned_checkpoint = None
                if owned_checkpoint is None:
                    was_cancelled = True
                    break

                can_release = True
                if self._final_delivery is not None:
                    from modules.thinking.communication.interface import get_message_bus_port
                    await get_message_bus_port().ack(self._final_delivery)
                    self._final_delivery = None
                wakeup_cycles += 1
                self._wakeup_cycles = wakeup_cycles
                self._continue_from_wakeup(str(wakeup))
        except asyncio.CancelledError:
            was_cancelled = True
            raise
        finally:
            # 无论正常退出、异常还是 CancelledError，都唤醒等待协程并释放 MessageBus 订阅
            # stop() 会预先置 _running=False。执行协程失去租约时只交还领取权，不删除任务。
            interrupted = was_cancelled and self._running and bool(getattr(self, "_task_id", ""))
            self._running = False
            self._signal_wakeup()
            try:
                from modules.thinking.communication.interface import get_message_bus_port
                _bus = get_message_bus_port()
                await asyncio.shield(_bus.unsubscribe(self._get_bus_addr(), self._on_wakeup_message))
            except (Exception, asyncio.CancelledError) as e:
                logger.debug(f"[ModelRunner] {self.model_id} MessageBus 取消订阅失败 (非致命): {e}")
            self._wakeup_event = None
            self._wakeup_loop = None

            if cp_manager is not None and owned_checkpoint is not None and can_release:
                if interrupted:
                    cp_manager.relinquish_runner(owned_checkpoint.checkpoint_id, owned_checkpoint.revision)
                else:
                    cp_manager.delete_checkpoint(owned_checkpoint.checkpoint_id,
                                                 expected_revision=owned_checkpoint.revision)

            # @link:block RunnerLoop_Emit = Emit
            if not was_cancelled:
                # 通知 orchestrator 思考已完成
                await self._notify_thinking_complete()

# @link:block FnModulesThinkingCoreModelRunnerEmitStreamingContent_b27187 = Structure
    def _emit_streaming_content(self, delta: str, turn: int):
        """将流式生成的增量内容推送到 TUI（通过 MessageBus）。

        节流/聚合：窗口内（默认 0.5s）的增量先累积，达到间隔才合并成一条广播；
        尾部不足一个窗口的内容由一次性定时器在静默后补发，保证不丢字。
        这样专家多行输出从"每换行一条"降到"每 0.5s 一条"，消除广播日志刷屏。
        """
        if not delta:
            return
        # 兼容 __new__ 构造的测试桩（未走 __init__）：惰性初始化节流状态
        if not hasattr(self, "_stream_bc_turn"):
            self._stream_bc_interval = 0.5
            self._stream_bc_parts = []
            self._stream_bc_turn = -1
            self._stream_bc_last_ts = 0.0
            self._stream_bc_timer = None
        now = time.time()
        # 换轮：先把上一轮残留补发掉，再重置缓冲
        if turn != self._stream_bc_turn:
            self._flush_streaming_broadcast()
            self._stream_bc_turn = turn
        self._stream_bc_parts.append(delta)
        elapsed = now - self._stream_bc_last_ts
        if elapsed >= self._stream_bc_interval:
            # 达到间隔：立即合并广播一次
            self._flush_streaming_broadcast()
        else:
            # 未到间隔：安排一次性定时器，在窗口末尾补发（多次调用只保留一个定时器）
            if self._stream_bc_timer is None:
                delay = max(0.01, self._stream_bc_interval - elapsed)
                try:
                    loop = asyncio.get_running_loop()
                    self._stream_bc_timer = loop.call_later(delay, self._flush_streaming_broadcast)
                except RuntimeError:
                    # 不在事件循环线程（如同步测试桩）：直接补发，避免内容滞留
                    self._flush_streaming_broadcast()

# @link:block FnModulesThinkingCoreModelRunnerFlushStreamingBroadcast_157b95 = Structure
    def _flush_streaming_broadcast(self):
        """把窗口内累积的流式增量合并成一条 MessageBus 广播并清空缓冲。"""
        if not hasattr(self, "_stream_bc_turn"):
            return
        if self._stream_bc_timer is not None:
            try:
                self._stream_bc_timer.cancel()
            except (RuntimeError, AttributeError) as _exc:
                logger.debug("[_flush_streaming_broadcast] 取消流式广播定时器失败: %s", _exc)
            self._stream_bc_timer = None
        if not self._stream_bc_parts:
            return
        aggregated = "".join(self._stream_bc_parts)
        self._stream_bc_parts = []
        self._stream_bc_last_ts = time.time()
        try:
            from modules.thinking.communication.message_bus import (
                Message, MessageType, get_message_bus,
            )
            msg = Message(
                msg_type=MessageType.BROADCAST,
                sender=self.model_id,
                recipient="broadcast",
                content={
                    "content": aggregated,
                    "entry_type": "streaming_delta",
                    "model_id": self.model_id,
                    "tier": self.tier,
                    "round": self._stream_bc_turn,
                },
                metadata={
                    "dialog_id": f"stream_{self.model_id}_{self._stream_bc_turn}",
                    "tier": self.tier,
                    "streaming": True,
                    "session_id": self.session_id,
                },
            )
            bus = get_message_bus()
            if bus:
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(bus.broadcast(msg))
                except RuntimeError as _swallowed_err:
                    logger.warning(f"[_flush_streaming_broadcast] ignored RuntimeError: {_swallowed_err}", exc_info=True)
        except Exception as e:
            logger.warning(f"[ModelRunner] 流式推送失败: {e}")

# @link:block FnModulesThinkingCoreModelRunnerPushStreamChunk_f43411 = Structure
    def _push_stream_chunk(self, delta: str, turn: int) -> None:
        """流式正文增量 → 前端边收边渲染（Phase 3）。

        只是“预览”：不落库（`chunk` 不在 DURABLE_TYPES 里），刷新后以最终
        `message` 事件为准。只推大模型的本会话连接，主管/专家的正文仍走
        每轮结束的 thinking 事件，避免同一段话推两遍。
        """
        if self.tier != "large" or not delta:
            return
        try:
            from modules.thinking.api_stream import connection_manager, _build_event
            envelope = _build_event(
                session_id=self.session_id,
                msg_type="chunk",
                event="chunk_delta",
                content=delta,
                role="large",
                data={
                    "turn": turn,
                    "tier": self.tier,
                    "model_id": self.model_id,
                    "identity_name": self._tool_identity_name(),
                },
            )
            connection_manager.send_json_from_thread(self.session_id, envelope)
        except Exception as _swallowed_err:
            logger.warning(f"[_push_stream_chunk] ignored Exception: {_swallowed_err}", exc_info=True)

# @link:block FnModulesThinkingCoreModelRunnerSavePartialResult_6693e7 = Structure
    async def _save_partial_result(self):
        """取消时保存已有的部分思考输出"""
        from modules.thinking.core.result_channel import active_gate
        if (gate := active_gate(self)) is not None:
            gate.record("interrupted")
            return
        try:
            if not self._thinker:
                return
            history = getattr(self._thinker, 'history_thoughts', [])
            streaming = getattr(self, '_current_streaming_content', '')

            # 拼接所有已完成轮次的输出
            parts = []
            for i, t in enumerate(history):
                if t:
                    parts.append(f"[轮次 {i+1}] {t}")
            # 加上当前正在流式生成但未完成的内容
            if streaming and streaming.strip():
                parts.append(f"[轮次 {len(history)+1} — 未完成]\n{streaming}")

            if not parts:
                return

            partial_text = "\n\n".join(parts)
            completed = len(history)
            total_len = len(partial_text)
            prefix = f"[思考被中断 — 已完成 {completed} 轮"
            if streaming and streaming.strip():
                prefix += f"，第 {completed+1} 轮未完成"
            prefix += "]\n\n"
            final_text = prefix + partial_text

            # 写入黑板（例外：取消/中断路径）；仅总指挥取消才写 final_response，防止专家/主管中断直接终结整场会话
            if self.blackboard:
                if self.tier == "large":
                    self.blackboard.set_final_response(final_text)
                self.blackboard.add_observation(
                    "system", f"思考被用户中断，已保存部分输出 ({completed} 轮, {total_len} 字符)"
                )

            # 通知 orchestrator
            await self._notify_thinking_complete()

            # 清理
            self._current_streaming_content = ""

            logger.info(
                f"[ModelRunner] {self.model_id} 已保存部分输出 "
                f"({completed} 轮, {total_len} 字符)"
            )
        except Exception as e:
            logger.warning(f"[ModelRunner] 保存部分输出失败: {e}")

# @link:block FnModulesThinkingCoreModelRunnerWriteFinalResult_fca326 = Structure
    async def _write_final_result(self) -> None:
        """
        写入最终结果到 CognitiveBlackboard——最终回复的唯一输出点。

        规范: 所有正常终止路径（continue_thinking、直接文本、强制结束）
        必须通过 record_control_decision 设置 result_summary，由本方法统一写入。
        禁止在其他路径中直接调用 set_final_response。

        例外（保持现状）:
          - _save_partial_result: 取消/中断路径，不走正常输出流
        """
        final_thought = ""
        try:
            snapshot = None
            control_decision: Any = None

            if self._thinker:
                try:
                    snapshot = self._thinker.get_process_snapshot()
                    final_thought = getattr(snapshot, "final_result", "") or ""
                    control_decision = getattr(snapshot, "control_decision", None)
                except Exception as e:
                    logger.warning(f"[ModelRunner] 获取最终快照失败: {e}")
                    final_thought = ""

            from modules.thinking.core.result_channel import active_gate, finalize_result
            if active_gate(self) is not None:
                if self._count_pending_delegations():
                    return
                control_decision = finalize_result(self)
                final_thought = control_decision.result_summary

            if not final_thought:
                logger.warning(
                    f"[ModelRunner] {self.model_id} 未生成 final_result，"
                    "尝试从历史思考中提取"
                )
                # 后备方案：从思考历史中提取最后一条有效内容
                if self._thinker and hasattr(self._thinker, 'history_thoughts'):
                    history = self._thinker.history_thoughts
                    if history:
                        final_thought = str(history[-1] or "").strip()
                        logger.info(
                            f"[ModelRunner] 从思考历史恢复: {len(final_thought)} 字符"
                        )

            if not final_thought:
                logger.warning(
                    f"[ModelRunner] {self.model_id} 依然无可用结果，"
                    "跳过写入"
                )
                return

            if not (self.model_id and final_thought):
                return

            # 判断是否为最终结果（有 result_summary）以及是否为模型调用失败/超时终态
            has_final_result = bool(
                control_decision and getattr(control_decision, "result_summary", None)
            )
            _ft_stripped = final_thought.strip()
            is_failed_output = bool(
                (getattr(self, "_last_generation_failed", False) is True)
                or (control_decision is not None and getattr(control_decision, "failed", False) is True)
                or _ft_stripped.startswith((
                    "[模型调用失败:",
                    "[系统] 模型 API 服务暂时繁忙",
                    "[思考超时]",
                    "[思考异常]",
                    "[任务未执行]",
                ))
            )

            # 使用新架构：写入 CognitiveBlackboard
            if self.blackboard:
                if self.tier == "large":
                    if has_final_result:
                        # 大模型：使用 result_summary（精炼结果）
                        response = control_decision.result_summary
                        self.blackboard.set_final_response(response)
                        logger.info(
                            f"[ModelRunner] {self.model_id} 写入最终回复到黑板 "
                            f"({len(control_decision.result_summary)} 字符)"
                        )
                    else:
                        # 无 result_summary（如委托后挂起等待下级 / 熔断 / 超轮次终止）时
                        # **不写 final_response**。任何回退写入（哪怕是"最终思考"占位）
                        # 都会被编排器当成完成信号 → finally 里 shutdown 整个 manager，
                        # 把还在工作的下级 runner 腰斩，用户就看到"没反应"。
                        # 真实回复应由子任务结果回来后唤醒的下一轮，用 result_summary 正常产出。
                        logger.info(
                            f"[ModelRunner] {self.model_id} 无 result_summary，跳过 final_response 写入"
                            "（等待委托结果或下一轮正式总结）"
                        )
                elif self.tier == "supervisor":
                    if is_failed_output:
                        _did = getattr(self, "_delegation_id", "")
                        if _did and hasattr(self.blackboard, "update_delegation_status"):
                            self.blackboard.update_delegation_status(
                                _did, "failed",
                                metadata={"response": final_thought, "has_resume_checkpoint": bool(self._resume_context)},
                                error=final_thought[:500],
                            )
                            if hasattr(self.blackboard, "update_delegation_progress"):
                                self.blackboard.update_delegation_progress(
                                    _did, progress=f"执行失败（已保留断点）: {final_thought[:120]}", status="failed",
                                )
                            if hasattr(self.blackboard, "persist"):
                                self.blackboard.persist()
                        self.blackboard.write_response(
                            model_id=self.model_id, tier=self.tier,
                            content=final_thought,
                            metadata={"role": self.identity.name, "identity_name": self.identity.name, "failed": True},
                        )
                    elif has_final_result:
                        finding_id = self.blackboard.write_expert_finding(
                            source_tier=self.tier,
                            role=self.identity.name,
                            content=final_thought,
                            status="completed",
                        )
                        logger.info(
                            f"[ModelRunner] {self.model_id} 写入专家发现: {finding_id}"
                        )
                        # 广播 entry_type='response' → 前端生成主管气泡（原来只有 finding，前端看不到）
                        self.blackboard.write_response(
                            model_id=self.model_id, tier=self.tier,
                            content=final_thought,
                            metadata={"role": self.identity.name, "identity_name": self.identity.name},
                        )
                else:
                    # Expert：失败时不污染正常 observations，只标记委托 failed 并保留断点供 resume_delegation 续跑
                    if is_failed_output:
                        _did = getattr(self, "_delegation_id", "")
                        if _did and hasattr(self.blackboard, "update_delegation_status"):
                            self.blackboard.update_delegation_status(
                                _did, "failed",
                                metadata={"response": final_thought, "has_resume_checkpoint": bool(self._resume_context)},
                                error=final_thought[:500],
                            )
                            if hasattr(self.blackboard, "update_delegation_progress"):
                                self.blackboard.update_delegation_progress(
                                    _did, progress=f"执行失败（已保留断点，可 resume_delegation 续跑）: {final_thought[:120]}", status="failed",
                                )
                            if hasattr(self.blackboard, "persist"):
                                self.blackboard.persist()
                        logger.warning(
                            f"[ModelRunner] {self.model_id} 执行失败，已保留断点不写入正常 observations (did={_did})"
                        )
                        self.blackboard.write_response(
                            model_id=self.model_id, tier=self.tier,
                            content=final_thought,
                            metadata={"role": self.identity.name, "identity_name": self.identity.name, "failed": True},
                        )
                    else:
                        _obs_meta: Dict[str, Any] = {"role": self.identity.name}
                        _did = getattr(self, "_delegation_id", "")
                        if _did:
                            _obs_meta["delegation_id"] = _did
                        observation_id = self.blackboard.add_observation(
                            tier=self.tier,
                            content=final_thought,
                            metadata=_obs_meta,
                        )
                        logger.info(
                            f"[ModelRunner] {self.model_id} 写入观察: {observation_id}"
                        )
                        # 广播 entry_type='response' → 前端生成专家气泡
                        self.blackboard.write_response(
                            model_id=self.model_id, tier=self.tier,
                            content=final_thought,
                            metadata={"role": self.identity.name, "identity_name": self.identity.name},
                        )
                # 仅正常完成时清空断点；失败时必须保留断点快照以便上级调用 resume_delegation 续跑
                if has_final_result and not is_failed_output:
                    self._clear_resume_context()

            # 任务级记忆效用反馈：将本轮实际注入的事件与任务成功/失败归因挂钩（按 task_id 幂等去重）
            _injected_ids = list(getattr(getattr(self, "_thinker", None), "_injected_event_ids", None) or [])
            if _injected_ids:
                try:
                    from modules.memory.event_store import EventStore
                    _fb_task_id = str(
                        getattr(self, "_delegation_id", "")
                        or getattr(self, "_task_id", "")
                        or getattr(self, "session_id", "")
                        or ""
                    ).strip()
                    EventStore.get_instance().record_outcome(
                        _injected_ids,
                        helpful=bool(has_final_result and not is_failed_output),
                        task_id=_fb_task_id,
                    )
                except (ImportError, OSError, RuntimeError, AttributeError) as _fb_err:
                    logger.debug(f"[ModelRunner] 记忆效用反馈记录跳过: {_fb_err}")

            # 连续角色实例终态回写：更新状态（idle/failed）、摘要、断点标记，并将回复写入专属对话框
            _inst_id = str(getattr(self, "_instance_id", "") or "").strip()
            if _inst_id:
                try:
                    from modules.database.agent_instance_repo import append_message, update_instance
                    _has_cp = bool(
                        getattr(self, "_resume_context", None)
                        or (
                            self.blackboard is not None
                            and hasattr(self.blackboard, "get_resume_checkpoint")
                            and (getattr(self, "_delegation_id", None) or "")
                            and self.blackboard.get_resume_checkpoint(getattr(self, "_delegation_id", None) or "")
                        )
                    )
                    update_instance(
                        _inst_id,
                        status="failed" if is_failed_output else "idle",
                        last_summary=final_thought[:1000],
                        last_session_id=self.session_id,
                        model_name=str(getattr(self.identity, "model_name", "") or "").strip(),
                        has_resume_checkpoint=_has_cp if is_failed_output else False,
                    )
                    reply = append_message(
                        session_id=self.session_id,
                        instance_id=_inst_id,
                        sender_id=_inst_id,
                        recipient_id=self._return_to_model_id or "orchestrator",
                        sender_role=str(getattr(self.identity, "role", "") or "").strip(),
                        model_name=str(getattr(self.identity, "model_name", "") or "").strip(),
                        task_id=str(getattr(self, "_origin_task_id", "") or getattr(self, "_task_id", "") or "").strip(),
                        direction="out",
                        kind="status" if is_failed_output else "reply",
                        content=final_thought,
                        delegation_id=getattr(self, "_delegation_id", "") or "",
                        metadata={"failed": bool(is_failed_output)},
                    )
                    if (is_failed_output or self._count_pending_delegations() == 0) and isinstance(reply, dict):
                        from modules.thinking.context.structured_memory import track_instance_work
                        track_instance_work(self, outcome="failed" if is_failed_output else "done",
                                            message_id=str(reply.get("id") or ""))
                except Exception as _inst_err:
                    logger.warning(f"[ModelRunner] 连续实例终态回写失败: {_inst_err}")

            # 记忆提取已改为按 owner 消息数阈值触发（见 api_stream.maybe_extract_memory），
            # 由 _append_message 落库时累加计数，不再在子 runner 结束时逐次触发。
        except Exception as e:
            logger.error(f"[ModelRunner] 最终响应写入失败: {e}", exc_info=True)

# @link:block FnModulesThinkingCoreModelRunnerOnWakeupMessage_09b154 = Structure

# @link:block FnModulesThinkingCoreModelRunnerHandleModeChangeRequest_e17537 = Structure
    async def _handle_mode_change_request(self, reason: str, suggested_mode: str) -> str:
        """处理 request_mode_change 工具调用 — 通过审批横幅请用户确认

        复用安全门控的 pending_reviews + resolve_review：前端弹出
        "⚠ 等待审批：request_mode_change" 横幅，点批准/拒绝后生效。
        """
        import uuid
        from infra.security_gate import (
            get_tool_security_gate_cls as _get_gate_cls,
            emit_security_event as _emit_security_event,
        )
        ToolSecurityGate = _get_gate_cls()
        from utils.suspension import Suspension
        request_id = f"review_mode_change_{uuid.uuid4().hex[:8]}"
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        suspended = False
        try:
            ToolSecurityGate._pending_reviews[request_id] = future
            # 关联审批到会话：前端断开时由 ToolSecurityGate.reject_session_reviews 批量拒绝
            ToolSecurityGate._pending_review_sessions[request_id] = self.session_id
            _emit_security_event(
                "等待用户审批", "request_mode_change", self.model_id, True,
                f"请求将执行模式切换为「{suggested_mode}」\n原因: {reason or '(未说明)'}",
                request_id=request_id,
                session_id=self.session_id,
            )
            Suspension.suspend()  # 等待审批期间暂停所有计时
            suspended = True
            # 与工具审批共用同一上限：事件丢失 / 用户不答时自动拒绝并释放挂起，
            # 否则 Future 永久 pending + Suspension 引用计数永不归零 → 全局冻结。
            result = await asyncio.wait_for(
                future, timeout=ToolSecurityGate.REVIEW_TIMEOUT,
            )
            approved = bool(result.get("approved", False))
        except asyncio.TimeoutError:
            approved = False
        finally:
            if suspended:
                Suspension.resume()
            ToolSecurityGate._pending_reviews.pop(request_id, None)
            ToolSecurityGate._pending_review_sessions.pop(request_id, None)

        if approved:
            target_mode = result.get("mode") or suggested_mode
            try:
                from config.settings import settings as _cfg
                object.__setattr__(_cfg, "EXECUTION_MODE", target_mode)
            except Exception as e:
                # 写模式失败却返回"已切换"= 假成功，模型会按新模式继续执行
                logger.warning(f"[_handle_mode_change_request] 写入执行模式失败: {e}", exc_info=True)
                return f"【模式切换失败】用户已同意切换到 {target_mode}，但写入失败，请维持当前模式。错误: {e}"
            return f"【模式切换】用户同意切换到 {target_mode} 模式。请继续执行任务。"
        return "【模式切换】用户拒绝切换模式。请在当前模式下继续。"

# @link:block FnModulesThinkingCoreModelRunnerHandleAskUserIntent_bd89e2 = Structure
    async def _handle_ask_user_intent(self, question: str, options: list, context: str) -> str:
        """处理 ask_user_intent 工具调用"""
        result = await self._wait_for_user_response("user_intent_request", {
            "action": "user_intent_request",
            "question": question,
            "options": options,
            "context": context,
        })
        if result.get("timeout"):
            return f"【用户意图】用户未响应（超时）。问题：{question}"
        if result.get("cancelled"):
            return f"【用户意图】用户未响应（前端连接已断开）。问题：{question}"
        answer = result.get("answer", "")
        return f"【用户意图】用户的回答：{answer}"

# @link:block FnModulesThinkingCoreModelRunnerBuildRunnerPrompt_e5b77e = Structure
    async def _build_runner_prompt(self, round_num: int) -> str:
        """构建每轮 prompt（作为 ContinuousThinker 的外部 prompt builder）。

        提供 Blackboard 切片（目标/计划/委托/专家发现/系统观察/共享记忆）
        和消息总线中的专家消息。

        角色信息、系统规则等由 PromptComposer.build_system() 统一提供。
        """
        from modules.thinking.cognition import ContextSlicer

        # 消费待转发的引导（侧效应：转发给 ContinuousThinker）
        self._consume_guidance()

        self._reading_prompt_messages = True
        try:
            messages = await self._check_messages()
        finally:
            self._reading_prompt_messages = False

        # Blackboard 切片 — 包含目标/计划/委托/专家发现/系统观察/共享记忆
        # 轮次范围：可由 read_context 工具调用指定（默认近 10 轮）
        _rs = int(getattr(self, "_dialog_round_start", 0) or 0)
        _re = int(getattr(self, "_dialog_round_end", 0) or 0)
        slicer = ContextSlicer()
        _active_runners = None
        if self.tier in ("large", "supervisor") and self.manager and hasattr(self.manager, "list_runners"):
            _active_runners = self.manager.list_runners() if hasattr(self.manager, "list_runners") else None
        if self.blackboard:
            if self.tier == "large":
                dialog_context = slicer.slice_for_large(
                    self.blackboard, round_start=_rs, round_end=_re, active_runners=_active_runners,
                )
            elif self.tier == "supervisor":
                dialog_context = slicer.slice_for_supervisor(
                    self.blackboard,
                    delegation_id=getattr(self, "_delegation_id", "") or None,
                    round_start=_rs,
                    round_end=_re,
                    active_runners=_active_runners,
                )
            else:  # expert
                cursor = self.turn_context.round_count if self.turn_context else 0
                dialog_context = slicer.slice_for_expert(self.blackboard, cursor=cursor, round_start=_rs, round_end=_re)
        else:
            dialog_context = ""

        # 消息总线中的专家/主管回复
        expert_context = ""
        if messages:
            parts = []
            for m in messages:
                content = m.get('content', '')
                if isinstance(content, dict) and content.get('action') == 'thinking_result':
                    result_text = content.get('result', '')
                    source = content.get('source_model_id', '') or m.get('sender', '?')
                    parts.append(f"[{source}（专家/主管已完成任务）]: {result_text}")
                else:
                    sender = m.get('sender', '?')
                    parts.append(f"[{sender}]: {str(content)}")
            expert_context = "【发给你的消息】\n" + "\n".join(parts)

        # 连续实例专属对话框记忆（只包含该实例与上级之间的往来消息，与其他同模板实例严格隔离）
        _inst_hist = getattr(self, "_instance_dialog_history", None) or []
        if _inst_hist:
            _h_lines = []
            for _m in _inst_hist[-12:]:
                _dir = "上级→你" if _m.get("direction") == "in" else ("你→上级" if _m.get("direction") == "out" else "系统")
                _h_lines.append(f"[{_dir} {_m.get('kind', 'chat')}] {str(_m.get('content', ''))[:400]}")
            _inst_ctx = (
                "【你的专属对话记忆（与上级往来记录）】\n"
                + "\n".join(_h_lines)
                + "\n【历史记录结束】此前的授权、拒绝或任务结论可能已经过期。"
                "请按结构化记忆中的最新版本判断用户意愿，当前执行权限由工具门控核实。"
            )
            expert_context = f"{_inst_ctx}\n\n{expert_context}".strip() if expert_context else _inst_ctx

        return self._build_prompt(
            dialog_context=dialog_context,
            guidance="",
            expert_context=expert_context,
        )

    # ── 判断 client 是否支持原生工具调用 ──

# @link:block FnModulesThinkingCoreModelRunnerSupportsNativeToolChat_cd8cee = Structure
    @staticmethod
    def _supports_native_tool_chat(client: Any) -> bool:
        return bool(getattr(client, 'supports_native_tools', False))

# @link:block FnModulesThinkingCoreModelRunnerToChatRole_72b1fa = Structure
    @staticmethod
    def _to_chat_role(role: Any) -> str:
        """DB 角色 → OpenAI messages role；large/supervisor/expert 都视为 assistant。"""
        r = str(role or "").strip().lower()
        if r == "user":
            return "user"
        if r == "system":
            return "system"
        if r in ("assistant", "large", "main", "supervisor", "expert"):
            return "assistant"
        return "assistant" if r else "user"

# @link:block FnModulesThinkingCoreModelRunnerStripDialogSection_389fca = Structure
    @staticmethod
    def _strip_dialog_section(text: str) -> str:
        """从 user prompt 中移除【对话记录】段（structured messages 已单独注入）。"""
        import re
        return re.sub(r"\n*【对话记录】\n.*?(?=\n\n【|\Z)", "", text or "", flags=re.S).strip()

# @link:block FnModulesThinkingCoreModelRunnerLoadStructuredHistory_eb30b1 = Structure
    def _load_structured_history(self) -> list:
        """读取当前会话的真实多轮历史，构造 OpenAI messages 结构。

        - DB 为唯一真源，过滤 thought/process/mental；
        - 滚动摘要（ratio/tokens 阈值模式）存在时只读取水位线之后的新消息，
          已浓缩的历史不再重复读入；摘要文本由 _loaded_context_summary 交给上层注入；
        - 超阈值由 _maybe_summarize_context 摘要（失败才 budget_trim 兜底）；
        - 剔除本轮 user（本轮问题由 _build_prompt 的【当前任务】承载）。
        """
        # 每次加载都重置，避免上一次加载的摘要残留到别的会话/模式
        self._summary_history_gap = False
        self._source_message_id = ""
        self._loaded_context_summary = ""
        self._loaded_context_summary_until_id = ""
        self._loaded_context_summary_until_created_at = ""
        if not self.session_id:
            return []
        try:
            from infra.model.base_model import ChatMessage
            from modules.thinking.context.dialog_memory import (
                context_config, load_dialog_from_db,
            )

            cfg = context_config()
            after_created_at = None
            after_id = ""
            # 只有阈值口径（ratio/tokens）才复用滚动摘要；条数口径不走摘要，
            # 否则切到 messages 模式会误跳过被摘要过的消息。
            if cfg.get("mode") in ("ratio", "tokens"):
                try:
                    from modules.database.session_repo import get_session_repo
                    state = get_session_repo().get_context_summary(self.session_id)
                except (SQLAlchemyError, ImportError, OSError) as _e:
                    logger.warning(f"[ModelRunner] 读取滚动摘要失败: {_e}")
                    state = None
                if state and str(state.get("summary") or "").strip():
                    # 没有水位线的历史摘要不可信：退回全量，避免漏读
                    if state.get("summarized_until_created_at") or state.get("summarized_until_id"):
                        self._loaded_context_summary = str(state.get("summary") or "")
                        self._loaded_context_summary_until_id = str(
                            state.get("summarized_until_id") or ""
                        )
                        self._loaded_context_summary_until_created_at = str(
                            state.get("summarized_until_created_at") or ""
                        )
                        after_created_at = state.get("summarized_until_created_at") or None
                        after_id = state.get("summarized_until_id") or ""

            if cfg.get("mode") in ("ratio", "tokens"):
                rows = load_dialog_from_db(
                    self.session_id, limit=0,
                    after_created_at=after_created_at,
                    after_id=after_id,
                )
            else:
                # 条数模式保留设置中的读取上限。
                rows = load_dialog_from_db(self.session_id)
            question = str(getattr(self, "_current_question", "") or "").strip()
            if rows and question and str(rows[-1].get("role", "")).lower() == "user":
                last = str(rows[-1].get("content", "") or "").strip()
                if last == question or last.endswith(question):
                    self._source_message_id = str(rows[-1].get("id") or "")
                    rows = rows[:-1]
            out = []
            for m in rows:
                content = str(m.get("content", "") or "")
                if not content.strip():
                    continue
                msg = ChatMessage(role=self._to_chat_role(m.get("role")), content=content)
                # 发言者身份名 → assistant.name（OpenAI 格式支持），让模型区分多 agent 谁说的。
                # 受配置开关控制，关闭时保持旧的"裸 assistant"行为（兼容不接受 name 的端点）。
                if msg.role == "assistant":
                    from config.settings import settings as _cfg
                    _with_name = bool(getattr(_cfg, "LLM_ASSISTANT_NAME_ENABLED", True))
                    if _with_name:
                        identity = str(m.get("identity_name") or "")
                        if identity:
                            msg.name = identity
                # 内部水位线标记：摘要推进时据此确定“已总结到哪条 DB 消息”
                msg.db_id = str(m.get("id", "") or "")
                msg.db_created_at = str(m.get("created_at", "") or "")
                out.append(msg)
            return out
        except Exception as e:
            logger.warning(f"[ModelRunner] 结构化历史读取失败，回退空历史: {e}")
            return []

    GENERATE_RETRIES = 2         # 模型调用最大重试次数
    GENERATE_RETRY_DELAY = 1.0   # 重试间隔基础值 (指数退避)

    MAX_CHAT_TOOL_TURNS = 300  # 工具循环防死循环兜底轮数（非 token 限制）；超上下文阈值会自动总结后继续

    MAX_NO_TOOL_REJECTIONS = 3  # 主管连续无工具调用时注入"拒绝指令"重试的上限，避免空转

# @link:block FnModulesThinkingCoreModelRunnerPushReasoning_b40a90 = Structure
    def _push_reasoning(self, reasoning: str) -> None:
        """推送模型思考过程（deepseek reasoning_content）到前端 thinking 区，带身份标注"""
        reasoning = (reasoning or "").strip()
        if not reasoning:
            return
        try:
            from modules.thinking.api_stream import connection_manager, _build_event
            identity = ""
            tier = ""
            try:
                identity = getattr(self.identity, "name", "") or getattr(self.identity, "role", "")
                tier = getattr(self.identity, "tier", "") or self.tier
            except (TypeError, ValueError, KeyError, AttributeError) as _swallowed_err:
                logger.warning(f"[_push_reasoning] ignored Exception: {_swallowed_err}", exc_info=True)
            event = _build_event(
                session_id=self.session_id,
                msg_type="thinking",
                event="thinking_step",
                content=f"【思考】{reasoning}",
                role="thinking",
                data={"source": "reasoning", "identity_name": identity, "tier": tier},
            )
            # 只投本会话：WebSocket 与 SSE 都是出口，由 ConnectionManager 自己扇出
            # （遍历 active_connections 会让纯 SSE 会话永远收不到推理帧，见 §100）
            connection_manager.send_json_from_thread(self.session_id, event)
        except Exception as _swallowed_err:
            logger.warning(f"[_push_reasoning] ignored Exception: {_swallowed_err}", exc_info=True)

# @link:block FnModulesThinkingCoreModelRunnerPushReasoningDelta_5f8a22 = Structure
    def _push_reasoning_delta(self, delta: str, turn: int) -> None:
        """流式推送 reasoning_content 片段（DeepSeek 深度思考）。"""
        if not delta:
            return
        try:
            from modules.thinking.api_stream import connection_manager, _build_event
            identity = ""
            tier = ""
            try:
                identity = getattr(self.identity, "name", "") or getattr(self.identity, "role", "")
                tier = getattr(self.identity, "tier", "") or self.tier
            except (TypeError, ValueError, KeyError, AttributeError) as _swallowed_err:
                logger.warning(f"[_push_reasoning_delta] ignored Exception: {_swallowed_err}", exc_info=True)
            event = _build_event(
                session_id=self.session_id,
                msg_type="thinking",
                event="thinking_step",
                content=delta,
                role="thinking",
                data={
                    "source": "reasoning",
                    "streaming": True,
                    "turn": turn,
                    "identity_name": identity,
                    "tier": tier,
                },
            )
            connection_manager.send_json_from_thread(self.session_id, event)
        except Exception as _swallowed_err:
            logger.warning(f"[_push_reasoning_delta] ignored Exception: {_swallowed_err}", exc_info=True)

# @link:block FnModulesThinkingCoreModelRunnerPersistReasoning_2c552e = Structure
    def _persist_reasoning(self, reasoning: str) -> None:
        """把完整 reasoning 落库为 thought（source=reasoning），供会话重开后恢复。"""
        reasoning = (reasoning or "").strip()
        if not reasoning:
            return
        try:
            from modules.database.session_repo import get_session_repo
            repo = get_session_repo()
            if not repo:
                return
            identity = ""
            try:
                identity = getattr(self.identity, "name", "") or getattr(self.identity, "role", "")
            except (TypeError, ValueError, KeyError, AttributeError) as _swallowed_err:
                logger.warning(f"[_persist_reasoning] ignored Exception: {_swallowed_err}", exc_info=True)
            repo.save_message(
                self.session_id,
                "thought",
                reasoning,
                tier=self.tier,
                metadata={"source": "reasoning", "identity_name": identity},
            )
        except Exception as _swallowed_err:
            logger.warning(f"[_persist_reasoning] ignored Exception: {_swallowed_err}", exc_info=True)

    def _persist_interim_message(self, content: str) -> str:
        """把主模型在调用工具前输出的中间正文落库为 interim，供切会话/刷新后恢复。"""
        if self.tier != "large":
            return ""
        text = (content or "").strip()
        if not text:
            return ""
        try:
            from modules.database.session_repo import get_session_repo
            repo = get_session_repo()
            if not repo:
                return ""
            identity = self._tool_identity_name() if hasattr(self, "_tool_identity_name") else ""
            return repo.save_message(
                self.session_id,
                "thought",
                text,
                tier="large",
                metadata={"entry_type": "interim", "identity_name": identity},
            )
        except Exception as _swallowed_err:
            logger.warning(f"[_persist_interim_message] ignored Exception: {_swallowed_err}", exc_info=True)
            return ""

# @link:block FnModulesThinkingCoreModelRunnerRecordUsage_504296 = Structure
    def _record_usage(self, usage: Any) -> None:
        """累计一次响应的 token 用量并推送 `tokenUsage` 投影（Phase 4）。

        计数落在会话级投影里而不是 runner 实例上：主管/专家 runner 任务结束即销毁，
        记在实例上会丢失；投影读改写，跨 tier 汇总到同一份快照。
        """
        if not isinstance(usage, dict) or not usage:
            return
        try:
            from modules.thinking import projections
            projections.record_token_usage(self.session_id, self.tier, usage)
        except Exception as e:
            logger.warning(f"[ModelRunner] 记录 token 用量失败: {e}")

# @link:block FnModulesThinkingCoreModelRunnerPushTodoUpdate_c307e1 = Structure
    def _push_todo_update(self) -> None:
        """todo 变更后推送前端（替代轮询）：前端收到 type='todo' 事件后按需拉取列表"""
        # Phase 4：todo 列表本身就是一份投影快照（含 done/total），前端不必再请求一次
        try:
            from modules.thinking import projections
            projections.emit_projection(
                self.session_id, "todos", projections.build_todos(self.session_id)
            )
        except Exception as e:
            logger.warning(f"[ModelRunner] todo 投影推送失败: {e}")
        try:
            from modules.thinking.api_stream import connection_manager, _build_event
            event = _build_event(
                session_id=self.session_id,
                msg_type="todo",
                event="todo_changed",
                content="todo 已变更",
                role=self.tier,
                data={"session_id": self.session_id},
            )
            # 同上：本会话单点投递，WS/SSE 由 ConnectionManager 扇出
            connection_manager.send_json_from_thread(self.session_id, event)
        except Exception as e:
            logger.warning(f"[ModelRunner] todo 推送失败: {e}")

# @link:block FnModulesThinkingCoreModelRunnerPushToolEvent_f36353 = Structure
    def _push_tool_event(self, event: str, data: Dict[str, Any]) -> None:
        """推送结构化工具事件到前端，并写入会话事件日志（Phase 1）。

        `_record_event` 负责分配 seq、落入 session_events 表（tool 类型是持久
        事件）并进环形缓冲；刷新/重开会话时前端按 seq 回放即可复原轨迹。
        只发给本会话连接，避免多会话并行时串台。
        """
        try:
            from modules.thinking.api_stream import connection_manager, _build_event, _record_event
            envelope = _build_event(
                session_id=self.session_id,
                msg_type="tool",
                event=event,
                content="",
                role=self.tier,
                data=data,
            )
            _record_event(self.session_id, envelope)
            connection_manager.send_json_from_thread(self.session_id, envelope)
        except Exception as e:
            logger.warning(f"[ModelRunner] 工具事件推送失败: {e}")

# @link:block FnModulesThinkingCoreModelRunnerPushRunnerErrorEvent_c02158 = Structure
    def _push_runner_error_event(self, error: str) -> None:
        """runner 失败 → 推 error 事件到前端并持久化（error 在 DURABLE_TYPES 里）。

        这样即使 runner 立即从 _runners 删除，前端 toast 和会话历史里仍能看到
        哪个主管/专家失败了、失败原因是什么。
        """
        try:
            from modules.thinking.api_stream import connection_manager, _build_event, _record_event
            name = getattr(getattr(self, "identity", None), "name", "") or self.model_id
            envelope = _build_event(
                session_id=self.session_id,
                # 用 runner_failed 而非 error：error 会触发前端 finalizeStream 提前结束整轮，
                # 而子 runner 失败时父级可能仍在工作。runner_failed 在 DURABLE_TYPES 里可持久化。
                msg_type="runner_failed",
                event="runner_failed",
                content=f"【{self.tier} {name} 执行失败】{error[:200]}",
                role=self.tier,
                data={
                    "model_id": self.model_id,
                    "tier": self.tier,
                    "name": name,
                    "error": error[:500],
                },
            )
            _record_event(self.session_id, envelope)
            connection_manager.send_json_from_thread(self.session_id, envelope)
        except Exception as e:
            logger.warning(f"[ModelRunner] runner 失败事件推送失败: {e}")

# @link:block FnModulesThinkingCoreModelRunnerToolIdentityName_0ed86c = Structure
    def _tool_identity_name(self) -> str:
        identity = getattr(self, "identity", None)
        return getattr(identity, "name", "") or getattr(identity, "role", "") or ""

# @link:block FnModulesThinkingCoreModelRunnerPushToolCall_56d9c3 = Structure
    def _push_tool_call(self, tc: Any, args: Any) -> None:
        """工具调用开始 → 前端立即出现“运行中”轨迹行。"""
        from modules.thinking.tool_events import build_call_payload
        name = getattr(tc, "name", "") or ""
        call_id = getattr(tc, "id", "") or name
        self._push_tool_event(
            "tool_call",
            build_call_payload(
                call_id, name, args,
                tier=self.tier, model_id=self.model_id,
                identity_name=self._tool_identity_name(),
            ),
        )

# @link:block FnModulesThinkingCoreModelRunnerPushToolResult_976f9f = Structure
    def _push_tool_result(
        self, tc: Any, result: Any, *, status: str = "ok",
        duration_ms: float = 0.0, error: str = "", args: Any = None,
    ) -> None:
        """工具执行结束 → 状态、耗时、结果预览 + 卡片 meta/view。

        `args` 只用于卡片投影（命令原文/路径/查询词），不进入模型上下文。
        """
        from modules.thinking.tool_events import build_result_payload
        name = getattr(tc, "name", "") or ""
        call_id = getattr(tc, "id", "") or name
        self._push_tool_event(
            "tool_result",
            build_result_payload(
                call_id, name, result,
                status=status, duration_ms=duration_ms, error=error,
                tier=self.tier, model_id=self.model_id,
                identity_name=self._tool_identity_name(),
                args=args,
            ),
        )

# @link:block FnModulesThinkingCoreModelRunnerPushSkillEvent_0150cc = Structure
    def _push_skill_event(self, event: str, *, skill_id: str = "", name: str = "", phase: str = "") -> None:
        """推送技能生命周期事件（type='skill'），供前端时间线渲染「加载技能 X」步骤。"""
        try:
            from modules.thinking.api_stream import connection_manager, _build_event, _record_event
            envelope = _build_event(
                session_id=self.session_id,
                msg_type="skill",
                event=event,
                content="",
                role=self.tier,
                data={"skill_id": skill_id or "", "name": name or "", "phase": phase or ""},
            )
            _record_event(self.session_id, envelope)
            connection_manager.send_json_from_thread(self.session_id, envelope)
        except Exception as e:
            logger.warning(f"[ModelRunner] 技能事件推送失败: {e}")

# @link:block FnModulesThinkingCoreModelRunnerSetActiveSkill_8335ac = Structure
    def _set_active_skill(self, skill) -> None:
        """统一设置/清除活跃技能，并在状态变化时发射 skill 事件（前端时间线用）。"""
        prev_id = self._active_skill.id if self._active_skill else None
        self._active_skill = skill
        self._active_skill_tool_rules = getattr(skill, "tool_rules", None) if skill else None
        new_id = skill.id if skill else None
        if new_id == prev_id:
            return
        if new_id:
            self._push_skill_event(
                "skill_loaded", skill_id=new_id,
                name=getattr(skill, "name", "") or "", phase="start",
            )
        else:
            self._push_skill_event("skill_unloaded", skill_id=prev_id or "", name="", phase="done")

# @link:block FnModulesThinkingCoreModelRunnerPushExpertOutput_63a8b3 = Structure
    def _push_expert_output(self, content: str) -> None:
        """推送主管/专家每轮循环输出到过程流（非气泡）。

        entry_type='thinking'：前端识别为"过程流"步骤，而非最终回复气泡；
        最终回复由黑板 write_response 广播（entry_type='response'）驱动气泡。
        """
        content = (content or "").strip()
        if not content:
            return
        # 持久化循环思考（role=thought），供会话恢复后重建过程流
        try:
            from modules.database.session_repo import get_session_repo
            repo = get_session_repo()
            if repo:
                repo.save_message(self.session_id, "thought", content,
                                  tier=self.tier,
                                  metadata={"identity_name": self.identity.name or self.identity.role,
                                            "entry_type": "thinking"})
        except (SQLAlchemyError, ImportError, OSError) as _swallowed_err:
            logger.warning(f"[_push_expert_output] ignored Exception: {_swallowed_err}", exc_info=True)
        try:
            from modules.thinking.api_stream import connection_manager, _build_event
            identity = getattr(self.identity, "name", "") or getattr(self.identity, "role", "")
            tier = self.tier
            event = _build_event(
                session_id=self.session_id,
                msg_type="thinking",
                event="thinking_step",
                content=content,
                role="thinking",
                data={"identity_name": identity, "tier": tier,
                      "entry_type": "thinking", "source": "loop"},
            )
            # 同上：只投本会话，纯 SSE 客户端也能看到主管/专家的循环输出
            connection_manager.send_json_from_thread(self.session_id, event)
        except Exception as _swallowed_err:
            logger.warning(f"[_push_expert_output] ignored Exception: {_swallowed_err}", exc_info=True)

# @link:block FnModulesThinkingCoreModelRunnerGenerate_60c1c7 = Structure
    async def _generate(self, prompt: str) -> str:
        """调用底层模型 client 生成文本（含重试、超时保护，支持原生工具调用）

        当模型 client 支持 chat() 且工具可用时，自动使用原生工具调用
        流程：chat → tool_calls → execute → chat → final text

        超时保护：超过 self.THINK_TIMEOUT 秒（含重试）则抛出 TimeoutError，
        由外层 think_loop 捕获并终止思考循环，防止模型调用永久挂起。
        """
        # 前端可达性检测（仅告警，不再阻断生成）：
        # 委托链路可能等待数分钟，期间前端 WS/SSE 极易超时断开。旧逻辑在前端断开时
        # 直接 return，导致唤醒后的汇总轮被跳过、委托结果永远产不出来（表现为"没反应"）。
        # 后端任务不应因前端连接状态而放弃：继续生成，结果照常回传父级并落库，
        # 前端重连后按 seq 回放即可拿到。
        try:
            from modules.thinking.frontend_channel import confirm_frontend_delivery
            if not await confirm_frontend_delivery(self.session_id):
                logger.warning(
                    f"[ModelRunner] {self.model_id} 前端不可达，但后台继续生成 "
                    f"(session={self.session_id[:8]})"
                )
        except Exception as e:
            logger.warning(f"[ModelRunner] 前端送达握手失败: {e}")

        client = self.instance.client
        _native_tools = self._supports_native_tool_chat(client)
        # 原生 tool chat 使用真正的 messages 历史；非原生 generate 仍靠 system prompt 里的历史文本。
        # 用实例标记而不是改方法签名，兼容测试/外部对 _build_system_prompt_for_mode 的打桩。
        self._include_system_history = not _native_tools
        system_prompt = self._build_system_prompt_for_mode()

        # 环境感知注入（agent 模式：感知系统实时采集 → PerceptionPool → 此处注入模型上下文）
        _perception_content = ""
        try:
            from modules.thinking.context.sources.perception_source import PerceptionSource
            _frag = await PerceptionSource().collect()
            if _frag and _frag.content:
                _perception_content = _frag.content
        except Exception as e:
            logger.warning(f"[ModelRunner] 感知上下文收集失败: {e}")

        # 大模型注入时间感知 + 用户身份（专家/主管不需要）
        _time_ctx = self._build_time_context() if self.tier == "large" else ""

        # KV-Cache 前缀稳定化：原生 chat 模式下将易变时间/环境感知移到 user 尾注，
        # 避免破坏 System Prompt 前缀哈希导致多轮 Prompt Caching 失效；legacy generate 保持原行为。
        from config.settings import settings as _cache_settings
        from modules.thinking.context.cache_planner import (
            append_dynamic_tail,
            split_static_and_dynamic_context,
        )
        _prefix_stable = bool(
            _native_tools and getattr(_cache_settings, "PROMPT_CACHE_PREFIX_STABLE", True)
        )
        system_prompt, _dynamic_tail = split_static_and_dynamic_context(
            system_prompt,
            perception_text=_perception_content,
            time_context=_time_ctx,
            prefix_stable=_prefix_stable,
        )
        if _dynamic_tail:
            prompt = append_dynamic_tail(prompt, _dynamic_tail)

        total_prompt_len = len(system_prompt) + len(prompt)
        logger.info(f"[PromptSize] {self.model_id} tier={self.tier} system={len(system_prompt)} user={len(prompt)} total={total_prompt_len} chars")

        # Debug: 打印完整 prompt 前 500 和后 200 字符
        if logger.isEnabledFor(10):  # DEBUG level
            sp = system_prompt[:500] + ("...[截断]" if len(system_prompt) > 500 else "")
            up = prompt[:500] + ("...[截断]" if len(prompt) > 500 else "")
            logger.debug(f"[Prompt] system={sp}")
            logger.debug(f"[Prompt] user={up}")
            if len(system_prompt) > 700:
                logger.debug(f"[Prompt] system尾={system_prompt[-200:]}")

        # ── 用 wait_for 包裹整轮生成，防止永久挂起 ──
# @link:block FnModulesThinkingCoreModelRunnerDoGenerate_b6adeb = Structure
        async def _do_generate():
            # ── 判断是否可以使用原生工具调用 ──
            if self._supports_native_tool_chat(client):
                return await self._generate_with_tools(system_prompt, prompt, client)

            from modules.thinking.core.result_channel import active_gate
            if (gate := active_gate(self)) is not None:
                gate.record("unsupported_client")
                self._last_generation_failed = True
                return "任务需要支持原生工具的模型。"

            # ── 传统 generate() ──
            last_error = None
            for attempt in range(self.GENERATE_RETRIES):
                try:
                    # Debug: log prompt for supervisor to verify tool section is present
                    if self.tier == "supervisor":
                        _preview = f"{system_prompt}\n\n{prompt}"
                        logger.info(
                            f"[ModelRunner] {self.model_id} supervisor prompt preview (first 2000 chars):\n"
                            f"{_preview[:2000]}\n"
                            f"...(total {len(_preview)} chars)"
                        )
                    # 直接把 role 专属 system prompt 作为 system 消息，prompt 作为 user 消息；
                    # 不能再拼进 user 消息（会造成 system 双份注入）。
                    result = await client.generate(
                        prompt,
                        max_tokens=client.max_tokens,
                        system_prompt=system_prompt,
                    )
                    if isinstance(result, str) and result.strip():
                        return result
                    self._last_generation_failed = True
                    self._last_generation_error = "模型未返回可用正文"
                    return "[模型调用失败: 模型未返回可用正文]"
                except Exception as e:
                    last_error = e
                    if attempt < self.GENERATE_RETRIES - 1:
                        delay = self.GENERATE_RETRY_DELAY * (2 ** attempt)
                        logger.warning(
                            f"[ModelRunner] {self.model_id} 模型调用失败 "
                            f"(attempt {attempt+1}/{self.GENERATE_RETRIES}): {e}，"
                            f"{delay:.1f}s 后重试"
                        )
                        await asyncio.sleep(delay)
                    else:
                        logger.error(
                            f"[ModelRunner] {self.model_id} 模型调用失败，已达最大重试: {e}"
                        )

            # 所有重试耗尽 — 构造用户可见的错误消息
            if last_error and "503" in str(last_error):
                return "[系统] 模型 API 服务暂时繁忙（503），请稍后重试。"
            return f"[模型调用失败: {last_error}]"

        try:
            # 一次新的模型调用开始 = 一次活动，避免复用旧时钟时带着上一轮的静默时间
            self.activity.touch("generate_start")
            return await pausable_wait_for(
                _do_generate(),
                timeout=self.THINK_TIMEOUT,
                activity=self.activity,
                max_wall=getattr(self, "THINK_MAX_WALL", 0) or None,
            )
        except asyncio.TimeoutError:
            logger.error(
                f"[ModelRunner] {self.model_id} 模型调用静默超时 "
                f"(>{self.THINK_TIMEOUT}s 无任何产出)，终止思考循环"
            )
            # 超时是严重错误，让 think_once 感知到
            raise asyncio.TimeoutError(
                f"模型调用静默超时 {self.THINK_TIMEOUT}s（期间无任何 AI 产出）"
            )

# @link:block FnModulesThinkingCoreModelRunnerRecordDelegationChain_392a16 = Structure
    async def _generate_synthesis(self, prompt: str) -> str:
        """只读最终整合通道：严禁附带任何工具定义、绝不进入 ReActSubflow、忽略意外 tool_calls。"""
        import inspect as _inspect

        client = getattr(getattr(self, "instance", None), "client", None)
        if client is None:
            return ""

        identity = getattr(self, "identity", None)
        personality = str(getattr(identity, "personality", "") or "").strip()
        time_ctx = self._build_time_context() if getattr(self, "tier", "") == "large" else ""
        sys_parts = [
            p for p in (
                personality,
                time_ctx,
                "【只读最终整合模式】禁止调用任何工具、禁止发起新委托。仅基于提供的已有结论与核验证据整理并输出清晰、完整、真实的最终答复。",
            )
            if p
        ]
        sys_prompt = "\n\n".join(sys_parts)

        raw_mt = getattr(client, "max_tokens", None)
        mt = raw_mt if isinstance(raw_mt, int) and not isinstance(raw_mt, bool) and raw_mt > 0 else None

        def _pick_method():
            # 优先匹配协程函数（兼容 AsyncMock，自动避开未配置的同步 MagicMock 属性）
            for name in ("chat", "chat_stream", "generate"):
                fn = getattr(client, name, None)
                if fn is not None and _inspect.iscoroutinefunction(fn):
                    return name, fn
            for name in ("chat", "chat_stream", "generate"):
                fn = getattr(client, name, None)
                if callable(fn):
                    return name, fn
            return "", None

        def _filter_kwargs(fn, kwargs: Dict[str, Any]) -> Dict[str, Any]:
            try:
                sig = _inspect.signature(fn)
                params = sig.parameters
                if any(p.kind == _inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    return kwargs
                return {k: v for k, v in kwargs.items() if k in params}
            except (TypeError, ValueError):
                return kwargs

        async def _invoke() -> str:
            name, fn = _pick_method()
            if fn is None:
                return ""
            if name in ("chat", "chat_stream"):
                from infra.model.base_model import ChatMessage

                msgs = [
                    ChatMessage(role="system", content=sys_prompt),
                    ChatMessage(role="user", content=prompt),
                ]
                parts: List[str] = []
                kw: Dict[str, Any] = {"messages": msgs, "tools": None}
                if mt is not None:
                    kw["max_tokens"] = mt
                if name == "chat_stream":
                    kw["on_token"] = parts.append
                res = fn(**_filter_kwargs(fn, kw))
                if _inspect.isawaitable(res):
                    res = await res
                msg_obj = getattr(res, "message", None)
                content = getattr(msg_obj, "content", None) if msg_obj is not None else (
                    res if isinstance(res, str) else None
                )
                text = str(content) if content else "".join(parts)
                return text

            # generate(prompt, system_prompt=..., max_tokens=...)
            kw_gen: Dict[str, Any] = {"system_prompt": sys_prompt}
            if mt is not None:
                kw_gen["max_tokens"] = mt
            res = fn(prompt, **_filter_kwargs(fn, kw_gen))
            if _inspect.isawaitable(res):
                res = await res
            return res if isinstance(res, str) else str(res or "")

        timeout_s = max(1.0, float(getattr(self, "THINK_TIMEOUT", 60.0) or 60.0))
        return await asyncio.wait_for(_invoke(), timeout=timeout_s)

    def _record_delegation_chain(
        self, role: str, task: str, probe_id: str, target_tier: str,
        wait_seconds: Optional[int] = None, origin_task_id: str = "",
    ) -> None:
        """把本次委托写入黑板委托链（含调用方/返回者/父委托/根任务），随黑板落库"""
        try:
            bb = getattr(self, "blackboard", None)
            if bb is None or not hasattr(bb, "write_delegation"):
                return
            did = bb.write_delegation(
                role=role,
                task=task,
                delegation_id=probe_id or "",
                caller_model_id=self.model_id,
                caller_tier=self.tier,
                parent_delegation_id=getattr(self, "_delegation_id", ""),
                return_to_model_id=self.model_id,
                return_to_session_id=getattr(self, "_return_to_session_id", self.session_id),
                origin_task_id=origin_task_id or getattr(self, "_origin_task_id", "") or self._task_id,
                probe_id=probe_id or "",
                target_tier=target_tier,
            )
            if wait_seconds:
                bb.update_delegation_progress(did, progress=f"已委托，下级思考超时 {wait_seconds}s")
            if hasattr(bb, "persist"):
                bb.persist()
            logger.info(f"[ModelRunner] 委托链已记录: {did} → {role} (parent={getattr(self, '_delegation_id', '')})")
        except Exception as e:
            logger.warning(f"[ModelRunner] 委托链记录失败: {e}")


# @link:block FnModulesThinkingCoreModelRunnerSaveResumeContext_e6d6f1 = Structure



# 记录未打桩原始方法引用，供检测测试 monkeypatch _generate 时平滑回退
_ORIG_MODEL_RUNNER_GENERATE = ModelRunner._generate
_ORIG_MODEL_RUNNER_SYNTHESIS = ModelRunner._generate_synthesis


# ============================================================================
# ModelRunnerManager（已拆至 runner_manager.py，此处保留向后兼容 re-export）
# ============================================================================
from modules.thinking.core.runner_manager import ModelRunnerManager  # noqa: E402, F401


# ============================================================================
# 全局实例 (按 session_id)
# ============================================================================

_runner_managers: Dict[str, ModelRunnerManager] = {}
_runner_managers_lock = threading.RLock()


# 每个 session 最近一次组装的事件记忆上下文（供 api_stream 发 message 时附带给前端展开栏）
_session_memory_context: Dict[str, str] = {}

# 本轮临时上下文（如用户主动开启的联网搜索结果），只注入当前轮 system prompt
_session_extra_context: Dict[str, str] = {}


# @link:block FnModulesThinkingCoreModelRunnerGetRunnerManager_f70820 = Structure
def get_runner_manager(
    session_id: str,
    blackboard: Any = None,
    turn_context: Any = None,
) -> ModelRunnerManager:
    """获取或创建指定 session 的 ModelRunnerManager（线程安全）"""
    global _runner_managers
    with _runner_managers_lock:
        if session_id not in _runner_managers:
            _runner_managers[session_id] = ModelRunnerManager(
                session_id=session_id,
                blackboard=blackboard,
                turn_context=turn_context,
            )
        else:
            # 复用已存在的 manager（可能上一次 remove 尚未完成）：
            # 必须更新到本轮新黑板/上下文，否则 runner 会读到上一轮的旧黑板
            # （对话历史、expert_findings、observations 全部过期）。
            mgr = _runner_managers[session_id]
            if blackboard is not None and mgr.blackboard is not blackboard:
                mgr.blackboard = blackboard
                for r in list(mgr._runners.values()):
                    r.blackboard = blackboard
            if turn_context is not None:
                mgr.turn_context = turn_context
        return _runner_managers[session_id]


# @link:block FnModulesThinkingCoreModelRunnerRemoveRunnerManager_23fc0f = Structure
async def remove_runner_manager(session_id: str) -> None:
    """移除指定 session 的 ModelRunnerManager（先 shutdown 再移除，避免关停窗口期丢失会话引用）"""
    global _runner_managers
    with _runner_managers_lock:
        mgr = _runner_managers.get(session_id)
        if mgr is None:
            _session_memory_context.pop(session_id, None)
            _session_extra_context.pop(session_id, None)
            try:
                from modules.thinking.core.delegation_budget import drop_session_budget
                drop_session_budget(session_id)
            except (ImportError, KeyError, RuntimeError) as _exc:
                logger.debug("[ModelRunner] 清理委托预算跳过: %s", _exc)
            return
        mgr._draining = True
    try:
        # 会话结束：取消该会话下所有活跃接力流水线
        try:
            from modules.thinking.core.workflow_orchestration import cancel_session_pipelines
            cancel_session_pipelines(session_id, reason="会话移除")
        except Exception as _swallowed_err:
            logger.warning(f"[remove_runner_manager] 清理接力工作流失败 (非致命): {_swallowed_err}", exc_info=True)
        # 会话结束：清理活动时钟（仍有引用的地方继续可用，只是不再被复用）
        try:
            from utils.activity import drop_activity_clock
            drop_activity_clock(session_id)
        except Exception as _swallowed_err:
            logger.warning(f"[remove_runner_manager] 清理活动时钟失败 (非致命): {_swallowed_err}", exc_info=True)
        try:
            await mgr.shutdown()
        except (OSError, RuntimeError, asyncio.CancelledError) as e:
            logger.warning(f"[remove_runner_manager] shutdown 异常: {e}")
        try:
            import inspect as _inspect
            from modules.thinking.communication.interface import get_message_bus_port
            _bus = get_message_bus_port()
            _cleanup = getattr(_bus, "cleanup", None)
            if callable(_cleanup):
                _res = _cleanup()
                if _inspect.isawaitable(_res):
                    await _res
        except Exception as _bus_err:
            logger.debug(f"[remove_runner_manager] MessageBus 清理跳过: {_bus_err}")
        try:
            from modules.thinking.core.workflow_checkpoint import prune_default_checkpoints_throttled
            prune_default_checkpoints_throttled()
        except Exception as _cp_err:
            logger.debug(f"[remove_runner_manager] 检查点过期清理跳过: {_cp_err}")
    finally:
        with _runner_managers_lock:
            if _runner_managers.get(session_id) is mgr:
                _runner_managers.pop(session_id, None)
            # 会话结束：清理事件记忆/临时上下文缓存与全局委托预算，防多会话无界增长
            _session_memory_context.pop(session_id, None)
            _session_extra_context.pop(session_id, None)
            try:
                from modules.thinking.core.delegation_budget import drop_session_budget
                drop_session_budget(session_id)
            except (ImportError, KeyError, RuntimeError) as _exc:
                logger.debug("[ModelRunner] 清理委托预算跳过: %s", _exc)


# @link:block FnModulesThinkingCoreModelRunnerRejectSessionUserResponses_f7c2b3 = Structure
def reject_session_user_responses(session_id: str, reason: str = "前端连接已断开，交互已自动取消") -> int:
    """前端断开时取消该会话所有等待中的用户交互（ask_user_intent 等）。

    与 ToolSecurityGate.reject_session_reviews 配套：
    _wait_for_user_response 的 future 若无人 resolve 会永久挂起，且
    Suspension 全局计时器 suspend 后永不 resume → 系统计时冻结。
    断开即返回取消结果，让思考流程继续。
    """
    if not session_id:
        return 0
    count = 0
    try:
        with _runner_managers_lock:
            mgr = _runner_managers.get(session_id)
            runners = list(getattr(mgr, "_runners", {}).values()) if mgr else []
        for runner in runners:
            pending = getattr(runner, "_pending_user_responses", None)
            if not pending:
                continue
            for rid, fut in list(pending.items()):
                if fut and not fut.done():
                    fut.set_result({"response": reason, "error": reason, "cancelled": True})
                    count += 1
    except Exception as e:
        logger.warning(f"[ModelRunner] 清理会话交互失败，等待中的 Future 可能冻结 session={session_id}: {e}", exc_info=True)
    if count:
        logger.warning(f"[ModelRunner] 会话 {session_id[:8]} 断开，取消 {count} 个待交互")
    return count
