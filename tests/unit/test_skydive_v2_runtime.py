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
    AccessibilityExecutor,
    BrowserExecutor,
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
    pos = [100, 100]
    released = []
    takeovers = []

    mon = UserTakeoverMonitor(
        on_takeover=takeovers.append,
        poll_interval=0.02,
        move_threshold_px=10.0,
        cursor_pos_fn=lambda: (pos[0], pos[1]),
        keyboard_active_fn=lambda: False,
        release_fn=lambda: released.append(True),
    )
    assert mon.poll_once() is None  # 建立初始基准

    # AI 自己移动鼠标（在 ai_action_guard 内）→ 不得误触发用户接管
    with mon.ai_action_guard(expected_pos=(400, 300)):
        pos[0], pos[1] = 400, 300
        assert mon.poll_once() is None
    assert takeovers == []

    # 用户突然把鼠标拉走 → 立即接管并释放按键，延迟远低于 100ms
    pos[0], pos[1] = 520, 340
    reason = mon.poll_once()
    assert reason == "mouse_moved"
    assert takeovers == ["mouse_moved"]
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
    assert r1.retry_strategy == "switch_accessibility"

    # 连续同一坐标点击无反应 → 触发死循环检测
    r2 = verifier.verify(
        action="click",
        params={"x": 202, "y": 151},
        before_image=same_img,
        after_image=same_img,
        executor="accessibility_macos",
    )
    assert r2.verified is False and r2.loop_detected is True and r2.retry_strategy == "ask_user"


# ═════════════════════════════════════════════════════════════════════════════
# 第四阶段：后台控件执行、隐私与高风险确认、总控编排与 API 集成
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_background_accessibility_and_browser_executors_do_not_move_physical_mouse():
    ax = AccessibilityExecutor(
        platform_override="darwin",
        macos_backend=lambda action, params: (True, f"AXPress({params['x']},{params['y']})"),
    )
    res_ax = await ax.execute(ScheduledAction(action="click", params={"x": 120, "y": 80}, generation=1))
    assert res_ax.ok is True
    assert res_ax.data["moved_physical_mouse"] is False

    br = BrowserExecutor(dispatch_fn=AsyncMock(return_value=(True, "CDP clicked")))
    res_br = await br.execute(ScheduledAction(action="click", params={"x": 50, "y": 60}, generation=1))
    assert res_br.ok is True and res_br.data["moved_physical_mouse"] is False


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
    ax = AccessibilityExecutor(
        platform_override="darwin",
        macos_backend=lambda action, params: (True, "AX ok"),
    )
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=fake_capture),
        planner=HybridPlanner(fast_plan_fn=fast_plan),
        accessibility_executor=ax,
        post_action_wait_s=0.0,
    )

    # 1) 普通后台操作：自动通过 Accessibility 执行且视觉验证通过
    r1 = await orch.handle_instruction("帮我点一下运行按钮")
    assert r1["status"] == "executed" and r1["executor"] == "accessibility_macos"
    assert r1["verification"]["verified"] is True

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
    assert mgr._global_overlay_queues == before


