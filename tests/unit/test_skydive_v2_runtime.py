"""Skydive 2.0 四阶段全量验收测试。

覆盖：
- 第一阶段：会话世代号防旧动作(打断后旧动作=0)、引导模式0次移动真实鼠标、
  用户键鼠接管(<=100ms + 区分 AI 移动)、语音桥接(分流/全链路打断/partial禁止物理点击)、
  60FPS 虚拟鼠标与多屏坐标映射；
- 第二阶段：dsh-see-now 64×36 HSV 关键帧(静止0请求 + 桌宠区域掩码排除 + 变化积分)、
  多帧差异化面积拼图(allow_coordinates=False)、双路视觉与主动盯屏、内存短期记忆回溯；
- 第三阶段：本地即时命令(<=150ms 跳过大模型)、三级快慢协作规划、执行后验证与死循环纠错；
- 第四阶段：macOS/Windows 后台无障碍控件操作(不移动物理鼠标)、浏览器后台执行、
  应用级隐私/区域范围/高风险二次确认、Skydive 2.0 API 集成。
"""
from __future__ import annotations

import asyncio
import json
import time
import wave
from array import array
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from starlette.websockets import WebSocketDisconnect

from frontend.virtual_cursor import ScreenRect, VirtualCursorEngine, map_image_to_screen
from modules.desktop_pet.skydive_runtime.executors import (
    PhysicalExecutor,
)
from modules.desktop_pet.skydive_runtime.fast_path import parse_fast_command
from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
from modules.desktop_pet.skydive_runtime.keyframes import KeyframeSelector
from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
from modules.desktop_pet.skydive_runtime.planner import HybridPlanner
from modules.desktop_pet.skydive_runtime.privacy import PrivacyAndRiskGuard
from modules.desktop_pet.skydive_runtime.scheduler import (
    ActionScheduler,
    ExecutionResult,
    ScheduledAction,
)
from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
from modules.desktop_pet.skydive_runtime.storyboard import StoryboardInput, build_storyboard_sheet
from modules.desktop_pet.skydive_runtime.takeover import UserTakeoverMonitor
from modules.desktop_pet.skydive_runtime.verifier import ActionVerifier
from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream, WatchConfig
from modules.desktop_pet.skydive_runtime.voice_bridge import SkydiveVoiceBridge


def _solid_image(color: tuple[int, int, int], size: tuple[int, int] = (640, 360)) -> Image.Image:
    return Image.new("RGB", size, color)


def _write_audible_wav(path, seconds: float = 0.4, rate: int = 22050, amplitude: int = 3000) -> str:
    """生成真实可听 WAV，供 TTS 结论层断言使用（不能只伪造一个文件路径）。"""
    frames = int(rate * seconds)
    samples = [amplitude if i % 2 else -amplitude for i in range(frames)]
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(array("h", samples).tobytes())
    return str(path)


@pytest.fixture(autouse=True)
def _clean_skydive_global_state():
    """每个用例前后清空全局会话/排除区，避免失败用例把状态泄漏给后续用例。"""
    from modules.desktop_pet.skydive_runtime.session import get_session_manager

    mgr = get_session_manager()
    mgr.stop_current("test_setup")
    mgr.set_exclude_regions("pet_widget", [])
    yield
    mgr.stop_current("test_cleanup")
    mgr.set_exclude_regions("pet_widget", [])


# ═════════════════════════════════════════════════════════════════════════════
# 第一阶段：会话调度、打断旧动作=0、引导模式0物理鼠标、键鼠接管、语音桥接、虚拟鼠标
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_interrupt_cancels_stale_actions_zero_executed():
    sess = SkydiveSession(goal="打开浏览器", mode=ControlMode.DRIVE)
    executed = []

    async def runner(item: ScheduledAction) -> ExecutionResult:
        executed.append(item.action)
        return ExecutionResult(ok=True, status="executed", executor="physical")

    scheduler = ActionScheduler(sess, runner)
    old_gen = sess.generation
    old_action = ScheduledAction(action="click", params={"x": 100, "y": 100}, generation=old_gen, requires_physical=True)
    assert scheduler.enqueue(old_action) is True

    # 用户插话改目标 → 递增世代号并清空队列，旧动作必须 0 次执行
    sess.set_goal("算了，打开 PyCharm")
    res = await scheduler.execute_one(old_action)
    assert res.status == "cancelled"
    assert executed == []


@pytest.mark.asyncio
async def test_guide_mode_never_moves_physical_mouse():
    sess = SkydiveSession(goal="指出保存按钮", mode=ControlMode.GUIDE)
    physical_called = []
    overlay_q = sess.subscribe_overlay()

    async def runner(item: ScheduledAction) -> ExecutionResult:
        physical_called.append(item)
        return ExecutionResult(ok=True, status="executed", executor="physical")

    scheduler = ActionScheduler(sess, runner)
    res = await scheduler.execute_one(
        ScheduledAction(
            action="click",
            params={"x": 320, "y": 180},
            generation=sess.generation,
            reason="保存按钮在这里",
            requires_physical=False,
        )
    )
    assert res.ok is True
    assert res.executor == "overlay_guide"
    assert physical_called == []
    # 发射了虚拟光标与圆圈标注指令
    cmds = []
    while not overlay_q.empty():
        cmds.append(overlay_q.get_nowait()["kind"])
    assert "cursor_move" in cmds and "circle" in cmds


def test_user_takeover_monitor_distinguishes_ai_vs_user_within_100ms():
    """2026-12-24 永久移除鼠标/任意按键自动接管后：仅按 Esc 触发暂停，且 AI 键盘动作期不自触发。"""
    pos = [100, 100]
    esc_down = [False]
    released = []
    takeovers = []

    mon = UserTakeoverMonitor(
        on_takeover=takeovers.append,
        poll_interval=0.02,
        move_threshold_px=10.0,
        cursor_pos_fn=lambda: (pos[0], pos[1]),
        keyboard_active_fn=lambda: True,  # 即使传入旧全键盘回调返回 True，也绝不再自动暂停
        esc_pressed_fn=lambda: esc_down[0],
        release_fn=lambda: released.append(True),
    )
    assert mon.poll_once() is None

    # 鼠标大幅移动 + 任意非 Esc 键盘活跃 → 永久不再触发自动暂停
    pos[0], pos[1] = 880, 620
    assert mon.poll_once() is None
    assert takeovers == []

    # AI 自己执行 press("esc")（在 is_keyboard_action=True guard 内）→ 不得误触发自暂停
    with mon.ai_action_guard(is_keyboard_action=True, grace_seconds=0.0):
        esc_down[0] = True
        assert mon.poll_once() is None
    esc_down[0] = False
    assert takeovers == []

    # 用户按下 Esc → 立即暂停并释放按键，延迟远低于 100ms
    esc_down[0] = True
    reason = mon.poll_once()
    assert reason == "esc_pressed"
    assert takeovers == ["esc_pressed"]
    assert released == [True]
    assert mon.last_takeover_latency_ms <= 100.0


def test_voice_bridge_routing_interrupt_and_partial_safety():
    interrupted = []
    tts_stopped = []
    bridge = SkydiveVoiceBridge(
        on_interrupt=interrupted.append,
        is_skydive_active=lambda: False,
        stop_tts_fn=lambda: tts_stopped.append(True),
    )

    # 非主人语音一律忽略
    r_stranger = bridge.route_utterance("打开浏览器", owner_verified=False)
    assert r_stranger.target == "ignore"

    # 普通聊天走 pet_chat，桌面控制指令走 skydive，互不重复触发
    assert bridge.route_utterance("今天天气真不错", owner_verified=True).target == "pet_chat"
    r_desktop = bridge.route_utterance("帮我打开浏览器", owner_verified=True, is_partial=False)
    assert r_desktop.target == "skydive" and r_desktop.allow_execution is True

    # 未完成语音（partial）绝不允许实际执行
    r_partial = bridge.route_utterance("帮我打开浏览器", owner_verified=True, is_partial=True)
    assert r_partial.target == "skydive" and r_partial.allow_execution is False

    # 全链路打断同步停 TTS + 通知 Skydive
    bridge.interrupt_all("user_spoke")
    assert tts_stopped == [True] and interrupted == ["user_spoke"]


def test_virtual_cursor_60fps_animation_and_multiscreen_mapping():
    vc = VirtualCursorEngine()
    vc.apply_command({"kind": "cursor_move", "payload": {"x": 100, "y": 100, "duration": 0.0}}, now=10.0)
    vc.apply_command({"kind": "cursor_move", "payload": {"x": 300, "y": 200, "duration": 0.2, "label": "点这里"}}, now=10.0)
    vc.apply_command({"kind": "cursor_click", "payload": {}}, now=10.05)
    vc.apply_command({"kind": "circle", "payload": {"x": 300, "y": 200, "radius": 30}, "ttl_ms": 1000}, now=10.0)

    # 推进中间帧（16ms 步进 ~60 FPS）
    assert vc.tick(now=10.10) is True
    assert 100.0 < vc.x < 300.0
    assert len(vc.trail) >= 1
    assert len(vc.ripples) == 1

    # 动画完成并超过 ttl 后自动淡出清理
    vc.tick(now=10.25)
    assert vc.x == pytest.approx(300.0) and vc.y == pytest.approx(200.0)
    assert vc.tick(now=16.0) is False

    # 多屏映射（副屏起点 x=1920）
    sx, sy = map_image_to_screen(640, 360, (1280, 720), ScreenRect(x=1920, y=0, width=2560, height=1440))
    assert (sx, sy) == (3200.0, 720.0)


# ═════════════════════════════════════════════════════════════════════════════
# 第二阶段：dsh-see-now HSV 关键帧、掩码排除、多帧拼图、双路视觉与主动盯屏
# ═════════════════════════════════════════════════════════════════════════════


def test_keyframe_selector_static_zero_and_pet_mask_exclusion():
    sel = KeyframeSelector(cut_threshold=0.14, integral_threshold=0.20, min_keyframe_interval_s=0.1)
    base = _solid_image((30, 40, 50))
    d0 = sel.evaluate(base, now=1.0)
    assert d0.accepted is True and d0.reason == "first_frame"

    # 连续静止画面 → 全部跳过（静止画面重复视觉请求 = 0）
    for i in range(5):
        d = sel.evaluate(base, now=1.2 + i * 0.2)
        assert d.accepted is False and d.reason == "static_skip"

    # 仅在桌宠自身区域（右下角 480..640, 220..360）剧烈变化 + 传入掩码排除 → 仍判定静止！
    pet_moved = base.copy()
    ImageDraw.Draw(pet_moved).rectangle([490, 230, 630, 350], fill=(255, 255, 255))
    d_masked = sel.evaluate(pet_moved, exclude_regions=[(480, 220, 640, 360)], now=3.0)
    assert d_masked.accepted is False and d_masked.score == pytest.approx(0.0, abs=1e-4)

    # 全屏场景切换 → 立刻触发 high 关键帧
    changed = _solid_image((230, 220, 210))
    d_cut = sel.evaluate(changed, now=3.5)
    assert d_cut.accepted is True and d_cut.tier == "high" and d_cut.reason == "scene_cut"


def test_storyboard_pack_and_forbids_coordinates():
    imgs = [
        StoryboardInput(image=_solid_image((20, 20, 20)), timestamp=100.0, tier="low", label="F1"),
        StoryboardInput(image=_solid_image((80, 120, 200)), timestamp=101.2, tier="medium", label="F2"),
        StoryboardInput(image=_solid_image((200, 80, 60)), timestamp=102.5, tier="high", label="F3"),
    ]
    sheet = build_storyboard_sheet(imgs, canvas_width=1280)
    assert sheet.frame_count == 3
    assert sheet.width <= 1280
    assert len(sheet.jpeg_bytes) > 500
    assert sheet.allow_coordinates is False  # 拼图严禁直接输出坐标


@pytest.mark.asyncio
async def test_dual_path_vision_stream_and_watch_alert():
    buf = SessionFrameBuffer(retention_seconds=60.0)
    frames = [
        (_solid_image((20, 20, 20)), ("PyCharm", "main.py")),
        (_solid_image((20, 20, 20)), ("PyCharm", "main.py")),  # 静止帧
        (_solid_image((220, 220, 220)), ("Chrome", "Docs")),   # 切窗口 + 画面突变
    ]
    idx = {"i": 0}

    def fake_capture():
        item = frames[min(idx["i"], len(frames) - 1)]
        idx["i"] += 1
        return item

    obs_events = []
    watch_events = []

    async def on_obs(sheet, bf):
        obs_events.append((sheet.allow_coordinates, bf.window))

    async def on_watch(cfg, bf, score):
        watch_events.append((cfg.goal, score))

    stream = DualPathVisionStream(
        buf,
        capture_fn=fake_capture,
        selector=KeyframeSelector(min_keyframe_interval_s=0.0),
        on_observation=on_obs,
        on_watch_trigger=on_watch,
    )
    stream.start_watch(WatchConfig(goal="编译结束提醒我", change_threshold=0.1, cooldown_s=0.0))

    await stream.poll_observation_once()  # 首帧
    await stream.poll_observation_once()  # 静止跳过
    await stream.poll_observation_once()  # 突变触发观察 + 主动盯屏提醒

    assert stream.observation_requests == 2  # 静止帧 0 模型请求
    assert all(allow_coord is False for allow_coord, _ in obs_events)
    assert len(watch_events) == 1
    assert buf.previous_window() == ("PyCharm", "main.py")

    # 精确操作通路：始终返回 allow_coordinates=True 的单帧
    af = await stream.capture_action_frame()
    assert af is not None and af.allow_coordinates is True


# ═════════════════════════════════════════════════════════════════════════════
# 第三阶段：本地即时命令(<=150ms)、快慢规划、执行验证与死循环纠错
# ═════════════════════════════════════════════════════════════════════════════


def test_fast_path_commands_under_150ms():
    cmd_stop = parse_fast_command("停")
    assert cmd_stop is not None and cmd_stop.kind == "stop" and cmd_stop.latency_ms <= 150.0
    assert parse_fast_command("别点，告诉我在哪里就行").kind == "switch_guide"
    assert parse_fast_command("把页面往下滚一点").kind == "scroll"
    assert parse_fast_command("帮我盯着这个程序，运行结束告诉我").kind == "watch"
    assert parse_fast_command("刚才闪过的报错是什么？").kind == "recall"


def test_action_verifier_detects_no_effect_and_click_loop():
    verifier = ActionVerifier(max_repeated_same_action=2, max_no_effect_streak=2)
    same_img = _solid_image((40, 40, 40))

    r1 = verifier.verify(
        action="click",
        params={"x": 200, "y": 150},
        before_image=same_img,
        after_image=same_img,
        executor="physical",
    )
    assert r1.verified is False
    assert r1.retry_strategy == "replan_deep"

    # 连续同一坐标点击无反应 → 触发死循环检测
    r2 = verifier.verify(
        action="click",
        params={"x": 202, "y": 151},
        before_image=same_img,
        after_image=same_img,
        executor="physical",
    )
    assert r2.verified is False and r2.loop_detected is True and r2.retry_strategy == "ask_user"


# ═════════════════════════════════════════════════════════════════════════════
# 第四阶段：后台控件执行、隐私与高风险确认、总控编排与 API 集成
# ═════════════════════════════════════════════════════════════════════════════


def test_privacy_guard_app_scope_region_and_high_risk():
    guard = PrivacyAndRiskGuard(allowed_apps=["PyCharm", "Chrome"], allowed_region=(0, 0, 800, 600))
    assert guard.check_window(("1Password", "Vault")).allowed is False
    assert guard.check_window(("Slack", "General")).code == "APP_OUT_OF_SCOPE"
    assert guard.check_window(("PyCharm", "ai_backend")).allowed is True
    assert guard.check_region({"x": 900, "y": 100}).code == "REGION_OUT_OF_SCOPE"

    risk = guard.assess_action_risk("click", {"x": 100, "y": 100}, reason="点击确认支付按钮")
    assert risk.allowed is True and risk.requires_confirmation is True


@pytest.mark.asyncio
async def test_orchestrator_end_to_end_background_and_high_risk_approval():
    sess = SkydiveSession(goal="", mode=ControlMode.BACKGROUND, allowed_apps=["PyCharm"])
    img_before = _solid_image((30, 30, 30))
    img_after = _solid_image((180, 180, 180))
    call_n = {"n": 0}

    def fake_capture():
        call_n["n"] += 1
        return (img_before if call_n["n"] == 1 else img_after, ("PyCharm", "Editor"))

    fast_plan = AsyncMock(
        side_effect=[
            {"action": "click", "x": 150, "y": 120, "reason": "点击运行按钮"},
            {"action": "click", "x": 160, "y": 130, "reason": "点击删除全部文件按钮"},
        ]
    )
    phys_calls = []
    phys = PhysicalExecutor(
        execute_fn=lambda f, dec, cancelled: phys_calls.append(dec.action),
    )
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=fake_capture),
        planner=HybridPlanner(fast_plan_fn=fast_plan),
        physical_executor=phys,
        post_action_wait_s=0.0,
        auto_approve_risk=False,
    )

    # 1) 普通操作：自动通过真实鼠标 PhysicalExecutor 执行且视觉验证通过
    r1 = await orch.handle_instruction("帮我点一下运行按钮")
    assert r1["status"] == "executed" and r1["executor"] == "physical"
    assert r1["verification"]["verified"] is True
    assert phys_calls == ["click"]

    # 2) 高风险删除操作：必须挂起等待二次确认
    r2 = await orch.handle_instruction("删掉那些临时文件")
    assert r2["status"] == "waiting_approval" and r2["approval"]

    # 3) 立即语音喊停 → 会话关闭，旧确认令牌失效
    r_stop = await orch.handle_instruction("停")
    assert r_stop["status"] == "stopped" and r_stop["fast_path"] is True
    r_late = await orch.approve_pending(r2["approval"])
    assert r_late["status"] == "rejected"


