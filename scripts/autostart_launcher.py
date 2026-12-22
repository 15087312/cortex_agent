"""开机自启启动器 — 由 LaunchAgent 调用：拉起后端 + 前端桌面窗口

后端: uvicorn api.main:app (8080)
前端: frontend/main.py（Qt 主窗口，内含前端代理 + 桌宠）
"""
import os
import subprocess
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# @link:block FnScriptsAutostartLauncherStartBackend_acf245 = Structure
def _start_backend():
    port = os.environ.get("SERVER_PORT", "8080")
    # 默认只绑定本机回环（安全）：局域网/公网访问需显式设置 SERVER_HOST=0.0.0.0
    host = os.environ.get("SERVER_HOST", "127.0.0.1")
    try:
        if PROJECT_ROOT not in sys.path:
            sys.path.insert(0, PROJECT_ROOT)
        from utils.port_discovery import save_backend_port
        save_backend_port(int(port))
    except (ImportError, OSError, ValueError) as _exc:
        import logging as _logging; _logging.getLogger(__name__).warning("[_start_backend] 记录后端端口文件失败: %s", _exc)
    log_dir = os.path.join(PROJECT_ROOT, "data", "logs")
    if os.path.isdir(log_dir):
        with open(os.path.join(log_dir, "backend.log"), "a") as log_f:
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "api.main:app",
                 "--host", host, "--port", str(port), "--log-level", "info"],
                cwd=PROJECT_ROOT,
                stdout=log_f,
                stderr=subprocess.STDOUT,
            )
    else:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "api.main:app",
             "--host", host, "--port", str(port), "--log-level", "info"],
            cwd=PROJECT_ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
    return proc, port


# @link:block FnScriptsAutostartLauncherStartFrontend_cac103 = Structure
def _start_frontend(backend_pid=None, port=None):
    main_py = os.path.join(PROJECT_ROOT, "frontend", "main.py")
    if os.path.exists(main_py):
        env = os.environ.copy()
        if isinstance(backend_pid, int) and backend_pid > 1:
            # 告知 frontend/main.py 后端已由启动器拉起，避免抢跑再起第二个 uvicorn 触发 Errno 48
            env["CORTEX_BACKEND_PID"] = str(backend_pid)
        if port:
            env["SERVER_PORT"] = str(port)
        subprocess.Popen(
            [sys.executable, main_py],
            cwd=PROJECT_ROOT,
            env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )


# @link:block FnScriptsAutostartLauncherMain_bd4821 = Structure
def main():
    proc, port = _start_backend()
    _start_frontend(getattr(proc, "pid", None), port)


if __name__ == "__main__":
    main()
