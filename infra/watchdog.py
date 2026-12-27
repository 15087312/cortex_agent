"""防残留 — 父进程/后端进程存活监控

位置说明：原在 cortex/watchdog.py，已下沉 infra。它是**纯基础设施**（只依赖
标准库，零项目内 import），实际消费者是 api、infra.mcp、infra.screen_capture_daemon、
frontend —— cortex 自身并不使用。留在 cortex 下会让 infra → cortex 形成反向依赖，
与 cortex → infra 构成逻辑循环。cortex/watchdog.py 保留同名转发壳。

背景: `cortex` 用 subprocess 拉起 uvicorn 后端 / 前端服务等子进程。
若 cortex 被强杀（kill -9 / 崩溃），SIGINT/SIGTERM 处理器不会执行，
子进程会变成孤儿持续占用内存和端口。

原理（两层）:
1. 父进程监控: cortex 启动子进程时注入 CORTEX_PARENT_PID 环境变量（指向自己）。
   各子进程导入本模块后，启动一个守护线程定期用 os.kill(pid, 0) 探测
   父进程是否存活；父进程消失则 os._exit(0) 自杀。
2. 后端锚定: 后端启动时把自身 PID 写入 ~/.cortex/backend_pid.json，
   所有卫星进程（前端代理/Qt/桌宠/截图 daemon/MCP server 等）通过
   CORTEX_BACKEND_PID 环境变量或 PID 文件绑定后端；后端消失则自动退出。
   这样无论从哪里启动（cortex / Qt / 手动 / 开机自启），只要后端死了，
   所有卫星进程都会跟着退出，不会残留。

后端锚定的优先级: CORTEX_BACKEND_PID 环境变量 > ~/.cortex/backend_pid.json。
- 环境变量由启动方（cortex / Qt）在拉起子进程时注入；
- PID 文件由后端 lifespan 启动时写入、退出时删除 —— 后端被 kill -9 时
  文件会残留，因此绑定线程在探测到「进程不存在」时才自杀，探测到
  「PID 被别的进程复用」时重新读取文件（后端正常重启的场景）。

特性: 两者都不可用时自动禁用（手动独立运行不受影响）。
"""
import json
import logging
import os
import sys
import tempfile
import threading
import time

logger = logging.getLogger("watchdog")

_ENV_KEY = "CORTEX_PARENT_PID"
_BACKEND_ENV_KEY = "CORTEX_BACKEND_PID"
_BACKEND_PID_FILE = os.path.join(os.path.expanduser("~"), ".cortex", "backend_pid.json")
_DEFAULT_INTERVAL = 2.0

_started = False
_bound_lock = threading.Lock()
_bound = False


