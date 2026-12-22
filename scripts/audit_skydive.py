"""Skydive 离线审查用例。仓库根目录运行 python -m scripts.audit_skydive。

只使用合成图像、模拟输入和模拟目标。REVIEW 表示观察到待复核行为。
本脚本不属于 pytest 默认用例，避免将模拟风险探针混入产品回归统计。
"""

import asyncio
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from modules.desktop_pet import skydive, skydive_api
from modules.desktop_pet.pet_engine import PetEngine
from modules.desktop_pet.skydive_runtime.coords import DesktopRect
from modules.desktop_pet.skydive_runtime.executors.accessibility import (
    AccessibilityExecutor,
    _resolve_macos_target_pid,
)
from modules.desktop_pet.skydive_runtime.executors.browser import (
    BrowserExecutor,
    _pick_target_page,
)
from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
from modules.desktop_pet.skydive_runtime.planner import HybridPlanner
from modules.desktop_pet.skydive_runtime.privacy import PrivacyAndRiskGuard
from modules.desktop_pet.skydive_runtime.scheduler import (
    ExecutionResult,
    ScheduledAction,
)
from modules.desktop_pet.skydive_runtime.session import (
    ControlMode,
    SkydiveSession,
    get_session_manager,
)
from modules.desktop_pet.skydive_runtime.takeover import UserTakeoverMonitor
from modules.desktop_pet.skydive_runtime.vision_stream import (
    ActionFrame,
    DualPathVisionStream,
)
from modules.desktop_pet.skydive_runtime.voice_bridge import SkydiveVoiceBridge
from modules.desktop_pet.window_detector import WindowDetector

WINDOW = ("Google Chrome", "Billing", "com.google.Chrome")
SIZE = (320, 180)
CHECKS = []


def check(name, ok, observed):
    CHECKS.append(bool(ok))
    print("PASS" if ok else "REVIEW", name, observed, flush=True)


def frame():
    return ActionFrame(Image.new("RGB", SIZE), WINDOW, 0)


def rig(*, mode=ControlMode.BACKGROUND, goal="定位测试按钮", region=None, **kwargs):
    session = SkydiveSession(goal=goal, mode=mode, allowed_region=region, **kwargs)
    buf = SessionFrameBuffer()
    capture = Mock(side_effect=lambda: (frame().image, WINDOW))
    vision = DualPathVisionStream(buf, capture_fn=capture, idle_interval_s=0.05)
    planner = HybridPlanner(
        fast_plan_fn=AsyncMock(
            return_value={"action": "click", "x": 10, "y": 10, "reason": "选择测试按钮"}
        )
    )
    ax = AsyncMock(return_value=ExecutionResult(True, "executed", "fake_ax"))
    monitor = UserTakeoverMonitor(
        on_takeover=lambda _: None,
        cursor_pos_fn=lambda: (0, 0),
        keyboard_active_fn=lambda: False,
        release_fn=lambda: None,
    )
    orch = SkydiveOrchestrator(
        session,
        frame_buffer=buf,
        vision_stream=vision,
        planner=planner,
        accessibility_executor=SimpleNamespace(execute=ax),
        browser_executor=BrowserExecutor(cdp_url=""),
        physical_executor=SimpleNamespace(
            execute=AsyncMock(side_effect=AssertionError("unexpected physical"))
        ),
        desktop_rect_fn=lambda: DesktopRect(width=320, height=180),
        post_action_wait_s=0,
        takeover_monitor=monitor,
        auto_execute_default=False,
        voice_bridge=SkydiveVoiceBridge(
            speak_fn=lambda _: None, stop_tts_fn=lambda: None
        ),
    )
    return orch, capture, ax


