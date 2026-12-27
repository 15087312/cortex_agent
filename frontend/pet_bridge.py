"""桌宠客户端单一后端事件桥（PetBackendBridge）。

在同一 PyQt6 进程内统一收口 Live2D 桌宠窗、胶囊对话弹窗与 Skydive 覆盖层的后端通信：
- 单一 `/stream/pet/skydive/overlay/stream` SSE 连接（不再由弹窗和覆盖层各连一条）；
- 单一 `/stream/pet/move/stream` SSE 连接（驱动桌宠位移与自适应布局）；
- 单一轻量轮询线程（合并 `/last-reply`、`/voice/status`、`/v2/session/status`、
  `/config` 与 `/setup/sensitive/status`），通过 Qt Signal 分发给各窗口。
"""
from __future__ import annotations

import json
import http.client
import logging
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_DEFAULT_URLOPEN = urllib.request.urlopen
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _open_local_url(req: urllib.request.Request, timeout: float):
    """本机回环请求绕过系统 HTTP(S)/ALL 代理，避免 macOS 代理软件劫持或挂死 127.0.0.1 请求。"""
    host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
    if urllib.request.urlopen is _DEFAULT_URLOPEN and host in _LOOPBACK_HOSTS:
        return _LOOPBACK_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def resolve_local_api_key() -> str:
    key = (os.environ.get("SIMPLE_API_KEY") or "").strip()
    if key:
        return key
    try:
        from config.settings import settings

        return str(getattr(settings, "SIMPLE_API_KEY", "") or "").strip()
    except (ImportError, TypeError, ValueError, KeyError, AttributeError) as exc:
        logger.debug("[pet_bridge] 读取 settings.SIMPLE_API_KEY 失败: %s", exc)
        return ""


def _local_auth_headers(base: dict) -> dict:
    """为本机 Qt 桌宠进程附带真实凭证（X-API-Key 与每用户 X-Cortex-Bridge），不依赖裸回环 IP。"""
    headers = dict(base)
    api_key = resolve_local_api_key()
    if api_key:
        headers["X-API-Key"] = api_key
    try:
        from infra.local_session import proxy_secret

        headers["X-Cortex-Bridge"] = proxy_secret()
    except Exception as exc:
        logger.warning("[pet_bridge] 获取 X-Cortex-Bridge 凭证失败（请求将不含桥接密钥）: %s", exc)
    return headers


