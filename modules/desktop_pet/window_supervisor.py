"""桌宠窗口进程监管 — 后端统一拉起/停止/看护 Qt 桌宠窗口进程。

背景：桌宠窗口（frontend/pet_launch.py）此前由 Qt 主窗口直接 Popen 拉起，
存在三个问题：崩溃后无人重启、Web 页看不到进程状态、多处拉起会出双窗口。
本监管器收编所有权，Qt 主窗口改为调后端接口（见 frontend/main.py）。

- 桌宠进程本身是纯展示客户端（透明 Qt 窗口 + WebEngine 渲染后端下发的
  live2d 页面）：无模型、无记忆、无状态。杀掉重开不丢任何东西，
  后端 PetEngine 照常思考（气泡经轮询/SSE 照常送达）。
- 后端退出：登记进 infra.process_registry 随 lifespan 收编；桌宠自身的
  backend 绑定 watchdog（pid 文件）兜底。
- 后端重启：桌宠凭 pid 文件绑定跟随新后端（cortex/watchdog.py），
  新后端启动后经 PID 文件收编（adopt），窗口不闪断。

线程安全：start/stop/status/monitor 共用一把锁。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from utils.logger import setup_logger

logger = setup_logger("pet_window_supervisor")

_PET_SCRIPT = "pet_launch.py"
_MONITOR_INTERVAL = 5.0
_STOP_TIMEOUT = 3.0
# 连续异常死亡超过上限则放弃自动重启（防无显示器等必死环境空转拉起）
_MAX_DEATH_STREAK = 5
_DEATH_WINDOW = 600.0
_CACHED_QT_PYTHON: Optional[str] = None


def _python_has_pyqt6(exe_path: str) -> bool:
    """无子进程快速判断指定 Python 解释器所在环境是否安装了 PyQt6（避免污染 Popen 且零启动开销）。"""
    try:
        real = Path(os.path.realpath(exe_path))
        prefix = real.parent.parent  # .../bin/python3 -> ...
        for pattern in (
            "lib/python*/site-packages/PyQt6",
            "Lib/site-packages/PyQt6",
        ):
            for match in prefix.glob(pattern):
                if match.is_dir():
                    return True
        # 也检查符号链接所在目录的 prefix（如 venv / conda bin 链接）
        link_prefix = Path(exe_path).parent.parent
        if link_prefix != prefix:
            for pattern in (
                "lib/python*/site-packages/PyQt6",
                "Lib/site-packages/PyQt6",
            ):
                for match in link_prefix.glob(pattern):
                    if match.is_dir():
                        return True
    except OSError as _exc:
        logger.debug("[_python_has_pyqt6] 扫描 site-packages 目录失败: %s", _exc)
    return False


def _resolve_qt_python() -> str:
    """选择能导入 PyQt6 的 Python 解释器（解决后端在 .venv 无 PyQt6 而系统/conda Python 有 PyQt6 导致桌宠起即崩的问题）。"""
    global _CACHED_QT_PYTHON
    env_py = (os.environ.get("CORTEX_PET_PYTHON") or "").strip()
    if env_py and os.path.isfile(env_py):
        return env_py
    if _CACHED_QT_PYTHON and os.path.isfile(_CACHED_QT_PYTHON):
        return _CACHED_QT_PYTHON
    try:
        if importlib.util.find_spec("PyQt6") is not None:
            _CACHED_QT_PYTHON = sys.executable
            return sys.executable
    except (ImportError, ValueError, AttributeError) as _exc:
        logger.debug("[_resolve_qt_python] find_spec(PyQt6) 失败: %s", _exc)

    if sys.platform == "win32":
        candidates = [
            shutil.which("python"),
            shutil.which("py"),
            shutil.which("python3"),
        ]
    else:
        candidates = [
            shutil.which("python3"),
            "/opt/anaconda3/bin/python3",
            "/opt/miniconda3/bin/python3",
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
        ]
    seen = {os.path.realpath(sys.executable)}
    for cand in candidates:
        if not cand or not os.path.isfile(cand):
            continue
        real = os.path.realpath(cand)
        if real in seen:
            continue
        seen.add(real)
        if _python_has_pyqt6(cand):
            _CACHED_QT_PYTHON = cand
            logger.info(f"[PetWindow] 后端解释器缺少 PyQt6，自动改用 {cand} 拉起桌宠窗口")
            return cand
    return sys.executable


# @link:block FnModulesDesktopPetWindowSupervisorProjectRoot_274a1b = Structure
def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


# @link:block FnModulesDesktopPetWindowSupervisorPidFile_17c01a = Structure
def _pid_file() -> Path:
    return Path.home() / ".cortex" / "pet_window_pid.json"


# @link:block FnModulesDesktopPetWindowSupervisorLogFile_aff832 = Structure
def _log_file() -> Path:
    return Path.home() / ".cortex" / "pet_window.log"


def _win32_pid_alive(pid: int) -> bool:
    """Windows 零依赖进程存活检查（规避 os.kill(pid, 0) 在 Windows 上误报/异常）。"""
    import ctypes

    windll = getattr(ctypes, "windll", None)
    kernel32 = getattr(windll, "kernel32", None) if windll is not None else None
    if kernel32 is None or not hasattr(kernel32, "OpenProcess"):
        return False
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # ERROR_ACCESS_DENIED(5) 说明进程存在但当前无权限查询
        get_err = getattr(kernel32, "GetLastError", None)
        return bool(callable(get_err) and int(get_err() or 0) == 5)
    try:
        exit_code = ctypes.c_uint32(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return int(exit_code.value) == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


# @link:block FnModulesDesktopPetWindowSupervisorPidAlive_743555 = Structure
def _pid_alive(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False
    if sys.platform == "win32":
        return _win32_pid_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ValueError, OverflowError):
        return False


# @link:block FnModulesDesktopPetWindowSupervisorSettingsPetEnabled_f74c46 = Structure
def _settings_pet_enabled() -> bool:
    """持久化的桌宠总开关（~/.cortex/settings.json，缺省 True）。

    读取失败时按启用处理：调用方还有 CORTEX_DISABLE_PET 兜底，配置读不到
    不应把桌宠永久卡死。
    """
    try:
        from config.settings import settings as _settings
        return bool(getattr(_settings, "DESKTOP_PET_ENABLED", True))
    except (ImportError, TypeError, ValueError, KeyError, AttributeError):
        return True


# @link:block FnModulesDesktopPetWindowSupervisorPidIsPet_715915 = Structure
def _pid_is_pet(pid: int) -> bool:
    """校验 PID 确为桌宠进程（防 PID 复用误杀），失败时保守返回 False。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False
    if sys.platform == "win32":
        try:
            import psutil

            cmdline = " ".join(psutil.Process(pid).cmdline() or [])
            return _PET_SCRIPT in cmdline or "--pet-window" in cmdline
        except Exception as _exc:
            logger.debug("[_pid_is_pet] Windows psutil 校验 PID 失败: %s", _exc)
            return False
    try:
        r = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=5,
        )
        out = r.stdout or ""
        return _PET_SCRIPT in out or "--pet-window" in out
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return False