# ═════════════════════════════════════════════════════════════════════════════
# Skydive 2.1 专项集成回归（覆盖审查发现的全部 P0/P1 严重缺陷）
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_p0_02_fast_command_enter_respects_auto_execute_false():
    """P0-02：auto_execute=False 时发送「按回车」必须等待确认，调用执行器 0 次。"""
    sess = SkydiveSession(goal="", mode=ControlMode.BACKGROUND, allowed_apps=["PyCharm"])
    exec_calls = []
    ax = AccessibilityExecutor(
        platform_override="darwin",
        macos_backend=lambda action, params: (exec_calls.append((action, params)) or True, "ok"),
    )
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (_solid_image((30, 30, 30)), ("PyCharm", "Editor"))),
        accessibility_executor=ax,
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

    ax = AccessibilityExecutor(
        platform_override="darwin",
        macos_backend=lambda action, params: (exec_calls.append((action, params)) or True, "ok"),
    )
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=fake_capture),
        planner=HybridPlanner(fast_plan_fn=AsyncMock(return_value={"action": "click", "x": 100, "y": 100, "reason": "点按钮"})),
        accessibility_executor=ax,
        post_action_wait_s=0.0,
    )

    r1 = await orch.handle_instruction("点一下按钮", auto_execute=False)
    assert r1["status"] == "waiting_approval" and r1["approval"]

    # 审批期间切换到 OtherApp → 重新取帧时立即拒绝，绝不调用后台执行器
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

    # 3) P1-07：AI 操作期间用户横向抢鼠标或按键盘，不再存在监听盲区
    pos = [100, 100]
    kb = [False]
    takeovers = []
    mon = UserTakeoverMonitor(
        on_takeover=takeovers.append,
        corridor_tolerance_px=40.0,
        cursor_pos_fn=lambda: (pos[0], pos[1]),
        keyboard_active_fn=lambda: kb[0],
        release_fn=lambda: None,
    )
    mon.poll_once()
    with mon.ai_action_guard(expected_pos=(400, 100), is_keyboard_action=False):
        # 沿着走廊移动不误触发
        pos[0], pos[1] = 250, 105
        assert mon.poll_once() is None
        # 用户突然把鼠标拉离走廊 → 立刻接管
        pos[0], pos[1] = 250, 260
        assert mon.poll_once() == "mouse_moved_during_ai"
        # 用户在 AI 鼠标动作期间敲键盘 → 立刻接管
        pos[0], pos[1] = 300, 100
        kb[0] = True
        assert mon.poll_once() == "keyboard_input_during_ai"
    assert takeovers == ["mouse_moved_during_ai", "keyboard_input_during_ai"]


@pytest.mark.asyncio
async def test_p1_08_and_end_to_end_continuous_voice_scenario():
    """第 10 节连续验收场景 + P1-08 失败自动纠错（切无障碍重试 + 死循环请用户接手）。"""
    from modules.desktop_pet.skydive_runtime.coords import DesktopRect

    img_a = _solid_image((25, 25, 25), (1280, 720))
    cur_img = [img_a]
    ax_calls = []

    sess = SkydiveSession(goal="", mode=ControlMode.GUIDE, allowed_apps=["PyCharm"])
    overlay_q = sess.subscribe_overlay()
    buf = SessionFrameBuffer()
    ax = AccessibilityExecutor(
        platform_override="darwin",
        macos_backend=lambda action, params: (ax_calls.append((action, params)) or True, "AXPress ok"),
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
        accessibility_executor=ax,
        desktop_rect_fn=lambda: DesktopRect(x=0, y=0, width=2560, height=1440),
        post_action_wait_s=0.0,
    )

    # 1) 用户语音：帮我找到 PyCharm 的运行按钮 → 虚拟鼠标与画圈指向映射后的 (1280, 720)，0 次物理点击
    orch.voice.handle_final("帮我找到 PyCharm 的运行按钮", owner_verified=True)
    r_find = await orch._last_voice_task
    assert r_find["status"] == "executed" and r_find["executor"] == "overlay_guide"
    assert r_find["screen_coords"] == (1280, 720)
    assert ax_calls == []

    # 2) 切换后台模式并授权点击 + 盯着运行结果
    sess.set_mode(ControlMode.BACKGROUND)
    r_click_prop = await orch.handle_instruction("点一下运行按钮", auto_execute=False)
    assert r_click_prop["status"] == "waiting_approval"
    assert ax_calls == []
    # 审批通过后执行后台点击（接收映射后的桌面坐标 (1280, 720)）
    cur_img[0] = img_a  # 审批瞬间画面未变化，允许执行
    r_exec = await orch.approve_pending(r_click_prop["approval"])
    assert r_exec["status"] == "executed" and r_exec["executor"] == "accessibility_macos"
    assert ax_calls[0][1]["x"] == 1280 and ax_calls[0][1]["y"] == 720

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
    """B3 + 拖拽走廊 + 键盘动作期接管：触发一次后立即停止轮询，拖拽不自打断，纯键盘期动鼠标即接管。"""
    pos = [100, 100]
    triggers = []
    mon = UserTakeoverMonitor(
        on_takeover=triggers.append,
        poll_interval=0.02,
        move_threshold_px=10.0,
        corridor_tolerance_px=40.0,
        cursor_pos_fn=lambda: (pos[0], pos[1]),
        keyboard_active_fn=lambda: False,
        release_fn=lambda: None,
    )
    # 1) 拖拽走廊：起点 (100,100) 到终点 (400,100)，中途在 (250,105) 移动超过 45px 也不误触发
    mon.poll_once()
    with mon.ai_action_guard(corridor_start=(100, 100), corridor_end=(400, 100), is_keyboard_action=False):
        pos[0], pos[1] = 250, 105
        assert mon.poll_once() is None
        pos[0], pos[1] = 400, 100
        assert mon.poll_once() is None
    assert triggers == []

    # 2) 上次鼠标操作结束后，进入纯键盘动作 guard → 用户轻微动鼠标 20px 必须触发接管
    with mon.ai_action_guard(expected_pos=None, is_keyboard_action=True):
        pos[0], pos[1] = 420, 100
        assert mon.poll_once() == "mouse_moved_during_ai"
    assert len(triggers) == 1

    # 3) 后台循环触发一次接管后自动停机，即使用户持续移动鼠标也不会每 25ms 重复轰炸
    triggers.clear()
    pos[0], pos[1] = 500, 500
    mon.start()
    await asyncio.sleep(0.03)
    pos[0], pos[1] = 600, 500
    await asyncio.sleep(0.06)
    pos[0], pos[1] = 700, 500
    await asyncio.sleep(0.06)
    assert len(triggers) == 1
    assert mon._running is False


