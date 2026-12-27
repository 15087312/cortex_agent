# @link:block
"""桌宠 + Skydive 悬浮控制框一体窗口 — 透明置顶 + 自适应尺寸

复用同一 PyQt6 窗口承载 Live2D 桌宠与 Skydive 风格悬浮指令/语音控制条：
- 支持三种显示模式自由切换：
  1. `both`（默认）：桌宠角色 + 悬浮对话框与语音按键同时显示；
  2. `pet_only`：仅显示桌宠角色；
  3. `bar_only`：仅显示悬浮对话框 + 语音按键（紧凑悬浮条）；
- 窗口尺寸不再固定，由前端 `ResizeObserver` 实测内容边界后经 SSE 实时驱动 Qt 自适应缩放，
  并保持底边中点锚定且限制在可用屏幕工作区内；
- 拖动与缩放后自动同步上报 Skydive 视觉排除区域。
"""
import json
import os
import sys
import time
import urllib.request

from PyQt6.QtCore import QObject, QPoint, QTimer, Qt, QUrl, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QColor
from PyQt6.QtWebEngineCore import QWebEngineProfile, QWebEngineSettings, QWebEngineUrlRequestInterceptor
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import QApplication, QMenu, QWidget

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 后端端口可能因占用自动回退（见 utils/port_discovery.py），从发现文件读取
try:
    from utils.port_discovery import read_backend_port
    _BACKEND_PORT = read_backend_port()
except Exception:
    _BACKEND_PORT = 8080
BACKEND_URL = os.environ.get("CORTEX_BACKEND_URL", f"http://127.0.0.1:{_BACKEND_PORT}")
_PET_DIR = os.path.dirname(os.path.abspath(__file__))

# 初始默认尺寸与自适应上下界（不再 setFixedSize 写死）
PET_W, PET_H = 276, 336
MIN_WIN_W, MIN_WIN_H = 160, 64
MAX_WIN_W, MAX_WIN_H = 960, 920


def clamp_adaptive_geometry(
    old_x: int,
    old_y: int,
    old_w: int,
    old_h: int,
    new_w: int,
    new_h: int,
    avail_x: int,
    avail_y: int,
    avail_w: int,
    avail_h: int,
    anchor: str = "bottom_center",
) -> tuple[int, int, int, int]:
    """纯数学计算自适应缩放后的窗口几何（默认底边中点锚定，并限制在屏幕可用区内）。"""
    w = max(MIN_WIN_W, min(MAX_WIN_W, min(int(new_w), max(MIN_WIN_W, int(avail_w) - 16))))
    h = max(MIN_WIN_H, min(MAX_WIN_H, min(int(new_h), max(MIN_WIN_H, int(avail_h) - 16))))

    if anchor == "top_left":
        nx, ny = int(old_x), int(old_y)
    else:
        center_x = int(old_x) + int(old_w) // 2
        bottom_y = int(old_y) + int(old_h)
        nx = center_x - w // 2
        ny = bottom_y - h

    max_x = int(avail_x) + max(0, int(avail_w) - w)
    max_y = int(avail_y) + max(0, int(avail_h) - h)
    nx = max(int(avail_x), min(nx, max_x))
    ny = max(int(avail_y), min(ny, max_y))
    return nx, ny, w, h


def _pet_url(backend_url: str) -> QUrl:
    """Live2D wasm 需经 http 加载（file:// 被 Chromium 阻止），经后端 /pet/ 静态服务；
    加版本参数避免 QWebEngine 缓存旧页面；standalone=1 让桌宠窗口只渲染 Live2D 角色（输入框与气泡已拆为独立窗口）"""
    return QUrl(f"{backend_url.rstrip('/')}/pet/index.html?v={int(time.time())}&standalone=1")


class _PetSessionInterceptor(QWebEngineUrlRequestInterceptor):
    """Only the local dock's own session bootstrap can use the bridge proof."""

    def __init__(self, base, parent):
        super().__init__(parent)
        from infra.local_session import proxy_secret
        self.base = base
        self.proof = proxy_secret().encode("ascii")

    def interceptRequest(self, info):
        if (bytes(info.requestMethod()) == b"POST"
                and info.requestUrl().toString() == self.base + "/config/client-session"
                and info.firstPartyUrl().toString().split("?")[0] == self.base + "/pet/index.html"):
            info.setHttpHeader(b"X-Cortex-Bridge", self.proof)


class _PetBridge(QObject):
    """页面 JS 经 QWebChannel 调用：拖动时移动整个窗口"""

    def __init__(self, pet: "PetWidget"):
        super().__init__()
        self._pet = pet

    @pyqtSlot(int, int)
    def moveWin(self, dx: int, dy: int):
        self._pet.move(self._pet.pos() + QPoint(dx, dy))