# @link:block FnModulesDesktopPetWindowSupervisorTerminatePid_900b2b = Structure
def _terminate_pid(pid: int, timeout: float = _STOP_TIMEOUT) -> bool:
    """跨平台优雅终止 → 等待 → 强杀（Windows 避免调用不存在的 SIGKILL）。"""
    import math as _math
    import signal as _signal
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False
    try:
        timeout_val = float(timeout)
        if not _math.isfinite(timeout_val) or timeout_val < 0.0:
            timeout_val = _STOP_TIMEOUT
    except (TypeError, ValueError):
        timeout_val = _STOP_TIMEOUT
    if sys.platform == "win32":
        try:
            import psutil

            proc = psutil.Process(pid)
            proc.terminate()
            try:
                proc.wait(timeout=timeout_val)
                return True
            except psutil.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1.5)
                except psutil.TimeoutExpired:
                    pass
                return not _pid_alive(pid)
            except psutil.NoSuchProcess:
                return True
        except Exception as _exc:
            logger.debug("[_terminate_pid] Windows psutil 终止失败，回退 taskkill: %s", _exc)
            no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T"],
                    capture_output=True, timeout=5, creationflags=no_win,
                )
            except (OSError, subprocess.SubprocessError) as _tk_exc:
                logger.debug("[_terminate_pid] taskkill 优雅终止失败: %s", _tk_exc)
            deadline = time.monotonic() + timeout_val
            while time.monotonic() < deadline:
                if not _pid_alive(pid):
                    return True
                time.sleep(0.2)
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True, timeout=5, creationflags=no_win,
                )
            except (OSError, subprocess.SubprocessError) as _tk_exc:
                logger.debug("[_terminate_pid] taskkill 强制终止失败: %s", _tk_exc)
            time.sleep(0.2)
            return not _pid_alive(pid)
    try:
        os.kill(pid, _signal.SIGTERM)
    except OSError:
        return True
    deadline = time.monotonic() + timeout_val
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.2)
    try:
        os.kill(pid, _signal.SIGKILL)
    except OSError as _exc:
        logger.debug("[_terminate_pid] 忽略 OSError: %s", _exc)
    time.sleep(0.3)
    return not _pid_alive(pid)