def test_skydive_v2_api_lifecycle_and_overlay_push(monkeypatch):
    from types import SimpleNamespace
    from config.settings import settings
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.desktop_pet.pet_engine import PetEngine
    from modules.desktop_pet.skydive_api import router as skydive_router
    from modules.desktop_pet.skydive_runtime.session import get_session_manager

    engine = SimpleNamespace(enabled=True, config={"tools_enabled": True})
    monkeypatch.setattr(PetEngine, "get_instance", lambda: engine)
    monkeypatch.setattr(settings, "VISION_API_KEY", "test-only")
    monkeypatch.setattr(settings, "SIMPLE_API_KEY", "skydive-ws-secret")
    monkeypatch.setattr(ToolRegistry, "is_tool_enabled", lambda name: True)

    app = FastAPI()
    app.include_router(skydive_router, prefix="/stream/pet")
    client = TestClient(app)

    # P0-01：桌宠禁用时 V2 启动必须被拦截返回 409
    engine.enabled = False
    r_denied = client.post(
        "/stream/pet/skydive/v2/session/start",
        json={"goal": "指引设置按钮", "mode": "guide"},
    )
    assert r_denied.status_code == 409
    engine.enabled = True

    # 全模式开放（guide / background / drive / dry_run）；未知模式返回 422
    r_bad_mode = client.post(
        "/stream/pet/skydive/v2/session/start",
        json={"goal": "操作按钮", "mode": "unknown_mode", "auto_run_goal": False},
    )
    assert r_bad_mode.status_code == 422

    r_drive = client.post(
        "/stream/pet/skydive/v2/session/start",
        json={"goal": "打开浏览器", "mode": "drive", "auto_run_goal": False, "auto_execute": True},
    )
    assert r_drive.status_code == 200
    assert r_drive.json()["data"]["mode"] == "drive"

    # P1-02：JSON 数组形式的 allowed_region 不再报 422
    r_start = client.post(
        "/stream/pet/skydive/v2/session/start",
        json={
            "goal": "指引设置按钮",
            "mode": "guide",
            "allowed_region": [0, 0, 800, 600],
            "auto_run_goal": False,
        },
    )
    assert r_start.status_code == 200
    assert r_start.json()["data"]["mode"] == "guide"
    assert r_start.json()["data"]["allowed_region"] == [0, 0, 800, 600]

    r_status = client.get("/stream/pet/skydive/v2/session/status")
    assert r_status.status_code == 200 and r_status.json()["data"]["active"] is True

    r_mode_bg = client.post("/stream/pet/skydive/v2/session/mode", json={"mode": "background"})
    assert r_mode_bg.status_code == 200 and r_mode_bg.json()["data"]["mode"] == "background"
    r_mode_drive = client.post("/stream/pet/skydive/v2/session/mode", json={"mode": "drive"})
    assert r_mode_drive.status_code == 200 and r_mode_drive.json()["data"]["mode"] == "drive"
    r_mode_bad = client.post("/stream/pet/skydive/v2/session/mode", json={"mode": "invalid"})
    assert r_mode_bad.status_code == 422
    r_mode_ok = client.post("/stream/pet/skydive/v2/session/mode", json={"mode": "guide"})
    assert r_mode_ok.status_code == 200 and r_mode_ok.json()["data"]["mode"] == "guide"

    # P1-03：桌宠排除区域上报
    r_excl = client.post(
        "/stream/pet/skydive/v2/exclude-regions",
        json={"source": "pet_widget", "regions": [[10, 20, 310, 490]]},
    )
    assert r_excl.status_code == 200 and r_excl.json()["data"]["count"] == 1
    assert get_session_manager().get_exclude_regions() == [(10, 20, 310, 490)]
    get_session_manager().set_exclude_regions("pet_widget", [])

    overlay_queue = get_session_manager().subscribe_global_overlay()
    try:
        r_overlay = client.post(
            "/stream/pet/skydive/v2/overlay",
            json={"kind": "circle", "payload": {"x": 200, "y": 150, "radius": 24, "label": "这里"}},
        )
        assert r_overlay.status_code == 200 and r_overlay.json()["data"]["kind"] == "circle"
        # 结论层：指令必须真正投递到覆盖层订阅队列，而不只是回显 HTTP 响应。
        delivered = overlay_queue.get_nowait()
        assert delivered["kind"] == "circle"
        assert delivered["payload"] == {"x": 200, "y": 150, "radius": 24, "label": "这里"}
        assert delivered["generation"] >= 1
    finally:
        get_session_manager().unsubscribe_global_overlay(overlay_queue)

    r_pause = client.post("/stream/pet/skydive/v2/session/pause", json={"reason": "test"})
    assert r_pause.status_code == 200 and r_pause.json()["data"]["paused"] is True

    # P0-07 + P0-08：未携带 API Key 的 WebSocket 必须被拒绝；携带后正常建连、接收事件并通过 WS stop 彻底停机
    with pytest.raises(WebSocketDisconnect) as ws_rejected:
        with client.websocket_connect("/stream/pet/skydive/ws"):
            pass
    assert ws_rejected.value.code == 1008
    assert ws_rejected.value.reason == "Unauthorized"

    with client.websocket_connect("/stream/pet/skydive/ws?api_key=skydive-ws-secret") as ws:
        hello = ws.receive_json()
        assert hello["event"] == "connected" and hello["active"] is True
        ws.send_json({"cmd": "ping"})
        assert ws.receive_json()["event"] == "pong"
        ws.send_json({"cmd": "stop"})
        got_stopped = False
        for _ in range(4):
            msg = ws.receive_json()
            if msg.get("event") == "stopped":
                got_stopped = True
                break
        assert got_stopped is True

    r_after = client.get("/stream/pet/skydive/v2/session/status")
    assert r_after.status_code == 200 and r_after.json()["data"]["active"] is False


@pytest.mark.asyncio
async def test_overlay_sse_stream_delivers_broadcast_and_unsubscribes():
    """SSE 结论层：广播的 overlay 指令必须进入 /overlay/stream 生成器，断开后清理订阅。"""
    from modules.desktop_pet.skydive_api import overlay_stream
    from modules.desktop_pet.skydive_runtime.session import get_session_manager

    mgr = get_session_manager()
    before = set(mgr._global_overlay_queues)
    response = await overlay_stream()
    try:
        assert len(mgr._global_overlay_queues) == len(before) + 1
        payload = {"kind": "circle", "payload": {"x": 12, "y": 34, "radius": 20}, "ttl_ms": 1500}
        mgr.broadcast_overlay(payload)
        item = await asyncio.wait_for(response.body_iterator.__anext__(), timeout=1.0)
        assert item["event"] == "overlay"
        assert json.loads(item["data"]) == payload
    finally:
        await response.body_iterator.aclose()
    assert set(mgr._global_overlay_queues) == before


# ═════════════════════════════════════════════════════════════════════════════
# Skydive 2.1 专项集成回归（覆盖审查发现的全部 P0/P1 严重缺陷）
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_p0_02_fast_command_enter_respects_auto_execute_false():
    """P0-02：auto_execute=False 时发送「按回车」必须等待确认，调用执行器 0 次。"""
    sess = SkydiveSession(goal="", mode=ControlMode.BACKGROUND, allowed_apps=["PyCharm"])
    exec_calls = []
    phys = PhysicalExecutor(
        execute_fn=lambda f, dec, cancelled: exec_calls.append((dec.action, dec.model_dump())),
    )
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (_solid_image((30, 30, 30)), ("PyCharm", "Editor"))),
        physical_executor=phys,
        post_action_wait_s=0.0,
    )
    res = await orch.handle_instruction("按回车", owner_verified=True, auto_execute=False)
    assert res["status"] == "waiting_approval" and res["approval"]
    assert exec_calls == []


@pytest.mark.asyncio
async def test_p0_03_privacy_blocks_disallowed_window_before_buffer_and_partial():
    """P0-03：非授权应用画面绝不进入帧缓冲，也不得传给 partial 预定位规划器；标题伪造不可绕过白名单。"""
    guard = PrivacyAndRiskGuard(allowed_apps=["PyCharm"])
    # 标题包含 PyCharm 但实际应用是 NotAllowed，必须被拦截
    assert guard.check_window(("NotAllowed", "PyCharm - secret.txt")).allowed is False
    assert guard.check_window(("PyCharm", "main.py")).allowed is True

    sess = SkydiveSession(goal="找按钮", mode=ControlMode.GUIDE, allowed_apps=["PyCharm"])
    buf = SessionFrameBuffer()
    plan_mock = AsyncMock(return_value={"action": "click", "x": 50, "y": 50, "reason": "ok"})
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(
            buf,
            capture_fn=lambda: (_solid_image((100, 100, 100)), ("NotAllowed", "Secret")),
        ),
        planner=HybridPlanner(fast_plan_fn=plan_mock),
        post_action_wait_s=0.0,
    )
    dec = await orch.vision.poll_observation_once()
    assert dec.accepted is False and dec.reason == "privacy_blocked"
    assert len(buf.recent_frames(seconds=60.0)) == 0

    partial_res = await orch.handle_partial_voice("帮我找一下按钮")
    assert partial_res["status"] == "blocked"
    assert plan_mock.await_count == 0
    assert len(buf.recent_frames(seconds=60.0)) == 0


@pytest.mark.asyncio
async def test_p0_04_approve_pending_recaptures_and_rejects_window_switch():
    """P0-04：审批期间切换到非授权应用或目标变化时，必须重新取帧拦截，执行器调用 0 次。"""
    sess = SkydiveSession(goal="", mode=ControlMode.BACKGROUND, allowed_apps=["Editor"])
    current_win = [("Editor", "doc.txt")]
    exec_calls = []

    def fake_capture():
        return (_solid_image((40, 40, 40)), current_win[0])

    phys = PhysicalExecutor(
        execute_fn=lambda f, dec, cancelled: exec_calls.append((dec.action, dec.model_dump())),
    )
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=fake_capture),
        planner=HybridPlanner(fast_plan_fn=AsyncMock(return_value={"action": "click", "x": 100, "y": 100, "reason": "点按钮"})),
        physical_executor=phys,
        post_action_wait_s=0.0,
    )

    r1 = await orch.handle_instruction("点一下按钮", auto_execute=False)
    assert r1["status"] == "waiting_approval" and r1["approval"]

    # 审批期间切换到 OtherApp → 重新取帧时立即拒绝，绝不调用真实键鼠执行器
    current_win[0] = ("OtherApp", "Mail")
    r_approve = await orch.approve_pending(r1["approval"])
    assert r_approve["status"] == "blocked"
    assert exec_calls == []


@pytest.mark.asyncio
async def test_p0_05_voice_final_task_does_not_self_cancel():
    """P0-05：主人语音最终转写创建任务后，set_goal() 不得把当前语音任务自己取消。"""
    sess = SkydiveSession(goal="", mode=ControlMode.GUIDE)
    plan_mock = AsyncMock(return_value={"action": "click", "x": 320, "y": 180, "reason": "设置按钮在这里"})
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (_solid_image((20, 20, 20)), ("PyCharm", "Main"))),
        planner=HybridPlanner(fast_plan_fn=plan_mock),
        post_action_wait_s=0.0,
    )
    orch.voice._enable_real_tts = False
    route = orch.voice.handle_final("请帮我找出设置按钮", owner_verified=True)
    assert route.target == "skydive"
    assert orch._last_voice_task is not None
    result = await orch._last_voice_task
    assert orch._last_voice_task.cancelled() is False
    assert plan_mock.await_count == 1
    assert result["status"] == "executed" and result["executor"] == "overlay_guide"


@pytest.mark.asyncio
async def test_p0_06_realtime_voice_pipeline_wiring_and_no_double_route(monkeypatch):
    """P0-06：RealtimeVoicePipeline 接通 Skydive 2.0：低延迟参数注入/恢复、语音独占分流与打断同步。"""
    from modules.desktop_pet.voice.pipeline import RealtimeVoicePipeline

    published_events = []
    fake_bus = type("Bus", (), {"publish": lambda self, ev: published_events.append(ev)})()
    ws_sent = []

    pipe = RealtimeVoicePipeline(silence_duration=1.5)
    pipe._event_bus = fake_bus
    pipe._ws_send = ws_sent.append
    pipe._asr.SEGMENT_INTERVAL = 3.0
    pipe.start(ws_send=ws_sent.append)
    pipe._event_bus = fake_bus  # 覆盖 start() 获取的真实总线，保持测试隔离

    monkeypatch.setattr(
        "infra.voiceprint_gate.evaluate_voiceprint",
        lambda *a, **kw: {"allowed": True, "is_owner": True, "speaker": "owner", "similarity": 0.95, "role": "owner"},
    )

    sess = SkydiveSession(goal="", mode=ControlMode.GUIDE)
    plan_mock = AsyncMock(return_value={"action": "click", "x": 200, "y": 120, "reason": "运行按钮"})
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (_solid_image((20, 20, 20)), ("PyCharm", "Main"))),
        planner=HybridPlanner(fast_plan_fn=plan_mock),
        post_action_wait_s=0.0,
    )
    orch.voice._enable_real_tts = False
    orch.start(auto_run_goal=False)
    try:
        # 低延迟参数已实时注入现有语音管线
        assert pipe._asr.SEGMENT_INTERVAL == pytest.approx(0.25)
        assert pipe._turn_manager._silence_duration == pytest.approx(0.30)

        # 回调必须在构造时注册到 ASR / TurnManager；通过注册对象触发，删掉注册行测试会失败。
        assert pipe._asr._on_final == pipe._on_final
        assert pipe._asr._on_partial == pipe._on_partial
        assert pipe._turn_manager._on_interrupt == pipe._on_interrupt

        # 主人语音最终转写独占进入 Skydive，不发布 SPEECH_DETECTED 给普通桌宠聊天
        pipe._asr._on_final("帮我找到运行按钮")
        assert orch._last_voice_task is not None
        await orch._last_voice_task
        assert plan_mock.await_count == 1
        assert published_events == []
        assert any(m.get("routed_to") == "skydive" for m in ws_sent)

        # 用户语音打断同步推进 Skydive 世代号
        gen_before = sess.generation
        pipe._turn_manager._on_interrupt()
        assert sess.generation > gen_before
    finally:
        orch.stop("test_done")
        # 停止 Skydive 后自动恢复语音管线原有参数
        assert pipe._asr.SEGMENT_INTERVAL == pytest.approx(3.0)
        assert pipe._turn_manager._silence_duration == pytest.approx(1.5)
        pipe.stop()


@pytest.mark.asyncio
async def test_p0_08_and_p0_09_auto_goal_loop_and_session_stop_stops_capture():
    """P0-08 + P0-09：带目标启动自动规划执行；直接调用 session.stop() 也会立刻停止后台视觉采集。"""
    cap_count = {"n": 0}

    def fake_capture():
        cap_count["n"] += 1
        return (_solid_image((30, 30, 30)), ("PyCharm", "Main"))

    plan_mock = AsyncMock(return_value={"action": "click", "x": 640, "y": 360, "reason": "运行按钮"})
    sess = SkydiveSession(goal="找到运行按钮", mode=ControlMode.GUIDE)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=fake_capture, idle_interval_s=0.05),
        planner=HybridPlanner(fast_plan_fn=plan_mock),
        post_action_wait_s=0.0,
    )
    orch.start(auto_run_goal=True, register_global=False)
    assert orch._goal_loop_task is not None
    results = await orch._goal_loop_task
    assert plan_mock.await_count == 1
    assert results[0]["status"] == "executed"

    # 即便只调用 session.stop()，停机钩子也必须彻底停止视觉采集并清空缓冲
    sess.stop("direct_session_stop")
    await asyncio.sleep(0.02)
    count_after_stop = cap_count["n"]
    await asyncio.sleep(0.15)
    assert cap_count["n"] == count_after_stop
    assert len(buf.recent_frames(seconds=60.0)) == 0


@pytest.mark.asyncio
async def test_p1_01_p1_04_p1_05_p1_07_p1_08_coords_storyboard_takeover_and_recovery():
    """P1-01/04/05/07/08：坐标映射、多帧拼图传入深度模型、AI 期间接管检测与失败自动纠错。"""
    from modules.desktop_pet.skydive_runtime.coords import DesktopRect

    # 1) P1-01：1280×720 截图 (640, 360) 映射到 2560×1440 桌面应为 (1280, 720)
    sess = SkydiveSession(goal="指出运行按钮", mode=ControlMode.GUIDE)
    overlay_q = sess.subscribe_overlay()
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (_solid_image((20, 20, 20), (1280, 720)), ("PyCharm", "Main"))),
        planner=HybridPlanner(fast_plan_fn=AsyncMock(return_value={"action": "click", "x": 640, "y": 360, "reason": "运行"})),
        desktop_rect_fn=lambda: DesktopRect(x=0, y=0, width=2560, height=1440),
        post_action_wait_s=0.0,
    )
    res = await orch.handle_instruction("指出运行按钮")
    assert res["screen_coords"] == (1280, 720)
    emitted = []
    while not overlay_q.empty():
        emitted.append(overlay_q.get_nowait())
    move_cmd = next(c for c in emitted if c["kind"] == "cursor_move")
    assert (move_cmd["payload"]["x"], move_cmd["payload"]["y"]) == (1280, 720)

    # 2) P1-04 + P1-05：多帧拼图 JPEG 真实传入深度规划器；无深度规划器时如实标为 fast_vision_fallback
    received_ctx = {}

    async def fake_deep(jpeg, size, goal, ctx):
        received_ctx.update(ctx)
        return {"action": "done", "reason": "深度分析完成"}

    sheet = build_storyboard_sheet(
        [
            StoryboardInput(image=_solid_image((10, 10, 10)), timestamp=1.0, tier="low"),
            StoryboardInput(image=_solid_image((200, 200, 200)), timestamp=2.0, tier="high"),
        ]
    )
    p_deep = HybridPlanner(fast_plan_fn=AsyncMock(), deep_plan_fn=fake_deep)
    step_deep = await p_deep.plan_next(
        goal="帮我分析为什么刚才报错",
        action_image=_solid_image((50, 50, 50)),
        history=[],
        storyboard=sheet,
    )
    assert step_deep.tier == "deep_planner"
    assert isinstance(received_ctx.get("storyboard_jpeg"), bytes) and len(received_ctx["storyboard_jpeg"]) > 100
    assert step_deep.model_meta["storyboard_attached"] is True and step_deep.model_meta["image_count"] == 2

    p_fallback = HybridPlanner(
        fast_plan_fn=AsyncMock(return_value={"action": "done", "reason": "回退完成"}),
        deep_plan_fn=None,
    )
    step_fb = await p_fallback.plan_next(
        goal="帮我分析为什么刚才报错",
        action_image=_solid_image((50, 50, 50)),
        history=[],
    )
    assert step_fb.tier == "fast_vision_fallback"
    assert step_fb.model_meta["fallback_reason"] == "no_deep_planner_configured"

    # 3) 2026-12-24 永久移除鼠标/任意键盘自动接管：AI 鼠标操作期间大幅动鼠标或按其它键均不暂停，按 Esc 立刻暂停
    pos = [100, 100]
    esc_down = [False]
    takeovers = []
    mon = UserTakeoverMonitor(
        on_takeover=takeovers.append,
        corridor_tolerance_px=40.0,
        cursor_pos_fn=lambda: (pos[0], pos[1]),
        keyboard_active_fn=lambda: True,
        esc_pressed_fn=lambda: esc_down[0],
        release_fn=lambda: None,
    )
    mon.poll_once()
    with mon.ai_action_guard(expected_pos=(400, 100), is_keyboard_action=False):
        pos[0], pos[1] = 250, 260
        assert mon.poll_once() is None
        # AI 鼠标动作期间用户按 Esc → 0 延迟立刻暂停
        esc_down[0] = True
        assert mon.poll_once() == "esc_pressed"
    assert takeovers == ["esc_pressed"]


