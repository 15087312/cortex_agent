"""Esc 暂停监听与按住键鼠安全释放（Skydive Pause Monitor）。

[2026-12-24 永久移除记录]
已永久移除“鼠标移动 / 点击 / 拖拽轨迹偏离 / 任意键盘输入自动接管暂停（检测到你在操作，我先暂停。）”机制：
- 原因：macOS 下 PyAutoGUI/input_controller 注入事件未携带 AI 自标记、瞬移点击归位、
  Quartz HID 按键时间轮询无法区分 AI 按键与用户输入，以及触控板轻微抖动会持续引发自激误暂停。
- 现行唯一物理打断机制：仅保留按 Esc 键触发暂停（macOS: kVK_Escape=53；Windows: VK_ESCAPE=0x1B）。
- 请勿重新启用基于鼠标位移/轨迹走廊或任意按键的自动暂停。
- 保留 `UserTakeoverMonitor` 类名、历史构造参数与 `ai_action_guard` 接口仅用于调用兼容，
  以及在 AI 自己执行键盘动作（例如 `press("esc")`）期间短暂抑制 Esc 自触发。
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
import time
from typing import Any, Callable, Iterator, Optional, Tuple

from utils.logger import setup_logger

logger = setup_logger("skydive_takeover")

# 与 primitives.py 的 AI_EVENT_USER_DATA_TAG 保持一致（field 42 = kCGEventSourceUserData）
_AI_EVENT_USER_DATA_TAG = 0x534B5944
# macOS Carbon/Quartz 虚拟键码 kVK_Escape = 0x35 (53)；Windows 虚拟键码 VK_ESCAPE = 0x1B
_MACOS_VK_ESCAPE = 53
_WIN_VK_ESCAPE = 0x1B


def default_esc_pressed() -> bool:
    """仅检测 Esc 键是否被按下（支持 macOS Quartz 与 Windows GetAsyncKeyState）。

    [2026-12-24 永久移除记录]
    已永久删除鼠标坐标轮询（default_cursor_pos）与全键盘活跃轮询（default_keyboard_active），
    只检测物理 Esc 键。
    """
    import os

    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    try:
        if sys.platform == "darwin":
            from Quartz import CGEventSourceKeyState, kCGEventSourceStateHIDSystemState

            return bool(CGEventSourceKeyState(kCGEventSourceStateHIDSystemState, _MACOS_VK_ESCAPE))
        if sys.platform == "win32":
            import ctypes

            return bool(ctypes.windll.user32.GetAsyncKeyState(_WIN_VK_ESCAPE) & 0x8000)
    except (ImportError, OSError, AttributeError, RuntimeError) as _exc:
        logger.debug("[default_esc_pressed] 检测 Esc 按键状态失败: %s", _exc)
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


class UserTakeoverMonitor:
    """Esc 暂停监听器（保留原类名与签名以兼容现有调用方）。

    [2026-12-24 永久移除记录]
    已永久移除鼠标位移、拖拽偏离与任意按键自动接管暂停逻辑，仅在用户按下 Esc 键时触发暂停。
    """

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
        esc_pressed_fn: Optional[Callable[[], bool]] = None,
        release_fn: Optional[Callable[[], None]] = None,
    ):
        self._on_takeover = on_takeover
        self._poll_interval = max(0.01, float(poll_interval))
        # 以下鼠标/全键盘阈值与回调已于 2026-12-24 永久停用，仅保留形参避免破坏既有调用签名
        self._move_threshold = max(2.0, float(move_threshold_px))
        self._corridor_tolerance = max(20.0, float(corridor_tolerance_px))
        self._cursor_pos_fn = cursor_pos_fn
        self._keyboard_active_fn = keyboard_active_fn
        self._pause_on_trigger = bool(pause_on_trigger)
        self._esc_pressed_fn = esc_pressed_fn or default_esc_pressed
        self._release_fn = release_fn or release_held_inputs

        self._lock = threading.Lock()
        self._tap_run_loop = None
        self._tap_thread: Optional[threading.Thread] = None
        self._tap_enabled = False
        self._running = False
        self._generation: int = 0
        self._task: Optional[asyncio.Task] = None
        self._loop_ref: Optional[asyncio.AbstractEventLoop] = None
        self._last_pos: Optional[Tuple[int, int]] = None
        self._ai_busy_depth: int = 0
        self._ai_kb_busy_depth: int = 0
        self._ai_keyboard_action: bool = False
        self._ai_expected_pos: Optional[Tuple[int, int]] = None
        self._ai_kb_grace_until: float = 0.0
        self._esc_was_down: bool = False
        self._triggered_count: int = 0
        self._last_takeover_latency_ms: float = 0.0
        self._last_user_activity_ts: float = 0.0
        self._ai_guard_stack: list[Tuple[bool, Optional[Tuple[int, int]]]] = []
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
        """保留兼容接口：仅记录预期坐标（鼠标移动自动接管已于 2026-12-24 永久移除）。"""
        _ = grace_seconds
        with self._lock:
            self._ai_expected_pos = (int(x), int(y))
            self._last_pos = (int(x), int(y))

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
        """包裹 AI 键鼠操作区间。

        [2026-12-24 永久移除记录]
        鼠标移动/拖拽走廊接管检测已永久移除；本 guard 仅在 `is_keyboard_action=True` 时
        短暂抑制 Esc 自触发（防止 AI 自己执行 press("esc") 时触发暂停）。
        AI 执行鼠标点击/拖拽/滚动期间，`Esc` 仍保持 0 延迟随时可暂停。
        """
        _ = corridor_start
        target_end = corridor_end if corridor_end is not None else expected_pos
        kb_flag = bool(is_keyboard_action)
        with self._lock:
            self._ai_guard_stack.append((self._ai_keyboard_action, self._ai_expected_pos))
            self._ai_busy_depth += 1
            if kb_flag:
                self._ai_kb_busy_depth += 1
            self._ai_keyboard_action = kb_flag
            if target_end is not None:
                self._ai_expected_pos = (int(target_end[0]), int(target_end[1]))
            else:
                self._ai_expected_pos = None
        try:
            yield
        finally:
            with self._lock:
                self._ai_busy_depth = max(0, self._ai_busy_depth - 1)
                if kb_flag:
                    self._ai_kb_busy_depth = max(0, self._ai_kb_busy_depth - 1)
                    kb_grace = min(max(0.0, float(grace_seconds)), 0.15)
                    if kb_grace > 0.0:
                        self._ai_kb_grace_until = max(self._ai_kb_grace_until, time.monotonic() + kb_grace)
                if self._ai_busy_depth > 0 and self._ai_guard_stack:
                    prev_kb, prev_exp = self._ai_guard_stack.pop()
                    self._ai_keyboard_action = prev_kb
                    self._ai_expected_pos = prev_exp
                elif self._ai_busy_depth == 0:
                    self._ai_guard_stack.clear()
                    self._ai_keyboard_action = False
                    if kb_flag or target_end is None:
                        self._ai_expected_pos = None
                if target_end is not None:
                    self._last_pos = (int(target_end[0]), int(target_end[1]))

    def poll_once(self, expected_generation: Optional[int] = None) -> Optional[str]:
        """单次 Esc 按键轮询。

        [2026-12-24 永久移除记录]
        已永久移除鼠标位移、拖拽偏离与任意按键自动接管检测；仅检测用户按下 Esc 键。
        当传入 expected_generation 时，若期间监听已停止或重启（generation 变更），
        旧工作线程返回的结果将被直接丢弃，绝不污染新监听状态或误关新监听。
        """
        t0 = time.monotonic()
        with self._lock:
            if expected_generation is not None and (
                not self._running or self._generation != expected_generation
            ):
                return None
            ai_kb_suppressed = (self._ai_kb_busy_depth > 0) or (t0 < self._ai_kb_grace_until)

        if ai_kb_suppressed:
            return None

        esc_down = bool(self._esc_pressed_fn())

        def _is_stale() -> bool:
            return expected_generation is not None and (
                not self._running or self._generation != expected_generation
            )

        with self._lock:
            if _is_stale():
                return None
            if not esc_down:
                self._esc_was_down = False
                return None
            # 上升沿去抖：按住 Esc 不放不重复刷触发
            if self._esc_was_down:
                return None
            now = time.monotonic()
            if self._ai_kb_busy_depth > 0 or now < self._ai_kb_grace_until:
                return None
            self._esc_was_down = True
            self._last_user_activity_ts = now
            pause_mode = self._pause_on_trigger

        if not pause_mode:
            return (
                "esc_pressed"
                if self._notify_non_pausing("esc_pressed", expected_generation=expected_generation, t0=t0)
                else None
            )
        if self._trigger("esc_pressed", expected_generation=expected_generation, t0=t0):
            return "esc_pressed"
        return None

    def _notify_non_pausing(
        self,
        reason: str,
        *,
        expected_generation: Optional[int] = None,
        t0: Optional[float] = None,
        debounce_s: float = 0.25,
    ) -> bool:
        """非暂停模式下保留监听运行，带防抖地触发释放与回调。"""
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
            logger.warning("[_notify_non_pausing] 释放键鼠回调失败: %s", _exc)
        with self._lock:
            if not self._running or self._generation != trigger_gen:
                return False
        try:
            self._on_takeover(reason)
        except Exception as e:
            logger.warning(f"[SkydiveTakeover] 非暂停回调异常: {e}")
        return True

    def _trigger(
        self,
        reason: str,
        *,
        expected_generation: Optional[int] = None,
        t0: Optional[float] = None,
    ) -> bool:
        now = time.monotonic()
        with self._lock:
            if expected_generation is not None and (
                not self._running or self._generation != expected_generation
            ):
                return False
            # 推进 generation 并挂起本代监听，避免旧线程结果关闭重启后的新监听或重复刷屏
            self._generation += 1
            trigger_gen = self._generation
            self._running = False
            self._triggered_count += 1
            if t0 is not None:
                self._last_takeover_latency_ms = (now - t0) * 1000.0
            task = self._task
            loop = self._loop_ref
            self._task = None
        logger.info(f"[SkydiveTakeover] 检测到 Esc 暂停 ({reason})，立即暂停并释放键鼠")
        self._stop_event_tap()
        if task is not None and not task.done():
            try:
                cur = asyncio.current_task()
                if task is not cur:
                    task.cancel()
            except RuntimeError:
                if loop is not None and loop.is_running():
                    try:
                        loop.call_soon_threadsafe(task.cancel)
                    except RuntimeError:
                        pass
        try:
            self._release_fn()
        except Exception as _exc:
            logger.warning("[_trigger] 释放键鼠回调失败: %s", _exc)
        # P0 第二处竞态防护：若在 _release_fn() 释放键鼠期间调用方已 stop/start 重启监听，
        # generation 已变化，旧回调必须立即放弃，绝不能暂停重启后的新会话
        with self._lock:
            if self._generation != trigger_gen:
                logger.debug(
                    f"[SkydiveTakeover] 释放键鼠期间监听已变更 (trigger_gen={trigger_gen}, cur={self._generation})，丢弃旧回调"
                )
                return False
        try:
            self._on_takeover(reason)
        except Exception as e:
            logger.warning(f"[SkydiveTakeover] Esc 暂停回调异常: {e}")
        return True

    def handle_event_tap(
        self,
        event_kind: str,
        user_data: int,
        *,
        expected_generation: Optional[int] = None,
    ) -> Optional[str]:
        """处理原生 Quartz EventTap 事件：仅响应非 AI 发起的 Esc 按键，永久忽略鼠标与其它按键。"""
        if str(event_kind or "").strip().lower() != "esc":
            return None
        if int(user_data) == _AI_EVENT_USER_DATA_TAG:
            return None
        t0 = time.monotonic()
        with self._lock:
            if expected_generation is not None and (
                not self._running or self._generation != expected_generation
            ):
                return None
            if self._ai_kb_busy_depth > 0 or t0 < self._ai_kb_grace_until:
                return None
            self._last_user_activity_ts = t0
            pause_mode = self._pause_on_trigger
        if not pause_mode:
            if self._notify_non_pausing("esc_pressed", expected_generation=expected_generation, t0=t0):
                return "esc_pressed"
            return None
        if self._trigger("esc_pressed", expected_generation=expected_generation, t0=t0):
            return "esc_pressed"
        return None

    def _stop_event_tap(self) -> None:
        with self._lock:
            rl = self._tap_run_loop
            self._tap_run_loop = None
            self._tap_enabled = False
        if rl is not None:
            try:
                import Quartz  # type: ignore

                Quartz.CFRunLoopStop(rl)
            except Exception as _exc:
                logger.debug("[_stop_event_tap] 停止 EventTap RunLoop 跳过: %s", _exc)

    def _run_macos_event_tap(self, gen: int) -> None:
        """macOS 原生 Quartz EventTap：仅监听 Esc 键按下（kVK_Escape=53），绝不拦截鼠标或其它按键。"""
        import os
        import queue as _queue

        if sys.platform != "darwin" or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        try:
            import Quartz  # type: ignore
        except Exception as _exc:
            logger.debug("[_run_macos_event_tap] 导入 Quartz 失败，跳过 EventTap: %s", _exc)
            return

        # 2026-12-24 永久移除鼠标/修饰键监听：仅注册 kCGEventKeyDown 并严格过滤 keycode == 53 (Esc)
        mask = Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown)
        tap_ref = {"tap": None}
        ev_q: "_queue.Queue[Optional[Tuple[str, int]]]" = _queue.Queue(maxsize=32)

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
            if event_type != Quartz.kCGEventKeyDown:
                return event
            try:
                keycode = int(
                    Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode)
                )
            except Exception:
                return event
            if keycode != _MACOS_VK_ESCAPE:
                return event
            try:
                if int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventAutorepeat)) != 0:
                    return event
            except (TypeError, ValueError, AttributeError, RuntimeError) as _exc:
                logger.debug("[UserTakeoverMonitor] 读取按键自动重复标志跳过: %s", _exc)
            try:
                user_data = int(
                    Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUserData)
                )
            except Exception:
                # 无法读取 user_data 时忽略该事件，避免误触
                return event
            if user_data == _AI_EVENT_USER_DATA_TAG:
                return event
            with self._lock:
                if not self._running or self._generation != gen:
                    return event
                now = time.monotonic()
                if self._ai_kb_busy_depth > 0 or now < self._ai_kb_grace_until:
                    return event
            try:
                ev_q.put_nowait(("esc", user_data))
            except _queue.Full:
                logger.debug("[_run_macos_event_tap] Esc 事件队列已满，丢弃重复事件")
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
            logger.debug("[_run_macos_event_tap] 创建 Esc EventTap 失败，回退轮询: %s", _exc)
            return
        if tap is None:
            logger.debug("[_run_macos_event_tap] 未获 EventTap 权限，继续使用 Esc 轮询监听")
            return

        def _tap_consumer() -> None:
            while True:
                item = ev_q.get()
                if item is None:
                    break
                kind, udata = item
                try:
                    self.handle_event_tap(kind, udata, expected_generation=gen)
                except Exception as _exc:
                    logger.debug("[_tap_consumer] 处理 Esc 事件失败: %s", _exc)

        consumer = threading.Thread(target=_tap_consumer, daemon=True, name="skydive-esc-consumer")
        consumer.start()
        self._tap_worker_thread = consumer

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
            logger.debug("[_run_macos_event_tap] Esc EventTap RunLoop 退出: %s", _exc)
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
                try:
                    ev_q.get_nowait()
                    ev_q.put_nowait(None)
                except (_queue.Empty, _queue.Full, RuntimeError) as _exc:
                    logger.debug("[UserTakeoverMonitor] 停机唤醒哨兵队列跳过: %s", _exc)
            with self._lock:
                if self._generation == gen:
                    self._tap_run_loop = None
                    self._tap_enabled = False

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._generation += 1
            gen = self._generation
            self._running = True
            self._esc_was_down = False
            self._last_pos = None
        if sys.platform == "darwin":
            import os

            if not os.environ.get("PYTEST_CURRENT_TEST"):
                t = threading.Thread(
                    target=self._run_macos_event_tap,
                    args=(gen,),
                    name="skydive-esc-event-tap",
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
                # 将 Quartz/OS Esc 状态查询放到工作线程，并携带 generation 防止旧线程干扰重启后的新监听
                await asyncio.to_thread(self.poll_once, gen)
            except asyncio.CancelledError:
                raise
            except Exception as _exc:
                logger.warning("[_loop] Esc 暂停轮询异常: %s", _exc)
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
