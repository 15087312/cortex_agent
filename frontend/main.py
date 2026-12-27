# @link:block
"""cortex — macOS 桌面客户端
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
在后台启动 server.py，然后打开 Qt 窗口加载 Web UI。
关闭窗口时隐藏到 Dock，Cmd+Q 完全退出。
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

import sys
import http.client
import os
import subprocess
import urllib.error
import threading
import time
import signal
import atexit

# 防残留（两层）:
# 1) 父进程监控: cortex 拉起本客户端时注入 CORTEX_PARENT_PID，父进程被强杀则自动退出
# 2) 后端锚定: 绑定后端进程（env > ~/.cortex/backend_pid.json），后端退出则自动退出
#    （后端尚未启动时 bind_backend 会等 30s —— 本进程稍后会拉起后端）
import sys as _sys
import os as _os
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
# 启动计时必须在重模块（PyQt6 / WebEngine / server）导入前开始，否则报告只覆盖
# main() 之后，隐藏模块导入与后端等待的真实耗时。
try:
    from utils.startup_timer import mark as _startup_mark
    _startup_mark("Qt 进程起点（开始导入模块）")
except ImportError as _exc:
    import logging as _logging; _logging.getLogger(__name__).debug("[<module>] 导入 startup_timer 跳过: %s", _exc)
try:
    from infra.watchdog import enable as _enable_orphan_watchdog, bind_backend as _bind_backend
    _enable_orphan_watchdog()
except (ImportError, OSError, RuntimeError) as e:
    print(f"[WARN] 孤儿看门狗启用失败: {e}", file=_sys.stderr)

# ── 打包版（PyInstaller）运行时数据路径 ──
# 在 settings 单例实例化前设置环境变量，确保：
#  - embedding 模型从内置 _MEIPASS/data 加载（不联网下载）
#  - EMBEDDING_LOCAL_FILES_ONLY=True（避免网络依赖）
if getattr(sys, "frozen", False):
    _meipass = getattr(sys, "_MEIPASS", "") or os.path.dirname(sys.executable)
    _embed_dir = os.path.join(_meipass, "data", "memory", "embeddings", "models")
    if os.path.isdir(_embed_dir):
        os.environ.setdefault("EMBEDDING_CACHE_FOLDER", _embed_dir)
        os.environ.setdefault("EMBEDDING_LOCAL_FILES_ONLY", "True")
        print(f"[..] Embedding 模型内置: {_embed_dir}")

# ── Qt 平台插件路径修复 ──
# anaconda base 环境的 conda qt 包会在 /opt/anaconda3/bin/qt.conf 把 Qt Prefix 指向
# /opt/anaconda3，导致 pip 安装的 PyQt6 去找 conda 的 cocoa 插件（版本不匹配而失败）。
# 强制优先使用 PyQt6 自带的 Qt6 插件目录（与 pet_launch.py 共用 frontend/qt_env.py）。
# 注意：必须在 import PyQt6 之前执行，且先把本目录入 path 才能 import qt_env。
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
try:
    from qt_env import fix_qt_plugin_path as _fix_qt_plugin_path
    _fix_qt_plugin_path()
except (ImportError, OSError) as _exc:
    import logging as _logging; _logging.getLogger(__name__).debug("[<module>] 修复 Qt 插件路径跳过: %s", _exc)

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QMenu, QMessageBox, QSplitter, QSystemTrayIcon,
    QVBoxLayout, QWidget,
)
from PyQt6.QtCore import QTimer, QUrl, QSettings, Qt, QRect, QLockFile
from PyQt6.QtGui import (
    QAction, QKeySequence, QIcon, QPixmap, QPainter,
    QColor, QFont, QPalette, QBrush, QPen, QLinearGradient,
)
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWebEngineCore import QWebEngineProfile, QWebEnginePage, QWebEngineSettings

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server

_server_instance = None
_server_thread = None
_pet_proc = None
_backend_proc = None
_profile = None  # 持久化 WebEngine profile（命名 profile，非 off-the-record）
_active_main_window = None  # 当前运行的 Cortex 主窗口（私聊侧窗优先停靠于其会话侧边栏）


class _CortexWebPage(QWebEnginePage):
    """本地 Web UI 页面：仅对本机回环页面放行麦克风与系统通知（兼容 Qt 6.0-6.7 featurePermissionRequested 与 Qt 6.8+ permissionRequested 信号）。"""

    _LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if hasattr(self, "newWindowRequested"):
            self.newWindowRequested.connect(self._open_private_view)
        # PyQt6 中 featurePermissionRequested / permissionRequested 是信号而非虚函数，必须 connect！
        if hasattr(self, "permissionRequested"):
            try:
                self.permissionRequested.connect(self._on_permission_requested)
            except (TypeError, RuntimeError) as _exc:
                import logging as _logging; _logging.getLogger(__name__).warning("[__init__] 绑定 permissionRequested 信号失败: %s", _exc)
        if hasattr(self, "featurePermissionRequested"):
            try:
                self.featurePermissionRequested.connect(self._on_feature_permission)
            except (TypeError, RuntimeError) as _exc:
                import logging as _logging; _logging.getLogger(__name__).warning("[__init__] 绑定 featurePermissionRequested 信号失败: %s", _exc)

    def _open_private_view(self, request):
        from urllib.parse import unquote, urlsplit

        trusted = getattr(self, "_trusted_ui", None)
        if not trusted or not request.isUserInitiated():
            return
        base = urlsplit(trusted.toString())
        source = urlsplit(self.url().toString())
        target = urlsplit(request.requestedUrl().toString())
        for url in (source, target):
            if (url.scheme, url.netloc, url.path or "/") != (base.scheme, base.netloc, base.path or "/"):
                return
        parts = target.fragment.split("/")
        if target.query or len(parts) != 4 or parts[:2] != ["", "risk-private"]:
            return
        try:
            open_risk_private_window(
                trusted.toString(),
                unquote(parts[2]),
                unquote(parts[3]),
                host_window=getattr(self, "_host_window", None),
            )
        except ValueError:
            return

    def _on_permission_requested(self, permission):
        try:
            from PyQt6.QtWebEngineCore import QWebEnginePermission

            origin = permission.origin()
            host = (origin.host() or "").lower() if origin is not None else ""
            is_local = host in self._LOCAL_HOSTS
            ptype = permission.permissionType()
            allowed_types = {QWebEnginePermission.PermissionType.MediaAudioCapture}
            for attr in ("MediaAudioVideoCapture", "Notifications"):
                val = getattr(QWebEnginePermission.PermissionType, attr, None)
                if val is not None:
                    allowed_types.add(val)
            if is_local and ptype in allowed_types:
                permission.grant()
            else:
                permission.deny()
        except Exception:
            try:
                permission.deny()
            except RuntimeError as _exc:
                import logging as _logging; _logging.getLogger(__name__).debug("[_on_permission_requested] 拒绝权限回调失败: %s", _exc)

    def javaScriptPrompt(self, securityOrigin, msg, defaultValue):
        if msg in ("cortex:risk-private-close", "cortex:risk-private-is-open", "cortex:theme-changed"):
            expected = getattr(self, "_trusted_ui", None)
            if expected is not None and all(
                url.host() in self._LOCAL_HOSTS and url.port() == expected.port() and url.scheme() == expected.scheme()
                for url in (securityOrigin, self.url())
            ):
                host = getattr(self, "_host_window", None)
                if msg == "cortex:risk-private-close":
                    if host is not None and hasattr(host, "close_risk_private_panes"):
                        host.close_risk_private_panes()
                    return True, "closed"
                if msg == "cortex:risk-private-is-open":
                    is_open = bool(
                        host is not None
                        and hasattr(host, "has_visible_risk_private_pane")
                        and host.has_visible_risk_private_pane()
                    )
                    return True, "open" if is_open else ""
                if msg == "cortex:theme-changed":
                    if host is not None and hasattr(host, "sync_risk_private_theme"):
                        host.sync_risk_private_theme(defaultValue)
                    return True, "ok"
            return False, ""
        if msg != "cortex:credential":
            return super().javaScriptPrompt(securityOrigin, msg, defaultValue)
        import json
        expected = getattr(self, "_trusted_ui", None)
        if expected is None or any(
            url.host() != "127.0.0.1" or url.port() != expected.port() or url.scheme() != expected.scheme()
            for url in (securityOrigin, self.url())
        ):
            return False, ""
        try:
            from frontend.native_credentials import enter_credential
            origin = f"{expected.scheme()}://127.0.0.1:{expected.port()}"
            saved = enter_credential(origin, json.loads(defaultValue))
            return True, "saved" if saved else ""
        except Exception:
            return False, ""

    def _on_feature_permission(self, securityOrigin, feature):
        try:
            host = (securityOrigin.host() or "").lower() if securityOrigin is not None else ""
            is_local = host in self._LOCAL_HOSTS
            allowed_features = {QWebEnginePage.Feature.MediaAudioCapture}
            for attr in ("MediaAudioVideoCapture", "Notifications"):
                val = getattr(QWebEnginePage.Feature, attr, None)
                if val is not None:
                    allowed_features.add(val)
            if is_local and feature in allowed_features:
                self.setFeaturePermission(
                    securityOrigin, feature,
                    QWebEnginePage.PermissionPolicy.PermissionGrantedByUser,
                )
            else:
                self.setFeaturePermission(
                    securityOrigin, feature,
                    QWebEnginePage.PermissionPolicy.PermissionDeniedByUser,
                )
        except (AttributeError, RuntimeError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).warning("[_on_feature_permission] 处理特性权限请求失败: %s", _exc)


# ── App Icon ──────────────────────────────────────────────

def _make_app_icon():
    # 优先使用前端 logo（icon.png，透明背景 + 去水印）
    base = os.path.dirname(os.path.abspath(__file__))
    icon_path = os.path.join(base, "public", "icon.png")
    if os.path.isfile(icon_path):
        return QIcon(icon_path)
    # 回退: 旧版 JPEG (无透明, 有白边)
    icon_path = os.path.join(base, "public", "favicon.jpg")
    if os.path.isfile(icon_path):
        return QIcon(icon_path)
    # 回退：程序化绘制蓝色 "C" 图标
    size = 256
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    gradient = QLinearGradient(0, 0, size, size)
    gradient.setColorAt(0.0, QColor("#58a6ff"))
    gradient.setColorAt(1.0, QColor("#1f6feb"))
    p.setBrush(QBrush(gradient))
    p.setPen(QPen(QColor("#58a6ff"), 3))
    p.drawRoundedRect(8, 8, size - 16, size - 16, size // 4, size // 4)
    p.setPen(QPen(QColor("#ffffff"), 18))
    font = QFont("SF Pro Display, Helvetica Neue, Helvetica, Arial", 160, QFont.Weight.Bold)
    p.setFont(font)
    p.drawText(QRect(0, 20, size, size), Qt.AlignmentFlag.AlignCenter, "C")
    p.end()
    return QIcon(pixmap)


# ── Theme ─────────────────────────────────────────────────

def _is_dark_mode(app):
    return app.styleHints().colorScheme() == Qt.ColorScheme.Dark


def _window_bg(app):
    return QColor("#0d1117") if _is_dark_mode(app) else QColor("#ffffff")


# ── Risk Private Independent Window ───────────────────────

_risk_private_windows = []


def _os_screen_sharing_lock_enabled() -> bool:
    """是否启用 macOS 系统级防录屏锁（NSWindowSharingNone）；默认开启，设 0/false/no/off 可显式关闭。"""
    raw = os.environ.get("CORTEX_OS_SCREEN_SHARING_LOCK")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _macos_nswindow_for_widget(widget):
    """通过 libobjc (arm64/x86_64 ABI 安全显式签名) 从 Qt 顶层窗口获取 NSWindow 指针。"""
    if sys.platform != "darwin" or widget is None:
        return None, None
    import ctypes
    try:
        win_id = int(widget.winId())
        if not win_id:
            return None, None
        objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        send_addr = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
        send_ptr = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(send_addr)
        ns_win = send_ptr(win_id, objc.sel_registerName(b"window"))
        if not ns_win:
            return None, None
        return objc, ns_win
    except (OSError, ValueError, TypeError, RuntimeError):
        return None, None


def _get_macos_window_sharing_type(widget):
    """读取 macOS NSWindow.sharingType（0=NSWindowSharingNone, 1=NSWindowSharingReadOnly）。"""
    objc, ns_win = _macos_nswindow_for_widget(widget)
    if objc is None or not ns_win:
        return None
    import ctypes
    try:
        send_addr = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
        send_get = ctypes.CFUNCTYPE(ctypes.c_uint64, ctypes.c_void_p, ctypes.c_void_p)(send_addr)
        return int(send_get(ns_win, objc.sel_registerName(b"sharingType")))
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


def _set_macos_window_sharing_protected(widget, protected: bool):
    """在 macOS 上切换宿主窗口防录屏状态（NSWindowSharingNone=0 / NSWindowSharingReadOnly=1）。"""
    if protected and not _os_screen_sharing_lock_enabled():
        return None
    objc, ns_win = _macos_nswindow_for_widget(widget)
    if objc is None or not ns_win:
        return None
    import ctypes
    try:
        send_addr = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
        send_set = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint64)(send_addr)
        send_get = ctypes.CFUNCTYPE(ctypes.c_uint64, ctypes.c_void_p, ctypes.c_void_p)(send_addr)
        target = 0 if protected else 1
        send_set(ns_win, objc.sel_registerName(b"setSharingType:"), target)
        return int(send_get(ns_win, objc.sel_registerName(b"sharingType")))
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


def build_risk_private_url(base_url: str, session_id: str, run_id: str) -> str:
    """构造受限的 Risk 私聊独立观察窗口 URL（仅同源 hash 路由，不携带任何凭证）。"""
    import re
    from urllib.parse import quote, urlsplit

    sid = (session_id or "").strip()
    rid = (run_id or "").strip()
    if not sid or not rid:
        raise ValueError("session_id and run_id are required")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", sid) or not re.fullmatch(r"[A-Za-z0-9_.:-]+", rid):
        raise ValueError("invalid session_id or run_id format")
    parsed = urlsplit(str(base_url or "").strip())
    if parsed.username is not None or parsed.scheme not in ("http", "https") or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("risk private window only allows local loopback origin")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return f"{origin}/#/risk-private/{quote(sid, safe='')}/{quote(rid, safe='')}"


class RiskPrivateSidePane(QWidget):
    """Risk 私聊会话侧边停靠无痕窗口（嵌入 MainWindow 右侧 QSplitter，不弹出独立顶层 Qt 窗口）。

    完整保留无痕隔离能力：独立 off-the-record Profile、NoCache、跨进程屏幕保护租约、
    关窗触发页面撤销当前凭证 + 清理缓存与 Cookie + WA_DeleteOnClose 销毁。
    """

    def __init__(
        self,
        target_url: str,
        *,
        session_id: str = "",
        run_id: str = "",
        host_window=None,
        parent=None,
    ):
        import uuid
        super().__init__(parent)
        self._target_url = target_url
        self.session_id = session_id
        self.run_id = run_id
        self._host_window = host_window
        self._theme = "light"
        self._screen_lease_id = f"qt_rpv_{uuid.uuid4().hex[:12]}"
        self._lease_released = False
        # 展示任何私聊内容之前先取得跨进程屏幕保护租约（暂停截图/OCR/桌宠/Skydive）
        self._acquire_or_renew_screen_lease()
        self._lease_timer = QTimer(self)
        self._lease_timer.setInterval(10000)
        self._lease_timer.timeout.connect(self._acquire_or_renew_screen_lease)
        self._lease_timer.start()

        self.setMinimumWidth(360)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        # Qt 按创建顺序销毁子对象，浏览器及其页面必须先于 profile 析构。
        self.browser = QWebEngineView(self)
        self._ephemeral_profile = QWebEngineProfile(self)
        self._ephemeral_profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.NoCache)
        self._ephemeral_profile.setHttpCacheMaximumSize(0)
        self._page = QWebEnginePage(self._ephemeral_profile, self.browser)
        self._closing = False
        self._ready_to_close = False
        self._close_timeout = QTimer(self)
        self._close_timeout.setSingleShot(True)
        self._close_timeout.timeout.connect(self._finish_close)
        self._page.windowCloseRequested.connect(self._finish_close)
        self._page.loadFinished.connect(lambda _ok: self._sync_theme_js())
        self.browser.setPage(self._page)
        self.browser.setUrl(QUrl(target_url))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.browser)

    def apply_theme(self, theme: str) -> None:
        normalized = "dark" if str(theme or "").strip().lower() == "dark" else "light"
        self._theme = normalized
        self._sync_theme_js()

    def _sync_theme_js(self) -> None:
        try:
            self._page.runJavaScript(
                f"if (document && document.body) document.body.setAttribute('data-theme', '{self._theme}');"
            )
        except RuntimeError:
            pass

    def _acquire_or_renew_screen_lease(self):
        if self._lease_released:
            return
        try:
            from infra.local_session import acquire_screen_lease
            acquire_screen_lease(self._screen_lease_id, ttl_s=30.0, reason="qt_risk_private_side_pane")
        except (ImportError, OSError, ValueError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).warning("[RiskPrivateSidePane] 屏幕保护租约续期失败: %s", _exc)

    def _release_screen_lease(self):
        if self._lease_released:
            return
        self._lease_released = True
        try:
            self._lease_timer.stop()
        except RuntimeError:
            pass
        try:
            from infra.local_session import release_screen_lease
            release_screen_lease(self._screen_lease_id)
        except (ImportError, OSError, ValueError):
            pass

    def _clear_ephemeral_state(self):
        try:
            self.browser.stop()
            self.browser.setUrl(QUrl("about:blank"))
        except RuntimeError:
            pass
        try:
            self._ephemeral_profile.clearHttpCache()
            store = self._ephemeral_profile.cookieStore()
            if store is not None:
                store.deleteAllCookies()
        except (AttributeError, RuntimeError):
            pass
        self._release_screen_lease()

    def _finish_close(self):
        self._close_timeout.stop()
        self._ready_to_close = True
        self.close()

    def closeEvent(self, event):
        if not self._ready_to_close:
            # 关侧窗时让页面先撤销本窗只读凭证；即使渲染卡住也由 1s 超时兜底销毁。
            event.ignore()
            if not self._closing:
                self._closing = True
                self.hide()
                self._close_timeout.start(1000)
                self._page.runJavaScript("window.dispatchEvent(new Event('risk-native-close'))")
            return
        self._clear_ephemeral_state()
        try:
            _risk_private_windows.remove(self)
        except ValueError:
            pass
        if self._host_window is not None and hasattr(self._host_window, "_on_risk_private_pane_closed"):
            try:
                self._host_window._on_risk_private_pane_closed(self)
            except RuntimeError:
                pass
        event.accept()


class RiskPrivateWindow(QMainWindow):
    """独立模式回退包装（仅无 MainWindow 宿主时使用；Cortex Qt 桌面内默认停靠于会话侧边栏）。"""

    def __init__(self, target_url: str, title: str = "Risk 私聊观察（只读）"):
        super().__init__()
        self._target_url = target_url
        self.setWindowTitle(title)
        self.setMinimumSize(760, 520)
        self.resize(920, 640)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self._pane = RiskPrivateSidePane(target_url, parent=self)
        self.browser = self._pane.browser
        self._ephemeral_profile = self._pane._ephemeral_profile
        self._page = self._pane._page
        self._closing = False
        self._ready_to_close = False
        self._pane.destroyed.connect(self._on_pane_destroyed)
        self.setCentralWidget(self._pane)

    def _on_pane_destroyed(self):
        self._ready_to_close = True
        try:
            self.close()
        except RuntimeError:
            pass

    def showEvent(self, event):
        super().showEvent(event)
        _set_macos_window_sharing_protected(self, True)

    def closeEvent(self, event):
        if not self._ready_to_close:
            event.ignore()
            if not self._closing:
                self._closing = True
                self.hide()
                try:
                    self._pane.close()
                except RuntimeError:
                    self._ready_to_close = True
                    self.close()
            return
        _set_macos_window_sharing_protected(self, False)
        try:
            _risk_private_windows.remove(self)
        except ValueError:
            pass
        event.accept()


def open_risk_private_window(
    base_url: str,
    session_id: str,
    run_id: str,
    *,
    host_window=None,
):
    """打开隔离的 Risk 私聊观察侧窗：在 Cortex Qt 内优先停靠于主窗口会话侧边栏（不弹出独立 Qt 窗口）。"""
    target_url = build_risk_private_url(base_url, session_id, run_id)
    host = host_window if host_window is not None else _active_main_window
    if host is not None and hasattr(host, "open_risk_private_pane"):
        return host.open_risk_private_pane(target_url, session_id=session_id, run_id=run_id)
    win = RiskPrivateWindow(target_url)
    _risk_private_windows.append(win)
    win.show()
    win.raise_()
    win.activateWindow()
    return win


# ── Main Window ───────────────────────────────────────────

class MainWindow(QMainWindow):
    def __init__(self, app, url="http://127.0.0.1:8765"):
        global _active_main_window
        super().__init__()
        self._app = app
        self._url = url
        self._settings = QSettings("cortex", "cortex")
        self._dev_tools = None
        self._risk_private_panes = []
        _active_main_window = self
        self._setup_window()
        self._setup_browser()
        self._setup_menus()
        self._restore_geometry()
        # Windows/Linux：关窗隐藏到托盘，可从托盘恢复（macOS 用 Dock，安装 ApplicationActivate 过滤器唤回）
        if sys.platform != "darwin":
            self._setup_tray()
        app.installEventFilter(self)
        app.paletteChanged.connect(self._on_palette_change)

    def eventFilter(self, obj, event):
        try:
            from PyQt6.QtCore import QEvent
            if event.type() == QEvent.Type.ApplicationActivate and not self.isVisible():
                self._restore_from_tray()
        except Exception:
            pass
        return super().eventFilter(obj, event)

    def _setup_window(self):
        self.setWindowTitle("cortex")
        self.setMinimumSize(900, 600)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self._apply_theme()

    def _apply_theme(self):
        bg = _window_bg(self._app)
        self.setStyleSheet(f"QMainWindow {{ background-color: {bg.name()}; }}")

    def _on_palette_change(self, palette):
        self._apply_theme()

    # ── 系统托盘（Windows/Linux：关窗后仍有入口恢复）──

    def _setup_tray(self):
        """创建系统托盘图标。关闭窗口只隐藏（closeEvent），从托盘可恢复/退出。"""
        try:
            self._tray = QSystemTrayIcon(self)
            self._tray.setIcon(self._app.windowIcon() or _make_app_icon())
            self._tray.setToolTip("cortex")
            menu = QMenu(self)
            show_action = menu.addAction("显示主窗口")
            show_action.triggered.connect(self._restore_from_tray)
            menu.addSeparator()
            quit_action = menu.addAction("退出")
            quit_action.triggered.connect(self._quit_app)
            self._tray.setContextMenu(menu)
            self._tray.activated.connect(self._on_tray_activated)
            self._tray.show()
        except Exception:
            self._tray = None

    def _restore_from_tray(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            if self.isVisible():
                self.hide()
            else:
                self._restore_from_tray()

    def _setup_menus(self):
        mb = self.menuBar()

        # ── App Menu ───────────────────────────────────
        # macOS: actions with AboutRole/QuitRole/HideRole
        # are automatically moved to the system app menu.
        app_menu = mb.addMenu("&cortex")

        a = QAction("About cortex", self)
        a.setMenuRole(QAction.MenuRole.AboutRole)
        a.triggered.connect(self._show_about)
        app_menu.addAction(a)

        app_menu.addSeparator()

        a = QAction("Preferences...", self)
        a.setMenuRole(QAction.MenuRole.PreferencesRole)
        a.setShortcut(QKeySequence("Ctrl+,"))
        a.triggered.connect(self._show_preferences)
        app_menu.addAction(a)

        app_menu.addSeparator()

        a = QAction("Quit cortex", self)
        a.setMenuRole(QAction.MenuRole.QuitRole)
        a.setShortcut(QKeySequence(QKeySequence.StandardKey.Quit))
        a.triggered.connect(self._quit_app)
        app_menu.addAction(a)

        # ── File Menu ─────────────────────────────────
        fm = mb.addMenu("&File")

        a = QAction("Reload Page", self)
        a.setShortcut(QKeySequence(QKeySequence.StandardKey.Refresh))
        a.triggered.connect(self.browser.reload)
        fm.addAction(a)

        fm.addSeparator()

        a = QAction("Close Window", self)
        a.setShortcut(QKeySequence(QKeySequence.StandardKey.Close))
        a.triggered.connect(self.close)
        fm.addAction(a)

        # ── Edit Menu ─────────────────────────────────
        em = mb.addMenu("&Edit")
        self._add_web_action(em, "Undo", QKeySequence.StandardKey.Undo,
                             QWebEnginePage.WebAction.Undo)
        self._add_web_action(em, "Redo", QKeySequence.StandardKey.Redo,
                             QWebEnginePage.WebAction.Redo)
        em.addSeparator()
        self._add_web_action(em, "Cut", QKeySequence.StandardKey.Cut,
                             QWebEnginePage.WebAction.Cut)
        self._add_web_action(em, "Copy", QKeySequence.StandardKey.Copy,
                             QWebEnginePage.WebAction.Copy)
        self._add_web_action(em, "Paste", QKeySequence.StandardKey.Paste,
                             QWebEnginePage.WebAction.Paste)
        em.addSeparator()
        self._add_web_action(em, "Select All", QKeySequence.StandardKey.SelectAll,
                             QWebEnginePage.WebAction.SelectAll)

        # ── View Menu ─────────────────────────────────
        vm = mb.addMenu("&View")

        a = QAction("Zoom In", self)
        a.setShortcut(QKeySequence(QKeySequence.StandardKey.ZoomIn))
        a.triggered.connect(lambda: self.browser.setZoomFactor(
            min(5.0, self.browser.zoomFactor() + 0.1)))
        vm.addAction(a)

        a = QAction("Zoom Out", self)
        a.setShortcut(QKeySequence(QKeySequence.StandardKey.ZoomOut))
        a.triggered.connect(lambda: self.browser.setZoomFactor(
            max(0.25, self.browser.zoomFactor() - 0.1)))
        vm.addAction(a)

        a = QAction("Actual Size", self)
        a.setShortcut(QKeySequence("Ctrl+0"))
        a.triggered.connect(lambda: self.browser.setZoomFactor(1.0))
        vm.addAction(a)

        vm.addSeparator()

        a = QAction("Toggle Developer Tools", self)
        a.setShortcut(QKeySequence("Ctrl+Alt+I"))
        a.triggered.connect(self._toggle_dev_tools)
        vm.addAction(a)

        # ── Window Menu ───────────────────────────────
        wm = mb.addMenu("&Window")
        a = QAction("Show Main Window", self)
        a.triggered.connect(self._restore_from_tray)
        wm.addAction(a)

        # ── Window Menu ───────────────────────────────
        wm = mb.addMenu("&Window")

        a = QAction("Minimize", self)
        a.setShortcut(QKeySequence("Ctrl+M"))
        a.triggered.connect(self.showMinimized)
        wm.addAction(a)

        a = QAction("Zoom", self)
        a.triggered.connect(
            lambda: (self.showNormal() if self.isMaximized()
                     else self.showMaximized())
        )
        wm.addAction(a)

    def _add_web_action(self, menu, label, shortcut, web_action):
        a = QAction(label, self)
        a.setShortcut(QKeySequence(shortcut))
        a.triggered.connect(
            lambda: self.browser.page().triggerAction(web_action)
        )
        menu.addAction(a)

    def _setup_browser(self):
        self._splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setHandleWidth(2)
        self.browser = QWebEngineView(self._splitter)
        # 无论 _profile 是否就绪，一律挂载 _CortexWebPage 确保本地麦克风权限信号被正确放行
        if _profile is not None:
            self.browser.setPage(_CortexWebPage(_profile, self.browser))
        else:
            self.browser.setPage(_CortexWebPage(self.browser))
        # 测量页面真实加载完成时间 + 失败兜底错误页（不再永久白屏）
        def _on_loaded(ok):
            try:
                from utils.startup_timer import mark as _mark, report as _report
                _mark(f"页面 loadFinished({ok})")
                _report("Qt 前端启动耗时")
            except (ImportError, RuntimeError):
                pass
            if not ok:
                err_html = (
                    "<html><body style='font-family:-apple-system,sans-serif;display:flex;align-items:center;"
                    "justify-content:center;height:100vh;margin:0;background:#151517;color:#f5f7fa'>"
                    "<div style='text-align:center;max-width:420px;padding:24px'>"
                    "<h2>页面加载失败</h2>"
                    "<p style='color:#b4b8bf;font-size:14px;line-height:1.6'>本地服务尚未就绪或连接被中断。</p>"
                    f"<button onclick=\"location.href='{self._url}'\" "
                    "style='padding:8px 20px;border-radius:8px;border:none;background:#4176e6;color:#fff;cursor:pointer'>重新加载</button>"
                    "</div></body></html>"
                )
                self.browser.setHtml(err_html)
        self.browser.loadFinished.connect(_on_loaded)
        try:
            self.browser.renderProcessTerminated.connect(
                lambda *_args: self.browser.setUrl(QUrl(self._url))
            )
        except Exception:
            pass
        try:
            from PyQt6.QtGui import QColor
            self.browser.page().setBackgroundColor(QColor(_window_bg(self._app)))
        except Exception:
            pass
        self.browser.page()._trusted_ui = QUrl(self._url)
        self.browser.page()._host_window = self
        self.browser.setUrl(QUrl(self._url))
        self._splitter.addWidget(self.browser)
        self.setCentralWidget(self._splitter)

    def _sync_splitter_sizes(self) -> None:
        try:
            count = self._splitter.count()
            if count <= 1:
                self._splitter.setSizes([max(self.width(), 900)])
                return
            active = [p for p in self._risk_private_panes if not p._closing and p.isVisible()]
            total_w = max(self.width(), 1080)
            if not active:
                self._splitter.setSizes([total_w] + [0] * (count - 1))
                return
            pane_w = max(400, min(520, int(total_w * 0.36)))
            target = active[-1]
            sizes = []
            for idx in range(count):
                w = self._splitter.widget(idx)
                if w is self.browser:
                    sizes.append(max(560, total_w - pane_w))
                elif w is target:
                    sizes.append(pane_w)
                else:
                    sizes.append(0)
            self._splitter.setSizes(sizes)
        except RuntimeError:
            pass

    def open_risk_private_pane(
        self,
        target_url: str,
        *,
        session_id: str = "",
        run_id: str = "",
    ) -> RiskPrivateSidePane:
        """在主窗口会话栏右侧停靠打开无痕私聊观察侧窗（不另起独立 Qt 窗口）。"""
        # 同 session + run 已在侧栏打开时直接复用并展示
        for existing in list(self._risk_private_panes):
            if existing.session_id == session_id and existing.run_id == run_id and not existing._closing:
                existing.show()
                _set_macos_window_sharing_protected(self, True)
                self._sync_splitter_sizes()
                return existing
        # 切换查看另一轮私聊时先关闭旧侧窗，保持右侧停靠栏整洁且及时撤销旧凭证
        for prev in list(self._risk_private_panes):
            prev.close()
        _set_macos_window_sharing_protected(self, True)
        pane = RiskPrivateSidePane(
            target_url,
            session_id=session_id,
            run_id=run_id,
            host_window=self,
            parent=self._splitter,
        )
        self._risk_private_panes.append(pane)
        _risk_private_windows.append(pane)
        self._splitter.addWidget(pane)
        pane.show()
        self._sync_splitter_sizes()
        try:
            self.browser.page().runJavaScript(
                "document.body ? (document.body.getAttribute('data-theme') || 'light') : 'light'",
                lambda t, p=pane: p.apply_theme(t) if p in self._risk_private_panes else None,
            )
        except RuntimeError:
            pass
        self.raise_()
        self.activateWindow()
        return pane

    def _on_risk_private_pane_closed(self, pane) -> None:
        try:
            self._risk_private_panes.remove(pane)
        except ValueError:
            pass
        if not self.has_visible_risk_private_pane():
            _set_macos_window_sharing_protected(self, False)
        self._sync_splitter_sizes()

    def has_visible_risk_private_pane(self) -> bool:
        return any(not p._closing and p.isVisible() for p in self._risk_private_panes)

    def sync_risk_private_theme(self, theme: str) -> None:
        for pane in list(self._risk_private_panes):
            if not pane._closing:
                try:
                    pane.apply_theme(theme)
                except RuntimeError:
                    pass

    def close_risk_private_panes(self) -> None:
        for pane in list(self._risk_private_panes):
            try:
                pane.close()
            except RuntimeError:
                pass
        if not self.has_visible_risk_private_pane():
            _set_macos_window_sharing_protected(self, False)

    def _restore_geometry(self):
        geom = self._settings.value("window/geometry")
        if geom:
            self.restoreGeometry(geom)
            # 确认恢复后的窗口仍落在当前任意可用屏幕内（防外接显示器拔出后窗口跑飞）
            frame = self.frameGeometry()
            screens = self._app.screens()
            if screens and not any(s.availableGeometry().intersects(frame) for s in screens):
                center = screens[0].availableGeometry().center()
                self.resize(min(self.width(), 1280), min(self.height(), 800))
                self.move(center.x() - self.width() // 2, center.y() - self.height() // 2)
        else:
            screen = self._app.primaryScreen()
            if screen:
                center = screen.availableGeometry().center()
                self.resize(1280, 800)
                self.move(center.x() - 640, center.y() - 400)

    def _show_about(self):
        # 从 frontend/package.json 读版本（与前端 __APP_VERSION__ 同源），不硬编码
        version = "v2.0.0"
        try:
            import json as _json
            pkg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "package.json")
            with open(pkg_path, encoding="utf-8") as _f:
                version = "v" + str(_json.load(_f).get("version", "2.0.0"))
        except (OSError, ValueError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_show_about] 读取 package.json 版本号失败，使用默认版本: %s", _exc)
        QMessageBox.about(
            self, "About cortex",
            f"<h3>cortex</h3><p>{version}</p>"
            f"<p>AI 智能体后端系统 — Web UI 桌面客户端</p>"
            f"<p style='color:gray; font-size:11px'>桌面客户端</p>"
        )

    def _show_preferences(self):
        if not self.isVisible():
            self._restore_from_tray()
        self.browser.page().runJavaScript("location.hash = '#/settings'")

    def _toggle_dev_tools(self):
        if self._dev_tools is not None:
            self._dev_tools.close()
            self._dev_tools = None
        else:
            dt = QWebEngineView()
            dt.setWindowTitle("Cortex Developer Tools")
            dt.destroyed.connect(lambda: setattr(self, "_dev_tools", None))
            self.browser.page().setDevToolsPage(dt.page())
            dt.show()
            self._dev_tools = dt

    def _quit_app(self):
        global _active_main_window
        try:
            self._settings.setValue("window/geometry", self.saveGeometry())
        except Exception:
            pass
        self.close_risk_private_panes()
        if _active_main_window is self:
            _active_main_window = None
        _stop_pet()
        _stop_server()
        _stop_backend()
        self._app.quit()

    def closeEvent(self, event):
        self.close_risk_private_panes()
        self._settings.setValue("window/geometry", self.saveGeometry())
        self.browser.stop()
        self.hide()
        event.ignore()

    def changeEvent(self, event):
        if event.type() == event.Type.WindowStateChange:
            if self.windowState() & Qt.WindowState.WindowMinimized:
                self._settings.setValue("window/geometry", self.saveGeometry())
        super().changeEvent(event)


# ── Server Lifecycle ──────────────────────────────────────

# @link:block Server_Start = Emit
def _start_server(port=8765, instance=None):
    """在当前（后台）线程里 serve_forever；instance 为已绑定的服务时直接用。

    main() 先在主线程同步 ``create_server`` 绑端口（占用时自动回退）并读到实际
    端口，再把实例交给这里在后台线程 serve——窗口 URL 必须用实际端口，
    若让本线程去绑、回退后的端口号主线程无从得知（历史竞态见 server.create_server）。
    """
    global _server_instance
    _server_instance = instance if instance is not None else server.create_server(port)
    _server_instance.serve_forever()


# @link:block Server_Stop = Guard
def _stop_server():
    global _server_instance
    if _server_instance is not None:
        try:
            _server_instance.shutdown()
            print("[OK] 服务已停止")
        except (OSError, RuntimeError, AttributeError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_stop_server] 忽略 BARE: %s", _exc)


# @link:block Pet_Stop = Guard
def _backend_base():
    """后端基地址（端口可能回退，从发现文件读取）。"""
    try:
        from utils.port_discovery import read_backend_port
        return f"http://127.0.0.1:{read_backend_port()}"
    except (ImportError, OSError, ValueError):
        return "http://127.0.0.1:8080"


def _local_auth_headers(base: dict) -> dict:
    """复用 pet_bridge 的本机凭证头（X-API-Key / X-Cortex-Bridge），避免开启 API Key 后返回 401。"""
    try:
        from pet_bridge import _local_auth_headers as _pet_auth_headers
        return _pet_auth_headers(base)
    except (ImportError, OSError, ValueError):
        return dict(base)


def _stop_pet():
    """关闭桌宠窗口（Qt 退出时调用）。

    桌宠窗口进程由后端 window_supervisor 统一持有（桌宠进程 parent=后端），
    优先走后端监管器统一停止（同步 _expected 状态，防监控线程自动重启）。
    若 API 停止失败（后端忙/端口发现文件错位/超时），按 PID 文件直接杀进程兜底，
    否则桌宠绑定的后端还活着永远不会自退 → 主程序退出后桌宠残留。
    _pet_proc 保留仅为兼容（恒为 None）。
    """
    global _pet_proc
    _pet_proc = None

    def _api_stop() -> bool:
        try:
            import json as _json
            import urllib.request as _urlreq
            req = _urlreq.Request(
                _backend_base() + "/stream/pet/window/stop",
                data=_json.dumps({}).encode("utf-8"),
                headers=_local_auth_headers({"Content-Type": "application/json"}),
                method="POST",
            )
            with _urlreq.urlopen(req, timeout=3) as resp:
                data = _json.loads(resp.read().decode("utf-8") or "{}")
            return bool(data.get("success"))
        except Exception:
            return False

    if _api_stop():
        return

    # 兜底：按 PID 文件直接终止桌宠进程（ps 校验命令行防 PID 复用误杀；Windows 无 ps 跳过）。
    # 后端监管器 monitor（约 5s 一 tick，_expected=True 时）会自动复活被杀的桌宠，
    # 所以最多 3 轮「API 停止 + 击杀」，每轮间隔 6s 覆盖复活窗口：
    # API 恢复 → 当轮 break（监管器状态已同步）；API 持续不通 → 多轮击杀后大概率收敛无残留。
    if os.name == "nt":
        try:
            import json as _json
            from pathlib import Path as _Path
            from modules.desktop_pet.window_supervisor import _pid_alive, _pid_is_pet, _terminate_pid

            pf = _Path.home() / ".cortex" / "pet_window_pid.json"
            pid = int(_json.loads(pf.read_text(encoding="utf-8")).get("pid", 0))
            if pid > 1 and _pid_alive(pid) and _pid_is_pet(pid):
                _terminate_pid(pid)
            pf.unlink(missing_ok=True)
        except Exception as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_stop_pet_window] Windows 兜底停止桌宠跳过: %s", _exc)
        return

    def _kill_pet_via_pid_file() -> bool:
        """SIGTERM → 等待 → SIGKILL；杀掉后清 PID 文件。返回是否确认击杀。"""
        try:
            import json as _json
            import signal as _signal
            import subprocess as _subproc
            import time as _time
            from pathlib import Path as _Path
            pf = _Path.home() / ".cortex" / "pet_window_pid.json"
            pid = int(_json.loads(pf.read_text(encoding="utf-8")).get("pid", 0))
            if pid <= 1:
                return False
            chk = _subproc.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True, text=True, timeout=5,
            )
            if "pet_launch.py" not in (chk.stdout or ""):
                return False  # PID 复用成别的进程，不能杀
            try:
                os.kill(pid, _signal.SIGTERM)
                deadline = _time.time() + 3
                while _time.time() < deadline:
                    try:
                        os.kill(pid, 0)
                    except OSError:
                        break
                    _time.sleep(0.2)
                try:
                    os.kill(pid, 0)
                    os.kill(pid, _signal.SIGKILL)
                except OSError as _exc:
                    import logging as _logging; _logging.getLogger(__name__).debug("[_kill_pet_via_pid_file] 忽略 OSError: %s", _exc)
            except OSError as _exc:
                import logging as _logging; _logging.getLogger(__name__).debug("[_kill_pet_via_pid_file] 忽略 OSError: %s", _exc)  # 进程已不在
            try:
                pf.unlink()
            except OSError as _exc:
                import logging as _logging; _logging.getLogger(__name__).debug("[_kill_pet_via_pid_file] 删除桌宠 PID 文件失败: %s", _exc)
            return True
        except Exception:
            return False

    killed = False
    if not _api_stop():
        if _kill_pet_via_pid_file():
            killed = True
    if killed:
        _api_stop()  # best effort：同步后端监管器 _expected=False，防后续自动重启


def _stop_backend():
    """若后端是由本 Qt 进程独立拉起的，退出时优雅停止（避免孤儿进程或残留 PID 文件）。"""
    global _backend_proc
    proc = _backend_proc
    _backend_proc = None
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    except OSError as _exc:
        import logging as _logging; _logging.getLogger(__name__).debug("[_stop_backend] 终止后端进程失败: %s", _exc)


def _pid_alive(pid: int) -> bool:
    """检查目标 PID 是否仍存活（Windows 使用 OpenProcess/GetExitCodeProcess 规避 os.kill(0) 误报）。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False
    if sys.platform == "win32":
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
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _pid_looks_like_backend(pid: int) -> bool:
    """校验存活 PID 确实是 Cortex/uvicorn 后端进程（防操作系统 PID 复用误判）。"""
    if not _pid_alive(pid):
        return False
    if os.name == "nt":
        try:
            import psutil

            cmd = " ".join(psutil.Process(pid).cmdline() or []).lower()
            if cmd:
                return any(k in cmd for k in ("uvicorn", "api.main", "cortex"))
        except Exception:
            pass
        return True
    try:
        import subprocess as _sp
        chk = _sp.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=3,
        )
        cmd = (chk.stdout or "").lower()
        return any(k in cmd for k in ("uvicorn", "api.main", "cortex"))
    except Exception:
        return True