# @link:block FnInfraWatchdogParentAlive_161c3d = Structure
def _parent_alive(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False
    if sys.platform == "win32":
        import ctypes

        windll = getattr(ctypes, "windll", None)
        kernel32 = getattr(windll, "kernel32", None) if windll is not None else None
        if kernel32 is None or not hasattr(kernel32, "OpenProcess"):
            return True
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            get_err = getattr(kernel32, "GetLastError", None)
            return bool(callable(get_err) and int(get_err() or 0) == 5)
        try:
            code = ctypes.c_uint32(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return int(code.value) == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


# @link:block FnInfraWatchdogReadBackendPidFile_742012 = Structure
def _read_backend_pid_file() -> int:
    """读 ~/.cortex/backend_pid.json，返回后端 PID（缺失/损坏返回 0）"""
    try:
        with open(_BACKEND_PID_FILE, "r", encoding="utf-8") as f:
            return int(json.load(f).get("pid") or 0)
    except FileNotFoundError:
        # 正常状态：后端尚未启动，或已正常退出并清理了发现文件。
        # 这不是异常，尤其 bind_backend(fail_after>0) 会轮询读取，不能刷 warning。
        return 0
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as e:
        logger.warning(f"[watchdog] PID 文件读取失败，按未绑定处理: {e}")
        return 0


# @link:block FnInfraWatchdogWriteBackendPidFile_d4abaf = Structure
def write_backend_pid_file(pid: int) -> None:
    """后端启动时调用：原子把自身 PID 写入发现文件（避免并发读写截断/拼接损坏 JSON）"""
    tmp_path = None
    try:
        parent_dir = os.path.dirname(_BACKEND_PID_FILE)
        os.makedirs(parent_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".backend_pid_", suffix=".tmp", dir=parent_dir)
        fd_owned = True
        try:
            f = os.fdopen(fd, "w", encoding="utf-8")
            fd_owned = False  # fd 所有权已移交文件对象，避免异常时重复 close
            with f:
                json.dump({"pid": int(pid), "ts": time.time()}, f)
        except (OSError, ValueError, TypeError, KeyError):
            if fd_owned:
                try:
                    os.close(fd)
                except OSError as _exc:
                    logger.debug("[write_backend_pid_file] 忽略 OSError: %s", _exc)
            raise
        os.replace(tmp_path, _BACKEND_PID_FILE)
        tmp_path = None
    except Exception as e:
        # 写失败 = 所有卫星进程无法锚定后端，静默等于埋下孤儿进程
        logger.warning(f"[watchdog] PID 文件写入失败，卫星进程可能无法锚定后端: {e}")
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError as _exc:
                logger.debug("[write_backend_pid_file] 忽略 OSError: %s", _exc)


# @link:block FnInfraWatchdogClearBackendPidFile_d274ed = Structure
def clear_backend_pid_file(pid: int = 0) -> None:
    """后端正常退出时调用：删除发现文件（仅当文件里的 PID 仍是自己时）"""
    try:
        current = _read_backend_pid_file()
        if pid and current and current != pid:
            return  # 文件已被新后端接管，不删
        os.unlink(_BACKEND_PID_FILE)
    except FileNotFoundError as _exc:
        logger.debug("[clear_backend_pid_file] 忽略 FileNotFoundError: %s", _exc)
    except (OSError, ValueError, TypeError, KeyError) as e:
        # 正常退出时没删掉 PID 文件 → 下次后端启动的卫星可能读到陈旧 PID 自杀
        logger.warning(f"[watchdog] PID 文件清理失败，可能残留陈旧锚点: {e}")


# @link:block FnInfraWatchdogResolveBackendPid_5ac1c8 = Structure
def _resolve_backend_pid() -> int:
    """解析要绑定的后端 PID：环境变量优先，其次 PID 文件。0 = 不可用

    PID 文件可能因上次后端异常退出（kill -9 / os._exit）残留陈旧死 PID；
    若不校验存活，新启动的卫星进程会立即绑到死 PID，2s 后被 _bind_watch 误杀。
    """
    raw = os.environ.get(_BACKEND_ENV_KEY, "").strip()
    if raw:
        try:
            return int(raw)
        except (TypeError, ValueError) as _exc:
            logger.debug("[_resolve_backend_pid] 忽略 (TypeError, ValueError): %s", _exc)
    pid = _read_backend_pid_file()
    if pid > 1 and not _parent_alive(pid):
        return 0
    return pid


# @link:block FnInfraWatchdogBindWatch_13e70b = Structure
def _bind_watch(backend_pid: int, interval: float) -> None:
    """绑定线程主体：后端死亡 → 自杀；PID 被复用 → 跟随新 PID"""
    current = backend_pid
    while True:
        time.sleep(interval)
        if _parent_alive(current):
            continue
        # 探测的 PID 已不存在。若是环境变量绑定的，直接自杀（精确）。
        if os.environ.get(_BACKEND_ENV_KEY, "").strip():
            os._exit(0)
            return  # 测试中 os._exit 被 mock 时由此退出循环
        # PID 文件绑定的：可能是后端被强杀（残留文件），也可能后端已正常
        # 重启到新 PID（文件被新后端覆盖）。重读文件跟随新后端。
        new_pid = _read_backend_pid_file()
        if new_pid and new_pid != current:
            current = new_pid
            continue
        os._exit(0)
        return  # 同上，仅为可测试性


# @link:block FnInfraWatchdogBindBackend_382484 = Structure
def bind_backend(interval: float = _DEFAULT_INTERVAL, fail_after: float = 30.0) -> bool:
    """卫星进程调用：绑定后端进程，后端退出/被强杀时自动退出。

    优先级: CORTEX_BACKEND_PID 环境变量 > ~/.cortex/backend_pid.json。
    两者都不可用（后端未运行且无环境变量）时:
    - fail_after > 0: 等待后端启动，超时后退出（给「先后端后卫星」的启动顺序兜底）
    - fail_after <= 0: 不启用绑定（保持现状，独立运行）
    已绑定则直接返回。
    """
    global _bound
    with _bound_lock:
        if _bound:
            return True
    backend_pid = _resolve_backend_pid()
    if backend_pid <= 1 or backend_pid == os.getpid():
        if fail_after <= 0:
            return False
        # 锁外等待后端启动（定期重读文件），避免阻塞其它调用线程
        deadline = time.time() + fail_after
        while time.time() < deadline:
            time.sleep(0.5)
            backend_pid = _resolve_backend_pid()
            if backend_pid > 1 and backend_pid != os.getpid():
                break
        if backend_pid <= 1 or backend_pid == os.getpid():
            return False
    with _bound_lock:
        if _bound:
            return True
        _bound = True
    threading.Thread(
        target=_bind_watch, args=(backend_pid, interval), daemon=True, name="backend-watchdog"
    ).start()
    return True


# @link:block FnInfraWatchdogEnable_9dea1c = Structure
def enable(interval: float = _DEFAULT_INTERVAL) -> bool:
    """按 CORTEX_PARENT_PID 环境变量启用父进程监控。已启用则直接返回。"""
    global _started
    if _started:
        return True
    raw = os.environ.get(_ENV_KEY, "").strip()
    if not raw:
        return False
    try:
        ppid = int(raw)
    except (TypeError, ValueError):
        return False
    if ppid <= 1 or ppid == os.getpid():
        return False

# @link:block FnInfraWatchdogWatch_6ca69e = Structure
    def _watch() -> None:
        while True:
            time.sleep(interval)
            if not _parent_alive(ppid):
                # 静默退出，不打印（避免 Ctrl+C 停止时多出日志）
                os._exit(0)

    threading.Thread(target=_watch, daemon=True, name="orphan-watchdog").start()
    _started = True
    return True
