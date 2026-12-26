"""Skydive 2.0 实时会话管理、模式控制、世代号防旧动作与事件广播中心。"""
from __future__ import annotations

import asyncio
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Set


logger = logging.getLogger(__name__)


_MAX_GLOBAL_SUBSCRIBERS = 32


def _put_queue_nowait(q: asyncio.Queue, payload: Dict[str, Any], label: str) -> None:
    try:
        q.put_nowait(payload)
    except asyncio.QueueFull:
        try:
            q.get_nowait()
            q.put_nowait(payload)
        except (asyncio.QueueEmpty, asyncio.QueueFull) as exc:
            logger.debug("[%s] 队列丢弃旧消息后重投失败: %s", label, exc)
    except RuntimeError as exc:
        logger.debug("[%s] 队列广播失败: %s", label, exc)


def _broadcast_to_queues(queues: Any, payload: Dict[str, Any], label: str) -> None:
    items = list(queues.items()) if isinstance(queues, dict) else [(q, None) for q in list(queues)]
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    for q, loop in items:
        if loop is not None and not loop.is_closed() and loop is not running:
            try:
                loop.call_soon_threadsafe(_put_queue_nowait, q, payload, label)
            except RuntimeError as exc:
                logger.debug("[%s] 跨线程投递队列失败: %s", label, exc)
        else:
            _put_queue_nowait(q, payload, label)


class ControlMode(str, Enum):
    """参考 Open Skydive 的四种桌面操作模式。"""

    DRY_RUN = "dry_run"          # 只展示计划，不绘制不执行
    GUIDE = "guide"              # 桌面虚拟指针 + 画圈/箭头/文字指引，0 次移动真实鼠标
    BACKGROUND = "background"    # 兼容旧调用的别名（已统一走真实鼠标执行器）
    DRIVE = "drive"              # 控制真实键鼠（仅保留按 Esc 暂停保护；鼠标/任意键盘自动接管已于 2026-12-24 永久移除）


class SessionState(str, Enum):
    IDLE = "idle"
    OBSERVING = "observing"
    PLANNING = "planning"
    WAITING_APPROVAL = "waiting_approval"
    EXECUTING = "executing"
    PAUSED_BY_USER = "paused_by_user"
    STOPPED = "stopped"


@dataclass
class AuditEntry:
    """可追踪动作审计日志条目。"""

    timestamp: float
    generation: int
    mode: str
    action: str
    executor: str
    status: str                  # planned / approved / executed / cancelled / rejected / failed
    reason: str = ""
    window: str = ""
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timestamp": round(self.timestamp, 3),
            "generation": self.generation,
            "mode": self.mode,
            "action": self.action,
            "executor": self.executor,
            "status": self.status,
            "reason": self.reason,
            "window": self.window,
            "detail": dict(self.detail),
        }


@dataclass
class OverlayCommand:
    """发往桌面透明覆盖层（skydive_overlay.py）与虚拟鼠标的绘制指令。"""

    kind: str  # cursor_move / cursor_click / circle / rect / arrow / label / subtitle / clear / hide
    payload: Dict[str, Any] = field(default_factory=dict)
    ttl_ms: int = 3500
    generation: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "payload": dict(self.payload),
            "ttl_ms": self.ttl_ms,
            "generation": self.generation,
            "ts": round(time.time(), 3),
        }