def _port_in_use(port=8765):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def _frontend_healthy(port=8765, timeout=1.0):
    """端口上是否为本项目前端（/backend-port 可解析），而不是随便一个占位进程。

    只看 TCP connect 会把 stale http.server / 残留服务误判成“前端已在运行”，
    随后 Qt 加载到空响应 → loadFinished(False) 白屏。
    """
    import json
    import urllib.request
    try:
        with urllib.request.urlopen(
            ("https" if os.getenv("CORTEX_UI_CERT") else "http") + f"://127.0.0.1:{int(port)}/backend-port", timeout=timeout
        ) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
            return isinstance(data, dict) and "port" in data
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return False


def _reap_backend_proc(proc):
    """回收后端子进程，避免僵尸进程骗过 watchdog。

    Popen 对象若被丢弃，子进程退出后会变成 zombie；os.kill(pid, 0) 仍返回成功，
    watchdog 会一直以为后端活着，Qt/桌宠就失去“后端退出即退出”的保护。
    """
    try:
        code = proc.wait()
    except (OSError, TimeoutError, ValueError, RuntimeError):
        return
    print(f"[WARN] 后端进程已退出 (code={code})，前端将随后端一起退出", flush=True)


def _start_backend_thread(port):
    """在后台线程中启动 uvicorn 后端（单 exe 方案：不再拉起独立 AI_Backend.exe）。

    打包版里 api.main 等模块已由 PyInstaller 收集进同一 PYZ，可直接以字符串导入。
    端口选择 + 落盘逻辑与后端启动保持一致。
    """
    import uvicorn
    from utils.port_discovery import pick_free_port, save_backend_port

    _port = pick_free_port(port)
    save_backend_port(_port)
    if _port != port:
        print(f"[Cortex] 端口 {port} 被占用，已自动改用端口 {_port}", flush=True)
    uvicorn.run("api.main:app", host="127.0.0.1", port=_port, log_level="warning")


