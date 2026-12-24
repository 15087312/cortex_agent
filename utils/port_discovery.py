"""端口发现与自动回退 — 后端启动时选择端口并落盘，消费方据此连接。

背景：8080 可能被残留进程占用，写死端口会导致 "address already in use" 崩溃。
方案：
- 显式指定 SERVER_PORT 且空闲 → 用指定端口；
- 否则交给操作系统分配任意空闲端口（bind 0，无固定范围）。
实际端口写入 ~/.cortex/backend_port.json；前端代理(server.py)/WebSocket/pet 读取。
"""
import json
import logging
import os
import socket
import tempfile


# CLI、前端代理和 Qt 都会读取端口，不应为此分别加载后端配置及凭据。
logger = logging.getLogger(__name__)
_PORT_FILE = os.path.join(os.path.expanduser("~"), ".cortex", "backend_port.json")
_HEALTH_TIMEOUT = 0.6


# @link:block FnUtilsPortDiscoveryIsFree_de905f = Structure
def _is_free(port: int) -> bool:
    """端口是否可绑定（空闲）

    探测必须绑定通配地址（0.0.0.0）且**不设** SO_REUSEADDR：
    - 绑 127.0.0.1 + REUSEADDR 在 macOS/BSD 上会误判空闲——当占用者是双栈
      IPv6 通配监听（如 `python -m http.server` 的 tcp46 *.8765）时该组合
      允许重叠绑定成功，但随后真正的 server 绑通配地址仍报 EADDRINUSE；
    - 通配可绑是回环绑定与通配绑定的共同前提，探测通过则后者必可绑。
      代价：仅剩 TIME_WAIT 残留连接的端口也会被判占用而回退——只是换端口，
      发现文件会同步实际端口，无功能损失。
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("0.0.0.0", port))
            return True
    except OSError:
        return False


# @link:block FnUtilsPortDiscoveryPickEphemeral_72a55f = Structure
def _pick_ephemeral() -> int:
    """向 OS 申请一个任意空闲端口（bind 0 → 内核分配，无固定范围）"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# @link:block FnUtilsPortDiscoveryPickFreePort_a03963 = Structure
def pick_free_port(preferred: int = 8080) -> int:
    """首选端口空闲则用之；否则交给 OS 分配任意空闲端口"""
    if preferred and _is_free(preferred):
        return preferred
    return _pick_ephemeral()


# @link:block FnUtilsPortDiscoverySaveBackendPort_eb9a10 = Structure
def save_backend_port(port: int) -> None:
    """把当前后端端口原子写入发现文件（供前端代理/WS/pet 读取）"""
    tmp_path = None
    try:
        parent_dir = os.path.dirname(_PORT_FILE)
        os.makedirs(parent_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".backend_port_", suffix=".tmp", dir=parent_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"port": int(port)}, f)
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            try:
                os.close(fd)
            except OSError as _exc:
                logger.debug("[save_backend_port] 忽略 OSError: %s", _exc)
            raise
        os.replace(tmp_path, _PORT_FILE)
        tmp_path = None
    except Exception as e:
        # 端口文件写不进去 → 前端代理/WS/桌宠会静默连默认 8080（实际端口可能已回退）
        logger.warning(f"[save_backend_port] 端口发现文件写入失败，前端可能连错端口 {_PORT_FILE} -> {port}: {e}", exc_info=True)
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError as _exc:
                logger.debug("[save_backend_port] 忽略 OSError: %s", _exc)


# @link:block FnUtilsPortDiscoveryReadBackendPort_c85ebd = Structure
def read_backend_port(default: int = 8080) -> int:
    """从发现文件读取后端端口；文件缺失/损坏返回 default"""
    try:
        with open(_PORT_FILE, "r", encoding="utf-8") as f:
            return int(json.load(f).get("port") or default)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return default


# @link:block FnUtilsPortDiscoveryProbeHealth_bd2520 = Structure
def probe_health(port: int, timeout: float = _HEALTH_TIMEOUT) -> bool:
    """探测该端口是否有一个健康的 Cortex 后端（GET /health）"""
    import urllib.request

    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{int(port)}/health", timeout=timeout
        ) as resp:
            return resp.status == 200
    except Exception:
        return False
