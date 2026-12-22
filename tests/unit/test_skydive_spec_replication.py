"""对照《Skydive 自测记录与复刻规格》新增能力的单元测试。"""
from __future__ import annotations

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from frontend.virtual_cursor import VirtualCursorEngine
from modules.desktop_pet.skydive_runtime.action_sync import (
    ActionTimingRecorder,
    ActionTimingSample,
    is_state_changing_action,
    wait_for_fresh_frame_after_action,
    wait_for_text_settled,
)
from modules.desktop_pet.skydive_runtime.takeover import HeldInputLedger


def test_state_changing_action_classification():
    assert is_state_changing_action("open_app", {"app": "Notes"}) is True
    assert is_state_changing_action("hotkey", {"keys": "cmd+space"}) is True
    assert is_state_changing_action("press", {"key": "escape"}) is True
    assert is_state_changing_action("press", {"key": "a"}) is False
    assert is_state_changing_action("type_text", {"text": "hello\nworld"}) is True
    assert is_state_changing_action("type_text", {"text": "hi"}) is False
    assert is_state_changing_action("click", {"label": "文件菜单"}) is True
    assert is_state_changing_action("click", {"label": "普通空白"}) is False


def test_wait_for_fresh_frame_and_text_settled():
    now = [100.0]

    def clock():
        return now[0]

    def sleep_fn(dt):
        now[0] += dt

    # 模拟前 2 帧未变化，第 3 帧出现画面变化
    seq = iter([10, 10, 25])
    res = wait_for_fresh_frame_after_action(
        lambda: next(seq),
        lambda a, b: abs(b - a),
        10,
        started_at=100.0,
        change_threshold=5.0,
        timeout_s=0.5,
        poll_interval_s=0.05,
        clock=clock,
        sleep_fn=sleep_fn,
    )
    assert res.changed is True
    assert res.timed_out is False
    assert res.polls == 3
    assert res.frame == 25

    # 模拟长文本逐步出现后再连续 2 帧稳定
    now[0] = 200.0
    text_frames = iter([1, 2, 4, 4, 4])
    settled = wait_for_text_settled(
        lambda: next(text_frames),
        lambda a, b: abs(b - a),
        0,
        settle_threshold=0.2,
        stable_polls_required=2,
        timeout_s=2.0,
        poll_interval_s=0.1,
        clock=clock,
        sleep_fn=sleep_fn,
    )
    assert settled["settled"] is True
    assert settled["frame"] == 4


def test_timing_recorder_stats():
    rec = ActionTimingRecorder()
    for d in (0.40, 0.57, 0.30, 0.34, 0.38, 0.28, 0.28, 0.54, 0.33, 0.28):
        rec.record(
            ActionTimingSample(
                action_kind="click_menu",
                started_at=10.0,
                ack_at=10.05,
                first_change_at=10.0 + d,
            )
        )
    s = rec.summarize("click_menu")["click_menu"]
    assert s["count"] == 10
    assert s["timeout_rate"] == 0.0
    assert 0.32 <= s["first_change_median_s"] <= 0.34
    assert s["first_change_p95_s"] is not None


def test_overlay_stroke_and_partial_eraser():
    eng = VirtualCursorEngine()
    # 青色曲线 + 文字，再用局部橡皮擦除曲线，保留远端标记
    eng.apply_command(
        {
            "kind": "stroke",
            "ttl_ms": 5000,
            "payload": {
                "points": [[100, 100], [120, 110], [140, 120]],
                "color": "#22d3ee",
                "stroke_width": 3.5,
                "display_id": 1,
            },
        },
        now=1.0,
    )
    eng.apply_command(
        {
            "kind": "label",
            "ttl_ms": 5000,
            "payload": {"x": 400, "y": 400, "label": "远端标签", "color": "#22d3ee", "display_id": 1},
        },
        now=1.0,
    )
    assert len(eng.annotations) == 2

    # 局部橡皮擦掉 (120, 110) 附近半径 25 的青色曲线，但不能误擦 (400, 400) 的标签
    eng.apply_command(
        {"kind": "erase", "payload": {"x": 120, "y": 110, "radius": 25, "display_id": 1}},
        now=1.1,
    )
    assert len(eng.annotations) == 1
    assert eng.annotations[0].label == "远端标签"


def test_held_input_ledger_and_pointer_nack():
    ledger = HeldInputLedger()
    ledger.press_button("left")
    ledger.press_modifier("command")
    assert ledger.has_held_inputs() is True

    nack = ledger.build_pointer_nack(reason="user_moved_pointer", auto_release=True)
    assert nack["status"] == "pointer_nack"
    assert nack["interrupted"] is True
    assert "left" in nack["released_buttons"]
    assert "command" in nack["released_modifiers"]
    assert ledger.has_held_inputs() is False
