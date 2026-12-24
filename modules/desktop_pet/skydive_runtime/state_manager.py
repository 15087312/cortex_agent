"""Skydive 实时状态管理器（RealTimeStateManager）。

统一维护当前桌面窗口焦点、视觉帧时间戳与时效性、焦点世代及用户键鼠活动状态，
为动作前焦点/过期帧校验（focus guard）提供低延迟、可测试的单一状态源。
"""
from __future__ import annotations

import time
from typing import Any, Dict, Optional, Tuple


def _window_has_identity(window: Optional[Tuple[Optional[str], ...]]) -> bool:
    if not window:
        return False
    return bool((len(window) >= 1 and window[0]) or (len(window) >= 2 and window[1]))


def _window_key(window: Optional[Tuple[Optional[str], ...]]) -> Tuple[str, ...]:
    if not window:
        return ()
    return tuple(str(x or "") for x in window)


class RealTimeStateManager:
    """维护实时桌面状态快照并执行动作前窗口/焦点/帧新鲜度校验。"""

    def __init__(self, *, max_frame_age_ms: float = 350.0) -> None:
        self.max_frame_age_ms = max(50.0, float(max_frame_age_ms))
        self.window: Tuple[Optional[str], ...] = (None, None)
        self.image_size: Tuple[int, int] = (0, 0)
        self.frame_ts: float = 0.0
        self.frame_seq: int = 0
        self.focus_generation: int = 0
        self.last_user_activity_ts: float = 0.0
        self.last_user_activity_reason: str = ""

    def update_frame(
        self,
        window: Optional[Tuple[Optional[str], ...]],
        image_size: Tuple[int, int],
        frame_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """更新最新视觉帧元数据；窗口变化时递增 focus_generation。"""
        norm_win = tuple(window) if window else (None, None)
        if _window_has_identity(norm_win) and _window_key(norm_win) != _window_key(self.window):
            self.focus_generation += 1
        self.window = norm_win
        self.image_size = (int(image_size[0]), int(image_size[1]))
        self.frame_ts = float(frame_ts if frame_ts is not None else time.time())
        self.frame_seq += 1
        return self.snapshot()

    def mark_user_activity(self, reason: str = "input", *, ts: Optional[float] = None) -> None:
        """记录最近一次用户键鼠接管/活动事件。"""
        self.last_user_activity_ts = float(ts if ts is not None else time.time())
        self.last_user_activity_reason = str(reason or "input")

    def frame_age_ms(self, *, now: Optional[float] = None) -> Optional[float]:
        if self.frame_ts <= 0.0:
            return None
        cur = float(now if now is not None else time.time())
        return max(0.0, (cur - self.frame_ts) * 1000.0)

    def is_frame_stale(
        self,
        *,
        frame_ts: Optional[float] = None,
        now: Optional[float] = None,
    ) -> bool:
        import math as _math

        ts = self.frame_ts if frame_ts is None else float(frame_ts)
        if not _math.isfinite(ts):
            return True
        if ts <= 0.0:
            return False
        cur = float(now if now is not None else time.time())
        if not _math.isfinite(cur):
            return True
        return ((cur - ts) * 1000.0) > self.max_frame_age_ms

    def snapshot(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        cur = float(now if now is not None else time.time())
        age_ms = self.frame_age_ms(now=cur)
        return {
            "window": list(self.window),
            "image_size": list(self.image_size),
            "frame_ts": self.frame_ts,
            "frame_seq": self.frame_seq,
            "frame_age_ms": round(age_ms, 1) if age_ms is not None else None,
            "is_stale": bool(age_ms is not None and age_ms > self.max_frame_age_ms),
            "max_frame_age_ms": self.max_frame_age_ms,
            "focus_generation": self.focus_generation,
            "last_user_activity_ts": self.last_user_activity_ts,
            "last_user_activity_reason": self.last_user_activity_reason,
        }

    def validate_pre_action(
        self,
        *,
        expected_window: Optional[Tuple[Optional[str], ...]] = None,
        expected_focus_gen: Optional[int] = None,
        current_window: Optional[Tuple[Optional[str], ...]] = None,
        frame_ts: Optional[float] = None,
        allow_focus_change: bool = False,
        now: Optional[float] = None,
    ) -> Tuple[bool, str, str]:
        """动作执行前校验窗口焦点与视觉帧新鲜度。

        返回 (ok, code, reason)，code 取值: "ok" | "FOCUS_CHANGED" | "FRAME_STALE"。
        """
        if not allow_focus_change:
            if _window_has_identity(expected_window):
                if not _window_has_identity(current_window):
                    return (
                        False,
                        "FOCUS_UNKNOWN",
                        f"无法确认当前前台窗口身份（期望 {expected_window}），已 fail-closed 取消动作",
                    )
                if _window_key(current_window) != _window_key(expected_window):
                    return (
                        False,
                        "FOCUS_CHANGED",
                        f"前台窗口已从 {expected_window} 切换为 {current_window}，已取消动作",
                    )
            if expected_focus_gen is not None and int(expected_focus_gen) != self.focus_generation:
                return (
                    False,
                    "FOCUS_CHANGED",
                    f"窗口焦点世代已变化 ({expected_focus_gen} -> {self.focus_generation})，已取消动作",
                )

        ts = self.frame_ts if frame_ts is None else float(frame_ts)
        if ts > 0.0 or (ts != ts):
            import math as _math

            cur = float(now if now is not None else time.time())
            if not (_math.isfinite(ts) and _math.isfinite(cur)):
                return (
                    False,
                    "FRAME_STALE",
                    "视觉帧时间戳非法，已 fail-closed 取消动作",
                )
            age_ms = (cur - ts) * 1000.0
            if age_ms > self.max_frame_age_ms:
                return (
                    False,
                    "FRAME_STALE",
                    f"视觉帧已过期 ({age_ms:.0f}ms > {self.max_frame_age_ms:.0f}ms)，已取消动作",
                )

        return True, "ok", "ok"