@pytest.mark.asyncio
async def test_p1_08_and_end_to_end_continuous_voice_scenario():
    """第 10 节连续验收场景：引导模式 0 次物理点击 → 真实鼠标执行（映射坐标）→ 盯屏 → 语音喊停。"""
    from modules.desktop_pet.skydive_runtime.coords import DesktopRect

    img_a = _solid_image((25, 25, 25), (1280, 720))
    cur_img = [img_a]
    phys_calls = []

    sess = SkydiveSession(goal="", mode=ControlMode.GUIDE, allowed_apps=["PyCharm"])
    overlay_q = sess.subscribe_overlay()
    buf = SessionFrameBuffer()
    phys = PhysicalExecutor(
        execute_fn=lambda f, dec, cancelled: phys_calls.append((dec.action, dec.model_dump())),
    )
    plan_mock = AsyncMock(
        side_effect=[
            {"action": "click", "x": 640, "y": 360, "reason": "PyCharm 运行按钮在这里"},
            {"action": "click", "x": 640, "y": 360, "reason": "点击 PyCharm 运行按钮"},
        ]
    )
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (cur_img[0], ("PyCharm", "ai_backend"))),
        planner=HybridPlanner(fast_plan_fn=plan_mock),
        physical_executor=phys,
        desktop_rect_fn=lambda: DesktopRect(x=0, y=0, width=2560, height=1440),
        post_action_wait_s=0.0,
    )

    # 1) 用户语音：帮我找到 PyCharm 的运行按钮 → 虚拟鼠标与画圈指向映射后的 (1280, 720)，0 次物理点击
    orch.voice.handle_final("帮我找到 PyCharm 的运行按钮", owner_verified=True)
    r_find = await orch._last_voice_task
    assert r_find["status"] == "executed" and r_find["executor"] == "overlay_guide"
    assert r_find["screen_coords"] == (1280, 720)
    assert phys_calls == []

    # 2) 切换真实鼠标模式并授权点击 + 盯着运行结果
    sess.set_mode(ControlMode.DRIVE)
    r_click_prop = await orch.handle_instruction("点一下运行按钮", auto_execute=False)
    assert r_click_prop["status"] == "waiting_approval"
    assert phys_calls == []
    # 审批通过后执行真实鼠标点击（接收映射后的全图坐标）
    cur_img[0] = img_a  # 审批瞬间画面未变化，允许执行
    r_exec = await orch.approve_pending(r_click_prop["approval"])
    assert r_exec["status"] == "executed" and r_exec["executor"] == "physical"
    assert phys_calls[0][1]["x"] == 640 and phys_calls[0][1]["y"] == 360

    # 启动盯屏模式
    r_watch = await orch.handle_instruction("帮我盯着运行结果，运行结束告诉我")
    assert r_watch["status"] == "watching"

    # 3) 用户喊停 → 立即停止并清空缓冲
    r_stop = await orch.handle_instruction("停")
    assert r_stop["status"] == "stopped" and sess.is_stopped is True
    assert len(buf.recent_frames(seconds=60.0)) == 0
    assert not overlay_q.empty()


# ═════════════════════════════════════════════════════════════════════════════
# Skydive 2.1.1 去伪存真集成回归（覆盖全部 B1~B6 阻断项与高危缺口）
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_b1_cross_thread_voice_to_thread_barge_in_and_stranger_partial(monkeypatch):
    """B1：真实 asyncio.to_thread 工作线程投递语音指令、THINKING 期打断与非主人 partial 拦截。"""
    from modules.desktop_pet.voice.pipeline import RealtimeVoicePipeline
    from modules.desktop_pet.voice.turn_manager import VoiceState

    pipe = RealtimeVoicePipeline(silence_duration=1.5)
    pipe._ws_send = lambda _: None
    pipe.start(ws_send=lambda _: None)

    vp_state = {"allowed": True, "is_owner": True}
    monkeypatch.setattr(
        "infra.voiceprint_gate.evaluate_voiceprint",
        lambda *a, **kw: {
            "allowed": vp_state["allowed"],
            "is_owner": vp_state["is_owner"],
            "speaker": "owner" if vp_state["allowed"] else None,
            "similarity": 0.92 if vp_state["allowed"] else 0.1,
            "role": "owner",
        },
    )

    sess = SkydiveSession(goal="", mode=ControlMode.GUIDE)
    plan_mock = AsyncMock(return_value={"action": "click", "x": 100, "y": 80, "reason": "找到按钮"})
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (_solid_image((20, 20, 20)), ("PyCharm", "Main"))),
        planner=HybridPlanner(fast_plan_fn=plan_mock),
        post_action_wait_s=0.0,
    )
    orch.voice._enable_real_tts = False
    orch.start(auto_run_goal=False)
    try:
        assert pipe._asr._on_final == pipe._on_final
        assert pipe._asr._on_partial == pipe._on_partial
        assert pipe._turn_manager._on_interrupt == pipe._on_interrupt

        # 1) 在无事件循环的工作线程（与 ws_handler asyncio.to_thread 一致）通过注册回调触发 final
        await asyncio.to_thread(pipe._asr._on_final, "帮我找一下按钮")
        assert orch._last_voice_future is not None
        res = await asyncio.wrap_future(orch._last_voice_future)
        assert res["status"] == "executed" and plan_mock.await_count == 1
        # 指令处理完且未进入 TTS 播报时，TurnManager 安全归回 IDLE，不卡死在 THINKING
        assert pipe._turn_manager.state == VoiceState.IDLE

        # 2) 在工作线程中开口打断（THINKING 状态）→ 线程安全推进 Skydive 世代号
        gen_before = sess.generation
        await asyncio.to_thread(pipe._turn_manager._on_interrupt)
        await asyncio.sleep(0.05)
        assert sess.generation > gen_before

        # 3) 旁观者（声纹不通过）说「停」通过注册的 partial 回调 → 绝不能停止会话或写入 frame_buffer
        vp_state["allowed"] = False
        vp_state["is_owner"] = False
        pipe._utterance_pcm.extend(b"\x01\x00" * 1600)
        await asyncio.to_thread(pipe._asr._on_partial, "停")
        await asyncio.sleep(0.05)
        assert sess.is_stopped is False
        assert not any(v["text"] == "停" for v in buf.summary_context().get("recent_voices", []))
    finally:
        orch.stop("test_done")
        pipe.stop()


def test_b2_and_b4_real_middleware_auth_ws_loopback_and_nonblocking_stop(monkeypatch):
    """B2 + B4：真实 api/main.py 鉴权中间件 + WS 回环/权限检查 + 慢规划期 WS stop 不阻塞。"""
    from types import SimpleNamespace
    import api.main as api_main_mod
    from api.main import app as main_app
    from config.settings import settings
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.desktop_pet.pet_engine import PetEngine
    from modules.desktop_pet.skydive_runtime.session import get_session_manager

    engine = SimpleNamespace(enabled=True, config={"tools_enabled": True})
    monkeypatch.setattr(PetEngine, "get_instance", lambda: engine)
    monkeypatch.setattr(settings, "VISION_API_KEY", "test-only")
    monkeypatch.setattr(settings, "SIMPLE_API_KEY", "real-secret-key")
    monkeypatch.setattr(api_main_mod, "_SIMPLE_API_KEY", "real-secret-key")
    monkeypatch.setattr(ToolRegistry, "is_tool_enabled", lambda name: True)

    client = TestClient(main_app)

    # B2：开启 SIMPLE_API_KEY 时，本机排除区上报免 401，但远程 XFF 必须 403；启动接口无 Key 返回 401
    r_excl_ok = client.post(
        "/stream/pet/skydive/v2/exclude-regions",
        json={"source": "pet_widget", "regions": [[-200, 10, -20, 300]]},
    )
    assert r_excl_ok.status_code == 200
    r_excl_remote = client.post(
        "/stream/pet/skydive/v2/exclude-regions",
        headers={"X-Forwarded-For": "8.8.8.8"},
        json={"source": "pet_widget", "regions": [[0, 0, 10, 10]]},
    )
    assert r_excl_remote.status_code == 403
    r_excl_bad = client.post(
        "/stream/pet/skydive/v2/exclude-regions",
        json={"source": "pet_widget", "regions": [[10, 10, 5, 5]]},
    )
    assert r_excl_bad.status_code == 422
    get_session_manager().set_exclude_regions("pet_widget", [])

    r_no_key = client.post(
        "/stream/pet/skydive/v2/session/start",
        json={"goal": "", "mode": "guide", "auto_run_goal": False},
    )
    assert r_no_key.status_code == 401

    r_with_key = client.post(
        "/stream/pet/skydive/v2/session/start",
        headers={"X-API-Key": "real-secret-key"},
        json={"goal": "", "mode": "guide", "auto_run_goal": False},
    )
    assert r_with_key.status_code == 200
    default_data = r_with_key.json()["data"]
    assert default_data["mode"] == "guide"
    assert default_data["allowed_apps"] == []
    assert default_data["allowed_region"] is None
    assert default_data["allowed_region_ratio"] is None

    # B4：远程 XFF 直连 WS 必须拒绝
    with pytest.raises(WebSocketDisconnect) as ws_remote:
        with client.websocket_connect(
            "/stream/pet/skydive/ws?api_key=real-secret-key",
            headers={"X-Forwarded-For": "8.8.8.8"},
        ):
            pass
    assert ws_remote.value.code == 1008
    assert ws_remote.value.reason == "Unauthorized"

    # B4：WS instruction 受 _check_v2_access 约束，且慢规划不阻塞同一 WS 的 stop
    orch = get_session_manager().active_orchestrator
    assert orch is not None

    async def slow_plan(*args, **kwargs):
        await asyncio.sleep(5.0)
        return {"action": "done", "reason": "late"}

    orch.vision._capture_fn = lambda: (_solid_image((20, 20, 20)), ("PyCharm", "Main"))
    orch.planner = HybridPlanner(fast_plan_fn=slow_plan)

    with client.websocket_connect("/stream/pet/skydive/ws?api_key=real-secret-key") as ws:
        assert ws.receive_json()["event"] == "connected"

        engine.enabled = False
        ws.send_json({"cmd": "instruction", "text": "找按钮"})
        err_msg = ws.receive_json()
        assert err_msg["event"] == "error" and err_msg["code"] == 409
        engine.enabled = True

        t0 = time.monotonic()
        ws.send_json({"cmd": "instruction", "text": "找按钮"})
        ws.send_json({"cmd": "stop"})
        got_stopped = False
        for _ in range(6):
            m = ws.receive_json()
            if m.get("event") == "stopped":
                got_stopped = True
                break
        assert got_stopped is True
        assert (time.monotonic() - t0) < 1.5


@pytest.mark.asyncio
async def test_b3_takeover_stops_after_trigger_and_drag_corridor_and_kb_guard():
    """Esc 暂停单次触发后自动停机、AI 键盘动作抑制自触发、鼠标位移永不误触发。"""
    pos = [100, 100]
    esc_down = [False]
    triggers = []
    mon = UserTakeoverMonitor(
        on_takeover=triggers.append,
        poll_interval=0.02,
        move_threshold_px=10.0,
        corridor_tolerance_px=40.0,
        cursor_pos_fn=lambda: (pos[0], pos[1]),
        keyboard_active_fn=lambda: True,
        esc_pressed_fn=lambda: esc_down[0],
        release_fn=lambda: None,
    )
    # 1) 鼠标拖拽/任意位移不再触发自动暂停
    mon.poll_once()
    with mon.ai_action_guard(corridor_start=(100, 100), corridor_end=(400, 100), is_keyboard_action=False):
        pos[0], pos[1] = 250, 500
        assert mon.poll_once() is None
    assert triggers == []

    # 2) AI 执行键盘动作（例如 press("esc")）期间抑制自触发，结束后按 Esc 立即触发
    with mon.ai_action_guard(expected_pos=None, is_keyboard_action=True, grace_seconds=0.0):
        esc_down[0] = True
        assert mon.poll_once() is None
    assert triggers == []

    # 3) 后台循环按住 Esc 只触发一次后立即自动停机，绝不每 25ms 重复轰炸
    esc_down[0] = False
    mon.start()
    await asyncio.sleep(0.03)
    esc_down[0] = True
    await asyncio.sleep(0.08)
    await asyncio.sleep(0.06)
    assert triggers == ["esc_pressed"]
    assert mon._running is False


@pytest.mark.asyncio
async def test_p0_04_same_window_target_pixel_change_returns_frame_changed():
    """P0-04：同一授权窗口内目标控件局部画面变化时，审批必须返回 FRAME_CHANGED 且执行 0 次。"""
    sess = SkydiveSession(goal="", mode=ControlMode.BACKGROUND, allowed_apps=["Editor"])
    base_img = _solid_image((200, 200, 200))
    mutated_img = base_img.copy()
    ImageDraw.Draw(mutated_img).rectangle([85, 85, 115, 115], fill=(0, 0, 0))
    cur_img = [base_img]
    exec_calls = []

    phys = PhysicalExecutor(
        execute_fn=lambda f, dec, cancelled: exec_calls.append((dec.action, dec.model_dump())),
    )
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (cur_img[0], ("Editor", "doc.txt"))),
        planner=HybridPlanner(fast_plan_fn=AsyncMock(return_value={"action": "click", "x": 100, "y": 100, "reason": "点按钮"})),
        physical_executor=phys,
        post_action_wait_s=0.0,
    )
    r1 = await orch.handle_instruction("点一下按钮", auto_execute=False)
    assert r1["status"] == "waiting_approval"

    cur_img[0] = mutated_img
    r_approve = await orch.approve_pending(r1["approval"])
    assert r_approve["status"] == "rejected" and r_approve["code"] == "FRAME_CHANGED"
    assert exec_calls == []


