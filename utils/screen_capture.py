"""屏幕捕获工具 — 跨平台统一接口

进程启动时检测一次屏幕录制权限，结果写入 SCREENSHOT_ENABLED。
所有截图调用点直接读这个标志，不需要重复检测。
"""
import base64
import io
import os
import sys
import threading
from typing import Optional

from utils.logger import setup_logger

logger = setup_logger("screen_capture")

# ── 进程级全局标志，init_screen_permission() 设置一次 ──
SCREENSHOT_ENABLED: bool = True


# @link:block Screen_InitPermission = Guard · Tool
def init_screen_permission():
    """进程启动时调用一次，检测屏幕录制权限并设置 SCREENSHOT_ENABLED

    用 CGPreflightScreenCaptureAccess 做纯检查（不弹窗）——直接执行
    screencapture 命令会在每次启动时触发系统的「屏幕录制权限」请求，
    用户即使已授权也可能因 TCC 对命令行工具授权不持久而反复弹窗。
    """
    global SCREENSHOT_ENABLED
    if sys.platform != "darwin":
        SCREENSHOT_ENABLED = True
        return

    try:
        # macOS 10.15+：只检查是否已授权，不触发权限请求
        from Quartz import CGPreflightScreenCaptureAccess
        SCREENSHOT_ENABLED = bool(CGPreflightScreenCaptureAccess())
    except Exception:
        # 无 Quartz（未装 pyobjc）时退回一次性 screencapture 检测
        try:
            import subprocess
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
                tmp = f.name
            result = subprocess.run(
                ["screencapture", "-x", "-R", "0,0,1,1", tmp],
                timeout=3, capture_output=True,
            )
            ok = result.returncode == 0 and os.path.getsize(tmp) > 0
            try:
                os.unlink(tmp)
            except OSError as _swallowed_err:
                logger.debug(f"[init_screen_permission] ignored OSError: {_swallowed_err}")
            SCREENSHOT_ENABLED = ok
        except Exception:
            SCREENSHOT_ENABLED = False

    if SCREENSHOT_ENABLED:
        logger.info("[屏幕权限] 已授予")
        _ensure_daemon_running()
    else:
        logger.warning("[屏幕权限] 未授予，截图功能不可用")
        logger.warning("[屏幕权限] 请在 系统设置 → 隐私与安全性 → 屏幕录制 中授权")


_DAEMON_PROC = None
_daemon_lock = threading.Lock()
_daemon_checked = False