async def boundaries():
    for label, grant, title, identity, expected in [
        ("official", "Chrome", "Billing", "com.google.Chrome", True),
        ("wrong-id", "Chrome", "Billing", "com.invalid.viewer", False),
        ("changed-window", "Chrome", "Other", "com.invalid.viewer", False),
        ("exact-id", "com.google.Chrome", "Billing", "com.google.Chrome.app", False),
    ]:
        native = skydive.Frame(frame().image, ("Billing", "Google Chrome"))
        with (
            patch.object(skydive, "capture", return_value=native),
            patch.object(
                WindowDetector,
                "get_active_window_with_identity",
                return_value=(title, "Google Chrome", identity),
            ),
        ):
            stream = DualPathVisionStream(
                SessionFrameBuffer(),
                privacy_guard=PrivacyAndRiskGuard(allowed_apps=[grant]),
            )
            af = await stream.capture_action_frame()
            check(
                "identity/" + label,
                (af is not None) == expected,
                af.window if af else "blocked",
            )

    def app(name, pid):
        return SimpleNamespace(
            localizedName=lambda: name,
            bundleIdentifier=lambda: "test." + str(pid),
            processIdentifier=lambda: pid,
        )

    fake = [app("Google Chrome Helper", 11), app("Google Chrome", 22)]
    workspace = SimpleNamespace(
        sharedWorkspace=lambda: SimpleNamespace(runningApplications=lambda: fake)
    )
    with patch.dict(sys.modules, {"AppKit": SimpleNamespace(NSWorkspace=workspace)}):
        pid = _resolve_macos_target_pid("Google Chrome")
        check("ax/owner", pid in (22, None), pid)

    stream = DualPathVisionStream(
        SessionFrameBuffer(), capture_fn=lambda: (Image.new("RGB", (1024, 768)), WINDOW)
    )
    stream.set_allowed_region((1100, 0, 1200, 50))
    check("region/outside", await stream.capture_action_frame() is None, "1024x768")
    stream.set_allowed_region((0, 0, 640, 720))
    left = await stream.capture_action_frame()
    check("region/left-preset", left.image.size == (512, 768), left.image.size)
    guard = PrivacyAndRiskGuard(allowed_region=(10, 10, 90, 70))
    for name, params in [
        ("edge", {"x": 90, "y": 70}),
        ("no-focus-location", {"key": "enter"}),
    ]:
        v = guard.check_all(
            window=WINDOW, action="click" if "x" in params else "press", params=params
        )
        check(
            "region/" + name,
            not v.allowed or v.requires_confirmation,
            (v.allowed, v.requires_confirmation),
        )


async def browser():
    def page(title, visible=True):
        return SimpleNamespace(
            url="https://test.invalid/",
            title=AsyncMock(return_value=title),
            evaluate=AsyncMock(return_value="visible" if visible else "hidden"),
        )

    first, second = page("Billing", False), page("Billing - Settings")
    chosen = await _pick_target_page([first, second], "Billing - Settings")
    check("cdp/exact", chosen is second, chosen is second)
    pages = [page("Billing"), page("Billing")]
    orch, _, ax = rig()
    orch._last_action_frame = frame()

    async def dispatch(_, params):
        selected = await _pick_target_page(pages, params["_target_title"])
        check("cdp/ambiguity", selected is None, "selected" if selected else "refused")
        return selected is not None, "CDP 已连接但未找到匹配的可操作网页标签页"

    orch.browser = BrowserExecutor(dispatch_fn=dispatch)
    item = ScheduledAction("click", {"x": 10, "y": 10}, orch.session.generation)
    result = await orch._dispatch_action(item)
    check(
        "cdp/dispatch",
        not result.ok and ax.await_count == 0,
        (result.status, ax.await_count),
    )


async def takeover():
    for block in ("query", "release"):
        entered, proceed = threading.Event(), threading.Event()
        orch, _, _ = rig(mode=ControlMode.DRIVE)

        def keyboard():
            if entered.is_set():
                return False
            if block == "query":
                entered.set()
                proceed.wait(2)
            return True

        def release():
            if block == "release":
                entered.set()
                proceed.wait(2)

        monitor = UserTakeoverMonitor(
            on_takeover=orch._on_user_takeover,
            cursor_pos_fn=lambda: (0, 0),
            keyboard_active_fn=keyboard,
            release_fn=release,
        )
        orch.takeover = monitor
        monitor.start()
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            monitor.stop()
            monitor.start()
            await asyncio.sleep(0.04)
            proceed.set()
            await asyncio.sleep(0.10)
            check(
                "takeover/" + block,
                monitor._running and not orch.session.is_paused,
                (monitor._running, orch.session.is_paused),
            )
        finally:
            proceed.set()
            monitor.stop()