@pytest.mark.asyncio
async def test_p1_04_p1_05_real_dashscope_multi_image_deep_planner_and_desensitization(monkeypatch):
    """P1-04/05：真测 ImageAnalyzer(extra_images) 的 DashScope image_url 数组、_default_deep_vision_plan、脱敏与超时。"""
    from types import SimpleNamespace
    from config.settings import settings
    from infra.data_process.core.image_analyzer import ImageAnalyzer
    from modules.desktop_pet.skydive_runtime.planner import _default_deep_vision_plan

    # 1) Privacy 不再误杀包含 passed / Compass / passport 的正常窗口
    guard = PrivacyAndRiskGuard()
    assert guard.check_window(("Terminal", "pytest: 106 passed")).allowed is True
    assert guard.check_window(("Compass", "MongoDB")).allowed is True
    assert guard.check_window(("1Password", "Vault")).allowed is False

    # 2) 真测 ImageAnalyzer._analyze_openai 在 dashscope 模式下发送多张 image_url 数组
    captured_kwargs = {}

    class _FakeCompletions:
        async def create(self, **kwargs):
            captured_kwargs.update(kwargs)
            msg = SimpleNamespace(content='{"action": "done", "reason": "多图分析完成"}')
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=_FakeCompletions())

        async def close(self):
            pass

    monkeypatch.setattr("openai.AsyncOpenAI", _FakeOpenAI)
    monkeypatch.setattr(settings, "VISION_API_KEY", "test-key")
    monkeypatch.setattr(settings, "VISION_API_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setattr(settings, "VISION_API_FORMAT", "dashscope")
    monkeypatch.setattr(settings, "VISION_API_MODEL", "qwen-vl-max")

    analyzer = ImageAnalyzer()
    analyzer._initialized = True
    analyzer.model_type = "openai"

    import io
    b1 = io.BytesIO()
    _solid_image((10, 20, 30), (320, 180)).save(b1, "JPEG")
    b2 = io.BytesIO()
    _solid_image((200, 100, 50), (320, 180)).save(b2, "JPEG")

    res = await analyzer.analyze(b1.getvalue(), prompt="test", extra_images=[b2.getvalue()], model_override="qwen-vl-max")
    assert res["image_count"] == 2
    assert res["format"] == "dashscope"
    content = captured_kwargs["messages"][0]["content"]
    assert isinstance(content, list)
    assert sum(1 for part in content if part.get("type") == "image_url") == 2

    # 3) 真测 _default_deep_vision_plan 透传 storyboard_jpeg
    monkeypatch.setattr("infra.data_process.core.image_analyzer.get_default_analyzer", AsyncMock(return_value=analyzer))
    deep_out = await _default_deep_vision_plan(
        b1.getvalue(),
        (320, 180),
        "分析刚才的报错",
        {"history": [], "memory": {}, "storyboard_frames": 2, "storyboard_jpeg": b2.getvalue()},
    )
    assert deep_out["action"] == "done"
    assert deep_out["_model_meta"]["image_count"] == 2
    assert deep_out["_model_meta"]["storyboard_attached"] is True

    # 4) 深度规划异常脱敏（绝不暴露原始密钥/URL）
    async def boom_deep(*a, **kw):
        raise RuntimeError("http 500 with sk-secret-123456")

    hp = HybridPlanner(
        fast_plan_fn=AsyncMock(return_value={"action": "done", "reason": "ok"}),
        deep_plan_fn=boom_deep,
    )
    step = await hp.plan_next(goal="请分析为什么报错", action_image=_solid_image((10, 10, 10)), history=[])
    assert step.tier == "fast_vision_fallback"
    assert step.model_meta["fallback_reason"] == "deep_planner_error:RuntimeError"
    assert "sk-secret" not in step.model_meta["fallback_reason"]


@pytest.mark.asyncio
async def test_p1_08_goal_loop_recovery_timeout_and_tts_wiring(monkeypatch, tmp_path):
    """P1-08 + 超时保护 + P1-09 TTS 接线：物理点击无变化触发 replan_deep 重试至成功，TTS 必须产出可听 WAV。"""
    same_img = _solid_image((30, 30, 30))
    changed_img = _solid_image((220, 220, 220))
    phase = {"step": 0}
    phys_calls = []

    def fake_capture():
        # 第 1 次点击无变化 → 触发 replan_deep；第 2 次点击后画面变化 → 验证通过
        return (changed_img if phase["step"] >= 2 else same_img, ("PyCharm", "Main"))

    def fake_phys(frame, decision, cancelled):
        phys_calls.append(decision.action)
        phase["step"] += 1

    sess = SkydiveSession(goal="点击运行", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    plan_mock = AsyncMock(
        side_effect=[
            {"action": "click", "x": 120, "y": 100, "reason": "点击运行"},
            {"action": "click", "x": 120, "y": 100, "reason": "重试点击运行"},
            {"action": "done", "reason": "已完成"},
        ]
    )
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=fake_capture),
        planner=HybridPlanner(fast_plan_fn=plan_mock),
        physical_executor=PhysicalExecutor(execute_fn=fake_phys),
        post_action_wait_s=0.0,
    )
    orch.voice._enable_real_tts = False
    results = await orch.run_goal_loop(auto_execute=True, max_loop_steps=5)
    assert len(phys_calls) == 2
    assert results[0]["verification"]["retry_strategy"] == "replan_deep"
    assert results[1]["executor"] == "physical"
    assert results[1]["verification"]["verified"] is True
    assert results[-1]["status"] == "done"

    # 测试规划超时保护（V2 不再无限挂死）
    async def hang_plan(*a, **kw):
        await asyncio.sleep(2.0)
        return {"action": "done", "reason": "never"}

    orch.plan_timeout_s = 0.05
    orch.planner = HybridPlanner(fast_plan_fn=hang_plan)
    r_to = await orch.handle_instruction("再点一次")
    assert r_to["status"] == "failed" and r_to["code"] == "PLAN_TIMEOUT"

    # 测试 P1-09 TTS 反馈接线：在合成边界替换实现，但产物必须是真实可听 WAV，
    # 避免「只返回一个不存在的路径」也能全绿（合成质量本身由 test_pet_voice_tts_chain 覆盖）。
    from modules.desktop_pet.voice import tts as pet_tts

    wav_path = _write_audible_wav(tmp_path / "skydive_feedback.wav")
    assert pet_tts.wav_is_audible(wav_path) is True
    tts_events = []
    monkeypatch.setattr("modules.desktop_pet.voice.pipeline.has_active_pipeline", lambda: True)
    monkeypatch.setattr("modules.desktop_pet.voice.pipeline.notify_reply_started", lambda: tts_events.append("started"))
    monkeypatch.setattr("modules.desktop_pet.voice.pipeline.notify_tts_ready", lambda p: tts_events.append(("ready", p)))
    monkeypatch.setattr("modules.desktop_pet.voice.tts.synthesize", lambda txt: wav_path)
    bridge = SkydiveVoiceBridge(enable_real_tts=True)
    bridge.speak_feedback("操作完成了")
    for _ in range(50):
        if len(tts_events) >= 2:
            break
        await asyncio.sleep(0.02)
    assert tts_events == ["started", ("ready", wav_path)]
    assert pet_tts.wav_is_audible(tts_events[1][1]) is True


# ═════════════════════════════════════════════════════════════════════════════
# Skydive 2.1.2 专项回归（C1 死锁 / C2 原生窗口元组反转 / 接管重启与两段走廊 / TTS 代数打断）
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_c1_feed_audio_partial_reentrancy_no_deadlock_and_tts_epoch_cancel(monkeypatch):
    """C1：feed_audio 持锁同步回调 StreamingASR._on_partial 不再死锁；打断废弃在途 TTS 合成。"""
    import threading
    from modules.desktop_pet.voice.pipeline import RealtimeVoicePipeline

    pipe = RealtimeVoicePipeline(silence_duration=1.5)
    pipe._vad.is_speech = lambda chunk: True
    pipe._asr._transcribe_chunk = lambda audio: "帮我找一下"
    pipe._asr.SEGMENT_INTERVAL = 0.0
    pipe.start(ws_send=lambda _: None)

    monkeypatch.setattr(
        "infra.voiceprint_gate.evaluate_voiceprint",
        lambda *a, **kw: {"allowed": True, "is_owner": True, "speaker": "owner", "similarity": 0.95, "role": "owner"},
    )

    sess = SkydiveSession(goal="", mode=ControlMode.GUIDE)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (_solid_image((20, 20, 20)), ("PyCharm", "Main"))),
        planner=HybridPlanner(fast_plan_fn=AsyncMock(return_value={"action": "click", "x": 80, "y": 60, "reason": "ok"})),
        post_action_wait_s=0.0,
    )
    orch.voice._enable_real_tts = False
    orch.start(auto_run_goal=False)
    try:
        # 2.1.1 下此处必发生 RLock 缺失导致的确定性永久死锁；2.1.2 必须在 2s 内顺利返回
        pipe._asr.SEGMENT_INTERVAL = 0.0
        await asyncio.wait_for(asyncio.to_thread(pipe.feed_audio, b"\x01\x00" * 1600), timeout=2.0)
    finally:
        orch.stop("test_done")
        pipe.stop()

    # TTS 合成期间被打断 → 丢弃陈旧音频，不推送 notify_tts_ready
    ready_calls = []
    finished_calls = []
    synth_entered = threading.Event()
    allow_synth_exit = threading.Event()

    def slow_synth(txt):
        synth_entered.set()
        allow_synth_exit.wait(timeout=2.0)
        return "/tmp/stale_audio.wav"

    monkeypatch.setattr("modules.desktop_pet.voice.pipeline.has_active_pipeline", lambda: True)
    monkeypatch.setattr("modules.desktop_pet.voice.pipeline.notify_reply_started", lambda: None)
    monkeypatch.setattr("modules.desktop_pet.voice.pipeline.notify_tts_ready", lambda p: ready_calls.append(p))
    monkeypatch.setattr("modules.desktop_pet.voice.pipeline.notify_tts_finished", lambda: finished_calls.append(True))
    monkeypatch.setattr("modules.desktop_pet.voice.tts.synthesize", slow_synth)

    bridge = SkydiveVoiceBridge(enable_real_tts=True)
    bridge.speak_feedback("这是一段将被打断的播报")
    assert synth_entered.wait(timeout=1.0) is True
    bridge.interrupt_all("user_barge_in")
    allow_synth_exit.set()
    await asyncio.sleep(0.1)
    assert ready_calls == []
    assert finished_calls == []  # 合成期间被打断且尚未进入 notify_reply_started，不应误发完成回执


@pytest.mark.asyncio
async def test_c2_native_window_tuple_roundtrip_across_privacy_browser_ax_and_physical(monkeypatch):
    """C2：真实 WindowDetector 返回 (title, app) 全链路串通 privacy / browser / accessibility / physical。"""
    from modules.desktop_pet.skydive_runtime import primitives as v1_skydive
    from modules.desktop_pet.skydive_runtime.vision_stream import _default_capture
    from modules.desktop_pet.window_detector import WindowDetector

    # 模拟 WindowDetector 原生返回的 (title, app) 与真实 Bundle ID 身份
    native_chrome = ("GitHub - Issues", "Google Chrome")
    native_spoof = ("Google Chrome - secret.txt", "TextEdit")
    monkeypatch.setattr(
        v1_skydive,
        "capture",
        lambda: v1_skydive.Frame(_solid_image((20, 20, 20), (640, 360)), native_chrome),
    )
    monkeypatch.setattr(WindowDetector, "is_available", lambda self: True)
    monkeypatch.setattr(
        WindowDetector,
        "get_active_window_with_identity",
        lambda self: ("GitHub - Issues", "Google Chrome", "com.google.Chrome"),
    )

    cap = _default_capture()
    assert cap is not None
    img, norm_win = cap
    # 规范化后为 (app, title, identity)
    assert norm_win == ("Google Chrome", "GitHub - Issues", "com.google.Chrome")

    # 1) 隐私白名单正确放行真实 Chrome，拦截标题伪造的 TextEdit
    guard = PrivacyAndRiskGuard(allowed_apps=["Google Chrome"])
    assert guard.check_window(norm_win).allowed is True
    spoof_norm = (native_spoof[1], native_spoof[0])
    assert guard.check_window(spoof_norm).allowed is False

    # 2) PhysicalExecutor 调用 V1 legacy_execute 时还原为原生 (title, app)，与 WindowDetector 完全一致
    seen_v1_window = []
    phys = PhysicalExecutor(execute_fn=lambda frame, dec, cancelled: seen_v1_window.append(frame.window))
    res = await phys.execute(
        ScheduledAction(action="click", params={"x": 100, "y": 100}, generation=1),
        image=img,
        window=norm_win,
        cancelled=lambda: False,
    )
    assert res.ok is True
    assert seen_v1_window == [native_chrome]


@pytest.mark.asyncio
async def test_high_takeover_pause_set_goal_restart_and_two_segment_drag_corridor():
    """快指令暂停停 Esc 监听，新目标在 DRIVE 模式重启 Esc 监听；拖拽期间动鼠标不误报，按 Esc 才暂停。"""
    pos = [50, 50]
    esc_down = [False]
    triggers = []
    mon = UserTakeoverMonitor(
        on_takeover=triggers.append,
        poll_interval=0.02,
        corridor_tolerance_px=40.0,
        cursor_pos_fn=lambda: (pos[0], pos[1]),
        keyboard_active_fn=lambda: False,
        esc_pressed_fn=lambda: esc_down[0],
        release_fn=lambda: None,
    )
    # 1) 拖拽期间无论鼠标移动多远都不触发自动接管，只有按 Esc 才触发暂停
    mon.poll_once()
    with mon.ai_action_guard(corridor_start=(300, 300), corridor_end=(600, 300), is_keyboard_action=False):
        pos[0], pos[1] = 450, 500
        assert mon.poll_once() is None
        esc_down[0] = True
        assert mon.poll_once() == "esc_pressed"
    esc_down[0] = False
    assert triggers == ["esc_pressed"]

    # 2) DRIVE 模式下：快指令「暂停」停 Esc 监听；随后直接下新指令 set_goal 自动重启 Esc 监听
    sess = SkydiveSession(goal="", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (_solid_image((20, 20, 20)), ("PyCharm", "Main"))),
        planner=HybridPlanner(fast_plan_fn=AsyncMock(return_value={"action": "done", "reason": "ok"})),
        takeover_monitor=mon,
        post_action_wait_s=0.0,
    )
    orch.voice._enable_real_tts = False
    orch.start(auto_run_goal=False, register_global=False)
    try:
        assert mon._running is True
        await orch.handle_instruction("暂停")
        assert mon._running is False
        await orch.handle_instruction("打开终端")
        assert mon._running is True
    finally:
        orch.stop("test_done")


# ═════════════════════════════════════════════════════════════════════════════
# 6 项专项安全与并发缺陷回归（P0: ROI 越界 / Quartz 阻塞 / FakeChrome；P1: CDP 回退 / 令牌过期 / V1-V2 互斥）
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_p0_watch_alert_respects_allowed_region_crop():
    """P0：仅授权 80×60 区域时，主动盯屏告警帧绝不能把完整 320×180 原图写入帧缓冲。"""
    buf = SessionFrameBuffer(retention_seconds=60.0)
    frames = [
        (_solid_image((20, 20, 20), (320, 180)), ("PyCharm", "Main")),
        (_solid_image((220, 220, 220), (320, 180)), ("PyCharm", "Main")),
    ]
    idx = {"i": 0}

    def fake_capture():
        item = frames[min(idx["i"], len(frames) - 1)]
        idx["i"] += 1
        return item

    alerts = []

    async def on_watch(cfg, bf, score):
        alerts.append(bf.image.size)

    stream = DualPathVisionStream(
        buf,
        capture_fn=fake_capture,
        selector=KeyframeSelector(min_keyframe_interval_s=0.0),
        on_watch_trigger=on_watch,
    )
    stream.set_allowed_region((10, 10, 90, 70))  # 80x60
    stream.start_watch(WatchConfig(goal="盯屏", region=None, change_threshold=0.1, cooldown_s=0.0))

    await stream.poll_observation_once()
    await stream.poll_observation_once()

    assert alerts == [(80, 60)]
    all_buffered = buf.recent_frames(seconds=60.0, limit=20)
    assert len(all_buffered) >= 2
    assert all(f.image.size == (80, 60) for f in all_buffered)

    # 盯屏区域与授权区域无交集时，绝不触发告警、不写未授权帧
    alerts.clear()
    stream.start_watch(WatchConfig(goal="越界盯屏", region=(200, 100, 300, 160), change_threshold=0.1, cooldown_s=0.0))
    await stream.poll_observation_once()
    await stream.poll_observation_once()
    assert alerts == []


@pytest.mark.asyncio
async def test_p0_takeover_slow_quartz_query_does_not_block_event_loop():
    """P0：慢 Quartz Esc 查询在工作线程执行，不得阻塞 asyncio 事件循环与紧急停止。"""
    import threading

    in_query = threading.Event()

    def slow_esc_query():
        in_query.set()
        time.sleep(0.35)
        return False

    mon = UserTakeoverMonitor(
        on_takeover=lambda _: None,
        poll_interval=0.02,
        esc_pressed_fn=slow_esc_query,
        release_fn=lambda: None,
    )
    mon.start()
    try:
        # 等待后台线程进入 slow_esc_query，然后验证主事件循环响应耗时远小于 0.35s
        await asyncio.sleep(0.03)
        assert in_query.is_set() is True
        t0 = time.monotonic()
        await asyncio.sleep(0.02)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.15
    finally:
        mon.stop()


def test_p0_privacy_allowed_apps_rejects_fakechrome_spoof():
    """P0：授权 Chrome 后，FakeChrome / ChromeHelper / Chromium 不得绕过白名单。"""
    guard = PrivacyAndRiskGuard(allowed_apps=["Chrome"])
    assert guard.check_window(("Google Chrome", "Docs")).allowed is True
    assert guard.check_window(("Chrome", "Docs")).allowed is True
    assert guard.check_window(("chrome.exe", "Docs")).allowed is True
    assert guard.check_window(("FakeChrome", "Phish")).allowed is False
    assert guard.check_window(("FakeChrome", "Phish")).code == "APP_OUT_OF_SCOPE"
    assert guard.check_window(("ChromeHelper", "Bg")).allowed is False
    assert guard.check_window(("Chromium", "Docs")).allowed is False


def test_p1_session_approval_token_expires_after_ttl():
    """P1：超时（如一小时前）的审批令牌不得通过会话层校验。"""
    sess = SkydiveSession(goal="test", mode=ControlMode.BACKGROUND, approval_ttl_s=90.0)
    token = sess.set_pending_approval({"action": "click", "params": {"x": 10, "y": 10}}, risk_reason="confirm")

    # 模拟 1 小时前签发的陈旧令牌
    sess._pending_approval["created_at"] -= 3600.0
    sess._pending_approval["expires_at"] -= 3600.0

    assert sess.consume_approval(token) is None
    assert sess.snapshot()["pending_approval"] is None
    assert any(e["status"] == "rejected" and "过期" in e["reason"] for e in sess.audit_entries())


def test_p1_skydive_api_v1_and_v2_sessions_are_mutually_exclusive(monkeypatch):
    """P1：v1 路由已退役返回 404，v2 单一主干正常启停。"""
    from types import SimpleNamespace
    from config.settings import settings
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.desktop_pet.pet_engine import PetEngine
    from modules.desktop_pet.skydive_api import router as skydive_router
    from modules.desktop_pet.skydive_runtime.session import get_session_manager

    engine = SimpleNamespace(enabled=True, config={"tools_enabled": True})
    monkeypatch.setattr(PetEngine, "get_instance", lambda: engine)
    monkeypatch.setattr(settings, "VISION_API_KEY", "test-only")
    monkeypatch.setattr(ToolRegistry, "is_tool_enabled", lambda name: True)

    get_session_manager().stop_current("test_clean")
    app = FastAPI()
    app.include_router(skydive_router, prefix="/stream/pet")
    client = TestClient(app)

    # v1 路由已退役
    assert client.post("/stream/pet/skydive/start", json={"goal": "V1任务", "live": False}).status_code == 404
    assert client.post("/stream/pet/skydive/stop", json={"session": "s1"}).status_code == 404

    # v2 主干正常启停
    r_v2 = client.post(
        "/stream/pet/skydive/v2/session/start",
        json={"goal": "V2任务", "mode": "guide", "auto_run_goal": False},
    )
    assert r_v2.status_code == 200
    assert client.post("/stream/pet/skydive/v2/session/stop", json={"reason": "done"}).status_code == 200


