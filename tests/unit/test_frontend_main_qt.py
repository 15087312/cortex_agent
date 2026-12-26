"""PyQt6 desktop shell (frontend/main.py) unit & behavioral tests.

Tests zoom clamping, offscreen geometry fallback, loadFinished error page,
renderProcessTerminated reload, macOS ApplicationActivate restore,
Cmd+, preferences navigation, DevTools mount/close, and bounded _stop_pet().
"""

import importlib
import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def _install_fake_pyqt6():
    """Install minimal fake PyQt6 modules so frontend/main.py can be imported without a display."""
    qt_mod = types.ModuleType("PyQt6")
    qtwidgets = types.ModuleType("PyQt6.QtWidgets")
    qtcore = types.ModuleType("PyQt6.QtCore")
    qtgui = types.ModuleType("PyQt6.QtGui")
    qtwebwidgets = types.ModuleType("PyQt6.QtWebEngineWidgets")
    qtwebcore = types.ModuleType("PyQt6.QtWebEngineCore")

    class _Signal:
        def __init__(self):
            self._slots = []

        def connect(self, fn):
            self._slots.append(fn)

        def emit(self, *args, **kwargs):
            for fn in list(self._slots):
                fn(*args, **kwargs)

    class _FakeRect:
        def __init__(self, x=0, y=0, w=1280, h=800):
            self._x, self._y, self._w, self._h = x, y, w, h

        def intersects(self, other):
            return not (
                self._x + self._w <= other._x
                or other._x + other._w <= self._x
                or self._y + self._h <= other._y
                or other._y + other._h <= self._y
            )

        def center(self):
            return types.SimpleNamespace(
                x=lambda: self._x + self._w // 2,
                y=lambda: self._y + self._h // 2,
            )

    class _FakeWidget:
        def __init__(self, *args, **kwargs):
            self._visible = False
            self._w = 1280
            self._h = 800
            self._x = 0
            self._y = 0
            self._maximized = False
            self._title = ""
            self.destroyed = _Signal()

        def setWindowTitle(self, t):
            self._title = t

        def setMinimumSize(self, w, h):
            pass

        def setMinimumWidth(self, w):
            pass

        def setAttribute(self, *args):
            pass

        def setStyleSheet(self, s):
            pass

        def resize(self, w, h):
            self._w, self._h = w, h

        def move(self, x, y):
            self._x, self._y = x, y

        def width(self):
            return self._w

        def height(self):
            return self._h

        def frameGeometry(self):
            return _FakeRect(self._x, self._y, self._w, self._h)

        def show(self):
            self._visible = True

        def showNormal(self):
            self._visible = True
            self._maximized = False

        def showMaximized(self):
            self._visible = True
            self._maximized = True

        def showMinimized(self):
            pass

        def isMaximized(self):
            return self._maximized

        def hide(self):
            self._visible = False

        def close(self):
            self._visible = False
            self.destroyed.emit()

        def isVisible(self):
            return self._visible

        def raise_(self):
            pass

        def activateWindow(self):
            pass

        def saveGeometry(self):
            return b"geom"

        def restoreGeometry(self, geom):
            # Simulate restoring offscreen coordinates when test provides marker
            if geom == b"OFFSCREEN":
                self._x, self._y = -9999, -9999
            return True

        def eventFilter(self, obj, event):
            return False

        def changeEvent(self, event):
            pass

        def windowState(self):
            return 0

    class _FakeMenu:
        def __init__(self, title=""):
            self.title = title
            self.actions = []

        def addMenu(self, title):
            m = _FakeMenu(title)
            self.actions.append(m)
            return m

        def addAction(self, act):
            if isinstance(act, str):
                a = _FakeAction(act)
                self.actions.append(a)
                return a
            self.actions.append(act)
            return act

        def addSeparator(self):
            pass

    class _FakeAction:
        class MenuRole:
            AboutRole = 1
            PreferencesRole = 2
            QuitRole = 3

        def __init__(self, text="", parent=None):
            self.text = text
            self.shortcut = None
            self.triggered = _Signal()

        def setMenuRole(self, role):
            self.role = role

        def setShortcut(self, sc):
            self.shortcut = sc

    class _FakeMainWindow(_FakeWidget):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._mb = _FakeMenu("menubar")
            self._central = None

        def menuBar(self):
            return self._mb

        def setCentralWidget(self, w):
            self._central = w

    class _FakeSplitter(_FakeWidget):
        def __init__(self, *args, **kwargs):
            super().__init__()
            self._widgets = []

        def setChildrenCollapsible(self, v):
            pass

        def setHandleWidth(self, w):
            pass

        def addWidget(self, w):
            self._widgets.append(w)

        def count(self):
            return len(self._widgets)

        def widget(self, i):
            return self._widgets[i]

        def setSizes(self, sizes):
            self._sizes = sizes

    class _FakeWebPage:
        class WebAction:
            Undo = 1
            Redo = 2
            Cut = 3
            Copy = 4
            Paste = 5
            SelectAll = 6

        class Feature:
            MediaAudioCapture = 1
            MediaAudioVideoCapture = 2
            Notifications = 3

        class PermissionPolicy:
            PermissionGrantedByUser = 1
            PermissionDeniedByUser = 2

        def __init__(self, *args, **kwargs):
            self.newWindowRequested = _Signal()
            self.permissionRequested = _Signal()
            self.featurePermissionRequested = _Signal()
            self.windowCloseRequested = _Signal()
            self.loadFinished = _Signal()
            self.js_calls = []
            self.devtools_page = None
            self.bg_color = None

        def setBackgroundColor(self, c):
            self.bg_color = c

        def runJavaScript(self, script, cb=None):
            self.js_calls.append(script)
            if cb:
                cb("light")

        def setDevToolsPage(self, page):
            self.devtools_page = page

        def triggerAction(self, act):
            pass

        def url(self):
            return _FakeUrl("http://127.0.0.1:8765")

    class _FakeWebView(_FakeWidget):
        def __init__(self, *args, **kwargs):
            super().__init__()
            self._page = _FakeWebPage()
            self._zoom = 1.0
            self._url = None
            self._html = ""
            self.loadFinished = _Signal()
            self.renderProcessTerminated = _Signal()

        def setPage(self, p):
            self._page = p

        def page(self):
            return self._page

        def setUrl(self, u):
            self._url = u

        def setHtml(self, html):
            self._html = html

        def zoomFactor(self):
            return self._zoom

        def setZoomFactor(self, f):
            self._zoom = f

        def reload(self):
            pass

        def stop(self):
            pass

    class _FakeUrl:
        def __init__(self, s=""):
            self._s = str(s)

        def toString(self):
            return self._s

    class _FakeSettings:
        store = {}

        def __init__(self, *args):
            pass

        def value(self, k):
            return self.store.get(k)

        def setValue(self, k, v):
            self.store[k] = v

    class _FakeEvent:
        class Type:
            ApplicationActivate = 121
            WindowStateChange = 105

        def __init__(self, t):
            self._t = t

        def type(self):
            return self._t

    class _FakeQt:
        class GlobalColor:
            transparent = 0

        class AlignmentFlag:
            AlignCenter = 0

        class ColorScheme:
            Dark = 2
            Light = 1

        class Orientation:
            Horizontal = 1

        class WidgetAttribute:
            WA_DeleteOnClose = 1
            WA_QuitOnClose = 2

        class WindowState:
            WindowMinimized = 1

    class _FakeKeySequence:
        class StandardKey:
            Quit = "Quit"
            Refresh = "Refresh"
            Close = "Close"
            Undo = "Undo"
            Redo = "Redo"
            Cut = "Cut"
            Copy = "Copy"
            Paste = "Paste"
            SelectAll = "SelectAll"
            ZoomIn = "ZoomIn"
            ZoomOut = "ZoomOut"

        def __init__(self, k):
            self.k = k

    class _FakeColor:
        def __init__(self, name="#ffffff"):
            self._name = name if isinstance(name, str) else getattr(name, "_name", "#ffffff")

        def name(self):
            return self._name

    qtwidgets.QApplication = MagicMock
    qtwidgets.QMainWindow = _FakeMainWindow
    qtwidgets.QMenu = _FakeMenu
    qtwidgets.QMessageBox = MagicMock
    qtwidgets.QSplitter = _FakeSplitter
    qtwidgets.QSystemTrayIcon = MagicMock
    qtwidgets.QVBoxLayout = MagicMock
    qtwidgets.QWidget = _FakeWidget

    qtcore.QTimer = MagicMock
    qtcore.QUrl = _FakeUrl
    qtcore.QSettings = _FakeSettings
    qtcore.Qt = _FakeQt
    qtcore.QRect = _FakeRect
    qtcore.QLockFile = MagicMock
    qtcore.QEvent = _FakeEvent

    qtgui.QAction = _FakeAction
    qtgui.QKeySequence = _FakeKeySequence
    qtgui.QIcon = MagicMock
    qtgui.QPixmap = MagicMock
    qtgui.QPainter = MagicMock
    qtgui.QColor = _FakeColor
    qtgui.QFont = MagicMock
    qtgui.QPalette = MagicMock
    qtgui.QBrush = MagicMock
    qtgui.QPen = MagicMock
    qtgui.QLinearGradient = MagicMock

    qtwebwidgets.QWebEngineView = _FakeWebView
    qtwebcore.QWebEngineProfile = MagicMock
    qtwebcore.QWebEnginePage = _FakeWebPage
    qtwebcore.QWebEngineSettings = MagicMock

    modules = {
        "PyQt6": qt_mod,
        "PyQt6.QtWidgets": qtwidgets,
        "PyQt6.QtCore": qtcore,
        "PyQt6.QtGui": qtgui,
        "PyQt6.QtWebEngineWidgets": qtwebwidgets,
        "PyQt6.QtWebEngineCore": qtwebcore,
    }
    return modules, _FakeRect, _FakeSettings, _FakeEvent, _FakeQt