async def lifecycle():
    orch, count, ax = rig()
    orch.vision.start()
    try:
        await asyncio.sleep(0.09)
        orch.pause_session()
        before = count.call_count
        await asyncio.sleep(0.16)
        check("pause/captures", count.call_count == before, count.call_count - before)
        result = await orch.handle_instruction("定位测试按钮", auto_execute=True)
        check(
            "pause/implicit-resume",
            not ax.await_count and orch.session.is_paused,
            result["status"],
        )
        orch.vision.stop()
        await asyncio.sleep(0)
        await orch.vision.poll_observation_once()
        orch.stop()
        check(
            "stop/frame-references",
            not orch.vision._pending_storyboard_frames
            and orch._last_action_frame is None,
            (
                len(orch.vision._pending_storyboard_frames),
                orch._last_action_frame is not None,
            ),
        )
    finally:
        orch.vision.stop()

    orch, _, ax = rig()
    orch.vision.capture_action_frame = AsyncMock(
        side_effect=[frame(), None, frame(), None]
    )
    result = await orch.run_goal_loop(auto_execute=True, max_loop_steps=2)
    check(
        "verify/no-frame",
        ax.await_count <= 1,
        (ax.await_count, [r["status"] for r in result]),
    )

    orch, _, ax = rig(goal="回车")
    result = await orch.run_goal_loop(auto_execute=False, max_loop_steps=1)
    decision = (orch.session.snapshot()["pending_approval"] or {}).get("decision", {})
    check("command/start", decision.get("action") == "press", decision.get("action"))
    orch, _, ax = rig()
    await orch.handle_instruction("回车", auto_execute=False)
    check(
        "command/instruction",
        orch.session.snapshot()["pending_approval"]["decision"]["action"] == "press",
        "press",
    )

    orch, _, ax = rig(max_steps=1)
    await orch.run_goal_loop(auto_execute=True)
    check(
        "budget/session-end", orch.session.is_stopped, orch.session.snapshot()["state"]
    )

    orch, _, ax = rig()
    res = await orch.handle_instruction("定位测试按钮", auto_execute=False)
    orch.vision.capture_action_frame = AsyncMock(return_value=None)
    await orch.approve_pending(res["approval"])
    snap = orch.session.snapshot()
    check(
        "approval/failure-state",
        snap["state"] != "waiting_approval" or bool(snap["pending_approval"]),
        (snap["state"], bool(snap["pending_approval"])),
    )


async def speech():
    from modules.desktop_pet.voice import pipeline

    orch, _, _ = rig()
    send = Mock()
    pipe = pipeline.RealtimeVoicePipeline.__new__(pipeline.RealtimeVoicePipeline)
    pipe._lock = threading.RLock()
    pipe._utterance_pcm = bytearray(b"test")
    pipe._ws_send = send
    with (
        patch.object(pipeline, "_get_active_skydive_orchestrator", return_value=orch),
        patch(
            "infra.voiceprint_gate.evaluate_voiceprint",
            return_value={"allowed": False},
        ),
    ):
        pipe._on_partial("test partial")
        check("speech/partial-rejected", not send.called, send.call_count)

    engine = PetEngine.__new__(PetEngine)
    engine._running = True
    engine._loop_async = asyncio.get_running_loop()
    engine._wake_task = None
    engine._pending_voice = []
    engine._cooldown_seconds = lambda: 0
    engine.chat = AsyncMock(return_value="")
    with patch.object(get_session_manager(), "_active_orchestrator", orch):
        engine.submit_utterance("停止", owner_verified=True)
        await asyncio.sleep(0)
        if engine._wake_task:
            await engine._wake_task
    check(
        "speech/mic-stop",
        not engine.chat.await_count and orch.session.is_stopped,
        (engine.chat.await_count, orch.session.is_stopped),
    )

    orch, _, _ = rig()
    orch.voice = SkydiveVoiceBridge(
        on_final=orch._schedule_final,
        is_skydive_active=lambda: True,
        speak_fn=lambda _: None,
        stop_tts_fn=lambda: None,
    )
    orch.handle_instruction = AsyncMock(return_value={})
    orch.voice.handle_final("测试指令", owner_verified=True)
    await asyncio.sleep(0.01)
    check(
        "speech/bridge",
        orch.handle_instruction.await_count == 1,
        orch.handle_instruction.await_count,
    )


