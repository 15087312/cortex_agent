"""常驻屏幕采集进程 — 全项目唯一截图入口

背景：macOS 的 screencapture 命令每次调用都会触发系统「屏幕录制权限」确认。
原来 6+ 处（OCR/视觉/UI 检测/两个 MCP server）各自独立调 screencapture，
未授权时每次调用都弹窗。本 daemon 收敛为「一个进程持续运行 + 帧缓存」，
所有消费方通过 Unix socket 取帧，只在 daemon 内调用一次截图。

- 授权一次（daemon 归属到启动它的 app）后不再弹窗
- 串行处理请求，帧缓存避免 1s 内重复截图
- 独立脚本，自包含截图实现（不依赖项目其他模块）

用法（由 utils.screen_capture.init_screen_permission 自动拉起）:
    python infra/screen_capture_daemon.py
"""
import base64
import io
import json
import os
import socket
import stat
import sys
import threading
import time

# 独立脚本直接被 python infra/screen_capture_daemon.py 拉起时，sys.path[0] 是 infra/；
# 必须在导入 utils.logger 前把项目根注入 sys.path，否则任意子进程/非根目录拉起都会 ModuleNotFoundError。
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from utils.logger import setup_logger


logger = setup_logger(__name__)
SOCKET_PATH = os.environ.get(
    "CORTEX_SCREEN_CAPTURE_SOCKET",
    "/tmp/cortex_screen_capture.sock",
)
# 截图缓存有效期（秒）；超过后触发后台异步刷新（不阻塞调用方）
CACHE_TTL_SECONDS = float(os.environ.get("CORTEX_SCREEN_CAPTURE_TTL", "3.0"))
# 异步 stale-while-revalidate 最大容忍旧帧时长（秒）：
# 活跃消费期（如 screen_diff/monitor 每 1~3s 轮询）直接秒回缓存帧并后台刷新，
# 彻底消除客户端 2.5~4s 阻塞与超时；仅超过此空闲阈值（或显式 fresh=True）才同步等待新帧。
MAX_STALE_SECONDS = float(os.environ.get("CORTEX_SCREEN_CAPTURE_MAX_STALE", "30.0"))
# 并发请求排队上限：另一个连接正在同步截图时，最多等这么久；超时直接返回上一帧。
STALE_WAIT_SECONDS = float(os.environ.get("CORTEX_SCREEN_CAPTURE_WAIT", "2.0"))
# 单次截屏耗时超过此值打 warn，用于定位周期性取帧慢的根因。
SLOW_CAPTURE_WARN_SECONDS = 4.0
# daemon 协议/引擎版本号：客户端检测到旧版本（< DAEMON_VERSION）时自动平滑替换，
# 避免旧版（同步阻塞 + PNG 慢编码）常驻进程长期霸占 socket 拖慢取帧。
DAEMON_VERSION = 2
LOG_PREFIX = "[screen_capture_daemon]"
_LAST_CAPTURE_BACKEND = "screencapture_jpg"


# @link:block FnInfraScreenCaptureDaemonLog_d39725 = Structure
def _log(msg: str):
    sys.stderr.write(f"{LOG_PREFIX} {msg}\n")
    sys.stderr.flush()


def _guarded_capture():
    """Discard an in-flight capture if credential entry or private-view screen protection began while waiting for the OS."""
    from infra.local_session import screen_protected
    if screen_protected():
        return None
    image = _screencapture_image()
    return None if screen_protected() else image


