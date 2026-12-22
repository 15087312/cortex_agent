"""Skydive 2.0 实时桌面助手运行态包。

采用并发架构：实时语音、双路视觉（dsh-see-now 观察通路 + 高清精确操作通路）、
快慢模型规划、动作调度与取消、用户键鼠接管、后台控件执行全部由统一会话管理器协调。
"""
from modules.desktop_pet.skydive_runtime.access import DiveError, check_access
from modules.desktop_pet.skydive_runtime.coords import CoordinateMapper, DesktopRect
from modules.desktop_pet.skydive_runtime.session import (
    AuditEntry,
    ControlMode,
    OverlayCommand,
    SessionState,
    SkydiveSession,
    SkydiveSessionManager,
    get_session_manager,
)

__all__ = [
    "AuditEntry",
    "ControlMode",
    "CoordinateMapper",
    "DesktopRect",
    "DiveError",
    "OverlayCommand",
    "SessionState",
    "SkydiveSession",
    "SkydiveSessionManager",
    "check_access",
    "get_session_manager",
]
