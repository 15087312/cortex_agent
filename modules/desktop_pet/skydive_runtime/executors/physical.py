"""真实键鼠执行器（Drive 模式）。

在复用现有 `modules/desktop_pet/skydive.execute` 强类型与工具权限校验基础上，增加：
- `UserTakeoverMonitor.ai_action_guard()` 协作：避免 AI 自身移动误触发接管，同时一旦用户抢鼠标立即中止并释放按键；
- 可配置移动速度 `move_duration`；
- 执行前再次核对当前窗口与取消标志。
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
from typing import Any, Callable, Dict, Optional, Tuple

from PIL import Image

from modules.desktop_pet.skydive_runtime.access import DiveError
from modules.desktop_pet.skydive_runtime.primitives import Frame, _DECISION, execute as legacy_execute
from modules.desktop_pet.skydive_runtime.planner import SAFE_HOTKEYS
from modules.desktop_pet.skydive_runtime.scheduler import ExecutionResult, ScheduledAction
from modules.desktop_pet.skydive_runtime.takeover import UserTakeoverMonitor, release_held_inputs


def _focus_app_sync(app_name: str) -> None:
    """激活/切换到目标桌面应用（支持 macOS open -a 与 Windows/Linux 回退，严禁 shell=True）。"""
    clean = (app_name or "").strip()
    if not clean:
        raise DiveError("应用名称为空")
    if sys.platform == "darwin":
        proc = subprocess.run(["open", "-a", clean], capture_output=True, text=True, timeout=5.0)
        if proc.returncode != 0:
            raise DiveError(f"无法打开或切换到应用「{clean}」，请确认应用已安装")
        return
    if sys.platform == "win32":
        import pygetwindow as gw  # type: ignore

        wins = [w for w in gw.getAllWindows() if clean.lower() in (w.title or "").lower()]
        if not wins:
            raise DiveError(f"未找到包含「{clean}」的窗口")
        wins[0].activate()
        return
    raise DiveError(f"当前平台暂不支持自动切换应用「{clean}」")


def _execute_safe_hotkey_sync(keys: Tuple[str, ...], cancelled: Callable[[], bool]) -> None:
    """执行白名单内的导航/编辑安全快捷键（已由调用方完成权限与接管防护）。"""
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.output_system.input_controller import input_controller

    if keys not in SAFE_HOTKEYS:
        raise DiveError(f"快捷键 {'+'.join(keys)} 不在安全白名单内")
    if not ToolRegistry.is_tool_enabled("keyboard_press"):
        raise DiveError("键盘操作工具已停用")
    status = input_controller.get_status()
    if status["paused"] or not status["controller_available"]:
        raise DiveError("键鼠控制不可用，请检查暂停状态和 PyAutoGUI 安装")
    if sys.platform == "darwin":
        from Quartz import CGPreflightPostEventAccess

        if not CGPreflightPostEventAccess():
            raise DiveError("请在系统设置中授予辅助功能权限")
    if cancelled():
        raise DiveError("会话已停止")
    ok = input_controller.hotkey(*keys)
    if not ok:
        raise DiveError("快捷键执行失败，请检查辅助功能权限")


class PhysicalExecutor:
    """真实键鼠执行器（带接管防护与安全释放）。"""

    def __init__(
        self,
        *,
        takeover_monitor: Optional[UserTakeoverMonitor] = None,
        move_duration: float = 0.15,
        execute_fn: Optional[Callable[[Frame, Any, Callable[[], bool]], None]] = None,
        focus_app_fn: Optional[Callable[[str], None]] = None,
        hotkey_fn: Optional[Callable[[Tuple[str, ...], Callable[[], bool]], None]] = None,
    ):
        self._takeover = takeover_monitor
        self.move_duration = max(0.0, float(move_duration))
        self._execute_fn = execute_fn or legacy_execute
        self._focus_app_fn = focus_app_fn or _focus_app_sync
        self._hotkey_fn = hotkey_fn or _execute_safe_hotkey_sync

    async def execute(
        self,
        item: ScheduledAction,
        *,
        image: Image.Image,
        window: Tuple[Optional[str], Optional[str]],
        cancelled: Callable[[], bool],
    ) -> ExecutionResult:
        if cancelled():
            return ExecutionResult(ok=False, status="cancelled", executor="physical", message="执行前已取消")

        # Skydive 2.x 跨窗口操作：激活目标应用
        if item.action == "focus_app":
            target_app = str(item.params.get("app") or "").strip()
            if not target_app:
                return ExecutionResult(ok=False, status="failed", executor="physical", message="缺少目标应用名称")
            try:
                await asyncio.to_thread(self._focus_app_fn, target_app)
                return ExecutionResult(ok=True, status="executed", executor="physical", message=f"已切换到应用「{target_app}」")
            except Exception as e:
                return ExecutionResult(ok=False, status="failed", executor="physical", message=str(e))

        # Skydive 2.x 安全导航/编辑快捷键
        if item.action == "hotkey":
            raw_keys = item.params.get("keys") or []
            norm_keys = tuple(str(k).strip().lower() for k in raw_keys if str(k).strip())
            if norm_keys not in SAFE_HOTKEYS:
                return ExecutionResult(
                    ok=False,
                    status="rejected",
                    executor="physical",
                    message=f"快捷键 {'+'.join(norm_keys)} 不在安全白名单内",
                )

            def _run_hotkey() -> None:
                if self._takeover is not None:
                    with self._takeover.ai_action_guard(is_keyboard_action=True):
                        self._hotkey_fn(norm_keys, cancelled)
                else:
                    self._hotkey_fn(norm_keys, cancelled)

            try:
                await asyncio.to_thread(_run_hotkey)
                return ExecutionResult(ok=True, status="executed", executor="physical", message=f"已执行快捷键 {'+'.join(norm_keys)}")
            except Exception as e:
                release_held_inputs()
                return ExecutionResult(ok=False, status="failed", executor="physical", message=str(e))

        payload: Dict[str, Any] = {"action": item.action, "reason": item.reason or "skydive action"}
        payload.update(item.params)
        try:
            decision = _DECISION.validate_python(payload)
        except Exception as e:
            return ExecutionResult(ok=False, status="failed", executor="physical", message=f"动作参数无效: {e}")

        # C2：Skydive 2.x 内部统一使用 (app, title)，调用 V1 legacy_execute 前还原为 WindowDetector 原生 (title, app)
        if len(window) >= 2:
            v1_window: Tuple[Optional[str], Optional[str]] = (window[1], window[0])
        else:
            v1_window = window
        frame = Frame(image=image, window=v1_window)
        expected_pos = None
        corridor_start = None
        corridor_end = None
        if "screen_x" in item.metadata and "screen_y" in item.metadata and item.metadata["screen_x"] is not None:
            expected_pos = (int(item.metadata["screen_x"]), int(item.metadata["screen_y"]))
        elif "x" in item.params and "y" in item.params:
            expected_pos = (int(item.params["x"]), int(item.params["y"]))

        if (
            item.action == "drag"
            and expected_pos is not None
            and item.metadata.get("screen_end_x") is not None
            and item.metadata.get("screen_end_y") is not None
        ):
            corridor_start = expected_pos
            corridor_end = (int(item.metadata["screen_end_x"]), int(item.metadata["screen_end_y"]))

        is_kb = item.action in ("type", "press")

        def _run_sync() -> None:
            if self._takeover is not None:
                with self._takeover.ai_action_guard(
                    expected_pos=expected_pos,
                    is_keyboard_action=is_kb,
                    corridor_start=corridor_start,
                    corridor_end=corridor_end,
                ):
                    self._execute_fn(frame, decision, cancelled)
            else:
                self._execute_fn(frame, decision, cancelled)

        try:
            await asyncio.to_thread(_run_sync)
            return ExecutionResult(ok=True, status="executed", executor="physical", message=item.reason or "物理键鼠执行完成")
        except Exception as e:
            release_held_inputs()
            return ExecutionResult(ok=False, status="failed", executor="physical", message=str(e))