@pytest.mark.asyncio
async def test_b5_macos_accessibility_fail_closed_when_target_pid_missing(monkeypatch):
    """B5：macOS 无障碍执行器在指定目标应用找不到 PID 时必须 fail-closed，绝不回落 SystemWide。"""
    import sys
    import types
    import modules.desktop_pet.skydive_runtime.executors.accessibility as ax_mod

    system_wide_called = []
    press_called = []
    fake_app_services = types.SimpleNamespace(
        AXIsProcessTrusted=lambda: True,
        AXUIElementCopyElementAtPosition=lambda *a: (0, object()),
        AXUIElementCreateApplication=lambda pid: object(),
        AXUIElementCreateSystemWide=lambda: (system_wide_called.append(True) or object()),
        AXUIElementGetPid=lambda el, _: (0, 999),
        AXUIElementPerformAction=lambda el, act: (press_called.append(act) or 0),
        AXUIElementSetAttributeValue=lambda *a: 0,
    )
    monkeypatch.setitem(sys.modules, "ApplicationServices", fake_app_services)
    monkeypatch.setattr(ax_mod, "_resolve_macos_target_pid", lambda app: None)

    ax = AccessibilityExecutor(platform_override="darwin")
    res = await ax.execute(
        ScheduledAction(
            action="click",
            params={"x": 200, "y": 200},
            generation=1,
            metadata={"target_window": ("NonExistentApp", "Doc")},
        )
    )
    assert res.ok is False
    assert "未找到正在运行的目标应用" in res.message
    assert system_wide_called == []
    assert press_called == []


def test_b6_browser_chromium_filter_and_viewport_coord_conversion():
    """B6：仅匹配 Chromium 系浏览器（不误伤 Safari/Firefox/Search/Knowledge）且准确换算视口坐标。"""
    from modules.desktop_pet.skydive_runtime.executors.browser import screen_to_viewport_coords

    assert BrowserExecutor.is_browser_window(("Google Chrome", "Docs")) is True
    assert BrowserExecutor.is_browser_window(("Microsoft Edge", "Portal")) is True
    assert BrowserExecutor.is_browser_window(("Safari", "Apple")) is False
    assert BrowserExecutor.is_browser_window(("Firefox", "MDN")) is False
    assert BrowserExecutor.is_browser_window(("Search", "Anything")) is False
    assert BrowserExecutor.is_browser_window(("Knowledge", "Notes")) is False

    metrics = {
        "screenX": 100,
        "screenY": 50,
        "outerWidth": 1200,
        "outerHeight": 900,
        "innerWidth": 1200,
        "innerHeight": 800,  # 顶部标签栏+地址栏占 100px
    }
    # 桌面 (500, 400) -> 视口 (500-100, 400-(50+100)) = (400, 250)
    assert screen_to_viewport_coords(500, 400, metrics) == (400.0, 250.0)
    # 桌面 (500, 90) 落在地址栏，不在网页视口内 -> 返回 None 回退无障碍
    assert screen_to_viewport_coords(500, 90, metrics) is None


