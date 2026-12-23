"""Skydive 真实边界非 Mock 集成契约测试（对应 docs/CONVENTIONS.md §4.2）。

覆盖三条曾反复因过度 Mock 漏检的核心边界链路：
1. 真实 WindowDetector 原生返回格式 (title, app, identity) 串通 _default_capture / PrivacyGuard / CoordinateMapper / authorize_and_dispatch。
2. 真实 RealtimeVoicePipeline.feed_audio() 工作线程 → StreamingASR 同步 partial/final 回调 → SkydiveVoiceBridge → SkydiveOrchestrator（防自锁、防丢指令）。
3. 真实 FastAPI WebSocket `/stream/pet/skydive/ws` + SIMPLE_API_KEY 鉴权与规划期间并发 pause/stop 取消（防队头阻塞）。
"""
from __future__ import annotations

import asyncio
import sys
import time
import types
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from starlette.websockets import WebSocketDisconnect


@pytest.mark.asyncio
async def test_window_detector_native_contract_flows_through_privacy_coords_and_executor(monkeypatch):
    from modules.desktop_pet.skydive_runtime import coords as coords_mod
    from modules.desktop_pet.skydive_runtime import primitives as prim_mod
    from modules.desktop_pet.skydive_runtime import vision_stream as vs_mod
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.planner import PlanStep
    from modules.desktop_pet.skydive_runtime.privacy import PrivacyAndRiskGuard
    from modules.desktop_pet.skydive_runtime.scheduler import ExecutionResult
    from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
    from modules.desktop_pet.window_detector import WindowDetector

    state = {
        "owner": "Google Chrome",
        "title": "GitHub - Google Chrome",
        "pid": 4242,
        "bundle": "com.google.Chrome",
    }

    fake_quartz = types.SimpleNamespace(
        CGWindowListCopyWindowInfo=lambda *_a, **_kw: [
            {
                "kCGWindowLayer": 0,
                "kCGWindowOwnerName": state["owner"],
                "kCGWindowName": state["title"],
                "kCGWindowOwnerPID": state["pid"],
            }
        ],
        kCGNullWindowID=0,
        kCGWindowListOptionOnScreenOnly=1,
        CGMainDisplayID=lambda: 1,
        CGDisplayPixelsWide=lambda _d: 800,
        CGDisplayPixelsHigh=lambda _d: 600,
        CGDisplayBounds=lambda _d: types.SimpleNamespace(
            origin=types.SimpleNamespace(x=0.0, y=0.0),
            size=types.SimpleNamespace(width=800.0, height=600.0),
        ),
    )

    class _FakeRunningApp:
        @staticmethod
        def runningApplicationWithProcessIdentifier_(_pid: int):
            return types.SimpleNamespace(
                bundleIdentifier=lambda: state["bundle"],
                executableURL=lambda: None,
            )

    fake_appkit = types.SimpleNamespace(NSRunningApplication=_FakeRunningApp)
    monkeypatch.setitem(sys.modules, "Quartz", fake_quartz)
    monkeypatch.setitem(sys.modules, "AppKit", fake_appkit)
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr(prim_mod, "_grab_screen_image", lambda: Image.new("RGB", (800, 600), (20, 40, 60)))
    monkeypatch.setattr(
        coords_mod,
        "detect_primary_desktop_rect",
        lambda: coords_mod.DesktopRect(x=0, y=0, width=800, height=600),
    )

    # 先验证真实 WindowDetector 原生返回顺序确为 (title, app, identity)
    wd = WindowDetector()
    assert wd.get_active_window_with_identity() == (
        "GitHub - Google Chrome",
        "Google Chrome",
        "com.google.Chrome",
    )

    sess = SkydiveSession(
        goal="点击授权区域内按钮",
        mode=ControlMode.DRIVE,
        allowed_apps=["Google Chrome"],
        allowed_region=(100, 50, 500, 350),
    )
    buf = SessionFrameBuffer()
    vision = vs_mod.DualPathVisionStream(
        buf,
        capture_fn=vs_mod._default_capture,
        privacy_guard=PrivacyAndRiskGuard(
            allowed_apps=sess.allowed_apps,
            allowed_region=sess.allowed_region,
        ),
    )

    captured_calls = []

    class _SinkPhysical:
        async def execute(self, item, **_kwargs):
            captured_calls.append(item)
            return ExecutionResult(ok=True, status="executed", executor="sink", message="ok")

    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=vision,
        physical_executor=_SinkPhysical(),
        post_action_wait_s=0.0,
    )
    try:
        # 1) 真实 Chrome 窗口通过白名单 + region_offset 正确映射坐标
        af = await orch.vision.capture_action_frame()
        assert af is not None
        assert af.window[:3] == ("Google Chrome", "GitHub - Google Chrome", "com.google.Chrome")
        assert af.region_offset == (100, 50)

        step = PlanStep(tier="fast", action="click", params={"x": 200, "y": 150}, reason="target")
        res = await orch.authorize_and_dispatch(step, af, sess.generation, auto_execute=True)
        assert res["ok"] is True
        assert len(captured_calls) == 1
        meta = captured_calls[0].metadata
        assert (meta["screen_x"], meta["screen_y"]) == (300, 200)

        # 2) 标题伪装成 "Google Chrome" 的 TextEdit 窗口必须被隐私守卫拦截
        state["owner"] = "TextEdit"
        state["title"] = "Google Chrome - secret.txt"
        state["pid"] = 9999
        state["bundle"] = "com.apple.TextEdit"
        blocked_af = await orch.vision.capture_action_frame()
        assert blocked_af is None
        assert orch.vision.last_blocked_verdict is not None
        assert orch.vision.last_blocked_verdict.allowed is False
    finally:
        orch.stop("cleanup")


