# @link:block
import ssl
import http.client
import http.server
import queue as _queue
import select
import socket
import threading as _threading
import time
import urllib.request
import urllib.error
import os
import json
import sys
import socketserver

# 防残留:
# 1) 父进程监控: cortex 拉起本服务时注入 CORTEX_PARENT_PID，父进程被强杀则自动退出
# 2) 后端锚定由启动方负责：frontend/main.py 会先拉起后端、再显式 bind_backend；
#    server.py 直跑时在下面的 __main__ 里绑定。这里不能在 import 阶段绑定 ——
#    Qt 冷启动时 main.py 先 import server，此时后端尚未启动，bind_backend()
#    会阻塞等待 30s，导致窗口迟迟不出现（且启动计时从 main() 才开始，掩盖了这段耗时）。
import sys as _sys
import os as _os
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
try:
    from infra.watchdog import enable as _enable_orphan_watchdog
    _enable_orphan_watchdog()
except Exception as e:
    print(f"[WARN] 前端代理孤儿看门狗启用失败: {e}", file=_sys.stderr)

BACKEND_URL = "http://localhost:8080"
# 打包版（PyInstaller）：依赖解压在 sys._MEIPASS，frontend/dist 位于 _MEIPASS/frontend/dist；
# 开发版：server.py 就在 frontend/ 目录下。
if getattr(sys, "frozen", False):
    FRONTEND_DIR = os.path.join(getattr(sys, "_MEIPASS", ""), "frontend")
else:
    FRONTEND_DIR = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(FRONTEND_DIR, "dist")


def _resolve_backend_port() -> int:
    """解析后端实际端口：从发现文件读取（后端启动时写入，端口可能为 OS 随机分配）"""
    from utils.port_discovery import read_backend_port
    return read_backend_port()


BACKEND_PORT = _resolve_backend_port()
BACKEND_URL = f"http://127.0.0.1:{BACKEND_PORT}"

