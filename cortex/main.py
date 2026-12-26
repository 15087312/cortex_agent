"""
cortex — 一键启动 Cortex Agent 后端 + CLI 终端

用法:
  cortex                    # 启动后端 + TUI
  cortex --port 9000        # 指定端口
  cortex --no-tui           # 只启动后端（无 TUI）
  cortex --api-url http://x:8080  # 连接已有后端
"""
import argparse
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path


# @link:block BootProbe = Loop(Retrieve · Guard · Throttle)
def _wait_for_server(url: str, timeout: int = 120, proc=None) -> bool:
    """启动初期快速探测 /health，初始化较慢时降低轮询频率；子进程提前退出则立即返回 False。"""
    import urllib.request
    import urllib.error

    start = time.monotonic()
    last_report = 0.0
    req = urllib.request.Request(f"{url}/health", method="GET")
    while (elapsed := time.monotonic() - start) < timeout:
        if proc is not None and proc.poll() is not None:
            print(f"✗ 后端进程已提前退出（退出码 {proc.returncode}）", file=sys.stderr)
            return False
        try:
            with urllib.request.urlopen(req, timeout=min(2, timeout - elapsed)) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError, ConnectionError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_wait_for_server] 忽略 (urllib.error.URLError, OSError, ConnectionError): %s", _exc)
        if elapsed >= 5 and elapsed - last_report >= 5:
            last_report = elapsed
            print(f"⏳ 后端初始化中... 已等待 {int(elapsed)}s")
        remaining = timeout - (time.monotonic() - start)
        if remaining <= 0:
            break
        interval = 0.05 if elapsed < 5 else 0.5
        time.sleep(min(interval, remaining))
    return False


# @link:block FnCortexMainPortInUse_8991cc = Structure
def _port_in_use(port: int) -> bool:
    """检查端口是否被占用"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


# @link:block FnCortexMainGetProjectRoot_646a02 = Structure
def _get_project_root() -> Path:
    """获取项目根目录（包含 api/main.py 的目录）"""
    env_root = os.environ.get("CORTEX_ROOT")
    if env_root:
        return Path(env_root)
    current = Path(__file__).resolve().parent
    for _ in range(5):
        if (current / "api" / "main.py").exists():
            return current
        current = current.parent
    return Path(__file__).resolve().parent.parent


def _safe_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    if not raw or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        print(f"⚠ 环境变量 {name}={raw!r} 不是有效整数，使用默认值 {default}", file=sys.stderr)
        return default


# @link:block FnCortexMainParseArgs_ce6bef = Structure
def parse_args():
    parser = argparse.ArgumentParser(
        prog="cortex",
        description="Cortex Agent — 多智能体运行时后端与 CLI 启动器",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  cortex                         # 启动后端 + TUI
  cortex --qt                    # 启动后端 + Qt 桌面客户端
  cortex --port 9000             # 指定后端端口
  cortex --no-tui                # 只启动后端（API 服务模式）
  cortex --api-url http://x:8080 # 连接已有的远程后端
  cortex --api-key my-key        # 指定 API 密钥
        """,
    )
    parser.add_argument("--version", "-v", action="version", version=f"cortex {_get_cli_version()}")
    parser.add_argument("--port", "-p", type=int,
                        default=_safe_int_env("SERVER_PORT", 8080),
                        help="后端监听端口 (默认: 8080)")
    parser.add_argument("--host", default=os.environ.get("SERVER_HOST", "127.0.0.1"),
                        help="后端监听地址 (默认: 127.0.0.1)")
    parser.add_argument("--api-url", default=None,
                        help="连接已有的后端（跳过自动启动）")
    parser.add_argument("--api-key", default=os.environ.get("SIMPLE_API_KEY", ""),
                        help="API 认证密钥")
    parser.add_argument("--model", default=None, help="指定主模型")
    parser.add_argument("--no-tui", action="store_true",
                        help="只启动后端，不启动 TUI")
    parser.add_argument("--qt", "--desktop", action="store_true",
                        help="启动后端 + Qt 桌面客户端")
    parser.add_argument("--workers", type=int,
                        default=_safe_int_env("MAX_WORKERS", 1),
                        help="后端 worker 数 (默认: 1，限流依赖单进程内存计数，强制最大为 1)")
    return parser.parse_args()


def _get_cli_version() -> str:
    try:
        from cortex.version import get_version_string
        return get_version_string()
    except Exception:
        return "unknown"