def http_get_json(url: str, timeout: float = 3.0) -> Optional[dict]:
    try:
        headers = _local_auth_headers({"Accept": "application/json"})
        req = urllib.request.Request(url, headers=headers)
        with _open_local_url(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
        logger.debug("[pet_bridge] GET %s 失败: %s", url, exc)
        return None


def http_send_json(url: str, payload: dict, method: str = "POST", timeout: float = 5.0) -> Optional[dict]:
    try:
        headers = _local_auth_headers({"Content-Type": "application/json", "Accept": "application/json"})
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        with _open_local_url(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) else None
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except (OSError, AttributeError, ValueError) as _exc:
            logger.debug("[pet_bridge] 读取 HTTPError 正文跳过: %s", _exc)
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        except (json.JSONDecodeError, TypeError, ValueError):
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        parsed.setdefault("success", False)
        err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
        parsed.setdefault("detail", str(parsed.get("message") or err_obj.get("message") or f"HTTP {exc.code}"))
        parsed["_http_status"] = exc.code
        logger.warning("[pet_bridge] %s %s 返回 HTTP %s: %s", method, url, exc.code, parsed.get("detail"))
        return parsed
    except (TimeoutError, socket.timeout) as exc:
        logger.warning("[pet_bridge] %s %s 超时: %s", method, url, exc)
        return {"success": False, "detail": "请求超时，后端响应过慢", "_error_kind": "timeout"}
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            logger.warning("[pet_bridge] %s %s 超时: %s", method, url, exc)
            return {"success": False, "detail": "请求超时，后端响应过慢", "_error_kind": "timeout"}
        logger.warning("[pet_bridge] %s %s 连接失败: %s", method, url, exc.reason)
        return {"success": False, "detail": f"无法连接后端服务（{exc.reason}）", "_error_kind": "url_error"}
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
        logger.warning("[pet_bridge] %s %s 失败: %s", method, url, exc)
        return None


def parse_sse_data(raw_line: bytes) -> Optional[dict]:
    if not isinstance(raw_line, (bytes, bytearray)) or not raw_line.startswith(b"data:"):
        return None
    try:
        obj = json.loads(bytes(raw_line[5:]).strip())
    except (ValueError, TypeError) as exc:
        logger.debug("[pet_bridge] 解析 SSE JSON 失败: %s", exc)
        return None
    return obj if isinstance(obj, dict) else None


def extract_missing_permission(status_resp: Optional[dict]) -> tuple[str, str]:
    """从 `/setup/sensitive/status` 响应提取缺失的关键权限 `(key, short_msg)`。"""
    if not isinstance(status_resp, dict):
        return "", ""
    data = status_resp.get("data")
    perms = data.get("permissions") if isinstance(data, dict) else None
    if not isinstance(perms, dict):
        return "", ""
    sc = perms.get("screen_recording")
    sc_state = sc.get("state") if isinstance(sc, dict) else ""
    if sc_state and sc_state != "granted":
        return "screen_recording", "缺少「屏幕录制」权限"
    ax = perms.get("accessibility")
    ax_state = ax.get("state") if isinstance(ax, dict) else ""
    if ax_state and ax_state != "granted":
        return "accessibility", "缺少「辅助功能」权限"
    return "", ""


try:
    from PyQt6.QtCore import QObject, pyqtSignal

    _QT_AVAILABLE = isinstance(QObject, type)
    if not _QT_AVAILABLE:
        QObject = object  # type: ignore[assignment,misc]
except ImportError:
    _QT_AVAILABLE = False
    QObject = object  # type: ignore[assignment,misc]


if _QT_AVAILABLE:

    class PetBackendBridge(QObject):
        """桌宠进程内共享的单一后端通信与状态分发桥。"""

        reply_received = pyqtSignal(str, float)
        bubble_received = pyqtSignal(str, object)
        bubble_hidden = pyqtSignal()
        voice_status_changed = pyqtSignal(dict)
        session_status_changed = pyqtSignal(dict, bool)
        permissions_changed = pyqtSignal(str, str)
        overlay_event = pyqtSignal(dict)
        subtitle_received = pyqtSignal(str)
        move_received = pyqtSignal(int, int)
        layout_received = pyqtSignal(int, int, str, str)
        action_received = pyqtSignal(dict)
        pet_enabled_changed = pyqtSignal(bool)

        def __init__(self, backend_url: str = "http://127.0.0.1:8080", parent=None):
            super().__init__(parent)
            self.backend_url = backend_url.rstrip("/")
            self._running = True
            self._started_at = time.time()
            self._poll_initialized = False
            self._reply_lock = threading.Lock()
            self._last_reply_time = 0.0
            self._last_reply_text = ""
            self._last_perm_pair = ("", "")
            self._last_pet_enabled: Optional[bool] = None
            self._poll_tick = 0

            self._threads = [
                threading.Thread(target=self._poll_loop, daemon=True, name="pet-bridge-poll"),
                threading.Thread(target=self._events_sse_loop, daemon=True, name="pet-bridge-events-sse"),
                threading.Thread(target=self._overlay_sse_loop, daemon=True, name="pet-bridge-overlay-sse"),
                threading.Thread(target=self._move_sse_loop, daemon=True, name="pet-bridge-move-sse"),
            ]
            for t in self._threads:
                t.start()

        def stop(self) -> None:
            self._running = False

        # ── 统一异步请求入口（供各窗口复用，避免重复拼装鉴权与线程） ──

        def post_json_async(
            self,
            path: str,
            payload: dict,
            callback: Optional[Callable[[Optional[dict]], None]] = None,
            method: str = "POST",
            timeout: float = 5.0,
        ) -> None:
            url = f"{self.backend_url}/{path.lstrip('/')}"

            def _run() -> None:
                res = http_send_json(url, payload, method=method, timeout=timeout)
                if callback is not None:
                    try:
                        callback(res)
                    except Exception as exc:
                        logger.debug("[pet_bridge] post_json_async 回调异常: %s", exc)

            threading.Thread(target=_run, daemon=True, name="pet-bridge-cmd").start()

        def post_skydive(
            self,
            subpath: str,
            payload: dict,
            callback: Optional[Callable[[Optional[dict]], None]] = None,
        ) -> None:
            self.post_json_async(f"stream/pet/skydive/v2/{subpath.lstrip('/')}", payload, callback=callback)

        def report_exclude_region(self, source: str, regions: list[list[int]]) -> None:
            self.post_skydive("exclude-regions", {"source": source, "regions": regions})

        # ── 单一后台轮询线程（每 1.2s） ──

        def _poll_loop(self) -> None:
            while self._running:
                tick = self._poll_tick
                self._poll_tick += 1

                # 1) 模型最新回复（1.2s）
                rep = http_get_json(f"{self.backend_url}/stream/pet/last-reply")
                rdata = rep.get("data") if isinstance(rep, dict) and isinstance(rep.get("data"), dict) else None
                if rdata and rdata.get("time"):
                    t = float(rdata["time"])
                    txt = str(rdata.get("text") or "").strip()
                    should_emit = False
                    with self._reply_lock:
                        if not self._poll_initialized:
                            self._poll_initialized = True
                            self._last_reply_time = t
                            self._last_reply_text = txt
                            if t > self._started_at and txt:
                                should_emit = True
                        elif txt and t != self._last_reply_time:
                            dup_recent = (txt == self._last_reply_text and abs(t - self._last_reply_time) < 5.0)
                            self._last_reply_time = t
                            self._last_reply_text = txt
                            if not dup_recent:
                                should_emit = True
                    if should_emit:
                        self.reply_received.emit(txt, t)

                # 2) 语音状态（1.2s）
                vs = http_get_json(f"{self.backend_url}/stream/pet/voice/status")
                vdata = vs.get("data") if isinstance(vs, dict) and isinstance(vs.get("data"), dict) else None
                if vdata is not None:
                    self.voice_status_changed.emit(vdata)

                # 3) Skydive 会话状态（1.2s，用于弹窗按需展开运行条/审批条）
                ss = http_get_json(f"{self.backend_url}/stream/pet/skydive/v2/session/status")
                sdata = ss.get("data") if isinstance(ss, dict) and isinstance(ss.get("data"), dict) else None
                if sdata is not None:
                    sess = sdata.get("session") if isinstance(sdata.get("session"), dict) else {}
                    self.session_status_changed.emit(sess, bool(sdata.get("active")))

                # 4) 桌宠开关配置（每 ~4.8s）
                if tick % 4 == 0:
                    cfg_resp = http_get_json(f"{self.backend_url}/config")
                    cfg = cfg_resp.get("data") if isinstance(cfg_resp, dict) and isinstance(cfg_resp.get("data"), dict) else None
                    if cfg is not None:
                        want = bool(cfg.get("DESKTOP_PET_ENABLED", True))
                        if want != self._last_pet_enabled:
                            self._last_pet_enabled = want
                            self.pet_enabled_changed.emit(want)

                # 5) 系统权限检查（每 ~9.6s）
                if tick % 8 == 0:
                    perm_resp = http_get_json(f"{self.backend_url}/setup/sensitive/status")
                    if perm_resp is not None:
                        pair = extract_missing_permission(perm_resp)
                        if pair != self._last_perm_pair:
                            self._last_perm_pair = pair
                            self.permissions_changed.emit(pair[0], pair[1])

                time.sleep(1.2)

        # ── 单一桌宠实时消息/回复 SSE 线程（毫秒级直推气泡，不再干等 1.2s 轮询） ──

        def _events_sse_loop(self) -> None:
            url = f"{self.backend_url}/stream/pet/events"
            while self._running:
                try:
                    headers = _local_auth_headers({"Accept": "text/event-stream"})
                    req = urllib.request.Request(url, headers=headers)
                    with _open_local_url(req, timeout=45) as resp:
                        cur_event = ""
                        for raw_line in resp:
                            if not self._running:
                                break
                            if raw_line.startswith(b"event:"):
                                cur_event = bytes(raw_line[6:]).decode("utf-8", errors="ignore").strip()
                                continue
                            data = parse_sse_data(raw_line)
                            if not data:
                                continue
                            ev_name = cur_event
                            cur_event = ""
                            if ev_name == "reply" and data.get("text"):
                                t = float(data.get("time") or time.time())
                                txt = str(data.get("text") or "").strip()
                                should_emit = False
                                with self._reply_lock:
                                    if txt and t != self._last_reply_time:
                                        dup_recent = (txt == self._last_reply_text and abs(t - self._last_reply_time) < 5.0)
                                        self._poll_initialized = True
                                        self._last_reply_time = t
                                        self._last_reply_text = txt
                                        if not dup_recent:
                                            should_emit = True
                                if should_emit:
                                    self.reply_received.emit(txt, t)
                except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
                    logger.debug("[pet_bridge] events SSE 断开，稍后重连: %s", exc)
                    if self._running:
                        time.sleep(1.0)

        # ── 单一 Skydive Overlay SSE 线程 ──

        def _overlay_sse_loop(self) -> None:
            url = f"{self.backend_url}/stream/pet/skydive/overlay/stream"
            while self._running:
                try:
                    headers = _local_auth_headers({"Accept": "text/event-stream"})
                    req = urllib.request.Request(url, headers=headers)
                    with _open_local_url(req, timeout=45) as resp:
                        for raw_line in resp:
                            if not self._running:
                                break
                            cmd = parse_sse_data(raw_line)
                            if not cmd:
                                continue
                            self.overlay_event.emit(cmd)
                            if cmd.get("kind") == "subtitle":
                                pl = cmd.get("payload") or {}
                                txt = str(pl.get("text") or "").strip()
                                if txt:
                                    self.subtitle_received.emit(txt)
                except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
                    logger.debug("[pet_bridge] Overlay SSE 连接中断，1.5s 后重连: %s", exc)
                    time.sleep(1.5)

        # ── 单一窗口位移与自适应布局 SSE 线程 ──

        def _move_sse_loop(self) -> None:
            url = f"{self.backend_url}/stream/pet/move/stream"
            while self._running:
                try:
                    headers = _local_auth_headers({"Accept": "text/event-stream"})
                    req = urllib.request.Request(url, headers=headers)
                    with _open_local_url(req, timeout=30) as resp:
                        for raw_line in resp:
                            if not self._running:
                                break
                            m = parse_sse_data(raw_line)
                            if not m:
                                continue
                            if m.get("type") == "pet_action":
                                self.action_received.emit(dict(m))
                            elif m.get("type") == "pet_popup":
                                if m.get("mode") == "hide":
                                    self.bubble_hidden.emit()
                                else:
                                    txt = str(m.get("display_text") or m.get("text") or "").strip()
                                    if txt:
                                        self.bubble_received.emit(txt, dict(m))
                            elif m.get("type") == "layout" or ("width" in m or "height" in m):
                                mode = str(m.get("display_mode") or "")
                                w = int(float(m.get("width", 0) or 0))
                                h = int(float(m.get("height", 0) or 0))
                                anchor = str(m.get("anchor") or "bottom_center")
                                self.layout_received.emit(w, h, anchor, mode)
                            else:
                                dx = int(float(m.get("dx", 0) or 0))
                                dy = int(float(m.get("dy", 0) or 0))
                                if dx or dy:
                                    self.move_received.emit(dx, dy)
                except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
                    logger.debug("[pet_bridge] Move SSE 连接中断，1.2s 后重连: %s", exc)
                    time.sleep(1.2)

else:

    class PetBackendBridge:  # type: ignore[no-redef]
        """无 PyQt6 环境的占位实现。"""

        def __init__(self, backend_url: str = "http://127.0.0.1:8080", parent=None):
            self.backend_url = backend_url.rstrip("/")

        def stop(self) -> None:
            pass

        def post_json_async(self, path: str, payload: dict, callback=None, method: str = "POST", timeout: float = 5.0) -> None:
            pass

        def post_skydive(self, subpath: str, payload: dict, callback=None) -> None:
            pass

        def report_exclude_region(self, source: str, regions: list[list[int]]) -> None:
            pass


def create_pet_bridge(backend_url: str = "http://127.0.0.1:8080", parent=None) -> Optional[PetBackendBridge]:
    if not _QT_AVAILABLE:
        return None
    return PetBackendBridge(backend_url=backend_url, parent=parent)


def apply_macos_always_on_top(
    widget,
    *,
    level: int = 25,
    has_shadow: bool = False,
    non_activating: bool = False,
    order_front: bool = False,
) -> bool:
    """使用原生 AppKit/objc 强制 macOS 窗口真正常驻最上层、失焦不隐藏、无矩形边框阴影。

    仅在 darwin 上生效；使用 stdlib ctypes 调用 libobjc，零外部依赖。
    - level: 3=NSFloatingWindowLevel, 25=NSStatusWindowLevel（默认 25 稳压常规与全屏辅助窗口）
    - collectionBehavior: CanJoinAllSpaces | Stationary | IgnoresCycle | FullScreenAuxiliary
    - non_activating: 为 NSPanel 开启 NonactivatingPanel + becomesKeyOnlyIfNeeded，弹窗绝不抢占当前输入焦点
    - order_front: 调用 orderFrontRegardless 无激活置顶，替代可能抢焦点的 Qt raise_()
    """
    import sys
    if sys.platform != "darwin" or widget is None:
        return False
    try:
        from PyQt6.QtGui import QGuiApplication
        pname = (QGuiApplication.platformName() or "").strip().lower()
        if pname and pname != "cocoa":
            return False
    except (ImportError, AttributeError, RuntimeError) as _exc:
        logger.debug("[pet_bridge] 检测 Qt 平台名跳过: %s", _exc)
    try:
        import ctypes
        from ctypes import c_void_p, c_char_p, c_long, c_ulong, c_bool

        objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.dylib")
        objc.sel_registerName.argtypes = [c_char_p]
        objc.sel_registerName.restype = c_void_p

        view_ptr = int(widget.winId())
        if not view_ptr:
            return False

        msg_id = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p)(("objc_msgSend", objc))
        msg_bool = ctypes.CFUNCTYPE(None, c_void_p, c_void_p, c_bool)(("objc_msgSend", objc))
        msg_long = ctypes.CFUNCTYPE(None, c_void_p, c_void_p, c_long)(("objc_msgSend", objc))
        msg_ulong = ctypes.CFUNCTYPE(None, c_void_p, c_void_p, c_ulong)(("objc_msgSend", objc))
        msg_ret_bool_sel = ctypes.CFUNCTYPE(c_bool, c_void_p, c_void_p, c_void_p)(("objc_msgSend", objc))
        msg_ret_ulong = ctypes.CFUNCTYPE(c_ulong, c_void_p, c_void_p)(("objc_msgSend", objc))
        msg_void = ctypes.CFUNCTYPE(None, c_void_p, c_void_p)(("objc_msgSend", objc))

        ns_win = msg_id(c_void_p(view_ptr), objc.sel_registerName(b"window"))
        if not ns_win:
            return False

        # 失焦绝不自动隐藏（彻底修复点别处窗口消失）
        msg_bool(ns_win, objc.sel_registerName(b"setHidesOnDeactivate:"), False)
        # 去除系统给透明无框窗口附加的矩形阴影框
        msg_bool(ns_win, objc.sel_registerName(b"setHasShadow:"), bool(has_shadow))
        # 真正置顶层级（高于普通应用窗口）
        msg_long(ns_win, objc.sel_registerName(b"setLevel:"), int(level))
        # 跨桌面 Space 常驻 + 可覆盖全屏应用 + 不参与 Cmd+` 循环
        behavior = (1 << 0) | (1 << 4) | (1 << 6) | (1 << 8)
        msg_ulong(ns_win, objc.sel_registerName(b"setCollectionBehavior:"), behavior)
        # 允许作为背景常驻透明窗，不强制透明底色填充
        msg_bool(ns_win, objc.sel_registerName(b"setOpaque:"), False)

        if non_activating:
            sel_becomes = objc.sel_registerName(b"setBecomesKeyOnlyIfNeeded:")
            if msg_ret_bool_sel(ns_win, objc.sel_registerName(b"respondsToSelector:"), sel_becomes):
                msg_bool(ns_win, sel_becomes, True)
                cur_mask = msg_ret_ulong(ns_win, objc.sel_registerName(b"styleMask"))
                # NSWindowStyleMaskNonactivatingPanel = 1 << 7 (128)
                if not (cur_mask & (1 << 7)):
                    msg_ulong(ns_win, objc.sel_registerName(b"setStyleMask:"), cur_mask | (1 << 7))

        if order_front:
            # 仅置顶显示，绝不激活 Qt 应用或抢夺其他应用的键盘/输入法焦点
            msg_void(ns_win, objc.sel_registerName(b"orderFrontRegardless"))
        return True
    except Exception as exc:
        logger.warning("[pet_bridge] apply_macos_always_on_top 失败: %s", exc)
        return False