def _ensure_backend(port=8080):
    """确保后端 API 已运行，未运行则启动；端口被占时自动回退到空闲端口。

    - 打包版（PyInstaller 单 exe）：在本进程后台线程启动 uvicorn
    - 开发版：以当前解释器起 uvicorn 子进程（cwd=项目根，保证 api.main 可导入）
    """
    try:
        port = int(os.environ.get("SERVER_PORT") or port)
    except (TypeError, ValueError) as _exc:
        import logging as _logging; _logging.getLogger(__name__).debug("[_ensure_backend] 忽略 (TypeError, ValueError): %s", _exc)

    # 1) 启动器（cortex --qt / autostart_launcher）已拉起后端并透传了 CORTEX_BACKEND_PID：
    #    后端可能还在 import/lifespan 阶段尚未绑定端口，绝不能再起第二个 uvicorn 抢占 8080。
    raw_env_pid = os.environ.get("CORTEX_BACKEND_PID", "").strip()
    if raw_env_pid:
        try:
            env_pid = int(raw_env_pid)
            if env_pid > 1 and env_pid != os.getpid() and _pid_alive(env_pid):
                print(f"[OK] 后端已由启动器拉起 (pid={env_pid})，等待就绪", flush=True)
                return
        except (TypeError, ValueError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_ensure_backend] 忽略 (TypeError, ValueError): %s", _exc)

    # 2) ~/.cortex/backend_pid.json 已指向一个存活的后端进程（正在初始化或已运行）→ 不重复拉起
    try:
        from infra.watchdog import _read_backend_pid_file
        existing_pid = _read_backend_pid_file()
        if existing_pid > 1 and existing_pid != os.getpid() and _pid_looks_like_backend(existing_pid):
            print(f"[OK] 检测到已有后端进程 (pid={existing_pid})，跳过重复启动", flush=True)
            return
    except (OSError, ValueError) as _exc:
        import logging as _logging; _logging.getLogger(__name__).debug("[_ensure_backend] 检测已有后端 PID 失败: %s", _exc)

    try:
        from utils.port_discovery import (
            pick_free_port, probe_health, read_backend_port, save_backend_port,
        )
        # 3) 已有一个健康后端（按发现文件 / 探测）→ 直接用，不重复启动
        if probe_health(read_backend_port()):
            return
        port = pick_free_port(port)
        if probe_health(port):
            # 发现文件过期（后端换了端口），先纠正再返回
            save_backend_port(port)
            return
    except (OSError, ValueError) as _exc:
        import logging as _logging; _logging.getLogger(__name__).debug("[_ensure_backend] 探测后端健康端口失败: %s", _exc)

    try:
        env = dict(os.environ)
        env["SERVER_PORT"] = str(port)
        # 透传当前已具备 PyQt6 的解释器，避免后端在无 PyQt6 的 venv 中拉起 pet_launch.py 失败
        env.setdefault("CORTEX_PET_PYTHON", sys.executable)
        # 先落盘：前端代理每次请求按发现文件动态取端口，后端启动后立即可连
        try:
            from utils.port_discovery import save_backend_port
            save_backend_port(port)
        except (ImportError, OSError, ValueError) as e:
            print(f"[..] 后端端口落盘失败，前端可能连错端口: {e}", file=sys.stderr)
        if getattr(sys, "frozen", False):
            _backend_thread = threading.Thread(
                target=_start_backend_thread, args=(port,), daemon=True
            )
            _backend_thread.start()
            print("[..] 已在后台线程启动后端 API", flush=True)
        else:
            import subprocess
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            cmd = [sys.executable, "-m", "uvicorn", "api.main:app",
                   "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"]
            # devnull 会吞掉启动失败原因；落盘便于排查“后端没起来/PID 文件缺失”
            log_path = os.path.join(os.path.expanduser("~"), ".cortex", "backend_qt.log")

            def _spawn_backend(stdout):
                global _backend_proc
                proc = subprocess.Popen(
                    cmd, cwd=root, env=env, stdout=stdout, stderr=stdout
                )
                _backend_proc = proc
                # 明确锚定刚拉起的后端 PID，避免 bind_backend 误读陈旧 PID 文件或等待超时
                os.environ["CORTEX_BACKEND_PID"] = str(proc.pid)
                threading.Thread(
                    target=_reap_backend_proc, args=(proc,),
                    daemon=True, name="backend-reaper",
                ).start()
                return proc

            try:
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                with open(log_path, "ab", buffering=0) as log_f:
                    _spawn_backend(log_f)
                print(f"[..] 后端日志: {log_path}", flush=True)
            except (OSError, ValueError, TypeError):
                _spawn_backend(subprocess.DEVNULL)
    except Exception as e:
        print(f"[..] 后端启动失败: {e}", flush=True)


