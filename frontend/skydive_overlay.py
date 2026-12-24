"""PyQt6 全屏透明桌面标注与虚拟鼠标覆盖层（Skydive 2.0 Overlay）。

复用现有桌宠 PyQt6 进程，不引入 Electron 或额外桌面框架：
- WindowTransparentForInput + WA_TransparentForMouseEvents：默认全屏鼠标穿透，零阻挡用户操作；
- WindowDoesNotAcceptFocus：绝不抢占用户当前焦点窗口；
- 双层渲染架构：静态持久批注压平到透明底图 `QPixmap`（千级笔画零卡顿），动态层每帧仅绘制
  活跃临时标注、正在绘制的笔迹、呼吸光标、丝带拖尾、双环波纹与字幕；
- 笔迹采用中点二次贝塞尔曲线（`quadTo`）平滑渲染，支持荧光高亮笔（`highlighter`）、撤销、
  局部橡皮擦、一键清除批注与双向用户标注模式（`set_draw_mode(True)`）；
- 后台 SSE 线程订阅 `/stream/pet/skydive/overlay/stream` 实时接收后端绘制指令。
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from frontend.virtual_cursor import (
    AnnotationItem,
    VirtualCursorEngine,
    smooth_polyline_segments,
)


def _resolve_local_api_key() -> str:
    key = (os.environ.get("SIMPLE_API_KEY") or "").strip()
    if key:
        return key
    try:
        from config.settings import settings

        return str(getattr(settings, "SIMPLE_API_KEY", "") or "").strip()
    except (ImportError, TypeError, ValueError, KeyError, AttributeError):
        return ""


def _parse_sse_line(raw_line: bytes) -> Optional[Dict[str, Any]]:
    """解析一行 SSE data；非 data 行、坏 JSON、非对象一律忽略。"""
    if not isinstance(raw_line, (bytes, bytearray)) or not raw_line.startswith(b"data:"):
        return None
    try:
        cmd = json.loads(bytes(raw_line[5:]).strip())
    except (ValueError, TypeError):
        return None
    return cmd if isinstance(cmd, dict) else None


try:
    from PyQt6.QtCore import QPointF, QRectF, QTimer, Qt, pyqtSignal
    from PyQt6.QtGui import (
        QBrush,
        QColor,
        QFont,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QPixmap,
        QPolygonF,
        QRadialGradient,
    )
    from PyQt6.QtWidgets import QApplication, QWidget

    _QT_AVAILABLE = True
except ImportError:
    _QT_AVAILABLE = False
    QWidget = object  # type: ignore[assignment,misc]


if _QT_AVAILABLE:

    def _build_skydive_cursor_path() -> QPainterPath:
        """构建类似 Skydive / 现代 macOS 的圆润弧形箭头指针（尖端严格对齐 (0, 0)）。"""
        path = QPainterPath()
        path.moveTo(0.0, 0.0)
        path.cubicTo(-0.4, 7.5, -0.2, 16.5, 0.0, 21.6)
        path.quadTo(0.2, 23.1, 1.8, 22.1)
        path.lineTo(5.8, 18.2)
        path.lineTo(9.4, 24.4)
        path.quadTo(10.2, 25.4, 11.4, 24.7)
        path.lineTo(13.1, 23.7)
        path.quadTo(14.1, 23.1, 13.5, 21.9)
        path.lineTo(10.1, 15.8)
        path.lineTo(15.6, 15.3)
        path.quadTo(17.2, 15.1, 16.2, 13.6)
        path.cubicTo(11.6, 8.8, 5.4, 3.6, 0.0, 0.0)
        path.closeSubpath()
        return path


    class SkydiveOverlayWindow(QWidget):
        """全屏透明置顶、支持鼠标穿透与双向标注底图合成的 Skydive 2.0 桌面引导覆盖层。"""

        _command_signal = pyqtSignal(dict)
        user_annotation_committed = pyqtSignal(dict)

        def __init__(self, backend_url: str = "http://127.0.0.1:8080", parent=None, bridge=None):
            flags = (
                Qt.WindowType.Window
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.WindowTransparentForInput
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            super().__init__(parent, flags)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

            self.backend_url = backend_url.rstrip("/")
            self.engine = VirtualCursorEngine()
            self._running = True
            self._cursor_path = _build_skydive_cursor_path()
            self._backing_pixmap: Optional[QPixmap] = None
            self._backing_size: Tuple[int, int] = (0, 0)

            # 双向用户标注模式状态
            self._draw_mode: bool = False
            self._draw_tool: str = "pen"  # pen / highlighter / eraser
            self._draw_color: str = "#22d3ee"
            self._draw_width: float = 3.5
            self._active_user_points: List[Tuple[float, float]] = []

            self._sync_screen_geometry()

            self._command_signal.connect(self._on_command)
            self._frame_timer = QTimer(self)
            self._frame_timer.setInterval(VirtualCursorEngine.FRAME_INTERVAL_MS)
            self._frame_timer.timeout.connect(self._on_tick)
            self._frame_timer.start()

            self._bridge = bridge
            self._sse_thread = None
            if bridge is not None:
                bridge.overlay_event.connect(self._on_command)
            else:
                self._sse_thread = threading.Thread(
                    target=self._sse_loop,
                    daemon=True,
                    name="skydive-overlay-sse",
                )
                self._sse_thread.start()

        def set_draw_mode(self, enabled: bool) -> None:
            """切换「穿透观察模式」与「用户画屏标注模式」。"""
            target = bool(enabled)
            if target == self._draw_mode:
                return
            self._draw_mode = target
            self._active_user_points.clear()
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not target)
            self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, not target)
            if target:
                self._sync_screen_geometry()
                self.setCursor(Qt.CursorShape.CrossCursor)
                self.show()
                if not self._frame_timer.isActive():
                    self._frame_timer.start()
            else:
                self.unsetCursor()
                self.show()
            self.update()

        def set_draw_tool(self, tool: str, *, color: Optional[str] = None, width: Optional[float] = None) -> None:
            t = str(tool or "pen").strip().lower()
            if t in ("pen", "highlighter", "eraser"):
                self._draw_tool = t
            if color:
                self._draw_color = color
            if width is not None:
                self._draw_width = max(1.0, min(48.0, float(width)))

        def _ensure_backing_pixmap(self) -> Optional[QPixmap]:
            geo = self.geometry()
            w, h = max(1, geo.width()), max(1, geo.height())
            dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
            pw, ph = max(1, int(round(w * dpr))), max(1, int(round(h * dpr)))
            if self._backing_pixmap is None or self._backing_size != (pw, ph):
                pm = QPixmap(pw, ph)
                pm.setDevicePixelRatio(dpr)
                pm.fill(Qt.GlobalColor.transparent)
                self._backing_pixmap = pm
                self._backing_size = (pw, ph)
                if self.engine.flattened_annotations:
                    self.engine.backing_dirty = True
            return self._backing_pixmap

        def _bake_to_backing(self) -> None:
            """将待压平的持久批注一次性绘制到底图，或在撤销/擦除/清空后重建底图。"""
            needs_rebuild = self.engine.backing_dirty
            pending = self.engine.pop_flatten_queue()
            if not needs_rebuild and not pending:
                return
            pm = self._ensure_backing_pixmap()
            if pm is None:
                return
            p = QPainter(pm)
            try:
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                if needs_rebuild:
                    pm.fill(Qt.GlobalColor.transparent)
                    self.engine.backing_dirty = False
                    items = self.engine.flattened_annotations
                else:
                    items = pending
                now = time.monotonic()
                for ann in items:
                    self._render_annotation(p, ann, ann.opacity(now))
            finally:
                p.end()

        def export_annotations_png(self) -> bytes:
            """导出当前透明标注层（底图 + 活跃持久笔迹）为 PNG 字节流，供与主屏截图合成发送给视觉模型。"""
            from PyQt6.QtCore import QBuffer, QIODevice

            self._bake_to_backing()
            pm = self._ensure_backing_pixmap()
            if pm is None:
                return b""
            out = QPixmap(pm)
            p = QPainter(out)
            try:
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                now = time.monotonic()
                for ann in self.engine.annotations:
                    op = ann.opacity(now)
                    if op > 0.0:
                        self._render_annotation(p, ann, op)
            finally:
                p.end()
            buf = QBuffer()
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            out.save(buf, "PNG")
            return bytes(buf.data())

        def mousePressEvent(self, event) -> None:
            if not self._draw_mode or event.button() != Qt.MouseButton.LeftButton:
                super().mousePressEvent(event)
                return
            gp = event.globalPosition()
            if self._draw_tool == "eraser":
                self.engine.erase_at(gp.x(), gp.y(), radius=max(16.0, self._draw_width * 4.0))
                self._bake_to_backing()
                self.update()
                return
            self._active_user_points = [(gp.x(), gp.y())]
            self.update()

        def mouseMoveEvent(self, event) -> None:
            if not self._draw_mode or not (event.buttons() & Qt.MouseButton.LeftButton):
                super().mouseMoveEvent(event)
                return
            gp = event.globalPosition()
            if self._draw_tool == "eraser":
                self.engine.erase_at(gp.x(), gp.y(), radius=max(16.0, self._draw_width * 4.0))
                self._bake_to_backing()
                self.update()
                return
            if not self._active_user_points or math.hypot(
                gp.x() - self._active_user_points[-1][0],
                gp.y() - self._active_user_points[-1][1],
            ) >= 2.0:
                self._active_user_points.append((gp.x(), gp.y()))
                self.update()

        def mouseReleaseEvent(self, event) -> None:
            if not self._draw_mode or event.button() != Qt.MouseButton.LeftButton:
                super().mouseReleaseEvent(event)
                return
            pts = list(self._active_user_points)
            self._active_user_points.clear()
            if len(pts) >= 2 and self._draw_tool in ("pen", "highlighter"):
                sw = max(12.0, self._draw_width * 3.5) if self._draw_tool == "highlighter" else self._draw_width
                self.engine.add_annotation(
                    "stroke",
                    pts[0][0],
                    pts[0][1],
                    color=self._draw_color,
                    points=pts,
                    stroke_width=sw,
                    stroke_mode=self._draw_tool,
                    persistent=True,
                )
                self._bake_to_backing()
                self.user_annotation_committed.emit({
                    "kind": "stroke",
                    "stroke_mode": self._draw_tool,
                    "color": self._draw_color,
                    "stroke_width": sw,
                    "point_count": len(pts),
                })
                self.update()

        def _sync_screen_geometry(self) -> None:
            """覆盖所有可用显示器的联合虚拟桌面边界（支持多屏）。"""
            app = QApplication.instance()
            if app is None:
                return
            screens = app.screens()
            if not screens:
                return
            rect = screens[0].geometry()
            for scr in screens[1:]:
                rect = rect.united(scr.geometry())
            self.setGeometry(rect)

        def _normalize_command_coords(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
            """若指令未预先映射到桌面坐标（coord_space == 'image' 且含 image_size），在此用 map_image_to_screen 映射。"""
            from frontend.virtual_cursor import ScreenRect, map_image_to_screen

            payload = dict(cmd.get("payload") or {})
            img_size = payload.get("image_size")
            if payload.get("coord_space") == "image" and isinstance(img_size, (list, tuple)) and len(img_size) == 2:
                try:
                    iw, ih = float(img_size[0]), float(img_size[1])
                except (TypeError, ValueError):
                    return cmd
                if iw <= 0 or ih <= 0:
                    return cmd
                geo = self.geometry()
                rect = ScreenRect(x=geo.x(), y=geo.y(), width=max(1, geo.width()), height=max(1, geo.height()))
                if "x" in payload and "y" in payload:
                    sx, sy = map_image_to_screen(payload["x"], payload["y"], (iw, ih), rect)
                    payload["x"], payload["y"] = sx, sy
                if "end_x" in payload and "end_y" in payload:
                    ex, ey = map_image_to_screen(payload["end_x"], payload["end_y"], (iw, ih), rect)
                    payload["end_x"], payload["end_y"] = ex, ey
                if isinstance(payload.get("points"), list):
                    mapped_pts = []
                    for pt in payload["points"]:
                        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                            mx, my = map_image_to_screen(pt[0], pt[1], (iw, ih), rect)
                            mapped_pts.append([mx, my])
                    payload["points"] = mapped_pts
                payload["coord_space"] = "screen"
                out = dict(cmd)
                out["payload"] = payload
                return out
            return cmd

        def _on_command(self, cmd: Dict[str, Any]) -> None:
            kind = str((cmd or {}).get("kind") or "").strip().lower()
            if kind.startswith("dialog_"):
                return
            normalized = self._normalize_command_coords(cmd)
            self.engine.apply_command(normalized)
            self._bake_to_backing()
            if not self.isVisible() and normalized.get("kind") not in ("clear", "hide"):
                self._sync_screen_geometry()
                self.show()
            if normalized.get("kind") not in ("clear", "hide") and not self._frame_timer.isActive():
                self._frame_timer.start()
            self.update()

        def _on_tick(self) -> None:
            has_content = self.engine.tick() or self._draw_mode or bool(self._active_user_points)
            if self.engine.backing_dirty or self.engine._pending_flatten:
                self._bake_to_backing()
            if has_content:
                if not self.isVisible():
                    self._sync_screen_geometry()
                    self.show()
                self.update()
            else:
                if self.isVisible():
                    self.hide()
                if self._frame_timer.isActive():
                    self._frame_timer.stop()

        def _sse_loop(self) -> None:
            url = f"{self.backend_url}/stream/pet/skydive/overlay/stream"
            while self._running:
                try:
                    from frontend.pet_bridge import _local_auth_headers, _open_local_url

                    headers = {"Accept": "text/event-stream", **_local_auth_headers()}
                    if "X-API-Key" not in headers:
                        api_key = _resolve_local_api_key()
                        if api_key:
                            headers["X-API-Key"] = api_key
                    req = urllib.request.Request(url, headers=headers)
                    with _open_local_url(req, timeout=45) as resp:
                        for raw_line in resp:
                            if not self._running:
                                break
                            cmd = _parse_sse_line(raw_line)
                            if cmd is not None:
                                self._command_signal.emit(cmd)
                except (ImportError, OSError, RuntimeError, AttributeError, TypeError, ValueError):
                    if self._running:
                        time.sleep(1.5)

        def showEvent(self, event) -> None:
            super().showEvent(event)
            try:
                from frontend.pet_bridge import apply_macos_always_on_top
                apply_macos_always_on_top(self, level=27, has_shadow=False)
            except (ImportError, RuntimeError, AttributeError) as _exc:
                import logging as _logging; _logging.getLogger(__name__).debug("[showEvent] 应用 macOS 置顶层级跳过: %s", _exc)

        def stop(self) -> None:
            self._running = False
            self._draw_mode = False
            self._frame_timer.stop()
            self.hide()
            if self._sse_thread is not None and self._sse_thread.is_alive():
                self._sse_thread.join(timeout=0.5)

        def closeEvent(self, event) -> None:
            self._running = False
            self._frame_timer.stop()
            super().closeEvent(event)

        def _to_local(self, x: float, y: float) -> tuple[float, float]:
            geo = self.geometry()
            return x - geo.x(), y - geo.y()

        def _draw_smooth_stroke(
            self,
            p: QPainter,
            points: List[Tuple[float, float]],
            color: QColor,
            width: float,
        ) -> None:
            if len(points) < 2:
                return
            stroke_pen = QPen(color, max(1.0, float(width)))
            stroke_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            stroke_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(stroke_pen)
            p.setBrush(Qt.BrushStyle.NoBrush)

            spath = QPainterPath()
            s0x, s0y = self._to_local(points[0][0], points[0][1])
            spath.moveTo(s0x, s0y)
            segs = smooth_polyline_segments(points)
            for (cx, cy), (ex, ey) in segs:
                lcx, lcy = self._to_local(cx, cy)
                lex, ley = self._to_local(ex, ey)
                spath.quadTo(lcx, lcy, lex, ley)
            p.drawPath(spath)

        def _render_annotation(self, p: QPainter, ann: AnnotationItem, opacity: float) -> None:
            alpha = int(max(0, min(255, round(255 * opacity))))
            if alpha <= 0:
                return
            c = QColor(ann.color)
            if not c.isValid():
                c = QColor("#38bdf8")
            c.setAlpha(alpha)
            lx, ly = self._to_local(ann.x, ann.y)
            pen = QPen(c, 3.0)
            p.setPen(pen)
            fill = QColor(c)
            fill.setAlpha(int(alpha * 0.14))
            p.setBrush(QBrush(fill))

            if ann.kind == "stroke" and len(ann.points) >= 2:
                self._draw_smooth_stroke(p, ann.points, c, ann.stroke_width)
            elif ann.kind == "circle":
                p.drawEllipse(QPointF(lx, ly), ann.radius, ann.radius)
            elif ann.kind == "rect":
                p.drawRoundedRect(QRectF(lx, ly, ann.width, ann.height), 8, 8)
            elif ann.kind == "arrow":
                ex, ey = self._to_local(ann.end_x, ann.end_y)
                p.drawLine(QPointF(lx, ly), QPointF(ex, ey))
                angle = math.atan2(ey - ly, ex - lx)
                head_len = 14.0
                p1 = QPointF(ex - head_len * math.cos(angle - 0.45), ey - head_len * math.sin(angle - 0.45))
                p2 = QPointF(ex - head_len * math.cos(angle + 0.45), ey - head_len * math.sin(angle + 0.45))
                p.setBrush(QBrush(c))
                p.drawPolygon(QPolygonF([QPointF(ex, ey), p1, p2]))

            if ann.label:
                self._draw_tag(p, lx + 14, ly - 24, ann.label, alpha)

        def paintEvent(self, event) -> None:
            now = time.monotonic()
            self._bake_to_backing()
            p = QPainter(self)
            try:
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

                # 0) 一次性贴上已压平的持久批注底图（千级笔画零重复路径开销）
                if self._backing_pixmap is not None and self.engine.has_flattened_content:
                    p.drawPixmap(0, 0, self._backing_pixmap)

                # 1) 绘制活跃标注（临时指示 + 尚未压平的最新持久笔迹）
                for ann in self.engine.annotations:
                    op = ann.opacity(now)
                    if op > 0.0:
                        self._render_annotation(p, ann, op)

                # 1b) 用户正在落笔绘制中的实时预览笔迹
                if len(self._active_user_points) >= 2:
                    uc = QColor(self._draw_color)
                    if not uc.isValid():
                        uc = QColor("#22d3ee")
                    if self._draw_tool == "highlighter":
                        uc.setAlpha(108)
                        uw = max(12.0, self._draw_width * 3.5)
                    else:
                        uc.setAlpha(255)
                        uw = self._draw_width
                    self._draw_smooth_stroke(p, self._active_user_points, uc, uw)

                # 2) 绘制 Skydive 渐细发光丝带拖尾
                self._draw_ribbon_trail(p, now)

                # 3) 绘制双环点击波纹
                for rip in self.engine.ripples:
                    prog = rip.progress(now)
                    fade = (1.0 - prog) ** 1.4
                    alpha = int(235 * fade)
                    if alpha <= 0:
                        continue
                    rx, ry = self._to_local(rip.x, rip.y)
                    eased = 1.0 - (1.0 - prog) ** 3
                    radius = 5.0 + eased * rip.max_radius
                    c = QColor(rip.color)
                    if not c.isValid():
                        c = QColor("#38bdf8")
                    c.setAlpha(alpha)
                    stroke_w = max(1.0, 2.8 * (1.0 - prog * 0.65))
                    p.setPen(QPen(c, stroke_w))
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.drawEllipse(QPointF(rx, ry), radius, radius)

                    if rip.color.lower() != "#ffffff" and prog < 0.85:
                        inner_alpha = int(190 * ((1.0 - prog / 0.85) ** 1.6))
                        inner_r = 3.0 + eased * (rip.max_radius * 0.58)
                        p.setPen(QPen(QColor(255, 255, 255, inner_alpha), 1.3))
                        p.drawEllipse(QPointF(rx, ry), inner_r, inner_r)

                # 4) 绘制独立虚拟光标
                if self.engine.visible:
                    self._draw_skydive_cursor(p, now)

                # 5) 绘制桌面底部状态字幕
                if self.engine.subtitle:
                    self._draw_subtitle(p, self.engine.subtitle)
            finally:
                p.end()

        def _draw_ribbon_trail(self, p: QPainter, now: float) -> None:
            pts = self.engine.trail
            if len(pts) < 2:
                return
            local_pts = [self._to_local(pt.x, pt.y) for pt in pts]
            if self.engine.visible:
                local_pts.append(self._to_local(self.engine.x, self.engine.y))
            n = len(local_pts)
            base_color = QColor(self.engine.color)

            for i in range(n - 1):
                x1, y1 = local_pts[i]
                x2, y2 = local_pts[i + 1]
                tail_ratio = (i + 1) / float(n)
                pt_op = pts[min(i, len(pts) - 1)].width_factor(now)
                strength = tail_ratio * pt_op
                if strength <= 0.02:
                    continue

                glow_c = QColor(base_color)
                glow_c.setAlpha(int(95 * strength))
                glow_pen = QPen(glow_c, 2.0 + 11.0 * strength)
                glow_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(glow_pen)
                p.drawLine(QPointF(x1, y1), QPointF(x2, y2))

                core_c = QColor(224, 242, 254, int(190 * strength))
                core_pen = QPen(core_c, 1.0 + 3.2 * strength)
                core_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(core_pen)
                p.drawLine(QPointF(x1, y1), QPointF(x2, y2))

        def _draw_skydive_cursor(self, p: QPainter, now: float) -> None:
            cx, cy = self._to_local(self.engine.x, self.engine.y)
            scale = max(0.68, min(1.08, float(getattr(self.engine, "press_scale", 1.0))))
            tilt = float(getattr(self.engine, "tilt_deg", 0.0))
            breath = float(self.engine.breath_phase(now))
            flash = float(self.engine.click_flash_opacity(now))

            accent = QColor(self.engine.color)

            halo_r = 22.0 + breath * 8.0
            halo = QRadialGradient(QPointF(cx + 6.0, cy + 10.0), halo_r)
            c0 = QColor(accent)
            c0.setAlpha(int(72 + breath * 40))
            c1 = QColor(99, 102, 241, int(36 + breath * 18))
            c2 = QColor(accent.red(), accent.green(), accent.blue(), 0)
            halo.setColorAt(0.0, c0)
            halo.setColorAt(0.45, c1)
            halo.setColorAt(1.0, c2)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(halo))
            p.drawEllipse(QPointF(cx + 6.0, cy + 10.0), halo_r, halo_r)

            if flash > 0.01:
                flash_r = 14.0 + (1.0 - flash) * 18.0
                fg = QRadialGradient(QPointF(cx, cy), flash_r)
                fg.setColorAt(0.0, QColor(255, 255, 255, int(230 * flash)))
                fg.setColorAt(0.4, QColor(accent.red(), accent.green(), accent.blue(), int(170 * flash)))
                fg.setColorAt(1.0, QColor(accent.red(), accent.green(), accent.blue(), 0))
                p.setBrush(QBrush(fg))
                p.drawEllipse(QPointF(cx, cy), flash_r, flash_r)

            p.save()
            p.translate(cx, cy)
            p.rotate(tilt)
            p.scale(scale, scale)

            p.save()
            p.translate(1.8, 3.0)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(QColor(15, 23, 42, 85)))
            p.drawPath(self._cursor_path)
            p.restore()

            grad = QLinearGradient(QPointF(0.0, 0.0), QPointF(14.0, 24.0))
            grad.setColorAt(0.0, QColor("#7dd3fc"))
            grad.setColorAt(0.55, accent)
            grad.setColorAt(1.0, QColor("#6366f1"))

            border_pen = QPen(QColor(255, 255, 255, 248), 1.8)
            border_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            border_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(border_pen)
            p.setBrush(QBrush(grad))
            p.drawPath(self._cursor_path)

            sheen = QPainterPath()
            sheen.moveTo(1.6, 2.8)
            sheen.quadTo(1.6, 9.5, 2.0, 15.2)
            p.setPen(QPen(QColor(255, 255, 255, 130), 1.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(sheen)

            p.restore()

            if self.engine.label:
                self._draw_tag(p, cx + 22, cy + 18, self.engine.label, 248)

        def _draw_tag(self, p: QPainter, x: float, y: float, text: str, alpha: int) -> None:
            font = QFont()
            font.setFamilies(["PingFang SC", "Helvetica Neue", "Arial"])
            font.setPointSize(11)
            font.setWeight(QFont.Weight.DemiBold)
            p.setFont(font)
            fm = p.fontMetrics()
            w = fm.horizontalAdvance(text) + 22
            h = fm.height() + 10
            radius = h / 2.0

            shadow_rect = QRectF(x, y + 2.5, w, h)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(QColor(2, 6, 23, int(alpha * 0.35))))
            p.drawRoundedRect(shadow_rect, radius, radius)

            rect = QRectF(x, y, w, h)
            bg_grad = QLinearGradient(QPointF(x, y), QPointF(x, y + h))
            bg_grad.setColorAt(0.0, QColor(30, 41, 59, int(alpha * 0.90)))
            bg_grad.setColorAt(1.0, QColor(15, 23, 42, int(alpha * 0.94)))
            p.setPen(QPen(QColor(125, 211, 252, int(alpha * 0.78)), 1.2))
            p.setBrush(QBrush(bg_grad))
            p.drawRoundedRect(rect, radius, radius)

            p.setPen(QColor(248, 250, 252, alpha))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

        def _draw_subtitle(self, p: QPainter, text: str) -> None:
            font = QFont()
            font.setFamilies(["PingFang SC", "Helvetica Neue", "Arial"])
            font.setPointSize(14)
            font.setWeight(QFont.Weight.Medium)
            p.setFont(font)
            fm = p.fontMetrics()
            app = QApplication.instance()
            prim = app.primaryScreen() if app is not None else None
            if prim is not None:
                pg = prim.geometry()
                lx, ly = self._to_local(pg.x(), pg.y())
                pw, ph = pg.width(), pg.height()
            else:
                lx, ly, pw, ph = 0.0, 0.0, float(self.width()), float(self.height())
            w = min(max(120.0, pw - 80.0), fm.horizontalAdvance(text) + 36)
            h = fm.height() + 18
            x = lx + (pw - w) / 2.0
            y = ly + ph - h - 64.0
            rect = QRectF(x, y, w, h)
            p.setPen(QPen(QColor(125, 211, 252, 200), 1.3))
            p.setBrush(QBrush(QColor(15, 23, 42, 224)))
            p.drawRoundedRect(rect, h / 2.0, h / 2.0)
            p.setPen(QColor(248, 250, 252, 248))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

else:

    class SkydiveOverlayWindow:  # type: ignore[no-redef]
        """无 PyQt6 环境的占位实现，避免导入失败。"""

        def __init__(self, backend_url: str = "http://127.0.0.1:8080", parent=None, bridge=None):
            self.backend_url = backend_url.rstrip("/")
            self.engine = VirtualCursorEngine()

        def set_draw_mode(self, enabled: bool) -> None:
            pass

        def set_draw_tool(self, tool: str, *, color: Optional[str] = None, width: Optional[float] = None) -> None:
            pass

        def export_annotations_png(self) -> bytes:
            return b""

        def show(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def close(self) -> None:
            pass


def create_skydive_overlay(backend_url: str = "http://127.0.0.1:8080", bridge=None) -> Optional[SkydiveOverlayWindow]:
    if not _QT_AVAILABLE:
        return None
    overlay = SkydiveOverlayWindow(backend_url=backend_url, bridge=bridge)
    return overlay
