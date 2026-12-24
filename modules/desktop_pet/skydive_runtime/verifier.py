"""动作执行结果视觉验证、基于目标的结果校验、重复操作/死循环检测与失败纠错建议（Verifier）。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageChops, ImageStat

_WINDOW_GOAL_RE = re.compile(
    r"(?:切换|打开|激活|关闭|最小化|退出|\b(?:switch|open|close|focus|activate)\b)",
    re.IGNORECASE,
)
_TYPE_GOAL_RE = re.compile(
    r"(?:输入|写入|填写|键入|\b(?:type|enter|input)\b)",
    re.IGNORECASE,
)
_SCROLL_GOAL_RE = re.compile(
    r"(?:滚动|上滑|下滑|翻页|\bscroll\b)",
    re.IGNORECASE,
)


@dataclass
class VerificationReport:
    verified: bool
    global_diff: float
    local_diff: float
    window_changed: bool
    loop_detected: bool
    retry_strategy: str          # "none" | "replan_deep" | "ask_user"
    reason: str
    suggestions: List[str] = field(default_factory=list)
    verification_mode: str = "goal_aware"
    evidence: Dict[str, Any] = field(default_factory=dict)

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
            "verification_mode": self.verification_mode,
            "evidence": dict(self.evidence),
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

    @property
    def no_effect_streak(self) -> int:
        return self._no_effect_streak

    @staticmethod
    def _signature(action: str, params: Dict[str, Any]) -> str:
        def _q(val: Any) -> Optional[int]:
            if val is None or isinstance(val, bool):
                return None
            import math as _math
            try:
                f = float(val)
                if not _math.isfinite(f):
                    return None
                return (int(f) // 16) * 16
            except (TypeError, ValueError, OverflowError):
                return None

        qx = _q(params.get("x"))
        qy = _q(params.get("y"))
        qex = _q(params.get("end_x"))
        qey = _q(params.get("end_y"))
        keys_raw = params.get("keys")
        keys_sig = "+".join(sorted(str(k).strip().lower() for k in keys_raw)) if isinstance(keys_raw, (list, tuple)) else ""
        text_sig = str(params.get("text") or "")[:40]
        return f"{action}:{qx}:{qy}:{qex}:{qey}:{params.get('key', '')}:{keys_sig}:{params.get('clicks', '')}:{text_sig}"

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
        before_window: Tuple[Optional[str], ...] = (None, None),
        after_window: Tuple[Optional[str], ...] = (None, None),
        executor: str = "physical",
        expected_effect: str = "",
        expected_window: Optional[Tuple[Optional[str], ...]] = None,
        goal_check_fn: Optional[Callable[[Dict[str, Any]], Tuple[bool, str]]] = None,
    ) -> VerificationReport:
        sig = self._signature(action, params)
        self._recent_signatures.append(sig)
        if len(self._recent_signatures) > 12:
            self._recent_signatures = self._recent_signatures[-12:]

        point = None
        if "x" in params and "y" in params and params["x"] is not None and params["y"] is not None:
            import math as _math
            rx, ry = params["x"], params["y"]
            if not (isinstance(rx, bool) or isinstance(ry, bool)):
                try:
                    fx, fy = float(rx), float(ry)
                    if _math.isfinite(fx) and _math.isfinite(fy):
                        point = (int(round(fx)), int(round(fy)))
                except (TypeError, ValueError, OverflowError):
                    point = None

        global_diff, local_diff = self._diff_metrics(before_image, after_image, point=point)
        has_after_win = bool(
            after_window and ((len(after_window) >= 1 and after_window[0]) or (len(after_window) >= 2 and after_window[1]))
        )
        window_changed = (before_window != after_window) and has_after_win
        if point is not None:
            # 含目标坐标时提高无关全局抖动阈值，避免角落时钟/角标跳变伪造操作成功
            pixel_changed = (local_diff >= 4.0) or (global_diff >= 2.5)
        else:
            pixel_changed = (global_diff >= 1.5) or (local_diff >= 4.0)
        title_only_change = window_changed and (global_diff < 1.5) and (local_diff < 1.5)

        evidence: Dict[str, Any] = {
            "global_diff": round(global_diff, 3),
            "local_diff": round(local_diff, 3),
            "window_changed": window_changed,
            "pixel_changed": pixel_changed,
            "title_only_change": title_only_change,
            "expected_effect": expected_effect,
        }
        ver_reason = ""

        # 基于目标的结果校验：避免仅因窗口标题变化就误判成功
        if action in ("move", "done", "ask"):
            effect_observed = True
            evidence["rule"] = "non_mutating_or_terminal"
            ver_reason = "动作执行后状态符合预期"
        elif goal_check_fn is not None:
            ctx = {
                "action": action,
                "params": params,
                "before_image": before_image,
                "after_image": after_image,
                "before_window": before_window,
                "after_window": after_window,
                "global_diff": global_diff,
                "local_diff": local_diff,
                "window_changed": window_changed,
                "expected_effect": expected_effect,
            }
            ok, note = goal_check_fn(ctx)
            effect_observed = bool(ok)
            evidence["rule"] = "custom_goal_check"
            evidence["goal_check"] = note
            ver_reason = note or ("目标校验通过" if effect_observed else "目标校验未通过")
        elif title_only_change:
            effect_observed = False
            evidence["rule"] = "reject_title_only_change"
            ver_reason = "仅窗口标题变化，画面内容未变化，无法确认操作已达成目标"
        elif expected_effect and _WINDOW_GOAL_RE.search(expected_effect):
            if expected_window is not None and has_after_win:
                exp_len = len(expected_window)
                win_ok = tuple(after_window[:exp_len]) == tuple(expected_window)
                effect_observed = win_ok and pixel_changed
                evidence["rule"] = "goal_window_match"
                evidence["expected_window_matched"] = win_ok
                ver_reason = (
                    "已切换到目标窗口且画面已更新"
                    if effect_observed
                    else "未满足目标窗口切换与画面更新条件"
                )
            else:
                effect_observed = (window_changed and pixel_changed) or (global_diff >= 4.0)
                evidence["rule"] = "goal_window_transition"
                ver_reason = (
                    "检测到窗口切换及画面内容变化"
                    if effect_observed
                    else "未检测到窗口切换所需的画面变化"
                )
        elif expected_effect and _TYPE_GOAL_RE.search(expected_effect):
            effect_observed = (local_diff >= 1.5) or (global_diff >= 1.0)
            evidence["rule"] = "goal_typing_change"
            ver_reason = (
                "检测到输入区域的画面变化"
                if effect_observed
                else "未检测到输入后的文字或画面变化"
            )
        elif action == "scroll" or (expected_effect and _SCROLL_GOAL_RE.search(expected_effect)):
            effect_observed = global_diff >= 1.5
            evidence["rule"] = "goal_scroll_change"
            ver_reason = (
                "检测到滚动后的画面内容位移"
                if effect_observed
                else "未检测到滚动所需的全局画面变化"
            )
        else:
            effect_observed = pixel_changed
            evidence["rule"] = "pixel_change"
            ver_reason = (
                "动作执行后检测到预期画面变化"
                if effect_observed
                else (expected_effect or "未观察到预期执行变化，已触发纠错策略")
            )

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
                reason=ver_reason,
                verification_mode="goal_aware",
                evidence=evidence,
            )

        suggestions: List[str] = []
        if repeated_same:
            suggestions.append(f"检测到连续重复操作 {sig}，禁止再次尝试同一坐标")
        if title_only_change:
            suggestions.append("仅窗口标题变化而像素未变，请重新采集画面并确认目标状态")
        elif not effect_observed:
            suggestions.append(
                f"执行 {action} 后画面几乎无变化 (global={global_diff:.2f}, local={local_diff:.2f})"
            )

        if loop_detected:
            strategy = "ask_user"
            suggestions.append("多次尝试未生效，建议停止自动重试并请用户接手或换思路")
        elif executor == "physical" and action in ("click", "double"):
            strategy = "replan_deep"
            suggestions.append("建议重新深度规划目标控件位置或确认目标窗口已激活")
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
            reason=ver_reason or expected_effect or "未观察到预期执行变化，已触发纠错策略",
            suggestions=suggestions,
            verification_mode="goal_aware",
            evidence=evidence,
        )
