"""Skydive 2.0 动作调度队列与世代防串台执行器。

确保：
1. 任何入队动作携带签发时的 `generation`，执行前与执行中强制复核；
   用户打断/暂停/切目标后，旧世代动作执行次数严格为 0。
2. `ControlMode.GUIDE` 模式下强制禁止调用物理键鼠，仅允许绘制虚拟指针与桌面标注。
3. 每次调度结果写入会话审计日志。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Optional

from modules.desktop_pet.skydive_runtime.session import (
    ControlMode,
    OverlayCommand,
    SessionState,
    SkydiveSession,
)

logger = logging.getLogger(__name__)


@dataclass
class ScheduledAction:
    """待调度的结构化动作。"""

    action: str
    params: Dict[str, Any]
    generation: int
    reason: str = ""
    executor_hint: str = "auto"   # auto / overlay / browser / physical
    requires_physical: bool = False
    is_partial_preview: bool = False
    window: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ExecutionResult:
    ok: bool
    status: str                  # executed / cancelled / blocked / failed
    executor: str = ""
    message: str = ""
    data: Dict[str, Any] = field(default_factory=dict)


class ActionScheduler:
    """串行动作队列 + 世代校验 + 瞬时取消。"""

    def __init__(
        self,
        session: SkydiveSession,
        runner: Callable[[ScheduledAction], Awaitable[ExecutionResult]],
    ):
        self._session = session
        self._runner = runner
        self._queue: asyncio.Queue[ScheduledAction] = asyncio.Queue(maxsize=64)
        self._current_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

        session.register_interrupt_hook(self._on_session_interrupt)

    def _on_session_interrupt(self, reason: str) -> None:
        self.cancel_pending(reason)

    def cancel_pending(self, reason: str = "cancelled") -> int:
        """立刻清空队列并取消正在执行的动作任务。"""
        dropped = 0
        while not self._queue.empty():
            try:
                item = self._queue.get_nowait()
                dropped += 1
                self._session.record_audit(
                    action=item.action,
                    executor=item.executor_hint,
                    status="cancelled",
                    reason=f"{reason} (dropped_from_queue)",
                    window=item.window,
                )
            except asyncio.QueueEmpty:
                break
        if self._current_task is not None and not self._current_task.done():
            self._current_task.cancel()
        return dropped

    def enqueue(self, item: ScheduledAction) -> bool:
        if not self._session.is_generation_current(item.generation):
            self._session.record_audit(
                action=item.action,
                executor=item.executor_hint,
                status="cancelled",
                reason="stale_generation_at_enqueue",
                window=item.window,
            )
            return False
        # 未完成语音（partial preview）绝不允许入队任何物理/修改类动作
        if item.is_partial_preview and item.requires_physical:
            self._session.record_audit(
                action=item.action,
                executor="guard",
                status="rejected",
                reason="partial_voice_cannot_execute_physical",
                window=item.window,
            )
            return False
        # 引导模式绝不允许真实键鼠操作
        if self._session.mode == ControlMode.GUIDE and item.requires_physical:
            self._session.record_audit(
                action=item.action,
                executor="guide_guard",
                status="rejected",
                reason="guide_mode_forbids_physical_input",
                window=item.window,
            )
            return False
        try:
            self._queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            return False

    async def execute_one(self, item: ScheduledAction) -> ExecutionResult:
        """在世代保护下执行单个动作。"""
        async with self._lock:
            if not self._session.is_generation_current(item.generation):
                self._session.record_audit(
                    action=item.action,
                    executor=item.executor_hint,
                    status="cancelled",
                    reason="stale_generation_before_execute",
                    window=item.window,
                )
                return ExecutionResult(ok=False, status="cancelled", message="旧动作已因打断取消")

            if item.is_partial_preview and item.requires_physical:
                self._session.record_audit(
                    action=item.action,
                    executor="guard",
                    status="rejected",
                    reason="partial_voice_cannot_execute_physical",
                )
                return ExecutionResult(ok=False, status="blocked", message="未完成语音仅允许观察与虚拟指引")

            if self._session.mode == ControlMode.DRY_RUN:
                self._session.record_audit(
                    action=item.action,
                    executor="dry_run",
                    status="planned",
                    reason=item.reason,
                    window=item.window,
                    detail=item.params,
                )
                return ExecutionResult(ok=True, status="executed", executor="dry_run", message="演练模式仅展示计划")

            if self._session.mode == ControlMode.GUIDE:
                # 引导模式：只驱动虚拟鼠标与标注覆盖层，0 次移动真实鼠标；优先使用已映射的逻辑桌面坐标
                screen_x = item.metadata.get("screen_x", item.params.get("x"))
                screen_y = item.metadata.get("screen_y", item.params.get("y"))
                if screen_x is not None and screen_y is not None:
                    import math as _math
                    try:
                        if isinstance(screen_x, bool) or isinstance(screen_y, bool):
                            raise ValueError("bool coord")
                        sxf, syf = float(screen_x), float(screen_y)
                        if not (_math.isfinite(sxf) and _math.isfinite(syf)):
                            raise ValueError("non-finite coord")
                        sx_i, sy_i = int(round(sxf)), int(round(syf))
                    except (TypeError, ValueError, OverflowError):
                        self._session.record_audit(
                            action=item.action,
                            executor="overlay_guide",
                            status="rejected",
                            reason="invalid_guide_coordinates",
                            window=item.window,
                            detail=item.params,
                        )
                        return ExecutionResult(ok=False, status="blocked", executor="overlay_guide", message="引导坐标非法，已忽略")
                    self._session.emit_overlay(
                        OverlayCommand(
                            kind="cursor_move",
                            payload={
                                "x": sx_i,
                                "y": sy_i,
                                "label": item.reason,
                                "coord_space": "screen" if "screen_x" in item.metadata else "image",
                            },
                            generation=item.generation,
                        )
                    )
                    self._session.emit_overlay(
                        OverlayCommand(
                            kind="circle",
                            payload={
                                "x": sx_i,
                                "y": sy_i,
                                "radius": 28,
                                "label": item.reason,
                                "coord_space": "screen" if "screen_x" in item.metadata else "image",
                            },
                            generation=item.generation,
                        )
                    )
                self._session.record_audit(
                    action=item.action,
                    executor="overlay_guide",
                    status="executed",
                    reason=item.reason,
                    window=item.window,
                    detail=item.params,
                )
                return ExecutionResult(ok=True, status="executed", executor="overlay_guide", message="已在桌面虚拟标注指引")

            self._session.state = SessionState.EXECUTING

            async def _run_item() -> ExecutionResult:
                return await self._runner(item)

            task = asyncio.create_task(_run_item())
            self._current_task = task
            self._session.register_task(task)
            try:
                res = await task
            except asyncio.CancelledError:
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    except Exception as _cancel_err:
                        logger.debug("[SkydiveScheduler] 取消子任务收尾异常: %s", _cancel_err)
                self._session.record_audit(
                    action=item.action,
                    executor=item.executor_hint,
                    status="cancelled",
                    reason="task_cancelled_during_execution",
                    window=item.window,
                )
                cur_task = asyncio.current_task()
                if cur_task is not None and cur_task.cancelling() > 0:
                    raise
                return ExecutionResult(ok=False, status="cancelled", message="动作在执行中被打断")
            finally:
                if self._current_task is task:
                    self._current_task = None

            # 执行完后再次检查世代，避免脏状态覆盖已暂停/停止状态
            if not self._session.is_generation_current(item.generation):
                self._session.record_audit(
                    action=item.action,
                    executor=res.executor or item.executor_hint,
                    status="cancelled",
                    reason="interrupted_after_execution",
                    window=item.window,
                )
                return ExecutionResult(ok=False, status="cancelled", executor=res.executor, message="执行完成时已被打断")

            self._session.record_step({"action": item.action, "params": item.params, "executor": res.executor})
            self._session.record_audit(
                action=item.action,
                executor=res.executor or item.executor_hint,
                status="executed" if res.ok else "failed",
                reason=res.message or item.reason,
                window=item.window,
                detail=item.params,
            )
            return res

    async def drain_once(self) -> Optional[ExecutionResult]:
        if self._queue.empty():
            return None
        item = self._queue.get_nowait()
        return await self.execute_one(item)
