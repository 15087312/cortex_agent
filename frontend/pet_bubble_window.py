"""独立文字气泡弹窗（桌宠浅雾蓝弹窗 + Skydive 曜石黑弹窗，彻底分离）。

- `PetBubbleWindow`（默认 `theme="pet"`，桌宠专用）：
  浅雾蓝珍珠白圆角胶囊 + 克制钴蓝细描边 + 深石墨蓝文字 + 左上角浅雾蓝圆形 `×`。
  响应 `pet_popup` SSE（`pet_send_popup(target="bubble")`）与 `source == "desktop_pet"` 的 `dialog_message`/`dialog_hide`。
- `SkydiveBubbleWindow`（`theme="skydive"`，桌面操作专用）：
  曜石黑圆角胶囊 + 白色细描边 + 亮白文字 + 左上角深炭灰圆形 `×`。
  响应 `source != "desktop_pet"` 的 `dialog_message`/`dialog_hide`，与 `SkydiveDialogWindow` 输入框完全独立，
  不再把文字塞到 `Control computer` 输入框下方。
- 两者均使用透明外边距 + 自绘多层柔化阴影（无 `QGraphicsDropShadowEffect` 裁切杂线）、
  `apply_window_always_on_top(..., non_activating=True, order_front=True)` 不抢焦点、
  支持鼠标拖动，并分别上报 `pet_bubble` / `skydive_bubble` 视觉排除区域。
"""
from __future__ import annotations

import math
from typing import Any, Optional

from frontend.pet_bridge import apply_window_always_on_top


def resolve_bubble_position(
    win_w: int,
    win_h: int,
    avail_x: int,
    avail_y: int,
    avail_w: int,
    avail_h: int,
    x: Optional[float] = None,
    y: Optional[float] = None,
    coord_space: str = "screen",
    fallback_x: Optional[int] = None,
    fallback_y: Optional[int] = None,
    bottom_margin: int = 108,
) -> tuple[int, int]:
    """纯数学计算气泡左上角坐标：支持像素坐标或归一化比例，并夹紧到屏幕可用区。"""
    w = max(1, int(win_w))
    h = max(1, int(win_h))
    ax, ay = int(avail_x), int(avail_y)
    aw, ah = max(w, int(avail_w)), max(h, int(avail_h))

    valid_xy = False
    fx = fy = 0.0
    if x is not None and y is not None:
        try:
            fx, fy = float(x), float(y)
            valid_xy = math.isfinite(fx) and math.isfinite(fy)
        except (TypeError, ValueError):
            valid_xy = False
    if valid_xy:
        if coord_space == "ratio":
            nx = ax + int(round(fx * aw)) - w // 2
            ny = ay + int(round(fy * ah)) - h // 2
        else:
            nx = int(round(fx))
            ny = int(round(fy))
    elif fallback_x is not None and fallback_y is not None:
        nx, ny = int(fallback_x), int(fallback_y)
    else:
        nx = ax + (aw - w) // 2
        ny = ay + ah - h - max(0, int(bottom_margin))

    max_x = ax + max(0, aw - w)
    max_y = ay + max(0, ah - h)
    nx = max(ax, min(nx, max_x))
    ny = max(ay, min(ny, max_y))
    return nx, ny


def extract_bubble_coords(meta: Optional[dict[str, Any]]) -> tuple[Optional[float], Optional[float], str]:
    """从回复/字幕元数据中提取可选的 `(x, y, coord_space)`。"""
    if not isinstance(meta, dict):
        return None, None, "screen"
    raw_x = meta.get("x")
    raw_y = meta.get("y")
    coord_space = str(meta.get("coord_space") or "screen").strip().lower()
    if coord_space not in ("screen", "ratio"):
        coord_space = "screen"
    if raw_x is None or raw_y is None:
        return None, None, coord_space
    try:
        return float(raw_x), float(raw_y), coord_space
    except (TypeError, ValueError, KeyError, AttributeError):
        return None, None, coord_space


def normalize_bubble_theme(theme: str) -> str:
    return "skydive" if str(theme or "").strip().lower() in ("skydive", "dark", "black") else "pet"


try:
    from PyQt6.QtCore import QPoint, QPointF, QRectF, QTimer, Qt
    from PyQt6.QtGui import QBrush, QColor, QFont, QLinearGradient, QPainter, QPen
    from PyQt6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QWidget

    _QT_AVAILABLE = isinstance(QWidget, type)
    if not _QT_AVAILABLE:
        QWidget = object  # type: ignore[assignment,misc]
except ImportError:
    _QT_AVAILABLE = False
    QWidget = object  # type: ignore[assignment,misc]