def _setup_qtwebengine_paths():
    """PyInstaller 打包版显式指定 QtWebEngine 的 process/资源/语言路径。

    PyInstaller 收集 PyQt6 的 QtWebEngineCore.framework 后，Qt 默认路径推断
    找不到 QtWebEngineProcess（黑屏/空白窗口）。macOS framework 布局与
    Windows/Linux 不同，需按平台分别处理。
    """
    if not getattr(sys, "frozen", False):
        return
    base = getattr(sys, "_MEIPASS", "") or os.path.dirname(sys.executable)
    if sys.platform == "darwin":
        fw = os.path.join(base, "PyQt6", "Qt6", "lib", "QtWebEngineCore.framework")
        proc = os.path.join(fw, "Versions", "A", "Helpers",
                            "QtWebEngineProcess.app", "Contents", "MacOS", "QtWebEngineProcess")
        res = os.path.join(fw, "Versions", "A", "Resources")
        loc = os.path.join(res, "qtwebengine_locales")
    else:
        # Windows/Linux：PyQt6 常规布局
        proc = os.path.join(base, "PyQt6", "Qt6", "bin",
                            "QtWebEngineProcess.exe" if sys.platform == "win32" else "QtWebEngineProcess")
        res = os.path.join(base, "PyQt6", "Qt6", "resources")
        loc = os.path.join(res, "translations", "qtwebengine_locales")

    if os.path.isfile(proc):
        os.environ["QTWEBENGINEPROCESS_PATH"] = proc
        print(f"[..] QTWEBENGINEPROCESS_PATH={proc}")
    if os.path.isdir(res):
        os.environ["QTWEBENGINE_RESOURCES_PATH"] = res
        print(f"[..] QTWEBENGINE_RESOURCES_PATH={res}")
    if os.path.isdir(loc):
        os.environ["QTWEBENGINE_LOCALES_PATH"] = loc
        print(f"[..] QTWEBENGINE_LOCALES_PATH={loc}")


