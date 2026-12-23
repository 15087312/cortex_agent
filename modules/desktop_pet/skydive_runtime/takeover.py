"""用户键鼠优先接管监听（User Takeover Monitor）。

参考 Open Skydive 安全机制并修复 AI 操作期盲区（P1-07）：
- 高频检测用户移动鼠标或键盘输入（默认 25ms 轮询）；
- AI 执行动作期间不再直接跳过检测：
  1) 当 AI 仅执行鼠标操作时，用户任意键盘输入仍立刻触发接管；
  2) 当 AI 移动/拖动鼠标时，监测实时鼠标位置是否显著偏离 AI 预期轨迹走廊，
     用户反拉或横向抢鼠标会立即触发 `mouse_moved_during_ai` 接管；
- 同时支持 macOS (Quartz HID) 与 Windows (GetAsyncKeyState) 键盘接管检测；
- 检测到用户接管时，立即暂停 Skydive 会话并安全释放所有按住的鼠标键/修饰键。
"""
from __future__ import annotations

import asyncio
import contextlib
import math
import sys
import threading
import time
from typing import Callable, Iterator, Optional, Tuple

from utils.logger import setup_logger

logger = setup_logger("skydive_takeover")

# 与 primitives.py 的 AI_EVENT_USER_DATA_TAG 保持一致（field 42 = kCGEventSourceUserData）
_AI_EVENT_USER_DATA_TAG = 0x534B5944


def default_cursor_pos() -> Optional[Tuple[int, int]]:
    """无侵入读取系统鼠标当前屏幕坐标。"""
    try:
        if sys.platform == "darwin":
            from Quartz import CGEventCreate, CGEventGetLocation

            ev = CGEventCreate(None)
            if ev is None:
                return None
            loc = CGEventGetLocation(ev)
            return int(loc.x), int(loc.y)
    except (ImportError, OSError, AttributeError, RuntimeError) as _exc:
        logger.debug("[default_cursor_pos] Quartz 获取光标位置失败，回退 pyautogui: %s", _exc)
    try:
        import pyautogui

        p = pyautogui.position()
        return int(p.x), int(p.y)
    except Exception as _exc:
        logger.debug("[default_cursor_pos] pyautogui 获取光标位置失败: %s", _exc)
        return None


# Windows 常见用户主动打断/输入键虚拟键码（Esc/功能/导航/修饰/F1-F12/鼠标键 + 数字 0-9 + 字母 A-Z）
_WIN_INTERRUPT_VKS = (
    0x01, 0x02, 0x04, 0x1B, 0x08, 0x09, 0x0D, 0x20, 0x21, 0x22, 0x23, 0x24,
    0x25, 0x26, 0x27, 0x28, 0x2E, 0x10, 0x11, 0x12, 0x5B, 0x5C,
    *range(0x70, 0x7C),
    *range(0x30, 0x3A),
    *range(0x41, 0x5B),
)


def default_keyboard_active() -> bool:
    """轻量检测用户是否正在按下常见打断/输入键（支持 macOS 与 Windows，不安装全局钩子）。"""
    import os

    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    try:
        if sys.platform == "darwin":
            from Quartz import CGEventSourceSecondsSinceLastEventType, kCGEventSourceStateHIDSystemState, kCGEventKeyDown

            secs = float(CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateHIDSystemState, kCGEventKeyDown))
            return secs < 0.08
        if sys.platform == "win32":
            import ctypes

            user32 = ctypes.windll.user32
            for vk in _WIN_INTERRUPT_VKS:
                if user32.GetAsyncKeyState(vk) & 0x8000:
                    return True
            return False
    except (ImportError, OSError, AttributeError, RuntimeError) as _exc:
        logger.debug("[default_keyboard_active] 检测键盘活跃状态失败: %s", _exc)
    return False