class PetWidget(QWidget):
    """桌宠 + Skydive 悬浮控制框一体自适应透明置顶窗口。"""

    _apply_move_signal = pyqtSignal(int, int)
    _apply_resize_signal = pyqtSignal(int, int, str)
    _apply_action_signal = pyqtSignal(str)
    _apply_popup_signal = pyqtSignal(str)
    _pet_enabled_signal = pyqtSignal(bool)

    def __init__(self, backend_url: str = BACKEND_URL):
        super().__init__(
            None,
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setMinimumSize(MIN_WIN_W, MIN_WIN_H)
        self.setMaximumSize(MAX_WIN_W, MAX_WIN_H)
        self.resize(PET_W, PET_H)
        self.backend_url = backend_url.rstrip("/")
        self._display_mode = "pet_only"

        self.view = QWebEngineView(self)
        from infra.local_session import local_origin
        if local_origin(self.backend_url):
            self._session_interceptor = _PetSessionInterceptor(self.backend_url, self)
            self.view.page().setUrlRequestInterceptor(self._session_interceptor)
        self.view.setGeometry(0, 0, PET_W, PET_H)
        self.view.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.view.setStyleSheet("background: transparent;")
        # 用 defaultProfile（独立 QWebEngineProfile 的渲染进程在 macOS 无法建立
        # Mach 端口 rendezvous 而崩溃："No rendezvous client, terminating process"）
        _profile = QWebEngineProfile.defaultProfile()
        _profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.NoCache)
        _profile.setHttpCacheMaximumSize(0)
        settings = self.view.settings()
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.AllowRunningInsecureContent, True)
        self.view.page().setBackgroundColor(QColor(0, 0, 0, 0))

        # 页面加载失败自动重试（cortex --qt 后端启动慢，桌宠早拉起时后端未就绪）
        self.view.page().loadFinished.connect(self._on_load_finished)
        self._load_page()

        # 进程内单一后端事件桥：统一收口 1 条 overlay SSE、1 条 move SSE 与 1 个状态轮询线程
        self._bridge = None
        try:
            from frontend.pet_bridge import create_pet_bridge
            self._bridge = create_pet_bridge(self.backend_url, parent=self)
        except Exception:
            self._bridge = None

        self._apply_move_signal.connect(self._apply_move)
        self._apply_resize_signal.connect(self._apply_resize)
        self._apply_action_signal.connect(self._apply_action)
        self._apply_popup_signal.connect(self._apply_popup)
        self._pet_enabled_signal.connect(self._on_pet_enabled_changed)
        self._exclude_timer = QTimer(self)
        self._exclude_timer.setSingleShot(True)
        self._exclude_timer.setInterval(100)
        self._exclude_timer.timeout.connect(self._flush_exclude_region)
        if self._bridge is not None:
            self._bridge.move_received.connect(self._apply_move)
            self._bridge.layout_received.connect(self._on_bridge_layout)
            self._bridge.action_received.connect(lambda d: self._apply_action(json.dumps(d, ensure_ascii=False)))
            self._bridge.pet_enabled_changed.connect(self._on_pet_enabled_changed)
        else:
            self._cfg_timer = QTimer(self)
            self._cfg_timer.timeout.connect(self._check_pet_enabled)
            self._cfg_timer.start(5000)
            self._start_move_sse()

        # 复用桌宠进程挂载 Skydive 2.0 全屏透明标注与虚拟鼠标覆盖层
        self._overlay = None
        try:
            from frontend.skydive_overlay import create_skydive_overlay
            self._overlay = create_skydive_overlay(self.backend_url, bridge=self._bridge)
        except Exception:
            self._overlay = None

        # Skydive 专属毛玻璃胶囊指令弹窗（复用进程但默认隐藏，仅在 Skydive 活跃或显式呼出时显示）
        self._dialog = None
        try:
            from frontend.pet_dialog_window import create_skydive_dialog_window
            self._dialog = create_skydive_dialog_window(
                self.backend_url,
                bridge=self._bridge,
                show_immediately=False,
            )
        except Exception:
            self._dialog = None

        # 独立文字气泡弹窗：桌宠专用浅雾蓝弹窗（pet_bubble）与 Skydive 专用曜石黑弹窗（skydive_bubble）彻底分离。
        self._bubble = None
        self._skydive_bubble = None
        try:
            from frontend.pet_bubble_window import create_pet_bubble_window, create_skydive_bubble_window
            self._bubble = create_pet_bubble_window(self.backend_url, bridge=self._bridge)
            self._skydive_bubble = create_skydive_bubble_window(self.backend_url, bridge=self._bridge)
        except Exception as _exc:
            import logging as _logging
            _logging.getLogger(__name__).warning("[PetWidget] 初始化文字弹窗失败: %s", _exc)
            self._bubble = None
            self._skydive_bubble = None

        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._open_context_menu)
        # QWebEngineView 铺满整个窗口，必须同步接管它的右键菜单，否则右键会弹出浏览器默认菜单
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.customContextMenuRequested.connect(
            lambda pos: self._open_context_menu(self.view.mapTo(self, pos))
        )

        self._place_default()

    def _on_bridge_layout(self, w: int, h: int, anchor: str, mode: str) -> None:
        if mode in ("both", "pet_only", "bar_only"):
            self._display_mode = mode
        self._apply_resize(w or self.width(), h or self.height(), anchor or "bottom_center")

    def _on_pet_enabled_changed(self, want: bool) -> None:
        if want != self.isVisible():
            self.setVisible(want)

    def _post_skydive(self, path: str, payload: dict) -> None:
        if self._bridge is not None:
            self._bridge.post_skydive(path, payload)
            return
        import threading

        def _run():
            try:
                data = json.dumps(payload).encode("utf-8")
                from frontend.pet_bridge import _local_auth_headers, _open_local_url
                headers = _local_auth_headers({"Content-Type": "application/json", "Accept": "application/json"})
                req = urllib.request.Request(
                    f"{self.backend_url}/stream/pet/skydive/v2/{path}",
                    data=data,
                    headers=headers,
                    method="POST",
                )
                with _open_local_url(req, timeout=5) as resp:
                    resp.read()
            except (OSError, ValueError, RuntimeError) as _exc:
                import logging as _logging; _logging.getLogger(__name__).debug("[_run] 上报 Skydive 排除区域失败: %s", _exc)

        threading.Thread(target=_run, daemon=True, name="pet-skydive-cmd").start()

    def set_display_mode(self, mode: str) -> None:
        """在同一个自适应窗口内切换显示模式：both / pet_only / bar_only。"""
        if mode not in ("both", "pet_only", "bar_only"):
            return
        self._display_mode = mode
        try:
            self.view.page().runJavaScript(
                f"window.__setPetDisplayMode && window.__setPetDisplayMode({json.dumps(mode)});"
            )
        except (RuntimeError, AttributeError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[set_display_mode] 更新桌宠显示模式 JS 失败: %s", _exc)

    def _open_context_menu(self, pos) -> None:
        """桌宠右键菜单：切换显示模式 + 直接启停虚拟指针引导，无需切回设置页。"""
        menu = QMenu(self)
        act_both = menu.addAction("显示：桌宠 + 悬浮框（双开）")
        act_pet = menu.addAction("显示：仅桌宠角色")
        act_bar = menu.addAction("显示：仅悬浮框（对话框 + 语音）")
        for a, m in ((act_both, "both"), (act_pet, "pet_only"), (act_bar, "bar_only")):
            a.setCheckable(True)
            a.setChecked(self._display_mode == m)
        menu.addSeparator()
        dialog_visible = bool(self._dialog is not None and self._dialog.isVisible())
        act_dialog = menu.addAction("隐藏 Skydive 悬浮指令框" if dialog_visible else "显示 Skydive 悬浮指令框")
        act_guide = menu.addAction("启动虚拟指针引导")
        menu.addSeparator()
        act_pause = menu.addAction("暂停当前任务")
        act_stop = menu.addAction("停止虚拟指针助手")

        chosen = menu.exec(self.mapToGlobal(pos))
        if chosen == act_both:
            self.set_display_mode("both")
        elif chosen == act_pet:
            self.set_display_mode("pet_only")
        elif chosen == act_bar:
            self.set_display_mode("bar_only")
        elif chosen == act_dialog and self._dialog is not None:
            if dialog_visible:
                self._dialog.hide()
            else:
                self._dialog.show_on_top()
        elif chosen == act_guide:
            self._post_skydive("session/start", {"goal": "", "mode": "guide"})
        elif chosen == act_pause:
            self._post_skydive("session/pause", {"reason": "pet_menu"})
        elif chosen == act_stop:
            self._post_skydive("session/stop", {"reason": "pet_menu"})

    def _load_page(self):
        self.view.load(_pet_url(self.backend_url))

    def _on_load_finished(self, ok: bool):
        if not ok:
            print("[Pet] 页面加载失败，2s 后重试（等待后端就绪）", flush=True)
            QTimer.singleShot(2000, self._load_page)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        try:
            self.view.setGeometry(0, 0, self.width(), self.height())
            self._report_exclude_region()
        except (RuntimeError, AttributeError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[resizeEvent] 调整 WebView 尺寸失败: %s", _exc)

    # ── 拖动 & 自适应尺寸：SSE 长连接收位移与布局变更（后台线程 + 信号），无轮询 ──

    def _start_move_sse(self):
        import threading
        self._sse_running = True
        t = threading.Thread(target=self._move_sse_loop, daemon=True, name="pet-move-sse")
        t.start()

    def _move_sse_loop(self):
        while getattr(self, "_sse_running", True):
            try:
                from frontend.pet_bridge import _local_auth_headers, _open_local_url
                headers = _local_auth_headers({"Accept": "text/event-stream"})
                req = urllib.request.Request(
                    f"{self.backend_url}/stream/pet/move/stream",
                    headers=headers,
                )
                with _open_local_url(req, timeout=30) as resp:
                    for line in resp:
                        if not getattr(self, "_sse_running", True):
                            break
                        if not line.startswith(b"data:"):
                            continue
                        try:
                            m = json.loads(line[5:].strip())
                            if not isinstance(m, dict):
                                continue
                            if m.get("type") == "pet_action":
                                self._apply_action_signal.emit(json.dumps(m, ensure_ascii=False))
                            elif m.get("type") == "pet_popup":
                                self._apply_popup_signal.emit(json.dumps(m, ensure_ascii=False))
                            elif m.get("type") == "layout" or ("width" in m or "height" in m):
                                mode = m.get("display_mode")
                                if mode in ("both", "pet_only", "bar_only"):
                                    self._display_mode = mode
                                w = int(float(m.get("width", 0) or 0))
                                h = int(float(m.get("height", 0) or 0))
                                anchor = str(m.get("anchor") or "bottom_center")
                                self._apply_resize_signal.emit(w, h, anchor)
                            else:
                                dx = int(float(m.get("dx", 0)))
                                dy = int(float(m.get("dy", 0)))
                                if dx or dy:
                                    self._apply_move_signal.emit(dx, dy)
                        except (json.JSONDecodeError, ValueError, TypeError, RuntimeError) as _exc:
                            import logging as _logging; _logging.getLogger(__name__).debug("[_move_sse_loop] 解析移动 SSE 帧失败: %s", _exc)
            except Exception:
                time.sleep(1.2)

    def _apply_action(self, action_json: str) -> None:
        """将 AI 下发的桌宠动作/表情/气泡/换装/显示模式命令转发给 Live2D WebView 执行。"""
        try:
            payload = json.loads(action_json) if isinstance(action_json, str) else dict(action_json or {})
        except (ValueError, TypeError):
            return
        mode = payload.get("display_mode")
        if mode in ("both", "pet_only", "bar_only"):
            self._display_mode = mode
        try:
            safe_js = json.dumps(payload, ensure_ascii=False)
            self.view.page().runJavaScript(f"window.__runPetAction && window.__runPetAction({safe_js});")
        except (RuntimeError, AttributeError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_apply_action] 执行桌宠动作 JS 失败: %s", _exc)

    def _apply_popup(self, popup_json: str) -> None:
        """无 PetBackendBridge 时，直接驱动独立文字气泡弹窗显示/隐藏。"""
        if self._bubble is None:
            return
        try:
            payload = json.loads(popup_json) if isinstance(popup_json, str) else dict(popup_json or {})
        except (ValueError, TypeError):
            return
        if payload.get("mode") == "hide":
            if hasattr(self._bubble, "_on_close_clicked"):
                self._bubble._on_close_clicked()
            else:
                self._bubble.hide()
            return
        txt = str(payload.get("display_text") or payload.get("text") or "").strip()
        if not txt:
            return
        from frontend.pet_bubble_window import extract_bubble_coords
        x, y, coord_space = extract_bubble_coords(payload)
        try:
            dur = int(payload.get("duration_ms", 0) or 0)
        except (TypeError, ValueError):
            dur = 0
        self._bubble.show_bubble(txt, x=x, y=y, coord_space=coord_space, duration_ms=dur)

    def _apply_move(self, dx: int, dy: int):
        try:
            self.move(self.pos() + QPoint(dx, dy))
            self._report_exclude_region()
        except (RuntimeError, AttributeError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_apply_move] 移动桌宠窗口失败: %s", _exc)

    def _apply_resize(self, w: int, h: int, anchor: str = "bottom_center"):
        """根据前端实测内容尺寸自适应调整窗口，保持底边中点锚定不乱跳、不越出屏幕。"""
        try:
            screen = self.screen() or QApplication.primaryScreen()
            if screen is not None:
                avail = screen.availableGeometry()
                ax, ay, aw, ah = avail.x(), avail.y(), avail.width(), avail.height()
            else:
                ax, ay, aw, ah = 0, 0, 1920, 1080
            g = self.geometry()
            tw = int(w) if w and int(w) > 0 else g.width()
            th = int(h) if h and int(h) > 0 else g.height()
            nx, ny, nw, nh = clamp_adaptive_geometry(
                g.x(), g.y(), g.width(), g.height(),
                tw, th,
                ax, ay, aw, ah,
                anchor=anchor,
            )
            if (nx, ny, nw, nh) != (g.x(), g.y(), g.width(), g.height()):
                # 使用原子 setGeometry 一次性更新位置与尺寸，避免先 resize 再 move 导致的双帧抖动
                self.setGeometry(nx, ny, nw, nh)
                self.view.setGeometry(0, 0, nw, nh)
                self._report_exclude_region()
        except (RuntimeError, AttributeError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_apply_resize] 调整桌宠窗口几何失败: %s", _exc)

    def _report_exclude_region(self) -> None:
        """P1-03：防抖上报桌宠窗口当前屏幕矩形（保留多屏负坐标），自动从实时视觉帧差中排除。"""
        try:
            self._exclude_timer.start()
        except (RuntimeError, AttributeError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_report_exclude_region] 启动防抖定时器失败: %s", _exc)

    def _flush_exclude_region(self) -> None:
        try:
            g = self.geometry()
            if g.width() <= 0 or g.height() <= 0:
                return
            box = [int(g.x()), int(g.y()), int(g.x() + g.width()), int(g.y() + g.height())]
            self._post_skydive("exclude-regions", {"source": "pet_widget", "regions": [box]})
        except (RuntimeError, AttributeError, ValueError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_flush_exclude_region] 计算排除区域失败: %s", _exc)

    def closeEvent(self, event) -> None:
        self._sse_running = False
        try:
            self._exclude_timer.stop()
            from frontend.pet_bridge import http_send_json
            http_send_json(
                f"{self.backend_url}/stream/pet/skydive/v2/exclude-regions",
                {"source": "pet_widget", "regions": []},
                timeout=1.0,
            )
            if self._overlay is not None:
                if hasattr(self._overlay, "stop"):
                    self._overlay.stop()
                self._overlay.close()
            if self._dialog is not None:
                self._dialog.close()
            if self._bubble is not None:
                self._bubble.close()
            if getattr(self, "_skydive_bubble", None) is not None:
                self._skydive_bubble.close()
            if self._bridge is not None:
                self._bridge.stop()
        except (RuntimeError, OSError, AttributeError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[closeEvent] 关闭桌宠子窗口或桥接失败: %s", _exc)
        super().closeEvent(event)

    # ── 桌宠开关（DESKTOP_PET_ENABLED）实时控制窗口显示 ──

    def _check_pet_enabled(self):
        import threading

        def _fetch():
            try:
                from frontend.pet_bridge import _local_auth_headers, _open_local_url
                req = urllib.request.Request(
                    f"{self.backend_url}/config",
                    headers=_local_auth_headers({"Accept": "application/json"}),
                )
                with _open_local_url(req, timeout=3) as resp:
                    cfg = json.loads(resp.read().decode("utf-8")).get("data", {})
                if isinstance(cfg, dict) and "DESKTOP_PET_ENABLED" in cfg:
                    self._pet_enabled_signal.emit(bool(cfg.get("DESKTOP_PET_ENABLED", True)))
            except Exception:
                return

        threading.Thread(target=_fetch, daemon=True, name="pet-cfg-check").start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        try:
            from frontend.pet_bridge import apply_window_always_on_top
            apply_window_always_on_top(self, level=25, has_shadow=False)
        except (ImportError, RuntimeError, AttributeError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[showEvent] 应用置顶层级跳过: %s", _exc)

    def _place_default(self):
        screen = self.screen()
        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            self.move(geo.center().x() - self.width() // 2, geo.bottom() - self.height() - 12)
            self._report_exclude_region()


# @link:block Pet_Widget_Create = Emit
def create_pet_widget(backend_url: str = BACKEND_URL) -> PetWidget:
    w = PetWidget(backend_url)
    w.show()
    w._place_default()  # show 后再定位（确保 screen 可用，避免窗口落到屏幕外）
    return w
