"""后台虚拟屏悬浮预览小窗（PyQt6 可选）。

支持拖动、缩放、最小化为状态胶囊，定时从 `VirtualDisplayManager` 拉取 JPEG 预览帧显示。
在无法显示悬浮窗或无 PyQt6 环境下自动退回纯数据状态接口，不影响后台运行时。
"""
from __future__ import annotations

from typing import Any, Optional

try:
    from PyQt6.QtCore import QPoint, QTimer, Qt
    from PyQt6.QtGui import QPixmap
    from PyQt6.QtWidgets import (
        QHBoxLayout,
        QLabel,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )

    _QT_AVAILABLE = True
except ImportError:
    _QT_AVAILABLE = False
    QWidget = object  # type: ignore[assignment,misc]


if _QT_AVAILABLE:

    class VirtualDisplayPreviewWindow(QWidget):
        """可拖动、可最小化、实时显示后台虚拟屏画面的悬浮预览窗。"""

        def __init__(self, manager: Any, *, refresh_ms: int = 200, parent=None):
            flags = (
                Qt.WindowType.Window
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            super().__init__(parent, flags)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self._manager = manager
            self._minimized = False
            self._drag_origin: Optional[QPoint] = None
            self._expanded_size = (360, 232)

            self.setStyleSheet(
                "QWidget { background: #0f172a; color: #e2e8f0; border: 1px solid #38bdf8; border-radius: 12px; }"
                "QPushButton { background: transparent; border: none; padding: 2px 6px; font-size: 12px; }"
                "QPushButton:hover { background: rgba(56, 189, 248, 55); border-radius: 6px; }"
            )

            root = QVBoxLayout(self)
            root.setContentsMargins(6, 4, 6, 6)
            root.setSpacing(4)

            header = QHBoxLayout()
            self._title = QLabel("后台虚拟屏")
            self._title.setStyleSheet("border: none; font-size: 12px;")
            header.addWidget(self._title)
            header.addStretch(1)

            self._btn_min = QPushButton("—")
            self._btn_min.clicked.connect(self.toggle_minimize)
            header.addWidget(self._btn_min)

            btn_close = QPushButton("×")
            btn_close.clicked.connect(self.hide)
            header.addWidget(btn_close)
            root.addLayout(header)

            self._image_label = QLabel("等待画面…")
            self._image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._image_label.setStyleSheet("border: none; background: #020617; border-radius: 8px;")
            root.addWidget(self._image_label, 1)

            self.resize(*self._expanded_size)
            self._timer = QTimer(self)
            self._timer.setInterval(max(80, int(refresh_ms)))
            self._timer.timeout.connect(self.refresh_frame)

        def showEvent(self, event) -> None:
            super().showEvent(event)
            if not self._timer.isActive():
                self._timer.start()

        def hideEvent(self, event) -> None:
            self._timer.stop()
            super().hideEvent(event)

        def toggle_minimize(self) -> None:
            self._minimized = not self._minimized
            self._image_label.setVisible(not self._minimized)
            if self._minimized:
                self._expanded_size = (self.width(), self.height())
                self._btn_min.setText("□")
                self.resize(168, 36)
            else:
                self._btn_min.setText("—")
                self.resize(*self._expanded_size)

        def refresh_frame(self) -> None:
            if self._manager is None:
                return
            st = self._manager.status()
            if st.last_error:
                self._title.setText(f"虚拟屏 · {st.last_error[:14]}")
            elif st.app_name:
                self._title.setText(f"虚拟屏 · {st.app_name[:14]}")
            else:
                self._title.setText("后台虚拟屏")
            if self._minimized:
                return
            jpeg = self._manager.get_preview_jpeg(max_width=max(240, self.width() - 16), quality=70)
            if not jpeg:
                return
            pm = QPixmap()
            if pm.loadFromData(jpeg, "JPEG"):
                self._image_label.setPixmap(
                    pm.scaled(
                        self._image_label.size(),
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )

        def mousePressEvent(self, event) -> None:
            if event.button() == Qt.MouseButton.LeftButton:
                self._drag_origin = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                event.accept()

        def mouseMoveEvent(self, event) -> None:
            if self._drag_origin is not None and (event.buttons() & Qt.MouseButton.LeftButton):
                self.move(event.globalPosition().toPoint() - self._drag_origin)
                event.accept()

        def mouseReleaseEvent(self, event) -> None:
            self._drag_origin = None
            super().mouseReleaseEvent(event)

else:

    class VirtualDisplayPreviewWindow:  # type: ignore[no-redef]
        """无 PyQt6 环境的占位实现。"""

        def __init__(self, manager: Any = None, **kwargs: Any):
            self._manager = manager

        def show(self) -> None:
            pass

        def hide(self) -> None:
            pass

        def toggle_minimize(self) -> None:
            pass

        def refresh_frame(self) -> None:
            pass