def release_specific_inputs(buttons: list[str], modifiers: list[str]) -> None:
    """精确释放 AI 自己曾按下的鼠标按钮与修饰键，避免误松开用户正在按住的键。"""
    if not buttons and not modifiers:
        return
    try:
        import pyautogui

        for btn in buttons:
            try:
                pyautogui.mouseUp(button=btn, _pause=False)
            except TypeError:
                try:
                    pyautogui.mouseUp(button=btn)
                except Exception as _exc:
                    logger.warning("[release_specific_inputs] 释放鼠标按键 %s 失败: %s", btn, _exc)
            except Exception as _exc:
                logger.warning("[release_specific_inputs] 释放鼠标按键 %s 失败: %s", btn, _exc)
        for key in modifiers:
            try:
                pyautogui.keyUp(key, _pause=False)
            except TypeError:
                try:
                    pyautogui.keyUp(key)
                except Exception as _exc:
                    logger.warning("[release_specific_inputs] 释放修饰键 %s 失败: %s", key, _exc)
            except Exception as _exc:
                logger.warning("[release_specific_inputs] 释放修饰键 %s 失败: %s", key, _exc)
    except Exception as _exc:
        logger.warning("[release_specific_inputs] 释放指定键鼠输入失败: %s", _exc)


def release_held_inputs() -> None:
    """被打断时安全释放可能按住的鼠标按钮与常见修饰键（禁用 PyAutoGUI 默认 0.1s PAUSE 防止阻塞事件循环）。"""
    mod_keys = ("shift", "ctrl", "alt", "command") if sys.platform == "darwin" else ("shift", "ctrl", "alt", "win")
    release_specific_inputs(["left", "right", "middle"], list(mod_keys))


def _point_to_segment_distance(
    p: Tuple[int, int],
    a: Tuple[int, int],
    b: Tuple[int, int],
) -> float:
    """计算点 p 到线段 ab 的最短像素距离（用于判断鼠标是否偏离 AI 移动走廊）。"""
    ax, ay = float(a[0]), float(a[1])
    bx, by = float(b[0]), float(b[1])
    px, py = float(p[0]), float(p[1])
    dx, dy = bx - ax, by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-6:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
    proj_x = ax + t * dx
    proj_y = ay + t * dy
    return math.hypot(px - proj_x, py - proj_y)


