"""Skydive PyQt6 覆盖层的纯逻辑测试：SSE 解析、API Key 解析、坐标映射、无限持久批注底图压平与平滑曲线。"""
from __future__ import annotations

import pytest

from frontend import skydive_overlay as overlay
from frontend.virtual_cursor import (
    POINTER_MODE_SPEED,
    VirtualCursorEngine,
    _safe_hex_color,
    smooth_polyline_segments,
)


def test_parse_sse_line_accepts_only_json_objects():
    assert overlay._parse_sse_line(b'data: {"kind":"circle","payload":{"x":1,"y":2}}\n') == {
        "kind": "circle",
        "payload": {"x": 1, "y": 2},
    }
    assert overlay._parse_sse_line(b'data:{"kind":"hide"}\n') == {"kind": "hide"}
    assert overlay._parse_sse_line(b"event: ping\n") is None
    assert overlay._parse_sse_line(b"data: not-json\n") is None
    assert overlay._parse_sse_line(b"data: [1,2,3]\n") is None
    assert overlay._parse_sse_line(b"") is None


def test_resolve_local_api_key_prefers_env_then_settings(monkeypatch):
    from config.settings import settings

    monkeypatch.setenv("SIMPLE_API_KEY", "env-key")
    assert overlay._resolve_local_api_key() == "env-key"

    monkeypatch.delenv("SIMPLE_API_KEY", raising=False)
    monkeypatch.setattr(settings, "SIMPLE_API_KEY", "settings-key")
    assert overlay._resolve_local_api_key() == "settings-key"


class _Geo:
    def x(self):
        return 100

    def y(self):
        return 50

    def width(self):
        return 800

    def height(self):
        return 600


class _GeometryStub:
    def geometry(self):
        return _Geo()


@pytest.mark.skipif(not overlay._QT_AVAILABLE, reason="PyQt6 不可用")
def test_normalize_image_coords_maps_to_screen_without_mutating_input():
    command = {
        "kind": "circle",
        "payload": {
            "x": 400,
            "y": 300,
            "end_x": 200,
            "end_y": 100,
            "image_size": [800, 600],
            "coord_space": "image",
        },
    }
    out = overlay.SkydiveOverlayWindow._normalize_command_coords(_GeometryStub(), command)

    assert out["payload"]["x"] == 500.0
    assert out["payload"]["y"] == 350.0
    assert out["payload"]["end_x"] == 300.0
    assert out["payload"]["end_y"] == 150.0
    assert out["payload"]["coord_space"] == "screen"
    # 指令对象必须保持原样，避免复用事件时被二次映射
    assert command["payload"]["coord_space"] == "image"
    assert command["payload"]["x"] == 400


def test_persistent_strokes_unlimited_and_flatten_to_backing():
    engine = VirtualCursorEngine(flatten_threshold=8)
    for i in range(60):
        engine.apply_command({
            "kind": "stroke",
            "payload": {
                "points": [[i * 2.0, 10.0], [i * 2.0 + 4.0, 20.0], [i * 2.0 + 8.0, 15.0]],
                "persistent": True,
                "stroke_mode": "highlighter" if i % 5 == 0 else "pen",
            },
        }, now=1.0)

    # 总数不受旧的 32 条上限截断，全部保留
    assert engine.total_annotation_count() == 60
    assert len(engine.annotations) == 8
    flushed = engine.pop_flatten_queue()
    assert len(flushed) == 52
    assert engine.has_flattened_content is True

    # 很长时间后 tick，持久批注仍然存活不淡出
    assert engine.tick(now=999.0) is True
    assert engine.total_annotation_count() == 60

    # 撤销优先移除活跃层，再移除底图层并置 backing_dirty=True
    assert engine.undo_last_annotation() is not None
    for _ in range(8):
        engine.undo_last_annotation()
    assert engine.backing_dirty is True
    assert engine.total_annotation_count() == 51

    # clear_annotations 只清批注，不隐藏虚拟光标和字幕
    engine.move_to(100, 100, now=1000.0)
    engine.set_subtitle("仍在观察", now=1000.0)
    engine.apply_command({"kind": "clear_annotations"}, now=1000.0)
    assert engine.total_annotation_count() == 0
    assert engine.visible is True
    assert engine.subtitle == "仍在观察"


def test_erase_at_removes_flattened_stroke_and_marks_dirty():
    engine = VirtualCursorEngine(flatten_threshold=2)
    engine.add_annotation("stroke", 10, 10, points=[(10, 10), (50, 10)], persistent=True, now=1.0)
    engine.flush_all_persistent_to_flatten()
    assert engine.backing_dirty is False

    removed = engine.erase_at(30, 10, radius=10)
    assert removed == 1
    assert engine.backing_dirty is True
    assert engine.total_annotation_count() == 0


def test_smooth_polyline_segments_and_color_and_pointer_mode():
    segs = smooth_polyline_segments([(0, 0), (10, 10), (20, 0), (30, 10)])
    assert len(segs) == 3
    assert segs[-1][1] == (30.0, 10.0)
    assert smooth_polyline_segments([(0, 0)]) == []

    # 纯黑防 NaN 回退为深炭色，非法色回退默认青色
    assert _safe_hex_color("#000000") == "#0f172a"
    assert _safe_hex_color("#000") == "#0f172a"
    assert _safe_hex_color("not-a-color") == "#38bdf8"

    # 速度优先模式下 move_to 无动画延迟直接落点
    engine = VirtualCursorEngine(pointer_mode=POINTER_MODE_SPEED)
    engine.move_to(10, 10, now=1.0)
    engine.move_to(300, 200, duration=0.4, now=1.1)
    assert (engine.x, engine.y) == (300.0, 200.0)


def test_regression_audit_fixes_cursor():
    # Bug 1a: 空批注时 clear_annotations 不应无谓置 backing_dirty=True
    e = VirtualCursorEngine()
    assert e.backing_dirty is False
    e.clear_annotations()
    assert e.backing_dirty is False

    # Bug 1d: 矩形批注内部与边缘均可被橡皮擦命中
    e.add_annotation("rect", 100, 100, width=200, height=120, persistent=True, now=1.0)
    assert e.erase_at(200, 160, radius=10) == 1
    assert e.total_annotation_count() == 0

    # Bug 1g: move_to 直接防御 NaN/Inf 坐标
    e.move_to(50, 60, now=1.0)
    e.move_to(float("nan"), float("inf"), now=1.1)
    assert (e.x, e.y) == (50.0, 60.0)

    # Bug 1b: 持久荧光笔 opacity 返回 0.42 而非 1.0
    hl = e.add_annotation("stroke", 0, 0, points=[(0, 0), (10, 10)], stroke_mode="highlighter", persistent=True, now=1.0)
    assert abs(hl.opacity(999.0) - 0.42) < 1e-6

    # 红队回归: add_annotation 直接传入含 NaN 坐标的笔迹时应自动过滤，确保可被橡皮擦除
    e.add_annotation("stroke", 0, 0, points=[(float("nan"), 1.0), (10.0, 2.0), (20.0, 2.0)], persistent=True, now=1.0)
    assert e.erase_at(15.0, 2.0, radius=10.0) == 1