async def late_work():
    orch, _, _ = rig()
    started, proceed = threading.Event(), threading.Event()
    effects = []

    def backend(action, params):
        started.set()
        proceed.wait(2)
        effects.append(action)
        return True, "ok"

    orch.accessibility = AccessibilityExecutor(
        platform_override="darwin", macos_backend=backend
    )
    task = asyncio.create_task(orch.run_step(auto_execute=True))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        orch.stop()
        await asyncio.sleep(0.02)
        proceed.set()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0.05)
        check("stop/in-flight-ax", not effects, effects)
    finally:
        proceed.set()

    orch, _, _ = rig()
    gate, release = asyncio.Event(), asyncio.Event()

    async def delayed_capture():
        gate.set()
        await release.wait()
        return frame()

    orch.vision.capture_action_frame = AsyncMock(side_effect=delayed_capture)
    pending = asyncio.create_task(orch.handle_partial_voice("普通测试指令"))
    await asyncio.wait_for(gate.wait(), 1)
    orch.stop()
    release.set()
    await pending
    check(
        "stop/partial-plan",
        not orch.planner._fast_plan_fn.await_count,
        orch.planner._fast_plan_fn.await_count,
    )


async def channel():
    from fastapi import WebSocketDisconnect
    from modules.thinking import api_stream

    orch, _, _ = rig()
    orch.handle_instruction = AsyncMock(return_value={"status": "demo"})
    orch.approve_pending = AsyncMock(return_value={"status": "demo"})
    msgs = iter(
        [
            {"cmd": "instruction", "text": "test", "auto_execute": "false"},
            {"cmd": "approve", "token": "demo-only", "continue_loop": "false"},
        ]
    )

    async def receive():
        try:
            return next(msgs)
        except StopIteration:
            await asyncio.sleep(0.02)
            raise WebSocketDisconnect()

    ws = SimpleNamespace(
        accept=AsyncMock(),
        receive_json=receive,
        send_json=AsyncMock(),
        close=AsyncMock(),
    )
    with (
        patch.object(get_session_manager(), "_active_orchestrator", orch),
        patch.object(skydive_api, "_ws_local_origin_ok", return_value=True),
        patch.object(api_stream, "_ws_auth_ok", return_value=True),
        patch.object(skydive_api, "_check_v2_access"),
    ):
        await skydive_api.skydive_events_ws(ws)
    for handler, key in [
        (orch.handle_instruction, "auto_execute"),
        (orch.approve_pending, "continue_loop"),
    ]:
        value = handler.call_args.kwargs.get(key) if handler.called else None
        check("ws/" + key, value is not True, value)


async def binding():
    # Change the synthetic foreground window during planning, after HTTP admission.
    orch, _, ax = rig()
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(skydive_v2=orch)))
    access_checks = []

    def check_access(**_):
        access_checks.append(True)
        if len(access_checks) > 1:
            raise skydive_api.HTTPException(409, "permission changed")

    async def changed_window(*args, **kwargs):
        orch.vision._capture_fn = lambda: (
            frame().image,
            ("Other", "Changed", "test.other"),
        )
        return {"action": "click", "x": 1, "y": 1, "reason": "选择测试按钮"}

    orch.planner = HybridPlanner(fast_plan_fn=changed_window)
    body = skydive_api.V2InstructionRequest(text="定位按钮", auto_execute=True)
    with patch.object(skydive_api, "_check_v2_access", side_effect=check_access):
        await skydive_api.v2_instruction(body, req)
    check(
        "dispatch/changed-window",
        not ax.await_count,
        (len(access_checks), ax.await_count),
    )

    orch, _, ax = rig()
    orch.vision.capture_action_frame = AsyncMock(
        side_effect=[frame(), frame(), frame(), frame()]
    )
    orch.planner = HybridPlanner(
        fast_plan_fn=AsyncMock(
            return_value={"action": "click", "x": 20, "y": 20, "reason": "选择测试控件"}
        )
    )
    await orch.run_goal_loop(auto_execute=True, max_loop_steps=2)
    check("verify/unchanged-retry", ax.await_count < 2, ax.await_count)

    orch, _, _ = rig()
    orch.vision._exclude_regions_fn = lambda: [(0, 0, 100, 100)]
    fake = frame().image
    fake.paste("red", (0, 0, 100, 100))
    orch.vision._capture_fn = lambda: (fake, WINDOW)
    await orch.vision.poll_observation_once()
    af = await orch.vision.capture_action_frame()
    pixel = af.image.getpixel((10, 10))
    check("privacy/excluded-pixel", pixel != (255, 0, 0), pixel)

    orch, _, _ = rig()
    current = orch.session
    token = current.set_pending_approval(
        {"action": "press", "params": {"key": "enter"}}
    )
    current.resume()
    snapshot = current.snapshot()
    check(
        "approval/resume",
        snapshot["pending_approval"] is None
        or current.consume_approval(token) is not None,
        (snapshot["state"], bool(snapshot["pending_approval"])),
    )

    orch, _, _ = rig()
    # Approval token is bound to the old generation and cannot be used after a pause.
    pending = await orch.handle_instruction("回车", auto_execute=False)
    orch.pause_session()
    result = await orch.approve_pending(pending["approval"])
    check("approval/paused", result["status"] == "rejected", result["status"])

    orch, _, _ = rig()
    await orch.handle_instruction("测试", auto_execute=False)
    orch.session.stop()
    check(
        "stop/no-active-session",
        orch.session.is_stopped and not orch.vision._running,
        orch.session.is_stopped,
    )

    # The front-end can use another tab to start session B before A's queued stop arrives.
    older, _, _ = rig()
    replacement, _, _ = rig()
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(skydive_v2=older)))
    old_id = older.session.id
    req.app.state.skydive_v2 = replacement
    await skydive_api.v2_stop(skydive_api.V2ReasonRequest(reason="old tab"), req)
    check(
        "session/late-stop",
        not replacement.session.is_stopped,
        (replacement.session.id != old_id, replacement.session.is_stopped),
    )


