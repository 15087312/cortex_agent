"""Skydive 后台虚拟屏抽象、macOS 能力探测与离屏预览管理器（Virtual Display）。

工程原则：
- **绝不伪造硬件虚拟显示器**：在 macOS 上，`CGVirtualDisplay` 属于私有 CoreGraphics 接口且需要特定
  系统权限；`MacOSVirtualDisplayProbe` 只做只读能力探测并如实报告可用性与缺失项。
- **立即可用的离屏软件虚拟屏（`SoftwareVirtualDisplay`）**：提供隔离的 RGBA 合成表面、应用运行注册表、
  有界帧缓冲、批注叠加与 JPEG 预览快照输出，供悬浮小窗预览、隔离测试和未来后台驱动后端共用。
- **`VirtualDisplayManager`**：统一管理单实例虚拟屏生命周期、应用启动失败回报与退出彻底清理。
"""
from __future__ import annotations

import io
import logging
import sys
import threading
import time

_logger = logging.getLogger(__name__)
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Tuple

from PIL import Image, ImageDraw


MAX_VIRTUAL_DISPLAY_DIM = 4096
MAX_ANNOTATION_PIXELS = 4096 * 4096


@dataclass(frozen=True)
class VirtualDisplaySpec:
    width: int = 1280
    height: int = 720
    scale: float = 1.0
    name: str = "Cortex Virtual Display"
    target_fps: int = 10

    def __post_init__(self) -> None:
        if not (1 <= int(self.width) <= MAX_VIRTUAL_DISPLAY_DIM) or not (1 <= int(self.height) <= MAX_VIRTUAL_DISPLAY_DIM):
            raise ValueError(f"虚拟屏尺寸必须在 1..{MAX_VIRTUAL_DISPLAY_DIM} 之间: {self.width}x{self.height}")
        if float(self.scale) <= 0.0:
            raise ValueError(f"虚拟屏缩放比必须为正数: {self.scale}")
        if not (1 <= int(self.target_fps) <= 60):
            raise ValueError(f"虚拟屏帧率必须在 1..60 之间: {self.target_fps}")


@dataclass
class VirtualDisplayStatus:
    active: bool
    backend: str  # "software" | "macos_cg_virtual" | "none"
    display_id: str
    width: int
    height: int
    app_name: str = ""
    last_error: str = ""
    frame_seq: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "active": self.active,
            "backend": self.backend,
            "display_id": self.display_id,
            "width": self.width,
            "height": self.height,
            "app_name": self.app_name,
            "last_error": self.last_error,
            "frame_seq": self.frame_seq,
            "created_at": round(self.created_at, 3),
            "updated_at": round(self.updated_at, 3),
            "extra": dict(self.extra),
        }


class VirtualDisplayBackend(Protocol):
    backend_name: str

    def start(self, spec: VirtualDisplaySpec) -> VirtualDisplayStatus:
        ...

    def open_app(self, app_name: str) -> Tuple[bool, str]:
        ...

    def push_frame(self, image: Image.Image) -> int:
        ...

    def overlay_annotation_png(self, png_bytes: bytes) -> bool:
        ...

    def get_preview_jpeg(self, *, max_width: int = 640, quality: int = 70) -> Optional[bytes]:
        ...

    def status(self) -> VirtualDisplayStatus:
        ...

    def stop(self) -> None:
        ...


def probe_macos_virtual_display() -> Dict[str, Any]:
    """只读探测当前环境是否具备原生 macOS 虚拟屏创建条件（不触发权限弹窗、不修改系统状态）。"""
    if sys.platform != "darwin":
        return {
            "platform": sys.platform,
            "cg_virtual_display_available": False,
            "reason": "non_macos_platform",
            "recommended_backend": "software",
        }
    cg_available = False
    reason = "private_api_not_exposed"
    try:
        import ctypes
        import ctypes.util

        cg_path = ctypes.util.find_library("CoreGraphics")
        if cg_path:
            # 仅探测 ObjC/C 符号是否加载，不调用私有构造器
            cg = ctypes.CDLL(cg_path)
            cg_available = hasattr(cg, "CGVirtualDisplayDescriptor") or hasattr(cg, "CGDisplayCreateImage")
            reason = "coregraphics_loaded" if cg_available else "symbol_missing"
    except Exception as exc:
        reason = f"probe_error:{type(exc).__name__}"

    return {
        "platform": sys.platform,
        "cg_virtual_display_available": False,  # CGVirtualDisplay 属私有 API，未经 entitlements 验证不宣称可直接创建
        "coregraphics_present": cg_available,
        "reason": reason,
        "recommended_backend": "software",
    }