class UserTakeoverMonitor:
    """用户鼠标/键盘优先接管监听器（覆盖空闲期与 AI 操作期）。"""

    def __init__(
        self,
        on_takeover: Callable[[str], None],
        *,
        poll_interval: float = 0.025,
        move_threshold_px: float = 10.0,
        corridor_tolerance_px: float = 45.0,
        pause_on_trigger: bool = True,
        cursor_pos_fn: Optional[Callable[[], Optional[Tuple[int, int]]]] = None,
        keyboard_active_fn: Optional[Callable[[], bool]] = None,
        release_fn: Optional[Callable[[], None]] = None,
    ):
        self._on_takeover = on_takeover
        self._poll_interval = max(0.01, float(poll_interval))
        self._move_threshold = max(2.0, float(move_threshold_px))
        self._corridor_tolerance = max(20.0, float(corridor_tolerance_px))
        self._pause_on_trigger = bool(pause_on_trigger)
        self._cursor_pos_fn = cursor_pos_fn or default_cursor_pos
        self._keyboard_active_fn = keyboard_active_fn or default_keyboard_active
        self._release_fn = release_fn or release_held_inputs

        self._lock = threading.Lock()
        self._tap_run_loop = None
        self._tap_thread: Optional[threading.Thread] = None
        self._tap_enabled = False
        self._last_pause_event_ts = 0.0
        self._running = False
        self._generation: int = 0
        self._task: Optional[asyncio.Task] = None
        self._loop_ref: Optional[asyncio.AbstractEventLoop] = None
        self._last_pos: Optional[Tuple[int, int]] = None
        self._ai_busy_depth: int = 0
        self._ai_keyboard_action: bool = False
        self._ai_pre_pos: Optional[Tuple[int, int]] = None
        self._ai_start_pos: Optional[Tuple[int, int]] = None
        self._ai_expected_pos: Optional[Tuple[int, int]] = None
        self._ai_grace_until: float = 0.0
        self._triggered_count: int = 0
        self._last_takeover_latency_ms: float = 0.0
        self._last_user_activity_ts: float = 0.0
        self._ai_guard_stack: List[Tuple[bool, Optional[Tuple[int, int]], Optional[Tuple[int, int]], Optional[Tuple[int, int]]]] = []
        self._tap_event_queue: Any = None
        self._tap_worker_thread: Optional[threading.Thread] = None
        self._last_notify_ts: float = 0.0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def triggered_count(self) -> int:
        with self._lock:
            return self._triggered_count

    @property
    def last_takeover_latency_ms(self) -> float:
        with self._lock:
            return self._last_takeover_latency_ms

    @property
    def last_user_activity_ts(self) -> float:
        with self._lock:
            return self._last_user_activity_ts

    def is_user_active(self, window_s: float = 0.12) -> bool:
        with self._lock:
            if self._last_user_activity_ts <= 0.0:
                return False
            return (time.monotonic() - self._last_user_activity_ts) < max(0.0, float(window_s))

    def _record_user_activity(self, now: Optional[float] = None) -> None:
        with self._lock:
            self._last_user_activity_ts = time.monotonic() if now is None else now

    def mark_ai_cursor(self, x: int, y: int, *, grace_seconds: float = 0.25) -> None:
        """AI 移动物理鼠标前后登记预期位置，防止自激误触发接管。"""
        with self._lock:
            self._ai_expected_pos = (int(x), int(y))
            self._last_pos = (int(x), int(y))
            self._ai_grace_until = time.monotonic() + max(0.05, grace_seconds)

    @contextlib.contextmanager
    def ai_action_guard(
        self,
        expected_pos: Optional[Tuple[int, int]] = None,
        grace_seconds: float = 0.25,
        *,
        is_keyboard_action: bool = False,
        corridor_start: Optional[Tuple[int, int]] = None,
        corridor_end: Optional[Tuple[int, int]] = None,
    ) -> Iterator[None]:
        """包裹 AI 键鼠操作区间：支持「当前位置→起点→终点」两段式拖拽走廊，结束后清空旧预期目标，持续监听用户抢键鼠。"""
        cur_pos = self._cursor_pos_fn()
        start_pos = corridor_start if corridor_start is not None else cur_pos
        target_end = corridor_end if corridor_end is not None else expected_pos
        with self._lock:
            self._ai_guard_stack.append(
                (self._ai_keyboard_action, self._ai_pre_pos, self._ai_start_pos, self._ai_expected_pos)
            )
            self._ai_busy_depth += 1
            self._ai_keyboard_action = bool(is_keyboard_action)
            self._ai_pre_pos = (int(cur_pos[0]), int(cur_pos[1])) if cur_pos is not None else None
            if start_pos is not None:
                self._ai_start_pos = (int(start_pos[0]), int(start_pos[1]))
            if cur_pos is not None:
                self._last_pos = (int(cur_pos[0]), int(cur_pos[1]))
            elif start_pos is not None:
                self._last_pos = (int(start_pos[0]), int(start_pos[1]))
            if target_end is not None:
                self._ai_expected_pos = (int(target_end[0]), int(target_end[1]))
                self._ai_grace_until = time.monotonic() + grace_seconds
            else:
                self._ai_expected_pos = None
        try:
            yield
        finally:
            pos = self._cursor_pos_fn()
            with self._lock:
                self._ai_busy_depth = max(0, self._ai_busy_depth - 1)
                if self._ai_busy_depth > 0 and self._ai_guard_stack:
                    prev_kb, prev_pre, prev_start, prev_exp = self._ai_guard_stack.pop()
                    self._ai_keyboard_action = prev_kb
                    self._ai_pre_pos = prev_pre
                    self._ai_start_pos = prev_start
                    self._ai_expected_pos = prev_exp
                elif self._ai_busy_depth == 0:
                    self._ai_guard_stack.clear()
                    self._ai_keyboard_action = False
                    self._ai_pre_pos = None
                    self._ai_start_pos = None
                    # 修复键盘期接管死代码：退出 guard 时清空旧目标，仅在纯鼠标移动后给短暂到达宽限
                    if is_keyboard_action or target_end is None:
                        self._ai_expected_pos = None
                if pos is not None:
                    self._last_pos = pos
                elif target_end is not None:
                    self._last_pos = (int(target_end[0]), int(target_end[1]))
                self._ai_grace_until = time.monotonic() + min(grace_seconds, 0.12)

    def poll_once(self, expected_generation: Optional[int] = None) -> Optional[str]:
        """单次检测；无论 AI 是否正在动作，均实时识别用户接管。

        当传入 expected_generation 时，若期间监听已停止或重启（generation 变更），
        旧工作线程返回的结果将被直接丢弃，绝不污染新监听基线或误关新监听。
        """
        t0 = time.monotonic()
        with self._lock:
            if expected_generation is not None and (
                not self._running or self._generation != expected_generation
            ):
                return None
            ai_busy = self._ai_busy_depth > 0
            ai_kb = self._ai_keyboard_action
            ai_pre = self._ai_pre_pos
            ai_start = self._ai_start_pos
            in_grace = t0 < self._ai_grace_until
            expected = self._ai_expected_pos
            last = self._last_pos

        pos = self._cursor_pos_fn()

        def _is_stale() -> bool:
            return expected_generation is not None and (
                not self._running or self._generation != expected_generation
            )

        if ai_busy:
            if not ai_kb and self._keyboard_active_fn():
                with self._lock:
                    if _is_stale():
                        return None
                    self._last_user_activity_ts = time.monotonic()
                    pause_mode = self._pause_on_trigger
                    if pause_mode:
                        self._triggered_count += 1
                        self._last_takeover_latency_ms = (time.monotonic() - t0) * 1000.0
                if not pause_mode:
                    return (
                        "keyboard_input_during_ai"
                        if self._notify_non_pausing("keyboard_input_during_ai", expected_generation=expected_generation, t0=t0)
                        else None
                    )
                if self._trigger("keyboard_input_during_ai", expected_generation=expected_generation):
                    return "keyboard_input_during_ai"
                return None
            if pos is not None and ai_start is not None and expected is not None:
                dev = _point_to_segment_distance(pos, ai_start, expected)
                if ai_pre is not None and ai_pre != ai_start:
                    dev = min(dev, _point_to_segment_distance(pos, ai_pre, ai_start))
                if dev > self._corridor_tolerance:
                    with self._lock:
                        if _is_stale():
                            return None
                        self._last_pos = pos
                        self._last_user_activity_ts = time.monotonic()
                        pause_mode = self._pause_on_trigger
                        if pause_mode:
                            self._triggered_count += 1
                            self._last_takeover_latency_ms = (time.monotonic() - t0) * 1000.0
                    if not pause_mode:
                        return (
                            "mouse_moved_during_ai"
                            if self._notify_non_pausing("mouse_moved_during_ai", expected_generation=expected_generation, t0=t0)
                            else None
                        )
                    if self._trigger("mouse_moved_during_ai", expected_generation=expected_generation):
                        return "mouse_moved_during_ai"
                    return None
            elif pos is not None and last is not None and expected is None:
                if math.hypot(pos[0] - last[0], pos[1] - last[1]) >= self._move_threshold:
                    with self._lock:
                        if _is_stale():
                            return None
                        self._last_pos = pos
                        self._last_user_activity_ts = time.monotonic()
                        pause_mode = self._pause_on_trigger
                        if pause_mode:
                            self._triggered_count += 1
                            self._last_takeover_latency_ms = (time.monotonic() - t0) * 1000.0
                    if not pause_mode:
                        return (
                            "mouse_moved_during_ai"
                            if self._notify_non_pausing("mouse_moved_during_ai", expected_generation=expected_generation, t0=t0)
                            else None
                        )
                    if self._trigger("mouse_moved_during_ai", expected_generation=expected_generation):
                        return "mouse_moved_during_ai"
                    return None
            return None

        if pos is not None:
            if last is None:
                with self._lock:
                    if _is_stale():
                        return None
                    self._last_pos = pos
            else:
                dist = math.hypot(pos[0] - last[0], pos[1] - last[1])
                if dist >= self._move_threshold:
                    if in_grace and expected is not None and math.hypot(pos[0] - expected[0], pos[1] - expected[1]) <= self._move_threshold:
                        with self._lock:
                            if _is_stale():
                                return None
                            self._last_pos = pos
                    else:
                        with self._lock:
                            if _is_stale():
                                return None
                            self._last_pos = pos
                            self._last_user_activity_ts = time.monotonic()
                            pause_mode = self._pause_on_trigger
                            if pause_mode:
                                self._triggered_count += 1
                                self._last_takeover_latency_ms = (time.monotonic() - t0) * 1000.0
                        if not pause_mode:
                            return (
                                "mouse_moved"
                                if self._notify_non_pausing("mouse_moved", expected_generation=expected_generation, t0=t0)
                                else None
                            )
                        if self._trigger("mouse_moved", expected_generation=expected_generation):
                            return "mouse_moved"
                        return None

        if not in_grace and self._keyboard_active_fn():
            with self._lock:
                if _is_stale():
                    return None
                self._last_user_activity_ts = time.monotonic()
                pause_mode = self._pause_on_trigger
                if pause_mode:
                    self._triggered_count += 1
                    self._last_takeover_latency_ms = (time.monotonic() - t0) * 1000.0
            if not pause_mode:
                return (
                    "keyboard_input"
                    if self._notify_non_pausing("keyboard_input", expected_generation=expected_generation, t0=t0)
                    else None
                )
            if self._trigger("keyboard_input", expected_generation=expected_generation):
                return "keyboard_input"
            return None

        return None

    def _notify_non_pausing(
        self,
        reason: str,
        *,
        expected_generation: Optional[int] = None,
        t0: Optional[float] = None,
        debounce_s: float = 0.25,
    ) -> bool:
        """非暂停（seamless）模式下保留监听运行，带防抖地触发释放与接管回调。"""
        now = time.monotonic()
        with self._lock:
            if expected_generation is not None and (
                not self._running or self._generation != expected_generation
            ):
                return False
            if now - self._last_notify_ts < debounce_s:
                return False
            trigger_gen = self._generation
            self._last_notify_ts = now
            self._triggered_count += 1
            if t0 is not None:
                self._last_takeover_latency_ms = (now - t0) * 1000.0
        try:
            self._release_fn()
        except Exception as _exc:
            logger.warning("[_notify_non_pausing] 接管释放键鼠回调失败: %s", _exc)
        with self._lock:
            if not self._running or self._generation != trigger_gen:
                return False
        try:
            self._on_takeover(reason)
        except Exception as e:
            logger.warning(f"[SkydiveTakeover] 非暂停接管回调异常: {e}")
        return True

    def _trigger(self, reason: str, *, expected_generation: Optional[int] = None) -> bool:
        with self._lock:
            if expected_generation is not None and (
                not self._running or self._generation != expected_generation
            ):
                return False
            # 推进 generation 并挂起本代监听，避免旧线程结果关闭重启后的新监听或重复刷屏
            self._generation += 1
            trigger_gen = self._generation
            self._running = False
            task = self._task
            loop = self._loop_ref
            self._task = None
        logger.info(f"[SkydiveTakeover] 检测到用户接管 ({reason})，立即暂停并释放键鼠")
        if task is not None and not task.done():
            try:
                cur = asyncio.current_task()
                if task is not cur:
                    task.cancel()
            except RuntimeError:
                if loop is not None and loop.is_running():
                    loop.call_soon_threadsafe(task.cancel)
        try:
            self._release_fn()
        except Exception as _exc:
            logger.warning("[_trigger] 接管释放键鼠回调失败: %s", _exc)
        # P0 第二处竞态防护：若在 _release_fn() 释放键鼠期间调用方已 stop/start 重启监听，
        # generation 已变化，旧回调必须立即放弃，绝不能暂停重启后的新会话
        with self._lock:
            if self._generation != trigger_gen:
                logger.debug(
                    f"[SkydiveTakeover] 释放键鼠期间监听已变更 (trigger_gen={trigger_gen}, cur={self._generation})，丢弃旧接管回调"
                )
                return False
        try:
            self._on_takeover(reason)
        except Exception as e:
            logger.warning(f"[SkydiveTakeover] 接管回调异常: {e}")
        return True

    def handle_event_tap(
        self,
        event_kind: str,
        user_data: int,
        *,
        expected_generation: Optional[int] = None,
    ) -> Optional[str]:
        """处理原生 Quartz EventTap 事件；携带 AI field 42 自标记的事件直接忽略。"""
        if int(user_data) == _AI_EVENT_USER_DATA_TAG:
            return None
        with self._lock:
            if expected_generation is not None and (
                not self._running or self._generation != expected_generation
            ):
                return None
            self._last_user_activity_ts = time.monotonic()
            pause_mode = self._pause_on_trigger
            ai_active = self._ai_busy_depth > 0
            reason = (
                ("keyboard_input_during_ai" if ai_active else "keyboard_input")
                if event_kind == "keyboard"
                else ("mouse_moved_during_ai" if ai_active else "mouse_moved")
            )
            if pause_mode:
                self._triggered_count += 1
        if not pause_mode:
            if self._notify_non_pausing(reason, expected_generation=expected_generation):
                return reason
            return None
        if self._trigger(reason, expected_generation=expected_generation):
            return reason
        return None

    def _stop_event_tap(self) -> None:
        with self._lock:
            rl = self._tap_run_loop
            self._tap_run_loop = None
            self._tap_enabled = False
        self._last_pause_event_ts = 0.0
        if rl is not None:
            try:
                import Quartz  # type: ignore

                Quartz.CFRunLoopStop(rl)
            except Exception as _exc:
                logger.debug("[_stop_event_tap] 停止 EventTap RunLoop 跳过: %s", _exc)

    def _run_macos_event_tap(self, gen: int) -> None:
        import os

        if sys.platform != "darwin" or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        try:
            import Quartz  # type: ignore
        except Exception as _exc:
            logger.debug("[_run_macos_event_tap] 导入 Quartz 失败，跳过 EventTap: %s", _exc)
            return

        mask = (
            Quartz.CGEventMaskBit(Quartz.kCGEventMouseMoved)
            | Quartz.CGEventMaskBit(Quartz.kCGEventLeftMouseDown)
            | Quartz.CGEventMaskBit(Quartz.kCGEventLeftMouseDragged)
            | Quartz.CGEventMaskBit(Quartz.kCGEventRightMouseDown)
            | Quartz.CGEventMaskBit(Quartz.kCGEventRightMouseDragged)
            | Quartz.CGEventMaskBit(Quartz.kCGEventOtherMouseDown)
            | Quartz.CGEventMaskBit(Quartz.kCGEventScrollWheel)
            | Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown)
            | Quartz.CGEventMaskBit(Quartz.kCGEventFlagsChanged)
        )
        tap_ref = {"tap": None}
        import queue as _queue
        ev_q: "_queue.Queue[Optional[Tuple[str, int]]]" = _queue.Queue(maxsize=64)

        def _tap_consumer() -> None:
            while True:
                item = ev_q.get()
                if item is None:
                    break
                kind, udata = item
                try:
                    self.handle_event_tap(kind, udata, expected_generation=gen)
                except Exception as _exc:
                    logger.debug("[_tap_consumer] 处理事件失败: %s", _exc)

        consumer = threading.Thread(target=_tap_consumer, daemon=True, name="skydive-takeover-consumer")
        consumer.start()
        self._tap_worker_thread = consumer

        def _callback(_proxy, event_type, event, _refcon):
            if event_type in (
                getattr(Quartz, "kCGEventTapDisabledByTimeout", -1),
                getattr(Quartz, "kCGEventTapDisabledByUserInput", -2),
            ):
                tap_obj = tap_ref["tap"]
                if tap_obj is not None:
                    try:
                        Quartz.CGEventTapEnable(tap_obj, True)
                    except Exception as _exc:
                        logger.debug("[_run_macos_event_tap] 重新启用 EventTap 失败: %s", _exc)
                return event
            try:
                user_data = int(
                    Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUserData)
                )
            except Exception:
                # 无法读取 user_data 时宁可忽略单条事件，也不误置 0 触发假接管
                return event
            if user_data == _AI_EVENT_USER_DATA_TAG:
                return event
            with self._lock:
                if not self._running or self._generation != gen:
                    return event
                now = time.monotonic()
                if not self._pause_on_trigger:
                    self._last_user_activity_ts = now
                    if now - self._last_notify_ts < 0.25:
                        return event
                elif event_type == Quartz.kCGEventMouseMoved:
                    # 暂停模式下对高频 mouseMoved 做 0.10s 节流（首帧 0ms 直通），防止填满队列
                    if now - self._last_pause_event_ts < 0.10:
                        return event
                    self._last_pause_event_ts = now
            kind = "keyboard" if event_type in (Quartz.kCGEventKeyDown, Quartz.kCGEventFlagsChanged) else "mouse"
            try:
                ev_q.put_nowait((kind, user_data))
            except _queue.Full:
                logger.debug("[_run_macos_event_tap] EventTap 队列已满，丢弃高频事件 %s", kind)
            return event

        try:
            tap = Quartz.CGEventTapCreate(
                Quartz.kCGHIDEventTap,
                Quartz.kCGHeadInsertEventTap,
                Quartz.kCGEventTapOptionListenOnly,
                mask,
                _callback,
                None,
            )
        except Exception as _exc:
            logger.debug("[_run_macos_event_tap] 创建 EventTap 失败，回退轮询: %s", _exc)
            try:
                ev_q.put_nowait(None)
            except _queue.Full:
                pass
            return
        if tap is None:
            logger.debug("[_run_macos_event_tap] 未获 EventTap 权限，继续使用轮询监听")
            try:
                ev_q.put_nowait(None)
            except _queue.Full:
                pass
            return
        tap_ref["tap"] = tap
        source = None
        rl = None
        try:
            source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
            rl = Quartz.CFRunLoopGetCurrent()
            Quartz.CFRunLoopAddSource(rl, source, Quartz.kCFRunLoopCommonModes)
            Quartz.CGEventTapEnable(tap, True)
            with self._lock:
                if not self._running or self._generation != gen:
                    return
                self._tap_run_loop = rl
                self._tap_enabled = True
            Quartz.CFRunLoopRun()
        except Exception as _exc:
            logger.debug("[_run_macos_event_tap] EventTap RunLoop 退出: %s", _exc)
        finally:
            try:
                Quartz.CGEventTapEnable(tap, False)
            except Exception as _exc:
                logger.debug("[_run_macos_event_tap] 禁用 EventTap 失败: %s", _exc)
            if rl is not None and source is not None:
                try:
                    Quartz.CFRunLoopRemoveSource(rl, source, Quartz.kCFRunLoopCommonModes)
                except Exception as _exc:
                    logger.debug("[_run_macos_event_tap] 移除 EventTap Source 失败: %s", _exc)
            try:
                Quartz.CFMachPortInvalidate(tap)
            except Exception as _exc:
                logger.debug("[_run_macos_event_tap] 释放 EventTap MachPort 失败: %s", _exc)
            try:
                ev_q.put_nowait(None)
            except _queue.Full:
                pass
            with self._lock:
                if self._generation == gen:
                    self._tap_run_loop = None
                    self._tap_enabled = False
        self._last_pause_event_ts = 0.0

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._generation += 1
            gen = self._generation
            self._running = True
            # 清空旧基线，由后台线程首轮 poll_once 在非事件循环线程读取初始位置，避免 Quartz 卡住主循环
            self._last_pos = None
        if sys.platform == "darwin":
            import os

            if not os.environ.get("PYTEST_CURRENT_TEST"):
                t = threading.Thread(
                    target=self._run_macos_event_tap,
                    args=(gen,),
                    name="skydive-event-tap",
                    daemon=True,
                )
                self._tap_thread = t
                t.start()
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._loop(gen))
            with self._lock:
                if self._generation == gen and self._running:
                    self._loop_ref = loop
                    self._task = task
                else:
                    task.cancel()
        except RuntimeError:
            with self._lock:
                if self._generation == gen:
                    self._loop_ref = None
                    self._task = None

    async def _loop(self, gen: int) -> None:
        while True:
            with self._lock:
                if not self._running or self._generation != gen:
                    break
            try:
                # 将 Quartz/OS 键鼠状态查询放到工作线程，并携带 generation 防止旧线程干扰重启后的新监听
                await asyncio.to_thread(self.poll_once, gen)
            except asyncio.CancelledError:
                raise
            except Exception as _exc:
                logger.warning("[_loop] 用户接管轮询异常: %s", _exc)
            await asyncio.sleep(self._poll_interval)

    def stop(self) -> None:
        with self._lock:
            self._generation += 1
            self._running = False
            task = self._task
            loop = self._loop_ref
            tap_thread = self._tap_thread
            self._task = None
            self._tap_thread = None
        self._stop_event_tap()
        if task is not None and not task.done():
            try:
                running_loop = asyncio.get_running_loop()
                if loop is None or running_loop is loop:
                    task.cancel()
                elif loop.is_running():
                    loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                if loop is not None and loop.is_running():
                    try:
                        loop.call_soon_threadsafe(task.cancel)
                    except RuntimeError:
                        pass
        if tap_thread is not None and tap_thread.is_alive() and tap_thread is not threading.current_thread():
            tap_thread.join(timeout=0.3)