class PetWindowSupervisor:
    """桌宠窗口进程监管器（单例，懒启动监控线程）。"""

    _instance: Optional["PetWindowSupervisor"] = None
    _instance_lock = threading.Lock()

# @link:block FnModulesDesktopPetWindowSupervisorInit_223949 = Structure
    def __init__(self):
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None  # 本监管器拉起的进程
        self._adopted_pid: Optional[int] = None         # 收编的外部进程（无 Popen 句柄）
        self._expected = False      # 用户期望运行中（stop() 置 False，崩溃不改）
        self._started_at: float = 0.0
        self._restarts = 0
        self._death_streak = 0
        self._last_death: float = 0.0
        self._last_exit_code: Optional[int] = None
        self._gave_up = False       # 连续崩溃超限，停止自动重启
        self._monitor_started = False
        self._monitor_stop = threading.Event()

# @link:block FnModulesDesktopPetWindowSupervisorGetInstance_af7ece = Structure
    @classmethod
    def get_instance(cls) -> "PetWindowSupervisor":
        """端口优先取桌宠窗口守护：接管 ``pet_window_supervisor`` 端口 = 换掉全部调用点。

        内置单例挪进 ``_builtin_instance``，bootstrap 给这条端口的 provider 指的也是
        它 —— 指回本函数就是 端口→本函数→端口 的一调用即递归，那种接线由
        scripts/seam_catalogue.py 在生成目录时判错。
        """
        from infra.tool_manager.service_registry import get_capability

        factory = get_capability("pet_window_supervisor")
        if factory is not None:
            return factory()
        return cls._builtin_instance()

# @link:block FnModulesDesktopPetWindowSupervisorBuiltinInstance_fe9a8c = Structure
    @classmethod
    def _builtin_instance(cls) -> "PetWindowSupervisor":
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    # ── 查询 ──

# @link:block FnModulesDesktopPetWindowSupervisorCurrentPid_d458f0 = Structure
    def _current_pid(self) -> Optional[int]:
        if self._proc is not None:
            return self._proc.pid
        return self._adopted_pid

# @link:block FnModulesDesktopPetWindowSupervisorAliveLocked_4f0791 = Structure
    def _alive_locked(self) -> bool:
        if self._proc is not None:
            return self._proc.poll() is None
        if self._adopted_pid is not None:
            return _pid_alive(self._adopted_pid)
        return False