# @link:block FnInfraScreenCaptureDaemonScreencaptureImage_eb383c = Structure
def _screencapture_image():
    """截取全屏，返回 PIL RGB Image 或 None（独立实现，避免依赖项目模块）。

    说明：
    - macOS 15+/26+ 上 Quartz CGDisplayCreateImage / CGWindowListCreateImage 已废弃，
      底层 XPC 兼容桥在高负载下会挂起 5~35s 且泄漏 500MB+ 内存，因此坚持走系统 screencapture。
    - 优先 `-x -C -t jpg`（硬件编码，~300KB，较 `-t png` 的 3.5~8.4s 提速 2~3 倍且稳定）；
      若 jpg 失败则自动回退 `-x -C -t png`。
    """
    global _LAST_CAPTURE_BACKEND
    try:
        import subprocess
        import tempfile

        from PIL import Image

        for fmt in ("jpg", "png"):
            with tempfile.NamedTemporaryFile(suffix=f".{fmt}", delete=False) as f:
                tmp_path = f.name
            try:
                t0 = time.time()
                result = subprocess.run(
                    ["screencapture", "-x", "-C", "-t", fmt, tmp_path],
                    capture_output=True, timeout=10,
                )
                elapsed = time.time() - t0
                if elapsed >= SLOW_CAPTURE_WARN_SECONDS:
                    _log(f"screencapture({fmt}) 单次耗时 {elapsed:.1f}s（>{SLOW_CAPTURE_WARN_SECONDS}s）")
                if result.returncode != 0 or not os.path.exists(tmp_path):
                    continue
                with open(tmp_path, "rb") as fh:
                    raw = fh.read()
                if not raw:
                    continue
                img = Image.open(io.BytesIO(raw))
                img.load()
                _LAST_CAPTURE_BACKEND = f"screencapture_{fmt}"
                return img.convert("RGB")
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError as _swallowed_err:
                    logger.debug(f"[_screencapture_image] ignored OSError: {_swallowed_err}")
        return None
    except Exception as e:
        _log(f"截图失败: {e}")
        return None


# @link:block FnInfraScreenCaptureDaemonCropResize_528928 = Structure
def _crop_resize(img, max_width, region):
    """按 region 裁剪、max_width 缩放，返回处理后的 Image"""
    if region and len(region) == 4:
        x, y, w, h = region
        img = img.crop((int(x), int(y), int(x) + int(w), int(y) + int(h)))
    if max_width:
        w, h = img.size
        if w > max_width:
            ratio = max_width / w
            img = img.resize((max_width, int(h * ratio)))
    return img


# @link:block FnInfraScreenCaptureDaemonToPngB64_ac47df = Structure
def _to_png_b64(img) -> str:
    buf = io.BytesIO()
    # compress_level=1 仍为无损标准 PNG，编码耗时较默认 level=6 减半（~40ms vs ~84ms）
    try:
        img.save(buf, format="PNG", compress_level=1)
    except TypeError:
        img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


class ScreenCaptureDaemon:
    """串行处理 Unix socket 请求：ping / frame / shutdown（带帧缓存与编码结果缓存）"""

# @link:block FnInfraScreenCaptureDaemonInit_4de47a = Structure
    def __init__(self, socket_path=SOCKET_PATH):
        self._socket_path = socket_path
        self._cached_img = None
        self._cached_ts = 0.0
        self._encoded_cache: dict = {}
        self._encoded_cache_ts = 0.0
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)  # 保护缓存 + 截图状态
        self._capturing = False
        self._shutdown = threading.Event()

    # ── 帧缓存与后台异步刷新 ──

# @link:block FnInfraScreenCaptureDaemonTriggerBgRefresh_8a1f32 = Structure
    def _trigger_bg_refresh(self) -> None:
        """在后台单线程异步刷新帧缓存（不阻塞调用方；已有刷新进行中时直接跳过）。"""
        with self._cv:
            if self._capturing or self._shutdown.is_set():
                return
            self._capturing = True

        def _worker():
            img = None
            try:
                img = _guarded_capture()
            finally:
                with self._cv:
                    if img is not None:
                        self._cached_img = img
                        self._cached_ts = time.time()
                        enc_cache = getattr(self, "_encoded_cache", None)
                        if enc_cache is not None:
                            enc_cache.clear()
                        self._encoded_cache_ts = self._cached_ts
                    self._capturing = False
                    self._cv.notify_all()

        threading.Thread(target=_worker, name="screen-capture-refresh", daemon=True).start()