class HeldInputLedger:
    """追踪当前按住的鼠标按钮与修饰键，确保抢占/中断/退出时统一释放并生成 pointer_nack。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buttons: set[str] = set()
        self._modifiers: set[str] = set()

    def press_button(self, button: str = "left") -> None:
        name = (button or "left").strip().lower()
        if name:
            with self._lock:
                self._buttons.add(name)

    def release_button(self, button: str = "left") -> None:
        name = (button or "left").strip().lower()
        with self._lock:
            self._buttons.discard(name)

    def press_modifier(self, modifier: str) -> None:
        name = (modifier or "").strip().lower()
        if name:
            with self._lock:
                self._modifiers.add(name)

    def release_modifier(self, modifier: str) -> None:
        name = (modifier or "").strip().lower()
        with self._lock:
            self._modifiers.discard(name)

    def has_held_inputs(self) -> bool:
        with self._lock:
            return bool(self._buttons or self._modifiers)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "buttons": sorted(self._buttons),
                "modifiers": sorted(self._modifiers),
            }

    def release_all(self, release_fn=None) -> dict:
        with self._lock:
            released_buttons = sorted(self._buttons)
            released_modifiers = sorted(self._modifiers)
            self._buttons.clear()
            self._modifiers.clear()
        if release_fn is not None and (released_buttons or released_modifiers):
            try:
                release_fn(released_buttons, released_modifiers)
            except Exception as _exc:
                logger.warning("[release_all] 释放全部按键回调失败: %s", _exc)
        return {
            "released_buttons": released_buttons,
            "released_modifiers": released_modifiers,
        }

    def build_pointer_nack(
        self,
        *,
        reason: str = "user_interrupted",
        auto_release: bool = True,
        release_fn=None,
    ) -> dict:
        """在用户抢占鼠标/键盘时生成结构化 pointer_nack，并默认释放所有按住状态。"""
        released = self.release_all(release_fn=release_fn) if auto_release else {
            "released_buttons": [],
            "released_modifiers": [],
        }
        return {
            "status": "pointer_nack",
            "interrupted": True,
            "reason": str(reason or "user_interrupted"),
            "released_buttons": released["released_buttons"],
            "released_modifiers": released["released_modifiers"],
            "remaining_held": self.snapshot(),
        }