@pytest.fixture
def qt_main_env(monkeypatch):
    modules, FakeRect, FakeSettings, FakeEvent, FakeQt = _install_fake_pyqt6()
    FakeSettings.store.clear()
    for name, mod in modules.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "frontend.main", raising=False)
    # Prevent orphan watchdog from spawning threads during import
    fake_wd = types.ModuleType("infra.watchdog")
    fake_wd.enable = lambda *a, **kw: None
    fake_wd.bind_backend = lambda *a, **kw: None
    monkeypatch.setitem(sys.modules, "infra.watchdog", fake_wd)

    fm = importlib.import_module("frontend.main")
    screen = types.SimpleNamespace(availableGeometry=lambda: FakeRect(0, 0, 1440, 900))
    app = MagicMock()
    app.styleHints.return_value.colorScheme.return_value = FakeQt.ColorScheme.Dark
    app.screens.return_value = [screen]
    app.primaryScreen.return_value = screen
    return fm, app, FakeSettings, FakeEvent


def _find_action(window, text):
    for menu in window.menuBar().actions:
        for act in getattr(menu, "actions", []):
            if getattr(act, "text", None) == text:
                return act
    return None


def test_zoom_factor_clamping_bounds(qt_main_env):
    fm, app, _, _ = qt_main_env
    win = fm.MainWindow(app, "http://127.0.0.1:8765")

    zoom_in = _find_action(win, "Zoom In")
    zoom_out = _find_action(win, "Zoom Out")
    actual = _find_action(win, "Actual Size")
    assert zoom_in and zoom_out and actual

    win.browser.setZoomFactor(4.95)
    zoom_in.triggered.emit()
    assert win.browser.zoomFactor() == 5.0

    win.browser.setZoomFactor(0.30)
    zoom_out.triggered.emit()
    assert win.browser.zoomFactor() == 0.25

    actual.triggered.emit()
    assert win.browser.zoomFactor() == 1.0