@pytest.mark.asyncio
async def test_feed_audio_worker_thread_routes_to_skydive_without_deadlock(monkeypatch):
    from infra import voiceprint_gate as vp_mod
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.planner import PlanStep
    from modules.desktop_pet.skydive_runtime.session import (
        ControlMode,
        SkydiveSession,
        get_session_manager,
    )
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream
    from modules.desktop_pet.voice.pipeline import RealtimeVoicePipeline

    mgr = get_session_manager()
    sess = SkydiveSession(goal="", mode=ControlMode.GUIDE)
    buf = SessionFrameBuffer()
    vision = DualPathVisionStream(
        buf,
        capture_fn=lambda: (Image.new("RGB", (320, 200), (15, 25, 35)), ("Google Chrome", "Docs", "com.google.Chrome")),
    )
    planned_goals = []

    class _StubPlanner:
        def can_stream_fast_actions(self, **_kwargs):
            return False

        async def plan_next(self, *, goal, **_kwargs):
            planned_goals.append(goal)
            return PlanStep(tier="fast", action="done", params={}, reason="已收到语音指令")

    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=vision,
        planner=_StubPlanner(),
        streaming_dispatch=False,
        enable_initial_plan=False,
        post_action_wait_s=0.0,
    )
    orch.start()
    mgr.register_orchestrator(orch)

    ws_events = []
    pipe = RealtimeVoicePipeline(sample_rate=16000, language="zh")
    vad_flags = iter([True, False])
    monkeypatch.setattr(pipe._vad, "is_speech", lambda _chunk: next(vad_flags))
    monkeypatch.setattr(pipe._turn_manager, "check_silence", lambda: True)
    monkeypatch.setattr(pipe._asr, "_transcribe_chunk", lambda _pcm: "请帮我指出登录按钮")
    monkeypatch.setattr(
        vp_mod,
        "evaluate_voiceprint",
        lambda *_a, **_kw: {"allowed": True, "is_owner": True, "speaker": "owner", "similarity": 0.95},
    )

    try:
        pipe.start(ws_send=ws_events.append)
        # 强制首次 speech chunk 立即触发同步 _on_partial（验证 RLock 不自锁）
        pipe._asr.SEGMENT_INTERVAL = 0.0
        pipe._asr._last_partial_time = 0.0

        pcm_chunk = b"\x01\x02" * 1600
        # 模拟 ws_handler.py 在工作线程中调用 feed_audio()
        await asyncio.wait_for(asyncio.to_thread(pipe.feed_audio, pcm_chunk), timeout=3.0)
        await asyncio.wait_for(asyncio.to_thread(pipe.feed_audio, b"\x00\x00" * 1600), timeout=3.0)

        deadline = time.monotonic() + 3.0
        while not planned_goals and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

        assert any(ev.get("partial_text") == "请帮我指出登录按钮" for ev in ws_events)
        assert any(ev.get("routed_to") == "skydive" for ev in ws_events)
        assert planned_goals and "请帮我指出登录按钮" in planned_goals[0]
    finally:
        pipe.stop()
        orch.stop("cleanup")
        mgr.unregister_orchestrator(orch)


