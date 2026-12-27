"""真实键鼠执行器（Drive 模式）。

在复用现有 `modules/desktop_pet/skydive_runtime/primitives.execute` 强类型与工具权限校验基础上，增加：
- `UserTakeoverMonitor.ai_action_guard()` 协作：AI 执行键盘动作期间短暂抑制 Esc 自触发（鼠标/任意键盘自动暂停已于 2026-12-24 永久移除，仅保留按 Esc 暂停）；
- 可配置移动速度 `move_duration`；
- 执行前再次核对当前窗口与取消标志。
"""
from __future__ import annotations

import asyncio
import sys
from typing import Any, Callable, Dict, Optional, Tuple

from PIL import Image

from modules.desktop_pet.skydive_runtime.access import DiveError
from modules.desktop_pet.skydive_runtime.primitives import Frame, _DECISION, _input_permission_hint, execute as legacy_execute
from modules.desktop_pet.skydive_runtime.planner import SAFE_HOTKEYS
from modules.desktop_pet.skydive_runtime.scheduler import ExecutionResult, ScheduledAction
from modules.desktop_pet.skydive_runtime.takeover import UserTakeoverMonitor, release_held_inputs

_WIN_COMMAND_TO_CTRL_KEYS = frozenset({"l", "t", "w", "f", "r", "c", "v", "a", "z"})


def normalize_hotkey_for_platform(
    keys: Tuple[str, ...],
    platform: Optional[str] = None,
) -> Tuple[str, ...]:
    """将模型沿用 macOS 示例输出的 command 组合键在 Windows 上安全映射到对应快捷键。"""
    plat = platform or sys.platform
    norm = tuple(str(k).strip().lower() for k in keys if str(k).strip())
    if plat != "win32" or not norm or norm[0] != "command":
        return norm
    if norm == ("command", "space"):
        return ("win", "s")
    if norm == ("command", "tab"):
        return ("alt", "tab")
    if len(norm) == 2 and norm[1] in _WIN_COMMAND_TO_CTRL_KEYS:
        return ("ctrl", norm[1])
    if norm in (("command", "shift", "t"), ("command", "shift", "z")):
        return ("ctrl", "shift", norm[2])
    return norm


def _execute_safe_hotkey_sync(keys: Tuple[str, ...], cancelled: Callable[[], bool]) -> None:
    """执行白名单内的导航/编辑安全快捷键（已由调用方完成权限与接管防护）。"""
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.output_system.input_controller import input_controller

    if keys not in SAFE_HOTKEYS:
        raise DiveError(f"快捷键 {'+'.join(keys)} 不在安全白名单内")
    effective_keys = normalize_hotkey_for_platform(keys)
    if effective_keys not in SAFE_HOTKEYS:
        raise DiveError(f"快捷键 {'+'.join(effective_keys)} 不在安全白名单内")
    if not ToolRegistry.is_tool_enabled("keyboard_press"):
        raise DiveError("键盘操作工具已停用")
    status = input_controller.get_status()
    if status["paused"] or not status["controller_available"]:
        raise DiveError("键鼠控制不可用，请检查暂停状态和 PyAutoGUI 安装")
    if sys.platform == "darwin":
        import os
        from Quartz import CGPreflightPostEventAccess

        if not CGPreflightPostEventAccess():
            if not os.environ.get("PYTEST_CURRENT_TEST"):
                try:
                    from modules.management.system_permissions import guide_accessibility_permission

                    info = guide_accessibility_permission(open_settings=True, prompt_system=False)
                    raise DiveError(info.get("message") or "请在系统设置中授予辅助功能权限")
                except DiveError:
                    raise
                except (ImportError, OSError, RuntimeError, AttributeError) as _exc:
                    import logging as _logging
                    _logging.getLogger(__name__).debug("[PhysicalExecutor] 辅助功能权限引导跳过: %s", _exc)
            raise DiveError("请在系统设置中授予辅助功能权限")
    if cancelled():
        raise DiveError("会话已停止")
    ok = input_controller.hotkey(*effective_keys)
    if not ok:
        raise DiveError(f"快捷键执行失败，{_input_permission_hint()}")


class PhysicalExecutor:
    """真实键鼠执行器（带接管防护与安全释放）。"""

    def __init__(
        self,
        *,
        takeover_monitor: Optional[UserTakeoverMonitor] = None,
        move_duration: float = 0.15,
        execute_fn: Optional[Callable[[Frame, Any, Callable[[], bool]], None]] = None,
        hotkey_fn: Optional[Callable[[Tuple[str, ...], Callable[[], bool]], None]] = None,
    ):
        self._takeover = takeover_monitor
        self.move_duration = max(0.0, float(move_duration))
        self._execute_fn = execute_fn or legacy_execute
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
            display_keys = normalize_hotkey_for_platform(norm_keys)

            def _run_hotkey() -> None:
                if self._takeover is not None:
                    with self._takeover.ai_action_guard(is_keyboard_action=True):
                        self._hotkey_fn(norm_keys, cancelled)
                else:
                    self._hotkey_fn(norm_keys, cancelled)

            try:
                await asyncio.to_thread(_run_hotkey)
                return ExecutionResult(ok=True, status="executed", executor="physical", message=f"已执行快捷键 {'+'.join(display_keys)}")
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
        def _safe_int_point(vx: Any, vy: Any) -> Optional[Tuple[int, int]]:
            import math as _math
            if isinstance(vx, bool) or isinstance(vy, bool) or vx is None or vy is None:
                return None
            try:
                fx, fy = float(vx), float(vy)
            except (TypeError, ValueError):
                return None
            if not (_math.isfinite(fx) and _math.isfinite(fy)):
                return None
            return (int(fx), int(fy))

        expected_pos = None
        corridor_start = None
        corridor_end = None
        if "screen_x" in item.metadata and "screen_y" in item.metadata and item.metadata["screen_x"] is not None:
            expected_pos = _safe_int_point(item.metadata["screen_x"], item.metadata["screen_y"])
        elif "x" in item.params and "y" in item.params:
            expected_pos = _safe_int_point(item.params["x"], item.params["y"])

        if (
            item.action == "drag"
            and expected_pos is not None
            and item.metadata.get("screen_end_x") is not None
            and item.metadata.get("screen_end_y") is not None
        ):
            corridor_start = expected_pos
            corridor_end = _safe_int_point(item.metadata["screen_end_x"], item.metadata["screen_end_y"])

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