# @link:block FnModulesDesktopPetWindowSupervisorStatus_5d91af = Structure
    def status(self) -> Dict[str, Any]:
        """进程状态（每次调用顺带收编/清理，保持自洽）。"""
        with self._lock:
            self._adopt_if_needed_locked()
            pid = self._current_pid()
            running = self._alive_locked()
            if not running:
                # 进程没了：清理句柄，退出码留档（下次 start 重置）
                if self._proc is not None:
                    try:
                        self._last_exit_code = self._proc.poll()
                    except OSError as _exc:
                        logger.debug("[status] 读取桌宠进程退出码失败: %s", _exc)
                    self._proc = None
                self._adopted_pid = None
                pid = None
            return {
                "running": running,
                "pid": pid,
                "expected": self._expected,
                "restarts": self._restarts,
                "exit_code": self._last_exit_code,
                "started_at": self._started_at or None,
                "gave_up_auto_restart": self._gave_up,
                "log_path": str(_log_file()),
            }

    # ── 启动 / 停止 ──

# @link:block FnModulesDesktopPetWindowSupervisorStart_9f460a = Structure
    def start(self) -> Dict[str, Any]:
        """确保桌宠窗口进程运行（已在跑则直接返回）。"""
        if os.environ.get("CORTEX_DISABLE_PET", "0") == "1":
            return {"ok": False, "reason": "CORTEX_DISABLE_PET=1，桌宠已禁用"}
        # 遵循上次的设置：总开关关闭时不再拉起窗口进程。
        # 否则前端每次启动都会自动弹出一个用户已经关掉的桌宠。
        if not _settings_pet_enabled():
            return {"ok": False, "reason": "DESKTOP_PET_ENABLED=false，桌宠已关闭（遵循上次设置）"}
        self._ensure_monitor()
        with self._lock:
            self._expected = True
            self._gave_up = False
            self._death_streak = 0
            self._adopt_if_needed_locked()
            if self._alive_locked():
                return {"ok": True, "already_running": True, "pid": self._current_pid()}
            proc = self._spawn_locked()
            if proc is None:
                self._expected = False
                return {"ok": False, "reason": "拉起桌宠进程失败，见 pet_window.log"}
            self._proc = proc
            self._adopted_pid = None
            self._started_at = time.time()
            self._last_exit_code = None
            self._write_pid_file_locked(proc.pid)
            try:
                from infra.process_registry import register
                register("pet_window", proc)
            except Exception as e:
                logger.warning(f"[PetWindow] 子进程登记失败，退出时可能残留 pid={proc.pid}: {e}")
            logger.info(f"[PetWindow] 已拉起桌宠窗口进程 pid={proc.pid}")
            return {"ok": True, "already_running": False, "pid": proc.pid}

# @link:block FnModulesDesktopPetWindowSupervisorStop_b6dd2f = Structure
    def stop(self) -> Dict[str, Any]:
        """停止桌宠窗口进程（用户主动关闭，不再自动重启；耗时等待放锁外并回收 SIGKILL 子进程）。"""
        with self._lock:
            self._expected = False
            self._adopt_if_needed_locked()
            pid = self._current_pid()
            proc, self._proc = self._proc, None
            self._adopted_pid = None
            try:
                from infra.process_registry import unregister
                unregister("pet_window")
            except (ImportError, OSError, RuntimeError) as _exc:
                logger.debug("[stop] 注销进程登记表跳过: %s", _exc)
            self._clear_pid_file_locked(pid)
        stopped = True
        stop_error = ""
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=_STOP_TIMEOUT)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired as _exc:
                            logger.debug("[stop] 忽略 subprocess.TimeoutExpired: %s", _exc)
                exit_code = proc.poll()
                if exit_code is None:
                    stopped = False
                    stop_error = f"桌宠进程 pid={pid} 未能在超时内退出"
                with self._lock:
                    self._last_exit_code = exit_code
            except Exception as e:
                stopped = False
                stop_error = str(e)
                logger.warning(f"[PetWindow] 停止进程异常: {e}")
        elif pid is not None:
            # 二次核验 PID 仍为桌宠进程，防止 PID 复用误杀无关进程
            if _pid_is_pet(pid):
                if not _terminate_pid(pid):
                    stopped = False
                    stop_error = f"桌宠进程 pid={pid} 未能终止"
            with self._lock:
                self._last_exit_code = None
        else:
            return {"ok": True, "already_stopped": True}
        if not stopped:
            logger.error(f"[PetWindow] 停止桌宠窗口进程失败 pid={pid}: {stop_error}")
            return {"ok": False, "pid": pid, "reason": stop_error}
        logger.info(f"[PetWindow] 已停止桌宠窗口进程 pid={pid}")
        return {"ok": True, "pid": pid}

    # ── 内部 ──

