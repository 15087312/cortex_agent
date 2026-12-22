"""Skydive PyQt6 覆盖层的纯逻辑测试：SSE 解析、API Key 解析、图像坐标到多屏坐标映射。"""
from __future__ import annotations

import pytest

from frontend import skydive_overlay as overlay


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
