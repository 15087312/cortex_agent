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


def _preflight_screen_capture() -> bool:
    """复用已加载的 Quartz，冷启动只调用 CoreGraphics 的权限查询函数。"""
    if "Quartz" not in sys.modules:
        try:
            import ctypes

            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            preflight = cg.CGPreflightScreenCaptureAccess
            preflight.argtypes = []
            preflight.restype = ctypes.c_bool
            return bool(preflight())
        except (ImportError, OSError, AttributeError) as exc:
            logger.debug("无法直接查询 CoreGraphics 屏幕权限，尝试 Quartz: %s", exc)

    from Quartz import CGPreflightScreenCaptureAccess
    return bool(CGPreflightScreenCaptureAccess())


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
        SCREENSHOT_ENABLED = _preflight_screen_capture()
    except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError):
        # 两种权限查询方式都不可用时退回一次性 screencapture 检测
        try:
            import subprocess
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
                tmp = f.name
            try:
                result = subprocess.run(
                    ["screencapture", "-x", "-R", "0,0,1,1", tmp],
                    timeout=3, capture_output=True,
                )
                ok = result.returncode == 0 and os.path.getsize(tmp) > 0
            finally:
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
_MIN_DAEMON_VERSION = 2


def _retire_outdated_daemon() -> None:
    """若 socket 上存在旧版（< _MIN_DAEMON_VERSION）常驻截图 daemon，平滑替换以免长期拖慢取帧。"""
    try:
        from utils.screen_capture_daemon_client import (
            SOCKET_PATH,
            get_daemon_info,
            request_shutdown,
        )
        info = get_daemon_info(timeout=1.0)
        if not info:
            return
        ver = int(info.get("version") or 1)
        if ver >= _MIN_DAEMON_VERSION:
            return
        old_pid = info.get("pid")
        logger.info(f"[屏幕截图] 检测到旧版截图 daemon (pid={old_pid}, v{ver} < v{_MIN_DAEMON_VERSION})，准备平滑升级")
        if not request_shutdown(timeout=1.0) and isinstance(old_pid, int) and old_pid > 1 and old_pid != os.getpid():
            # v1 daemon 未实现 shutdown RPC：校验命令行确为 screen_capture_daemon.py 后发送 SIGTERM
            import signal
            import subprocess
            try:
                ps = subprocess.run(
                    ["ps", "-p", str(old_pid), "-o", "command="],
                    capture_output=True, text=True, timeout=2,
                )
                if "screen_capture_daemon.py" in (ps.stdout or ""):
                    os.kill(old_pid, signal.SIGTERM)
            except (OSError, subprocess.SubprocessError, ValueError, TypeError) as e:
                logger.debug(f"[_retire_outdated_daemon] 终止旧 daemon 失败: {e}")
        # 等待旧 socket 释放（最多 1.5s）
        import time
        for _ in range(15):
            if not os.path.exists(SOCKET_PATH):
                break
            time.sleep(0.1)
    except Exception as e:
        logger.debug(f"[_retire_outdated_daemon] 忽略异常: {e}")


# @link:block FnUtilsScreenCaptureEnsureDaemonRunning_8f9c2b = Structure
def ensure_daemon_running() -> bool:
    """确保常驻截图 daemon 在运行。

    启动一次后按需保活：daemon 退出（或 socket 消失）时自动拉起；
    发现旧版 daemon 占用 socket 时自动平滑替换到新版（原生 Quartz 引擎）。
    """
    global _DAEMON_PROC, _daemon_checked
    if sys.platform != "darwin":
        return False
    with _daemon_lock:
        # 已在运行（进程活着）→ 直接复用
        if _DAEMON_PROC is not None and _DAEMON_PROC.poll() is None:
            return True
        _retire_outdated_daemon()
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
def capture_screen_bytes(max_width: int = 1280, region: tuple = None, *, fresh: bool = False) -> Optional[bytes]:
    """截取屏幕返回 PNG bytes（支持 region=(x,y,w,h) 裁剪）

    优先从常驻 screen_capture_daemon 取帧（全项目唯一截图入口，macOS 只授权一次），
    daemon 不可用（未启动/超时）时回退本地 screencapture。

    macOS 上 PIL ImageGrab 走 X11 会主动打印 "could not create image from display"（except 拦不住），
    因此 macOS 直接用 screencapture 命令，不再调 ImageGrab。
    """
    from infra.local_session import entering_credentials
    if not SCREENSHOT_ENABLED or entering_credentials():
        return None

    # 优先走 daemon（避免每次启动 screencapture 触发权限确认）
    from utils.screen_capture_daemon_client import get_frame_bytes
    options = {"fresh": True} if fresh else {}
    daemon_bytes = get_frame_bytes(max_width=max_width, region=region, **options)
    if daemon_bytes is not None:
        return None if entering_credentials() else daemon_bytes

    # daemon 不可用时尝试拉起一次（首次请求时懒启动），仍失败则本地截图
    ensure_daemon_running()
    from utils.screen_capture_daemon_client import get_frame_bytes as _get_frame
    daemon_bytes = _get_frame(max_width=max_width, region=region, **options)
    if daemon_bytes is not None:
        return None if entering_credentials() else daemon_bytes

    if entering_credentials():
        return None
    img = _grab_image(max_width, region)
    if entering_credentials():
        return None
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
    """抓取并处理图像（缩放/裁剪）。macOS 跳过 ImageGrab（X11 报错）与废弃的 Quartz。"""
    if sys.platform == "darwin":
        try:
            img = _try_screencapture()
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError):
            img = None
    else:
        try:
            img = _try_imagegrab()
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError):
            img = None
        if img is None:
            try:
                img = _try_screencapture()
            except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError):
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
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError):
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