# @link:block BootStart = Guard · Tool
def start_backend(args) -> subprocess.Popen:
    """启动后端 uvicorn 子进程"""
    # 限流依赖单进程内存计数，强制 workers=1
    if args.workers > 1:
        print(f"⚠ workers={args.workers} 不支持（限流依赖单进程内存计数），已降为 1")
        args.workers = 1

    project_root = _get_project_root()
    env = os.environ.copy()
    env["SERVER_PORT"] = str(args.port)
    env["SERVER_HOST"] = args.host
    env["MAX_WORKERS"] = str(args.workers)
    if args.api_key:
        env["SIMPLE_API_KEY"] = args.api_key

    cmd = [
        sys.executable, "-m", "uvicorn", "api.main:app",
        "--host", args.host,
        "--port", str(args.port),
        "--workers", str(args.workers),
        "--log-level", "info",
    ]
    return subprocess.Popen(cmd, cwd=str(project_root), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _client_host(host: str) -> str:
    """将通配绑定地址归一为本机可连接地址（Windows 下连接 0.0.0.0 会报 WinError 10049）。"""
    return "127.0.0.1" if host in ("0.0.0.0", "::", "") else host


# @link:block FnCortexMainLaunchTui_4a20ed = Structure
def launch_tui(args, *, replace_process: bool = True):
    """启动 TUI（连接远程时可替换进程；自托管后端时用 subprocess.run 以保留 stderr 管道与优雅停机）。"""
    api_url = args.api_url or f"http://{_client_host(args.host)}:{args.port}"
    cmd = [sys.executable, "-m", "cli_tui.main", "--api-url", api_url]
    if args.api_key:
        cmd.extend(["--api-key", args.api_key])
    if args.model:
        cmd.extend(["--model", args.model])
    if replace_process:
        return os.execvp(sys.executable, cmd)
    return subprocess.run(cmd)


# @link:block FnCortexMainLaunchQt_784bef = Structure
def _launch_qt(args, api_url, backend_proc, cleanup) -> None:
    """启动 Qt 桌面客户端（与后端并行，不等 /health）。

    代理 server.py 与 Qt main.py 启动后，前端自行通过 _ensure_backend/bind_backend
    等待后端就绪；本函数阻塞等待窗口关闭，窗口关闭时一并停止后端与代理。
    """
    from utils.startup_timer import mark as _mark, report as _report
    project_root = _get_project_root()
    frontend_dir = project_root / "frontend"
    server_script = str(frontend_dir / "server.py")
    main_script = str(frontend_dir / "main.py")

    child_env = os.environ.copy()
    child_env["SERVER_PORT"] = str(args.port)
    if args.api_key:
        child_env["SIMPLE_API_KEY"] = args.api_key
    if backend_proc is not None and isinstance(getattr(backend_proc, "pid", None), int) and backend_proc.pid > 1:
        # 显式把后端 PID 透传给代理与 Qt 客户端：
        # 1) server.py 的 bind_backend() 立即命中，不再阻塞 2s 等 backend_pid.json；
        # 2) frontend/main.py 的 _ensure_backend() 得知后端已由启动器拉起，不再重复起第二个 uvicorn 导致 Errno 48。
        child_env["CORTEX_BACKEND_PID"] = str(backend_proc.pid)

    print("🚀 启动前端代理 (server.py)...")
    import subprocess as _sp
    front_server = _sp.Popen(
        [sys.executable, server_script],
        cwd=str(project_root),
        env=child_env,
        stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
    )
    # 代理是纯静态服务器，端口起来即可；轮询而非固定 sleep(1)
    if not _wait_port(8765, timeout=5):
        print("⚠ 前端代理启动较慢，继续拉起窗口（前端会重试）")
    _mark("前端代理就绪")

    print("🪟 打开桌面窗口...")
    import subprocess as _sp2
    desktop_proc = _sp2.Popen(
        [sys.executable, main_script],
        cwd=str(project_root),
        env=child_env,
    )
    _mark("Qt 进程 spawn")
    _report("cortex --qt 启动耗时（到窗口 spawn）")

    _cleaned = False

    def _stop_all_qt_children():
        nonlocal _cleaned
        if _cleaned:
            return
        _cleaned = True
        for proc in (front_server, desktop_proc):
            try:
                if proc.poll() is None:
                    proc.terminate()
            except OSError as _exc:
                import logging as _logging; _logging.getLogger(__name__).debug("[_stop_all_qt_children] 终止子进程失败: %s", _exc)
        if backend_proc is not None:
            try:
                if backend_proc.poll() is None:
                    backend_proc.terminate()
                    try:
                        backend_proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        backend_proc.kill()
            except OSError as _exc:
                import logging as _logging; _logging.getLogger(__name__).debug("[_stop_all_qt_children] 终止后端进程失败: %s", _exc)

# @link:block FnCortexMainQtCleanup_422e6a = Structure
    def qt_cleanup(signum=None, frame=None):
        _stop_all_qt_children()
        sys.exit(0)

    signal.signal(signal.SIGINT, qt_cleanup)
    signal.signal(signal.SIGTERM, qt_cleanup)
    try:
        desktop_proc.wait()
    except KeyboardInterrupt:
        qt_cleanup()
    finally:
        # 窗口正常退出（Cmd+Q 等）后也优雅停掉代理与后端，避免后端靠 orphan-watchdog os._exit 残留陈旧 PID 文件
        _stop_all_qt_children()


# @link:block FnCortexMainWaitPort_e20514 = Structure
def _wait_port(port: int, timeout: float = 5.0) -> bool:
    """轮询端口是否监听（替代固定 sleep，端口就绪即返回）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _port_in_use(port):
            return True
        time.sleep(0.05)
    return False


# @link:block FnCortexMainMain_8efae2 = Structure
def main():
    from utils.startup_timer import mark as _mark
    _mark("CLI 参数解析")  # 注意：进程起点→此处含 Python 解释器启动+import

    args = parse_args()

    # 防残留: 让所有子进程监控本进程 PID，父进程被强杀后子进程自动退出
    os.environ.setdefault("CORTEX_PARENT_PID", str(os.getpid()))

    # ── 模式 1: 连接已有后端 ──
    if args.api_url:
        if getattr(args, "qt", False) is True:
            print(f"🚀 Qt 模式：连接已有后端 {args.api_url}...")
            _launch_qt(args, args.api_url, backend_proc=None, cleanup=lambda *_: sys.exit(0))
        elif args.no_tui:
            print(f"连接到: {args.api_url}  (Ctrl+C 退出)")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
        else:
            launch_tui(args)
        return

    # ── 模式 2: 自动启动后端 ──
    api_url = f"http://{_client_host(args.host)}:{args.port}"

    # 端口被占用 → 不再盲目终止未知进程，直接报错退出并提示安全处理方式
    if _port_in_use(args.port):
        print(
            f"✗ 端口 {args.port} 已被其他进程占用。为避免误杀无关服务，启动器已停止自动终止进程。\n"
            f"  请选择：\n"
            f"    1. 使用 --api-url {api_url} 连接已有后端\n"
            f"    2. 使用 --port <其他端口> 指定空闲端口启动\n"
            f"    3. 手动确认进程归属并停止后再重试",
            file=sys.stderr,
        )
        sys.exit(1)

    # 启动后端
    print(f"🚀 启动 Cortex Agent (:{args.port})...")
    backend_proc = start_backend(args)
    # 端口同步：写入发现文件，供前端代理/WS/pet 动态读取（后端可能回退端口）
    try:
        from utils.port_discovery import save_backend_port
        save_backend_port(args.port)
    except Exception as e:
        print(f"⚠ 写入后端端口发现文件失败，前端代理可能连错端口: {e}", file=sys.stderr)

    # 读取后端初始化日志（TUI 启动后切换为静默缓冲，避免冲花全屏终端界面）
    import threading
    _stderr_muted = threading.Event()
# @link:block FnCortexMainDrainStderr_93dba6 = Structure
    def _drain_stderr(proc):
        try:
            for line in proc.stderr:
                if not _stderr_muted.is_set():
                    sys.stderr.write(line.decode(errors="replace"))
                    sys.stderr.flush()
        except (ValueError, OSError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_drain_stderr] 忽略 (ValueError, OSError): %s", _exc)
    threading.Thread(target=_drain_stderr, args=(backend_proc,), daemon=True).start()

    # 清理函数（静默停止，不打印多余提示）
# @link:block FnCortexMainCleanup_2f056d = Structure
    def cleanup(signum=None, frame=None):
        backend_proc.terminate()
        try:
            backend_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            backend_proc.kill()
        sys.exit(0)

    signal.signal(signal.SIGINT, cleanup)
    signal.signal(signal.SIGTERM, cleanup)

    _mark("后端进程 spawn + 端口探测")

    # ── --qt 快速路径：不阻塞等 /health，直接拉起前端 ──
    # Qt 页面本身不需要后端完全就绪即可显示（Chat 页无 health 守卫，依赖后端的页面
    # 自带 2s×60s 轮询守卫），且 frontend/main.py 有 _ensure_backend + bind_backend
    # 自行等待后端 PID/health。后端 lifespan 里的 OCR 同步初始化（≤180s）不该挡住窗口。
    if args.qt:
        print("🚀 Qt 模式：前端与后端并行启动（窗口无需等后端完全就绪）...")
        _launch_qt(args, api_url, backend_proc, cleanup)
        return  # _launch_qt 内部会 wait() 到窗口关闭

    # 非 --qt（TUI / --no-tui）：仍需等 /health 确认后端可用
    print("⏳ 等待后端就绪...")
    if _wait_for_server(api_url, timeout=120, proc=backend_proc):
        _mark("后端 /health 就绪")  # 关键门闩：这一段通常最慢
        print(f"✓ 后端就绪: {api_url}")
    else:
        print("✗ 后端启动失败或超时（120s）。请检查：")
        print("   1. 后端是否异常退出（查看上方日志）")
        print("   2. 视觉模型加载是否过慢（可切换到 API 后端或设 VISION_BACKEND=api）")
        backend_proc.terminate()
        try:
            backend_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            backend_proc.kill()
        sys.exit(1)

    if args.no_tui:
        print(f"\n📡 API: {api_url}")
        print(f"   健康检查: {api_url}/health")
        print(f"   指标:     {api_url}/metrics")
        print("   Ctrl+C 停止\n")
        try:
            backend_proc.wait()
        except KeyboardInterrupt:
            cleanup()
    else:
        _stderr_muted.set()
        try:
            launch_tui(args, replace_process=False)
        finally:
            _stderr_muted.clear()
            cleanup()


if __name__ == "__main__":
    main()
