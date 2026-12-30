"""
ModelRunnerManager — 多模型 Runner 生命周期与探针命令管理器

从 model_runner.py 拆出，专职负责：
- 创建 / 停止 / 列出 ModelRunner 及每层并发上限控制
- 监听 MessageBus 上的 probe_started / probe_stopped / terminate_session 命令
- 孤儿 runner 定时清扫与交互式 Future 响应路由
"""
from sqlalchemy.exc import SQLAlchemyError
import asyncio
import sqlite3
import json
import re as _re
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from utils.logger import setup_logger

logger = setup_logger("model_runner")


class _RunnerReservation:
    """启动中占位对象，防止并发 start_runner 突破容量上限或抢占同一 model_id。"""

    __slots__ = ("model_id", "tier")

    def __init__(self, model_id: str, tier: str):
        self.model_id = model_id
        self.tier = tier


class ModelRunnerManager:
    """管理所有 ModelRunner 的生命周期

    职责：
    - 创建/销毁 ModelRunner
    - 监听 MessageBus 上的 probe_start/probe_stop 命令
    - 限制每层 runner 数量
    - 将注入请求（memory/persona）路由到正确的 runner
    """

    MAX_RUNNERS = {
        "large": 1,
        "supervisor": 3,
        "expert": 8,
    }

    # @link:block FnModulesThinkingCoreModelRunnerInit_aa3630 = Structure
    def __init__(self, session_id: str = "", blackboard: Any = None, turn_context: Any = None,
                 *, result_contract_factory=None):
        from modules.thinking.communication.interface import get_message_bus_port

        self.blackboard = blackboard
        self.turn_context = turn_context
        self.result_contract_factory = result_contract_factory
        self.session_id = session_id or str(uuid.uuid4())
        from modules.thinking.communication.addressing import runner_manager_channel

        self._channel = runner_manager_channel(self.session_id)
        self._runners: Dict[str, Any] = {}  # model_id → ModelRunner
        self._count_by_tier: Dict[str, int] = {"large": 0, "supervisor": 0, "expert": 0}
        self._lock = threading.RLock()  # 保护 _runners / _count_by_tier / _probe_map
        self._probe_map: Dict[str, str] = {}  # probe_id → model_id (用于 probe_stop O(1) 查找)
        self._bus = get_message_bus_port()
        self._draining = False
        self._listen_task: Optional[asyncio.Task] = None
        self._running = False
        self._message_event = asyncio.Event()  # 消息到达唤醒
        self._orphan_event = asyncio.Event()  # 孤儿检查唤醒

        logger.debug(
            f"[ModelRunnerManager] 初始化: session={self.session_id[:8]}"
        )

    # ------------------------------------------------------------------
    # Runner 生命周期
    # ------------------------------------------------------------------

    # @link:block FnModulesThinkingCoreModelRunnerStartRunner_ae92ba = Structure
    async def start_runner(
        self,
        identity_key: str,
        task_description: str,
        probe_id: str = "",
        task_id: str = "",
        return_to_model_id: str = "",
        return_to_session_id: str = "",
        skill_id: str = "",
        think_timeout: Optional[float] = None,
        parent_delegation_id: str = "",
        origin_task_id: str = "",
        caller_model_id: str = "",
        caller_tier: str = "",
        workdir: str = "",
        resume_from_delegation_id: str = "",
        instance_id: str = "",
        display_name: str = "",
        project_id: str = "default",
    ) -> Optional[str]:
        """创建并启动一个 ModelRunner"""
        reservation: Optional[_RunnerReservation] = None
        reserved_model_id: str = ""
        incremented_tier: str = ""
        registered_probe_id: str = ""
        runner: Any = None
        try:
            from modules.thinking.core.model_runner import ModelRunner
            from modules.thinking.identity import get_identities, ModelIdentity
            from modules.thinking.model_factory import get_model_factory

            # 解析身份
            if identity_key not in get_identities():
                logger.error(f"未知身份模板: {identity_key}")
                return None

            template = get_identities()[identity_key]
            tier = template.get("tier", "expert")
            base_model_id = template.get("model_id", "")

            # 创建 ModelIdentity（先获取模板权限）
            identity = ModelIdentity.from_template(identity_key)

            # ── 激活开关：编排页禁用（agent_active=False）的 agent 拒绝启动 ──
            try:
                from config.settings import settings as _active_cfg

                if _active_cfg.get_agent_active(identity_key) is False:
                    logger.warning(
                        f"[ModelRunnerManager] {identity_key} 已被禁用（编排页激活开关），拒绝启动"
                    )
                    return None
            except Exception as _swallowed_err:
                logger.warning(f"[ModelRunnerManager] 激活开关检查失败 (identity={identity_key}): {type(_swallowed_err).__name__}: {_swallowed_err}")

            # ── 多实例支持与原子占座：容量检查、序号分配与占位在同一把锁临界区内完成 ──
            _explicit_inst_id = (instance_id or "").strip()
            max_tier = self.MAX_RUNNERS.get(tier, 8)
            if _explicit_inst_id:
                model_id = _explicit_inst_id
                if display_name:
                    identity.name = display_name
                with self._lock:
                    current = self._count_by_tier.get(tier, 0)
                    already_registered = model_id in self._runners
                    if current >= max_tier and not already_registered:
                        logger.warning(
                            f"[ModelRunnerManager] {tier} runner 已达上限 "
                            f"({current}/{max_tier})，拒绝唤醒 {model_id}"
                        )
                        return None
                    if not already_registered:
                        reservation = _RunnerReservation(model_id, tier)
                        self._runners[model_id] = reservation
                        self._count_by_tier[tier] = current + 1
                        reserved_model_id = model_id
                        incremented_tier = tier
                        if probe_id:
                            self._probe_map[probe_id] = model_id
                            registered_probe_id = probe_id
            else:
                from modules.thinking.identity import get_permissions as _get_perm

                perms = _get_perm(identity_key)
                max_per_role = getattr(perms, "max_concurrent_runners", 1)
                base = _re.sub(r"_\d{3}$", "", base_model_id) if base_model_id else identity_key
                exact_pat = _re.compile(rf"{_re.escape(base)}_(\d{{3}})$")

                with self._lock:
                    used_nums = set()
                    for mid in self._runners:
                        m = exact_pat.fullmatch(mid)
                        if m:
                            used_nums.add(int(m.group(1)))
                    if len(used_nums) >= max_per_role:
                        logger.warning(
                            f"[ModelRunnerManager] {identity_key} 实例已达上限 "
                            f"({len(used_nums)}/{max_per_role})，拒绝创建 {base}"
                        )
                        return None
                    current = self._count_by_tier.get(tier, 0)
                    if current >= max_tier:
                        logger.warning(
                            f"[ModelRunnerManager] {tier} runner 已达上限 "
                            f"({current}/{max_tier})，拒绝创建 {identity_key}"
                        )
                        return None
                    instance_num = 1
                    while instance_num in used_nums:
                        instance_num += 1
                    model_id = f"{base}_{instance_num:03d}"
                    reservation = _RunnerReservation(model_id, tier)
                    self._runners[model_id] = reservation
                    self._count_by_tier[tier] = current + 1
                    reserved_model_id = model_id
                    incremented_tier = tier
                    if probe_id:
                        self._probe_map[probe_id] = model_id
                        registered_probe_id = probe_id

            # 更新 identity 为唯一 model_id
            identity.model_id = model_id

            factory = get_model_factory()

            if tier == "large":
                instance = factory.create_large(identity=identity)
            elif tier == "supervisor":
                instance = factory.create_supervisor(identity=identity)
            else:
                instance = factory.create_expert(identity=identity)

            # 创建 runner
            runner = ModelRunner(
                model_instance=instance,
                session_id=self.session_id,
                manager=self,
                blackboard=self.blackboard,
                turn_context=self.turn_context,
            )

            # 工作区：委托时显式指定则锚定到该目录；未指定则继承当前上下文
            _wd = (workdir or "").strip()
            if not _wd:
                try:
                    from infra.workspace import get_current_workdir

                    _wd = get_current_workdir()
                except Exception as _wd_err:
                    logger.warning(f"[ModelRunnerManager] 读取当前工作区上下文失败: {type(_wd_err).__name__}: {_wd_err}")
                    _wd = ""
            if not _wd:
                try:
                    from modules.thinking.core.delegation_port import resolve_workdir as _resolve_wd

                    _wd = _resolve_wd("", "")
                except Exception as _wd_err:
                    logger.warning(f"[ModelRunnerManager] 解析默认工作区失败: {type(_wd_err).__name__}: {_wd_err}")
                    _wd = ""
            runner.workdir = _wd
            runner.project_id = project_id or "default"
            # 排队期间职责可能已变更。启动前用当前模板再次核实，不信任总线携带的角色声明。
            if _explicit_inst_id and resume_from_delegation_id:
                from infra.memory_scope import build_canonical_owner_id
                from infra.tool_manager.service_registry import get_capability

                factory_collab = get_capability("collab_store")
                original = factory_collab().handoff_task(
                    workspace=_wd, project_id=runner.project_id,
                    partner_id=build_canonical_owner_id(tier, _explicit_inst_id),
                    delegation_id=resume_from_delegation_id, responsibility=identity.role,
                ) if factory_collab else ""
                if not original or (origin_task_id and original != origin_task_id):
                    raise ValueError("未能核实原任务、交接和当前职责")
                origin_task_id = original
            if _wd:
                logger.info(f"[ModelRunnerManager] {model_id} 工作区锚定: {_wd}")

            # 委托场景：上级指定下级思考超时（无默认，强制设置）；非委托（主动搭话）用默认值
            if think_timeout:
                runner.THINK_TIMEOUT = max(1.0, float(think_timeout))
                logger.info(
                    f"[ModelRunnerManager] {model_id} 思考超时由上级委托指定: "
                    f"{runner.THINK_TIMEOUT}s (think_timeout={think_timeout})"
                )

            # 委托链身份：本 runner 是哪个委托节点（probe_id）、根任务来自哪
            if probe_id:
                runner._delegation_id = probe_id
            if origin_task_id:
                runner._origin_task_id = origin_task_id
            if _explicit_inst_id:
                runner._instance_id = _explicit_inst_id
                try:
                    from modules.database.agent_instance_repo import get_messages, update_instance
                    update_instance(
                        _explicit_inst_id,
                        status="running",
                        last_task=task_description[:500],
                        last_delegation_id=probe_id or "",
                        last_session_id=self.session_id,
                        model_name=str(getattr(identity, "model_name", "") or "").strip(),
                    )
                    runner._instance_dialog_history = get_messages(
                        _explicit_inst_id, session_id=self.session_id, cross_session=True, limit=20,
                    )
                except (SQLAlchemyError, ImportError, OSError) as _inst_err:
                    logger.warning(f"[ModelRunnerManager] 连续实例状态/对话加载失败 (instance={_explicit_inst_id}): {type(_inst_err).__name__}: {_inst_err}")

            # 断点续跑：从源委托加载已保存的 ReAct 断点记忆，让专家从中断处继续
            bb = getattr(self, "blackboard", None)
            _resume_did = (resume_from_delegation_id or "").strip()
            if _resume_did:
                runner._resume_from_delegation_id = _resume_did
                _cp = None
                if bb is not None and hasattr(bb, "get_resume_checkpoint"):
                    _cp = bb.get_resume_checkpoint(_resume_did)
                if _cp:
                    runner._resume_context = _cp
                    runner._resume_requested = True
                    _cp_len = len(_cp.get("messages", [])) if isinstance(_cp, dict) else len(_cp)
                    logger.info(
                        f"[ModelRunnerManager] {model_id} 从委托 {_resume_did} 加载断点记忆 ({_cp_len} 条消息)"
                    )
                else:
                    logger.warning(
                        f"[ModelRunnerManager] {model_id} 请求续跑委托 {_resume_did}，但未找到对应断点快照，将基于黑板上下文继续"
                    )

            # 记录本 runner 为委托链节点（probe_started 激活即产生一个委托节点，并推进状态为 running）
            if probe_id and bb is not None and hasattr(bb, "write_delegation"):
                try:
                    _start_progress = (
                        f"已从委托 {_resume_did} 断点续跑，正在执行" if _resume_did else "已启动，正在执行"
                    )
                    _existing = bb.delegations.get(probe_id) if hasattr(bb, "delegations") else None
                    if _existing is None:
                        bb.write_delegation(
                            role=getattr(identity, "role", "") or identity_key,
                            task=task_description[:500],
                            delegation_id=probe_id,
                            caller_model_id=caller_model_id or "orchestrator",
                            caller_tier=caller_tier,
                            parent_delegation_id=parent_delegation_id,
                            return_to_model_id=return_to_model_id or "orchestrator",
                            return_to_session_id=return_to_session_id,
                            origin_task_id=origin_task_id or task_id,
                            probe_id=probe_id,
                            target_tier=tier,
                            metadata={"resumed_from": _resume_did} if _resume_did else None,
                        )
                        if hasattr(bb, "update_delegation_progress"):
                            bb.update_delegation_progress(
                                probe_id,
                                progress=_start_progress,
                                target_model_id=model_id,
                                status="running",
                            )
                    else:
                        if hasattr(bb, "update_delegation_progress"):
                            _next_status = "running" if _existing.status in ("pending", "") else _existing.status
                            bb.update_delegation_progress(
                                probe_id,
                                progress=_start_progress,
                                target_model_id=model_id,
                                status=_next_status,
                            )
                    if hasattr(bb, "persist"):
                        bb.persist()
                except Exception as e:
                    logger.warning(f"[ModelRunnerManager] 委托节点记录失败 (非致命, probe={probe_id}): {type(e).__name__}: {e}")

            # 将占位替换为真实 runner 实例
            with self._lock:
                self._runners[model_id] = runner
                if probe_id:
                    self._probe_map[probe_id] = model_id
                    if not registered_probe_id:
                        registered_probe_id = probe_id
            runner.identity_key = identity_key

            # 技能注入：大模型可按技能扮演角色，专家可按默认技能加载
            effective_skill_id = ""
            forced_skill_id = ""
            try:
                from config.settings import settings as _settings

                forced_skill_id = _settings.get_forced_skill()
            except Exception as _forced_err:
                logger.warning(f"[ModelRunnerManager] 强制技能读取失败: {type(_forced_err).__name__}: {_forced_err}")
                forced_skill_id = ""
            if forced_skill_id:
                effective_skill_id = forced_skill_id
            else:
                effective_skill_id = skill_id or identity.default_skill
            if effective_skill_id:
                try:
                    from modules.thinking.skills import get_skill_manager

                    skill = get_skill_manager().get_skill(effective_skill_id)
                    if skill and skill.enabled:
                        runner._active_skill = skill
                        runner._active_skill_tool_rules = skill.tool_rules
                        if forced_skill_id:
                            source = "forced"
                        else:
                            source = "auto-match" if skill_id else "default"
                        logger.info(
                            f"[ModelRunnerManager] 技能已注入 ({source}): {effective_skill_id} → {model_id}"
                        )
                    else:
                        logger.warning(
                            f"[ModelRunnerManager] 技能不可用（不存在或已禁用），跳过注入: {effective_skill_id}"
                        )
                except Exception as e:
                    logger.warning(f"[ModelRunnerManager] 技能注入失败 (非致命, skill={effective_skill_id}): {type(e).__name__}: {e}")

            await runner.start(
                task_description,
                task_id=task_id,
                return_to_model_id=return_to_model_id,
                return_to_session_id=return_to_session_id or self.session_id,
            )

            logger.info(
                f"[ModelRunnerManager] 启动 runner: {model_id} "
                f"({identity_key}, tier={tier}), "
                f"当前 {tier} 数量: {self._count_by_tier[tier]}"
            )

            return model_id

        except Exception as e:
            # 启动失败回滚：释放本次占座/注册的 _runners、_count_by_tier 与 _probe_map
            with self._lock:
                if reserved_model_id:
                    cur_entry = self._runners.get(reserved_model_id)
                    if cur_entry is reservation or (runner is not None and cur_entry is runner):
                        self._runners.pop(reserved_model_id, None)
                if incremented_tier:
                    self._count_by_tier[incremented_tier] = max(
                        0, self._count_by_tier.get(incremented_tier, 0) - 1
                    )
                if registered_probe_id:
                    if not reserved_model_id or self._probe_map.get(registered_probe_id) == reserved_model_id:
                        self._probe_map.pop(registered_probe_id, None)
            logger.error(f"[ModelRunnerManager] 启动 runner 失败: {e}")
            return None

    # @link:block FnModulesThinkingCoreModelRunnerGetActiveRunners_e24afc = Structure
    def get_active_runners(self) -> Dict[str, Any]:
        """获取所有活跃的 runner（线程安全快照，过滤启动中占位符）"""
        with self._lock:
            return {
                k: v for k, v in self._runners.items()
                if not isinstance(v, _RunnerReservation)
            }

    # @link:block FnModulesThinkingCoreModelRunnerStopRunner_3302ed = Structure
    async def stop_runner(self, model_id: str) -> bool:
        """停止并清理一个 ModelRunner"""
        with self._lock:
            runner = self._runners.pop(model_id, None)
            stale_probes = [pid for pid, mid in self._probe_map.items() if mid == model_id]
            for pid in stale_probes:
                del self._probe_map[pid]

        if runner is None:
            logger.warning(f"[ModelRunnerManager] runner 不存在: {model_id}")
            return False

        if not isinstance(runner, _RunnerReservation):
            await runner.stop()
        tier = runner.tier
        with self._lock:
            self._count_by_tier[tier] = max(0, self._count_by_tier.get(tier, 1) - 1)

        try:
            from modules.thinking.model_factory import get_model_factory

            get_model_factory().destroy(model_id)
        except Exception as e:
            logger.warning(f"[ModelRunnerManager] 销毁实例失败 (model={model_id}): {type(e).__name__}: {e}")

        logger.info(
            f"[ModelRunnerManager] 停止 runner: {model_id}, "
            f"当前 {tier} 数量: {self._count_by_tier[tier]}"
        )
        return True

    # @link:block FnModulesThinkingCoreModelRunnerListRunners_f657b7 = Structure
    def list_runners(self) -> List[Dict[str, Any]]:
        """列出所有活跃 runner"""
        lock = getattr(self, "_lock", None)
        if lock is not None:
            with lock:
                runners = [
                    r for r in self._runners.values()
                    if not isinstance(r, _RunnerReservation)
                ]
        else:
            runners = [
                r for r in self._runners.values()
                if not isinstance(r, _RunnerReservation)
            ]
        return [
            {
                "model_id": r.model_id,
                "tier": r.tier,
                "name": r.identity.name,
                "role": r.identity.role,
                "delegation_id": getattr(r, "_delegation_id", ""),
                "round": len(r._thinker.history_thoughts) if r._thinker and r._thinker.history_thoughts else 0,
                "running": r._running,
                "status": r._status,
                "status_detail": r._status_detail,
                "max_turns": r.MAX_CHAT_TOOL_TURNS,
                "react_loop": r._react_loop,
                "think_loop": r._think_loop_state,
                "last_thought": (r._thinker.history_thoughts[-1] if r._thinker and r._thinker.history_thoughts else "")[:200],
                "task": r._task_description[:100],
                "started_at": r._started_at,
                "supervisor": r.supervisor,
                "context_tokens": r.context_tokens,
                "context_window_size": r.context_window_size,
                "active_skill": r._active_skill.name if r._active_skill else "",
            }
            for r in runners
        ]

    # ------------------------------------------------------------------
    # 消息注入 (供 probe_tools 中转)
    # ------------------------------------------------------------------

    # @link:block FnModulesThinkingCoreModelRunnerInjectToRunner_3996cb = Structure
    def inject_to_runner(
        self, model_id: str, action: str, content: str, importance: float = 0.5
    ) -> bool:
        """向指定 runner 注入引导"""
        runner = self._runners.get(model_id)
        if runner is None or isinstance(runner, _RunnerReservation):
            logger.warning(f"[ModelRunnerManager] 目标 runner 不存在: {model_id}")
            return False

        if action == "persona_inject":
            runner.inject_guidance(content)
        else:
            logger.warning(f"[ModelRunnerManager] 未知注入动作: {action}")
            return False

        return True

    # ------------------------------------------------------------------
    # MessageBus 监听 (probe_start/probe_stop 命令)
    # ------------------------------------------------------------------

    # @link:block FnModulesThinkingCoreModelRunnerStartListening_c47953 = Structure
    async def start_listening(self) -> None:
        """启动 MessageBus 命令监听（asyncio Task，非阻塞）"""
        if self._running:
            return

        try:
            from modules.thinking.identity import load_external_identities

            load_external_identities()
        except Exception as e:
            logger.warning(f"[ModelRunnerManager] 外部身份加载失败，已跳过: {type(e).__name__}: {e}")

        self._running = True
        self._message_event.clear()
        self._orphan_event.clear()
        await self._bus.subscribe(self._channel, self._on_runner_message)
        self._listen_task = asyncio.create_task(
            self._listen_loop(),
            name=f"runner_mgr_{self.session_id[:8]}",
        )
        logger.debug("[ModelRunnerManager] 开始监听 probe 命令 (事件驱动)")

    # @link:block FnModulesThinkingCoreModelRunnerStopListening_dd63c8 = Structure
    async def stop_listening(self) -> None:
        """停止监听"""
        self._running = False
        self._message_event.set()
        self._orphan_event.set()
        try:
            await self._bus.unsubscribe(self._channel, self._on_runner_message)
        except Exception as e:
            logger.warning(f"[ModelRunnerManager] 取消订阅失败 (非致命): {type(e).__name__}: {e}")
        if self._listen_task and not self._listen_task.done():
            self._listen_task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(self._listen_task), timeout=2)
            except asyncio.CancelledError:
                pass
            except asyncio.TimeoutError:
                logger.warning(
                    f"[ModelRunnerManager] 监听任务停止超时 (2s, session={(self.session_id or '')[:8]})"
                )
        logger.info("[ModelRunnerManager] 停止监听 probe 命令")

    # @link:block FnModulesThinkingCoreModelRunnerOnRunnerMessage_df2a5f = Structure
    def _on_runner_message(self, _msg) -> None:
        """MessageBus 回调：只唤醒后台消费者，避免回调线程内消费队列漏处理"""
        self._message_event.set()

    # @link:block FnModulesThinkingCoreModelRunnerListenLoop_dca83b = Structure
    async def _listen_loop(self) -> None:
        """后台消费者循环：消息事件只负责唤醒，醒来后 drain 队列直到空"""
        orphan_check_interval = 30.0
        last_orphan_check = time.time()
        consecutive_errors = 0

        while self._running:
            try:
                try:
                    await asyncio.wait_for(self._message_event.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass  # 正常 1s 心跳超时，继续轮询队列与孤儿检查
                self._message_event.clear()

                if self._running:
                    await self._drain_runner_messages()
                consecutive_errors = 0

                now = time.time()
                if now - last_orphan_check >= orphan_check_interval:
                    last_orphan_check = now
                    self._sweep_orphaned_runners()
                    try:
                        import inspect as _inspect
                        cleanup_fn = getattr(self._bus, "cleanup", None)
                        if callable(cleanup_fn):
                            res = cleanup_fn()
                            if _inspect.isawaitable(res):
                                await res
                    except Exception as _bus_clean_err:
                        logger.warning(f"[ModelRunnerManager] MessageBus 定期清理失败: {type(_bus_clean_err).__name__}: {_bus_clean_err}")
            except asyncio.CancelledError:
                break
            except Exception as e:
                consecutive_errors += 1
                backoff = min(5.0, 0.04 * (2 ** min(consecutive_errors - 1, 7)))
                logger.warning(
                    f"[ModelRunnerManager] 监听循环异常（连续 {consecutive_errors} 次，{backoff:.2f}s 后重试）: {e}",
                    exc_info=True,
                )
                try:
                    await asyncio.sleep(backoff)
                except asyncio.CancelledError:
                    break

    # @link:block FnModulesThinkingCoreModelRunnerDrainRunnerMessages_12267f = Structure
    async def _drain_runner_messages(self) -> None:
        """消费 model_runner_manager 队列中的所有待处理命令"""
        handled = 0
        while self._running:
            raw = await self._bus.receive(self._channel)
            if not raw:
                break

            messages = raw if isinstance(raw, list) else [raw]
            for msg in messages:
                content = msg.content if hasattr(msg, "content") else msg.get("content", {})
                if isinstance(content, str):
                    try:
                        content = json.loads(content)
                    except json.JSONDecodeError:
                        content = {"raw": content}

                action = content.get("action", "") if isinstance(content, dict) else ""
                identity_key = content.get("identity_key", "") if isinstance(content, dict) else ""
                probe_id = content.get("probe_id", "") if isinstance(content, dict) else ""
                logger.debug(
                    f"[ModelRunnerManager] 处理命令: action={action} "
                    f"identity={identity_key} probe={probe_id}"
                )

                if action == "probe_started":
                    if getattr(msg, "delivery_token", ""):
                        await self._dispatch_delivery(msg, content)
                    else:
                        await self._handle_probe_started(content)
                    handled += 1
                elif action == "probe_stopped":
                    await self._handle_probe_stopped(content)
                    handled += 1
                elif action == "terminate_session":
                    await self._handle_terminate_session(content)
                    handled += 1

        if handled:
            logger.debug(f"[ModelRunnerManager] probe 命令处理完成: {handled} 条")

    async def _dispatch_delivery(self, msg: Any, content: Dict[str, Any]) -> None:
        """委托在运行期间续租，最终回传与 ACK 由总线在同一事务内提交。"""
        if content.get("return_to_session_id", self.session_id) != self.session_id:
            await self._bus.nack(msg)
            return
        try:
            model_id = await self._handle_probe_started(content, delivery=msg)
        except Exception:
            await self._bus.nack(msg)
            raise
        if not model_id:
            return
        runner = self._runners.get(model_id)
        task = getattr(runner, "_task", None)
        if runner is None or not task:
            await self._bus.nack(msg)
            return
        runner._dispatch_receipt = (msg.msg_id, msg.delivery_token)
        runner._dispatch_message = msg

        async def hold_lease():
            try:
                while not task.done():
                    await asyncio.sleep(max(0.005, self._bus.lease_seconds / 3))
                    if task.done() or not await self._bus.renew(msg):
                        if not task.done() and self._bus.delivery_status(msg.msg_id).get("status") != "acked":
                            task.cancel()
                        return
            except asyncio.CancelledError:
                return
            except (sqlite3.Error, OSError, RuntimeError) as exc:
                logger.error("[ModelRunnerManager] 委托续租失败: %s", exc)
                task.cancel()

        heartbeat = asyncio.create_task(hold_lease())
        task.add_done_callback(lambda _: heartbeat.cancel())

    # @link:block FnModulesThinkingCoreModelRunnerHandleProbeStarted_bc552a = Structure
    async def _handle_probe_started(self, content: Dict[str, Any], *, delivery: Any = None) -> Optional[str]:
        """处理 probe_started 命令"""
        identity_key = content.get("identity_key", "")
        task_description = content.get("task_description", "")
        probe_id = content.get("probe_id", "")
        task_id = content.get("task_id", "")
        return_to_model_id = content.get("return_to_model_id", "")
        return_to_session_id = content.get("return_to_session_id", self.session_id)
        skill_id = content.get("skill_id", "")
        think_timeout = content.get("think_timeout")
        parent_delegation_id = content.get("parent_delegation_id", "")
        origin_task_id = content.get("origin_task_id", "")
        caller_model_id = content.get("caller_model_id", "")
        caller_tier = content.get("caller_tier", "")
        workdir = str(content.get("workdir", "") or "").strip()
        resume_from_delegation_id = str(content.get("resume_from_delegation_id", "") or "").strip()
        instance_id = str(content.get("instance_id", "") or "").strip()
        display_name = str(content.get("display_name", "") or "").strip()

        if return_to_session_id and return_to_session_id != self.session_id:
            return None

        if not identity_key or not task_description:
            logger.warning(f"[ModelRunnerManager] probe_started 参数不完整: {content}")
            return None

        model_id = await self.start_runner(
            identity_key,
            task_description,
            probe_id=probe_id,
            task_id=task_id,
            return_to_model_id=return_to_model_id,
            return_to_session_id=return_to_session_id,
            skill_id=skill_id,
            think_timeout=think_timeout,
            parent_delegation_id=parent_delegation_id,
            origin_task_id=origin_task_id,
            caller_model_id=caller_model_id,
            caller_tier=caller_tier,
            workdir=workdir,
            resume_from_delegation_id=resume_from_delegation_id,
            instance_id=instance_id,
            display_name=display_name,
            project_id=str(content.get("project_id") or "default"),
        )
        if model_id:
            logger.info(
                f"[ModelRunnerManager] probe → runner 已激活: "
                f"probe={probe_id} → runner={model_id}"
            )
            return model_id
        else:
            logger.warning(
                f"[ModelRunnerManager] probe → runner 创建失败: "
                f"probe={probe_id} identity={identity_key}，回传失败信号"
            )
            try:
                from modules.thinking.communication.interface import (
                    Message,
                    MessageType,
                    get_message_bus_port,
                )
                from modules.thinking.communication.addressing import return_bus_addr

                bus = self._bus if delivery else get_message_bus_port()
                await bus.send(
                    Message(
                        msg_type=MessageType.SYSTEM,
                        acknowledges=(delivery.msg_id, delivery.delivery_token) if delivery else None,
                        sender="model_runner_manager",
                        recipient=return_bus_addr(
                            return_to_model_id or "orchestrator",
                            return_to_session_id or self.session_id,
                        ),
                        content={
                            "action": "thinking_result",
                            "result": (
                                f"【委托失败】{identity_key} 的 runner 创建失败"
                                f"（实例已达上限或已被禁用）。"
                                f"请勿重复委托同一角色；如需并行请先等待现有实例完成，"
                                f"或改用其他角色。"
                            ),
                            "delegation_id": probe_id,
                            "task_id": task_id,
                            "source_model_id": "model_runner_manager",
                            "source_tier": "system",
                            "failed": True,
                        },
                    )
                )
            except Exception as e:
                logger.error(f"[ModelRunnerManager] 回传委托失败信号失败: {e}")
                if delivery:
                    raise
        return None

    # @link:block FnModulesThinkingCoreModelRunnerHandleProbeStopped_652ee6 = Structure
    async def _handle_probe_stopped(self, content: Dict[str, Any]) -> None:
        """处理 probe_stopped 命令 — 使用 O(1) probe_id→model_id 映射"""
        probe_id = content.get("probe_id", "")

        with self._lock:
            model_id = self._probe_map.get(probe_id, "")

        if model_id and model_id in self.get_active_runners():
            delivery = getattr(self._runners.get(model_id), "_dispatch_message", None)
            if delivery is not None:
                await self._bus.ack(delivery)
            await self.stop_runner(model_id)
            logger.info(
                f"[ModelRunnerManager] probe_stopped: {probe_id} → {model_id}"
            )
            return

        logger.warning(f"[ModelRunnerManager] 无法找到 probe_stopped 对应的 runner: {probe_id}")

    # @link:block FnModulesThinkingCoreModelRunnerHandleTerminateSession_82a427 = Structure
    async def _handle_terminate_session(self, content: Dict[str, Any]) -> None:
        """处理安全系统会话终止信号 — 取消所有活跃的 runner"""
        reason = content.get("reason", "安全系统终止")
        risk_level = content.get("risk_level", "critical")
        logger.critical(
            f"[ModelRunnerManager] 安全终止信号: risk={risk_level} reason={reason[:100]}"
        )

        with self._lock:
            runners_snapshot = list(self._runners.items())

        for model_id, runner in runners_snapshot:
            try:
                await runner.stop()
                logger.info(f"[ModelRunnerManager] 已终止 runner: {model_id}")
            except Exception as e:
                logger.warning(f"[ModelRunnerManager] 终止 runner 失败: {model_id} {e}")

        self._running = False
        self._message_event.set()

    # ------------------------------------------------------------------
    # 内部工具方法
    # ------------------------------------------------------------------

    # @link:block FnModulesThinkingCoreModelRunnerSweepOrphanedRunners_1c0774 = Structure
    def _sweep_orphaned_runners(self) -> None:
        """清理已崩溃但未从 _runners 移除的 runner（task 已结束但仍在字典中）"""
        with self._lock:
            orphaned = []
            for model_id, runner in list(self._runners.items()):
                task = getattr(runner, "_task", None)
                if task and task.done():
                    orphaned.append(model_id)

        for model_id in orphaned:
            logger.warning(f"[ModelRunnerManager] 清理孤儿 runner: {model_id}")
            with self._lock:
                runner = self._runners.pop(model_id, None)  # type: ignore[arg-type]
                if runner:
                    self._count_by_tier[runner.tier] = max(
                        0, self._count_by_tier.get(runner.tier, 1) - 1
                    )
                    stale = [p for p, m in self._probe_map.items() if m == model_id]
                    for pid in stale:
                        del self._probe_map[pid]

        if orphaned:
            logger.info(
                f"[ModelRunnerManager] 孤儿清理完成: {len(orphaned)} 个, "
                f"当前 runners: {len(self._runners)}"
            )

    # ------------------------------------------------------------------
    # 交互式响应路由
    # ------------------------------------------------------------------

    # @link:block FnModulesThinkingCoreModelRunnerResolveUserResponse_bbf5de = Structure
    def resolve_user_response(self, request_id: str, response: Dict[str, Any]) -> bool:
        """在所有 runner 中查找并 resolve 等待中的交互式 Future"""
        with self._lock:
            runners = list(self._runners.values())
        for runner in runners:
            pending = getattr(runner, "_pending_user_responses", None)
            if pending and request_id in pending:
                runner.resolve_user_response(request_id, response)
                return True
        return False

    # ------------------------------------------------------------------
    # 清理
    # ------------------------------------------------------------------

    # @link:block FnModulesThinkingCoreModelRunnerShutdown_7c0098 = Structure
    async def shutdown(self) -> None:
        """关闭所有 runner 并清理"""
        await self.stop_listening()
        with self._lock:
            model_ids = list(self._runners.keys())
        for model_id in model_ids:
            await self.stop_runner(model_id)
        with self._lock:
            self._runners.clear()
            self._probe_map.clear()
            self._count_by_tier = {"large": 0, "supervisor": 0, "expert": 0}
        logger.info("[ModelRunnerManager] 已完全关闭")
