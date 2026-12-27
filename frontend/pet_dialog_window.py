"""独立顶层毛玻璃胶囊指令弹窗（SkydiveDialogWindow / 兼容别名 PetDialogWindow）— 专供 Skydive 使用

与 Live2D 桌宠完全解耦，仅服务于 Skydive 桌面操控：
- 默认隐藏，不随桌宠启动而自动弹出；
- 当 Skydive 会话启动、收到待确认审批或从 Skydive 页面显式呼出时弹出到屏幕最上层；
- 当 Skydive 会话停止时自动隐藏并清除视觉排除区域；
- 不监听桌宠对话回复（`/stream/pet/last-reply`），桌宠聊天仅走独立的纯黑气泡窗；
- 按住胶囊空白处可自由拖动，并自动向 Skydive 上报 `skydive_dialog` 排除区域。
"""
from __future__ import annotations

import json
import http.client
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

_DEFAULT_URLOPEN = urllib.request.urlopen
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _open_local_url(req: urllib.request.Request, timeout: float):
    """本机回环请求绕过系统代理，避免 macOS 代理软件劫持或挂死 127.0.0.1 请求。"""
    host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
    if urllib.request.urlopen is _DEFAULT_URLOPEN and host in _LOOPBACK_HOSTS:
        return _LOOPBACK_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _resolve_local_api_key() -> str:
    key = (os.environ.get("SIMPLE_API_KEY") or "").strip()
    if key:
        return key
    try:
        from config.settings import settings

        return str(getattr(settings, "SIMPLE_API_KEY", "") or "").strip()
    except (ImportError, TypeError, ValueError, KeyError, AttributeError):
        return ""


def _auth_headers(base: dict) -> dict:
    """统一附带 X-API-Key 与本机 X-Cortex-Bridge 凭证，避免无环境变量密钥时 401。"""
    try:
        from frontend.pet_bridge import _local_auth_headers

        return _local_auth_headers(base)
    except Exception:
        headers = dict(base)
        api_key = _resolve_local_api_key()
        if api_key:
            headers["X-API-Key"] = api_key
        return headers


def _http_get_json(url: str, timeout: float = 3.0) -> Optional[dict]:
    try:
        headers = _auth_headers({"Accept": "application/json"})
        req = urllib.request.Request(url, headers=headers)
        with _open_local_url(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError):
        return None


def _http_send_json(url: str, payload: dict, method: str = "POST", timeout: float = 5.0) -> Optional[dict]:
    try:
        headers = _auth_headers({"Content-Type": "application/json", "Accept": "application/json"})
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
            import logging as _logging
            _logging.getLogger(__name__).debug("[pet_dialog_window] 读取 HTTPError 正文跳过: %s", _exc)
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
        return parsed
    except (TimeoutError, socket.timeout):
        return {"success": False, "detail": "请求超时，后端响应过慢", "_error_kind": "timeout"}
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            return {"success": False, "detail": "请求超时，后端响应过慢", "_error_kind": "timeout"}
        return {"success": False, "detail": f"无法连接后端服务（{exc.reason}）", "_error_kind": "url_error"}
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError):
        return None


def _http_post_json(url: str, payload: dict, timeout: float = 5.0) -> Optional[dict]:
    return _http_send_json(url, payload, method="POST", timeout=timeout)


def _http_put_json(url: str, payload: dict, timeout: float = 5.0) -> Optional[dict]:
    return _http_send_json(url, payload, method="PUT", timeout=timeout)


def _parse_sse_data(raw_line: bytes) -> Optional[dict]:
    if not isinstance(raw_line, (bytes, bytearray)) or not raw_line.startswith(b"data:"):
        return None
    try:
        obj = json.loads(bytes(raw_line[5:]).strip())
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


try:
    from PyQt6.QtCore import QEvent, QPoint, QPointF, QRectF, QTimer, Qt, pyqtSignal
    from PyQt6.QtGui import (
        QBrush,
        QColor,
        QFont,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
    )
    from PyQt6.QtWidgets import (
        QApplication,
        QGraphicsDropShadowEffect,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )

    _QT_AVAILABLE = isinstance(QWidget, type)
    if not _QT_AVAILABLE:
        QWidget = object  # type: ignore[assignment,misc]
except ImportError:
    _QT_AVAILABLE = False
    QWidget = object  # type: ignore[assignment,misc]