def activate_macos_window(widget) -> bool:
    """在 macOS 上显式激活当前 Qt 进程并将无框置顶窗设为 KeyWindow，确保点击输入框能接收键盘与中文输入法。"""
    import sys
    if sys.platform != "darwin" or widget is None:
        return False
    try:
        from PyQt6.QtGui import QGuiApplication
        pname = (QGuiApplication.platformName() or "").strip().lower()
        if pname and pname != "cocoa":
            return False
    except (ImportError, AttributeError, RuntimeError) as _exc:
        logger.debug("[pet_bridge] 检测 Qt 平台名跳过: %s", _exc)
    try:
        import ctypes
        from ctypes import c_void_p, c_char_p, c_bool

        objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.dylib")
        objc.objc_getClass.argtypes = [c_char_p]
        objc.objc_getClass.restype = c_void_p
        objc.sel_registerName.argtypes = [c_char_p]
        objc.sel_registerName.restype = c_void_p

        msg_id = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p)(("objc_msgSend", objc))
        msg_bool = ctypes.CFUNCTYPE(None, c_void_p, c_void_p, c_bool)(("objc_msgSend", objc))
        msg_void_id = ctypes.CFUNCTYPE(None, c_void_p, c_void_p, c_void_p)(("objc_msgSend", objc))

        ns_app_cls = objc.objc_getClass(b"NSApplication")
        if ns_app_cls:
            ns_app = msg_id(ns_app_cls, objc.sel_registerName(b"sharedApplication"))
            if ns_app:
                msg_bool(ns_app, objc.sel_registerName(b"activateIgnoringOtherApps:"), True)

        view_ptr = int(widget.winId())
        if not view_ptr:
            return False
        ns_win = msg_id(c_void_p(view_ptr), objc.sel_registerName(b"window"))
        if not ns_win:
            return False
        msg_void_id(ns_win, objc.sel_registerName(b"makeKeyAndOrderFront:"), None)
        return True
    except Exception as exc:
        logger.debug("[pet_bridge] activate_macos_window 失败: %s", exc)
        return False