# @link:block FnModulesDesktopPetWindowSupervisorAdoptIfNeededLocked_779492 = Structure
    def _adopt_if_needed_locked(self) -> None:
        """无句柄时尝试经 PID 文件收编存活的老窗口（后端重启/外部拉起）。"""
        if self._proc is not None or self._adopted_pid is not None:
            return
        try:
            data = json.loads(_pid_file().read_text(encoding="utf-8"))
            pid = int(data.get("pid", 0))
        except (OSError, ValueError, TypeError, KeyError):
            return
        if pid > 1 and _pid_alive(pid) and _pid_is_pet(pid):
            self._adopted_pid = pid
            if not self._started_at:
                try:
                    self._started_at = float(data.get("started_at", 0) or 0)
                except (TypeError, ValueError, KeyError, AttributeError, IndexError):
                    self._started_at = 0.0
            logger.info(f"[PetWindow] 收编存活桌宠窗口 pid={pid}")
        else:
            #  stale 文件：进程已死或 PID 复用成别的进程，只清文件不动进程
            try:
                _pid_file().unlink()
            except OSError as _exc:
                logger.debug("[_adopt_if_needed_locked] 删除过期 PID 文件失败: %s", _exc)

# @link:block FnModulesDesktopPetWindowSupervisorSpawnLocked_44b013 = Structure
    def _spawn_locked(self) -> Optional[subprocess.Popen]:
        is_frozen = bool(getattr(sys, "frozen", False))
        script = _project_root() / "frontend" / _PET_SCRIPT
        if not is_frozen and not script.is_file():
            logger.error(f"[PetWindow] 桌宠脚本不存在: {script}")
            return None
        env = dict(os.environ)
        # 父进程看护交给监管器（本进程），禁用 pet 自身的 getppid 看护，
        # 避免后端重启（父进程更换）时桌宠被误杀；后端绑定 watchdog 保留，
        # 后端彻底退出时桌宠仍会跟随退出。
        env["CORTEX_PET_NO_WATCHDOG"] = "1"
        log_path = _log_file()
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            logf = open(log_path, "w", encoding="utf-8")
        except (OSError, ValueError) as e:
            logger.error(f"[PetWindow] 日志文件打不开: {e}")
            return None
        try:
            cmd = [sys.executable, "--pet-window"] if is_frozen else [_resolve_qt_python(), str(script)]
            popen_kwargs: Dict[str, Any] = {
                "cwd": str(_project_root()),
                "env": env,
                "stdout": logf,
                "stderr": subprocess.STDOUT,
                "start_new_session": (os.name != "nt"),
            }
            if sys.platform == "win32":
                # Windows 下避免弹出黑框；不与 DETACHED_PROCESS 混用（MSDN 规定二者互斥）
                popen_kwargs["creationflags"] = (
                    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                )
            proc = subprocess.Popen(cmd, **popen_kwargs)
            return proc
        except (OSError, subprocess.SubprocessError, ValueError, TypeError) as e:
            logger.error(f"[PetWindow] Popen 失败: {e}")
            try:
                logf.close()
            except OSError as _exc:
                logger.debug("[_spawn_locked] 关闭日志文件句柄失败: %s", _exc)
            return None
        finally:
            # Popen 成功后父进程侧关闭文件句柄（子进程持有自己的 dup）
            try:
                logf.close()
            except OSError as _exc:
                logger.debug("[_spawn_locked] 释放父进程日志句柄失败: %s", _exc)

# @link:block FnModulesDesktopPetWindowSupervisorWritePidFileLocked_63dfae = Structure
    def _write_pid_file_locked(self, pid: int) -> None:
        tmp = None
        try:
            p = _pid_file()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
            tmp.write_text(
                json.dumps({"pid": pid, "started_at": self._started_at}),
                encoding="utf-8",
            )
            os.replace(tmp, p)
        except (OSError, ValueError, TypeError, KeyError) as e:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            logger.warning(f"[PetWindow] PID 文件写入失败: {e}")