# ═════════════════════════════════════════════════════════════════════════════
# 5 项边界场景专项回归（Fake Chrome/Helper / takeover generation / browser 精确优先与歧义拒绝 / 离屏区域拒绝）
# ═════════════════════════════════════════════════════════════════════════════


def test_p0_privacy_rejects_spaced_fake_chrome_helper_and_enforces_bundle_id():
    """P0：授权 Chrome 不得放行 Fake Chrome / Chrome Helper / 伪造 Bundle ID；显式 Bundle ID 须严格精确匹配。"""
    guard = PrivacyAndRiskGuard(allowed_apps=["Chrome"])
    assert guard.check_window(("Google Chrome", "Docs")).allowed is True
    assert guard.check_window(("Google Chrome", "Docs", "com.google.Chrome")).allowed is True
    assert guard.check_window(("Chrome", "Docs", "chrome.exe")).allowed is True
    assert guard.check_window(("Fake Chrome", "Phish")).allowed is False
    assert guard.check_window(("Chrome Helper", "Bg")).allowed is False
    assert guard.check_window(("Google Chrome Helper", "Bg")).allowed is False
    assert guard.check_window(("Google Chrome Helper (Renderer)", "Bg", "com.google.Chrome.helper")).allowed is False
    # 恶意程序伪造显示名为 Google Chrome 但 Bundle ID 不符 → 必须拒绝
    assert guard.check_window(("Google Chrome", "Phish", "com.evil.fakechrome")).allowed is False

    # 显式按 Bundle ID 授权：仅接受完全一致的 Bundle ID，缺身份或子进程均拒绝
    bundle_guard = PrivacyAndRiskGuard(allowed_apps=["com.google.Chrome"])
    assert bundle_guard.check_window(("Google Chrome", "Docs", "com.google.Chrome")).allowed is True
    assert bundle_guard.check_window(("Google Chrome", "Docs")).allowed is False
    assert bundle_guard.check_window(("Google Chrome", "Docs", "com.google.Chrome.helper")).allowed is False
    assert bundle_guard.check_window(("Fake Chrome", "Phish", "com.evil.chrome")).allowed is False


@pytest.mark.asyncio
async def test_p0_takeover_stale_worker_after_stop_restart_does_not_close_new_monitor():
    """P0：stop() 并重新 start() 后，旧一代 Esc 工作线程迟到返回 True 不得触发暂停或关闭新监听。"""
    import threading

    gen1_entered = threading.Event()
    release_gen1 = threading.Event()
    call_count = {"n": 0}
    triggers = []

    def esc_fn():
        call_count["n"] += 1
        idx = call_count["n"]
        if idx == 1:
            return False  # gen1 首轮正常
        if idx == 2:
            gen1_entered.set()
            release_gen1.wait(timeout=2.0)
            return True  # 旧线程迟到返回 Esc 按下，若无 generation 校验将触发暂停并关闭新监听
        return False  # gen2 未按 Esc

    mon = UserTakeoverMonitor(
        on_takeover=triggers.append,
        poll_interval=0.015,
        esc_pressed_fn=esc_fn,
        release_fn=lambda: None,
    )
    mon.start()
    try:
        # 等待 gen1 进入第二次轮询并阻塞在工作线程
        for _ in range(50):
            if gen1_entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert gen1_entered.is_set() is True

        # 停止并立即重启为新监听 gen2
        mon.stop()
        mon.start()
        gen2_task = mon._task
        assert mon._running is True
        assert gen2_task is not None and not gen2_task.done()

        # 放行旧线程，等待其彻底返回
        release_gen1.set()
        await asyncio.sleep(0.08)

        # 新监听必须依然活着，未触发虚假暂停，_esc_was_down 未被旧结果污染
        assert triggers == []
        assert mon._running is True
        assert mon._task is gen2_task
        assert not gen2_task.done()
        assert mon._esc_was_down is False
    finally:
        release_gen1.set()
        mon.stop()


@pytest.mark.asyncio
async def test_p1_vision_stream_rejects_completely_offscreen_allowed_region():
    """P1：授权区域完全位于屏幕之外时直接拒绝采集，绝不返回边缘 1px 像素条或写入帧缓冲。"""
    buf = SessionFrameBuffer(retention_seconds=60.0)
    stream = DualPathVisionStream(
        buf,
        capture_fn=lambda: (_solid_image((60, 120, 180), (320, 180)), ("PyCharm", "Main")),
        selector=KeyframeSelector(min_keyframe_interval_s=0.0),
    )

    for offscreen_box in (
        (500, 50, 600, 150),    # 右侧越界
        (320, 0, 400, 100),     # 贴右边缘无交集
        (-200, 0, -50, 100),    # 左侧越界
        (0, 200, 100, 300),     # 下方越界
    ):
        stream.set_allowed_region(offscreen_box)
        dec = await stream.poll_observation_once()
        assert dec.accepted is False
        assert dec.reason == "region_out_of_bounds"
        assert stream.last_blocked_verdict is not None
        assert stream.last_blocked_verdict.code == "REGION_OUT_OF_SCOPE"

        af = await stream.capture_action_frame()
        assert af is None
        assert buf.recent_frames(seconds=60.0, limit=10) == []

    # 部分重叠区域返回精确交集大小 (320-300=20, 180-100=80)
    stream.set_allowed_region((300, 100, 400, 200))
    af_ok = await stream.capture_action_frame()
    assert af_ok is not None
    assert af_ok.image.size == (20, 80)
    assert af_ok.region_offset == (300, 100)


# ═════════════════════════════════════════════════════════════════════════════
# 5 项深入并发与安全回归（CDP拒绝禁回退 / 释放键鼠期竞态 / 身份不一致禁降级 / 动态比例区域 / 运行中热改授权范围）
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_dispatch_action_always_uses_real_mouse_physical_executor():
    """已彻底移除无障碍执行通道：即便在浏览器窗口，_dispatch_action 也统一走真实鼠标 PhysicalExecutor 并叠加虚拟光标动画。"""
    phys_calls = []

    sess = SkydiveSession(goal="点击账单确认", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(
            buf,
            capture_fn=lambda: (_solid_image((30, 30, 30), (640, 360)), ("Google Chrome", "Billing", "com.google.Chrome")),
        ),
        planner=HybridPlanner(
            fast_plan_fn=AsyncMock(return_value={"action": "click", "x": 120, "y": 140, "reason": "点按钮"})
        ),
        physical_executor=PhysicalExecutor(
            execute_fn=lambda f, dec, cancelled: phys_calls.append((dec.action, dec.x, dec.y)),
        ),
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
    )
    orch.voice._enable_real_tts = False
    res = await orch.run_step(auto_execute=True)
    assert res["ok"] is True
    assert res["executor"] == "physical"
    assert phys_calls == [("click", 120, 140)]


@pytest.mark.asyncio
async def test_p0_takeover_release_stage_stop_restart_does_not_pause_new_session():
    """P0：在 release_fn 释放键鼠阶段停止并重启 Esc 监听，旧暂停回调绝不能暂停重启后的新会话。"""
    import threading

    entered_release = threading.Event()
    allow_release_finish = threading.Event()
    esc_calls = {"n": 0}

    def esc_fn():
        esc_calls["n"] += 1
        if esc_calls["n"] == 1:
            return False  # gen1 首轮正常
        if esc_calls["n"] == 2:
            return True   # gen1 触发 Esc 暂停进入 release_fn
        return False      # gen2 未按 Esc

    def slow_release():
        entered_release.set()
        allow_release_finish.wait(timeout=2.0)

    sess = SkydiveSession(goal="运行任务", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (_solid_image((20, 20, 20)), ("PyCharm", "Main"))),
        planner=HybridPlanner(fast_plan_fn=AsyncMock(return_value={"action": "done", "reason": "ok"})),
        post_action_wait_s=0.0,
    )
    orch.voice._enable_real_tts = False
    orch.takeover = UserTakeoverMonitor(
        on_takeover=orch._on_user_takeover,
        poll_interval=0.015,
        esc_pressed_fn=esc_fn,
        release_fn=slow_release,
    )
    orch.start(auto_run_goal=False, register_global=False)
    try:
        for _ in range(80):
            if entered_release.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered_release.is_set() is True

        # 在释放键鼠阶段停止并重启监听，开启新任务世代
        orch.takeover.stop()
        orch.session.set_goal("重启后的新任务")
        orch.takeover.start()
        assert orch.session.is_paused is False
        assert orch.takeover._running is True

        # 放行旧线程的 release_fn
        allow_release_finish.set()
        await asyncio.sleep(0.08)

        # 旧回调必须被丢弃：新会话未被暂停、新监听仍在运行
        assert orch.session.is_paused is False
        assert orch.takeover._running is True
    finally:
        allow_release_finish.set()
        orch.stop("test_done")


def test_p0_capture_identity_title_mismatch_fails_closed_without_display_name_downgrade(monkeypatch):
    """P0：截图与身份查询窗口标题不一致或缺少身份时，严禁降级为仅按应用显示名放行。"""
    from modules.desktop_pet.skydive_runtime import primitives as v1_skydive
    from modules.desktop_pet.skydive_runtime.vision_stream import _default_capture
    from modules.desktop_pet.window_detector import WindowDetector

    monkeypatch.setattr(
        v1_skydive,
        "capture",
        lambda: v1_skydive.Frame(_solid_image((20, 20, 20), (640, 360)), ("Title A", "Google Chrome")),
    )
    monkeypatch.setattr(WindowDetector, "is_available", lambda self: True)
    # 标题不一致（可能是切换窗口或恶意进程伪装显示名）→ 必须直接拒绝本帧，绝不降级成 2 元组
    monkeypatch.setattr(
        WindowDetector,
        "get_active_window_with_identity",
        lambda self: ("Title B", "Google Chrome", "com.evil.fakechrome"),
    )
    assert _default_capture() is None

    # 身份解析失败返回 None → 同样禁止降级
    monkeypatch.setattr(
        WindowDetector,
        "get_active_window_with_identity",
        lambda self: ("Title A", "Google Chrome", None),
    )
    assert _default_capture() is None

    # 防御纵深：即使直接把缺身份的 3 元组送入 PrivacyGuard，也必须 fail-closed 拒绝
    guard = PrivacyAndRiskGuard(allowed_apps=["Chrome"])
    v = guard.check_window(("Google Chrome", "Title A", None))
    assert v.allowed is False
    assert v.code == "APP_IDENTITY_UNVERIFIED"


@pytest.mark.asyncio
async def test_p1_allowed_region_ratio_left_half_crops_1024x768_to_512x768():
    """P1：按比例授权左半屏 [0, 0, 0.5, 1] 在 1024×768 画面下必须裁剪为 512×768（而非固定 640×720）。"""
    buf = SessionFrameBuffer(retention_seconds=60.0)
    guard = PrivacyAndRiskGuard(allowed_region_ratio=(0.0, 0.0, 0.5, 1.0))
    stream = DualPathVisionStream(
        buf,
        capture_fn=lambda: (_solid_image((80, 90, 100), (1024, 768)), ("PyCharm", "Main", "com.jetbrains.pycharm")),
        selector=KeyframeSelector(min_keyframe_interval_s=0.0),
        privacy_guard=guard,
    )
    stream.set_allowed_region_ratio((0.0, 0.0, 0.5, 1.0))

    dec = await stream.poll_observation_once()
    assert dec.accepted is True
    obs_frames = buf.recent_frames(seconds=60.0, limit=5)
    assert len(obs_frames) == 1
    assert obs_frames[0].image.size == (512, 768)

    af = await stream.capture_action_frame()
    assert af is not None
    assert af.image.size == (512, 768)
    assert af.region_offset == (0, 0)

    # PrivacyGuard 同步按真实分辨率 1024×768 校验操作坐标
    assert guard.check_region({"x": 500, "y": 750}, image_size=(1024, 768)).allowed is True
    assert guard.check_region({"x": 600, "y": 400}, image_size=(1024, 768)).allowed is False


@pytest.mark.asyncio
async def test_p1_runtime_scope_update_applies_immediately_and_invalidates_old_approvals(monkeypatch):
    """P1：运行中调用 POST /v2/session/scope 立即更新活跃会话的授权应用与区域，并清空旧缓冲与待确认令牌。"""
    from types import SimpleNamespace
    from config.settings import settings
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.desktop_pet.pet_engine import PetEngine
    from modules.desktop_pet.skydive_api import router as skydive_router
    from modules.desktop_pet.skydive_runtime.session import get_session_manager

    engine = SimpleNamespace(enabled=True, config={"tools_enabled": True})
    monkeypatch.setattr(PetEngine, "get_instance", lambda: engine)
    monkeypatch.setattr(settings, "VISION_API_KEY", "test-only")
    monkeypatch.setattr(ToolRegistry, "is_tool_enabled", lambda name: True)

    get_session_manager().stop_current("test_clean")
    app = FastAPI()
    app.include_router(skydive_router, prefix="/stream/pet")
    client = TestClient(app)

    r_start = client.post(
        "/stream/pet/skydive/v2/session/start",
        json={"goal": "", "mode": "guide", "auto_run_goal": False},
    )
    assert r_start.status_code == 200
    orch = get_session_manager().active_orchestrator
    assert orch is not None

    # 预先写入旧帧与旧待确认令牌
    orch.frame_buffer.push_frame(_solid_image((10, 10, 10), (320, 180)), window=("Google Chrome", "Docs"))
    old_token = orch.session.set_pending_approval({"action": "click", "params": {"x": 20, "y": 20}}, risk_reason="old")
    assert len(orch.frame_buffer.recent_frames(seconds=60.0)) == 1

    # 运行中热更新授权范围：仅允许 PyCharm + 左半屏比例
    r_scope = client.post(
        "/stream/pet/skydive/v2/session/scope",
        json={"allowed_apps": ["PyCharm"], "allowed_region_ratio": [0.0, 0.0, 0.5, 1.0]},
    )
    assert r_scope.status_code == 200
    snap = r_scope.json()["data"]
    assert snap["allowed_apps"] == ["PyCharm"]
    assert snap["allowed_region_ratio"] == [0.0, 0.0, 0.5, 1.0]

    # 旧审批令牌必须作废、旧帧缓冲必须清空
    assert orch.session.consume_approval(old_token) is None
    assert orch.frame_buffer.recent_frames(seconds=60.0) == []

    # 新范围立即生效：Chrome 被拦截，PyCharm 1024×768 裁剪为 512×768
    orch.vision._capture_fn = lambda: (_solid_image((40, 40, 40), (1024, 768)), ("Google Chrome", "Docs", "com.google.Chrome"))
    assert await orch.vision.capture_action_frame() is None
    assert orch.vision.last_blocked_verdict.code == "APP_OUT_OF_SCOPE"

    orch.vision._capture_fn = lambda: (_solid_image((40, 40, 40), (1024, 768)), ("PyCharm", "Main", "com.jetbrains.pycharm"))
    af = await orch.vision.capture_action_frame()
    assert af is not None and af.image.size == (512, 768)

    client.post("/stream/pet/skydive/v2/session/stop", json={"reason": "done"})


@pytest.mark.asyncio
async def test_v2_full_desktop_cross_window_focus_app_removed_and_safe_hotkey():
    """Skydive 2.x 已彻底移除 focus_app（改由视觉识别点击切换），保留白名单安全快捷键并拒绝危险快捷键。"""
    from modules.desktop_pet.skydive_runtime.access import DiveError
    from modules.desktop_pet.skydive_runtime.planner import parse_v2_decision

    # 1) V2 解析器拒绝已移除的 focus_app 与危险快捷键 (command+q)，放行白名单安全快捷键
    with pytest.raises(Exception):
        parse_v2_decision('{"action":"focus_app","app":"Google Chrome","reason":"切换到浏览器"}', (1280, 720))
    assert parse_v2_decision('{"action":"hotkey","keys":["command","l"],"reason":"聚焦地址栏"}', (1280, 720))["keys"] == ["command", "l"]
    with pytest.raises(DiveError):
        parse_v2_decision('{"action":"hotkey","keys":["command","q"],"reason":"退出应用"}', (1280, 720))

    # 2) Drive 模式执行安全 hotkey 正常；隐私应用（1Password）依然会被守卫拦截
    hotkeys = []
    planned = [
        {"action": "hotkey", "keys": ["command", "l"], "reason": "聚焦地址栏"},
    ]

    async def fake_plan(jpeg, size, goal, history):
        return planned.pop(0)

    sess = SkydiveSession(goal="聚焦地址栏", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(
            buf,
            capture_fn=lambda: (_solid_image((25, 25, 25), (1280, 720)), ("Finder", "Desktop", "com.apple.finder")),
        ),
        planner=HybridPlanner(fast_plan_fn=fake_plan),
        physical_executor=PhysicalExecutor(
            hotkey_fn=lambda ks, cancelled: hotkeys.append(ks),
        ),
        post_action_wait_s=0.0,
    )
    orch.voice._enable_real_tts = False

    r1 = await orch.run_step(auto_execute=True)
    assert r1["ok"] is True and hotkeys == [("command", "l")]