class SkydiveSession:
    """Skydive 2.0 实时会话。

    核心不变量：
    - `generation` 单调递增；任何中断/打断/暂停/切目标都会递增世代号；
      所有在途规划与未执行动作都必须校验 `gen == session.generation`，确保打断后旧动作执行 = 0 次。
    - `mode == ControlMode.GUIDE` 时绝不允许触发真实键鼠移动。
    """

    def __init__(
        self,
        goal: str = "",
        mode: ControlMode = ControlMode.GUIDE,
        *,
        max_steps: int = 36,
        fast_consecutive_steps: int = 12,
        allowed_apps: Optional[List[str]] = None,
        allowed_region: Optional[tuple[int, int, int, int]] = None,
        allowed_region_ratio: Optional[tuple[float, float, float, float]] = None,
        owner_verified: bool = True,
        approval_ttl_s: float = 90.0,
    ):
        self.id: str = secrets.token_urlsafe(24)
        self.goal: str = (goal or "").strip()
        self.mode: ControlMode = ControlMode(mode)
        self.state: SessionState = SessionState.OBSERVING
        self.created_at: float = time.time()
        self.updated_at: float = self.created_at
        self.max_steps: int = max(1, int(max_steps))
        self.fast_consecutive_steps: int = max(1, int(fast_consecutive_steps))
        self.allowed_apps: List[str] = list(allowed_apps or [])
        self.allowed_region: Optional[tuple[int, int, int, int]] = allowed_region
        self.allowed_region_ratio: Optional[tuple[float, float, float, float]] = allowed_region_ratio
        self.owner_verified: bool = bool(owner_verified)
        self.approval_ttl_s: float = max(1.0, float(approval_ttl_s))

        self._lock = threading.RLock()
        self._generation: int = 1
        self._stopped: bool = False
        self._paused: bool = False
        self._pause_reason: str = ""
        self._step_count: int = 0
        self._history: List[Dict[str, Any]] = []
        self._audit_log: List[AuditEntry] = []
        self._pending_approval: Optional[Dict[str, Any]] = None
        self._active_tasks: Set[asyncio.Task] = set()
        self._event_queues: Dict[asyncio.Queue, Optional[asyncio.AbstractEventLoop]] = {}
        self._overlay_queues: Dict[asyncio.Queue, Optional[asyncio.AbstractEventLoop]] = {}
        self._on_interrupt_hooks: List[Callable[[str], None]] = []
        self._on_stop_hooks: List[Callable[[str], None]] = []

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def is_stopped(self) -> bool:
        with self._lock:
            return self._stopped

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def pause_reason(self) -> str:
        with self._lock:
            return self._pause_reason

    @property
    def step_count(self) -> int:
        with self._lock:
            return self._step_count

    def set_state(self, new_state: SessionState) -> bool:
        """线程安全更新会话状态；STOPPED 为终态不可逆转。"""
        with self._lock:
            if self._stopped and new_state != SessionState.STOPPED:
                return False
            self.state = SessionState(new_state)
            self.updated_at = time.time()
            return True

    def is_generation_current(self, gen: int) -> bool:
        with self._lock:
            return (not self._stopped) and (not self._paused) and (gen == self._generation)

    def register_interrupt_hook(self, fn: Callable[[str], None]) -> None:
        with self._lock:
            self._on_interrupt_hooks.append(fn)

    def register_stop_hook(self, fn: Callable[[str], None]) -> None:
        """注册资源清理钩子：无论谁调用 session.stop()，都能确保采集、接管和循环彻底释放。"""
        with self._lock:
            self._on_stop_hooks.append(fn)

    def register_task(self, task: asyncio.Task) -> None:
        def _discard(t: asyncio.Task) -> None:
            with self._lock:
                self._active_tasks.discard(t)

        with self._lock:
            if self._stopped:
                self._cancel_task_safely(task)
                return
            self._active_tasks.add(task)
        task.add_done_callback(_discard)

    @staticmethod
    def _cancel_task_safely(task: asyncio.Task) -> None:
        if task.done():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        try:
            t_loop = task.get_loop()
        except RuntimeError:
            t_loop = None
        if t_loop is not None and not t_loop.is_closed() and t_loop is not running:
            try:
                t_loop.call_soon_threadsafe(task.cancel)
                return
            except RuntimeError as exc:
                logger.debug("[_cancel_task_safely] 跨线程取消任务失败: %s", exc)
        task.cancel()

    @staticmethod
    def _current_asyncio_task() -> Optional[asyncio.Task]:
        try:
            return asyncio.current_task()
        except RuntimeError:
            return None

    def _cancel_active_tasks_unlocked(self, *, exclude_current: bool = True) -> int:
        current = self._current_asyncio_task() if exclude_current else None
        cancelled = 0
        kept: Set[asyncio.Task] = set()
        for t in list(self._active_tasks):
            if current is not None and t is current:
                kept.add(t)
                continue
            if not t.done():
                self._cancel_task_safely(t)
                cancelled += 1
        self._active_tasks = kept
        return cancelled

    def _run_interrupt_hooks(self, reason: str) -> None:
        with self._lock:
            hooks = list(self._on_interrupt_hooks)
        for fn in hooks:
            try:
                fn(reason)
            except Exception as exc:
                logger.warning("[_run_interrupt_hooks] 中断回调执行失败: %s", exc)

    def _run_stop_hooks(self, reason: str) -> None:
        with self._lock:
            hooks = list(self._on_stop_hooks)
        for fn in hooks:
            try:
                fn(reason)
            except Exception as exc:
                logger.warning("[_run_stop_hooks] 停止回调执行失败: %s", exc)

    def bump_generation(self, reason: str = "replan") -> int:
        """推进世代号、取消所有在途规划任务并清除待确认动作。"""
        with self._lock:
            self._generation += 1
            gen = self._generation
            self._pending_approval = None
            cancelled = self._cancel_active_tasks_unlocked()
            self.updated_at = time.time()
        self._run_interrupt_hooks(reason)
        self.emit_event(
            "interrupted",
            {"reason": reason, "generation": gen, "cancelled_tasks": cancelled},
        )
        return gen

    def set_goal(self, goal: str) -> int:
        """更新任务目标并立即废弃旧世代计划。"""
        with self._lock:
            if self._stopped:
                return self._generation
            self.goal = (goal or "").strip()
            self._paused = False
            self._pause_reason = ""
            self.state = SessionState.OBSERVING
        gen = self.bump_generation("goal_changed")
        self.emit_event("goal_updated", {"goal": self.goal, "generation": gen})
        return gen

    def set_mode(self, mode: ControlMode) -> int:
        """动态切换模式（例如语音说“别点，告诉我位置就行”立即切入 GUIDE）。"""
        new_mode = ControlMode(mode)
        with self._lock:
            if self._stopped:
                return self._generation
            self.mode = new_mode
        gen = self.bump_generation(f"mode:{new_mode.value}")
        self.emit_event("mode_changed", {"mode": new_mode.value, "generation": gen})
        return gen

    def set_scope(
        self,
        *,
        allowed_apps: Optional[List[str]] = None,
        allowed_region: Optional[tuple[int, int, int, int]] = None,
        allowed_region_ratio: Optional[tuple[float, float, float, float]] = None,
    ) -> int:
        """运行中动态更新授权应用与区域，并推进世代号废弃旧范围下待确认动作。"""
        with self._lock:
            if self._stopped:
                return self._generation
            if allowed_apps is not None:
                self.allowed_apps = [str(a).strip() for a in allowed_apps if str(a).strip()]
            self.allowed_region = allowed_region
            self.allowed_region_ratio = allowed_region_ratio
            self.updated_at = time.time()
        gen = self.bump_generation("scope_changed")
        self.record_audit(
            action="update_scope",
            executor="session",
            status="executed",
            reason="运行中更新授权范围",
            detail={
                "allowed_apps": list(self.allowed_apps),
                "allowed_region": list(self.allowed_region) if self.allowed_region else None,
                "allowed_region_ratio": list(self.allowed_region_ratio) if self.allowed_region_ratio else None,
            },
        )
        self.emit_event(
            "scope_changed",
            {
                "allowed_apps": list(self.allowed_apps),
                "allowed_region": list(self.allowed_region) if self.allowed_region else None,
                "allowed_region_ratio": list(self.allowed_region_ratio) if self.allowed_region_ratio else None,
                "generation": gen,
            },
        )
        return gen

    def pause(self, reason: str = "esc_pressed") -> int:
        """暂停会话（按 Esc、点击暂停或语音说“暂停”；鼠标/任意键盘自动接管已于 2026-12-24 永久移除）：立即取消在途任务与未执行动作。"""
        with self._lock:
            if self._stopped:
                return self._generation
            self._paused = True
            self._pause_reason = reason
            self.state = SessionState.PAUSED_BY_USER
        gen = self.bump_generation(reason)
        self.record_audit(
            action="pause",
            executor="session",
            status="executed",
            reason=reason,
        )
        self.emit_event("paused", {"reason": reason, "generation": gen})
        return gen

    def resume(self) -> int:
        """从暂停恢复，开启新世代。"""
        with self._lock:
            if self._stopped:
                return self._generation
            self._paused = False
            self._pause_reason = ""
            self.state = SessionState.OBSERVING
            self._generation += 1
            gen = self._generation
            self.updated_at = time.time()
        self.emit_event("resumed", {"generation": gen})
        return gen

    def stop(self, reason: str = "stopped") -> None:
        """彻底停止会话：递增世代号、取消所有其他任务、执行停机清理钩子、清空覆盖层、通知订阅者。"""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._paused = False
            self._generation += 1
            gen = self._generation
            self._pending_approval = None
            self.state = SessionState.STOPPED
            self._cancel_active_tasks_unlocked(exclude_current=True)
            self.updated_at = time.time()
        self._run_interrupt_hooks(reason)
        self._run_stop_hooks(reason)
        self.emit_overlay(OverlayCommand(kind="clear", payload={}, ttl_ms=0, generation=gen))
        self.emit_event("stopped", {"reason": reason, "generation": gen})

    def set_pending_approval(
        self,
        decision: Dict[str, Any],
        *,
        risk_reason: str = "",
        proposal_frame: Any = None,
        ttl_s: Optional[float] = None,
    ) -> str:
        import math as _math

        token = secrets.token_urlsafe(18)
        now = time.time()
        if ttl_s is None:
            eff_ttl = self.approval_ttl_s
        else:
            try:
                cand_ttl = float(ttl_s)
            except (TypeError, ValueError):
                cand_ttl = self.approval_ttl_s
            eff_ttl = max(0.1, min(cand_ttl, self.approval_ttl_s * 10.0)) if _math.isfinite(cand_ttl) else self.approval_ttl_s
        with self._lock:
            if self._stopped:
                return ""
            gen = self._generation
            self._pending_approval = {
                "token": token,
                "generation": gen,
                "decision": dict(decision),
                "risk_reason": risk_reason,
                "created_at": now,
                "expires_at": now + eff_ttl,
                "proposal_frame": proposal_frame,
            }
            self.state = SessionState.WAITING_APPROVAL
        self.emit_event(
            "approval_required",
            {
                "token": token,
                "generation": gen,
                "decision": dict(decision),
                "risk_reason": risk_reason,
                "expires_at": now + eff_ttl,
            },
        )
        return token

    def _is_approval_expired_unlocked(self, pending: Dict[str, Any], now: Optional[float] = None) -> bool:
        t = time.time() if now is None else now
        expires_at = pending.get("expires_at")
        if expires_at is not None and t > float(expires_at):
            return True
        created_at = pending.get("created_at")
        if created_at is not None and (t - float(created_at)) > self.approval_ttl_s:
            return True
        return False

    def consume_approval(self, token: str) -> Optional[Dict[str, Any]]:
        expired = False
        with self._lock:
            p = self._pending_approval
            if not p or p.get("token") != token or p.get("generation") != self._generation:
                return None
            if self._is_approval_expired_unlocked(p):
                self._pending_approval = None
                if not self._stopped and not self._paused:
                    self.state = SessionState.OBSERVING
                expired = True
            else:
                self._pending_approval = None
                if not self._stopped and not self._paused and self.state == SessionState.WAITING_APPROVAL:
                    self.state = SessionState.OBSERVING
                return p
        if expired:
            self.record_audit(
                action="approve",
                executor="session",
                status="rejected",
                reason="审批令牌已过期（超过 TTL）",
            )
        return None

    def record_step(self, step_data: Dict[str, Any]) -> int:
        with self._lock:
            self._step_count += 1
            self._history.append(dict(step_data))
            self.updated_at = time.time()
            return self._step_count

    def record_audit(
        self,
        *,
        action: str,
        executor: str,
        status: str,
        reason: str = "",
        window: str = "",
        detail: Optional[Dict[str, Any]] = None,
    ) -> AuditEntry:
        entry = AuditEntry(
            timestamp=time.time(),
            generation=self.generation,
            mode=self.mode.value,
            action=action,
            executor=executor,
            status=status,
            reason=reason,
            window=window,
            detail=detail or {},
        )
        with self._lock:
            self._audit_log.append(entry)
            if len(self._audit_log) > 500:
                self._audit_log = self._audit_log[-500:]
        return entry

    def audit_entries(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            return [e.to_dict() for e in self._audit_log[-max(1, limit):]]

    def subscribe_events(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        with self._lock:
            self._event_queues[q] = loop
        return q

    def unsubscribe_events(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._event_queues.pop(q, None)

    def subscribe_overlay(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        with self._lock:
            self._overlay_queues[q] = loop
        return q

    def unsubscribe_overlay(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._overlay_queues.pop(q, None)

    def _broadcast(self, queues: Any, payload: Dict[str, Any]) -> None:
        _broadcast_to_queues(queues, payload, "_broadcast")

    def emit_event(self, event_type: str, data: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            msg = {
                "event": event_type,
                "session_id": self.id,
                "mode": self.mode.value,
                "state": self.state.value,
                "generation": self._generation,
                "ts": round(time.time(), 3),
                "data": data or {},
            }
            targets = dict(self._event_queues)
        self._broadcast(targets, msg)

    def emit_overlay(self, cmd: OverlayCommand) -> None:
        with self._lock:
            if cmd.generation == 0:
                cmd.generation = self._generation
            payload = cmd.to_dict()
            targets = dict(self._overlay_queues)
        self._broadcast(targets, payload)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            pending_public = None
            if self._pending_approval is not None:
                if self._is_approval_expired_unlocked(self._pending_approval):
                    self._pending_approval = None
                    if not self._stopped and not self._paused:
                        self.state = SessionState.OBSERVING
                else:
                    pending_public = {
                        k: v for k, v in self._pending_approval.items() if k != "proposal_frame"
                    }
            return {
                "session_id": self.id,
                "goal": self.goal,
                "mode": self.mode.value,
                "state": self.state.value,
                "generation": self._generation,
                "paused": self._paused,
                "pause_reason": self._pause_reason,
                "stopped": self._stopped,
                "step_count": self._step_count,
                "max_steps": self.max_steps,
                "allowed_apps": list(self.allowed_apps),
                "allowed_region": list(self.allowed_region) if self.allowed_region else None,
                "allowed_region_ratio": list(self.allowed_region_ratio) if self.allowed_region_ratio else None,
                "pending_approval": pending_public,
                "history_len": len(self._history),
            }


class SkydiveSessionManager:
    """全局单例实时会话管理器（同一桌面最多 1 个活跃 Skydive 2.0 会话 + 全局事件/Overlay 广播 + 排除区域注册）。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._current: Optional[SkydiveSession] = None
        self._active_orchestrator: Any = None
        self._global_overlay_queues: Dict[asyncio.Queue, Optional[asyncio.AbstractEventLoop]] = {}
        self._global_event_queues: Dict[asyncio.Queue, Optional[asyncio.AbstractEventLoop]] = {}
        self._exclude_regions: Dict[str, List[tuple[int, int, int, int]]] = {}

    @property
    def current(self) -> Optional[SkydiveSession]:
        with self._lock:
            if self._current is not None and self._current.is_stopped:
                return None
            return self._current

    @property
    def active_orchestrator(self) -> Any:
        with self._lock:
            orch = self._active_orchestrator
            if orch is not None and orch.session.is_stopped:
                self._active_orchestrator = None
                return None
            return orch

    def register_orchestrator(self, orch: Any) -> None:
        with self._lock:
            self._active_orchestrator = orch
            self._current = orch.session

    def unregister_orchestrator(self, orch: Any) -> None:
        with self._lock:
            if self._active_orchestrator is orch:
                self._active_orchestrator = None

    def set_exclude_regions(self, source: str, regions: List[tuple[int, int, int, int]]) -> None:
        """登记桌宠窗口或覆盖层在桌面上的占用区域，自动从视觉帧差中排除。"""
        clean = [
            (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
            for r in (regions or [])
            if len(r) == 4 and int(r[2]) > int(r[0]) and int(r[3]) > int(r[1])
        ]
        with self._lock:
            if clean:
                self._exclude_regions[source] = clean
            else:
                self._exclude_regions.pop(source, None)

    def get_exclude_regions(self) -> List[tuple[int, int, int, int]]:
        with self._lock:
            merged: List[tuple[int, int, int, int]] = []
            for regs in self._exclude_regions.values():
                merged.extend(regs)
            return merged

    def start_session(
        self,
        goal: str = "",
        mode: ControlMode = ControlMode.GUIDE,
        **kwargs: Any,
    ) -> SkydiveSession:
        # 切换会话串行化并统一走总控停止，确保旧视觉采集与接管监听彻底退出
        with self._start_lock:
            self.stop_current("replaced_by_new_session")
            with self._lock:
                sess = SkydiveSession(goal=goal, mode=mode, **kwargs)
                # 挂接全局 overlay 与全局事件转发，使常驻 Qt 覆盖层和前端 WS 无需随会话重启而丢订阅
                orig_emit_overlay = sess.emit_overlay
                orig_emit_event = sess.emit_event

                def _emit_with_global_overlay(cmd: OverlayCommand) -> None:
                    orig_emit_overlay(cmd)
                    self.broadcast_overlay(cmd.to_dict())

                def _emit_with_global_event(event_type: str, data: Optional[Dict[str, Any]] = None) -> None:
                    orig_emit_event(event_type, data)
                    with sess._lock:
                        msg = {
                            "event": event_type,
                            "session_id": sess.id,
                            "mode": sess.mode.value,
                            "state": sess.state.value,
                            "generation": sess._generation,
                            "ts": round(time.time(), 3),
                            "data": data or {},
                        }
                    self.broadcast_event(msg)

                sess.emit_overlay = _emit_with_global_overlay  # type: ignore[method-assign]
                sess.emit_event = _emit_with_global_event  # type: ignore[method-assign]
                self._current = sess
                return sess

    def stop_current(self, reason: str = "user_stop") -> bool:
        with self._lock:
            orch = self._active_orchestrator
            sess = self._current
        stopped_any = False
        if orch is not None and not orch.session.is_stopped:
            orch.stop(reason)
            stopped_any = True
            with self._lock:
                if self._active_orchestrator is orch:
                    self._active_orchestrator = None
        if sess is not None and (orch is None or sess is not orch.session) and not sess.is_stopped:
            sess.stop(reason)
            stopped_any = True
        return stopped_any

    def subscribe_global_overlay(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        with self._lock:
            while len(self._global_overlay_queues) >= _MAX_GLOBAL_SUBSCRIBERS:
                oldest = next(iter(self._global_overlay_queues))
                self._global_overlay_queues.pop(oldest, None)
            self._global_overlay_queues[q] = loop
        return q

    def unsubscribe_global_overlay(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._global_overlay_queues.pop(q, None)

    def subscribe_global_events(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        with self._lock:
            while len(self._global_event_queues) >= _MAX_GLOBAL_SUBSCRIBERS:
                oldest = next(iter(self._global_event_queues))
                self._global_event_queues.pop(oldest, None)
            self._global_event_queues[q] = loop
        return q

    def unsubscribe_global_events(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._global_event_queues.pop(q, None)

    def broadcast_overlay(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            targets = dict(self._global_overlay_queues)
        _broadcast_to_queues(targets, payload, "broadcast_overlay")

    def broadcast_event(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            targets = dict(self._global_event_queues)
        _broadcast_to_queues(targets, payload, "broadcast_event")


_manager_instance: Optional[SkydiveSessionManager] = None
_manager_lock = threading.Lock()


def get_session_manager() -> SkydiveSessionManager:
    global _manager_instance
    if _manager_instance is None:
        with _manager_lock:
            if _manager_instance is None:
                _manager_instance = SkydiveSessionManager()
    return _manager_instance
