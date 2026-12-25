"""桌面活跃窗口与进程/Bundle ID 检测器（由 Skydive 2.0 独占使用）。

Windows: pywin32 (GetForegroundWindow + psutil)
macOS: Quartz (CGWindowListCopyWindowInfo) + AppKit (NSRunningApplication)
"""
from __future__ import annotations

import platform
from typing import Any, Dict, List, Optional

from utils.logger import setup_logger

logger = setup_logger("desktop_pet_window_detector")


class WindowDetector:
    """窗口状态检测器 — 查询前台窗口标题、应用名与 Bundle/进程身份。"""

    def __init__(self):
        self._platform = platform.system()
        self._last_window: Optional[str] = None
        self._last_app: Optional[str] = None
        self._backend = None
        self._detect_count = 0

    def _init_backend(self) -> None:
        if self._platform == "Windows":
            try:
                import win32gui  # noqa: F401
                self._backend = "win32"
            except ImportError:
                logger.debug("pywin32 不可用")
        elif self._platform == "Darwin":
            try:
                from Quartz import CGWindowListCopyWindowInfo  # noqa: F401
                self._backend = "quartz"
            except ImportError:
                logger.debug("Quartz 不可用")

    def is_available(self) -> bool:
        if self._backend is None:
            self._init_backend()
        return self._backend is not None

    @property
    def detector_type(self) -> str:
        return "window"

    def detect(
        self,
        roi_image: Any = None,
        roi_name: str = "",
        context: Optional[Dict[str, Any]] = None,
    ) -> List[Any]:
        """检测窗口状态变化（兼容历史接口，返回 PerceptionEvent 列表）。"""
        if self._backend is None:
            self._init_backend()
        if not self.is_available():
            return []

        window_title, app_name = self._get_active_window()
        if window_title is None:
            return []

        self._detect_count += 1
        if window_title == self._last_window and app_name == self._last_app:
            return []

        from modules.perception.events.types import PerceptionEvent, PerceptionEventType

        event = PerceptionEvent(
            event_type=PerceptionEventType.SCREEN_WINDOW,
            source="window",
            importance=0.5,
            payload={
                "window_title": window_title or "",
                "app_name": app_name or "",
                "prev_window": self._last_window or "",
                "prev_app": self._last_app or "",
            },
        )
        self._last_window = window_title
        self._last_app = app_name
        return [event]

    def _get_active_window(self):
        if self._backend is None:
            self._init_backend()
        try:
            if self._backend == "win32":
                return self._get_window_win32()
            if self._backend == "quartz":
                return self._get_window_quartz()
        except Exception as e:
            logger.warning(f"获取窗口信息失败: {type(e).__name__}: {e}")
        return None, None

    @staticmethod
    def _get_window_win32():
        import psutil
        import win32gui
        import win32process

        hwnd = win32gui.GetForegroundWindow()
        title = win32gui.GetWindowText(hwnd)
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        try:
            app = psutil.Process(pid).name()
        except Exception:
            app = ""
        return title, app

    @staticmethod
    def _get_window_quartz():
        from Quartz import (
            CGWindowListCopyWindowInfo,
            kCGNullWindowID,
            kCGWindowListOptionOnScreenOnly,
        )

        all_windows = CGWindowListCopyWindowInfo(
            kCGWindowListOptionOnScreenOnly, kCGNullWindowID
        )
        if not all_windows:
            return None, None

        for w in all_windows:
            if w.get("kCGWindowLayer", 0) == 0:
                app_name = w.get("kCGWindowOwnerName", "") or ""
                window_title = w.get("kCGWindowName", "") or ""
                return window_title or app_name, app_name

        return None, None

    def get_active_window_with_identity(self):
        """获取当前活跃窗口及进程/Bundle ID 身份：(window_title, app_name, bundle_or_proc)。"""
        if self._backend is None:
            self._init_backend()
        try:
            if self._backend == "win32":
                import psutil
                import win32gui
                import win32process

                hwnd = win32gui.GetForegroundWindow()
                title = win32gui.GetWindowText(hwnd)
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                app = ""
                identity = ""
                try:
                    proc = psutil.Process(pid)
                    app = proc.name()
                    identity = proc.exe() or app
                except (psutil.Error, OSError, ValueError) as _exc:
                    logger.debug("[get_active_window_with_identity] psutil 查询进程信息失败: %s", _exc)
                return title, app, identity or None
            if self._backend == "quartz":
                from Quartz import (
                    CGWindowListCopyWindowInfo,
                    kCGNullWindowID,
                    kCGWindowListOptionOnScreenOnly,
                )

                all_windows = CGWindowListCopyWindowInfo(
                    kCGWindowListOptionOnScreenOnly, kCGNullWindowID
                )
                if not all_windows:
                    return None, None, None
                for w in all_windows:
                    if w.get("kCGWindowLayer", 0) == 0:
                        app_name = w.get("kCGWindowOwnerName", "") or ""
                        window_title = w.get("kCGWindowName", "") or ""
                        pid = w.get("kCGWindowOwnerPID")
                        identity = None
                        pid_int = 0
                        if pid is not None and not isinstance(pid, bool):
                            try:
                                pid_int = int(pid)
                            except (TypeError, ValueError):
                                pid_int = 0
                        if pid_int > 0:
                            try:
                                from AppKit import NSRunningApplication

                                running = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid_int)
                                if running is not None:
                                    bid = running.bundleIdentifier()
                                    if bid:
                                        identity = str(bid)
                            except (ImportError, AttributeError, ValueError, RuntimeError) as _exc:
                                logger.debug("[get_active_window_with_identity] AppKit 查询 bundleIdentifier 失败: %s", _exc)
                            if not identity:
                                try:
                                    import psutil

                                    identity = psutil.Process(pid_int).name()
                                except (ImportError, OSError, ValueError, RuntimeError) as _exc:
                                    logger.debug("[get_active_window_with_identity] psutil 回退查询进程名失败: %s", _exc)
                                except Exception as _exc:
                                    if type(_exc).__module__.startswith("psutil"):
                                        logger.debug("[get_active_window_with_identity] psutil 回退查询进程名失败: %s", _exc)
                                    else:
                                        raise
                        return window_title or app_name, app_name, identity
        except Exception as e:
            logger.debug(f"获取窗口身份信息失败: {type(e).__name__}: {e}")
        return None, None, None

    def reset(self) -> None:
        self._last_window = None
        self._last_app = None