# @link:block FnInfraScreenCaptureDaemonGetFrameForRequest_4c90b1 = Structure
    def _get_frame_for_request(self, force_fresh: bool = False):
        """面向 RPC 请求的取帧策略（stale-while-revalidate）：
        - 冷启动（尚无缓存）或 force_fresh=True 或缓存已极旧（>= MAX_STALE_SECONDS）：同步取新帧；
        - 缓存处于 [0, CACHE_TTL_SECONDS)：直接返回缓存（<1ms）；
        - 缓存处于 [CACHE_TTL_SECONDS, MAX_STALE_SECONDS)：立即触发后台异步刷新，
          同时直接返回当前缓存帧（<2ms），彻底消除周期性 2.5~4s 阻塞与客户端超时。
        """
        if not force_fresh:
            cached = None
            need_refresh = False
            with self._cv:
                if self._cached_img is not None:
                    age = time.time() - self._cached_ts
                    if age < CACHE_TTL_SECONDS:
                        return self._cached_img
                    if age < MAX_STALE_SECONDS:
                        cached = self._cached_img
                        need_refresh = not self._capturing
            if cached is not None:
                if need_refresh:
                    self._trigger_bg_refresh()
                return cached
        img = self._get_fresh_frame(force=force_fresh)
        if img is not None:
            return img
        # 同步截屏偶发失败且非强求新帧时，若仍有较近缓存帧则兜底返回，避免客户端报错跳帧
        if not force_fresh:
            with self._cv:
                if self._cached_img is not None and (time.time() - self._cached_ts) < MAX_STALE_SECONDS * 2:
                    return self._cached_img
        return None

# @link:block FnInfraScreenCaptureDaemonGetFreshFrame_28d2da = Structure
    def _get_fresh_frame(self, wait_budget: float = STALE_WAIT_SECONDS, *, force: bool = False):
        """返回帧；必要时截图。

        并发场景：若另一个连接正在截图，最多等待 wait_budget 秒，超时直接返回
        上一帧缓存（可能略旧），避免所有消费者排队到客户端超时后各自回退。
        """
        with self._cv:
            if not force and self._cached_img is not None and (time.time() - self._cached_ts) < CACHE_TTL_SECONDS:
                return self._cached_img
            if self._capturing:
                # 桌面操作必须在本次请求之后拍摄，不能沿用操作前已在途的帧。
                idle = self._cv.wait_for(lambda: not self._capturing, timeout=wait_budget)
                if not force:
                    return self._cached_img
                if not idle:
                    return None
            self._capturing = True

        img = None
        try:
            img = _guarded_capture()
        finally:
            with self._cv:
                if img is not None:
                    self._cached_img = img
                    self._cached_ts = time.time()
                    enc_cache = getattr(self, "_encoded_cache", None)
                    if enc_cache is not None:
                        enc_cache.clear()
                    self._encoded_cache_ts = self._cached_ts
                self._capturing = False
                self._cv.notify_all()
        return img

    # ── 请求处理 ──

