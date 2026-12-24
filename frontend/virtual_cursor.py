"""桌宠 Skydive 2.0 虚拟鼠标与桌面标注状态机（60 FPS 插值引擎）。

核心原则：
- 桌宠拥有独立的虚拟指针坐标，绝不改动用户的系统物理鼠标；
- 纯数据结构与数学插值层与 PyQt6 绘制解耦，支持在无头测试环境中精确验证 60 FPS 动画、
  速度倾斜（velocity tilt）、呼吸光晕、点击闪光/波纹、丝带拖尾、圆圈/矩形/箭头标注与自动淡出；
- 支持无限持久批注（`persistent=True`）：历史笔画通过 `pop_flatten_queue()` 压平到底图 `QPixmap`，
  千级笔画下 `paintEvent` 仍保持零卡顿；同时保留撤销、局部橡皮擦、一键清除批注与双模式指针手感。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

POINTER_MODE_SMOOTH = "smooth_first"
POINTER_MODE_SPEED = "speed_first"
_VALID_POINTER_MODES = frozenset({POINTER_MODE_SMOOTH, POINTER_MODE_SPEED})


def _point_to_segment_distance(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    """计算点 `(px, py)` 到线段 `(x1, y1)-(x2, y2)` 的最短距离。"""
    dx = x2 - x1
    dy = y2 - y1
    len_sq = dx * dx + dy * dy
    if len_sq <= 1e-9:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / len_sq))
    proj_x = x1 + t * dx
    proj_y = y1 + t * dy
    return math.hypot(px - proj_x, py - proj_y)


def _ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, float(t)))
    return 1.0 - (1.0 - t) ** 3


def _ease_out_back_soft(t: float, overshoot: float = 0.72) -> float:
    """柔和的 ease-out 回弹曲线，模拟 Skydive 指针落点时的轻盈弹性停靠。"""
    t = max(0.0, min(1.0, float(t)))
    u = t - 1.0
    return 1.0 + u * u * ((overshoot + 1.0) * u + overshoot)


def smooth_polyline_segments(
    points: List[Tuple[float, float]],
) -> List[Tuple[Tuple[float, float], Tuple[float, float]]]:
    """将原始折线点列转换为中点二次贝塞尔控制段 `[(ctrl, end), ...]`，供渲染器 `quadTo` 平滑绘笔。"""
    clean: List[Tuple[float, float]] = []
    for px, py in points:
        try:
            fx, fy = float(px), float(py)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fx) and math.isfinite(fy):
            clean.append((fx, fy))
    if len(clean) < 2:
        return []
    if len(clean) == 2:
        p0, p1 = clean[0], clean[1]
        mid = ((p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5)
        return [(mid, p1)]
    segs: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
    for i in range(1, len(clean) - 1):
        ctrl = clean[i]
        nxt = clean[i + 1]
        mid = ((ctrl[0] + nxt[0]) * 0.5, (ctrl[1] + nxt[1]) * 0.5)
        segs.append((ctrl, mid))
    segs.append((clean[-1], clean[-1]))
    return segs


@dataclass
class TrailPoint:
    x: float
    y: float
    created_at: float
    ttl: float = 0.45

    def opacity(self, now: float) -> float:
        age = max(0.0, now - self.created_at)
        return max(0.0, 1.0 - age / max(0.05, self.ttl))

    def width_factor(self, now: float) -> float:
        """用于丝带拖尾收窄的衰减系数（平方衰减让尾尖更锐利丝滑）。"""
        op = self.opacity(now)
        return op * op


@dataclass
class ClickRipple:
    x: float
    y: float
    created_at: float
    duration: float = 0.52
    max_radius: float = 38.0
    color: str = "#38bdf8"

    def progress(self, now: float) -> float:
        return max(0.0, min(1.0, (now - self.created_at) / max(0.05, self.duration)))

    def alive(self, now: float) -> bool:
        return (now - self.created_at) < self.duration


@dataclass
class AnnotationItem:
    kind: str  # circle / rect / arrow / label / stroke
    x: float
    y: float
    created_at: float
    ttl: float = 3.5
    radius: float = 28.0
    width: float = 0.0
    height: float = 0.0
    end_x: float = 0.0
    end_y: float = 0.0
    label: str = ""
    color: str = "#38bdf8"
    points: List[Tuple[float, float]] = field(default_factory=list)
    stroke_width: float = 3.0
    stroke_mode: str = "pen"  # "pen" | "highlighter"
    persistent: bool = False
    display_id: Optional[int] = None

    def opacity(self, now: float) -> float:
        if self.persistent:
            return 0.42 if self.stroke_mode == "highlighter" else 1.0
        age = max(0.0, now - self.created_at)
        if age >= self.ttl:
            return 0.0
        fade_window = min(0.6, self.ttl * 0.25)
        remain = self.ttl - age
        base = 0.42 if self.stroke_mode == "highlighter" else 1.0
        return base if remain >= fade_window else base * max(0.0, remain / max(0.05, fade_window))

    def alive(self, now: float) -> bool:
        if self.persistent:
            return True
        return (now - self.created_at) < self.ttl


@dataclass
class ScreenRect:
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0


def _finite_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return default
    return fv if math.isfinite(fv) else default


def _safe_hex_color(val: Any, default: str = "#38bdf8") -> str:
    """校验十六进制颜色字符串，防御非法格式或纯黑异常透明度引发渲染 NaN。"""
    s = str(val or "").strip()
    if s.startswith("#") and len(s) in (4, 7, 9) and all(ch in "0123456789abcdefABCDEF" for ch in s[1:]):
        low = s.lower()
        # 纯黑在部分深色光晕/亮度归一化算法里可能产生除零或 NaN，统一提升为可辨识深炭色
        if low in ("#000", "#000000", "#00000000", "#000000ff"):
            return "#0f172a" if len(low) in (4, 7) else f"#0f172a{low[7:]}"
        return s
    return default


def _normalize_stroke_mode(val: Any) -> str:
    mode = str(val or "pen").strip().lower()
    return "highlighter" if mode in ("highlighter", "highlight", "marker") else "pen"


def map_image_to_screen(
    x: float,
    y: float,
    image_size: Tuple[int, int],
    screen: ScreenRect,
) -> Tuple[float, float]:
    """将截图坐标映射到指定显示器的逻辑桌面坐标（支持多屏与 HiDPI 缩放）。"""
    iw, ih = max(1, int(image_size[0])), max(1, int(image_size[1]))
    sx = screen.x + (_finite_float(x, 0.0) / iw) * screen.width
    sy = screen.y + (_finite_float(y, 0.0) / ih) * screen.height
    return round(sx, 2), round(sy, 2)


class VirtualCursorEngine:
    """虚拟鼠标 + 桌面标注 60 FPS 状态引擎。"""

    TARGET_FPS = 60
    FRAME_INTERVAL_MS = 16  # ~60 FPS
    MAX_TILT_DEG = 16.0
    BREATH_PERIOD_S = 2.6
    CLICK_FLASH_DURATION = 0.22
    FLATTEN_THRESHOLD = 16  # 持久批注超过该数量时移交底图压平，保障千级笔画零卡顿

    def __init__(
        self,
        *,
        color: str = "#38bdf8",
        max_trail: int = 32,
        pointer_mode: str = POINTER_MODE_SMOOTH,
        flatten_threshold: int = FLATTEN_THRESHOLD,
    ):
        self.color = _safe_hex_color(color)
        self.max_trail = max_trail
        self.pointer_mode = pointer_mode if pointer_mode in _VALID_POINTER_MODES else POINTER_MODE_SMOOTH
        self.flatten_threshold = max(1, int(flatten_threshold))
        self.visible: bool = False
        self.x: float = 0.0
        self.y: float = 0.0
        self.label: str = ""
        self.subtitle: str = ""
        self._subtitle_until: float = 0.0

        # 平滑动画起止点
        self._anim_start_x: float = 0.0
        self._anim_start_y: float = 0.0
        self._anim_target_x: float = 0.0
        self._anim_target_y: float = 0.0
        self._anim_started_at: float = 0.0
        self._anim_duration: float = 0.0
        self._cursor_until: float = 0.0
        self._last_tick_at: Optional[float] = None

        # 速度追踪与 Skydive 动效倾斜角（px/s 与 degrees）
        self.vx: float = 0.0
        self.vy: float = 0.0
        self.tilt_deg: float = 0.0

        # 模拟虚拟光标点击按压与闪光状态（到达目标点后触发按压缩放 + 闪光 + 双环波纹，支持单击/双击）
        self.press_scale: float = 1.0
        self.pressing: bool = False
        self._press_started_at: float = 0.0
        self._press_duration: float = 0.22
        self._click_flash_at: float = 0.0
        self._pending_clicks: List[Tuple[float, float, float]] = []  # (fire_at, x, y)

        self.trail: List[TrailPoint] = []
        self.ripples: List[ClickRipple] = []
        self.annotations: List[AnnotationItem] = []

        # 无限持久批注管理：待压平队列 + 已压平历史（供撤销与局部擦除后重建底图）
        self._pending_flatten: List[AnnotationItem] = []
        self.flattened_annotations: List[AnnotationItem] = []
        self.has_flattened_content: bool = False
        self.backing_dirty: bool = False  # 撤销或擦除已压平内容时置 True，通知渲染层重建底图

    def set_pointer_mode(self, mode: str) -> str:
        """切换指针手感：`smooth_first`（滑到位后二次复核）或 `speed_first`（零等待即时落点）。"""
        m = str(mode or "").strip().lower()
        if m in _VALID_POINTER_MODES:
            self.pointer_mode = m
        return self.pointer_mode

    def breath_phase(self, now: Optional[float] = None) -> float:
        """返回平滑呼吸光晕相位 `[0.0, 1.0]`，让静止悬停的虚拟鼠标保持生命感。"""
        t = time.monotonic() if now is None else now
        return 0.5 + 0.5 * math.sin((2.0 * math.pi * t) / self.BREATH_PERIOD_S)

    def click_flash_opacity(self, now: Optional[float] = None) -> float:
        """点击瞬间的光标尖端高光闪烁强度 `[0.0, 1.0]`。"""
        if self._click_flash_at <= 0.0:
            return 0.0
        t = time.monotonic() if now is None else now
        age = t - self._click_flash_at
        if age < 0.0 or age >= self.CLICK_FLASH_DURATION:
            return 0.0
        return (1.0 - age / self.CLICK_FLASH_DURATION) ** 1.8

    def move_to(
        self,
        x: float,
        y: float,
        *,
        duration: float = 0.26,
        label: str = "",
        ttl: float = 4.0,
        now: Optional[float] = None,
    ) -> None:
        t = time.monotonic() if now is None else now
        tx = _finite_float(x, self.x)
        ty = _finite_float(y, self.y)
        eff_dur = 0.0 if self.pointer_mode == POINTER_MODE_SPEED else max(0.0, _finite_float(duration, 0.26))
        if not self.visible:
            self.x, self.y = tx, ty
            self._anim_start_x, self._anim_start_y = self.x, self.y
            self.vx, self.vy, self.tilt_deg = 0.0, 0.0, 0.0
        else:
            self._anim_start_x, self._anim_start_y = self.x, self.y
        self._anim_target_x = tx
        self._anim_target_y = ty
        self._anim_started_at = t
        self._anim_duration = eff_dur
        self.visible = True
        self.label = label or ""
        self._cursor_until = t + max(0.5, float(ttl))
        if self._anim_duration <= 0.0:
            self.x, self.y = self._anim_target_x, self._anim_target_y
            self.vx, self.vy, self.tilt_deg = 0.0, 0.0, 0.0

    def trigger_click(
        self,
        x: Optional[float] = None,
        y: Optional[float] = None,
        *,
        now: Optional[float] = None,
        clicks: int = 1,
        delay: float = 0.0,
        double_ring: bool = False,
    ) -> None:
        t = time.monotonic() if now is None else now
        cx = self.x if x is None else float(x)
        cy = self.y if y is None else float(y)
        self.visible = True
        self._cursor_until = max(self._cursor_until, t + 3.2)
        count = max(1, min(2, int(clicks or 1)))
        d = 0.0 if self.pointer_mode == POINTER_MODE_SPEED else max(0.0, float(delay))
        if d <= 0.001:
            self._fire_click_visual(cx, cy, t, double_ring=double_ring)
            if count >= 2:
                self._pending_clicks.append((t + 0.16, cx, cy))
        else:
            self._pending_clicks.append((t + d, cx, cy))
            if count >= 2:
                self._pending_clicks.append((t + d + 0.16, cx, cy))
        if len(self._pending_clicks) > 16:
            self._pending_clicks = self._pending_clicks[-16:]

    def _fire_click_visual(self, cx: float, cy: float, t: float, *, double_ring: bool = False) -> None:
        self._press_started_at = t
        self._click_flash_at = t
        self.pressing = True
        self.press_scale = 0.78
        self.ripples.append(ClickRipple(x=cx, y=cy, created_at=t, duration=0.52, max_radius=40.0, color=self.color))
        if double_ring:
            self.ripples.append(ClickRipple(x=cx, y=cy, created_at=t + 0.045, duration=0.42, max_radius=24.0, color="#ffffff"))
        if len(self.ripples) > 24:
            self.ripples = self.ripples[-24:]

    def total_annotation_count(self) -> int:
        return len(self.flattened_annotations) + len(self._pending_flatten) + len(self.annotations)

    def add_annotation(
        self,
        kind: str,
        x: float,
        y: float,
        *,
        radius: float = 28.0,
        width: float = 0.0,
        height: float = 0.0,
        end_x: float = 0.0,
        end_y: float = 0.0,
        label: str = "",
        color: Optional[str] = None,
        points: Optional[List[Tuple[float, float]]] = None,
        stroke_width: float = 3.0,
        stroke_mode: str = "pen",
        persistent: bool = False,
        display_id: Optional[int] = None,
        ttl: float = 3.5,
        now: Optional[float] = None,
    ) -> AnnotationItem:
        t = time.monotonic() if now is None else now
        safe_sw = _finite_float(stroke_width, 3.0)
        safe_sw = max(1.0, min(64.0, safe_sw))
        clean_points: List[Tuple[float, float]] = []
        for pt in (points or []):
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                try:
                    px, py = float(pt[0]), float(pt[1])
                except (TypeError, ValueError):
                    continue
                if math.isfinite(px) and math.isfinite(py):
                    clean_points.append((px, py))
        item = AnnotationItem(
            kind=kind,
            x=_finite_float(x, 0.0),
            y=_finite_float(y, 0.0),
            created_at=t,
            ttl=max(0.2, _finite_float(ttl, 3.5)),
            radius=max(1.0, _finite_float(radius, 28.0)),
            width=max(0.0, _finite_float(width, 0.0)),
            height=max(0.0, _finite_float(height, 0.0)),
            end_x=_finite_float(end_x, 0.0),
            end_y=_finite_float(end_y, 0.0),
            label=label,
            color=_safe_hex_color(color, self.color),
            points=clean_points,
            stroke_width=safe_sw,
            stroke_mode=_normalize_stroke_mode(stroke_mode),
            persistent=bool(persistent),
            display_id=display_id,
        )
        self.annotations.append(item)
        # 持久批注不设上限，超过阈值自动排入待压平队列，防止 60 FPS 全量矢量重绘卡顿
        if item.persistent:
            persistent_active = [a for a in self.annotations if a.persistent]
            overflow = len(persistent_active) - self.flatten_threshold
            if overflow > 0:
                to_flatten: List[AnnotationItem] = []
                kept: List[AnnotationItem] = []
                for a in self.annotations:
                    if a.persistent and len(to_flatten) < overflow:
                        to_flatten.append(a)
                    else:
                        kept.append(a)
                self.annotations = kept
                self._pending_flatten.extend(to_flatten)
        else:
            # 仅对临时淡出标注保留 64 条活跃窗口上限，持久批注无上限
            transient = [a for a in self.annotations if not a.persistent]
            if len(transient) > 64:
                drop_ids = {id(a) for a in transient[:-64]}
                self.annotations = [a for a in self.annotations if id(a) not in drop_ids]
        return item

    def pop_flatten_queue(self) -> List[AnnotationItem]:
        """取出待压平到底图 QPixmap 的持久批注，并归档到 `flattened_annotations`。"""
        if not self._pending_flatten:
            return []
        batch = list(self._pending_flatten)
        self._pending_flatten.clear()
        self.flattened_annotations.extend(batch)
        self.has_flattened_content = bool(self.flattened_annotations)
        return batch

    def flush_all_persistent_to_flatten(self) -> List[AnnotationItem]:
        """将当前所有活跃持久批注全部压平到底图（例如用户抬笔结束一轮绘制时调用）。"""
        moved = [a for a in self.annotations if a.persistent]
        if moved:
            self.annotations = [a for a in self.annotations if not a.persistent]
            self._pending_flatten.extend(moved)
        return self.pop_flatten_queue()

    def undo_last_annotation(self) -> Optional[AnnotationItem]:
        """撤销最近一条持久批注（若来自底图则标记 `backing_dirty=True` 触发底图重建）。"""
        for idx in range(len(self.annotations) - 1, -1, -1):
            if self.annotations[idx].persistent:
                return self.annotations.pop(idx)
        if self._pending_flatten:
            return self._pending_flatten.pop()
        if self.flattened_annotations:
            removed = self.flattened_annotations.pop()
            self.has_flattened_content = bool(self.flattened_annotations)
            self.backing_dirty = True
            return removed
        return None

    def set_subtitle(self, text: str, *, ttl: float = 4.0, now: Optional[float] = None) -> None:
        t = time.monotonic() if now is None else now
        self.subtitle = (text or "").strip()
        self._subtitle_until = t + max(0.5, float(ttl)) if self.subtitle else 0.0

    @staticmethod
    def _annotation_hit(ann: AnnotationItem, ex: float, ey: float, r: float) -> bool:
        if ann.kind == "stroke" and ann.points:
            if len(ann.points) == 1:
                return math.hypot(ann.points[0][0] - ex, ann.points[0][1] - ey) <= r
            return any(
                _point_to_segment_distance(ex, ey, p1[0], p1[1], p2[0], p2[1]) <= r
                for p1, p2 in zip(ann.points, ann.points[1:])
            )
        if ann.kind == "arrow":
            return _point_to_segment_distance(ex, ey, ann.x, ann.y, ann.end_x, ann.end_y) <= r
        if ann.kind == "rect":
            return (
                (ann.x - r) <= ex <= (ann.x + max(0.0, ann.width) + r)
                and (ann.y - r) <= ey <= (ann.y + max(0.0, ann.height) + r)
            )
        return math.hypot(ann.x - ex, ann.y - ey) <= (r + max(0.0, ann.radius if ann.kind == "circle" else 0.0))

    def erase_at(
        self,
        x: float,
        y: float,
        *,
        radius: float = 28.0,
        display_id: Optional[int] = None,
    ) -> int:
        """局部橡皮：擦除活跃层与底图历史中落在 `(x, y, radius)` 内的笔画或标记，不影响底层文档。"""
        ex, ey = _finite_float(x, 0.0), _finite_float(y, 0.0)
        r = max(4.0, _finite_float(radius, 28.0))
        removed = 0

        def _filter(items: List[AnnotationItem]) -> tuple[List[AnnotationItem], int]:
            kept: List[AnnotationItem] = []
            cnt = 0
            for ann in items:
                if display_id is not None and ann.display_id is not None and ann.display_id != display_id:
                    kept.append(ann)
                    continue
                if self._annotation_hit(ann, ex, ey, r):
                    cnt += 1
                else:
                    kept.append(ann)
            return kept, cnt

        self.annotations, c1 = _filter(self.annotations)
        self._pending_flatten, c2 = _filter(self._pending_flatten)
        self.flattened_annotations, c3 = _filter(self.flattened_annotations)
        removed = c1 + c2 + c3
        if c3 > 0:
            self.has_flattened_content = bool(self.flattened_annotations)
            self.backing_dirty = True
        return removed

    def clear_annotations(self) -> None:
        """一键清空所有批注与底图，但保留虚拟光标和底部字幕状态。"""
        had_flattened = self.has_flattened_content or bool(self.flattened_annotations)
        self.annotations.clear()
        self._pending_flatten.clear()
        self.flattened_annotations.clear()
        self.has_flattened_content = False
        if had_flattened:
            self.backing_dirty = True

    def clear(self) -> None:
        self.visible = False
        self.label = ""
        self.subtitle = ""
        self._subtitle_until = 0.0
        self.vx = 0.0
        self.vy = 0.0
        self.tilt_deg = 0.0
        self.press_scale = 1.0
        self.pressing = False
        self._press_started_at = 0.0
        self._click_flash_at = 0.0
        self._last_tick_at = None
        self._pending_clicks.clear()
        self.trail.clear()
        self.ripples.clear()
        self.clear_annotations()

    def apply_command(self, cmd: Dict[str, Any], *, now: Optional[float] = None) -> None:
        """消费后端 OverlayCommand dict，更新虚拟指针与标注状态。"""
        t = time.monotonic() if now is None else now
        kind = str(cmd.get("kind") or "").strip().lower()
        payload = cmd.get("payload") or {}
        raw_ttl = cmd.get("ttl_ms")
        persistent = bool(payload.get("persistent", False))
        ttl = 3.5 if raw_ttl is None else max(0.0, _finite_float(raw_ttl, 3500.0) / 1000.0)
        if ttl == 0.0 and not persistent and kind not in ("clear", "hide", "clear_annotations", "erase", "eraser", "undo", "pointer_mode"):
            ttl = 0.3

        if kind in ("clear", "hide"):
            self.clear()
            return
        if kind == "clear_annotations":
            self.clear_annotations()
            return
        if kind == "undo":
            self.undo_last_annotation()
            return
        if kind == "pointer_mode":
            self.set_pointer_mode(str(payload.get("mode") or POINTER_MODE_SMOOTH))
            return
        if kind == "cursor_move":
            self.move_to(
                _finite_float(payload.get("x"), self.x),
                _finite_float(payload.get("y"), self.y),
                duration=_finite_float(payload.get("duration"), 0.26),
                label=str(payload.get("label") or ""),
                ttl=ttl,
                now=t,
            )
            return
        if kind == "cursor_click":
            dur = _finite_float(payload.get("duration"), 0.20)
            raw_clicks = payload.get("clicks", 1)
            clicks = 1 if isinstance(raw_clicks, bool) else int(_finite_float(raw_clicks, 1.0))
            glide_then_click = bool(payload.get("glide_then_click", False))
            if self.pointer_mode == POINTER_MODE_SPEED:
                glide_then_click = False
            was_visible = self.visible
            cx = _finite_float(payload.get("x"), self.x) if "x" in payload else self.x
            cy = _finite_float(payload.get("y"), self.y) if "y" in payload else self.y
            if "x" in payload and "y" in payload:
                self.move_to(
                    cx,
                    cy,
                    duration=dur,
                    label=str(payload.get("label") or ""),
                    ttl=ttl,
                    now=t,
                )
            arrive_delay = dur if (glide_then_click and was_visible and dur > 0.02 and self._anim_duration > 0.0) else 0.0
            self.trigger_click(
                cx,
                cy,
                now=t,
                clicks=clicks,
                delay=arrive_delay,
                double_ring=glide_then_click,
            )
            return
        if kind in ("stroke", "ink", "curve", "polyline"):
            raw_pts = payload.get("points") or []
            pts: List[Tuple[float, float]] = []
            for pt in raw_pts:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    try:
                        fx, fy = float(pt[0]), float(pt[1])
                        if math.isfinite(fx) and math.isfinite(fy):
                            pts.append((fx, fy))
                    except (TypeError, ValueError):
                        continue
            if pts:
                self.add_annotation(
                    "stroke",
                    pts[0][0],
                    pts[0][1],
                    label=str(payload.get("label") or ""),
                    color=_safe_hex_color(payload.get("color"), "#22d3ee"),
                    points=pts,
                    stroke_width=_finite_float(payload.get("stroke_width"), 3.0),
                    stroke_mode=str(payload.get("stroke_mode") or "pen"),
                    persistent=persistent,
                    display_id=payload.get("display_id"),
                    ttl=ttl,
                    now=t,
                )
            return
        if kind in ("erase", "eraser"):
            self.erase_at(
                _finite_float(payload.get("x"), 0.0),
                _finite_float(payload.get("y"), 0.0),
                radius=_finite_float(payload.get("radius"), 28.0),
                display_id=payload.get("display_id"),
            )
            return
        if kind in ("circle", "rect", "arrow", "label"):
            self.add_annotation(
                kind,
                _finite_float(payload.get("x"), 0.0),
                _finite_float(payload.get("y"), 0.0),
                radius=_finite_float(payload.get("radius"), 28.0),
                width=_finite_float(payload.get("width"), 120.0),
                height=_finite_float(payload.get("height"), 44.0),
                end_x=_finite_float(payload.get("end_x"), 0.0),
                end_y=_finite_float(payload.get("end_y"), 0.0),
                label=str(payload.get("label") or ""),
                color=_safe_hex_color(payload.get("color"), self.color),
                persistent=persistent,
                display_id=payload.get("display_id"),
                ttl=ttl,
                now=t,
            )
            return
        if kind == "subtitle":
            self.set_subtitle(str(payload.get("text") or ""), ttl=ttl, now=t)

    def tick(self, now: Optional[float] = None) -> bool:
        """推进一帧（60FPS 调用）。返回是否仍有可见绘制元素。"""
        t = time.monotonic() if now is None else now
        dt = 1.0 / self.TARGET_FPS if self._last_tick_at is None else max(0.001, min(0.1, t - self._last_tick_at))
        self._last_tick_at = t

        prev_x, prev_y = self.x, self.y
        moving = False

        if self.visible:
            if self._anim_duration > 0.0:
                progress = (t - self._anim_started_at) / self._anim_duration
                if progress >= 1.0:
                    self.x, self.y = self._anim_target_x, self._anim_target_y
                    self._anim_duration = 0.0
                else:
                    moving = True
                    e = _ease_out_back_soft(progress, overshoot=0.65)
                    nx = self._anim_start_x + (self._anim_target_x - self._anim_start_x) * e
                    ny = self._anim_start_y + (self._anim_target_y - self._anim_start_y) * e
                    if math.hypot(nx - self.x, ny - self.y) >= 1.5:
                        self.trail.append(TrailPoint(x=self.x, y=self.y, created_at=t))
                        if len(self.trail) > self.max_trail:
                            self.trail = self.trail[-self.max_trail:]
                    self.x, self.y = nx, ny
            if t >= self._cursor_until:
                self.visible = False
                self.label = ""
                self.vx, self.vy, self.tilt_deg = 0.0, 0.0, 0.0

        # 速度追踪 + 轻柔水平倾斜阻尼（模拟高速移动时指针随惯性微倾）
        if moving:
            inst_vx = (self.x - prev_x) / dt
            inst_vy = (self.y - prev_y) / dt
            self.vx = self.vx * 0.45 + inst_vx * 0.55
            self.vy = self.vy * 0.45 + inst_vy * 0.55
            target_tilt = max(-self.MAX_TILT_DEG, min(self.MAX_TILT_DEG, self.vx * 0.011))
            self.tilt_deg = self.tilt_deg * 0.55 + target_tilt * 0.45
        else:
            damp = max(0.0, 1.0 - dt * 14.0)
            self.vx *= damp
            self.vy *= damp
            self.tilt_deg *= damp
            if abs(self.tilt_deg) < 0.05:
                self.tilt_deg = 0.0

        # 到点触发延迟的模拟点击按压与波纹
        if self._pending_clicks:
            still_pending: List[Tuple[float, float, float]] = []
            for fire_at, cx, cy in self._pending_clicks:
                if t >= fire_at:
                    self._fire_click_visual(cx, cy, t, double_ring=True)
                else:
                    still_pending.append((fire_at, cx, cy))
            self._pending_clicks = still_pending

        # 更新按压回弹缩放比例（触达瞬间 0.78 -> 最低 0.74 -> 弹性回弹 1.04 -> 1.0）
        if self._press_started_at > 0.0:
            p_age = t - self._press_started_at
            if p_age >= self._press_duration:
                self.press_scale = 1.0
                self.pressing = False
                self._press_started_at = 0.0
            elif p_age > 0.0:
                down_end = self._press_duration * 0.36
                if p_age <= down_end:
                    self.press_scale = 0.78 - 0.04 * (p_age / max(0.01, down_end))
                    self.pressing = True
                else:
                    rebound_t = (p_age - down_end) / max(0.01, self._press_duration - down_end)
                    self.press_scale = 0.74 + 0.26 * _ease_out_back_soft(rebound_t, overshoot=1.35)
                    self.pressing = False

        if self._click_flash_at > 0.0 and (t - self._click_flash_at) >= self.CLICK_FLASH_DURATION:
            self._click_flash_at = 0.0

        self.trail = [p for p in self.trail if p.opacity(t) > 0.01]
        self.ripples = [r for r in self.ripples if r.alive(t)]
        self.annotations = [a for a in self.annotations if a.alive(t)]
        if self.subtitle and t >= self._subtitle_until:
            self.subtitle = ""

        return bool(
            self.visible
            or self.trail
            or self.ripples
            or self.annotations
            or self._pending_flatten
            or self.has_flattened_content
            or self.subtitle
            or self._pending_clicks
        )