_MISSING_DIST_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8"><title>cortex</title></head>
<body style="font-family:system-ui;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;background:#111;color:#eee">
<div style="text-align:center;padding:24px">
<h2>前端未构建</h2>
<p>Vue 前端需要先执行构建：</p>
<pre style="background:#222;padding:12px;border-radius:8px">cd frontend && npm run build</pre>
</div>
</body></html>"""


class ProxyHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        # 优先服务 Vue 构建产物 dist/（Vite 输出，入口为打包后的 index.html）
        if os.path.isfile(os.path.join(DIST_DIR, "index.html")):
            self._serve_dir = DIST_DIR
        else:
            self._serve_dir = FRONTEND_DIR
        super().__init__(*args, directory=self._serve_dir, **kwargs)

    def _allowed_cors_origin(self) -> str:
        """仅回显受信任本机回环 Origin（行业规范：本地代理禁止 ACAO: *）。"""
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return ""
        from infra.local_session import local_origin
        if local_origin(origin):
            return origin
        extra = [o.strip() for o in os.getenv("CORTEX_ALLOWED_ORIGINS", "").split(",") if o.strip()]
        return origin if origin in extra else ""

    def _send_cors_headers(self) -> None:
        origin = self._allowed_cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _proxy_request(self, method):
        path = self.path[4:]
        # 代理监听所有网卡，保留真实远程来源，避免上游把远程请求当成本机。
        peer = getattr(self, "client_address", None)
        if peer and peer[0] not in ("127.0.0.1", "::1"):
            if "X-Forwarded-For" in self.headers:
                del self.headers["X-Forwarded-For"]
            self.headers["X-Forwarded-For"] = peer[0]
        # 动态读后端端口：后端可能回退/重启到不同端口（见 utils/port_discovery），
        # 每次请求实时读取发现文件，避免启动时固定的 BACKEND_URL 与后端脱节
        # 用 127.0.0.1 而非 localhost：macOS 上 localhost 可能解析 ::1(IPv6)，
        # 而后端只绑 IPv4 → 代理 502
        from utils.port_discovery import read_backend_port
        port = read_backend_port()
        if path.split("?")[0] == "/config/client-session" or path.startswith("/setup/sensitive/"):
            from infra.local_session import local_origin
            scheme = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
            origin = self.headers.get("Origin", "")
            if (not peer or peer[0] not in ("127.0.0.1", "::1") or
                    (method != "GET" and (not local_origin(origin) or origin != f"{scheme}://{self.headers.get('Host')}"
                     or self.headers.get("Sec-Fetch-Site") != "same-origin"))):
                self.send_error(403)
                return
        if path.startswith("/risk-view/"):
            from urllib.parse import urlsplit
            from infra.local_session import local_origin
            origin = (self.headers.get("Origin") or "").strip()
            fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            host_hdr = (self.headers.get("Host") or "").strip()
            host_ok = False
            if host_hdr and not any(ch.isspace() or ch in "/\\?#" for ch in host_hdr):
                try:
                    _hp = urlsplit(f"http://{host_hdr}")
                    host_ok = (
                        _hp.username is None
                        and _hp.hostname in ("127.0.0.1", "localhost", "::1")
                        and _hp.path == ""
                        and _hp.query == ""
                        and _hp.fragment == ""
                    )
                except ValueError:
                    host_ok = False
            if (
                not peer
                or peer[0] not in ("127.0.0.1", "::1")
                or not host_ok
                or (origin and not local_origin(origin))
                or fetch_site == "cross-site"
            ):
                self.send_error(403)
                return
            try:
                _cl = int(self.headers.get("Content-Length", 0))
            except ValueError:
                self.send_error(400)
                return
            if _cl < 0 or _cl > 65536:
                self.send_error(413)
                return
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length) if content_length else None
        # SSE 流式请求（桌宠对话等）必须逐 chunk 转发，不能 urlopen(timeout=3)+read() 缓冲
        is_sse = ('text/event-stream' in self.headers.get('Accept', '').lower()
                  or '/stream/' in path)
        if is_sse:
            self._proxy_sse(method, port, path, body)
        else:
            self._proxy_normal(method, port, path, body)

    def _client_gone(self) -> bool:
        """浏览器端是否已断开（刷新/关闭页面）。

        SSE 是单向长连接，客户端正常情况下不会再发数据；因此 socket 可读且
        `MSG_PEEK` 读到 EOF，就说明对端已经关闭。不能用「写失败」来发现断连：
        上游可能长时间没有新字节（比如桌宠两轮思考之间），期间根本没有写操作。
        """
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
        except (OSError, ValueError):
            return True
        if not readable:
            return False
        try:
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (BlockingIOError, InterruptedError):
            return False
        except OSError:
            return True

    def _proxy_sse(self, method, port, path, body):
        """SSE 长连接流式代理：逐 chunk 立即写出，不设读超时。

        链路健康保护：若上游 N 秒无任何字节（后端挂掉/僵死，如思考循环异常
        结束且未发 done），主动断开，避免浏览器请求永久挂起、页面状态卡死。

        关键：浏览器刷新/关页时必须**主动关闭上游连接**，否则后端 SSE 生成器
        永远看不到断连（uvicorn 只有在下一次 send 失败时才知道），桌宠这类
        `max_loop_rounds=0` 的持续思考会继续空转、并占住串行队列，导致重新打开
        页面后新请求排队拿不到任何 token（表现为「前端收不到消息」）。

        注意：/stream/ 路径下也有普通 JSON 接口（如 GET /stream/pet/history）。
        若按 SSE 方式转发（不发 Content-Length 且连接不关），浏览器无法判定
        响应结束 → 请求永久挂起 → 前端拿不到历史/配置。因此按上游响应的
        Content-Type 分流：JSON 一次性读全转发，event-stream 才走流式。
        """
        headers = {}
        for key, value in self.headers.items():
            if key.lower() not in ('host', 'content-length', 'connection'):
                headers[key] = value
        SSE_IDLE_TIMEOUT = 300  # 上游空闲（无字节）超时；正常思考间隔远小于此值
        conn = None
        resp = None
        up_sock = None
        headers_sent = False
        closing = _threading.Event()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.connect()
            up_sock = conn.sock  # 先留一份引用：Connection: close 响应会把它从 conn 上摘掉
            # 连接成功后放宽读超时：SSE 两帧之间可能静默数十秒（模型思考），
            # 沿用 5s 连接超时会把正常长连接误判成上游结束。
            if conn.sock is not None:
                conn.sock.settimeout(SSE_IDLE_TIMEOUT)
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            ctype = (resp.getheader('Content-Type') or '').lower()
            if 'text/event-stream' not in ctype:
                # 普通 JSON 响应：完整读出后带 Content-Length 转发（浏览器可正常结束请求）
                data = resp.read()
                self.send_response(resp.status)
                self.send_header('Content-Type', resp.getheader('Content-Type') or 'application/json')
                self.send_header('Content-Length', str(len(data)))
                if resp.getheader('Cache-Control'):
                    self.send_header('Cache-Control', resp.getheader('Cache-Control'))
                self._send_cors_headers()
                self.end_headers()
                headers_sent = True
                self.wfile.write(data)
                return
            self.send_response(resp.status)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'keep-alive')
            self._send_cors_headers()
            self.end_headers()
            headers_sent = True
            self.close_connection = True  # 流结束即关连接，客户端不必等 keep-alive 超时

            # 上游在独立线程里阻塞读，本线程只做「转发 + 断连检测」。
            # 不能用 select(resp.raw)：响应可能是 chunked / EOF 分隔，底层 socket
            # 不一定能从 HTTPResponse 上稳定取到（Connection: close 时 conn.sock=None）。
            chunks: "_queue.Queue" = _queue.Queue()

            def _pump_upstream():
                def _report_read_error(e):
                    # 浏览器主动断连触发 finally 关闭 resp/conn 时，HTTPResponse.read1
                    # 可能因 fp 已被置空抛出 AttributeError("'NoneType' object has no attribute 'close'")，
                    # 属于正常收尾，不再向已断开的浏览器发送错误帧或打印误报警告。
                    if not closing.is_set():
                        print(f"[WARN] SSE 上游读取失败，浏览器将收到错误帧: {e}", file=_sys.stderr)
                        chunks.put(f'event: error\ndata: {{"error": "上游读取失败: {e}"}}\n\n'.encode())

                try:
                    while not closing.is_set():
                        chunk = resp.read1(4096)
                        if not chunk:
                            break
                        chunks.put(chunk)
                except (http.client.HTTPException, OSError, ValueError, TypeError) as e:
                    _report_read_error(e)
                except AttributeError as e:
                    _report_read_error(e)
                finally:
                    chunks.put(None)  # 结束哨兵

            _threading.Thread(target=_pump_upstream, daemon=True).start()
            idle_deadline = time.time() + SSE_IDLE_TIMEOUT
            while True:
                # ① 浏览器端已断开 → 立刻退出循环，finally 关闭上游 → 后端收到断连
                if self._client_gone():
                    break
                # ② 等上游数据；0.5s 轮询一次，期间持续检查浏览器端
                try:
                    chunk = chunks.get(timeout=0.5)
                except _queue.Empty:
                    if time.time() > idle_deadline:
                        # 上游僵死：给前端一个终止帧，别让请求永久挂起
                        try:
                            self.wfile.write(
                                b'event: error\ndata: {"error":"backend idle timeout (proxy)"}\n\n')
                            self.wfile.flush()
                        except OSError as _exc:
                            import logging as _logging; _logging.getLogger(__name__).debug("[_proxy_sse] 写入超时终止帧失败: %s", _exc)
                        break
                    continue
                if chunk is None:
                    break
                idle_deadline = time.time() + SSE_IDLE_TIMEOUT
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_proxy_sse] 忽略 (BrokenPipeError, ConnectionResetError): %s", _exc)  # 前端断开，正常结束
        except OSError:
            # 上游连接失败/重置（后端未启动或启动中）：给前端一个可解析的终止帧
            if not headers_sent:
                try:
                    self.send_response(502)
                    self.send_header('Content-Type', 'text/event-stream')
                    self._send_cors_headers()
                    self.end_headers()
                    self.wfile.write(b'event: error\ndata: {"error":"backend unreachable (proxy)"}\n\n')
                    self.wfile.flush()
                except OSError as _exc:
                    import logging as _logging; _logging.getLogger(__name__).debug("[_proxy_sse] 写入 502 终止帧失败: %s", _exc)
        except Exception as e:
            import logging as _logging
            _logging.getLogger(__name__).debug("[_proxy_sse] 代理异常: %s", e)
            try:
                self.wfile.write(f'event: error\ndata: {{"error":"proxy: {e}"}}\n\n'.encode())
                self.wfile.flush()
            except OSError as _exc:
                _logging.getLogger(__name__).debug("[_proxy_sse] 写入代理异常帧失败: %s", _exc)
        finally:
            closing.set()
            # 关闭上游 = 让后端 ASGI 感知断连并取消生成器（桌宠队列任务随之取消）。
            #
            # 先 shutdown 再 close：上游静默期间（两轮思考之间）读取线程正阻塞在
            # resp.read1 里并握着 BufferedReader 的锁，直接 resp.close() 会等这把
            # 锁 → 代理线程被挂住（每条断连泄漏一个线程 + 一条上游连接）。
            # shutdown 让阻塞读立刻返回 EOF，之后 resp/conn 才能顺利关闭。
            if up_sock is not None:
                try:
                    up_sock.shutdown(socket.SHUT_RDWR)
                except Exception as _exc:
                    import logging as _logging; _logging.getLogger(__name__).debug("[_proxy_sse] shutdown 上游 socket 跳过: %s", _exc)
            if resp is not None:
                try:
                    resp.close()
                except Exception as _exc:
                    import logging as _logging; _logging.getLogger(__name__).debug("[_proxy_sse] 关闭上游响应失败: %s", _exc)
            if conn is not None:
                try:
                    conn.close()
                except Exception as _exc:
                    import logging as _logging; _logging.getLogger(__name__).debug("[_proxy_sse] 关闭上游连接失败: %s", _exc)

    def _proxy_normal(self, method, port, path, body):
        if path.startswith("/risk-view/"):
            # 私聊只读窗口专用代理通道：仅本机回环直连，不经系统 HTTP_PROXY、不跟随重定向、
            # 不下发 Access-Control-Allow-Origin: *，强制 Cache-Control: no-store。
            allowed_headers = {
                "content-type", "origin", "sec-fetch-site", "x-api-key",
                "x-risk-view-token", "x-risk-window-id", "x-risk-delete-confirm",
                "x-trace-id", "x-request-seq", "x-forwarded-for",
            }
            headers = {k: v for k, v in self.headers.items() if k.lower() in allowed_headers}
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            try:
                conn.request(method, path, body=body, headers=headers)
                response = conn.getresponse()
                data = response.read()
                self.send_response(response.status)
                self.send_header("Content-Type", response.getheader("Content-Type") or "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Pragma", "no-cache")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (OSError, http.client.HTTPException):
                self.send_error(502)
            finally:
                conn.close()
            return
        if path == "/config/client-session" or path.startswith("/setup/sensitive/"):
            # Never send credentials through an environment proxy or follow a redirect.
            from infra.local_session import proxy_secret
            headers = {k: v for k, v in self.headers.items() if k.lower() in {
                "content-type", "origin", "x-api-key", "x-cortex-ticket", "x-forwarded-for"
            }}
            headers["X-Cortex-Bridge"] = proxy_secret()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
            try:
                conn.request(method, path, body=body, headers=headers)
                response = conn.getresponse()
                data = response.read()
                self.send_response(response.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (OSError, http.client.HTTPException):
                self.send_error(502)
            finally:
                conn.close()
            return
        url = f"http://127.0.0.1:{port}{path}"
        req = urllib.request.Request(url, data=body, method=method)
        for key, value in self.headers.items():
            if key.lower() not in ('host', 'content-length', 'connection'):
                req.add_header(key, value)
        # 本机回环转发绝不走系统 HTTP_PROXY/ALL_PROXY，防止 X-API-Key 与配置密码经外部代理泄漏
        _no_proxy_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            response = _no_proxy_opener.open(req, timeout=30)
            self.send_response(response.status)
            self._send_cors_headers()
            for key, value in response.headers.items():
                if key.lower() not in ('transfer-encoding', 'access-control-allow-origin'):
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(response.read())
        except urllib.error.HTTPError as e:
            self.send_response(e.code)
            self._send_cors_headers()
            for key, value in e.headers.items():
                if key.lower() not in ('transfer-encoding', 'access-control-allow-origin'):
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(e.read())
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as e:
            # 后端不可达/超时：统一 JSON 502，并附带终止性（Content-Length 明确），
            # 让前端 catch 到错误而不是挂起
            payload = json.dumps({
                "success": False,
                "error": {"code": "BACKEND_UNREACHABLE", "message": f"后端不可用: {e}"}
            }).encode()
            self.send_response(502)
            self._send_cors_headers()
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    def _proxy_audio(self, path):
        port = _resolve_backend_port()
        fwd_headers = {}
        for k in ("X-API-Key", "Authorization", "Cookie", "Origin", "Range", "X-Forwarded-For"):
            v = self.headers.get(k)
            if v:
                fwd_headers[k] = v
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            conn.request("GET", path, headers=fwd_headers)
            response = conn.getresponse()
            data = response.read()
            self.send_response(response.status)
            ctype = response.getheader("Content-Type") or "audio/wav"
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "private, no-store")
            self._send_cors_headers()
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (OSError, http.client.HTTPException):
            self.send_error(502)
        finally:
            conn.close()

    def do_GET(self):
        if self.path == "/backend-port":
            self._serve_backend_port()
            return
        if self.path.startswith("/audio/"):
            self._proxy_audio(self.path)
            return
        if self.path.startswith("/api/"):
            self._proxy_request("GET")
            return
        if self.path == "/" or self.path == "/index.html":
            self._serve_index()
            return
        super().do_GET()

    def _serve_backend_port(self):
        """返回后端实际端口（前端 WebSocket 直连用，端口可能自动回退而非 8080）。

        每次请求实时读取发现文件：复用一个旧前端进程时，后端可能已换端口。
        """
        body = json.dumps({"port": _resolve_backend_port()}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        path = getattr(self, "path", "") or ""
        if getattr(self, "command", "") == "GET" and path.startswith("/assets/"):
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        elif not path.startswith("/api/") and not path.startswith("/audio/"):
            self._send_cors_headers()
            self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
            self.send_header('Pragma', 'no-cache')
            self.send_header('Expires', '0')
        super().end_headers()

    def _serve_index(self):
        """Serve the built Vue index.html (dist/index.html)."""
        if not os.path.isfile(os.path.join(DIST_DIR, "index.html")):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(_MISSING_DIST_PAGE.encode("utf-8"))
            return
        try:
            path = os.path.join(DIST_DIR, "index.html")
            with open(path, "rb") as f:
                content = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        except (OSError, ValueError, TypeError) as e:
            self.send_error(500, str(e))

    def do_POST(self):
        if self.path.startswith("/api/"):
            self._proxy_request("POST")
        else:
            self.send_error(404)

    def do_PUT(self):
        if self.path.startswith("/api/"):
            self._proxy_request("PUT")
        else:
            self.send_error(404)

    def do_DELETE(self):
        if self.path.startswith("/api/"):
            self._proxy_request("DELETE")
        else:
            self.send_error(404)

    def do_OPTIONS(self):
        origin = (self.headers.get("Origin") or "").strip()
        allowed = self._allowed_cors_origin()
        if origin and not allowed:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        if allowed:
            self.send_header('Access-Control-Allow-Origin', allowed)
            self.send_header('Vary', 'Origin')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, PUT, DELETE, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, X-API-Key, Authorization')
        self.end_headers()


# Allow port reuse on restart
socketserver.TCPServer.allow_reuse_address = True


def _dist_is_stale() -> bool:
    """判断 frontend/dist 是否缺失或落后于前端源码（src/index.html/package.json/vite.config.js）。"""
    index_html = os.path.join(DIST_DIR, "index.html")
    if not os.path.isfile(index_html):
        return True
    try:
        dist_mtime = os.path.getmtime(index_html)
    except OSError:
        return True

    check_files = [
        os.path.join(FRONTEND_DIR, "index.html"),
        os.path.join(FRONTEND_DIR, "package.json"),
        os.path.join(FRONTEND_DIR, "vite.config.js"),
    ]
    for fp in check_files:
        try:
            if os.path.isfile(fp) and os.path.getmtime(fp) > dist_mtime:
                return True
        except OSError as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_dist_is_stale] 忽略 OSError: %s", _exc)

    src_dir = os.path.join(FRONTEND_DIR, "src")
    if os.path.isdir(src_dir):
        for root, _dirs, files in os.walk(src_dir):
            for name in files:
                fp = os.path.join(root, name)
                try:
                    if os.path.getmtime(fp) > dist_mtime:
                        return True
                except OSError as _exc:
                    import logging as _logging; _logging.getLogger(__name__).debug("[_dist_is_stale] 忽略 OSError: %s", _exc)
    return False


def _ensure_dist():
    """dist/index.html 缺失或源码已更新时，自动执行 npm run build。"""
    # 打包版（PyInstaller）一定内置 dist；缺失或只读不应尝试 npm build
    if getattr(sys, "frozen", False):
        if not os.path.isfile(os.path.join(DIST_DIR, "index.html")):
            print("[ERR] 打包版缺失 frontend/dist/index.html，前端将无法渲染")
        return
    if not _dist_is_stale():
        return
    import subprocess
    reason = "dist 缺失" if not os.path.isfile(os.path.join(DIST_DIR, "index.html")) else "检测到前端源码已更新"
    print(f"[..] {reason}，正在执行 npm run build ...")
    try:
        r = subprocess.run(
            ["npm", "run", "build"],
            cwd=FRONTEND_DIR,
            capture_output=True,
            text=True,
            timeout=600,
        )
        if r.returncode == 0:
            print("[OK] 前端构建完成")
        else:
            print("[ERR] npm run build 失败:\n" + r.stdout[-2000:] + r.stderr[-2000:])
    except Exception as e:
        print(f"[ERR] npm run build 失败: {e}")


# @link:block Server_Create = Emit
def _listen(port):
    cert, key = os.getenv("CORTEX_UI_CERT"), os.getenv("CORTEX_UI_KEY")
    # 行业规范（Vite/Jupyter/VS Code）：无 TLS 默认仅绑 127.0.0.1；需局域网访问须显式设置 CORTEX_FRONTEND_HOST
    host = (os.getenv("CORTEX_FRONTEND_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    if not cert and not key:
        if host not in ("127.0.0.1", "::1", "localhost"):
            print(f"[WARN] 前端代理以非 TLS 监听 {host}:{port}（由 CORTEX_FRONTEND_HOST 显式开启），请仅在可信局域网使用", file=_sys.stderr)
        return socketserver.ThreadingTCPServer((host, port), ProxyHandler)
    if not cert or not key:
        raise ValueError("请同时设置 CORTEX_UI_CERT 和 CORTEX_UI_KEY")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = socketserver.ThreadingTCPServer((host, port), ProxyHandler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    return server


def create_server(port=8765):
    """创建并绑定前端代理服务；首选端口被占用时自动回退到空闲端口。

    绑定发生在构造 ThreadingTCPServer 时，调用方以 ``server.server_address[1]``
    取得实际端口（回退后与首选端口不同）。重试而非只靠启动前的端口探测：
    探测与绑定之间存在竞态（另一进程可能抢先绑定），且探测在双栈监听下
    可能误判空闲（见 utils.port_discovery._is_free 的说明）。
    ``port=0`` 表示交给 OS 分配，绑定必然成功，不重试。
    """
    _ensure_dist()
    try:
        return _listen(port)
    except OSError:
        if not port:
            raise
    from utils.port_discovery import pick_free_port
    last_exc = None
    for _attempt in range(3):
        fallback = pick_free_port(port)
        try:
            srv = _listen(fallback)
        except OSError as e:
            last_exc = e
            continue
        print(f"[Cortex] 端口 {port} 被占用，已自动改用端口 {fallback}", flush=True)
        return srv
    raise last_exc


if __name__ == "__main__":
    # 直跑本文件时没有 frontend/main.py 代劳，这里再绑定后端进程。
    try:
        from infra.watchdog import bind_backend as _bind_backend
        _bind_backend()
    except Exception as e:
        print(f"[WARN] 后端锚定失败，前端代理可能无法随后端退出: {e}", file=_sys.stderr)
    srv = create_server()
    scheme = "https" if os.getenv("CORTEX_UI_CERT") else "http"
    print(f"{scheme}://localhost:{srv.server_address[1]}")
    srv.serve_forever()