# @link:block FnInfraScreenCaptureDaemonHandleRequest_f4621e = Structure
    def handle_request(self, req: dict) -> dict:
        method = req.get("method", "")
        req_id = req.get("id")

        if method == "ping":
            return {
                "id": req_id,
                "result": {
                    "ok": True,
                    "pid": os.getpid(),
                    "version": DAEMON_VERSION,
                    "backend": _LAST_CAPTURE_BACKEND,
                },
            }

        if method == "shutdown":
            self._shutdown.set()
            return {"id": req_id, "result": {"ok": True, "pid": os.getpid()}}

        if method == "frame":
            from infra.local_session import screen_protected
            if screen_protected():
                # 屏幕保护激活时立刻清空缓存帧，避免保护期前后的残帧被后续请求读回
                with self._cv:
                    self._cached_img = None
                    self._cached_ts = 0.0
                    enc_cache = getattr(self, "_encoded_cache", None)
                    if enc_cache is not None:
                        enc_cache.clear()
                    self._encoded_cache_ts = 0.0
                return {"id": req_id, "error": {"code": -32001, "message": "屏幕处于保护期（敏感录入或私聊观察中）"}}
            params = req.get("params") or {}
            img = self._get_frame_for_request(force_fresh=bool(params.get("fresh")))
            if screen_protected():
                with self._cv:
                    self._cached_img = None
                    self._cached_ts = 0.0
                    enc_cache = getattr(self, "_encoded_cache", None)
                    if enc_cache is not None:
                        enc_cache.clear()
                    self._encoded_cache_ts = 0.0
                return {"id": req_id, "error": {"code": -32001, "message": "屏幕处于保护期（敏感录入或私聊观察中）"}}
            if img is None:
                return {"id": req_id, "error": {"code": -32001, "message": "截图失败或权限未授予"}}
            try:
                max_width = params.get("max_width")
                region = params.get("region")
                region_key = tuple(region) if (region and len(region) == 4) else None
                cache_key = (max_width, region_key)

                # 在锁内原子绑定当前 img 对应的 frame_ts，防止后台刷新竞态把旧图缓存到新 ts 下
                with self._cv:
                    frame_ts = self._cached_ts if img is self._cached_img else 0.0
                    enc_cache = getattr(self, "_encoded_cache", None)
                    if enc_cache is None:
                        enc_cache = {}
                        self._encoded_cache = enc_cache
                        self._encoded_cache_ts = 0.0
                    if frame_ts and getattr(self, "_encoded_cache_ts", 0.0) == frame_ts and cache_key in enc_cache:
                        cached_payload = enc_cache[cache_key]
                        return {"id": req_id, "result": dict(cached_payload)}

                processed = _crop_resize(
                    img,
                    max_width=max_width,
                    region=region,
                )
                payload = {
                    "png": _to_png_b64(processed),
                    "ts": frame_ts,
                    "width": processed.size[0],
                    "height": processed.size[1],
                }
                with self._cv:
                    if frame_ts and self._cached_ts == frame_ts:
                        enc_cache = getattr(self, "_encoded_cache", None)
                        if enc_cache is None:
                            enc_cache = {}
                            self._encoded_cache = enc_cache
                        if getattr(self, "_encoded_cache_ts", 0.0) != frame_ts:
                            enc_cache.clear()
                            self._encoded_cache_ts = frame_ts
                        if len(enc_cache) < 8:
                            enc_cache[cache_key] = payload
                return {"id": req_id, "result": payload}
            except Exception as e:
                return {"id": req_id, "error": {"code": -32002, "message": f"帧处理失败: {e}"}}

        return {"id": req_id, "error": {"code": -32601, "message": f"未知方法: {method}"}}

    # ── socket 服务 ──

# @link:block FnInfraScreenCaptureDaemonServeConnection_5ec79e = Structure
    def _serve_connection(self, conn):
        try:
            conn.settimeout(30.0)
            with conn.makefile("rwb") as f:
                while not self._shutdown.is_set():
                    line = f.readline()
                    if not line:
                        break
                    try:
                        req = json.loads(line)
                        resp = self.handle_request(req)
                    except Exception as e:
                        resp = {"id": None, "error": {"code": -32700, "message": f"请求解析失败: {e}"}}
                    f.write((json.dumps(resp) + "\n").encode())
                    f.flush()
        except Exception as e:
            _log(f"连接处理异常: {e}")
        finally:
            try:
                conn.close()
            except OSError as _swallowed_err:
                logger.debug(f"[_serve_connection] ignored OSError: {_swallowed_err}")