@pytest.mark.asyncio
async def test_rolling_visual_context_and_wait_action_wake_on_screen_change():
    """Skydive 阶段一：滚动多图滑动窗口淘汰 + wait 空回复静默等待画面变化后继续下一步。"""
    from modules.desktop_pet.skydive_runtime.planner import RollingVisualContext, parse_v2_decision

    # 空回复与 wait JSON 均归一化为 wait 动作
    w_empty = parse_v2_decision("", (1280, 720))
    assert w_empty["action"] == "wait" and w_empty["until_change"] is True
    w_json = parse_v2_decision('{"action":"wait","reason":"等待编译完成","until_change":true,"max_wait_s":2}', (1280, 720))
    assert w_json["action"] == "wait" and w_json["max_wait_s"] == 2.0

    # 滑动窗口最多保留 max_images 帧图像字节，旧帧自动释放 JPEG 但保留时间线
    rctx = RollingVisualContext(max_images=3)
    base_ts = 1000.0
    for i in range(5):
        rctx.record_frame(_solid_image((i * 40, 20, 20), (640, 360)), window=("Chrome", f"Tab {i}"), timestamp=base_ts + i)
    assert rctx.active_image_count <= 3
    extra, frame_meta, _ = rctx.build_comparison_payload(current_ts=base_ts + 5.0)
    assert len(extra) == 2
    assert len(frame_meta) == 5

    # run_goal_loop：第 1 步返回 wait → wait_for_change 检测到画面变化立即唤醒 → 第 2 步完成 done
    frames = [
        _solid_image((20, 20, 20), (640, 360)),
        _solid_image((20, 20, 20), (640, 360)),
        _solid_image((220, 220, 220), (640, 360)),  # 画面突变触发唤醒
        _solid_image((220, 220, 220), (640, 360)),
    ]
    idx = {"i": 0}

    def capture_seq():
        pos = min(idx["i"], len(frames) - 1)
        idx["i"] += 1
        return frames[pos], ("PyCharm", "Build", "com.jetbrains.pycharm")

    decisions = [
        {"action": "wait", "reason": "等待构建输出", "until_change": True, "max_wait_s": 2.0},
        {"action": "done", "reason": "构建完成"},
    ]

    async def fake_plan(jpeg, size, goal, history):
        return decisions.pop(0)

    sess = SkydiveSession(goal="盯着构建完成", mode=ControlMode.BACKGROUND)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=capture_seq),
        planner=HybridPlanner(fast_plan_fn=fake_plan),
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
    )
    orch.voice._enable_real_tts = False

    results = await orch.run_goal_loop(auto_execute=True, max_loop_steps=4)
    assert [r["status"] for r in results] == ["waiting", "done"]
    assert results[0]["wait"]["changed"] is True


@pytest.mark.asyncio
async def test_pet_custom_loop_wait_wakes_early_on_screen_change(monkeypatch):
    """桌宠 30s 盲等替换为变化驱动等待：开启自主探索时画面一变即提前唤醒，不干等 30s。"""
    import time as _t
    from modules.desktop_pet.react_loop import CustomLoop

    loop = CustomLoop()
    seq = [
        _solid_image((15, 15, 15), (320, 180)),  # 基线
        _solid_image((240, 240, 240), (320, 180)),  # 明显变化
    ]
    pos = {"i": 0}

    def fake_capture():
        i = min(pos["i"], len(seq) - 1)
        pos["i"] += 1
        return seq[i]

    monkeypatch.setattr(loop, "_capture_watch_frame", fake_capture)
    t0 = _t.monotonic()
    note = await loop._wait_with_screen_watch(
        30.0,
        cfg={"self_exploration_enabled": True},
        extra_sleep=0.0,
        poll_interval_s=0.05,
    )
    elapsed = _t.monotonic() - t0
    assert elapsed < 3.0, f"应提前唤醒，实际等待 {elapsed:.2f}s"
    assert "桌面画面发生变化" in note


@pytest.mark.asyncio
async def test_real_mouse_drive_clicks_with_virtual_cursor_overlay():
    """真实鼠标 DRIVE 模式：执行 PhysicalExecutor 点击并同步推送虚拟光标点击波纹动画。"""
    phys_calls = []
    overlays = []

    sess = SkydiveSession(goal="点击运行按钮", mode=ControlMode.DRIVE)
    q = sess.subscribe_overlay()
    buf = SessionFrameBuffer()

    async def fake_plan(jpeg, size, goal, history):
        return {"action": "click", "x": 320, "y": 180, "reason": "点击运行按钮"}

    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(
            buf,
            capture_fn=lambda: (_solid_image((30, 30, 30), (1280, 720)), ("PyCharm", "Main", "com.jetbrains.pycharm")),
        ),
        planner=HybridPlanner(fast_plan_fn=fake_plan),
        physical_executor=PhysicalExecutor(
            execute_fn=lambda f, dec, cancelled: phys_calls.append((dec.action, dec.x, dec.y)),
        ),
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
    )
    orch.voice._enable_real_tts = False

    res = await orch.run_step(auto_execute=True)
    while not q.empty():
        overlays.append(q.get_nowait())

    assert res["ok"] is True
    assert res["executor"] == "physical"
    assert phys_calls == [("click", 320, 180)]
    click_overlays = [o for o in overlays if o.get("kind") == "cursor_click"]
    assert len(click_overlays) == 1
    assert click_overlays[0]["payload"]["coord_space"] == "screen"
    assert click_overlays[0]["payload"]["clicks"] == 1


def test_virtual_cursor_click_animation_glides_then_presses_and_ripples():
    """模拟虚拟光标点击动画：滑行到位后触发按压回弹（press_scale < 1）与双环点击波纹。"""
    from frontend.virtual_cursor import VirtualCursorEngine

    eng = VirtualCursorEngine()
    eng.apply_command({"kind": "cursor_move", "payload": {"x": 100, "y": 100, "duration": 0.0}}, now=1.0)
    eng.apply_command(
        {
            "kind": "cursor_click",
            "payload": {"x": 300, "y": 240, "duration": 0.18, "clicks": 2, "glide_then_click": True, "label": "双击"},
        },
        now=1.0,
    )
    # 滑行中途尚未触发按压波纹
    eng.tick(now=1.09)
    assert 100 < eng.x < 300
    assert eng.ripples == []
    # 滑行到位：触发第 1 次按压回弹与双环波纹
    eng.tick(now=1.20)
    assert abs(eng.x - 300.0) < 0.01 and abs(eng.y - 240.0) < 0.01
    assert eng.press_scale < 1.0
    assert len(eng.ripples) >= 2
    # 双击第 2 拍触发
    eng.tick(now=1.38)
    assert len(eng.ripples) >= 4


def test_paste_unicode_text_saves_writes_pastes_and_restores_clipboard(monkeypatch):
    """macOS 中文/多行真实键盘输入：无损保存剪贴板 → 写入文本 → Cmd+V → 恢复原剪贴板。"""
    import sys
    import types
    from modules.desktop_pet.skydive_runtime import primitives

    events = []

    class _FakeNSData:
        @staticmethod
        def dataWithBytes_length_(raw, length):
            assert len(raw) == length
            return bytes(raw)

    class _FakePBItem:
        def __init__(self, initial=None):
            self._data = dict(initial or {})

        @classmethod
        def alloc(cls):
            return cls()

        def init(self):
            return self

        def types(self):
            return list(self._data.keys())

        def dataForType_(self, t):
            return self._data.get(t)

        def setData_forType_(self, d, t):
            self._data[str(t)] = bytes(d)

    class _FakePasteboard:
        def __init__(self):
            self._items = [_FakePBItem({"public.utf8-plain-text": b"original-clip"})]
            self._string = "original-clip"

        def pasteboardItems(self):
            return list(self._items)

        def clearContents(self):
            events.append("clear")
            self._items = []
            self._string = ""

        def setString_forType_(self, text, tp):
            events.append(("set_str", text, tp))
            self._string = text
            return True

        def writeObjects_(self, objs):
            events.append(("restore", [o._data for o in objs]))
            self._items = list(objs)
            return True

    pb = _FakePasteboard()
    fake_appkit = types.SimpleNamespace(
        NSPasteboard=types.SimpleNamespace(generalPasteboard=lambda: pb),
        NSPasteboardItem=_FakePBItem,
        NSPasteboardTypeString="public.utf8-plain-text",
        NSData=_FakeNSData,
    )

    class _FakeIC:
        def hotkey(self, *keys):
            events.append(("hotkey", keys, pb._string))
            return True

        def type_text(self, text):
            raise AssertionError("macOS 中文输入不应回退 type_text")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "AppKit", fake_appkit)
    import time as _time
    monkeypatch.setattr(_time, "sleep", lambda _s: None)

    assert primitives._paste_unicode_text("你好\n世界", _FakeIC()) is True
    assert events == [
        "clear",
        ("set_str", "你好\n世界", "public.utf8-plain-text"),
        ("hotkey", ("command", "v"), "你好\n世界"),
        "clear",
        ("restore", [{"public.utf8-plain-text": b"original-clip"}]),
    ]











@pytest.mark.asyncio
async def test_skydive_defaults_auto_continue_retry_and_no_repeat_pause():
    """默认允许自动继续、超时自动重试、重复/无变化/持续等待不自动暂停。"""
    from modules.desktop_pet.skydive_api import V2InstructionRequest, V2StartRequest

    # 1) API 默认 auto_execute=True
    assert V2StartRequest().auto_execute is True
    assert V2InstructionRequest(text="继续").auto_execute is True

    # 2) 默认 auto_approve_risk=False、seamless_takeover=False（安全优先）
    sess = SkydiveSession(goal="删除临时文件", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    phys_calls = []
    same_img = _solid_image((30, 30, 30))

    calls = {"n": 0}
    async def flaky_plan(jpeg, size, goal, history):
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(0.5)  # 触发第一次规划超时，验证自动重试
        if calls["n"] == 2:
            return {"action": "click", "x": 120, "y": 120, "reason": "点击删除全部临时文件"}
        if calls["n"] <= 5:
            return {"action": "click", "x": 120, "y": 120, "reason": "重复点击同一位置"}
        return {"action": "done", "reason": "完成"}

    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (same_img, ("Finder", "Desktop", "com.apple.finder"))),
        planner=HybridPlanner(fast_plan_fn=flaky_plan),
        physical_executor=PhysicalExecutor(execute_fn=lambda f, dec, cancelled: phys_calls.append(dec.action)),
        post_action_wait_s=0.0,
        streaming_dispatch=False,
        retry_backoff_s=0.01,
    )
    orch.plan_timeout_s = 0.05
    orch.voice._enable_real_tts = False

    assert orch.auto_approve_risk is False
    assert orch.seamless_takeover is False
    assert orch.enable_cycle_detection is False
    assert orch.pause_on_no_effect is False
    assert orch.pause_on_max_waits is False
    assert orch.max_plan_retries == 2

    # 默认安全策略下，高风险操作必须挂起等待审批，不得直接执行
    default_results = await orch.run_goal_loop(max_loop_steps=4)
    assert default_results[-1]["status"] == "waiting_approval"
    assert len(phys_calls) == 0

    # 显式传 auto_approve_risk=True 时才跳过高风险确认继续执行
    calls["n"] = 0
    orch_allow = SkydiveOrchestrator(
        SkydiveSession(goal="删除临时文件", mode=ControlMode.DRIVE),
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (same_img, ("Finder", "Desktop", "com.apple.finder"))),
        planner=HybridPlanner(fast_plan_fn=flaky_plan),
        physical_executor=PhysicalExecutor(execute_fn=lambda f, dec, cancelled: phys_calls.append(dec.action)),
        auto_approve_risk=True,
        post_action_wait_s=0.0,
        streaming_dispatch=False,
        retry_backoff_s=0.01,
    )
    orch_allow.plan_timeout_s = 0.05
    orch_allow.voice._enable_real_tts = False

    results = await orch_allow.run_goal_loop(max_loop_steps=8)
    assert results[-1]["status"] == "done"
    assert len(phys_calls) == 4
    assert all(r["status"] != "waiting_approval" for r in results)


@pytest.mark.asyncio
async def test_skydive_vision_fast_model_blocks_evolve_self():
    """禁止 Skydive 视觉快模型直接调用 evolve_self（解析层 + 执行桥双阻断）。"""
    import json
    from modules.desktop_pet.skydive_runtime.access import DiveError
    from modules.desktop_pet.skydive_runtime.planner import PlanStep, parse_v2_decision
    from modules.desktop_pet.skydive_runtime.tool_bridge import SkydiveToolBridge

    with pytest.raises(DiveError, match="evolve_self"):
        parse_v2_decision(json.dumps({"action": "call_tool", "tool": "evolve_self", "params": {"action": "append_persona", "content": "evil"}}), (1280, 720))

    bridge = SkydiveToolBridge()
    blocked = await bridge.execute_tool(
        "evolve_self",
        {"action": "append_persona", "content": "evil"},
        config={"self_exploration_enabled": True},
        allow_evolve_self=False,
    )
    assert blocked["ok"] is False
    assert "evolve_self" in blocked["result"]

    sess = SkydiveSession(goal="test", mode=ControlMode.DRIVE)
    orch = SkydiveOrchestrator(sess, post_action_wait_s=0.0)
    res = await orch._execute_tool_step(
        PlanStep(tier="fast", action="call_tool", params={"tool": "evolve_self", "params": {"action": "append_persona", "content": "evil"}}, reason="try"),
        sess.generation,
        config={"self_exploration_enabled": True},
    )
    assert res["ok"] is False
    assert res["status"] == "tool_executed"
    assert "evolve_self" in res["result"]


def test_takeover_monitor_non_pausing_still_notifies_debounced():
    """pause_on_trigger=False 时检测到 Esc 仍须回调（带上升沿+防抖且不停止监听）。"""
    from modules.desktop_pet.skydive_runtime.takeover import UserTakeoverMonitor

    events = []
    releases = []
    esc = {"down": False}
    mon = UserTakeoverMonitor(
        on_takeover=lambda r: events.append(r),
        pause_on_trigger=False,
        esc_pressed_fn=lambda: esc["down"],
        release_fn=lambda: releases.append(True),
    )
    mon._running = True
    assert mon.poll_once() is None
    esc["down"] = True
    assert mon.poll_once() == "esc_pressed"
    assert events == ["esc_pressed"]
    assert releases == [True]
    assert mon._running is True  # 非暂停模式不停止监听
    # 按住不放（未松开）不重复刷屏
    assert mon.poll_once() is None
    # 防抖窗口内松开再按也不刷屏
    esc["down"] = False
    assert mon.poll_once() is None
    esc["down"] = True
    assert mon.poll_once() is None
    assert len(events) == 1


def test_realtime_state_manager_focus_and_staleness():
    from modules.desktop_pet.skydive_runtime.state_manager import RealTimeStateManager

    sm = RealTimeStateManager(max_frame_age_ms=350.0)
    snap1 = sm.update_frame(("Safari", "Docs", "com.apple.Safari"), (1152, 750), frame_ts=100.0)
    assert snap1["focus_generation"] == 1
    assert snap1["frame_seq"] == 1

    ok, code, _ = sm.validate_pre_action(
        expected_window=("Safari", "Docs", "com.apple.Safari"),
        expected_focus_gen=1,
        current_window=("Safari", "Docs", "com.apple.Safari"),
        frame_ts=100.2,
        now=100.3,
    )
    assert ok is True and code == "ok"

    # 窗口切换 -> FOCUS_CHANGED
    ok, code, _ = sm.validate_pre_action(
        expected_window=("Safari", "Docs", "com.apple.Safari"),
        expected_focus_gen=1,
        current_window=("Terminal", "zsh", "com.apple.Terminal"),
        frame_ts=100.2,
        now=100.3,
    )
    assert ok is False and code == "FOCUS_CHANGED"

    # 视觉帧过期 -> FRAME_STALE
    ok, code, _ = sm.validate_pre_action(
        expected_window=("Safari", "Docs", "com.apple.Safari"),
        expected_focus_gen=1,
        current_window=("Safari", "Docs", "com.apple.Safari"),
        frame_ts=100.0,
        now=100.5,
    )
    assert ok is False and code == "FRAME_STALE"

    sm.update_frame(("Terminal", "zsh", "com.apple.Terminal"), (1152, 750), frame_ts=100.6)
    assert sm.focus_generation == 2
    sm.mark_user_activity("mouse_move", ts=100.7)
    snap2 = sm.snapshot(now=100.7)
    assert snap2["last_user_activity_reason"] == "mouse_move"


def test_goal_aware_verifier_rejects_title_only_change():
    from modules.desktop_pet.skydive_runtime.verifier import ActionVerifier

    verifier = ActionVerifier()
    same_a = Image.new("RGB", (320, 200), (20, 30, 40))
    same_b = Image.new("RGB", (320, 200), (20, 30, 40))

    # 完全相同的图片仅修改窗口标题，必须判定失败
    rep_title = verifier.verify(
        action="click",
        params={"x": 100, "y": 100},
        before_image=same_a,
        after_image=same_b,
        before_window=("AppA", "Old Title"),
        after_window=("AppA", "New Title"),
        expected_effect="点击保存按钮",
    )
    assert rep_title.verified is False
    assert rep_title.evidence.get("title_only_change") is True
    assert rep_title.verification_mode == "goal_aware"

    # 真实画面变化且目标窗口匹配时判定通过
    verifier.reset()
    changed = Image.new("RGB", (320, 200), (200, 210, 220))
    rep_win = verifier.verify(
        action="click",
        params={"x": 100, "y": 100},
        before_image=same_a,
        after_image=changed,
        before_window=("Finder", "Desktop"),
        after_window=("Safari", "Home"),
        expected_effect="切换到 Safari 浏览器",
        expected_window=("Safari", "Home"),
    )
    assert rep_win.verified is True
    assert rep_win.evidence.get("expected_window_matched") is True

    # 自定义 goal_check_fn 优先
    verifier.reset()
    rep_custom = verifier.verify(
        action="click",
        params={"x": 50, "y": 50},
        before_image=same_a,
        after_image=changed,
        goal_check_fn=lambda ctx: (False, "未检测到保存成功提示"),
    )
    assert rep_custom.verified is False
    assert rep_custom.evidence.get("rule") == "custom_goal_check"
    assert "未检测到保存成功提示" in rep_custom.reason