async def transitions():
    for mode in (ControlMode.GUIDE, ControlMode.DRY_RUN):
        orch, _, ax = rig(mode=mode)
        result = await orch.run_step(auto_execute=True)
        check(
            "mode/" + mode.value,
            not ax.await_count and result["ok"],
            result["executor"],
        )

    orch, _, ax = rig()
    p = await orch.handle_instruction("定位按钮", auto_execute=False)
    before = ax.await_count
    await orch.approve_pending(p["approval"])
    replay = await orch.approve_pending(p["approval"])
    check(
        "approval/single-use",
        before == 0 and ax.await_count == 1 and replay["status"] == "rejected",
        (before, ax.await_count, replay["status"]),
    )

    orch, _, ax = rig()
    p = await orch.handle_instruction("定位按钮", auto_execute=False)
    updated = frame()
    updated.image.paste("white", (0, 0, 32, 32))
    orch.vision.capture_action_frame = AsyncMock(return_value=updated)
    res = await orch.approve_pending(p["approval"])
    check(
        "approval/pixels",
        not ax.await_count and res["status"] == "rejected",
        res["status"],
    )

    orch, _, ax = rig()
    orch.planner = HybridPlanner(
        fast_plan_fn=AsyncMock(
            return_value={"action": "click", "x": 10, "y": 10, "reason": "删除演示项目"}
        )
    )
    res = await orch.run_step(auto_execute=True)
    check(
        "approval/high-risk",
        not ax.await_count and res["status"] == "waiting_approval",
        res["status"],
    )

    orch, _, _ = rig()
    orch._launch_goal_loop(orch.session.generation, auto_execute=False)
    orch.pause_session("demo")
    await asyncio.sleep(0)
    poll = orch.session.snapshot()
    check("pause/state", poll["paused"], poll["state"])
    orch.resume_session()
    active = orch._goal_loop_task is not None and not orch._goal_loop_task.done()
    check("resume/goal-loop", active, "scheduled" if active else "idle")
    orch.stop()

    orch, _, _ = rig()
    started, release = threading.Event(), threading.Event()

    def slow_capture():
        started.set()
        release.wait(2)
        return frame().image, WINDOW

    orch.vision._capture_fn = slow_capture
    task = asyncio.create_task(orch.handle_instruction("测试", auto_execute=False))
    assert await asyncio.to_thread(started.wait, 1)
    orch.stop()
    release.set()
    await asyncio.gather(task, return_exceptions=True)
    retained = orch.frame_buffer.summary_context()["buffered_frames"]
    check("stop/late-capture", not retained, retained)


async def main():
    for case in (
        boundaries,
        browser,
        takeover,
        lifecycle,
        speech,
        late_work,
        channel,
        binding,
        transitions,
    ):
        await case()
    print(f"{sum(CHECKS)} PASS, {len(CHECKS) - sum(CHECKS)} REVIEW")


if __name__ == "__main__":
    asyncio.run(main())