# @link:block Main_Emit = Emit
def main():
    global _server_thread, _server_instance
    # 打包版桌宠/Skydive 悬浮窗子进程入口：必须在单实例锁与后端启动之前分流
    if "--pet-window" in sys.argv:
        from frontend import pet_launch as _pet_launch
        sys.exit(int(_pet_launch.main() or 0))
    from utils.startup_timer import mark as _mark
    _mark("Qt 进程起点→main()")  # 含 PyQt6/WebEngine import（模块级）

    # 诊断：多进程启动定位（谁在重复执行 main）
    try:
        import multiprocessing as _mp
        print(f"[MAIN] pid={os.getpid()} ppid={os.getppid()} proc={_mp.current_process().name} argv={sys.argv}", flush=True)
    except (ImportError, OSError, RuntimeError) as _e:
        print(f"[MAIN] pid={os.getpid()} ppid={os.getppid()} (mp err {_e})", flush=True)

    # 未捕获异常打印（定位"自动退出"根因）
    def _excepthook(tp, val, tb):
        import traceback
        traceback.print_exception(tp, val, tb)
        print("[DBG] 未捕获异常导致退出", flush=True)
    sys.excepthook = _excepthook

    # ── 单实例锁：必须在拉起后端/前端代理/注册 atexit 之前校验 ──
    # 否则第二个实例会在退出前重复拉起后端或触发 atexit._stop_pet() 误杀首个实例的桌宠。
    import tempfile
    _lock_path = os.path.join(tempfile.gettempdir(), "cortex_single_instance.lock")
    _instance_lock = QLockFile(_lock_path)
    _instance_lock.setStaleLockTime(0)
    if not _instance_lock.tryLock(100):
        print("[..] cortex 已在运行，本次启动退出", flush=True)
        sys.exit(0)

    atexit.register(_stop_pet)
    atexit.register(_stop_backend)

    # 打包版：预先设置 QtWebEngine 路径（必须在 QApplication/WebEngine 初始化前）
    _setup_qtwebengine_paths()

    # 确保后端 API 已运行（默认 8080，被占用时自动回退；Qt 页面 /api 请求都代理到它）
    print("[..] 检查后端 API 服务 (默认 8080)...")
    _ensure_backend()

    # 后端就绪后再绑定其 PID（后端启动/由本进程拉起时 lifespan 会写入 PID 文件），
    # 之后后端退出 → 本 Qt 进程及桌宠/代理等卫星进程全部自动退出。
    # 30s 足够覆盖后端 import + lifespan 起步（PID 文件写得很早）；后端启动失败时
    # 不至于让窗口白等 2 分钟。
    try:
        from infra.watchdog import bind_backend as _bind_backend
        _bind_backend(fail_after=30)
    except (ImportError, OSError, RuntimeError) as e:
        print(f"[WARN] 后端锚定失败，前端进程可能无法随后端退出: {e}", file=sys.stderr)

    frontend_port = 8765
    if _frontend_healthy(frontend_port):
        print(f"[OK] 前端服务已在运行 (端口 {frontend_port})")
    else:
        # 同步绑定（占用时 create_server 内部自动回退到空闲端口并打印），
        # 实际端口以绑定结果为准再开窗口——只做启动前探测存在竞态：
        # 探测后由别的进程抢绑仍会 EADDRINUSE，且双栈监听下探测可能误判空闲。
        print("[..] 启动前端服务...")
        _server_instance = server.create_server(frontend_port)
        frontend_port = int(_server_instance.server_address[1])
        if frontend_port != 8765:
            print(f"[..] 端口 8765 被占用或前端无响应，改用端口 {frontend_port}")
        _server_thread = threading.Thread(
            target=_start_server, kwargs={"instance": _server_instance}, daemon=True
        )
        _server_thread.start()
        # 等前端真正可访问再开窗口，避免首次 loadFinished(False) 后还要手动刷新
        for _ in range(30):
            if _frontend_healthy(frontend_port):
                break
            time.sleep(0.1)
        else:
            print("[WARN] 前端服务 3s 内未就绪，窗口可能显示加载失败", file=sys.stderr)

    atexit.register(_stop_server)

    def _signal_handler(signum, frame):
        print("\n[OK] 收到终止信号，正在关闭...")
        _stop_pet()
        _stop_server()
        _stop_backend()
        sys.exit(0)

    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, _signal_handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _signal_handler)

    app = QApplication(sys.argv)
    app.setApplicationName("cortex")
    app.setOrganizationName("cortex")
    app.setWindowIcon(_make_app_icon())
    app.setQuitOnLastWindowClosed(False)

    global _profile
    # 命名 profile + 显式持久化路径，使 localStorage/cookies 真正落盘。
    # defaultProfile() 是 off-the-record（无痕），localStorage 随进程退出丢失，
    # 导致前端语言/主题等偏好无法持久化（"关闭应用再打开又变回默认"）。
    from PyQt6.QtCore import QStandardPaths
    _appdata = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
    _profile = QWebEngineProfile("cortex")
    _profile.setPersistentStoragePath(os.path.join(_appdata, "webengine"))
    _profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.NoCache)
    _profile.setHttpCacheMaximumSize(0)
    # 允许网页访问剪贴板，否则前端「复制」按钮的 navigator.clipboard 不可用
    # （必须在 QApplication 创建后调用，其 settings() 才是有效的全局设置）
    _profile.settings().setAttribute(
        QWebEngineSettings.WebAttribute.JavascriptCanAccessClipboard, True
    )

    scheme = "https" if os.getenv("CORTEX_UI_CERT") else "http"
    window = MainWindow(app, f"{scheme}://127.0.0.1:{frontend_port}")
    _mark("Qt 窗口构造完成")
    window.show()
    _mark("窗口 show（页面开始加载）")  # 页面打开的标志点
    print("[OK] cortex 已启动")
    if not _frontend_healthy(frontend_port):
        print(f"[WARN] 前端页面不可访问: http://127.0.0.1:{frontend_port}", file=sys.stderr)

    # 桌宠独立进程：先启动 Qt，再经后端监管器拉起桌宠窗口；
    # 后端冷启动耗时可能超过 2.5s，连接未就绪时自动重试（最长 60s），避免单次失败后永久不启动。
    from PyQt6.QtCore import QTimer
    _pet_retry_state = {"attempts": 0}

    def _create_pet_later():
        if os.environ.get("CORTEX_DISABLE_PET", "0") == "1":
            print("[..] 桌宠已禁用 (CORTEX_DISABLE_PET=1)")
            return
        import json as _json
        import urllib.request as _urlreq
        _pet_retry_state["attempts"] += 1
        attempt = _pet_retry_state["attempts"]
        try:
            # 遵循上次的设置：~/.cortex/settings.json 里 DESKTOP_PET_ENABLED=false 时
            # 不自动拉起桌宠，避免用户每次打开项目都被重新弹出桌宠。
            _cfg_req = _urlreq.Request(
                _backend_base() + "/config",
                headers=_local_auth_headers({"Accept": "application/json"}),
            )
            with _urlreq.urlopen(_cfg_req, timeout=5) as resp:
                _cfg = (_json.loads(resp.read().decode("utf-8") or "{}") or {}).get("data") or {}
            if _cfg.get("DESKTOP_PET_ENABLED") is False:
                print("[..] 桌宠已关闭（遵循上次设置），不自动启动", flush=True)
                return
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
            if attempt < 30:
                QTimer.singleShot(2000, _create_pet_later)
                return
            print(f"[..] 桌宠读取配置超时，放弃自动启动: {e}", flush=True)
            return
        try:
            req = _urlreq.Request(
                _backend_base() + "/stream/pet/window/start",
                data=_json.dumps({}).encode("utf-8"),
                headers=_local_auth_headers({"Content-Type": "application/json"}),
                method="POST",
            )
            with _urlreq.urlopen(req, timeout=15) as resp:
                data = _json.loads(resp.read().decode("utf-8") or "{}")
            d = (data.get("data") if isinstance(data, dict) else None) or {}
            if data.get("success"):
                if d.get("already_running"):
                    print(f"[OK] 桌宠窗口已在运行 (pid={d.get('pid')})", flush=True)
                else:
                    print(f"[OK] 桌宠已启动（独立进程 pid={d.get('pid')}，后端监管）", flush=True)
            else:
                print(f"[..] 桌宠启动被拒绝: {(data.get('error') if isinstance(data, dict) else None) or 'unknown'}")
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
            if attempt < 30:
                QTimer.singleShot(2000, _create_pet_later)
            else:
                print(f"[..] 桌宠启动失败（已重试 {attempt} 次）: {e}", flush=True)

    QTimer.singleShot(1500, _create_pet_later)

    exit_code = app.exec()
    _stop_pet()
    _stop_server()
    _stop_backend()
    sys.exit(exit_code)