if _QT_AVAILABLE:

    class _BubbleCloseButton(QPushButton):
        """左上角小圆形半透明关闭按钮 `×`（随主题配色）。"""

        def __init__(self, parent=None, *, theme: str = "pet"):
            super().__init__(parent)
            self._theme = normalize_bubble_theme(theme)
            self.setFixedSize(26, 26)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip("关闭桌面操作提示" if self._theme == "skydive" else "关闭桌宠弹窗")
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
            if self._theme == "skydive":
                bg = QColor(74, 77, 86, 236) if self._hovered else QColor(48, 50, 58, 228)
                border = QColor(255, 255, 255, 92 if self._hovered else 54)
                fg = QColor(240, 242, 246, 248 if self._hovered else 224)
            else:
                bg = QColor(206, 222, 250, 246) if self._hovered else QColor(226, 236, 252, 242)
                border = QColor(65, 118, 230, 145 if self._hovered else 92)
                fg = QColor(26, 44, 74, 248 if self._hovered else 220)
            p.setBrush(QBrush(bg))
            p.setPen(QPen(border, 1.0))
            p.drawEllipse(rect)

            cx, cy = self.width() / 2.0, self.height() / 2.0
            r = 4.6
            pen = QPen(fg, 1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawLine(QPointF(cx - r, cy - r), QPointF(cx + r, cy + r))
            p.drawLine(QPointF(cx + r, cy - r), QPointF(cx - r, cy + r))
            p.end()

    class _BubblePillWidget(QWidget):
        """圆角胶囊主体：桌宠为浅雾蓝珍珠白，桌面操作（Skydive）为深曜石黑。"""

        def __init__(self, parent=None, *, theme: str = "pet"):
            super().__init__(parent)
            self._theme = normalize_bubble_theme(theme)

        def paintEvent(self, event) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(0.75, 0.75, self.width() - 1.5, self.height() - 1.5)
            radius = min(28.0, rect.height() / 2.0)

            grad = QLinearGradient(0.0, 0.0, 0.0, self.height())
            if self._theme == "skydive":
                grad.setColorAt(0.0, QColor(32, 32, 36, 244))
                grad.setColorAt(1.0, QColor(18, 18, 20, 248))
                border = QColor(255, 255, 255, 38)
                bw = 1.0
            else:
                # 浅雾蓝珍珠白：与黑色桌面操作弹窗一眼区分，同时呼应全局钴蓝主题色
                grad.setColorAt(0.0, QColor(244, 248, 255, 246))
                grad.setColorAt(1.0, QColor(225, 236, 255, 246))
                border = QColor(65, 118, 230, 96)
                bw = 1.15
            p.setBrush(QBrush(grad))
            p.setPen(QPen(border, bw))
            p.drawRoundedRect(rect, radius, radius)
            p.end()

    class PetBubbleWindow(QWidget):
        """独立文字气泡弹窗：默认 `theme='pet'`（浅雾蓝桌宠弹窗），`theme='skydive'` 为黑色桌面操作弹窗。"""

        PAD_LEFT = 20
        PAD_TOP = 16
        PAD_RIGHT = 20
        PAD_BOTTOM = 20
        MIN_PILL_W = 124
        MAX_PILL_W = 540
        MIN_PILL_H = 54
        MAX_PILL_H = 260

        def __init__(
            self,
            backend_url: str = "http://127.0.0.1:8080",
            parent=None,
            bridge=None,
            *,
            theme: str = "pet",
            exclude_source: Optional[str] = None,
            bottom_margin: Optional[int] = None,
        ):
            flags = (
                Qt.WindowType.Tool
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            super().__init__(parent, flags)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

            self._theme = normalize_bubble_theme(theme)
            self._exclude_source = exclude_source or (
                "skydive_bubble" if self._theme == "skydive" else "pet_bubble"
            )
            self._bottom_margin = (
                int(bottom_margin)
                if bottom_margin is not None
                else (152 if self._theme == "skydive" else 104)
            )

            self.backend_url = backend_url.rstrip("/")
            self._bridge = bridge
            self._drag_offset: Optional[QPoint] = None
            self._has_placed = False
            self._current_text = ""

            self._pill = _BubblePillWidget(self, theme=self._theme)
            row = QHBoxLayout(self._pill)
            row.setContentsMargins(24, 13, 24, 13)
            row.setSpacing(0)

            self._label = QLabel("", self._pill)
            self._label.setWordWrap(True)
            self._label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            _bubble_font = QFont()
            if hasattr(_bubble_font, "setFamilies"):
                _bubble_font.setFamilies(["PingFang SC", "Microsoft YaHei UI", "Microsoft YaHei", "SF Pro Text", "Segoe UI", "Helvetica Neue", "Arial"])
                _bubble_font.setPointSize(18)
                _bubble_font.setWeight(QFont.Weight.DemiBold)
            else:
                _bubble_font = QFont("PingFang SC", 18, QFont.Weight.DemiBold)
            self._label.setFont(_bubble_font)
            text_color = "#f5f7fa" if self._theme == "skydive" else "#162235"
            self._label.setStyleSheet(f"color: {text_color}; background: transparent; border: none;")
            row.addWidget(self._label, 1)

            self._close_btn = _BubbleCloseButton(self, theme=self._theme)
            self._close_btn.clicked.connect(self._on_close_clicked)
            self._close_btn.raise_()

            self._auto_hide_timer = QTimer(self)
            self._auto_hide_timer.setSingleShot(True)
            self._auto_hide_timer.timeout.connect(self._on_close_clicked)

            if self._bridge is not None:
                if self._theme == "pet":
                    self._bridge.bubble_received.connect(self._on_bridge_bubble)
                    if hasattr(self._bridge, "bubble_hidden"):
                        self._bridge.bubble_hidden.connect(self._on_close_clicked)
                if hasattr(self._bridge, "overlay_event"):
                    self._bridge.overlay_event.connect(self._on_overlay_event)

        def paintEvent(self, event) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setPen(Qt.PenStyle.NoPen)
            pr = self._pill.geometry()
            if pr.width() > 0 and pr.height() > 0:
                base_r = min(28.0, pr.height() / 2.0)
                shadow_layers = (
                    ((9, 5, 16), (6, 4, 24), (3, 2, 32))
                    if self._theme == "skydive"
                    else ((9, 5, 12), (6, 3, 18), (3, 2, 24))
                )
                for spread, dy, alpha in shadow_layers:
                    r = QRectF(
                        pr.x() - spread,
                        pr.y() - spread * 0.4 + dy,
                        pr.width() + spread * 2.0,
                        pr.height() + spread * 1.4,
                    )
                    p.setBrush(QBrush(QColor(15, 23, 42, alpha) if self._theme == "pet" else QColor(0, 0, 0, alpha)))
                    p.drawRoundedRect(r, base_r + spread * 0.65, base_r + spread * 0.65)
            p.end()

        def _matches_overlay_source(self, payload: dict) -> bool:
            src = str((payload or {}).get("source") or "").strip().lower()
            if self._theme == "pet":
                return src == "desktop_pet"
            return src != "desktop_pet"

        def _on_overlay_event(self, cmd: dict) -> None:
            if not isinstance(cmd, dict):
                return
            kind = str(cmd.get("kind") or "").strip().lower()
            payload = cmd.get("payload") if isinstance(cmd.get("payload"), dict) else {}
            if kind == "dialog_hide":
                if self._matches_overlay_source(payload):
                    self._on_close_clicked()
                return
            if kind != "dialog_message":
                return
            if not self._matches_overlay_source(payload):
                return
            txt = str(payload.get("display_text") or payload.get("text") or "").strip()
            if not txt:
                return
            x, y, coord_space = extract_bubble_coords(payload)
            raw_ttl = cmd.get("ttl_ms", payload.get("duration_ms", payload.get("ttl_ms", 8000)))
            try:
                dur = 0 if bool(payload.get("sticky")) else max(0, int(raw_ttl))
            except (TypeError, ValueError):
                dur = 8000
            self.show_bubble(txt, x=x, y=y, coord_space=coord_space, duration_ms=dur)

        def _on_bridge_bubble(self, text: str, meta: object) -> None:
            info = meta if isinstance(meta, dict) else {}
            x, y, coord_space = extract_bubble_coords(info)
            try:
                dur = int(info.get("duration_ms", 0) or 0)
            except (TypeError, ValueError):
                dur = 0
            self.show_bubble(text, x=x, y=y, coord_space=coord_space, duration_ms=dur)

        def show_bubble(
            self,
            text: str,
            *,
            x: Optional[float] = None,
            y: Optional[float] = None,
            coord_space: str = "screen",
            duration_ms: int = 0,
        ) -> None:
            msg = (text or "").strip()
            if not msg:
                return
            self._current_text = msg
            self._label.setText(msg)

            fm = self._label.fontMetrics()
            horiz_pad = 48
            vert_pad = 26
            single_w = fm.horizontalAdvance(msg) + horiz_pad + 8
            if single_w <= self.MAX_PILL_W:
                pill_w = max(self.MIN_PILL_W, single_w)
                pill_h = max(self.MIN_PILL_H, fm.height() + vert_pad)
            else:
                pill_w = self.MAX_PILL_W
                br = fm.boundingRect(0, 0, pill_w - horiz_pad, 2000, int(Qt.TextFlag.TextWordWrap), msg)
                pill_h = max(self.MIN_PILL_H, min(self.MAX_PILL_H, br.height() + vert_pad))

            win_w = pill_w + self.PAD_LEFT + self.PAD_RIGHT
            win_h = pill_h + self.PAD_TOP + self.PAD_BOTTOM

            screen = self.screen() or QApplication.primaryScreen()
            if screen is not None:
                avail = screen.availableGeometry()
                ax, ay, aw, ah = avail.x(), avail.y(), avail.width(), avail.height()
            else:
                ax, ay, aw, ah = 0, 0, 1920, 1080

            fb_x = self.x() if self._has_placed else None
            fb_y = self.y() if self._has_placed else None
            nx, ny = resolve_bubble_position(
                win_w, win_h, ax, ay, aw, ah,
                x=x, y=y, coord_space=coord_space,
                fallback_x=fb_x, fallback_y=fb_y,
                bottom_margin=self._bottom_margin,
            )

            self.setGeometry(nx, ny, win_w, win_h)
            self._pill.setGeometry(self.PAD_LEFT, self.PAD_TOP, pill_w, pill_h)
            self._close_btn.move(self.PAD_LEFT - 10, self.PAD_TOP - 8)
            self._close_btn.raise_()
            self._has_placed = True

            if not self.isVisible():
                self.show()
            level = 28 if self._theme == "pet" else 27
            ordered = apply_window_always_on_top(
                self,
                level=level,
                has_shadow=False,
                non_activating=True,
                order_front=True,
            )
            if not ordered:
                self.raise_()
            self._report_exclude_region()
            if duration_ms and int(duration_ms) > 0:
                self._auto_hide_timer.start(int(duration_ms))
            else:
                self._auto_hide_timer.stop()

        def showEvent(self, event) -> None:
            super().showEvent(event)
            level = 28 if self._theme == "pet" else 27
            apply_window_always_on_top(
                self,
                level=level,
                has_shadow=False,
                non_activating=True,
                order_front=True,
            )

        def _on_close_clicked(self) -> None:
            self._auto_hide_timer.stop()
            self.hide()
            self._report_exclude_region(clear=True)

        def _report_exclude_region(self, *, clear: bool = False) -> None:
            if self._bridge is None:
                return
            if clear or not self.isVisible():
                self._bridge.report_exclude_region(self._exclude_source, [])
            else:
                g = self.geometry()
                box = [int(g.x()), int(g.y()), int(g.x() + g.width()), int(g.y() + g.height())]
                self._bridge.report_exclude_region(self._exclude_source, [box])

        def mousePressEvent(self, event) -> None:
            if event.button() == Qt.MouseButton.LeftButton:
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            super().mousePressEvent(event)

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
            self._report_exclude_region(clear=True)
            super().closeEvent(event)

    class SkydiveBubbleWindow(PetBubbleWindow):
        """桌面操作（Skydive）专用曜石黑独立文字弹窗，与输入框分离。"""

        def __init__(self, backend_url: str = "http://127.0.0.1:8080", parent=None, bridge=None):
            super().__init__(
                backend_url=backend_url,
                parent=parent,
                bridge=bridge,
                theme="skydive",
                exclude_source="skydive_bubble",
                bottom_margin=152,
            )

else:

    class PetBubbleWindow:  # type: ignore[no-redef]
        """无 PyQt6 环境的占位实现。"""

        def __init__(
            self,
            backend_url: str = "http://127.0.0.1:8080",
            parent=None,
            bridge=None,
            *,
            theme: str = "pet",
            exclude_source: Optional[str] = None,
            bottom_margin: Optional[int] = None,
        ):
            self.backend_url = backend_url.rstrip("/")
            self._theme = normalize_bubble_theme(theme)

        def show_bubble(self, text: str, *, x=None, y=None, coord_space: str = "screen", duration_ms: int = 0) -> None:
            pass

        def hide(self) -> None:
            pass

        def close(self) -> None:
            pass

    class SkydiveBubbleWindow(PetBubbleWindow):  # type: ignore[no-redef]
        """无 PyQt6 环境的占位实现。"""

        def __init__(self, backend_url: str = "http://127.0.0.1:8080", parent=None, bridge=None):
            super().__init__(backend_url=backend_url, parent=parent, bridge=bridge, theme="skydive")


def create_pet_bubble_window(
    backend_url: str = "http://127.0.0.1:8080",
    bridge=None,
) -> Optional[PetBubbleWindow]:
    if not _QT_AVAILABLE:
        return None
    return PetBubbleWindow(backend_url=backend_url, bridge=bridge, theme="pet")


def create_skydive_bubble_window(
    backend_url: str = "http://127.0.0.1:8080",
    bridge=None,
) -> Optional[SkydiveBubbleWindow]:
    if not _QT_AVAILABLE:
        return None
    return SkydiveBubbleWindow(backend_url=backend_url, bridge=bridge)