def test_restore_geometry_moves_offscreen_window_back_to_primary_screen(qt_main_env):
    fm, app, FakeSettings, _ = qt_main_env
    FakeSettings.store["window/geometry"] = b"OFFSCREEN"

    win = fm.MainWindow(app, "http://127.0.0.1:8765")
    # 离屏坐标 (-9999, -9999) 必须被拉回主屏可用区域内
    assert win._x >= 0 and win._y >= 0
    assert win.width() <= 1280 and win.height() <= 800


def test_load_finished_false_injects_error_page_and_render_crash_reloads(qt_main_env):
    fm, app, _, _ = qt_main_env
    url = "http://127.0.0.1:8765"
    win = fm.MainWindow(app, url)

    # 加载失败 → 注入可读中文错误页而非永久白屏
    win.browser.loadFinished.emit(False)
    assert "页面加载失败" in win.browser._html
    assert url in win.browser._html

    # 渲染进程崩溃 → 自动重新加载原始 URL
    win.browser._url = None
    win.browser.renderProcessTerminated.emit(1, 1)
    assert win.browser._url is not None
    assert win.browser._url.toString() == url


def test_macos_dock_activate_restores_hidden_window(qt_main_env):
    fm, app, _, FakeEvent = qt_main_env
    win = fm.MainWindow(app, "http://127.0.0.1:8765")
    win.hide()
    assert not win.isVisible()

    win.eventFilter(app, FakeEvent(FakeEvent.Type.ApplicationActivate))
    assert win.isVisible()


