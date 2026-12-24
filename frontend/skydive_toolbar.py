"""Skydive 浮动标注工具条与五项操控权限持久化配置（PyQt6 可选）。

复用现有 PyQt6 进程，配合 `SkydiveOverlayWindow` 实现双向画屏标注：
- 自由画笔 / 荧光高亮笔 / 局部橡皮 / 颜色选择 / 撤销 / 一键清批注；
- 指针手感切换：`smooth_first`（丝滑优先） / `speed_first`（速度优先）；
- 五项操控权限开关持久化（`SkydivePermissionPrefs`），停止会话后保留，下次启动生效；
- 触发「发给 AI」时通过 `overlay.export_annotations_png()` 导出透明标注层。
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional

DEFAULT_PREFS_PATH = Path("data/skydive_prefs.json")
COLOR_SWATCHES = ("#22d3ee", "#f43f5e", "#facc15", "#4ade80", "#a78bfa")


@dataclass
class SkydivePermissionPrefs:
    """统一管理五项操控/观察权限开关（跨会话持久化）。"""

    allow_screen_read: bool = True
    allow_voice_live: bool = True
    allow_annotations: bool = True
    allow_watch_alert: bool = False
    allow_self_window: bool = False
    pointer_mode: str = "smooth_first"  # "smooth_first" | "speed_first"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SkydivePermissionPrefs":
        if not isinstance(data, dict):
            return cls()
        mode = str(data.get("pointer_mode") or "smooth_first").strip().lower()
        if mode not in ("smooth_first", "speed_first"):
            mode = "smooth_first"
        return cls(
            allow_screen_read=bool(data.get("allow_screen_read", True)),
            allow_voice_live=bool(data.get("allow_voice_live", True)),
            allow_annotations=bool(data.get("allow_annotations", True)),
            allow_watch_alert=bool(data.get("allow_watch_alert", False)),
            allow_self_window=bool(data.get("allow_self_window", False)),
            pointer_mode=mode,
        )

    def save(self, path: Optional[Path] = None) -> Path:
        target = Path(path or DEFAULT_PREFS_PATH)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(self.to_dict(), ensure_ascii=False, indent=2)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(data)
            os.replace(tmp_name, target)
        except (OSError, UnicodeError, ValueError, TypeError):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "SkydivePermissionPrefs":
        target = Path(path or DEFAULT_PREFS_PATH)
        if not target.is_file():
            return cls()
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return cls()
        return cls.from_dict(raw)


try:
    from PyQt6.QtCore import QPoint, Qt, pyqtSignal
    from PyQt6.QtWidgets import (
        QHBoxLayout,
        QPushButton,
        QWidget,
    )

    _QT_AVAILABLE = True
except ImportError:
    _QT_AVAILABLE = False
    QWidget = object  # type: ignore[assignment,misc]


if _QT_AVAILABLE:

    class SkydiveDrawToolbar(QWidget):
        """可拖动、不抢焦点的顶部居中浮动标注工具条。"""

        send_annotated_requested = pyqtSignal(bytes)

        def __init__(
            self,
            overlay: Any,
            *,
            prefs: Optional[SkydivePermissionPrefs] = None,
            prefs_path: Optional[Path] = None,
            on_prefs_changed: Optional[Callable[[SkydivePermissionPrefs], None]] = None,
            parent=None,
        ):
            flags = (
                Qt.WindowType.Window
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            super().__init__(parent, flags)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

            self._overlay = overlay
            self._prefs_path = prefs_path
            self._prefs = prefs or SkydivePermissionPrefs.load(prefs_path)
            self._on_prefs_changed = on_prefs_changed
            self._drag_origin: Optional[QPoint] = None
            self._draw_active = False

            self.setStyleSheet(
                "QWidget#bar { background: rgba(15, 23, 42, 228); border: 1px solid rgba(125, 211, 252, 160); "
                "border-radius: 18px; }"
                "QPushButton { color: #e2e8f0; background: transparent; border: none; border-radius: 10px; "
                "padding: 5px 10px; font-size: 12px; }"
                "QPushButton:hover { background: rgba(56, 189, 248, 55); }"
                "QPushButton:checked { background: rgba(56, 189, 248, 120); color: #ffffff; }"
            )

            outer = QHBoxLayout(self)
            outer.setContentsMargins(0, 0, 0, 0)
            bar = QWidget(self)
            bar.setObjectName("bar")
            layout = QHBoxLayout(bar)
            layout.setContentsMargins(10, 6, 10, 6)
            layout.setSpacing(4)
            outer.addWidget(bar)

            self._btn_toggle = self._mk_btn("标注", checkable=True, tip="切换画屏标注 / 鼠标穿透")
            self._btn_toggle.toggled.connect(self._toggle_draw_mode)
            layout.addWidget(self._btn_toggle)

            self._btn_pen = self._mk_btn("画笔", checkable=True, checked=True)
            self._btn_hl = self._mk_btn("荧光", checkable=True)
            self._btn_eraser = self._mk_btn("橡皮", checkable=True)
            self._btn_pen.clicked.connect(lambda: self._select_tool("pen"))
            self._btn_hl.clicked.connect(lambda: self._select_tool("highlighter"))
            self._btn_eraser.clicked.connect(lambda: self._select_tool("eraser"))
            layout.addWidget(self._btn_pen)
            layout.addWidget(self._btn_hl)
            layout.addWidget(self._btn_eraser)

            btn_undo = self._mk_btn("撤销")
            btn_undo.clicked.connect(self._undo)
            layout.addWidget(btn_undo)

            btn_clear = self._mk_btn("清空")
            btn_clear.clicked.connect(self._clear_annotations)
            layout.addWidget(btn_clear)

            self._btn_mode = self._mk_btn(
                "丝滑" if self._prefs.pointer_mode == "smooth_first" else "极速",
                tip="切换指针手感：丝滑优先 / 速度优先",
            )
            self._btn_mode.clicked.connect(self._toggle_pointer_mode)
            layout.addWidget(self._btn_mode)

            btn_send = self._mk_btn("发给AI", tip="导出当前标注层发送给视觉模型")
            btn_send.clicked.connect(self._emit_snapshot)
            layout.addWidget(btn_send)

            self.adjustSize()

        @staticmethod
        def _mk_btn(text: str, *, checkable: bool = False, checked: bool = False, tip: str = "") -> QPushButton:
            b = QPushButton(text)
            b.setCheckable(checkable)
            b.setChecked(checked)
            if tip:
                b.setToolTip(tip)
            return b

        def _toggle_draw_mode(self, enabled: bool) -> None:
            self._draw_active = bool(enabled)
            if self._overlay is not None:
                self._overlay.set_draw_mode(self._draw_active)

        def _select_tool(self, tool: str) -> None:
            self._btn_pen.setChecked(tool == "pen")
            self._btn_hl.setChecked(tool == "highlighter")
            self._btn_eraser.setChecked(tool == "eraser")
            if self._overlay is not None:
                self._overlay.set_draw_tool(tool)
            if not self._btn_toggle.isChecked():
                self._btn_toggle.setChecked(True)

        def _undo(self) -> None:
            if self._overlay is not None:
                self._overlay.engine.undo_last_annotation()
                self._overlay.update()

        def _clear_annotations(self) -> None:
            if self._overlay is not None:
                active_pts = getattr(self._overlay, "_active_user_points", None)
                if isinstance(active_pts, list):
                    active_pts.clear()
                self._overlay.engine.clear_annotations()
                self._overlay.update()

        def _toggle_pointer_mode(self) -> None:
            nxt = "speed_first" if self._prefs.pointer_mode == "smooth_first" else "smooth_first"
            self._prefs.pointer_mode = nxt
            self._prefs.save(self._prefs_path)
            self._btn_mode.setText("丝滑" if nxt == "smooth_first" else "极速")
            if self._overlay is not None:
                self._overlay.engine.set_pointer_mode(nxt)
            if self._on_prefs_changed is not None:
                self._on_prefs_changed(self._prefs)

        def _emit_snapshot(self) -> None:
            if self._overlay is None:
                return
            png_bytes = self._overlay.export_annotations_png()
            self.send_annotated_requested.emit(png_bytes)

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

    class SkydiveDrawToolbar:  # type: ignore[no-redef]
        """无 PyQt6 环境的占位实现。"""

        def __init__(self, overlay: Any = None, **kwargs: Any):
            self._overlay = overlay
            self._prefs = kwargs.get("prefs") or SkydivePermissionPrefs()

        def show(self) -> None:
            pass

        def hide(self) -> None:
            pass
