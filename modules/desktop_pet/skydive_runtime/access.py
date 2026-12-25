"""Skydive 桌面操控权限与安全前置校验。"""
from __future__ import annotations


class DiveError(Exception):
    """可以安全地展示给用户的错误，不带截图、模型原文或凭据。"""


def check_access(engine) -> None:
    """校验桌宠开关、工具白名单、屏幕理解工具与敏感凭据录入态。"""
    from infra.local_session import entering_credentials, has_active_screen_lease

    if entering_credentials():
        raise DiveError("正在录入敏感配置，请稍后再试")
    if has_active_screen_lease():
        raise DiveError("私聊观察窗口屏幕保护期内已暂停桌面操作，请关闭观察窗口后再试")
    from infra.tool_manager.tool_registry import ToolRegistry

    cfg = engine.config
    if not engine.enabled or not cfg.get("tools_enabled", True):
        raise DiveError("请先开启桌宠和工具调用")
    if not ToolRegistry.is_tool_enabled("understand_screen"):
        raise DiveError("屏幕理解工具已停用")
    if cfg.get("tools_whitelist") and "understand_screen" not in cfg["tools_whitelist"]:
        raise DiveError("请在桌宠工具列表中勾选 understand_screen")
