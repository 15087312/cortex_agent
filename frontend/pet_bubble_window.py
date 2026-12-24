"""独立纯黑胶囊回复气泡窗口（PetBubbleWindow）

与 Live2D 桌宠、毛玻璃输入胶囊（PetDialogWindow）完全分离：
- 外观：纯黑圆角胶囊 + 清晰白色大字号文本 + 左上角半透明圆形关闭按钮 `×`；
- 位置：支持模型通过 `(x, y)`（像素坐标或 0..1 归一化比例）指定屏幕上的任意显示位置，
  未指定时默认显示在屏幕下方居中附近，并自动限制在可用屏幕工作区内；
- 置顶：macOS 下使用 `Qt.WindowType.Window` + `apply_macos_always_on_top(level=28)`，
  点击其他应用不会消失，也不使用 `QGraphicsDropShadowEffect`（避免 Retina 边缘杂线）；
- 支持鼠标拖动微调位置，并自动向 Skydive 上报 `pet_bubble` 视觉排除区域。
"""
from __future__ import annotations

import math
from typing import Any, Optional

from frontend.pet_bridge import apply_macos_always_on_top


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
        ny = ay + ah - h - 110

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


try:
    from PyQt6.QtCore import QPoint, QPointF, QRectF, Qt
    from PyQt6.QtGui import QBrush, QColor, QFont, QPainter, QPen
    from PyQt6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QWidget

    _QT_AVAILABLE = True
except ImportError:
    _QT_AVAILABLE = False
    QWidget = object  # type: ignore[assignment,misc]


if _QT_AVAILABLE:

    class _BubbleCloseButton(QPushButton):
        """左上角小圆形半透明关闭按钮 `×`。"""

        def __init__(self, parent=None):
            super().__init__(parent)
            self.setFixedSize(26, 26)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip("关闭回复气泡")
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
            bg = QColor(72, 75, 82, 235) if self._hovered else QColor(48, 50, 56, 224)
            border = QColor(255, 255, 255, 88 if self._hovered else 54)
            p.setBrush(QBrush(bg))
            p.setPen(QPen(border, 1.0))
            p.drawEllipse(rect)

            cx, cy = self.width() / 2.0, self.height() / 2.0
            r = 4.6
            pen = QPen(QColor(240, 242, 246, 245 if self._hovered else 220), 1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawLine(QPointF(cx - r, cy - r), QPointF(cx + r, cy + r))
            p.drawLine(QPointF(cx + r, cy - r), QPointF(cx - r, cy + r))
            p.end()

    class _BlackPillWidget(QWidget):
        """纯黑圆角胶囊主体。"""

        def paintEvent(self, event) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
            radius = min(30.0, rect.height() / 2.0)
            p.setBrush(QBrush(QColor(0, 0, 0, 250)))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(rect, radius, radius)
            p.end()

    class PetBubbleWindow(QWidget):
        """独立的纯黑回复气泡窗口，支持模型指定任意屏幕坐标。"""

        PAD_LEFT = 12
        PAD_TOP = 10
        PAD_RIGHT = 10
        PAD_BOTTOM = 10
        MIN_PILL_W = 120
        MAX_PILL_W = 540
        MIN_PILL_H = 54
        MAX_PILL_H = 260

        def __init__(self, backend_url: str = "http://127.0.0.1:8080", parent=None, bridge=None):
            flags = (
                Qt.WindowType.Window
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            super().__init__(parent, flags)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

            self.backend_url = backend_url.rstrip("/")
            self._bridge = bridge
            self._drag_offset: Optional[QPoint] = None
            self._has_placed = False
            self._current_text = ""

            self._pill = _BlackPillWidget(self)
            row = QHBoxLayout(self._pill)
            row.setContentsMargins(24, 12, 24, 12)
            row.setSpacing(0)

            self._label = QLabel("", self._pill)
            self._label.setWordWrap(True)
            self._label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self._label.setFont(QFont("PingFang SC, SF Pro Text, Helvetica Neue, Arial", 19, QFont.Weight.DemiBold))
            self._label.setStyleSheet("color: #ffffff; background: transparent; border: none;")
            row.addWidget(self._label, 1)

            self._close_btn = _BubbleCloseButton(self)
            self._close_btn.clicked.connect(self._on_close_clicked)
            self._close_btn.raise_()

            if self._bridge is not None:
                self._bridge.bubble_received.connect(self._on_bridge_bubble)

        def _on_bridge_bubble(self, text: str, meta: object) -> None:
            x, y, coord_space = extract_bubble_coords(meta if isinstance(meta, dict) else None)
            self.show_bubble(text, x=x, y=y, coord_space=coord_space)

        def show_bubble(
            self,
            text: str,
            *,
            x: Optional[float] = None,
            y: Optional[float] = None,
            coord_space: str = "screen",
        ) -> None:
            msg = (text or "").strip()
            if not msg:
                return
            self._current_text = msg
            self._label.setText(msg)

            fm = self._label.fontMetrics()
            horiz_pad = 48
            vert_pad = 24
            single_w = fm.horizontalAdvance(msg) + horiz_pad + 6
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
            )

            self.setGeometry(nx, ny, win_w, win_h)
            self._pill.setGeometry(self.PAD_LEFT, self.PAD_TOP, pill_w, pill_h)
            self._close_btn.move(self.PAD_LEFT - 10, self.PAD_TOP - 8)
            self._close_btn.raise_()
            self._has_placed = True

            if not self.isVisible():
                self.show()
            self.raise_()
            apply_macos_always_on_top(self, level=28, has_shadow=False)
            self._report_exclude_region()

        def showEvent(self, event) -> None:
            super().showEvent(event)
            apply_macos_always_on_top(self, level=28, has_shadow=False)

        def _on_close_clicked(self) -> None:
            self.hide()
            self._report_exclude_region(clear=True)

        def _report_exclude_region(self, *, clear: bool = False) -> None:
            if self._bridge is None:
                return
            if clear or not self.isVisible():
                self._bridge.report_exclude_region("pet_bubble", [])
            else:
                g = self.geometry()
                box = [int(g.x()), int(g.y()), int(g.x() + g.width()), int(g.y() + g.height())]
                self._bridge.report_exclude_region("pet_bubble", [box])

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

else:

    class PetBubbleWindow:  # type: ignore[no-redef]
        """无 PyQt6 环境的占位实现。"""

        def __init__(self, backend_url: str = "http://127.0.0.1:8080", parent=None, bridge=None):
            self.backend_url = backend_url.rstrip("/")

        def show_bubble(self, text: str, *, x=None, y=None, coord_space: str = "screen") -> None:
            pass

        def hide(self) -> None:
            pass

        def close(self) -> None:
            pass


def create_pet_bubble_window(
    backend_url: str = "http://127.0.0.1:8080",
    bridge=None,
) -> Optional[PetBubbleWindow]:
    if not _QT_AVAILABLE:
        return None
    return PetBubbleWindow(backend_url=backend_url, bridge=bridge)