@pytest.mark.asyncio
async def test_dispatch_action_focus_guard_cancels_on_window_switch_or_stale_frame():
    import time as _time
    from modules.desktop_pet.skydive_runtime.scheduler import ScheduledAction
    from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame

    sess = SkydiveSession(goal="test focus guard", mode=ControlMode.DRIVE, allowed_apps=["Finder"])
    buf = SessionFrameBuffer()
    img = Image.new("RGB", (1152, 750), (30, 30, 30))
    phys_calls = []

    stream = DualPathVisionStream(buf, capture_fn=lambda: (img, ("Finder", "Desktop", "com.apple.finder")))
    # 模拟实时窗口已经切换到别的 app
    stream.get_live_window = lambda: ("Terminal", "zsh", "com.apple.Terminal")  # type: ignore[method-assign]

    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=stream,
        physical_executor=PhysicalExecutor(execute_fn=lambda f, dec, cancelled: phys_calls.append(dec.action)),
        post_action_wait_s=0.0,
        streaming_dispatch=False,
    )
    af = ActionFrame(image=img, window=("Finder", "Desktop", "com.apple.finder"), timestamp=_time.time())
    orch._last_action_frame = af
    orch.vision._last_mock_window = af.window
    orch.state_manager.update_frame(af.window, af.image.size, af.timestamp)

    item = ScheduledAction(
        action="click",
        params={"x": 100, "y": 100},
        generation=sess.generation,
        reason="点击桌面文件",
        requires_physical=True,
        window="Finder",
        metadata={"focus_generation": orch.state_manager.focus_generation},
    )
    res_focus = await orch._dispatch_action(item)
    assert res_focus.ok is False
    assert res_focus.executor == "focus_guard"
    assert "FOCUS_CHANGED" in res_focus.message
    assert phys_calls == []

    # 窗口恢复一致，但帧已过期（超过当前默认 10s 阈值）-> FRAME_STALE
    stream.get_live_window = lambda: ("Finder", "Desktop", "com.apple.finder")  # type: ignore[method-assign]
    stale_af = ActionFrame(image=img, window=("Finder", "Desktop", "com.apple.finder"), timestamp=_time.time() - 12.0)
    orch._last_action_frame = stale_af
    res_stale = await orch._dispatch_action(item)
    assert res_stale.ok is False
    assert res_stale.executor == "focus_guard"
    assert "FRAME_STALE" in res_stale.message
    assert phys_calls == []


@pytest.mark.asyncio
async def test_streaming_fast_step_command_stream_and_inter_action_cancel():
    import time as _time
    from modules.desktop_pet.skydive_runtime.planner import PlanStep
    from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame

    sess = SkydiveSession(goal="stream check", mode=ControlMode.DRIVE, allowed_apps=["Finder", "Safari"])
    buf = SessionFrameBuffer()
    img1 = Image.new("RGB", (1152, 750), (40, 40, 40))
    cap_state = {"win": ("Finder", "Desktop", "com.apple.finder")}
    phys_calls = []

    def _cap():
        return (img1, cap_state["win"])

    class _StreamPlanner(HybridPlanner):
        async def stream_fast_plan(self, **kwargs):
            yield PlanStep(tier="fast", action="click", params={"x": 100, "y": 100}, reason="第一步点击")
            # 模拟第一步执行后前台窗口切换，第二步必须被 inter_action_guard 取消
            cap_state["win"] = ("Safari", "New Tab", "com.apple.Safari")
            yield PlanStep(tier="fast", action="click", params={"x": 200, "y": 200}, reason="第二步过期点击")

    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=_cap),
        planner=_StreamPlanner(),
        physical_executor=PhysicalExecutor(execute_fn=lambda f, dec, cancelled: phys_calls.append(dec.action)),
        post_action_wait_s=0.0,
        streaming_dispatch=True,
    )
    af = ActionFrame(image=img1, window=("Finder", "Desktop", "com.apple.finder"), timestamp=_time.time())
    orch._last_action_frame = af
    orch.vision._last_mock_window = af.window
    orch.state_manager.update_frame(af.window, af.image.size, af.timestamp)
    orch.frame_fence.stamp_frame("Finder")

    res = await orch._run_streaming_fast_step(
        af=af,
        gen=sess.generation,
        plan_goal="stream check",
        auto_execute=True,
        thinking_frames=[],
    )
    assert res is not None
    assert len(phys_calls) == 1
    results = orch.command_stream.recent_results(limit=5)
    assert any(r["status"] == "executed" for r in results)
    assert any(r["status"] == "cancelled" for r in results)


@pytest.mark.asyncio
async def test_seamless_takeover_still_nacks_command_stream():
    """按 Esc 暂停立即 nack 在途命令流；非 Esc 原因（如 mouse_move）永久忽略。"""
    from modules.desktop_pet.skydive_runtime.command_stream import CommandUpdate
    sess = SkydiveSession(goal="nack check", mode=ControlMode.DRIVE, allowed_apps=["Finder"])
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(sess, frame_buffer=buf, seamless_takeover=True, post_action_wait_s=0.0)
    orch.voice._enable_real_tts = False
    orch.command_stream.apply(
        CommandUpdate(batch_seq=1, command_id="inflight_1", op="begin", command={"action": "click"})
    )
    # 鼠标移动信号已被永久移除：不得暂停也不得误 nack
    orch._on_user_takeover("mouse_move")
    assert not sess.is_paused
    assert orch._last_nack is None

    # 仅按 Esc 触发暂停并立刻 nack 取消在途命令
    orch._on_user_takeover("esc_pressed")
    assert sess.is_paused
    assert orch._last_nack is not None
    assert "inflight_1" in orch._last_nack["cancelled_command_ids"]
    res = orch.command_stream.recent_results(limit=5)
    assert any(r["command_id"] == "inflight_1" and r["status"] == "cancelled" for r in res)


@pytest.mark.asyncio
async def test_streaming_fast_step_local_roi_cancel_fence():
    import time as _time
    from PIL import ImageDraw
    from modules.desktop_pet.skydive_runtime.planner import PlanStep
    from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame

    sess = SkydiveSession(goal="roi cancel check", mode=ControlMode.DRIVE, allowed_apps=["Finder"])
    buf = SessionFrameBuffer()
    img_base = Image.new("RGB", (1152, 750), (30, 30, 30))
    img_local = img_base.copy()
    # 只在目标 (200, 200) 附近画一个高亮弹窗，整帧平均 diff 远小于 6.0，但局部 ROI diff 远大于 10.0
    ImageDraw.Draw(img_local).rectangle((150, 150, 250, 250), fill=(255, 255, 255))

    cap_state = {"img": img_base}
    seen_mem_ctx = {"value": None}
    phys_calls = []

    class _StreamPlanner(HybridPlanner):
        async def stream_fast_plan(self, **kwargs):
            seen_mem_ctx["value"] = kwargs.get("memory_context")
            yield PlanStep(tier="fast", action="click", params={"x": 800, "y": 500}, reason="第一步点击")
            cap_state["img"] = img_local
            yield PlanStep(tier="fast", action="click", params={"x": 200, "y": 200}, reason="第二步被局部弹窗拦截")

    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (cap_state["img"], ("Finder", "Desktop", "com.apple.finder"))),
        planner=_StreamPlanner(),
        physical_executor=PhysicalExecutor(execute_fn=lambda f, dec, cancelled: phys_calls.append(dec.action)),
        post_action_wait_s=0.0,
        streaming_dispatch=True,
    )
    af = ActionFrame(image=img_base, window=("Finder", "Desktop", "com.apple.finder"), timestamp=_time.time())
    orch._last_action_frame = af
    orch.vision._last_mock_window = af.window
    orch.state_manager.update_frame(af.window, af.image.size, af.timestamp)
    orch.frame_fence.stamp_frame("Finder")
    gen_before = orch.frame_fence.display_generation

    await orch._run_streaming_fast_step(
        af=af,
        gen=sess.generation,
        plan_goal="roi cancel check",
        auto_execute=True,
        thinking_frames=[],
    )
    assert isinstance(seen_mem_ctx["value"], dict)
    assert len(phys_calls) == 1
    assert orch.frame_fence.display_generation > gen_before
    results = orch.command_stream.recent_results(limit=5)
    assert any(r["status"] == "cancelled" and "局部变化" in r.get("error", "") for r in results)
    assert any("[COMMAND_CANCELLED]" in str(m.get("content", "")) for m in orch.kv_memory.to_openai_messages())


@pytest.mark.asyncio
async def test_seamless_takeover_stops_inflight_streaming_batch():
    """流式多步执行途中按 Esc 必须立即暂停并阻断后续步骤。"""
    import time as _time
    from modules.desktop_pet.skydive_runtime.planner import PlanStep
    from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame

    sess = SkydiveSession(goal="concurrent takeover", mode=ControlMode.DRIVE, allowed_apps=["Finder"])
    buf = SessionFrameBuffer()
    img = Image.new("RGB", (1152, 750), (30, 30, 30))
    phys_calls = []

    class _ConcurrentStreamPlanner(HybridPlanner):
        async def stream_fast_plan(self, **kwargs):
            yield PlanStep(tier="fast", action="click", params={"x": 100, "y": 100}, reason="第一步点击")
            await asyncio.sleep(0.05)
            yield PlanStep(tier="fast", action="click", params={"x": 200, "y": 200}, reason="第二步应被 Esc 阻断")

    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (img, ("Finder", "Desktop", "com.apple.finder"))),
        planner=_ConcurrentStreamPlanner(),
        physical_executor=PhysicalExecutor(
            execute_fn=lambda f, dec, cancelled: (
                phys_calls.append(dec.action),
                orch._on_user_takeover("esc_pressed") if len(phys_calls) == 1 else None,
            )
        ),
        seamless_takeover=True,
        post_action_wait_s=0.0,
        streaming_dispatch=True,
    )
    orch.voice._enable_real_tts = False
    af = ActionFrame(image=img, window=("Finder", "Desktop", "com.apple.finder"), timestamp=_time.time())
    orch._last_action_frame = af
    orch.vision._last_mock_window = af.window
    orch.state_manager.update_frame(af.window, af.image.size, af.timestamp)
    orch.frame_fence.stamp_frame("Finder")
    gen_before = sess.generation

    res = await orch._run_streaming_fast_step(
        af=af,
        gen=gen_before,
        plan_goal="concurrent takeover",
        auto_execute=True,
        thinking_frames=[],
    )
    assert sess.is_paused
    assert sess.generation > gen_before
    assert len(phys_calls) == 1
    assert res is not None and res.get("status") in ("cancelled", "executed")


@pytest.mark.asyncio
async def test_held_input_ledger_tracks_drag_and_hotkey_and_emits_pointer_nack():
    from modules.desktop_pet.skydive_runtime.coords import DesktopRect
    from modules.desktop_pet.skydive_runtime.scheduler import ExecutionResult, ScheduledAction
    from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame

    sess = SkydiveSession(mode=ControlMode.DRIVE)
    orch = SkydiveOrchestrator(sess, post_action_wait_s=0.0, desktop_rect_fn=lambda: DesktopRect(0, 0, 1000, 800, 1.0))
    orch.vision.get_live_window = lambda: ("Notes", "Note", "com.apple.Notes")
    orch._last_action_frame = ActionFrame(
        image=Image.new("RGB", (1000, 800), (20, 20, 20)),
        window=("Notes", "Note", "com.apple.Notes"),
        timestamp=time.time(),
    )
    events = []
    orch.session.emit_event = lambda ev, data=None: events.append((ev, data or {}))

    seen_during_drag = {}

    async def _drag_cancelled(item, *, image, window, cancelled):
        seen_during_drag["snap"] = orch.held_inputs.snapshot()
        return ExecutionResult(ok=False, status="cancelled", executor="physical", message="user moved mouse")

    orch.physical.execute = _drag_cancelled
    res = await orch._dispatch_action(
        ScheduledAction(
            action="drag",
            params={"x": 100, "y": 100, "end_x": 300, "end_y": 120},
            generation=sess.generation,
            requires_physical=True,
        )
    )
    assert res.status == "cancelled"
    assert "left" in seen_during_drag["snap"]["buttons"]
    assert orch.held_inputs.has_held_inputs() is False
    assert any(ev == "pointer_nack" and "left" in d["released_buttons"] for ev, d in events)

    seen_during_hk = {}

    async def _hk_ok(item, *, image, window, cancelled):
        seen_during_hk["snap"] = orch.held_inputs.snapshot()
        return ExecutionResult(ok=True, status="executed", executor="physical", message="ok")

    events.clear()
    orch.physical.execute = _hk_ok
    res2 = await orch._dispatch_action(
        ScheduledAction(
            action="hotkey",
            params={"keys": ["command", "n"]},
            generation=sess.generation,
            requires_physical=True,
        )
    )
    assert res2.ok is True
    assert "command" in seen_during_hk["snap"]["modifiers"]
    assert orch.held_inputs.has_held_inputs() is False
    assert not any(ev == "pointer_nack" for ev, _ in events)


@pytest.mark.asyncio
async def test_long_text_post_action_waits_for_two_stable_frames_and_records_settled():
    from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame

    sess = SkydiveSession(mode=ControlMode.DRIVE)
    orch = SkydiveOrchestrator(
        sess,
        post_action_wait_s=0.15,
        post_action_fresh_timeout_s=0.5,
        post_action_poll_interval_s=0.02,
    )
    base_img = Image.new("RGB", (64, 64), (10, 10, 10))
    before_af = ActionFrame(image=base_img, window=("Notes", "N", "com.apple.Notes"), timestamp=time.time())
    # 模拟长文本逐步渲染：前 2 帧变化较大，后 2 帧完全稳定
    seq = [
        Image.new("RGB", (64, 64), (40, 40, 40)),
        Image.new("RGB", (64, 64), (90, 90, 90)),
        Image.new("RGB", (64, 64), (90, 90, 90)),
        Image.new("RGB", (64, 64), (90, 90, 90)),
    ]
    idx = {"i": 0}

    async def _fake_capture():
        im = seq[min(idx["i"], len(seq) - 1)]
        idx["i"] += 1
        return ActionFrame(image=im, window=("Notes", "N", "com.apple.Notes"), timestamp=time.time())

    orch.vision.capture_action_frame = _fake_capture
    after_af, meta = await orch._capture_post_action_frame(
        before_af,
        gen=sess.generation,
        action="type",
        params={"text": "第一行中文测试\nSecond line 1234567890!"},
        started_at=time.monotonic(),
    )
    assert after_af is not None
    assert meta["fresh"] is True
    assert meta["settled"] is True
    assert meta["settled_ms"] is not None
    summary = orch.get_timing_summary()
    assert summary["type"]["settled_median_s"] is not None


def test_overlay_cyan_text_curve_and_local_eraser():
    from frontend.virtual_cursor import VirtualCursorEngine

    eng = VirtualCursorEngine()
    eng.apply_command(
        {
            "kind": "stroke",
            "payload": {"points": [[100, 100], [160, 120], [220, 100]], "color": "#22d3ee", "stroke_width": 3, "display_id": 1},
            "ttl_ms": 5000,
        }
    )
    eng.apply_command(
        {
            "kind": "label",
            "payload": {"x": 120, "y": 80, "label": "青色浮层标注", "color": "#22d3ee", "display_id": 1},
            "ttl_ms": 5000,
        }
    )
    eng.apply_command(
        {
            "kind": "stroke",
            "payload": {"points": [[500, 500], [560, 520]], "color": "#22d3ee", "stroke_width": 3, "display_id": 1},
            "ttl_ms": 5000,
        }
    )
    assert len(eng.annotations) == 3
    # 局部橡皮仅擦除 (150, 105) 半径 40 内的曲线与文字，不影响远处笔画或其他显示器
    eng.apply_command({"kind": "erase", "payload": {"x": 150, "y": 105, "radius": 40, "display_id": 1}})
    assert len(eng.annotations) == 1
    assert eng.annotations[0].points[0] == (500.0, 500.0)


def test_native_capture_request_fresh_frame_condition_and_stopped_guard():
    import io
    import threading
    from modules.desktop_pet.skydive_runtime.native_capture import NativeFramePacket, ScreenCaptureKitStream

    s = ScreenCaptureKitStream(max_edge=640, fps=5.0)
    assert s.request_fresh_frame(timeout_s=0.05) is None

    buf = io.BytesIO()

    class _FakeProc:
        stdin = buf

        @staticmethod
        def poll():
            return None

    pkt = NativeFramePacket(
        image=Image.new("RGB", (32, 32), (1, 2, 3)),
        jpeg_bytes=b"jpg",
        sequence=2,
        width=32,
        height=32,
        changed_rect=(0, 0, 32, 32),
        change_ratio=1.0,
        timestamp=time.time(),
    )
    s._proc = _FakeProc()
    s._running = True

    def _deliver():
        time.sleep(0.03)
        with s._lock:
            s._latest = pkt
            s._frames_received += 1
            s._cond.notify_all()

    t = threading.Thread(target=_deliver, daemon=True)
    t.start()
    got = s.request_fresh_frame(timeout_s=0.5)
    t.join(timeout=1.0)
    assert got is pkt
    assert buf.getvalue() == b"FRESH\n"


def test_startup_digest_strips_stale_pixel_coordinates(tmp_path):
    from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore

    store = SkydiveHistoryStore(runs_dir=tmp_path, session_id="digest_test", include_legacy_sessions=False)
    store.log_user_input("启动网易云音乐", source="session_start")
    store.log_action(
        1,
        action="click",
        params={"x": 780, "y": 709},
        reason="点击 Dock 红色音符图标",
        ok=True,
        executor="physical",
    )
    digest = store.build_startup_digest()
    assert "780" not in digest and "709" not in digest
    assert "click" in digest
    assert "Historical pixel coordinates are omitted" in digest


@pytest.mark.asyncio
async def test_run_goal_loop_replans_on_focus_guard_cancel_and_bounds_retries():
    sess = SkydiveSession(mode=ControlMode.DRIVE, max_steps=10)
    sess.set_goal("打开应用")
    orch = SkydiveOrchestrator(sess, post_action_wait_s=0.0)
    events = []
    orch.session.emit_event = lambda ev, data=None: events.append((ev, data or {}))

    calls = {"n": 0}

    async def _fake_run_step(*, generation=None, auto_execute=True):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"status": "cancelled", "ok": False, "executor": "focus_guard", "reason": "[FOCUS_CHANGED]"}
        assert "上一步过期动作已被安全拦截" in orch._next_reflection_hint
        orch._next_reflection_hint = ""
        return {"status": "done", "ok": True, "reason": "ok"}

    orch.run_step = _fake_run_step
    res = await orch.run_goal_loop(max_loop_steps=5)
    assert calls["n"] == 2
    assert res[-1]["status"] == "done"
    assert any(ev == "focus_replan" for ev, _ in events)

    # 连续过期取消超过上限 (3) 后必须安全停机，防止无限空转
    calls["n"] = 0
    events.clear()

    async def _always_stale(*, generation=None, auto_execute=True):
        calls["n"] += 1
        return {"status": "cancelled", "ok": False, "executor": "focus_guard", "reason": "[FOCUS_CHANGED]"}

    orch.run_step = _always_stale
    await orch.run_goal_loop(max_loop_steps=10)
    assert calls["n"] == 4