def test_real_ws_simple_api_key_auth_and_concurrent_pause_stop(monkeypatch):
    from config.settings import settings
    from modules.desktop_pet import skydive_api
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.planner import PlanStep
    from modules.desktop_pet.skydive_runtime.session import (
        ControlMode,
        SkydiveSession,
        get_session_manager,
    )
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    secret = "skydive-ws-integration-key-12345"
    monkeypatch.setattr(settings, "SIMPLE_API_KEY", secret)
    monkeypatch.setattr(settings, "AUTH_FAIL_CLOSED", True)
    monkeypatch.setattr(skydive_api, "_check_v2_access", lambda require_vision_key=True: None)

    app = FastAPI()
    app.include_router(skydive_api.router, prefix="/stream/pet")
    client = TestClient(app)

    # 1) 缺失 API Key → 1008 拒绝
    with pytest.raises(WebSocketDisconnect) as exc_missing:
        with client.websocket_connect("/stream/pet/skydive/ws"):
            pass
    assert exc_missing.value.code == 1008

    # 2) 错误 API Key → 1008 拒绝
    with pytest.raises(WebSocketDisconnect) as exc_bad:
        with client.websocket_connect("/stream/pet/skydive/ws?api_key=wrong-key"):
            pass
    assert exc_bad.value.code == 1008

    # 3) 合法 Key 建连后，在途慢规划不得阻塞 pause/stop 并发取消
    mgr = get_session_manager()
    sess = SkydiveSession(goal="初始目标", mode=ControlMode.GUIDE)
    buf = SessionFrameBuffer()
    vision = DualPathVisionStream(
        buf,
        capture_fn=lambda: (Image.new("RGB", (320, 200), (10, 20, 30)), ("Google Chrome", "Docs", "com.google.Chrome")),
    )
    cancelled_flag = {"hit": False}
    started_flag = {"hit": False}

    class _SlowPlanner:
        def can_stream_fast_actions(self, **_kwargs):
            return False

        async def plan_next(self, **_kwargs):
            started_flag["hit"] = True
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                cancelled_flag["hit"] = True
                raise
            return PlanStep(tier="fast", action="done", params={}, reason="too late")

    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=vision,
        planner=_SlowPlanner(),
        streaming_dispatch=False,
        enable_initial_plan=False,
        post_action_wait_s=0.0,
    )
    mgr.register_orchestrator(orch)
    try:
        with client.websocket_connect(f"/stream/pet/skydive/ws?api_key={secret}") as ws:
            conn_msg = ws.receive_json()
            assert conn_msg["event"] == "connected"
            assert conn_msg["active"] is True

            ws.send_json({"cmd": "instruction", "text": "点击确定按钮", "auto_execute": True})
            t0 = time.monotonic()
            # 等规划进入在途状态（上限 0.8s）
            while not started_flag["hit"] and time.monotonic() - t0 < 0.8:
                time.sleep(0.02)

            ws.send_json({"cmd": "pause"})
            paused_ev = None
            while time.monotonic() - t0 < 1.5:
                msg = ws.receive_json()
                if msg.get("event") == "paused":
                    paused_ev = msg
                    break
            assert paused_ev is not None and paused_ev["ok"] is True
            assert orch.session.is_paused is True

            ws.send_json({"cmd": "stop"})
            stopped_ev = None
            while time.monotonic() - t0 < 2.0:
                msg = ws.receive_json()
                if msg.get("event") == "stopped":
                    stopped_ev = msg
                    break
            assert stopped_ev is not None and stopped_ev["ok"] is True
            assert orch.session.is_stopped is True
            deadline = time.monotonic() + 0.8
            while not cancelled_flag["hit"] and time.monotonic() < deadline:
                time.sleep(0.02)
            assert (time.monotonic() - t0) < 2.0
            assert started_flag["hit"] is True
            assert cancelled_flag["hit"] is True
    finally:
        orch.stop("cleanup")
        mgr.unregister_orchestrator(orch)
