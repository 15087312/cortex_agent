"""动作执行结果视觉验证、重复操作/死循环检测与失败纠错建议（Verifier）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageChops, ImageStat


@dataclass
class VerificationReport:
    verified: bool
    global_diff: float
    local_diff: float
    window_changed: bool
    loop_detected: bool
    retry_strategy: str          # "none" | "switch_accessibility" | "replan_deep" | "ask_user"
    reason: str
    suggestions: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verified": self.verified,
            "global_diff": round(self.global_diff, 3),
            "local_diff": round(self.local_diff, 3),
            "window_changed": self.window_changed,
            "loop_detected": self.loop_detected,
            "retry_strategy": self.retry_strategy,
            "reason": self.reason,
            "suggestions": list(self.suggestions),
        }


class ActionVerifier:
    """校验每一步桌面操作是否真的产生预期效果，并防止死循环重复点击。"""

    def __init__(self, *, max_repeated_same_action: int = 2, max_no_effect_streak: int = 2):
        self.max_repeated_same_action = max(1, int(max_repeated_same_action))
        self.max_no_effect_streak = max(1, int(max_no_effect_streak))
        self._recent_signatures: List[str] = []
        self._no_effect_streak: int = 0

    def reset(self) -> None:
        self._recent_signatures.clear()
        self._no_effect_streak = 0

    @staticmethod
    def _signature(action: str, params: Dict[str, Any]) -> str:
        x = params.get("x")
        y = params.get("y")
        # 坐标 16px 量化，避免微抖动逃过重复检测
        qx = (int(x) // 16) * 16 if x is not None else None
        qy = (int(y) // 16) * 16 if y is not None else None
        return f"{action}:{qx}:{qy}:{params.get('key', '')}:{params.get('clicks', '')}"

    @staticmethod
    def _diff_metrics(
        before: Image.Image,
        after: Image.Image,
        point: Optional[Tuple[int, int]] = None,
    ) -> Tuple[float, float]:
        b_rgb = before.convert("RGB")
        a_rgb = after.convert("RGB")
        if b_rgb.size != a_rgb.size:
            a_rgb = a_rgb.resize(b_rgb.size, Image.Resampling.BILINEAR)
        diff = ImageChops.difference(b_rgb, a_rgb).convert("L")
        global_mean = float(ImageStat.Stat(diff).mean[0])
        local_mean = global_mean
        if point is not None:
            px, py = int(point[0]), int(point[1])
            x1 = max(0, px - 48)
            y1 = max(0, py - 48)
            x2 = min(diff.width, px + 48)
            y2 = min(diff.height, py + 48)
            if x2 > x1 and y2 > y1:
                local_mean = float(ImageStat.Stat(diff.crop((x1, y1, x2, y2))).mean[0])
        return global_mean, local_mean

    def verify(
        self,
        *,
        action: str,
        params: Dict[str, Any],
        before_image: Image.Image,
        after_image: Image.Image,
        before_window: Tuple[Optional[str], Optional[str]] = (None, None),
        after_window: Tuple[Optional[str], Optional[str]] = (None, None),
        executor: str = "physical",
        expected_effect: str = "",
    ) -> VerificationReport:
        sig = self._signature(action, params)
        self._recent_signatures.append(sig)
        if len(self._recent_signatures) > 12:
            self._recent_signatures = self._recent_signatures[-12:]

        point = None
        if "x" in params and "y" in params:
            point = (int(params["x"]), int(params["y"]))

        global_diff, local_diff = self._diff_metrics(before_image, after_image, point=point)
        window_changed = (before_window != after_window) and bool(after_window[0] or after_window[1])

        # move 仅移动光标，只要执行成功即视为生效；点击/输入/滚动/按键需要观察到视觉或窗口变化
        if action in ("move", "done", "ask"):
            effect_observed = True
        else:
            effect_observed = window_changed or global_diff >= 1.5 or local_diff >= 4.0

        if effect_observed:
            self._no_effect_streak = 0
        else:
            self._no_effect_streak += 1

        # 重复动作/死循环检测
        tail = self._recent_signatures[-(self.max_repeated_same_action + 1):]
        repeated_same = len(tail) > self.max_repeated_same_action and len(set(tail)) == 1
        loop_detected = repeated_same or (self._no_effect_streak >= self.max_no_effect_streak)

        if effect_observed and not repeated_same:
            return VerificationReport(
                verified=True,
                global_diff=global_diff,
                local_diff=local_diff,
                window_changed=window_changed,
                loop_detected=False,
                retry_strategy="none",
                reason="动作执行后检测到预期画面或窗口变化",
            )

        suggestions: List[str] = []
        if repeated_same:
            suggestions.append(f"检测到连续重复操作 {sig}，禁止再次尝试同一坐标")
        if not effect_observed:
            suggestions.append(
                f"执行 {action} 后画面几乎无变化 (global={global_diff:.2f}, local={local_diff:.2f})"
            )

        if executor == "physical" and action in ("click", "double"):
            strategy = "switch_accessibility"
            suggestions.append("建议切换后台 Accessibility 控件操作或重新深度规划目标控件")
        elif loop_detected:
            strategy = "ask_user"
            suggestions.append("多次尝试未生效，建议停止自动重试并请用户接手或换思路")
        else:
            strategy = "replan_deep"
            suggestions.append("建议交给深度规划模型结合屏幕短期记忆重新定位")

        return VerificationReport(
            verified=False,
            global_diff=global_diff,
            local_diff=local_diff,
            window_changed=window_changed,
            loop_detected=loop_detected,
            retry_strategy=strategy,
            reason=expected_effect or "未观察到预期执行变化，已触发纠错策略",
            suggestions=suggestions,
        )
