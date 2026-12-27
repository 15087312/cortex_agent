"""Skydive 2.1 统一坐标转换层（CoordinateMapper）。

解决模型截图坐标（默认最大宽度 1280 + 可选 ROI 裁剪偏移）与真实桌面逻辑坐标
（含 macOS Retina HiDPI 与多显示器偏移）之间的统一映射问题，供以下链路共用：
- 虚拟鼠标与透明覆盖层（skydive_overlay.py）
- 真实键鼠执行器（PhysicalExecutor）与用户接管预期位置
- 区域共享隐私边界检查（PrivacyAndRiskGuard）
"""
from __future__ import annotations

import ctypes
import logging
import math
import sys
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

_WIN_DPI_AWARE_DONE = False


def ensure_windows_dpi_awareness() -> bool:
    """幂等开启 Windows 进程级 Per-Monitor v2 DPI 感知，防止 125%/150%/200% 缩放下坐标错位。

    仅在 win32 上调用；按 Per-Monitor v2 → shcore Per-Monitor → user32 System DPI 顺序回退。
    """
    global _WIN_DPI_AWARE_DONE
    if sys.platform != "win32":
        return False
    if _WIN_DPI_AWARE_DONE:
        return True
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False
    try:
        user32 = getattr(windll, "user32", None)
        if user32 is not None and hasattr(user32, "SetProcessDpiAwarenessContext"):
            fn = user32.SetProcessDpiAwarenessContext
            fn.argtypes = [ctypes.c_void_p]
            fn.restype = ctypes.c_int
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
            if fn(ctypes.c_void_p(-4)):
                _WIN_DPI_AWARE_DONE = True
                return True
    except Exception as _exc:
        logger.debug("[ensure_windows_dpi_awareness] SetProcessDpiAwarenessContext 跳过: %s", _exc)
    try:
        shcore = getattr(windll, "shcore", None)
        if shcore is not None and hasattr(shcore, "SetProcessDpiAwareness"):
            fn = shcore.SetProcessDpiAwareness
            fn.argtypes = [ctypes.c_int]
            fn.restype = ctypes.c_long
            # PROCESS_PER_MONITOR_DPI_AWARE = 2; S_OK(0) 或 E_ACCESSDENIED(已设置) 均视为成功
            hr = int(fn(2))
            if hr in (0, -2147024891):
                _WIN_DPI_AWARE_DONE = True
                return True
    except Exception as _exc:
        logger.debug("[ensure_windows_dpi_awareness] SetProcessDpiAwareness 跳过: %s", _exc)
    try:
        user32 = getattr(windll, "user32", None)
        if user32 is not None and hasattr(user32, "SetProcessDPIAware"):
            fn = user32.SetProcessDPIAware
            fn.argtypes = []
            fn.restype = ctypes.c_int
            if fn():
                _WIN_DPI_AWARE_DONE = True
                return True
    except Exception as _exc:
        logger.debug("[ensure_windows_dpi_awareness] SetProcessDPIAware 跳过: %s", _exc)
    return False


@dataclass(frozen=True)
class DesktopRect:
    """目标显示器的逻辑桌面矩形（单位：OS/Qt 逻辑像素）。"""

    x: int = 0
    y: int = 0
    width: int = 1920
    height: int = 1080
    scale: float = 1.0


def detect_primary_desktop_rect() -> DesktopRect:
    """探测当前主屏坐标尺寸（macOS 逻辑点 / Windows DPI-aware 物理像素 / 通用 pyautogui 回退）。"""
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
    except Exception as _exc:
        logger.debug("[detect_primary_desktop_rect] Quartz 获取主屏尺寸失败，回退 pyautogui: %s", _exc)
    if sys.platform == "win32":
        ensure_windows_dpi_awareness()
        try:
            windll = getattr(ctypes, "windll", None)
            user32 = getattr(windll, "user32", None) if windll is not None else None
            if user32 is not None and hasattr(user32, "GetSystemMetrics"):
                sm = user32.GetSystemMetrics
                sm.argtypes = [ctypes.c_int]
                sm.restype = ctypes.c_int
                sw = int(sm(0))  # SM_CXSCREEN
                sh = int(sm(1))  # SM_CYSCREEN
                scale = 1.0
                if hasattr(user32, "GetDpiForSystem"):
                    try:
                        dpi_fn = user32.GetDpiForSystem
                        dpi_fn.argtypes = []
                        dpi_fn.restype = ctypes.c_uint
                        dpi = int(dpi_fn() or 96)
                        if dpi > 0:
                            scale = round(dpi / 96.0, 3)
                    except Exception as _exc:
                        logger.debug("[detect_primary_desktop_rect] GetDpiForSystem 跳过: %s", _exc)
                if sw > 0 and sh > 0:
                    return DesktopRect(x=0, y=0, width=sw, height=sh, scale=scale)
        except Exception as _exc:
            logger.debug("[detect_primary_desktop_rect] Win32 GetSystemMetrics 获取主屏尺寸失败，回退 pyautogui: %s", _exc)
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