if _QT_AVAILABLE:

    class _CloseCircleButton(QPushButton):
        """左上角突出的圆形半透明关闭按钮 `×`。"""

        def __init__(self, parent=None):
            super().__init__(parent)
            self.setFixedSize(30, 30)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip("关闭对话框")
            self._hovered = False

        def enterEvent(self, event) -> None:
            self._hovered = True
            self.update()
            super().enterEvent(event)

        def leaveEvent(self, event) -> None:
            self._hovered = False
            self.update()
            super().leaveEvent(event)

        def paintEvent(self, event) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)
            bg = QColor(78, 82, 90, 232) if self._hovered else QColor(58, 61, 68, 224)
            border = QColor(255, 255, 255, 76 if self._hovered else 48)
            p.setBrush(QBrush(bg))
            p.setPen(QPen(border, 1.0))
            p.drawEllipse(rect)

            cx, cy = self.width() / 2.0, self.height() / 2.0
            r = 5.2
            pen = QPen(QColor(232, 235, 240, 245 if self._hovered else 220), 1.9)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawLine(QPointF(cx - r, cy - r), QPointF(cx + r, cy + r))
            p.drawLine(QPointF(cx + r, cy - r), QPointF(cx - r, cy + r))
            p.end()

    class _MicIconButton(QPushButton):
        """右侧线性风格麦克风按钮。"""

        def __init__(self, parent=None):
            super().__init__(parent)
            self.setFixedSize(36, 36)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip("点击开启/关闭实时语音")
            self._hovered = False
            self._state = "off"  # "off" | "ready" | "active"

        def set_voice_state(self, state: str, tooltip: str = "") -> None:
            if state != self._state:
                self._state = state
                self.update()
            if tooltip:
                self.setToolTip(tooltip)

        def enterEvent(self, event) -> None:
            self._hovered = True
            self.update()
            super().enterEvent(event)

        def leaveEvent(self, event) -> None:
            self._hovered = False
            self.update()
            super().leaveEvent(event)

        def paintEvent(self, event) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

            if self._state == "active":
                p.setBrush(QBrush(QColor(248, 113, 113, 46)))
                p.setPen(QPen(QColor(248, 113, 113, 195), 1.1))
                p.drawEllipse(QRectF(2, 2, 32, 32))
                color = QColor(248, 113, 113, 250)
            elif self._state == "ready":
                p.setBrush(QBrush(QColor(122, 170, 255, 42)))
                p.setPen(QPen(QColor(122, 170, 255, 175), 1.0))
                p.drawEllipse(QRectF(2, 2, 32, 32))
                color = QColor(122, 170, 255, 245)
            else:
                if self._hovered:
                    p.setBrush(QBrush(QColor(255, 255, 255, 20)))
                    p.setPen(Qt.PenStyle.NoPen)
                    p.drawEllipse(QRectF(2, 2, 32, 32))
                color = QColor(214, 217, 222, 240 if self._hovered else 190)

            pen = QPen(color, 1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)

            cx, cy = self.width() / 2.0, self.height() / 2.0
            p.drawRoundedRect(QRectF(cx - 4.0, cy - 9.0, 8.0, 12.0), 4.0, 4.0)
            arc_rect = QRectF(cx - 7.0, cy - 4.5, 14.0, 11.5)
            p.drawArc(arc_rect, 0, -180 * 16)
            p.drawLine(QPointF(cx, cy + 7.0), QPointF(cx, cy + 10.5))
            p.drawLine(QPointF(cx - 3.5, cy + 10.5), QPointF(cx + 3.5, cy + 10.5))
            p.end()

    class _PillBodyWidget(QWidget):
        """深炭灰磨砂质感胶囊主体。"""

        def paintEvent(self, event) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(0.75, 0.75, self.width() - 1.5, self.height() - 1.5)
            radius = min(29.0, rect.height() / 2.0)

            grad = QLinearGradient(0.0, 0.0, 0.0, self.height())
            grad.setColorAt(0.0, QColor(44, 44, 46, 236))
            grad.setColorAt(0.5, QColor(33, 33, 35, 238))
            grad.setColorAt(1.0, QColor(25, 25, 27, 242))
            p.setBrush(QBrush(grad))
            p.setPen(QPen(QColor(255, 255, 255, 42), 1.0))
            p.drawRoundedRect(rect, radius, radius)
            p.end()

    class SkydiveDialogWindow(QWidget):
        """专供 Skydive 桌面操控使用的独立顶层毛玻璃胶囊指令弹窗。"""

        _show_message_signal = pyqtSignal(str, bool)
        _voice_state_signal = pyqtSignal(bool, str, str)
        _session_state_signal = pyqtSignal(dict, bool)
        _overlay_cmd_signal = pyqtSignal(dict)

        BASE_W = 468
        MIN_PILL_H = 58
        MAX_PILL_H = 190
        PAD_LEFT = 22
        PAD_TOP = 18
        PAD_RIGHT = 22
        PAD_BOTTOM = 24

        def __init__(self, backend_url: str = "http://127.0.0.1:8080", parent=None, bridge=None):
            # 使用 Qt.WindowType.Tool（macOS 上对应 NSPanel，支持 NonactivatingPanel + becomesKeyOnlyIfNeeded）
            # 配合 WA_ShowWithoutActivating，确保被动弹窗时绝不抢占用户正在输入的前台应用焦点
            flags = (
                Qt.WindowType.Tool
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
            )
            super().__init__(parent, flags)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
            # 弹出时绝不抢占当前前台应用焦点；仅在用户主动点击输入框时由 _focus_input() 显式激活
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

            self.backend_url = backend_url.rstrip("/")
            self._bridge = bridge
            self._running = True
            self._voice_running = False
            self._drag_offset: Optional[QPoint] = None
            self._showing_reply = False
            self._has_placed = False
            self._session_active = False
            self._session_paused = False
            self._session_label = ""
            self._pending_approval: Optional[dict] = None
            self._user_dismissed_session = False
            self._missing_perm_key = ""
            self._missing_perm_msg = ""
            self._notice_text = ""
            self._notice_is_error = False
            self._notice_timer = QTimer(self)
            self._notice_timer.setSingleShot(True)
            self._notice_timer.timeout.connect(self._clear_notice)

            # 不使用 QGraphicsDropShadowEffect：macOS Retina 下会在透明无框窗周围产生裁切杂线；
            # 改为在 PetDialogWindow.paintEvent 中直接绘制柔化多层圆角阴影。
            self._pill = _PillBodyWidget(self)

            outer = QVBoxLayout(self._pill)
            outer.setContentsMargins(24, 9, 12, 9)
            outer.setSpacing(6)

            main_row = QHBoxLayout()
            main_row.setContentsMargins(0, 0, 0, 0)
            main_row.setSpacing(10)

            self._input = QLineEdit(self._pill)
            self._input.setPlaceholderText("Control computer")
            # ClickFocus 防止窗口弹出时 Qt 自动将焦点切入输入框并抢走前台输入法焦点
            self._input.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
            _in_font = QFont()
            if hasattr(_in_font, "setFamilies"):
                _in_font.setFamilies(["SF Pro Text", "Segoe UI", "PingFang SC", "Microsoft YaHei UI", "Microsoft YaHei", "Helvetica Neue", "Arial"])
                _in_font.setPointSize(17)
                _in_font.setWeight(QFont.Weight.DemiBold)
            else:
                _in_font = QFont("SF Pro Text", 17, QFont.Weight.DemiBold)
            self._input.setFont(_in_font)
            self._input.setStyleSheet(
                """
                QLineEdit {
                    background: transparent;
                    border: none;
                    color: #e5e7eb;
                    selection-background-color: rgba(56, 189, 248, 120);
                }
                QLineEdit::placeholder {
                    color: rgba(210, 214, 220, 180);
                }
                """
            )
            self._input.returnPressed.connect(self._submit_input)
            self._input.installEventFilter(self)
            self._pill.installEventFilter(self)

            self._reply_label = QLabel(self._pill)
            self._reply_label.setWordWrap(True)
            self._reply_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            _rep_font = QFont()
            if hasattr(_rep_font, "setFamilies"):
                _rep_font.setFamilies(["PingFang SC", "Microsoft YaHei UI", "Microsoft YaHei", "SF Pro Text", "Segoe UI", "Helvetica Neue", "Arial"])
                _rep_font.setPointSize(15)
                _rep_font.setWeight(QFont.Weight.Medium)
            else:
                _rep_font = QFont("PingFang SC", 15, QFont.Weight.Medium)
            self._reply_label.setFont(_rep_font)
            self._reply_label.setStyleSheet("color: #f3f4f6; background: transparent; border: none;")
            self._reply_label.hide()

            self._mic_btn = _MicIconButton(self._pill)
            self._mic_btn.clicked.connect(self._toggle_voice)

            main_row.addWidget(self._input, 1)
            main_row.addWidget(self._reply_label, 1)
            main_row.addWidget(self._mic_btn, 0, Qt.AlignmentFlag.AlignVCenter)
            outer.addLayout(main_row)

            # 按需展开的紧凑状态/审批/权限条（空闲时隐藏，保持与极简胶囊完全一致）
            self._status_bar = QWidget(self._pill)
            sb_layout = QHBoxLayout(self._status_bar)
            sb_layout.setContentsMargins(0, 2, 4, 0)
            sb_layout.setSpacing(6)

            self._status_text = QLabel("", self._status_bar)
            _st_font = QFont()
            if hasattr(_st_font, "setFamilies"):
                _st_font.setFamilies(["PingFang SC", "Microsoft YaHei UI", "Microsoft YaHei", "SF Pro Text", "Segoe UI", "Arial"])
                _st_font.setPointSize(11)
            else:
                _st_font = QFont("PingFang SC", 11)
            self._status_text.setFont(_st_font)
            self._status_text.setStyleSheet("color: #cbd5e1; background: transparent;")
            self._status_text.setWordWrap(False)

            btn_css = (
                "QPushButton { background: rgba(255,255,255,0.10); color: #e5e7eb;"
                " border: 1px solid rgba(255,255,255,0.20); border-radius: 7px;"
                " padding: 2px 8px; font-size: 11px; }"
                "QPushButton:hover { background: rgba(255,255,255,0.18); }"
            )
            ok_css = (
                "QPushButton { background: rgba(34,197,94,0.85); color: #ffffff;"
                " border: none; border-radius: 7px; padding: 2px 10px;"
                " font-size: 11px; font-weight: 600; }"
                "QPushButton:hover { background: rgba(34,197,94,1.0); }"
            )
            danger_css = (
                "QPushButton { background: rgba(239,68,68,0.22); color: #fecaca;"
                " border: 1px solid rgba(248,113,113,0.45); border-radius: 7px;"
                " padding: 2px 8px; font-size: 11px; }"
                "QPushButton:hover { background: rgba(239,68,68,0.42); }"
            )

            self._perm_btn = QPushButton("去授权", self._status_bar)
            self._perm_btn.setStyleSheet(btn_css)
            self._perm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._perm_btn.clicked.connect(self._on_open_perm_settings)

            self._approve_btn = QPushButton("确认", self._status_bar)
            self._approve_btn.setStyleSheet(ok_css)
            self._approve_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._approve_btn.clicked.connect(self._on_approve_clicked)

            self._reject_btn = QPushButton("取消", self._status_bar)
            self._reject_btn.setStyleSheet(btn_css)
            self._reject_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._reject_btn.clicked.connect(self._on_reject_clicked)

            self._pause_btn = QPushButton("暂停", self._status_bar)
            self._pause_btn.setStyleSheet(btn_css)
            self._pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._pause_btn.clicked.connect(self._on_pause_clicked)

            self._stop_btn = QPushButton("停", self._status_bar)
            self._stop_btn.setStyleSheet(danger_css)
            self._stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._stop_btn.clicked.connect(self._on_stop_clicked)

            sb_layout.addWidget(self._status_text, 1)
            for b in (self._perm_btn, self._approve_btn, self._reject_btn, self._pause_btn, self._stop_btn):
                b.hide()
                sb_layout.addWidget(b, 0)
            self._status_bar.hide()
            outer.addWidget(self._status_bar)

            self._close_btn = _CloseCircleButton(self)
            self._close_btn.clicked.connect(self._on_close_clicked)
            self._close_btn.raise_()

            self._show_message_signal.connect(self._apply_model_message)
            self._voice_state_signal.connect(self._apply_voice_state)
            self._session_state_signal.connect(self._on_bridge_session_status)
            self._overlay_cmd_signal.connect(self._on_overlay_event)

            self._layout_geometry(self.MIN_PILL_H)
            self._place_default()

            self._poll_thread = None
            self._sse_thread = None
            if self._bridge is not None:
                # 仅响应 Skydive 会话、权限、语音与显式 overlay 弹窗指令，绝不响应桌宠聊天回复
                self._bridge.voice_status_changed.connect(self._on_bridge_voice_status)
                self._bridge.session_status_changed.connect(self._on_bridge_session_status)
                self._bridge.permissions_changed.connect(self._on_bridge_permissions)
                self._bridge.overlay_event.connect(self._on_overlay_event)
            else:
                self._poll_thread = threading.Thread(target=self._poll_loop, daemon=True, name="skydive-dialog-poll")
                self._poll_thread.start()
                self._sse_thread = threading.Thread(target=self._overlay_sse_loop, daemon=True, name="skydive-dialog-sse")
                self._sse_thread.start()

        def _layout_geometry(self, pill_h: int) -> None:
            ph = max(self.MIN_PILL_H, min(self.MAX_PILL_H, int(pill_h)))
            win_w = self.BASE_W + self.PAD_LEFT + self.PAD_RIGHT
            win_h = ph + self.PAD_TOP + self.PAD_BOTTOM
            old_geo = self.geometry()
            if self._has_placed and old_geo.height() != win_h:
                ny = old_geo.y() + (old_geo.height() - win_h)
                self.setGeometry(old_geo.x(), ny, win_w, win_h)
            else:
                self.resize(win_w, win_h)
            self._pill.setGeometry(self.PAD_LEFT, self.PAD_TOP, self.BASE_W, ph)
            self._close_btn.move(self.PAD_LEFT - 11, self.PAD_TOP - 8)
            self._close_btn.raise_()

        def _place_default(self) -> None:
            screen = self.screen() or QApplication.primaryScreen()
            if screen is not None:
                geo = screen.availableGeometry()
                nx = geo.center().x() - self.width() // 2
                ny = geo.bottom() - self.height() - 28
                self.move(nx, ny)
                self._has_placed = True
                self._report_exclude_region()

        def paintEvent(self, event) -> None:
            # 在透明外边距内绘制柔化多层胶囊阴影，无矩形边框或裁切杂线
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setPen(Qt.PenStyle.NoPen)
            pr = self._pill.geometry()
            if pr.width() > 0 and pr.height() > 0:
                base_r = min(29.0, pr.height() / 2.0)
                for spread, dy, alpha in ((10, 6, 16), (7, 4, 24), (4, 3, 32), (2, 2, 38)):
                    r = QRectF(
                        pr.x() - spread,
                        pr.y() - spread * 0.6 + dy,
                        pr.width() + spread * 2,
                        pr.height() + spread * 1.6,
                    )
                    p.setBrush(QBrush(QColor(0, 0, 0, alpha)))
                    p.drawRoundedRect(r, base_r + spread * 0.7, base_r + spread * 0.7)
            p.end()

        def showEvent(self, event) -> None:
            super().showEvent(event)
            try:
                from frontend.pet_bridge import apply_window_always_on_top
                apply_window_always_on_top(
                    self,
                    level=26,
                    has_shadow=False,
                    non_activating=True,
                    order_front=True,
                )
            except (ImportError, RuntimeError, AttributeError) as _exc:
                import logging as _logging; _logging.getLogger(__name__).debug("[showEvent] 应用置顶层级跳过: %s", _exc)

        def show_on_top(self) -> None:
            """弹窗到屏幕最上层（即使此前被点 × 关掉也重新呼出），绝不抢占当前前台输入焦点。"""
            if not self._has_placed:
                self._place_default()
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            if not self.isVisible():
                self.show()
            ordered = False
            try:
                from frontend.pet_bridge import apply_window_always_on_top
                ordered = bool(
                    apply_window_always_on_top(
                        self,
                        level=26,
                        has_shadow=False,
                        non_activating=True,
                        order_front=True,
                    )
                )
            except (ImportError, RuntimeError, AttributeError) as _exc:
                import logging as _logging; _logging.getLogger(__name__).debug("[show_on_top] 应用置顶层级跳过: %s", _exc)
            # macOS/Windows 下由原生 API 无激活置顶；其他平台回退 raise_() 避免激活抢焦点
            if not ordered:
                self.raise_()
            self._report_exclude_region()

        def _on_close_clicked(self) -> None:
            if self._session_active:
                self._user_dismissed_session = True
            self.hide()
            self._report_exclude_region(clear=True)

        def _recompute_height(self) -> None:
            # 窗口未 show() 时 QWidget.isVisible() 为 False；必须用 not isHidden() 判断子控件是否已展开
            extra_h = 0
            if not self._status_bar.isHidden():
                extra_h = max(28, self._status_bar.sizeHint().height() + 4)
            if self._showing_reply:
                msg = self._reply_label.text()
                avail_w = self.BASE_W - 24 - 12 - 36 - 20
                fm = self._reply_label.fontMetrics()
                br = fm.boundingRect(0, 0, avail_w, 1000, int(Qt.TextFlag.TextWordWrap), msg)
                base_h = max(self.MIN_PILL_H, br.height() + 26)
            else:
                base_h = self.MIN_PILL_H
            self._layout_geometry(min(self.MAX_PILL_H, base_h + extra_h))

        def _clear_notice(self) -> None:
            if not self._notice_text:
                return
            self._notice_text = ""
            self._notice_is_error = False
            self._refresh_status_bar()

        def _refresh_status_bar(self) -> None:
            for b in (self._perm_btn, self._approve_btn, self._reject_btn, self._pause_btn, self._stop_btn):
                b.hide()
            if self._pending_approval:
                dec = self._pending_approval.get("decision") or {}
                reason = str(dec.get("reason") or dec.get("action") or "高风险操作")[:28]
                self._status_text.setText(f"待确认：{reason}")
                self._status_text.setStyleSheet("color: #fde68a; background: transparent;")
                self._approve_btn.show()
                self._reject_btn.show()
                self._status_bar.show()
                self.show_on_top()
            elif self._notice_text:
                color = "#fecaca" if self._notice_is_error else "#cbd5e1"
                self._status_text.setText(self._notice_text[:80])
                self._status_text.setStyleSheet(f"color: {color}; background: transparent;")
                self._status_bar.show()
            elif self._session_active:
                dot = "⏸" if self._session_paused else "●"
                color = "#fbbf24" if self._session_paused else "#86efac"
                self._status_text.setText(f"{dot} {self._session_label}")
                self._status_text.setStyleSheet(f"color: {color}; background: transparent;")
                if self._missing_perm_key:
                    self._perm_btn.show()
                self._pause_btn.setText("恢复" if self._session_paused else "暂停")
                self._pause_btn.show()
                self._stop_btn.show()
                self._status_bar.show()
            elif self._missing_perm_key:
                self._status_text.setText(self._missing_perm_msg)
                self._status_text.setStyleSheet("color: #fde68a; background: transparent;")
                self._perm_btn.show()
                self._status_bar.show()
            else:
                self._status_bar.hide()
            self._recompute_height()

        def _on_bridge_voice_status(self, vdata: dict) -> None:
            running = bool(vdata.get("running"))
            state = str(vdata.get("state") or "idle")
            tip = (
                f"实时语音已开启（{state}），点击关闭"
                if running
                else "实时语音未开启，点击开启"
            )
            self._apply_voice_state(running, state, tip)

        def _on_overlay_event(self, cmd: dict) -> None:
            """响应 Skydive 显式输入框控制指令；文字消息交由独立气泡弹窗展示，不在输入框底下渲染文字。"""
            if not isinstance(cmd, dict):
                return
            kind = str(cmd.get("kind") or "").strip().lower()
            payload = cmd.get("payload") if isinstance(cmd.get("payload"), dict) else {}
            src = str(payload.get("source") or "").strip().lower()
            if kind == "dialog_show":
                if src == "desktop_pet":
                    return
                self._user_dismissed_session = False
                self.show_on_top()
            elif kind == "dialog_message":
                # 桌面操作文字走黑色 SkydiveBubbleWindow，桌宠文字走浅雾蓝 PetBubbleWindow；
                # 输入框胶囊下方绝不再叠加弹出文字条。
                return
            elif kind == "dialog_hide":
                if src == "desktop_pet":
                    return
                if self._session_active:
                    self._user_dismissed_session = True
                self.hide()
                self._report_exclude_region(clear=True)
            elif kind == "dialog_toggle":
                if self.isVisible():
                    if self._session_active:
                        self._user_dismissed_session = True
                    self.hide()
                    self._report_exclude_region(clear=True)
                else:
                    self._user_dismissed_session = False
                    self.show_on_top()

        def _on_bridge_session_status(self, sess: dict, active: bool) -> None:
            prev_active = self._session_active
            pending = sess.get("pending_approval") if isinstance(sess, dict) else None
            paused = bool(sess.get("paused")) if isinstance(sess, dict) else False
            mode = str(sess.get("mode") or "drive") if isinstance(sess, dict) else "drive"
            steps = int(sess.get("step_count") or 0) if isinstance(sess, dict) else 0
            label = "已暂停" if paused else f"{mode} · {steps}步"
            changed = (
                active != self._session_active
                or paused != self._session_paused
                or label != self._session_label
                or pending != self._pending_approval
            )
            if not changed:
                return
            self._session_active = active
            self._session_paused = paused
            self._session_label = label
            self._pending_approval = pending if isinstance(pending, dict) else None
            self._refresh_status_bar()
            # 仅随 Skydive 会话生命周期自动弹出/收起，不随桌宠启动弹出
            if not prev_active and active:
                self._user_dismissed_session = False
                self.show_on_top()
            elif prev_active and not active:
                self._user_dismissed_session = False
                if self.isVisible():
                    self.hide()
                    self._report_exclude_region(clear=True)

        def _on_bridge_permissions(self, key: str, msg: str) -> None:
            if (key, msg) == (self._missing_perm_key, self._missing_perm_msg):
                return
            self._missing_perm_key = key
            self._missing_perm_msg = msg
            self._refresh_status_bar()

        def _on_open_perm_settings(self) -> None:
            if not self._missing_perm_key:
                return
            if self._bridge is not None:
                self._bridge.post_json_async(
                    "setup/sensitive/open-settings",
                    {"permission": self._missing_perm_key},
                )

        def _on_approve_clicked(self) -> None:
            token = (self._pending_approval or {}).get("token")
            if not token or self._bridge is None:
                return
            self._bridge.post_skydive("session/approve", {"token": token, "continue_loop": True})

        def _on_reject_clicked(self) -> None:
            if self._bridge is None:
                return
            self._bridge.post_skydive("session/pause", {"reason": "dialog_approval_cancelled"})

        def _on_pause_clicked(self) -> None:
            if self._bridge is None:
                return
            if self._session_paused:
                self._bridge.post_skydive("session/resume", {})
            else:
                self._bridge.post_skydive("session/pause", {"reason": "dialog_pause"})

        def _on_stop_clicked(self) -> None:
            if self._bridge is None:
                return
            self._bridge.post_skydive("session/stop", {"reason": "dialog_stop"})

        def _focus_input(self) -> None:
            """激活无框置顶窗并将键盘焦点切入输入框（修复 macOS 后台进程点击输入框无法打字）。"""
            self._showing_reply = False
            self._reply_label.hide()
            if not self._input.isVisible():
                self._input.show()
            try:
                from frontend.pet_bridge import activate_macos_window

                activate_macos_window(self)
            except (ImportError, RuntimeError, AttributeError):
                pass
            self.raise_()
            self.activateWindow()
            self._input.setFocus(Qt.FocusReason.MouseFocusReason)

        def eventFilter(self, obj, event) -> bool:
            if obj is self._input and event.type() == QEvent.Type.MouseButtonPress:
                self._focus_input()
            elif obj is self._pill and event.type() == QEvent.Type.MouseButtonPress:
                if self._showing_reply:
                    self._focus_input()
            return super().eventFilter(obj, event)

        def _apply_ai_dialog_message(self, text: str, *, ttl_ms: int = 8000) -> None:
            """已废弃：AI 弹窗文字改为独立气泡窗（桌宠浅雾蓝 / Skydive 曜石黑）展示，不在输入框下方渲染文字。"""
            return

        def _apply_model_message(self, text: str, is_error: bool) -> None:
            msg = (text or "").strip()
            if not msg:
                return
            # 绝不隐藏 _input（防止报错或单次发送后输入框被吞掉无法再输入）；改为在状态条提示并自动淡出
            self._showing_reply = False
            self._reply_label.hide()
            if not self._input.isVisible():
                self._input.show()
            self._notice_text = msg
            self._notice_is_error = bool(is_error)
            self._refresh_status_bar()
            self._notice_timer.start(6000 if is_error else 4500)
            self.show_on_top()

        def _switch_to_input_mode(self) -> None:
            self._clear_notice()
            self._focus_input()
            self._recompute_height()

        def _submit_input(self) -> None:
            text = (self._input.text() or "").strip()
            if not text:
                return
            self._input.clear()
            self._notice_text = "发送中…"
            self._notice_is_error = False
            self._notice_timer.stop()
            self._refresh_status_bar()

            def _send():
                res = None
                used_start = False
                if self._session_active:
                    res = _http_post_json(
                        f"{self.backend_url}/stream/pet/skydive/v2/session/instruction",
                        {"text": text, "auto_execute": True, "continuous": True},
                        timeout=10.0,
                    )
                    if isinstance(res, dict) and res.get("_http_status") == 409:
                        res = None
                if res is None:
                    used_start = True
                    res = _http_post_json(
                        f"{self.backend_url}/stream/pet/skydive/v2/session/start",
                        {
                            "goal": text,
                            "mode": "drive",
                            "allowed_apps": [],
                            "auto_execute": True,
                            "auto_run_goal": True,
                        },
                        timeout=10.0,
                    )
                if res is None:
                    self._show_message_signal.emit("无法连接后端服务", True)
                    return
                if res.get("success") is False:
                    err_obj = res.get("error") if isinstance(res.get("error"), dict) else {}
                    err = str(
                        res.get("detail")
                        or res.get("message")
                        or err_obj.get("message")
                        or (res.get("data") or {}).get("reason")
                        or "请求失败"
                    ).strip()
                    self._show_message_signal.emit(err, True)
                    return
                if used_start:
                    self._session_active = True
                    self._show_message_signal.emit("已启动桌面操作 (Drive) · 执行中", False)
                else:
                    self._show_message_signal.emit("已送达桌面操作 · 执行中", False)

            threading.Thread(target=_send, daemon=True, name="pet-dialog-send").start()

        def _apply_voice_state(self, running: bool, state: str, tip: str) -> None:
            self._voice_running = running
            if not running:
                self._mic_btn.set_voice_state("off", tip or "实时语音未开启，点击开启")
            elif state and state != "idle":
                self._mic_btn.set_voice_state("active", tip or "正在聆听/识别，点击关闭")
            else:
                self._mic_btn.set_voice_state("ready", tip or "实时语音已就绪，点击关闭")

        def _toggle_voice(self) -> None:
            want = not self._voice_running

            def _run():
                res = _http_put_json(
                    f"{self.backend_url}/stream/pet/config",
                    {"realtime_voice": want},
                )
                if res is None:
                    self._show_message_signal.emit("切换语音失败，无法连接后端", True)
                elif res.get("success") is False:
                    msg = str(res.get("message") or (res.get("error") or {}).get("message") or "无法切换实时语音")
                    self._show_message_signal.emit(msg, True)
                else:
                    self._voice_state_signal.emit(
                        want,
                        "idle",
                        "实时语音已开启，可以直接说话" if want else "实时语音已关闭",
                    )

            threading.Thread(target=_run, daemon=True, name="pet-dialog-voice").start()

        def _poll_loop(self) -> None:
            """无桥接时的独立轮询：仅同步 Skydive 会话状态与实时语音状态，绝不轮询桌宠对话。"""
            while self._running:
                ss = _http_get_json(f"{self.backend_url}/stream/pet/skydive/v2/session/status")
                sdata = ss.get("data") if isinstance(ss, dict) and isinstance(ss.get("data"), dict) else None
                if sdata is not None:
                    sess = sdata.get("session") if isinstance(sdata.get("session"), dict) else {}
                    self._session_state_signal.emit(sess, bool(sdata.get("active")))

                vs = _http_get_json(f"{self.backend_url}/stream/pet/voice/status")
                vdata = vs.get("data") if isinstance(vs, dict) and isinstance(vs.get("data"), dict) else None
                if vdata is not None:
                    running = bool(vdata.get("running"))
                    state = str(vdata.get("state") or "idle")
                    tip = (
                        f"实时语音已开启（{state}），点击关闭"
                        if running
                        else "实时语音未开启，点击开启"
                    )
                    self._voice_state_signal.emit(running, state, tip)
                time.sleep(1.2)

        def _overlay_sse_loop(self) -> None:
            """订阅 Skydive 覆盖层事件流，处理弹窗显隐指令与字幕提示。"""
            url = f"{self.backend_url}/stream/pet/skydive/overlay/stream"
            while self._running:
                try:
                    headers = _auth_headers({"Accept": "text/event-stream"})
                    req = urllib.request.Request(url, headers=headers)
                    with _open_local_url(req, timeout=45) as resp:
                        for raw_line in resp:
                            if not self._running:
                                break
                            cmd = _parse_sse_data(raw_line)
                            if not cmd:
                                continue
                            kind = str(cmd.get("kind") or "").strip().lower()
                            if kind in ("dialog_show", "dialog_hide", "dialog_toggle"):
                                self._overlay_cmd_signal.emit(cmd)
                except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError):
                    time.sleep(1.5)

        def _report_exclude_region(self, *, clear: bool = False) -> None:
            if clear or not self.isVisible():
                regions: list[list[int]] = []
            else:
                g = self.geometry()
                regions = [[int(g.x()), int(g.y()), int(g.x() + g.width()), int(g.y() + g.height())]]
            if self._bridge is not None:
                self._bridge.report_exclude_region("skydive_dialog", regions)
                return

            def _send():
                _http_post_json(
                    f"{self.backend_url}/stream/pet/skydive/v2/exclude-regions",
                    {"source": "skydive_dialog", "regions": regions},
                )

            threading.Thread(target=_send, daemon=True, name="skydive-dialog-excl").start()

        def mousePressEvent(self, event) -> None:
            if event.button() == Qt.MouseButton.LeftButton:
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            super().mousePressEvent(event)

        def mouseDoubleClickEvent(self, event) -> None:
            if self._showing_reply:
                self._switch_to_input_mode()
            super().mouseDoubleClickEvent(event)

        def mouseMoveEvent(self, event) -> None:
            if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
                self.move(event.globalPosition().toPoint() - self._drag_offset)
            super().mouseMoveEvent(event)

        def mouseReleaseEvent(self, event) -> None:
            if self._drag_offset is not None:
                self._drag_offset = None
                self._report_exclude_region()
            super().mouseReleaseEvent(event)

        def closeEvent(self, event) -> None:
            self._running = False
            self._report_exclude_region(clear=True)
            super().closeEvent(event)

    PetDialogWindow = SkydiveDialogWindow  # 向后兼容别名

else:

    class SkydiveDialogWindow:  # type: ignore[no-redef]
        """无 PyQt6 环境的占位实现。"""

        def __init__(self, backend_url: str = "http://127.0.0.1:8080", parent=None, bridge=None):
            self.backend_url = backend_url.rstrip("/")

        def show_on_top(self) -> None:
            pass

        def hide(self) -> None:
            pass

        def close(self) -> None:
            pass

    PetDialogWindow = SkydiveDialogWindow  # 向后兼容别名


def create_skydive_dialog_window(
    backend_url: str = "http://127.0.0.1:8080",
    bridge=None,
    *,
    show_immediately: bool = False,
) -> Optional[SkydiveDialogWindow]:
    """创建专供 Skydive 使用的毛玻璃胶囊指令弹窗（默认隐藏，仅在 Skydive 活跃或显式呼出时显示）。"""
    if not _QT_AVAILABLE:
        return None
    dlg = SkydiveDialogWindow(backend_url=backend_url, bridge=bridge)
    if show_immediately:
        dlg.show_on_top()
    return dlg


create_pet_dialog_window = create_skydive_dialog_window  # 向后兼容别名
