"""Skydive 2.1 统一坐标转换层（CoordinateMapper）。

解决模型截图坐标（默认最大宽度 1280 + 可选 ROI 裁剪偏移）与真实桌面逻辑坐标
（含 macOS Retina HiDPI 与多显示器偏移）之间的统一映射问题，供以下链路共用：
- 虚拟鼠标与透明覆盖层（skydive_overlay.py）
- 真实键鼠执行器（PhysicalExecutor）与用户接管预期位置
- 区域共享隐私边界检查（PrivacyAndRiskGuard）
"""
from __future__ import annotations

import logging
import math
import sys
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DesktopRect:
    """目标显示器的逻辑桌面矩形（单位：OS/Qt 逻辑像素）。"""

    x: int = 0
    y: int = 0
    width: int = 1920
    height: int = 1080
    scale: float = 1.0


def detect_primary_desktop_rect() -> DesktopRect:
    """探测当前主屏逻辑尺寸（与 PyAutoGUI / Quartz / Qt 逻辑坐标一致）。"""
    try:
        if sys.platform == "darwin":
            from Quartz import CGDisplayBounds, CGMainDisplayID

            bounds = CGDisplayBounds(CGMainDisplayID())
            return DesktopRect(
                x=int(bounds.origin.x),
                y=int(bounds.origin.y),
                width=max(1, int(bounds.size.width)),
                height=max(1, int(bounds.size.height)),
                scale=1.0,
            )
    except (ImportError, OSError, AttributeError, RuntimeError, ValueError) as _exc:
        logger.debug("[detect_primary_desktop_rect] Quartz 获取主屏尺寸失败，回退 pyautogui: %s", _exc)
    try:
        import pyautogui

        sw, sh = pyautogui.size()
        return DesktopRect(x=0, y=0, width=max(1, int(sw)), height=max(1, int(sh)), scale=1.0)
    except (ImportError, OSError, RuntimeError, ValueError) as _exc:
        logger.debug("[detect_primary_desktop_rect] pyautogui 获取屏幕尺寸失败，回退 1920x1080: %s", _exc)
    return DesktopRect(x=0, y=0, width=1920, height=1080, scale=1.0)


class CoordinateMapper:
    """在模型截图坐标、完整截图坐标、逻辑桌面坐标之间双向精确转换。"""

    def __init__(
        self,
        *,
        full_image_size: Tuple[int, int],
        region_offset: Tuple[int, int] = (0, 0),
        desktop_rect: Optional[DesktopRect] = None,
        desktop_rect_fn: Optional[Callable[[], DesktopRect]] = None,
    ):
        self.full_width = max(1, int(full_image_size[0]))
        self.full_height = max(1, int(full_image_size[1]))
        self.offset_x = int(region_offset[0])
        self.offset_y = int(region_offset[1])
        if desktop_rect is not None:
            self.desktop = desktop_rect
        elif desktop_rect_fn is not None:
            self.desktop = desktop_rect_fn()
        else:
            self.desktop = detect_primary_desktop_rect()

    def model_to_full_image(self, x: float, y: float) -> Tuple[int, int]:
        """将模型输出的（可能已裁剪 ROI 的）图像像素坐标还原为完整截图坐标（拒绝非有限值）。"""
        xf = float(x)
        yf = float(y)
        if not (math.isfinite(xf) and math.isfinite(yf)):
            raise ValueError(f"非法非有限坐标: ({x!r}, {y!r})")
        fx = int(round(xf)) + self.offset_x
        fy = int(round(yf)) + self.offset_y
        fx = max(0, min(self.full_width - 1, fx))
        fy = max(0, min(self.full_height - 1, fy))
        return fx, fy

    def full_image_to_screen(self, full_x: float, full_y: float) -> Tuple[int, int]:
        """将完整截图坐标映射到逻辑桌面坐标（兼容 Retina 与多屏偏移）。"""
        fx, fy = float(full_x), float(full_y)
        if not (math.isfinite(fx) and math.isfinite(fy)):
            raise ValueError(f"非法非有限坐标: ({full_x!r}, {full_y!r})")
        sx = self.desktop.x + (fx / self.full_width) * self.desktop.width
        sy = self.desktop.y + (fy / self.full_height) * self.desktop.height
        return int(round(sx)), int(round(sy))

    def model_to_screen(self, x: float, y: float) -> Tuple[int, int]:
        """将模型输出坐标一步映射到逻辑桌面坐标（供虚拟鼠标与 Accessibility 直接使用）。"""
        fx, fy = self.model_to_full_image(x, y)
        return self.full_image_to_screen(fx, fy)

    def screen_region_to_image(
        self,
        region: Tuple[int, int, int, int],
    ) -> Tuple[int, int, int, int]:
        """将桌面逻辑区域 (x1, y1, x2, y2) 转为当前（已裁剪 ROI 后的）图像区域，用于掩码排除。"""
        x1, y1, x2, y2 = (float(v) for v in region)
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
            raise ValueError(f"非法非有限区域坐标: {region!r}")
        ix1 = int(round(((x1 - self.desktop.x) / max(1, self.desktop.width)) * self.full_width)) - self.offset_x
        iy1 = int(round(((y1 - self.desktop.y) / max(1, self.desktop.height)) * self.full_height)) - self.offset_y
        ix2 = int(round(((x2 - self.desktop.x) / max(1, self.desktop.width)) * self.full_width)) - self.offset_x
        iy2 = int(round(((y2 - self.desktop.y) / max(1, self.desktop.height)) * self.full_height)) - self.offset_y
        return ix1, iy1, ix2, iy2

    def map_action_params_to_screen(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """返回一份已将 x/y 与 end_x/end_y 转换为桌面逻辑坐标的参数副本。"""
        mapped = dict(params)
        if "x" in params and "y" in params:
            sx, sy = self.model_to_screen(params["x"], params["y"])
            mapped["x"] = sx
            mapped["y"] = sy
        if "end_x" in params and "end_y" in params:
            ex, ey = self.model_to_screen(params["end_x"], params["end_y"])
            mapped["end_x"] = ex
            mapped["end_y"] = ey
        return mapped

    def map_action_params_to_full_image(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """返回一份已补齐 region_offset（完整截图坐标系）的参数副本，供 PhysicalExecutor 与区域校验使用。"""
        mapped = dict(params)
        if "x" in params and "y" in params:
            fx, fy = self.model_to_full_image(params["x"], params["y"])
            mapped["x"] = fx
            mapped["y"] = fy
        if "end_x" in params and "end_y" in params:
            ex, ey = self.model_to_full_image(params["end_x"], params["end_y"])
            mapped["end_x"] = ex
            mapped["end_y"] = ey
        return mapped