@pytest.mark.asyncio
async def test_p0_04_same_window_target_pixel_change_returns_frame_changed():
    """P0-04：同一授权窗口内目标控件局部画面变化时，审批必须返回 FRAME_CHANGED 且执行 0 次。"""
    sess = SkydiveSession(goal="", mode=ControlMode.BACKGROUND, allowed_apps=["Editor"])
    base_img = _solid_image((200, 200, 200))
    mutated_img = base_img.copy()
    ImageDraw.Draw(mutated_img).rectangle([85, 85, 115, 115], fill=(0, 0, 0))
    cur_img = [base_img]
    exec_calls = []

    ax = AccessibilityExecutor(
        platform_override="darwin",
        macos_backend=lambda action, params: (exec_calls.append((action, params)) or True, "ok"),
    )
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: (cur_img[0], ("Editor", "doc.txt"))),
        planner=HybridPlanner(fast_plan_fn=AsyncMock(return_value={"action": "click", "x": 100, "y": 100, "reason": "点按钮"})),
        accessibility_executor=ax,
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
    """P1-08 + 超时保护 + P1-09 TTS 接线：物理点击无变化自动切无障碍重试，TTS 必须产出可听 WAV。"""
    same_img = _solid_image((30, 30, 30))
    changed_img = _solid_image((220, 220, 220))
    phase = {"step": 0}
    phys_calls = []
    ax_calls = []

    def fake_capture():
        # step 0 (物理点击前/后) 返回同一画面 → 触发 switch_accessibility
        # step 1 (无障碍点击后) 返回 changed_img → 验证通过
        return (changed_img if phase["step"] >= 2 else same_img, ("PyCharm", "Main"))

    def fake_phys(frame, decision, cancelled):
        phys_calls.append(decision.action)

    def fake_ax(action, params):
        ax_calls.append(action)
        phase["step"] = 2
        return True, "AX recovered"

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
        accessibility_executor=AccessibilityExecutor(platform_override="darwin", macos_backend=fake_ax),
        post_action_wait_s=0.0,
    )
    orch.voice._enable_real_tts = False
    results = await orch.run_goal_loop(auto_execute=True, max_loop_steps=5)
    assert len(phys_calls) == 1
    assert len(ax_calls) == 1
    assert results[0]["verification"]["retry_strategy"] == "switch_accessibility"
    assert results[1]["executor"] == "accessibility_macos"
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
    assert len(finished_calls) >= 1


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

    # 2) BrowserExecutor 正确识别 Chromium 系应用，并把标题传给 _target_title
    assert BrowserExecutor.is_browser_window(norm_win) is True
    br_params = {}

    async def fake_br(action, params):
        br_params.update(params)
        return True, "cdp ok"

    br = BrowserExecutor(dispatch_fn=fake_br)
    await br.execute(ScheduledAction(action="click", params={"x": 100, "y": 100}, generation=1, metadata={"target_window": norm_win}))
    assert br_params["_target_title"] == "GitHub - Issues"

    # 3) AccessibilityExecutor 拿到正确 _target_app 与 _target_title
    ax_params = {}
    ax = AccessibilityExecutor(platform_override="darwin", macos_backend=lambda act, p: (ax_params.update(p) or True, "ok"))
    await ax.execute(ScheduledAction(action="click", params={"x": 100, "y": 100}, generation=1, metadata={"target_window": norm_win}))
    assert ax_params["_target_app"] == "Google Chrome"
    assert ax_params["_target_title"] == "GitHub - Issues"

    # 4) PhysicalExecutor 调用 V1 legacy_execute 时还原为原生 (title, app)，与 WindowDetector 完全一致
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
    """High #1/#2/#3：快指令暂停停 takeover，新目标在 DRIVE 模式重启 takeover，两段式拖拽走廊不误报。"""
    pos = [50, 50]
    triggers = []
    mon = UserTakeoverMonitor(
        on_takeover=triggers.append,
        poll_interval=0.02,
        corridor_tolerance_px=40.0,
        cursor_pos_fn=lambda: (pos[0], pos[1]),
        keyboard_active_fn=lambda: False,
        release_fn=lambda: None,
    )
    # 1) 两段式拖拽走廊：当前鼠标在 (50,50)，拖拽 (300,300)->(600,300)
    mon.poll_once()
    with mon.ai_action_guard(corridor_start=(300, 300), corridor_end=(600, 300), is_keyboard_action=False):
        # 尚未 moveTo(300,300) 前仍在 (50,50) → 不得误报
        assert mon.poll_once() is None
        # moveTo 途中 (175,175) → 不得误报
        pos[0], pos[1] = 175, 175
        assert mon.poll_once() is None
        # dragTo 途中 (450,300) → 不得误报
        pos[0], pos[1] = 450, 300
        assert mon.poll_once() is None
        # 用户把鼠标横向拉偏到 (450,500) → 立刻接管
        pos[0], pos[1] = 450, 500
        assert mon.poll_once() == "mouse_moved_during_ai"
    assert triggers == ["mouse_moved_during_ai"]

    # 2) DRIVE 模式下：快指令「暂停」停 takeover；随后直接下新指令 set_goal 自动重启 takeover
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
    """P0：慢 Quartz 查询在工作线程执行，不得阻塞 asyncio 事件循环与紧急停止。"""
    import threading

    in_query = threading.Event()

    def slow_cursor():
        in_query.set()
        time.sleep(0.35)
        return (100, 100)

    mon = UserTakeoverMonitor(
        on_takeover=lambda _: None,
        poll_interval=0.02,
        cursor_pos_fn=slow_cursor,
        keyboard_active_fn=lambda: False,
        release_fn=lambda: None,
    )
    mon.start()
    try:
        # 等待后台线程进入 slow_cursor，然后验证主事件循环响应耗时远小于 0.35s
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