def test_preferences_shortcut_navigates_to_settings_and_devtools_toggles(qt_main_env):
    fm, app, _, _ = qt_main_env
    win = fm.MainWindow(app, "http://127.0.0.1:8765")
    win.hide()

    pref = _find_action(win, "Preferences...")
    assert pref is not None
    pref.triggered.emit()
    assert win.isVisible()
    assert any("#/settings" in js for js in win.browser.page().js_calls)

    # DevTools 挂载与关闭
    dt_act = _find_action(win, "Toggle Developer Tools")
    assert dt_act is not None
    dt_act.triggered.emit()
    assert win._dev_tools is not None
    assert win.browser.page().devtools_page is not None

    dt_act.triggered.emit()
    assert win._dev_tools is None


def test_stop_pet_bounded_when_api_fails_and_process_stuck(qt_main_env, tmp_path):
    fm, _, _, _ = qt_main_env
    pid_dir = tmp_path / ".cortex"
    pid_dir.mkdir()
    pid_file = pid_dir / "pet_window_pid.json"
    pid_file.write_text('{"pid": 42424}', encoding="utf-8")

    killed_signals = []

    def fake_kill(pid, sig):
        killed_signals.append((pid, sig))
        return None  # 模拟进程忽略 SIGTERM 一直存活，直到 SIGKILL

    fake_ps = types.SimpleNamespace(stdout="python3 pet_launch.py")
    clock = {"t": 100.0}

    def fake_time():
        clock["t"] += 1.5  # 快速推进 deadline，验证退出有上限不死循环
        return clock["t"]

    with patch("urllib.request.urlopen", side_effect=OSError("backend down")), \
         patch.object(Path, "home", return_value=tmp_path), \
         patch("subprocess.run", return_value=fake_ps), \
         patch("os.kill", side_effect=fake_kill), \
         patch("time.time", side_effect=fake_time), \
         patch("time.sleep", return_value=None):
        fm._stop_pet()

    # 必须先发 SIGTERM，超时后兜底发 SIGKILL，且清理 PID 文件
    import signal as _sig
    sigs = [s for _, s in killed_signals]
    assert _sig.SIGTERM in sigs
    assert _sig.SIGKILL in sigs
    assert not pid_file.exists()
