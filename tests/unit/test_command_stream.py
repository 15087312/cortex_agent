from modules.desktop_pet.skydive_runtime.command_stream import (
    CommandStageTiming,
    CommandStreamStateMachine,
    CommandUpdate,
    DisplayFrameFence,
    SKYDIVE_ACTION_VERBS,
    parse_ndjson_line_to_updates,
)


def test_display_frame_fence_blocks_stale_generation():
    fence = DisplayFrameFence(initial_display_id="main")
    a1 = fence.stamp_frame("main", capture_ts_ms=1000.0)
    assert a1.frame_seq == 1
    assert a1.display_generation == 1
    ok, _ = fence.validate(frame_seq=1, display_generation=1)
    assert ok is True

    a2 = fence.stamp_frame("external", capture_ts_ms=1100.0)
    assert a2.display_generation == 2
    ok2, err2 = fence.validate(frame_seq=a1.frame_seq, display_generation=a1.display_generation)
    assert ok2 is False
    assert "StaleDisplayInput" in err2


def test_state_machine_begin_delta_ready_and_timing():
    deltas = []
    executed = []
    results = []
    fence = DisplayFrameFence()
    anchor = fence.stamp_frame("main", capture_ts_ms=1000.0)

    sm = CommandStreamStateMachine(
        fence=fence,
        on_delta=lambda rec, txt: deltas.append((rec.command_id, txt)),
        on_ready=lambda rec: (executed.append((rec.action, dict(rec.payload))), (True, "ok"))[1],
        on_result=lambda res: results.append(res),
    )

    timing = CommandStageTiming(capture_ts_ms=anchor.capture_ts_ms, stt_ready_ts_ms=1020.0, send_ts_ms=1030.0)
    sm.apply(CommandUpdate(1, "c1", "begin", {"action": "type"}, frame_seq=anchor.frame_seq, display_generation=anchor.display_generation, timing=timing))
    sm.apply(CommandUpdate(1, "c1", "delta", delta_text="你"))
    sm.apply(CommandUpdate(1, "c1", "delta", delta_text="好"))
    res = sm.apply(CommandUpdate(1, "c1", "ready"))

    assert deltas == [("c1", "你"), ("c1", "好")]
    assert executed == [("type", {"action": "type", "text": "你好"})]
    assert res is not None and res.ok is True and res.status == "executed"
    assert res.timing_ms["input_prep_ms"] == 30.0
    assert res.timing_ms["stt_to_send_ms"] == 10.0


def test_state_machine_nack_and_ndjson_bridge():
    executed = []
    fence = DisplayFrameFence()
    anchor = fence.stamp_frame("main", capture_ts_ms=2000.0)

    sm = CommandStreamStateMachine(
        fence=fence,
        on_ready=lambda rec: (executed.append(rec.command_id), (True, "ok"))[1],
    )

    sm.apply(CommandUpdate(2, "c_pending", "begin", {"action": "click", "x": 10, "y": 20}, frame_seq=anchor.frame_seq, display_generation=anchor.display_generation))
    nack = sm.nack("mouse_moved_during_ai")
    assert nack["type"] == "computer.input.nack"
    assert nack["cancelled_command_ids"] == ["c_pending"]

    # Cancelled command must not execute on late ready
    assert sm.apply(CommandUpdate(2, "c_pending", "ready")) is None
    assert executed == []

    # Stale NDJSON line blocked by fence
    fence.advance_display_generation("space_switch")
    updates = parse_ndjson_line_to_updates(
        '{"action":"click","x":100,"y":200}',
        batch_seq=3,
        command_id="c_stale",
        frame_seq=anchor.frame_seq,
        display_generation=anchor.display_generation,
    )
    last_res = None
    for u in updates:
        last_res = sm.apply(u) or last_res
    assert last_res is not None and last_res.status == "stale_display"
    assert "StaleDisplayInput" in last_res.error
    assert len(SKYDIVE_ACTION_VERBS) == 17