# @link:block FnUtilsScreenCaptureEnsureDaemonRunning_8f9c2b = Structure
def ensure_daemon_running() -> bool:
    """确保常驻截图 daemon 在运行。

    启动一次后按需保活：daemon 退出（或 socket 消失）时自动拉起。
    macOS 上 daemon 继承本进程归属（如 PyCharm），屏幕录制权限只需授权一次。
    失败（如平台不支持/启动异常）静默回退，不影响本地截图。
    """
    global _DAEMON_PROC, _daemon_checked
    if sys.platform != "darwin":
        return False
    with _daemon_lock:
        # 已在运行（进程活着 + socket 存在）→ 直接复用
        if _DAEMON_PROC is not None and _DAEMON_PROC.poll() is None:
            return True
        try:
            import subprocess
            daemon_path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "infra", "screen_capture_daemon.py",
            )
            if not os.path.exists(daemon_path):
                return False
            _DAEMON_PROC = subprocess.Popen(
                [sys.executable, daemon_path],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            _daemon_checked = True
            return True
        except Exception as e:
            logger.debug(f"启动截图 daemon 失败: {e}")
            _DAEMON_PROC = None
            return False


_ensure_daemon_running = ensure_daemon_running


# @link:block FnUtilsScreenCaptureCaptureScreenBytes_1ea4e1 = Structure
def capture_screen_bytes(max_width: int = 1280, region: tuple = None) -> Optional[bytes]:
    """截取屏幕返回 PNG bytes（支持 region=(x,y,w,h) 裁剪）

    优先从常驻 screen_capture_daemon 取帧（全项目唯一截图入口，macOS 只授权一次），
    daemon 不可用（未启动/超时）时回退本地 screencapture。

    macOS 上 PIL ImageGrab 走 X11 会主动打印 "could not create image from display"（except 拦不住），
    因此 macOS 直接用 screencapture 命令，不再调 ImageGrab。
    """
    if not SCREENSHOT_ENABLED:
        return None

    # 优先走 daemon（避免每次启动 screencapture 触发权限确认）
    from utils.screen_capture_daemon_client import get_frame_bytes
    daemon_bytes = get_frame_bytes(max_width=max_width, region=region)
    if daemon_bytes is not None:
        return daemon_bytes

    # daemon 不可用时尝试拉起一次（首次请求时懒启动），仍失败则本地截图
    ensure_daemon_running()
    from utils.screen_capture_daemon_client import get_frame_bytes as _get_frame
    daemon_bytes = _get_frame(max_width=max_width, region=region)
    if daemon_bytes is not None:
        return daemon_bytes

    img = _grab_image(max_width, region)
    if img is None:
        logger.warning(
            "[屏幕截图] 全部通道失败：daemon 不可用且本地 screencapture 也未返回图像。"
            "请检查：1) 系统设置→隐私与安全性→屏幕录制 是否已授权本应用；"
            "2) 截图 daemon 是否被终止。"
        )
        return None

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# @link:block Screen_CaptureBase64 = Emit
def capture_screen(max_width: int = 1280) -> Optional[str]:
    """截取屏幕，返回 base64 编码的 PNG

    mss 已移除：其 CGDisplayStream 在本机会挂起 ~30s。
    macOS 用 screencapture；其他平台优先 PIL ImageGrab。
    """
    raw = capture_screen_bytes(max_width=max_width)
    if raw is None:
        return None
    return base64.b64encode(raw).decode()


# @link:block FnUtilsScreenCaptureGrabImage_e91cf0 = Structure
def _grab_image(max_width: int, region: tuple = None):
    """抓取并处理图像（缩放/裁剪）。macOS 跳过 ImageGrab。"""
    if sys.platform == "darwin":
        # ImageGrab 在 macOS 无 X11，会打印 could not create image from display
        try:
            img = _try_screencapture()
        except Exception:
            img = None
    else:
        try:
            img = _try_imagegrab()
        except Exception:
            img = None
        if img is None:
            try:
                img = _try_screencapture()
            except Exception:
                img = None
    if img is None:
        return None

    if region and len(region) == 4:
        x, y, w, h = region
        img = img.crop((int(x), int(y), int(x) + int(w), int(y) + int(h)))

    w, h = img.size
    if w > max_width:
        ratio = max_width / w
        img = img.resize((max_width, int(h * ratio)))
    return img


capture_screen_base64 = capture_screen


# @link:block FnUtilsScreenCaptureTryImagegrab_469ce0 = Structure
def _try_imagegrab():
    try:
        from PIL import ImageGrab
        return ImageGrab.grab()
    except Exception:
        return None


# @link:block FnUtilsScreenCaptureTryScreencapture_570c39 = Structure
def _try_screencapture():
    try:
        import subprocess
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            tmp_path = f.name
        try:
            subprocess.run(
                ["screencapture", "-x", tmp_path],
                timeout=5, check=True,
                capture_output=True,  # 捕获子进程输出，避免 "could not create image from display" 泄漏到终端
            )
            from PIL import Image
            img = Image.open(tmp_path)
            img.load()
            return img
        finally:
            try:
                os.unlink(tmp_path)
            except OSError as _swallowed_err:
                logger.debug(f"[_try_screencapture] ignored OSError: {_swallowed_err}")
    except Exception:
        return None