@pytest.mark.asyncio
async def test_p1_browser_pick_target_page_fails_closed_when_title_missing():
    """P1：指定了目标窗口标题但 CDP 找不到匹配标签页时必须返回 None，不得回退到其他可见页面。"""
    from modules.desktop_pet.skydive_runtime.executors.browser import _pick_target_page

    class _FakePage:
        def __init__(self, url: str, page_title: str, visible: bool = True):
            self.url = url
            self._title = page_title
            self._visible = visible

        async def title(self):
            return self._title

        async def evaluate(self, script):
            return "visible" if self._visible else "hidden"

    p1 = _FakePage("https://example.com/a", "Dashboard - App", visible=True)
    p2 = _FakePage("https://example.com/b", "Billing - Settings", visible=True)

    assert await _pick_target_page([p1, p2], "NonExistent Target Tab") is None
    assert await _pick_target_page([p1, p2], "Billing - Settings") is p2
    assert await _pick_target_page([p1, p2], "") is p1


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
    """P0：stop() 并重新 start() 后，旧一代工作线程迟到返回的结果不得触发接管或关闭新监听。"""
    import threading

    gen1_entered = threading.Event()
    release_gen1 = threading.Event()
    call_count = {"n": 0}
    triggers = []

    def cursor_fn():
        call_count["n"] += 1
        idx = call_count["n"]
        if idx == 1:
            return (100, 100)  # gen1 建立基线
        if idx == 2:
            gen1_entered.set()
            release_gen1.wait(timeout=2.0)
            return (999, 999)  # 旧线程迟到返回巨大位移，若无 generation 校验将触发接管并关闭新监听
        return (100, 100)  # gen2 保持静止

    mon = UserTakeoverMonitor(
        on_takeover=triggers.append,
        poll_interval=0.015,
        cursor_pos_fn=cursor_fn,
        keyboard_active_fn=lambda: False,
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

        # 新监听必须依然活着，未触发虚假接管，基线未被污染为 (999, 999)
        assert triggers == []
        assert mon._running is True
        assert mon._task is gen2_task
        assert not gen2_task.done()
        assert mon._last_pos == (100, 100)
    finally:
        release_gen1.set()
        mon.stop()


@pytest.mark.asyncio
async def test_p1_browser_pick_target_page_prefers_exact_match_and_rejects_ambiguity():
    """P1：精确匹配优先（绝不选隐藏的 Billing 忽略 Billing - Settings），多候选歧义时拒绝执行。"""
    from modules.desktop_pet.skydive_runtime.executors.browser import _pick_target_page

    class _FakePage:
        def __init__(self, url: str, page_title: str, visible: bool = True):
            self.url = url
            self._title = page_title
            self._visible = visible

        async def title(self):
            return self._title

        async def evaluate(self, script):
            return "visible" if self._visible else "hidden"

    p_hidden_billing = _FakePage("https://example.com/billing", "Billing", visible=False)
    p_exact_settings = _FakePage("https://example.com/billing/settings", "Billing - Settings", visible=True)
    # 1) 隐藏的 "Billing" 排在前面，仍必须精确选中 "Billing - Settings"
    assert await _pick_target_page([p_hidden_billing, p_exact_settings], "Billing - Settings") is p_exact_settings
    # 带浏览器窗口后缀也能精确命中
    assert await _pick_target_page([p_hidden_billing, p_exact_settings], "Billing - Settings - Google Chrome") is p_exact_settings

    # 2) 多个部分匹配存在歧义 → 拒绝执行返回 None
    p_inv = _FakePage("https://example.com/billing/1", "Billing - Invoices", visible=True)
    p_rec = _FakePage("https://example.com/billing/2", "Billing - Receipts", visible=True)
    assert await _pick_target_page([p_inv, p_rec], "Billing") is None

    # 3) 两个同标题且同可见的精确匹配存在歧义 → 拒绝执行返回 None
    p_dup_a = _FakePage("https://example.com/a", "Billing - Settings", visible=True)
    p_dup_b = _FakePage("https://example.com/b", "Billing - Settings", visible=True)
    assert await _pick_target_page([p_dup_a, p_dup_b], "Billing - Settings") is None

    # 4) 缺少精确页时，隐藏短标题页不得反向子串劫持更长的目标标题
    p_other = _FakePage("https://example.com/home", "Home", visible=True)
    assert await _pick_target_page([p_hidden_billing, p_other], "Billing - Settings") is None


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
async def test_p0_browser_cdp_ambiguity_refusal_does_not_fallback_to_accessibility():
    """P0：CDP 因标签页歧义拒绝操作时，调度器严禁回退调用辅助功能执行器。"""
    ax_calls = []

    async def cdp_ambiguous(action, params):
        return (
            False,
            "检测到多个匹配标签页存在歧义，CDP 已安全拒绝执行（禁止回退系统无障碍）",
            {"fallback_needed": False, "code": "TAB_AMBIGUOUS"},
        )

    sess = SkydiveSession(goal="点击账单确认", mode=ControlMode.BACKGROUND)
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
        browser_executor=BrowserExecutor(dispatch_fn=cdp_ambiguous),
        accessibility_executor=AccessibilityExecutor(
            platform_override="darwin",
            macos_backend=lambda act, p: (ax_calls.append((act, p)) or True, "ax clicked"),
        ),
        post_action_wait_s=0.0,
    )
    orch.voice._enable_real_tts = False
    res = await orch.run_step(auto_execute=True)
    assert res["ok"] is False
    assert res["status"] == "rejected"
    assert res["executor"] == "browser_cdp"
    assert ax_calls == []

    # 对照验证：若 CDP 因目标位于浏览器地址栏（非网页视口）返回可回退，仍可正常回退到无障碍执行器
    async def cdp_outside_viewport(action, params):
        return False, "目标坐标位于浏览器标签栏/工具栏而非网页视口内，已回退系统无障碍控件"

    orch.browser = BrowserExecutor(dispatch_fn=cdp_outside_viewport)
    res_fallback = await orch.run_step(auto_execute=True)
    assert res_fallback["ok"] is True
    assert len(ax_calls) == 1