def apply_windows_always_on_top(
    widget,
    *,
    non_activating: bool = False,
    order_front: bool = False,
) -> bool:
    """使用原生 Win32 API 强制 Windows 悬浮窗置顶且支持无激活展示（不抢输入焦点）。"""
    import sys

    if sys.platform != "win32" or widget is None:
        return False
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
        user32 = getattr(windll, "user32", None) if windll is not None else None
        if user32 is None or not hasattr(user32, "SetWindowPos"):
            return False
        hwnd = int(widget.winId())
        if not hwnd:
            return False

        # 显式声明 64 位 HWND / LONG_PTR 签名
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.SetWindowPos.restype = ctypes.c_int

        if non_activating:
            gwl_exstyle = -20
            ws_ex_noactivate = 0x08000000
            get_long = getattr(user32, "GetWindowLongPtrW", None) or getattr(user32, "GetWindowLongW", None)
            set_long = getattr(user32, "SetWindowLongPtrW", None) or getattr(user32, "SetWindowLongW", None)
            if get_long is not None and set_long is not None:
                get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
                get_long.restype = ctypes.c_ssize_t
                set_long.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
                set_long.restype = ctypes.c_ssize_t
                cur = int(get_long(ctypes.c_void_p(hwnd), gwl_exstyle) or 0)
                if not (cur & ws_ex_noactivate):
                    set_long(ctypes.c_void_p(hwnd), gwl_exstyle, cur | ws_ex_noactivate)

        # HWND_TOPMOST = -1, SWP_NOSIZE = 0x0001, SWP_NOMOVE = 0x0002, SWP_NOACTIVATE = 0x0010
        swp_flags = 0x0001 | 0x0002
        if non_activating or order_front:
            swp_flags |= 0x0010
        return bool(user32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(-1), 0, 0, 0, 0, swp_flags))
    except Exception as exc:
        logger.warning("[pet_bridge] apply_windows_always_on_top 失败: %s", exc)
        return False


def apply_window_always_on_top(
    widget,
    *,
    level: int = 25,
    has_shadow: bool = False,
    non_activating: bool = False,
    order_front: bool = False,
) -> bool:
    """跨平台悬浮窗置顶入口：macOS 走 AppKit/objc，Windows 走 Win32 SetWindowPos。"""
    import sys

    if sys.platform == "darwin":
        return apply_macos_always_on_top(
            widget,
            level=level,
            has_shadow=has_shadow,
            non_activating=non_activating,
            order_front=order_front,
        )
    if sys.platform == "win32":
        return apply_windows_always_on_top(
            widget,
            non_activating=non_activating,
            order_front=order_front,
        )
    return False
