"""screen_capture_daemon 客户端 — 从常驻采集进程取帧

所有截图调用点应优先走本模块：连接 daemon socket 取最新帧（PNG bytes），
失败（daemon 未运行/超时/权限未授）时返回 None，由调用方回退本地截图。

避免每个进程各自调用 screencapture（macOS 每次调用都会触发一次
屏幕录制权限确认），收敛为 daemon 内一次授权、一次截图。
"""
import base64
import json
import os
import socket
import threading
import time
from typing import Optional

from utils.logger import setup_logger

logger = setup_logger("screen_capture_client")

SOCKET_PATH = os.environ.get(
    "CORTEX_SCREEN_CAPTURE_SOCKET",
    "/tmp/cortex_screen_capture.sock",
)
# 单次请求超时（秒）。热帧走 stale-while-revalidate <50ms 返回；
# 冷启动首帧 screencapture(-t jpg) 约 2.7s，5.0s 既覆盖首帧又远小于 MCP 父进程 20s 超时。
DEFAULT_TIMEOUT = 5.0
_DAEMON_START_LOCK = threading.Lock()


# @link:block FnUtilsScreenCaptureDaemonClientEnsureDaemon_3cd4ad = Structure
def _ensure_daemon() -> bool:
    """socket 不存在时尝试拉起 daemon（幂等：daemon 自己处理 bind 竞态）。

    任意进程（后端/MCP 子进程等）都能拉起；若已有 daemon 在服务，新进程的
    bind 会失败并自动退出，不互相误杀。
    """
    if os.path.exists(SOCKET_PATH):
        return True
    with _DAEMON_START_LOCK:
        if os.path.exists(SOCKET_PATH):
            return True
        try:
            import subprocess
            import sys
            daemon_path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "infra", "screen_capture_daemon.py",
            )
            if not os.path.exists(daemon_path):
                return False
            subprocess.Popen(
                [sys.executable, daemon_path],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return True
        except Exception as e:
            logger.debug(f"拉起截图 daemon 失败: {e}")
            return False


# @link:block FnUtilsScreenCaptureDaemonClientRpc_0831e8 = Structure
def _rpc(method: str, params: dict = None, timeout: float = DEFAULT_TIMEOUT) -> Optional[dict]:
    """向 daemon 发送一行 JSON 请求，读取一行响应。失败返回 None。"""
    if not os.path.exists(SOCKET_PATH):
        if not _ensure_daemon():
            return None
        time.sleep(0.2)  # 等 daemon 完成 bind
    for attempt in (0, 1):
        try:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(timeout)
            try:
                client.connect(SOCKET_PATH)
                req = json.dumps({"id": 1, "method": method, "params": params or {}}) + "\n"
                client.sendall(req.encode())
                with client.makefile("r") as f:
                    line = f.readline()
                if not line:
                    return None
                return json.loads(line)
            finally:
                try:
                    client.close()
                except OSError as _swallowed_err:
                    logger.debug(f"[_rpc] ignored OSError: {_swallowed_err}")
        except (ConnectionRefusedError, FileNotFoundError):
            # daemon 可能刚启动/竞态，稍等重试一次
            if attempt == 0:
                time.sleep(0.3)
                continue
            _warn_throttled("daemon 未就绪（连接被拒/socket 消失）")
            return None
        except Exception as e:
            _warn_throttled(f"daemon 通信失败: {e}")
            return None
    return None

# 避免高并发下反复 connect 失败刷日志：首次 warning，之后 30s 内静默
_last_warn_ts = [0.0]
_warn_lock = threading.Lock()


# @link:block FnUtilsScreenCaptureDaemonClientWarnThrottled_622801 = Structure
def _warn_throttled(msg: str):
    now = time.time()
    with _warn_lock:
        if now - _last_warn_ts[0] > 30.0:
            _last_warn_ts[0] = now
            logger.warning(msg)


# @link:block FnUtilsScreenCaptureDaemonClientPing_0b39d3 = Structure
def ping(timeout: float = DEFAULT_TIMEOUT) -> bool:
    """健康检查：daemon 是否在线"""
    resp = _rpc("ping", timeout=timeout)
    return bool(resp and "result" in resp and resp["result"].get("ok"))


# @link:block FnUtilsScreenCaptureDaemonClientGetInfo_7a1c42 = Structure
def get_daemon_info(timeout: float = 1.5) -> Optional[dict]:
    """返回在线 daemon 的元信息（pid / version / backend）；不在线返回 None。"""
    if not os.path.exists(SOCKET_PATH):
        return None
    resp = _rpc("ping", timeout=timeout)
    if resp and "result" in resp and resp["result"].get("ok"):
        return resp["result"]
    return None


# @link:block FnUtilsScreenCaptureDaemonClientRequestShutdown_51f8e2 = Structure
def request_shutdown(timeout: float = 1.5) -> bool:
    """请求在线 daemon 优雅退出（用于版本升级替换旧 daemon）。"""
    if not os.path.exists(SOCKET_PATH):
        return False
    resp = _rpc("shutdown", timeout=timeout)
    return bool(resp and "result" in resp and resp["result"].get("ok"))


# @link:block Daemon_GetFrameBytes = Emit
def get_frame_bytes(
    max_width: int = 1280,
    region: tuple = None,
    timeout: float = DEFAULT_TIMEOUT,
    *, fresh: bool = False,
) -> Optional[bytes]:
    """从 daemon 取最新帧，返回 PNG bytes；失败返回 None。"""
    started = time.time()
    params: dict = {"max_width": max_width}
    if fresh:
        params["fresh"] = True
    if region and len(region) == 4:
        params["region"] = list(region)
    resp = _rpc("frame", params, timeout=timeout)
    if not resp or "result" not in resp:
        return None
    try:
        # 旧版 daemon 可能在 TTL 内忽略 fresh，不能把过期画面交给执行器。
        if fresh and float(resp["result"].get("ts", 0)) < started:
            return None
        return base64.b64decode(resp["result"]["png"])
    except Exception:
        return None


# @link:block Daemon_GetFrameBase64 = Emit
def get_frame_base64(
    max_width: int = 1280,
    region: tuple = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Optional[str]:
    """从 daemon 取最新帧，返回 base64 PNG；失败返回 None。"""
    params: dict = {"max_width": max_width}
    if region and len(region) == 4:
        params["region"] = list(region)
    resp = _rpc("frame", params, timeout=timeout)
    if not resp or "result" not in resp:
        return None
    return resp["result"].get("png")
