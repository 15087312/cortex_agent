"""Skydive 2.0 多通道执行器：真实键鼠（physical）、系统后台控件（accessibility）、浏览器后台（browser）。"""
from modules.desktop_pet.skydive_runtime.executors.accessibility import AccessibilityExecutor
from modules.desktop_pet.skydive_runtime.executors.browser import BrowserExecutor
from modules.desktop_pet.skydive_runtime.executors.physical import PhysicalExecutor

__all__ = [
    "AccessibilityExecutor",
    "BrowserExecutor",
    "PhysicalExecutor",
]