@pytest.mark.asyncio
async def test_p0_takeover_release_stage_stop_restart_does_not_pause_new_session():
    """P0：在 release_fn 释放键鼠阶段停止并重启监听，旧接管回调绝不能暂停重启后的新会话。"""
    import threading

    entered_release = threading.Event()
    allow_release_finish = threading.Event()
    pos_calls = {"n": 0}

    def cursor_fn():
        pos_calls["n"] += 1
        if pos_calls["n"] == 1:
            return (100, 100)  # gen1 基线
        if pos_calls["n"] == 2:
            return (500, 500)  # gen1 触发接管进入 release_fn
        return (100, 100)      # gen2 保持静止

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
        mac_ax_only=False,
    )
    orch.voice._enable_real_tts = False
    orch.takeover = UserTakeoverMonitor(
        on_takeover=orch._on_user_takeover,
        poll_interval=0.015,
        cursor_pos_fn=cursor_fn,
        keyboard_active_fn=lambda: False,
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
async def test_v2_full_desktop_cross_window_focus_app_and_safe_hotkey():
    """Skydive 2.x 全桌面模式支持跨应用 focus_app 与白名单安全快捷键，并拦截隐私应用与危险快捷键。"""
    from modules.desktop_pet.skydive_runtime.access import DiveError
    from modules.desktop_pet.skydive_runtime.planner import parse_v2_decision

    # 1) V2 解析器放行 focus_app 与白名单安全快捷键，拒绝危险快捷键 (command+q)
    assert parse_v2_decision('{"action":"focus_app","app":"Google Chrome","reason":"切换到浏览器"}', (1280, 720))["action"] == "focus_app"
    assert parse_v2_decision('{"action":"hotkey","keys":["command","l"],"reason":"聚焦地址栏"}', (1280, 720))["keys"] == ["command", "l"]
    with pytest.raises(DiveError):
        parse_v2_decision('{"action":"hotkey","keys":["command","q"],"reason":"退出应用"}', (1280, 720))

    # 2) Drive 模式执行 focus_app 与安全 hotkey；尝试 focus_app 到隐私应用（1Password）必须被拦截
    focused = []
    hotkeys = []
    planned = [
        {"action": "focus_app", "app": "Google Chrome", "reason": "打开浏览器"},
        {"action": "hotkey", "keys": ["command", "l"], "reason": "聚焦地址栏"},
        {"action": "focus_app", "app": "1Password", "reason": "打开密码库"},
    ]

    async def fake_plan(jpeg, size, goal, history):
        return planned.pop(0)

    sess = SkydiveSession(goal="打开浏览器并搜索", mode=ControlMode.DRIVE)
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
            focus_app_fn=focused.append,
            hotkey_fn=lambda ks, cancelled: hotkeys.append(ks),
        ),
        post_action_wait_s=0.0,
    )
    orch.voice._enable_real_tts = False

    r1 = await orch.run_step(auto_execute=True)
    assert r1["ok"] is True and focused == ["Google Chrome"]

    r2 = await orch.run_step(auto_execute=True)
    assert r2["ok"] is True and hotkeys == [("command", "l")]

    r3 = await orch.run_step(auto_execute=True)
    assert r3["status"] == "blocked" and r3["code"] == "PRIVACY_BLOCKED_APP"
    assert focused == ["Google Chrome"]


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
async def test_mac_ax_only_clicks_with_simulated_virtual_cursor_and_never_moves_physical_mouse():
    """macOS 无障碍模式强制生效：即便是 DRIVE 模式也只走 AXUIElement + 模拟虚拟光标点击动画，绝不调用物理键鼠。"""
    ax_calls = []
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
        accessibility_executor=AccessibilityExecutor(
            platform_override="darwin",
            macos_backend=lambda act, params: (ax_calls.append((act, params)) or True, "ok"),
        ),
        physical_executor=PhysicalExecutor(
            execute_fn=lambda *a, **kw: phys_calls.append((a, kw)),
        ),
        post_action_wait_s=0.0,
        mac_ax_only=True,
        cursor_click_anim_s=0.0,
    )
    orch.voice._enable_real_tts = False

    res = await orch.run_step(auto_execute=True)
    while not q.empty():
        overlays.append(q.get_nowait())

    assert res["ok"] is True
    assert res["executor"] == "accessibility_macos"
    assert len(ax_calls) == 1 and ax_calls[0][0] == "click"
    assert phys_calls == [], "mac_ax_only 模式下绝不允许调用物理鼠标"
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









