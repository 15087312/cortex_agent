"""会话级内存环形屏幕短期记忆缓冲区（FrameBuffer）。

设计要点：
- 默认只保留在内存中（30–120 秒滚动窗口），结束会话即清空，不写磁盘；
- 保存：关键帧图像 + 时间戳 + 窗口/应用变化记录 + 操作前后画面对 + 最近语音指令 + 已执行动作；
- 支撑“回到刚才那个页面”“刚才闪过的报错是什么”“上一步点错了退回来”等屏幕历史回溯。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

from PIL import Image


@dataclass
class BufferedFrame:
    image: Image.Image
    timestamp: float
    window: Tuple[Optional[str], Optional[str]] = (None, None)
    tier: str = "medium"
    score: float = 0.0
    tag: str = ""  # "observation" | "before_action" | "after_action" | "watch_alert"


@dataclass
class WindowTransition:
    timestamp: float
    from_window: Tuple[Optional[str], Optional[str]]
    to_window: Tuple[Optional[str], Optional[str]]


@dataclass
class ActionSnapshot:
    timestamp: float
    action: str
    params: Dict[str, Any]
    before_frame: Optional[BufferedFrame] = None
    after_frame: Optional[BufferedFrame] = None
    verified: Optional[bool] = None
    summary: str = ""


class SessionFrameBuffer:
    """线程安全的内存环形屏幕短期记忆缓冲区。"""

    def __init__(self, *, retention_seconds: float = 90.0, max_frames: int = 120):
        self.retention_seconds = max(10.0, min(300.0, float(retention_seconds)))
        self.max_frames = max(10, int(max_frames))
        self._lock = threading.RLock()
        self._frames: Deque[BufferedFrame] = deque(maxlen=self.max_frames)
        self._window_transitions: Deque[WindowTransition] = deque(maxlen=64)
        self._voice_commands: Deque[Dict[str, Any]] = deque(maxlen=64)
        self._action_snapshots: Deque[ActionSnapshot] = deque(maxlen=48)
        self._last_window: Optional[Tuple[Optional[str], Optional[str]]] = None

    def _prune_unlocked(self, now: float) -> None:
        cutoff = now - self.retention_seconds
        while self._frames and self._frames[0].timestamp < cutoff:
            self._frames.popleft()
        while self._window_transitions and self._window_transitions[0].timestamp < cutoff:
            self._window_transitions.popleft()
        while self._voice_commands and float(self._voice_commands[0].get("ts") or 0.0) < cutoff:
            self._voice_commands.popleft()
        while self._action_snapshots and float(getattr(self._action_snapshots[0], "timestamp", 0.0) or 0.0) < cutoff:
            self._action_snapshots.popleft()

    def push_frame(
        self,
        image: Image.Image,
        *,
        window: Tuple[Optional[str], Optional[str]] = (None, None),
        tier: str = "medium",
        score: float = 0.0,
        tag: str = "observation",
        now: Optional[float] = None,
    ) -> BufferedFrame:
        ts = time.time() if now is None else float(now)
        frame = BufferedFrame(
            image=image.copy(),
            timestamp=ts,
            window=window,
            tier=tier,
            score=score,
            tag=tag,
        )
        with self._lock:
            self._prune_unlocked(ts)
            has_win = bool(window and ((len(window) >= 1 and window[0]) or (len(window) >= 2 and window[1])))
            win_key = tuple(window[:2]) if len(window) >= 2 else tuple(window)
            last_key = (tuple(self._last_window[:2]) if len(self._last_window) >= 2 else tuple(self._last_window)) if self._last_window is not None else None
            if last_key is not None and has_win and win_key != last_key:
                self._window_transitions.append(
                    WindowTransition(timestamp=ts, from_window=self._last_window, to_window=window)
                )
            if has_win:
                self._last_window = window
            self._frames.append(frame)
        return frame

    def record_voice(self, text: str, *, is_partial: bool = False, now: Optional[float] = None) -> None:
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._voice_commands.append({"ts": ts, "text": text, "is_partial": is_partial})

    def record_action_snapshot(self, snap: ActionSnapshot) -> None:
        with self._lock:
            self._action_snapshots.append(snap)

    def latest_frame(self) -> Optional[BufferedFrame]:
        with self._lock:
            return self._frames[-1] if self._frames else None

    def recent_frames(self, seconds: Optional[float] = None, *, limit: int = 8) -> List[BufferedFrame]:
        with self._lock:
            now = time.time()
            self._prune_unlocked(now)
            frames = list(self._frames)
            if seconds is not None:
                cutoff = now - max(0.5, float(seconds))
                frames = [f for f in frames if f.timestamp >= cutoff]
            return frames[-max(1, int(limit)):]

    def previous_window(self) -> Optional[Tuple[Optional[str], Optional[str]]]:
        """回溯“刚才那个页面/窗口”。"""
        with self._lock:
            if not self._window_transitions:
                return None
            return self._window_transitions[-1].from_window

    def recent_window_history(self, limit: int = 10) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                {
                    "ts": round(wt.timestamp, 3),
                    "from": list(wt.from_window),
                    "to": list(wt.to_window),
                }
                for wt in list(self._window_transitions)[-max(1, limit):]
            ]

    def last_action(self) -> Optional[ActionSnapshot]:
        with self._lock:
            return self._action_snapshots[-1] if self._action_snapshots else None

    def summary_context(self) -> Dict[str, Any]:
        """提供给规划器的紧凑短期记忆摘要（纯文本结构，不含大图二进制）。"""
        with self._lock:
            now = time.time()
            self._prune_unlocked(now)
            return {
                "buffered_frames": len(self._frames),
                "retention_seconds": self.retention_seconds,
                "current_window": list(self._last_window) if self._last_window else None,
                "previous_window": list(self._window_transitions[-1].from_window) if self._window_transitions else None,
                "recent_windows": self.recent_window_history(5),
                "recent_voice": list(self._voice_commands)[-5:],
                "recent_actions": [
                    {
                        "action": a.action,
                        "params": a.params,
                        "verified": a.verified,
                        "summary": a.summary,
                    }
                    for a in list(self._action_snapshots)[-6:]
                ],
            }

    def clear(self) -> None:
        """会话结束立即清空内存，不留痕迹。"""
        with self._lock:
            self._frames.clear()
            self._window_transitions.clear()
            self._voice_commands.clear()
            self._action_snapshots.clear()
            self._last_window = None
