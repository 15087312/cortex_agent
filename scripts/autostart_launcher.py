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
    subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "api.main:app",
         "--host", host, "--port", str(port), "--log-level", "info"],
        cwd=PROJECT_ROOT,
        stdout=open(os.path.join(PROJECT_ROOT, "data", "logs", "backend.log"), "a") if os.path.isdir(os.path.join(PROJECT_ROOT, "data", "logs")) else subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )


# @link:block FnScriptsAutostartLauncherStartFrontend_cac103 = Structure
def _start_frontend():
    main_py = os.path.join(PROJECT_ROOT, "frontend", "main.py")
    if os.path.exists(main_py):
        subprocess.Popen(
            [sys.executable, main_py],
            cwd=PROJECT_ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )


# @link:block FnScriptsAutostartLauncherMain_bd4821 = Structure
def main():
    _start_backend()
    _start_frontend()


if __name__ == "__main__":
    main()