# @link:block FnModulesDesktopPetWindowSupervisorClearPidFileLocked_99f4da = Structure
    def _clear_pid_file_locked(self, pid: Optional[int]) -> None:
        try:
            p = _pid_file()
            if not p.exists():
                return
            if pid is not None:
                try:
                    if int(json.loads(p.read_text(encoding="utf-8")).get("pid", 0)) != pid:
                        return  # 不是我们管理的 PID，不动
                except (OSError, json.JSONDecodeError, ValueError, TypeError) as _exc:
                    logger.debug("[_clear_pid_file_locked] 校验 PID 文件失败，按过期清理: %s", _exc)
            p.unlink()
        except OSError as _exc:
            logger.debug("[_clear_pid_file_locked] 删除 PID 文件失败: %s", _exc)

    # ── 崩溃看护 ──

# @link:block FnModulesDesktopPetWindowSupervisorEnsureMonitor_7c5e8e = Structure
    def _ensure_monitor(self) -> None:
        with self._lock:
            if self._monitor_started:
                return
            self._monitor_started = True
        t = threading.Thread(target=self._monitor_loop, daemon=True, name="pet-window-monitor")
        t.start()

# @link:block FnModulesDesktopPetWindowSupervisorMonitorLoop_4001fe = Structure
    def _monitor_loop(self) -> None:
        while not self._monitor_stop.wait(_MONITOR_INTERVAL):
            try:
                self._monitor_tick()
            except Exception as e:
                logger.debug(f"[PetWindow] 监控 tick 异常 (非致命): {e}")

# @link:block FnModulesDesktopPetWindowSupervisorMonitorTick_5d35eb = Structure
    def _monitor_tick(self) -> None:
        with self._lock:
            if not self._expected or self._gave_up:
                return
            self._adopt_if_needed_locked()
            if self._alive_locked():
                return
            # 意外死亡：记录并重启（退避 + 上限）
            now = time.monotonic()
            if self._last_death > 0.0 and now - self._last_death > _DEATH_WINDOW:
                self._death_streak = 0
            self._death_streak += 1
            self._last_death = now
            if self._proc is not None:
                try:
                    self._last_exit_code = self._proc.poll()
                except OSError as _exc:
                    logger.debug("[_monitor_tick] 读取桌宠退出码失败: %s", _exc)
                self._proc = None
            self._adopted_pid = None
            if self._death_streak > _MAX_DEATH_STREAK:
                self._gave_up = True
                logger.error(
                    f"[PetWindow] 桌宠窗口连续崩溃 {self._death_streak} 次，"
                    f"停止自动重启（exit={self._last_exit_code}，见 pet_window.log），"
                    f"可手动点「打开桌面宠物」重试"
                )
                return
            logger.warning(
                f"[PetWindow] 桌宠窗口意外退出 (exit={self._last_exit_code})，"
                f"正在重启（第 {self._restarts + 1} 次）"
            )
            proc = self._spawn_locked()
            if proc is None:
                return
            self._proc = proc
            self._started_at = time.time()
            self._last_exit_code = None
            self._restarts += 1
            self._write_pid_file_locked(proc.pid)
            try:
                from infra.process_registry import register
                register("pet_window", proc)
            except Exception as e:
                logger.warning(f"[PetWindow] 子进程登记失败，退出时可能残留 pid={proc.pid}: {e}")

# @link:block FnModulesDesktopPetWindowSupervisorShutdown_cd6fb8 = Structure
    def shutdown(self) -> None:
        """后端退出时调用：停监控 + 终止窗口（幂等）。"""
        self._monitor_stop.set()
        self.stop()


# @link:block FnModulesDesktopPetWindowSupervisorGetPetWindowSupervisor_6d38c6 = Structure
def get_pet_window_supervisor() -> PetWindowSupervisor:
    return PetWindowSupervisor.get_instance()
