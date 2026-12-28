"""64×36 HSV 画面变化评分与变化积分关键帧筛选器。

算法思想参考开源项目 dsh-see-now (Apache-2.0, SAOS-3624/dsh-see-now) 的 cuts/pipeline 设计，
使用纯 Python + NumPy + Pillow 重写以无缝融入现有 ai_backend 运行态，并新增：
- 自身桌宠窗口与虚拟指针/标注区域的网格掩码排除，避免“自己触发自己变化”；
- 静止期间严格返回 skipped=True，保证静止画面重复视觉请求 = 0。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, List, Optional, Tuple

import numpy as np
from PIL import Image


@dataclass
class KeyframeDecision:
    accepted: bool
    tier: str                    # "high" | "medium" | "low" | "skip"
    score: float                 # 本帧与上一帧的 HSV 变化分 [0.0, 1.0]
    integral: float              # 当前累计运动变化量
    reason: str                  # "first_frame" | "scene_cut" | "motion_integral" | "static_skip"
    timestamp: float = field(default_factory=time.time)


class KeyframeSelector:
    """64×36 HSV 变化检测 + 变化积分关键帧筛选器。"""

    GRID_W = 64
    GRID_H = 36

    def __init__(
        self,
        *,
        cut_threshold: float = 0.14,
        integral_threshold: float = 0.20,
        motion_noise_floor: float = 0.015,
        min_keyframe_interval_s: float = 0.12,
    ):
        self.cut_threshold = float(cut_threshold)
        self.integral_threshold = float(integral_threshold)
        self.motion_noise_floor = float(motion_noise_floor)
        self.min_keyframe_interval_s = float(min_keyframe_interval_s)

        self._prev_hsv: Optional[np.ndarray] = None
        self._integral: float = 0.0
        self._last_accepted_ts: float = 0.0
        self._total_frames: int = 0
        self._accepted_frames: int = 0

    @property
    def stats(self) -> dict:
        return {
            "total_frames": self._total_frames,
            "accepted_frames": self._accepted_frames,
            "skipped_frames": max(0, self._total_frames - self._accepted_frames),
            "motion_integral": round(self._integral, 4),
        }

    def reset(self) -> None:
        self._prev_hsv = None
        self._integral = 0.0
        self._last_accepted_ts = 0.0

    def _to_hsv_grid(self, image: Image.Image) -> np.ndarray:
        small = image.convert("RGB").resize((self.GRID_W, self.GRID_H), Image.Resampling.BILINEAR)
        hsv = np.asarray(small.convert("HSV"), dtype=np.float32) / 255.0
        return hsv  # shape: (36, 64, 3)

    def _build_mask(
        self,
        image_size: Tuple[int, int],
        exclude_regions: Optional[List[Tuple[int, int, int, int]]],
    ) -> np.ndarray:
        """构建 36×64 有效权重掩码：被排除的桌宠/虚拟指针/动画区域置 0。"""
        mask: Any = np.ones((self.GRID_H, self.GRID_W), dtype=np.float32)
        if not exclude_regions:
            return mask
        iw, ih = max(1, int(image_size[0])), max(1, int(image_size[1]))
        import math as _math
        for reg in exclude_regions:
            try:
                x1, y1, x2, y2 = (float(v) for v in reg[:4])
                if not all(_math.isfinite(v) for v in (x1, y1, x2, y2)):
                    continue
                gx1 = max(0, min(self.GRID_W, int(round(x1 * self.GRID_W / iw))))
                gx2 = max(0, min(self.GRID_W, int(round(x2 * self.GRID_W / iw))))
                gy1 = max(0, min(self.GRID_H, int(round(y1 * self.GRID_H / ih))))
                gy2 = max(0, min(self.GRID_H, int(round(y2 * self.GRID_H / ih))))
            except (TypeError, ValueError, OverflowError):
                continue
            if gx2 > gx1 and gy2 > gy1:
                mask[gy1:gy2, gx1:gx2] = 0.0
        return mask

    def compute_hsv_diff(
        self,
        prev_hsv: np.ndarray,
        curr_hsv: np.ndarray,
        mask: Optional[np.ndarray] = None,
    ) -> float:
        """计算 64×36 HSV 加权帧差：色相环形距离 + 饱和度 + 明度。"""
        dh_raw = np.abs(curr_hsv[..., 0] - prev_hsv[..., 0])
        dh = np.minimum(dh_raw, 1.0 - dh_raw) * 2.0  # 归一化到 [0, 1]
        ds = np.abs(curr_hsv[..., 1] - prev_hsv[..., 1])
        dv = np.abs(curr_hsv[..., 2] - prev_hsv[..., 2])
        # 明度与色相对 UI 变化最敏感
        per_cell = 0.35 * dh + 0.20 * ds + 0.45 * dv
        if mask is not None:
            valid = float(np.sum(mask))
            if valid <= 0.0:
                return 0.0
            return float(np.sum(per_cell * mask) / valid)
        return float(np.mean(per_cell))

    def evaluate(
        self,
        image: Image.Image,
        *,
        exclude_regions: Optional[List[Tuple[int, int, int, int]]] = None,
        now: Optional[float] = None,
    ) -> KeyframeDecision:
        """评估一帧画面：返回是否保留为关键帧及重要度分级。"""
        ts = time.monotonic() if now is None else float(now)
        self._total_frames += 1
        curr_hsv = self._to_hsv_grid(image)

        if self._prev_hsv is None:
            self._prev_hsv = curr_hsv
            self._last_accepted_ts = ts
            self._accepted_frames += 1
            return KeyframeDecision(
                accepted=True,
                tier="high",
                score=1.0,
                integral=0.0,
                reason="first_frame",
                timestamp=ts,
            )

        mask = self._build_mask(image.size, exclude_regions)
        score = self.compute_hsv_diff(self._prev_hsv, curr_hsv, mask)

        # 1) 突然场景切换 → 立即高优先级关键帧；节流期不覆盖 _prev_hsv，避免静态新场景被永久吞掉
        if score >= self.cut_threshold:
            if (ts - self._last_accepted_ts) >= self.min_keyframe_interval_s:
                self._prev_hsv = curr_hsv
                self._integral = 0.0
                self._last_accepted_ts = ts
                self._accepted_frames += 1
                return KeyframeDecision(
                    accepted=True,
                    tier="high",
                    score=round(score, 4),
                    integral=0.0,
                    reason="scene_cut",
                    timestamp=ts,
                )
            self._integral += score
            return KeyframeDecision(
                accepted=False,
                tier="skip",
                score=round(score, 4),
                integral=round(self._integral, 4),
                reason="throttled",
                timestamp=ts,
            )

        self._prev_hsv = curr_hsv

        # 2) 持续小变化 → 累计变化积分
        if score >= self.motion_noise_floor:
            self._integral += score
            if (
                self._integral >= self.integral_threshold
                and (ts - self._last_accepted_ts) >= self.min_keyframe_interval_s
            ):
                acc = self._integral
                self._integral = 0.0
                self._last_accepted_ts = ts
                self._accepted_frames += 1
                return KeyframeDecision(
                    accepted=True,
                    tier="medium",
                    score=round(score, 4),
                    integral=round(acc, 4),
                    reason="motion_integral",
                    timestamp=ts,
                )

        # 3) 基本静止 → 严格跳过，零模型调用
        return KeyframeDecision(
            accepted=False,
            tier="skip",
            score=round(score, 4),
            integral=round(self._integral, 4),
            reason="static_skip",
            timestamp=ts,
        )