# @link:block FnInfraScreenCaptureDaemonBindServer_3939aa = Structure
    def _bind_server(self):
        """绑定 Unix socket。处理多进程竞态：
        - bind 失败且已有 daemon 在服务（socket 可连）→ 本进程退出，不误杀他人
        - bind 失败且是残留 stale socket（不可连）→ 清理后重试一次
        探测时给其他 daemon 留出「bind 后 listen 前」的窗口（重试 3 次），
        避免把正在初始化的 daemon 误判为 stale 而抢占其 socket。
        返回 server 或 None（None 表示应退出，不进行服务）。
        """
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(self._socket_path)
            os.chmod(self._socket_path, 0o600)
            server.listen(8)
            try:
                self._bound_inode = os.stat(self._socket_path).st_ino
            except OSError:
                self._bound_inode = None
            return server
        except OSError:
            try:
                server.close()
            except OSError as _exc:
                logger.debug("[_bind_server] 忽略 OSError: %s", _exc)
            # 探测 socket：能连上说明已有 daemon 在服务（可能还在 bind/listen 途中，多探几次）
            for _ in range(3):
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    probe.settimeout(1)
                    probe.connect(self._socket_path)
                    _log("检测到已有 daemon 在服务，本进程退出")
                    return None
                except (OSError, TimeoutError, ValueError):
                    time.sleep(0.3)
                finally:
                    try:
                        probe.close()
                    except OSError as _exc:
                        logger.debug("[_bind_server] 忽略 OSError: %s", _exc)
            # 仍连不上 → stale socket → 清理后重试一次
            server2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                if os.path.exists(self._socket_path):
                    os.unlink(self._socket_path)
                server2.bind(self._socket_path)
                os.chmod(self._socket_path, 0o600)
                server2.listen(8)
                try:
                    self._bound_inode = os.stat(self._socket_path).st_ino
                except OSError:
                    self._bound_inode = None
                return server2
            except Exception as e:
                try:
                    server2.close()
                except OSError as _exc:
                    logger.debug("[_bind_server] 忽略 OSError: %s", _exc)
                _log(f"socket 绑定失败: {e}")
                return None

# @link:block FnInfraScreenCaptureDaemonRun_60843a = Structure
    def run(self):
        """启动 Unix socket 服务（阻塞，直到收到 shutdown）"""
        server = self._bind_server()
        if server is None:
            return
        server.settimeout(1.0)
        _log(f"监听 {self._socket_path}")

        # 独立线程监听 stdin（stdin EOF → 退出），兼容父进程退出场景。
        # /dev/null（手动后台运行 & 时）不算 EOF——避免被立即误杀；
        # 拿不到真实 fd（如 StringIO）时也不监听。
# @link:block FnInfraScreenCaptureDaemonWatchStdin_1a6df8 = Structure
        def _watch_stdin():
            try:
                if not sys.stdin.isatty():
                    try:
                        mode = os.fstat(sys.stdin.fileno())
                    except Exception:
                        return  # 无法判断 stdin 类型（如 StringIO）→ 不监听
                    if stat.S_ISCHR(mode.st_mode):
                        return  # /dev/null：不监听
                sys.stdin.read()
            except Exception as _swallowed_err:
                logger.debug(f"[_watch_stdin] ignored Exception: {_swallowed_err}")
            self._shutdown.set()

        threading.Thread(target=_watch_stdin, daemon=True).start()

        try:
            while not self._shutdown.is_set():
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._serve_connection, args=(conn,), daemon=True).start()
        except Exception as e:
            _log(f"主循环异常（不退出，继续服务）: {e}")
        finally:
            server.close()
            # 仅当 socket 路径仍指向本进程绑定的 inode 时清理，防止误删新 daemon 的 socket
            try:
                bound_ino = getattr(self, "_bound_inode", None)
                if os.path.exists(self._socket_path):
                    if bound_ino is None or os.stat(self._socket_path).st_ino == bound_ino:
                        os.unlink(self._socket_path)
            except OSError as _swallowed_err:
                logger.debug(f"[_watch_stdin] ignored OSError: {_swallowed_err}")
            _log("已退出")


# @link:block FnInfraScreenCaptureDaemonMain_f7f469 = Structure
def main():
    # 防残留: 后台线程异步绑定后端进程（env > ~/.cortex/backend_pid.json），
    # 绝不阻塞 socket bind（原来同步等待最多 30s 会让客户端前 30s 全部连不上 daemon）。
    def _bg_bind():
        try:
            from infra.watchdog import bind_backend
            bind_backend()
        except Exception as _swallowed_err:
            logger.debug(f"[main] ignored Exception: {_swallowed_err}")

    threading.Thread(target=_bg_bind, name="daemon-watchdog-bind", daemon=True).start()
    daemon = ScreenCaptureDaemon()
    daemon.run()


if __name__ == "__main__":  # pragma: no cover — 入口守卫，由 subprocess/启动脚本触发
    main()