if __name__ == "__main__":
    # PyInstaller + multiprocessing：resource_tracker/semaphore_tracker 子进程
    # （argv 形如 "-B -S -I -c from multiprocessing.resource_tracker import main;main(n)"）
    # 也会进入 __main__ 且 current_process().name 是 "MainProcess"。
    # PyInstaller 的 rthook 因 _args_from_interpreter_flags 不匹配而未拦截它们，
    # 导致它们重复执行 main() 创建 QApplication/窗口。这里兜底识别并让它们
    # 执行各自的 multiprocessing 辅助工作（exec 命令）后退出，不创建 GUI。
    try:
        _mp_child_cmd = ""
        if "-c" in sys.argv:
            _idx = sys.argv.index("-c")
            if len(sys.argv) > _idx + 1:
                _cmd = sys.argv[_idx + 1]
                if any(k in _cmd for k in (
                    "multiprocessing.resource_tracker",
                    "multiprocessing.semaphore_tracker",
                    "multiprocessing.forkserver",
                    "multiprocessing.spawn",
                )):
                    _mp_child_cmd = _cmd
        if _mp_child_cmd:
            # 转交真正的 multiprocessing 辅助工作，不创建 GUI
            exec(compile(_mp_child_cmd, "<multiprocessing>", "exec"))
            sys.exit(0)
    except SystemExit:
        raise
    except Exception as _e:
        print(f"[..] multiprocessing 子进程转交失败: {_e}", flush=True)
        sys.exit(0)
    main()