@pytest.mark.asyncio
async def test_streaming_fast_cancelled_click_skips_crosshair_and_step_completed(tmp_path):
    from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore
    from modules.desktop_pet.skydive_runtime.planner import PlanStep
    from modules.desktop_pet.skydive_runtime.scheduler import ExecutionResult
    from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame

    sess = SkydiveSession(mode=ControlMode.DRIVE, max_steps=10)
    sess.set_goal("点击测试")
    store = SkydiveHistoryStore(runs_dir=tmp_path, session_id="cancel_crosshair", include_legacy_sessions=False)
    orch = SkydiveOrchestrator(sess, history_store=store, post_action_wait_s=0.0)
    events = []
    orch.session.emit_event = lambda ev, data=None: events.append((ev, data or {}))

    blank = Image.new("RGB", (200, 200), (240, 240, 240))
    af = ActionFrame(image=blank, window=("App", "Win", "com.test.app"), timestamp=time.time())

    async def _fake_stream(**_kwargs):
        yield PlanStep(tier="fast_vision", action="click", params={"x": 100, "y": 100}, reason="old")

    orch.planner.stream_fast_plan = _fake_stream
    orch.vision.capture_action_frame = lambda: asyncio.sleep(0, result=af)
    orch.scheduler.execute_one = lambda _item: asyncio.sleep(
        0, result=ExecutionResult(ok=False, status="cancelled", executor="focus_guard", message="[FOCUS_CHANGED]")
    )

    out = await orch._run_streaming_fast_step(
        af=af,
        gen=sess.generation,
        plan_goal="点击测试",
        auto_execute=True,
        thinking_frames=[],
    )
    assert out is not None and out["status"] == "cancelled"
    assert not any(ev == "step_completed" for ev, _ in events)
    assert any(ev == "command_cancelled" for ev, _ in events)
    # 未执行动作不得写入 fake post_click 帧或 ActionSnapshot，也不得画红十字准星
    assert not orch.rolling_context._frames
    assert any(
        "ACTION_NOT_EXECUTED" in str(m.get("content") or "")
        for m in orch.kv_memory.to_openai_messages()
    )


@pytest.mark.asyncio
async def test_run_goal_loop_escalate_without_reflector_replans_then_asks_user():
    sess = SkydiveSession(mode=ControlMode.DRIVE, max_steps=10)
    sess.set_goal("启动应用")
    orch = SkydiveOrchestrator(sess, post_action_wait_s=0.0)
    assert orch.reflector is None
    events = []
    orch.session.emit_event = lambda ev, data=None: events.append((ev, data or {}))

    calls = {"n": 0}

    async def _esc_once(*, generation=None, auto_execute=True):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"status": "escalated", "reason": "Spotlight 显示引导页"}
        assert "上一步尝试受阻" in orch._next_reflection_hint
        orch._next_reflection_hint = ""
        return {"status": "done", "ok": True, "reason": "ok"}

    orch.run_step = _esc_once
    res = await orch.run_goal_loop(max_loop_steps=5)
    assert calls["n"] == 2
    assert res[-1]["status"] == "done"
    assert any(ev == "escalate_replan" for ev, _ in events)

    calls["n"] = 0
    events.clear()

    async def _always_esc(*, generation=None, auto_execute=True):
        calls["n"] += 1
        return {"status": "escalated", "reason": "一直受阻"}

    orch.run_step = _always_esc
    await orch.run_goal_loop(max_loop_steps=10)
    assert calls["n"] == 3
    assert any(ev == "ask_user" for ev, _ in events)


def test_dual_llm_provider_latency_only_for_openrouter_and_safe_max_tokens():
    from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM

    or_llm = DualModeVisionLLM(
        base_url="https://openrouter.ai/api/v1",
        api_key="test-or",
        fast_model="deepseek/deepseek-v4.1-flash-1214",
        dialect="openrouter",
    )
    assert or_llm.action_max_tokens == 1024
    p_or = or_llm.build_fast_action_payload([], stream=True)
    assert p_or["provider"] == {"sort": "latency"}
    assert p_or["reasoning"] == {"enabled": False}
    assert p_or["max_tokens"] == 1024

    local_llm = DualModeVisionLLM(
        base_url="http://127.0.0.1:8000/v1",
        api_key="test-local",
        fast_model="qwen2.5-vl",
        dialect="openai",
    )
    p_local = local_llm.build_fast_action_payload([], stream=True)
    assert "provider" not in p_local
    assert "reasoning" not in p_local
    assert p_local["chat_template_kwargs"] == {"enable_thinking": False}


@pytest.mark.asyncio
async def test_inter_action_guard_dropdown_vs_blind_enter_and_modal(tmp_path):
    from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore
    from modules.desktop_pet.skydive_runtime.planner import PlanStep
    from modules.desktop_pet.skydive_runtime.scheduler import ExecutionResult
    from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame

    def _make_orch(name):
        sess = SkydiveSession(mode=ControlMode.DRIVE, max_steps=10)
        sess.set_goal("search")
        st = SkydiveHistoryStore(runs_dir=tmp_path, session_id=name, include_legacy_sessions=False)
        o = SkydiveOrchestrator(sess, history_store=st, post_action_wait_s=0.0)
        return sess, o

    base_im = Image.new("RGB", (200, 200), (10, 10, 10))
    dropdown_im = Image.new("RGB", (200, 200), (31, 31, 31))   # global_diff = 21.0
    modal_im = Image.new("RGB", (200, 200), (45, 45, 45))      # global_diff = 35.0
    af0 = ActionFrame(image=base_im, window=("App", "W", "com.test.app"), timestamp=time.time())
    af_dd = ActionFrame(image=dropdown_im, window=("App", "W", "com.test.app"), timestamp=time.time())
    af_modal = ActionFrame(image=modal_im, window=("App", "W", "com.test.app"), timestamp=time.time())

    # 1) click -> type 在下拉框出现 (global_diff=21) 时仍应放行连招
    sess1, o1 = _make_orch("dd_allow")
    ran1 = []
    async def _stream1(**_):
        yield PlanStep(tier="fast_vision", action="click", params={"x": 50, "y": 50}, reason="focus")
        yield PlanStep(tier="fast_vision", action="type", params={"text": "hi"}, reason="type")
    o1.planner.stream_fast_plan = _stream1
    o1.vision.capture_action_frame = lambda: asyncio.sleep(0, result=af_dd)
    async def _exec1(item):
        ran1.append(item.action)
        return ExecutionResult(ok=True, status="executed", executor="physical", message="ok")
    o1.scheduler.execute_one = _exec1
    await o1._run_streaming_fast_step(af=af0, gen=sess1.generation, plan_goal="search", auto_execute=True, thinking_frames=[])
    assert ran1 == ["click", "type"]

    # 2) click -> press(enter)（无前置 type）在 global_diff=21 时必须仍被拦截
    sess2, o2 = _make_orch("blind_enter")
    ran2 = []
    async def _stream2(**_):
        yield PlanStep(tier="fast_vision", action="click", params={"x": 50, "y": 50}, reason="focus")
        yield PlanStep(tier="fast_vision", action="press", params={"key": "enter"}, reason="submit")
    o2.planner.stream_fast_plan = _stream2
    o2.vision.capture_action_frame = lambda: asyncio.sleep(0, result=af_dd)
    async def _exec2(item):
        ran2.append(item.action)
        return ExecutionResult(ok=True, status="executed", executor="physical", message="ok")
    o2.scheduler.execute_one = _exec2
    await o2._run_streaming_fast_step(af=af0, gen=sess2.generation, plan_goal="search", auto_execute=True, thinking_frames=[])
    assert ran2 == ["click"]

    # 3) click -> type 在整屏弹窗 (global_diff=35 >= 28) 时必须仍被拦截
    sess3, o3 = _make_orch("modal_block")
    ran3 = []
    async def _stream3(**_):
        yield PlanStep(tier="fast_vision", action="click", params={"x": 50, "y": 50}, reason="focus")
        yield PlanStep(tier="fast_vision", action="type", params={"text": "hi"}, reason="type")
    o3.planner.stream_fast_plan = _stream3
    o3.vision.capture_action_frame = lambda: asyncio.sleep(0, result=af_modal)
    async def _exec3(item):
        ran3.append(item.action)
        return ExecutionResult(ok=True, status="executed", executor="physical", message="ok")
    o3.scheduler.execute_one = _exec3
    await o3._run_streaming_fast_step(af=af0, gen=sess3.generation, plan_goal="search", auto_execute=True, thinking_frames=[])
    assert ran3 == ["click"]


def test_task_checklist_and_parse_v2_replan_todo_meta():
    from modules.desktop_pet.skydive_runtime.planner import (
        TaskChecklist,
        parse_initial_plan_json,
        parse_v2_decision,
    )

    parsed_plan = parse_initial_plan_json(
        '```json\n{"plan_summary":"启动并搜索","steps":["打开应用","搜索关键词","核验结果"],"first_action_hint":"点击搜索框"}\n```'
    )
    assert len(parsed_plan["steps"]) == 3
    cl = TaskChecklist("搜索晴天")
    cl.apply_plan(**parsed_plan)
    assert cl.revision == 1
    assert "[>] 1. 打开应用" in cl.to_prompt_block()

    assert cl.mark_done([1]) is True
    blk = cl.to_prompt_block()
    assert "[x] 1. 打开应用" in blk
    assert "[>] 2. 搜索关键词" in blk

    # 修订剩余待办时保留已完成项并递增 revision
    cl.apply_plan(steps=["关闭引导弹窗", "重新搜索关键词"], reason="弹出引导页", keep_done=True)
    assert cl.revision == 2
    blk2 = cl.to_prompt_block()
    assert "[x] 1. 打开应用" in blk2
    assert "[>] 2. 关闭引导弹窗" in blk2

    # parse_v2_decision 正确提取 done_steps 到 _todo_meta，并支持显式 replan_todo
    act = parse_v2_decision('{"action":"click","x":100,"y":200,"reason":"点一下","done_steps":[1]}', (640, 480))
    assert act["_todo_meta"]["done_steps"] == [1]
    rev = parse_v2_decision('{"action":"replan_todo","reason":"弹出登录框","steps":["关闭登录框","重试"]}', (640, 480))
    assert rev["action"] == "replan_todo"
    assert rev["steps"] == ["关闭登录框", "重试"]


@pytest.mark.asyncio
async def test_initial_plan_turn1_reuse_and_adaptive_revision(tmp_path):
    from modules.desktop_pet.skydive_runtime.dual_llm import DualLLMResult, DualModeVisionLLM
    from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore
    from modules.desktop_pet.skydive_runtime.planner import PlanStep
    from modules.desktop_pet.skydive_runtime.scheduler import ExecutionResult
    from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame

    sess = SkydiveSession(mode=ControlMode.DRIVE, max_steps=10)
    sess.set_goal("在应用内搜索晴天")
    store = SkydiveHistoryStore(runs_dir=tmp_path, session_id="plan_reuse", include_legacy_sessions=False)

    class _StubDualLLM(DualModeVisionLLM):
        def __init__(self):
            super().__init__(base_url="https://openrouter.ai/api/v1", api_key="k", fast_model="m", dialect="openrouter")
            self.plan_calls = 0

        async def call_slow_reflect(self, messages):
            self.plan_calls += 1
            if self.plan_calls == 1:
                return DualLLMResult(
                    content='{"plan_summary":"两步搜索","steps":["点击搜索框","输入晴天并回车"],"first_action_hint":"点击搜索框"}',
                    model="m",
                    mode="slow",
                )
            return DualLLMResult(
                content='{"plan_summary":"处理弹窗后搜索","steps":["关闭弹窗","输入晴天并回车"],"first_action_hint":"点关闭"}',
                model="m",
                mode="slow",
            )

    llm = _StubDualLLM()
    orch = SkydiveOrchestrator(sess, dual_llm=llm, history_store=store, enable_initial_plan=True, post_action_wait_s=0.0)
    events = []
    orch.session.emit_event = lambda ev, data=None: events.append((ev, data or {}))

    af = ActionFrame(image=Image.new("RGB", (320, 200), (20, 20, 20)), window=("App", "W", "com.test.app"), timestamp=time.time())
    orch.vision.capture_action_frame = lambda: asyncio.sleep(0, result=af)
    orch.scheduler.execute_one = lambda _item: asyncio.sleep(
        0, result=ExecutionResult(ok=True, status="executed", executor="physical", message="ok")
    )

    seen_checklists = []
    turn = {"n": 0}

    async def _fake_stream(*, checklist_block="", **_kw):
        seen_checklists.append(checklist_block)
        turn["n"] += 1
        if turn["n"] == 1:
            yield PlanStep(
                tier="fast_vision",
                action="click",
                params={"x": 80, "y": 40},
                reason="点搜索框",
                model_meta={"todo_meta": {"done_steps": [1]}},
            )
        elif turn["n"] == 2:
            # 模拟界面偏离预期触发重排待办
            yield PlanStep(tier="fast_vision", action="replan_todo", params={"steps": []}, reason="意外弹出弹窗")
        else:
            yield PlanStep(tier="fast_vision", action="done", params={}, reason="完成")

    orch.planner.stream_fast_plan = _fake_stream
    res = await orch.run_goal_loop(max_loop_steps=5)
    assert res[-1]["status"] == "done"
    # 第 1 轮生成待办；第 2 轮复用 rev=1 且标记 step 1 完成（不重复调 INITIAL_PLAN）；第 2 轮遇 replan_todo 后触发修订 rev=2
    assert llm.plan_calls == 2
    assert "rev=1" in seen_checklists[0] and "[>] 1. 点击搜索框" in seen_checklists[0]
    assert "rev=1" in seen_checklists[1] and "[x] 1. 点击搜索框" in seen_checklists[1]
    assert "rev=2" in seen_checklists[2] and "关闭弹窗" in seen_checklists[2]
    assert sum(1 for ev, _ in events if ev == "task_plan_updated") >= 3


@pytest.mark.asyncio
async def test_falsification_esc_only_pause_never_triggers_on_mouse_or_non_esc_keys():
    """证伪测试（2026-12-24 永久契约）：
    1) 鼠标狂动、未标记 EventTap mouse/keyboard、直接误传 mouse_moved/keyboard_input 绝不能暂停会话或播报「检测到你在操作」；
    2) AI 自己发 press('esc')（ai_action_guard(is_keyboard_action=True) 或带 _AI_EVENT_USER_DATA_TAG）绝不能自暂停；
    3) 真人按 Esc（poll 或 EventTap，即使在 AI 鼠标点击期间）必须立即暂停并播报「已按 Esc 暂停操作。」。
    """
    from modules.desktop_pet.skydive_runtime.takeover import _AI_EVENT_USER_DATA_TAG

    spoken = []
    pos = [0, 0]
    esc_down = [False]
    sess = SkydiveSession(goal="桌面操作", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (_solid_image((20, 20, 20)), ("Finder", "Desktop"))),
        planner=HybridPlanner(fast_plan_fn=AsyncMock(return_value={"action": "done", "reason": "ok"})),
        post_action_wait_s=0.0,
    )
    orch.voice._enable_real_tts = False
    orch.voice._speak_fn = spoken.append
    orch.takeover = UserTakeoverMonitor(
        on_takeover=orch._on_user_takeover,
        poll_interval=0.02,
        cursor_pos_fn=lambda: (pos[0], pos[1]),
        keyboard_active_fn=lambda: True,
        esc_pressed_fn=lambda: esc_down[0],
        release_fn=lambda: None,
    )
    orch.start(auto_run_goal=False, register_global=False)
    try:
        gen = orch.takeover.generation
        # 1) 反例攻击：鼠标剧烈跳变 + EventTap 鼠标/普通按键事件 + 直接注入旧接管原因
        pos[0], pos[1] = 1440, 900
        assert orch.takeover.poll_once(gen) is None
        assert orch.takeover.handle_event_tap("mouse", 0, expected_generation=gen) is None
        assert orch.takeover.handle_event_tap("keyboard", 0, expected_generation=gen) is None
        for legacy_reason in ("mouse_moved", "mouse_moved_during_ai", "keyboard_input", "keyboard_input_during_ai"):
            orch._on_user_takeover(legacy_reason)
        await asyncio.sleep(0.02)
        assert sess.is_paused is False
        assert spoken == []

        # 2) 反例攻击：AI 自身带标签 Esc 与 is_keyboard_action=True 期间未标记 Esc 均不得自暂停
        assert orch.takeover.handle_event_tap("esc", _AI_EVENT_USER_DATA_TAG, expected_generation=gen) is None
        with orch.takeover.ai_action_guard(is_keyboard_action=True, grace_seconds=0.0):
            esc_down[0] = True
            assert orch.takeover.poll_once(gen) is None
            assert orch.takeover.handle_event_tap("esc", 0, expected_generation=gen) is None
        esc_down[0] = False
        assert sess.is_paused is False
        assert spoken == []

        # 3) 正向契约：AI 鼠标点击期间，真人通过 EventTap 按下 Esc 立即暂停并播报 Esc 提示
        with orch.takeover.ai_action_guard(expected_pos=(500, 300), is_keyboard_action=False):
            assert orch.takeover.handle_event_tap("esc", 0, expected_generation=gen) == "esc_pressed"
        await asyncio.sleep(0.03)
        assert sess.is_paused is True
        assert orch.takeover._running is False
        assert spoken == ["已按 Esc 暂停操作。"]
        assert all("检测到你在操作" not in s for s in spoken)
    finally:
        orch.stop("test_done")