class SoftwareVirtualDisplay:
    """隔离的内存离屏虚拟屏后端（支持悬浮小窗实时预览 JPEG 流与无头测试）。"""

    backend_name = "software"

    def __init__(self, *, display_id: str = "virtual-1") -> None:
        self._lock = threading.RLock()
        self._display_id = display_id
        self._spec = VirtualDisplaySpec()
        self._active = False
        self._app_name = ""
        self._last_error = ""
        self._frame_seq = 0
        self._created_at = 0.0
        self._updated_at = 0.0
        self._surface: Optional[Image.Image] = None

    def _render_idle_surface(self, spec: VirtualDisplaySpec, label: str) -> Image.Image:
        img = Image.new("RGBA", (spec.width, spec.height), (15, 23, 42, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle([(16, 16), (spec.width - 16, spec.height - 16)], outline=(56, 189, 248, 120), width=2)
        draw.text((36, 36), f"{spec.name} ({spec.width}x{spec.height})", fill=(226, 232, 240, 255))
        draw.text((36, 64), label, fill=(148, 163, 184, 255))
        return img

    def start(self, spec: VirtualDisplaySpec) -> VirtualDisplayStatus:
        with self._lock:
            self._spec = spec
            now = time.time()
            self._active = True
            self._app_name = ""
            self._last_error = ""
            self._frame_seq = 1
            self._created_at = now
            self._updated_at = now
            self._surface = self._render_idle_surface(spec, "Idle — waiting for app or frame")
            return self.status()

    def open_app(self, app_name: str) -> Tuple[bool, str]:
        clean = (app_name or "").strip()
        if not clean:
            with self._lock:
                self._last_error = "应用名称不能为空"
            return False, "应用名称不能为空"
        # 复用统一隐私敏感词判定，避免在后台虚拟屏拉起银行/支付/密码管理器
        try:
            from modules.desktop_pet.skydive_runtime.privacy import PrivacyAndRiskGuard

            verdict = PrivacyAndRiskGuard().check_window((clean, clean))
            if not verdict.allowed:
                with self._lock:
                    self._last_error = verdict.message
                return False, verdict.message
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            msg = f"隐私校验异常，已拒绝在虚拟屏启动应用: {type(exc).__name__}"
            _logger.warning("[SoftwareVirtualDisplay] %s", msg)
            with self._lock:
                self._last_error = msg
            return False, msg

        with self._lock:
            if not self._active:
                self._last_error = "虚拟屏尚未启动"
                return False, "虚拟屏尚未启动"
            self._app_name = clean
            self._last_error = ""
            self._frame_seq += 1
            self._updated_at = time.time()
            self._surface = self._render_idle_surface(self._spec, f"App: {clean}")
            return True, ""

    def push_frame(self, image: Image.Image) -> int:
        with self._lock:
            if not self._active:
                return self._frame_seq
            resized = image.convert("RGBA")
            if resized.size != (self._spec.width, self._spec.height):
                resized = resized.resize((self._spec.width, self._spec.height), Image.Resampling.BILINEAR)
            self._surface = resized
            self._frame_seq += 1
            self._updated_at = time.time()
            return self._frame_seq

    def overlay_annotation_png(self, png_bytes: bytes) -> bool:
        """将透明标注层 PNG 合成到当前虚拟屏快照上，便于预览与视觉模型联合分析。"""
        if not png_bytes:
            return False
        try:
            with Image.open(io.BytesIO(png_bytes)) as img:
                if img.width <= 0 or img.height <= 0 or (img.width * img.height) > MAX_ANNOTATION_PIXELS:
                    return False
                layer = img.convert("RGBA")
        except (OSError, ValueError):
            return False
        with self._lock:
            if not self._active or self._surface is None:
                return False
            if layer.size != self._surface.size:
                layer = layer.resize(self._surface.size, Image.Resampling.BILINEAR)
            self._surface = Image.alpha_composite(self._surface, layer)
            self._frame_seq += 1
            self._updated_at = time.time()
            return True

    def get_preview_jpeg(self, *, max_width: int = 640, quality: int = 70) -> Optional[bytes]:
        with self._lock:
            if not self._active or self._surface is None:
                return None
            frame = self._surface.convert("RGB")
        mw = max(120, int(max_width))
        if frame.width > mw:
            ratio = mw / float(frame.width)
            frame = frame.resize((mw, max(1, int(round(frame.height * ratio)))), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        frame.save(buf, format="JPEG", quality=max(30, min(95, int(quality))))
        return buf.getvalue()

    def status(self) -> VirtualDisplayStatus:
        with self._lock:
            return VirtualDisplayStatus(
                active=self._active,
                backend=self.backend_name,
                display_id=self._display_id,
                width=self._spec.width,
                height=self._spec.height,
                app_name=self._app_name,
                last_error=self._last_error,
                frame_seq=self._frame_seq,
                created_at=self._created_at,
                updated_at=self._updated_at,
            )

    def stop(self) -> None:
        with self._lock:
            self._active = False
            self._app_name = ""
            self._surface = None
            self._updated_at = time.time()


class VirtualDisplayManager:
    """单实例后台虚拟屏管理器。"""

    def __init__(self, backend: Optional[VirtualDisplayBackend] = None) -> None:
        self._lock = threading.RLock()
        self._backend: VirtualDisplayBackend = backend or SoftwareVirtualDisplay()

    @property
    def backend(self) -> VirtualDisplayBackend:
        return self._backend

    def capabilities(self) -> Dict[str, Any]:
        return {
            "active_backend": self._backend.backend_name,
            "macos_probe": probe_macos_virtual_display(),
        }

    def start(self, spec: Optional[VirtualDisplaySpec] = None) -> VirtualDisplayStatus:
        with self._lock:
            return self._backend.start(spec or VirtualDisplaySpec())

    def open_app(self, app_name: str) -> Tuple[bool, str]:
        with self._lock:
            return self._backend.open_app(app_name)

    def push_frame(self, image: Image.Image) -> int:
        with self._lock:
            return self._backend.push_frame(image)

    def overlay_annotation_png(self, png_bytes: bytes) -> bool:
        with self._lock:
            return self._backend.overlay_annotation_png(png_bytes)

    def get_preview_jpeg(self, *, max_width: int = 640, quality: int = 70) -> Optional[bytes]:
        with self._lock:
            return self._backend.get_preview_jpeg(max_width=max_width, quality=quality)

    def status(self) -> VirtualDisplayStatus:
        with self._lock:
            return self._backend.status()

    def stop(self) -> None:
        with self._lock:
            self._backend.stop()
