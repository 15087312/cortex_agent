"""Skydive 端到端测试（E2E）— 覆盖 HTTP API / WebSocket / SSE Overlay / 编排器 / 视觉 / 记忆 / 执行器全链路。

覆盖场景：
1. V2 全生命周期端到端：HTTP 启动 → WS 建连 → 普通指令自动执行（真实鼠标 PhysicalExecutor + 视觉验证 + Overlay 推送）→
   高风险动作二次确认审批 → SSE /overlay/stream 实时投递与 ping=15 保活 → WS 停机与清理；
2. 双模式 KV 记忆 + 持久化历史库（SkydiveHistoryStore）+ LLM 异常不污染 KV + /v2/memory/recall 回溯（含仅传 end）；
3. 真实键鼠 DRIVE 暂停/恢复同步停启接管监听 + 安全按键/白名单 hotkey + 运行中热更新 /v2/session/scope；
4. WebSocket 并发事件洪泛 + 慢规划异步派发 + ping/status/stop 串行安全发送不阻塞不竞态；
5. 原生 SCK 二进制帧管道短读（short-read）重组解码 + _get_active_window_tuple 真实检测与 fail-closed；
6. V1/V2 桌面控制权互斥（409）+ V1 Frame.matches 边缘遮罩坐标钳制；
7. Overlay 客户端 SSE 解析（含 : ping 心跳忽略）→ VirtualCursorEngine 60FPS 滑行/点击波纹与多屏映射。
"""
from __future__ import annotations

import asyncio
import io
import json
import struct
import sys
import time
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from frontend.skydive_overlay import _parse_sse_line
from frontend.virtual_cursor import ScreenRect, VirtualCursorEngine, map_image_to_screen
from modules.desktop_pet.skydive_runtime import primitives as v1_skydive
from modules.desktop_pet import skydive_api
from modules.desktop_pet.skydive_runtime.coords import DesktopRect
from modules.desktop_pet.skydive_runtime.executors import PhysicalExecutor
from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore
from modules.desktop_pet.skydive_runtime.kv_memory import KVScreenFrame, SharedKVCacheMemory
from modules.desktop_pet.skydive_runtime.native_capture import parse_framed_packet
from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
from modules.desktop_pet.skydive_runtime.planner import HybridPlanner
from modules.desktop_pet.skydive_runtime.scheduler import ScheduledAction
from modules.desktop_pet.skydive_runtime.session import (
    ControlMode,
    SkydiveSession,
    get_session_manager,
)
from modules.desktop_pet.skydive_runtime.takeover import UserTakeoverMonitor
from modules.desktop_pet.skydive_runtime.vision_stream import (
    DualPathVisionStream,
    _get_active_window_tuple,
)


def _solid_image(color: tuple[int, int, int], size: tuple[int, int] = (640, 360)) -> Image.Image:
    return Image.new("RGB", size, color)


def _jpeg_bytes(color: tuple[int, int, int], size: tuple[int, int] = (320, 180)) -> bytes:
    buf = io.BytesIO()
    _solid_image(color, size).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _clean_skydive_state():
    mgr = get_session_manager()
    mgr.stop_current("e2e_setup")
    mgr.set_exclude_regions("pet_widget", [])
    yield
    mgr.stop_current("e2e_teardown")
    mgr.set_exclude_regions("pet_widget", [])


@pytest.fixture
def skydive_app(monkeypatch):
    from config.settings import settings
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.desktop_pet.pet_engine import PetEngine

    engine = SimpleNamespace(enabled=True, config={"tools_enabled": True})
    monkeypatch.setattr(PetEngine, "get_instance", lambda: engine)
    monkeypatch.setattr(settings, "VISION_API_KEY", "e2e-vision-key")
    monkeypatch.setattr(settings, "SIMPLE_API_KEY", "e2e-ws-secret")
    monkeypatch.setattr(ToolRegistry, "is_tool_enabled", lambda name: True)

    app = FastAPI()
    app.include_router(skydive_api.router, prefix="/stream/pet")
    return app


# ─────────────────────────────────────────────────────────────────────────────
# 场景 1：V2 全生命周期（HTTP + WS + SSE Overlay + 审批 + 停机）
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_e2e_v2_http_ws_sse_overlay_and_approval_flow(skydive_app):
    client = TestClient(skydive_app)

    # 1) 启动 V2 会话（background 模式 + 授权应用与比例区域）
    r_start = client.post(
        "/stream/pet/skydive/v2/session/start",
        json={
            "goal": "",
            "mode": "background",
            "allowed_apps": ["PyCharm"],
            "allowed_region_ratio": [0.0, 0.0, 0.8, 1.0],
            "auto_execute": True,
            "auto_run_goal": False,
        },
    )
    assert r_start.status_code == 200
    assert r_start.json()["data"]["mode"] == "background"

    orch = get_session_manager().active_orchestrator
    assert orch is not None
    orch.voice._enable_real_tts = False
    orch.auto_approve_risk = False
    orch.post_action_wait_s = 0.0
    orch.cursor_click_anim_s = 0.0

    # 注入可控采集、规划与真实键鼠执行器（不触发真实系统键鼠）
    img_before = _solid_image((20, 20, 20), (1000, 600))
    img_after = _solid_image((200, 200, 200), (1000, 600))
    cur_frame = [img_before]
    phys_calls: list[tuple[str, dict]] = []

    def _fake_phys(frame_obj, decision, cancelled):
        phys_calls.append((decision.action, decision.model_dump()))
        cur_frame[0] = img_after

    orch.vision._capture_fn = lambda: (cur_frame[0], ("PyCharm", "ai_backend", "com.jetbrains.pycharm"))
    orch.physical = PhysicalExecutor(execute_fn=_fake_phys)
    orch.planner = HybridPlanner(
        fast_plan_fn=AsyncMock(
            side_effect=[
                {"action": "click", "x": 120, "y": 100, "reason": "点击运行按钮"},
                {"action": "click", "x": 160, "y": 140, "reason": "删除全部构建缓存"},
            ]
        )
    )
    orch._desktop_rect_fn = lambda: DesktopRect(x=0, y=0, width=1000, height=600)

    # 2) SSE /overlay/stream 订阅并校验 ping=15 保活配置
    sse_resp = await skydive_api.overlay_stream()
    assert getattr(sse_resp, "ping_interval", None) == 15

    try:
        with client.websocket_connect("/stream/pet/skydive/ws?api_key=e2e-ws-secret") as ws:
            hello = ws.receive_json()
            assert hello["event"] == "connected" and hello["active"] is True

            # 3) 普通指令 → 自动走 PhysicalExecutor 执行并推送虚拟光标到 SSE
            r_step1 = client.post(
                "/stream/pet/skydive/v2/session/instruction",
                json={"text": "点一下运行按钮", "auto_execute": True},
            )
            assert r_step1.status_code == 200
            d1 = r_step1.json()["data"]
            assert d1["status"] == "executed"
            assert d1["executor"] == "physical"
            assert d1["verification"]["verified"] is True
            assert len(phys_calls) == 1

            # SSE 队列收到虚拟光标/标注指令
            sse_item = await asyncio.wait_for(sse_resp.body_iterator.__anext__(), timeout=1.0)
            assert sse_item["event"] == "overlay"
            overlay_payload = json.loads(sse_item["data"])
            assert overlay_payload["kind"] in ("cursor_move", "cursor_click", "circle", "subtitle")

            # 4) 高风险指令 → 拦截进入 waiting_approval，不调用执行器
            r_step2 = client.post(
                "/stream/pet/skydive/v2/session/instruction",
                json={"text": "删掉全部构建缓存", "auto_execute": True},
            )
            assert r_step2.status_code == 200
            d2 = r_step2.json()["data"]
            assert d2["status"] == "waiting_approval" and d2["approval"]
            assert len(phys_calls) == 1

            # 5) 通过 HTTP 审批确认后执行
            r_approve = client.post(
                "/stream/pet/skydive/v2/session/approve",
                json={"token": d2["approval"], "continue_loop": False},
            )
            assert r_approve.status_code == 200
            assert r_approve.json()["data"]["status"] == "executed"
            assert len(phys_calls) == 2

            # 6) 通过 WS 下发 stop 彻底停机
            ws.send_json({"cmd": "stop"})
            stopped = False
            for _ in range(10):
                ev = ws.receive_json()
                if ev.get("event") == "stopped":
                    stopped = True
                    break
            assert stopped is True
    finally:
        await sse_resp.body_iterator.aclose()

    r_status = client.get("/stream/pet/skydive/v2/session/status")
    assert r_status.status_code == 200 and r_status.json()["data"]["active"] is False


# ─────────────────────────────────────────────────────────────────────────────
# 场景 2：双 KV 记忆防污染 + 持久化历史库 + /v2/memory/recall（含仅传 end）
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_e2e_dual_kv_memory_persistence_error_isolation_and_recall_api(skydive_app, tmp_path):
    store = SkydiveHistoryStore(runs_dir=tmp_path, session_id="e2e_mem", include_legacy_sessions=False)
    kv = SharedKVCacheMemory(system_prompt="SYS")

    # 1) 写入多条持久化历史与截图帧
    base_ts = time.time() - 120.0
    store.log_user_input("帮我运行 pytest 回归测试", source="dock", ts=base_ts)
    store.save_frame(
        KVScreenFrame(jpeg_bytes=_jpeg_bytes((30, 60, 90)), width=320, height=180, seq=1, ts=base_ts + 1.0, app="PyCharm"),
        label="step1",
    )
    store.log_action(1, action="click", params={"x": 100, "y": 80}, reason="点击运行", ok=True, executor="physical")
    store.log_user_input("查看构建日志报错", source="dock", ts=base_ts + 60.0)

    # 2) 验证仅传 end 不再触发 AssertionError，且精准过滤晚于 end 的条目
    mid_end = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(base_ts + 20.0))
    recalled_end_only = store.recall_window(start=None, end=mid_end)
    assert recalled_end_only.total_matched_lines >= 1
    assert any("pytest" in ln for ln in recalled_end_only.lines)
    assert not any("查看构建日志报错" in ln for ln in recalled_end_only.lines)

    # 3) 双模式 KV 规划器：LLM 抛异常时绝不污染 kv_memory
    class _FailingDualLLM:
        def is_openai_compatible(self):
            return True

        async def call_fast_action(self, messages):
            raise RuntimeError("upstream 503")

    planner = HybridPlanner(dual_llm=_FailingDualLLM())
    with pytest.raises(Exception):
        await planner.plan_next(
            goal="定位按钮",
            action_image=_solid_image((40, 40, 40), (320, 180)),
            history=[],
            kv_memory=kv,
        )
    # 失败调用未留下悬空 user 消息
    assert kv.stats()["turns"] == 0
    assert len(kv.to_openai_messages()) == 1  # 仅有不可变 system prompt

    # 4) 挂载到活跃会话并通过 HTTP /v2/memory/recall 回溯
    client = TestClient(skydive_app)
    r_start = client.post(
        "/stream/pet/skydive/v2/session/start",
        json={"goal": "", "mode": "guide", "auto_run_goal": False},
    )
    assert r_start.status_code == 200
    orch = get_session_manager().active_orchestrator
    assert orch is not None
    orch.history_store = store

    r_recall = client.get("/stream/pet/skydive/v2/memory/recall", params={"q": "pytest"})
    assert r_recall.status_code == 200
    data = r_recall.json()["data"]
    assert data["matched_lines"] >= 1
    assert "pytest" in data["text"]


# ─────────────────────────────────────────────────────────────────────────────
# 场景 3：真实键鼠 DRIVE 暂停/恢复 + 安全按键/白名单 hotkey + 运行中热改授权范围
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_e2e_drive_pause_resume_hotkey_and_hot_scope(skydive_app):
    client = TestClient(skydive_app)
    r_start = client.post(
        "/stream/pet/skydive/v2/session/start",
        json={"goal": "", "mode": "drive", "allowed_apps": ["PyCharm"], "auto_run_goal": False},
    )
    assert r_start.status_code == 200
    orch = get_session_manager().active_orchestrator
    assert orch is not None
    stop_spy = MagicMock(wraps=orch.takeover.stop)
    start_spy = MagicMock(wraps=orch.takeover.start)
    orch.takeover.stop = stop_spy
    orch.takeover.start = start_spy

    # 1) 暂停停止接管监听，恢复后真实键鼠模式重新开启接管监听
    assert client.post("/stream/pet/skydive/v2/session/pause", json={"reason": "e2e"}).status_code == 200
    stop_spy.assert_called()
    assert client.post("/stream/pet/skydive/v2/session/resume").status_code == 200
    start_spy.assert_called()

    # 2) PhysicalExecutor 支持 press 与白名单 hotkey，拒绝危险快捷键（command+q）
    pressed: list[str] = []
    hotkeys: list[tuple[str, ...]] = []
    phys = PhysicalExecutor(
        execute_fn=lambda f, dec, c: pressed.append(dec.key),
        hotkey_fn=lambda keys, c: hotkeys.append(keys),
    )
    img = _solid_image((20, 20, 20), (640, 360))
    res_press = await phys.execute(
        ScheduledAction(action="press", params={"key": "enter"}, generation=1),
        image=img,
        window=("PyCharm", "Main"),
        cancelled=lambda: False,
    )
    assert res_press.ok is True and pressed == ["enter"]
    res_hk_ok = await phys.execute(
        ScheduledAction(action="hotkey", params={"keys": ["command", "c"]}, generation=1),
        image=img,
        window=("PyCharm", "Main"),
        cancelled=lambda: False,
    )
    assert res_hk_ok.ok is True and hotkeys == [("command", "c")]
    res_hk_bad = await phys.execute(
        ScheduledAction(action="hotkey", params={"keys": ["command", "q"]}, generation=1),
        image=img,
        window=("PyCharm", "Main"),
        cancelled=lambda: False,
    )
    assert res_hk_bad.ok is False

    # 3) 运行中热更新授权范围：PyCharm → Safari，旧令牌与帧缓冲立即清空
    orch.frame_buffer.push_frame(_solid_image((10, 10, 10)), window=("PyCharm", "Main"))
    old_tok = orch.session.set_pending_approval({"action": "click", "params": {"x": 10, "y": 10}}, risk_reason="old")

    r_scope = client.post(
        "/stream/pet/skydive/v2/session/scope",
        json={"allowed_apps": ["Safari"], "allowed_region_ratio": [0.0, 0.0, 0.5, 1.0]},
    )
    assert r_scope.status_code == 200
    assert orch.session.consume_approval(old_tok) is None
    assert orch.frame_buffer.recent_frames(seconds=60.0) == []

    orch.vision._capture_fn = lambda: (_solid_image((40, 40, 40), (800, 600)), ("PyCharm", "Main", "com.jetbrains.pycharm"))
    assert await orch.vision.capture_action_frame() is None
    assert orch.vision.last_blocked_verdict is not None
    assert orch.vision.last_blocked_verdict.code == "APP_OUT_OF_SCOPE"


# ─────────────────────────────────────────────────────────────────────────────
# 场景 4：WebSocket 并发事件与非阻塞停机
# ─────────────────────────────────────────────────────────────────────────────


def test_e2e_ws_concurrent_events_and_nonblocking_stop(skydive_app):
    client = TestClient(skydive_app)
    assert client.post(
        "/stream/pet/skydive/v2/session/start",
        json={"goal": "", "mode": "guide", "auto_run_goal": False},
    ).status_code == 200

    orch = get_session_manager().active_orchestrator
    assert orch is not None

    async def slow_plan(*args, **kwargs):
        await asyncio.sleep(3.0)
        return {"action": "done", "reason": "late"}

    orch.vision._capture_fn = lambda: (_solid_image((20, 20, 20)), ("PyCharm", "Main", "com.jetbrains.pycharm"))
    orch.planner = HybridPlanner(fast_plan_fn=slow_plan)

    mgr = get_session_manager()
    with client.websocket_connect("/stream/pet/skydive/ws?api_key=e2e-ws-secret") as ws:
        assert ws.receive_json()["event"] == "connected"

        # 并发广播多条全局事件 + 慢指令 + ping + status + stop
        for i in range(5):
            mgr.broadcast_event({"event": "step_completed", "data": {"step": i}})
        ws.send_json({"cmd": "instruction", "text": "慢速规划任务"})
        ws.send_json({"cmd": "ping"})
        ws.send_json({"cmd": "status"})
        t0 = time.monotonic()
        ws.send_json({"cmd": "stop"})

        seen_events = set()
        for _ in range(15):
            msg = ws.receive_json()
            seen_events.add(msg.get("event"))
            if "stopped" in seen_events and "pong" in seen_events and "status" in seen_events:
                break

        assert {"pong", "status", "stopped"}.issubset(seen_events)
        assert (time.monotonic() - t0) < 1.5


# ─────────────────────────────────────────────────────────────────────────────
# 场景 5：原生抓屏短读管道 + SCK 窗口身份检测与 fail-closed
# ─────────────────────────────────────────────────────────────────────────────


def test_e2e_native_capture_short_read_pipe_and_sck_window_fail_closed(monkeypatch):
    jpg = _jpeg_bytes((100, 150, 200), (320, 180))
    meta = json.dumps(
        {"sequence": 7, "width": 320, "height": 180, "changedRect": [0, 0, 320, 180], "changeRatio": 0.5, "timestamp": time.time()},
    ).encode("utf-8")
    raw = struct.pack(">I", len(meta)) + meta + struct.pack(">I", len(jpg)) + jpg

    class _ChunkedPipe:
        def __init__(self, data: bytes, chunk_size: int = 7):
            self._data = data
            self._pos = 0
            self._chunk = chunk_size

        def read(self, n: int) -> bytes:
            if self._pos >= len(self._data):
                return b""
            end = min(len(self._data), self._pos + min(n, self._chunk))
            out = self._data[self._pos : end]
            self._pos = end
            return out

    pkt = parse_framed_packet(_ChunkedPipe(raw, chunk_size=7))
    assert pkt is not None
    assert pkt.sequence == 7 and pkt.width == 320 and pkt.height == 180
    assert pkt.jpeg_bytes == jpg
    assert pkt.image.size == (320, 180)

    # SCK 窗口检测使用真实 WindowDetector 实例方法，并在缺失身份时 fail-closed
    class _DetOK:
        def is_available(self):
            return True

        def get_active_window_with_identity(self):
            return ("Docs", "Google Chrome", "com.google.Chrome")

    class _DetMissingId:
        def is_available(self):
            return True

        def get_active_window_with_identity(self):
            return ("Docs", "Google Chrome", None)

    monkeypatch.setattr("modules.desktop_pet.window_detector.WindowDetector", _DetOK)
    assert _get_active_window_tuple() == ("Google Chrome", "Docs", "com.google.Chrome")

    monkeypatch.setattr("modules.desktop_pet.window_detector.WindowDetector", _DetMissingId)
    assert _get_active_window_tuple() is None


# ─────────────────────────────────────────────────────────────────────────────
# 场景 6：V1/V2 互斥 + V1 Frame.matches 边缘遮罩坐标钳制
# ─────────────────────────────────────────────────────────────────────────────


def test_e2e_v1_compat_edge_mask_and_v1_v2_mutual_exclusion(skydive_app):
    # V1 Frame.matches 边缘遮罩 (0, 0) / (99, 99) 不越界崩溃
    img = _solid_image((50, 50, 50), (100, 100))
    f1 = v1_skydive.Frame(img, ("Doc", "Editor"))
    f2 = v1_skydive.Frame(img.copy(), ("Doc", "Editor"))
    assert f1.matches(f2, mask_point=(0, 0), mask_radius=25) is True
    assert f1.matches(f2, mask_point=(99, 99), mask_radius=25) is True

    # V1 路由已退役，返回 404；V2 主干正常启停
    client = TestClient(skydive_app)
    assert client.post("/stream/pet/skydive/start", json={"goal": "V1任务", "live": False}).status_code == 404
    assert client.post("/stream/pet/skydive/stop", json={"session": "s1"}).status_code == 404
    assert client.post(
        "/stream/pet/skydive/v2/session/start",
        json={"goal": "V2任务", "mode": "guide", "auto_run_goal": False},
    ).status_code == 200
    assert client.post("/stream/pet/skydive/v2/session/stop", json={"reason": "done"}).status_code == 200


# ─────────────────────────────────────────────────────────────────────────────
# 场景 7：Overlay SSE 解析（含 : ping 保活）→ 虚拟光标 60FPS 动画与多屏坐标映射
# ─────────────────────────────────────────────────────────────────────────────


def test_e2e_overlay_sse_parse_keepalive_and_virtual_cursor_pipeline():
    # : ping 注释行、event 行与坏 JSON 均应安全忽略
    assert _parse_sse_line(b": ping - 2026-12-21\r\n") is None
    assert _parse_sse_line(b"event: overlay\n") is None
    assert _parse_sse_line(b"data: {bad json\n") is None

    # 正常 SSE data 帧驱动 VirtualCursorEngine 滑行 + 点击波纹
    raw_lines = [
        b'data: {"kind": "cursor_move", "payload": {"x": 100, "y": 100, "duration": 0.0}}\n',
        b'data: {"kind": "cursor_click", "payload": {"x": 360, "y": 240, "duration": 0.16, "clicks": 1, "glide_then_click": true, "label": "\xe7\x82\xb9\xe5\x87\xbb"}}\n',
        b'data: {"kind": "circle", "payload": {"x": 360, "y": 240, "radius": 28}, "ttl_ms": 1000}\n',
    ]
    engine = VirtualCursorEngine()
    for line in raw_lines:
        cmd = _parse_sse_line(line)
        assert cmd is not None
        engine.apply_command(cmd, now=10.0)

    # 滑行中段
    assert engine.tick(now=10.08) is True
    assert 100.0 < engine.x < 360.0
    # 到达目标点触发按压回弹与点击波纹
    assert engine.tick(now=10.18) is True
    assert abs(engine.x - 360.0) < 0.01 and abs(engine.y - 240.0) < 0.01
    assert engine.press_scale < 1.0
    assert len(engine.ripples) >= 2

    # 多屏（副屏偏移 x=1920）坐标映射
    sx, sy = map_image_to_screen(640, 360, (1280, 720), ScreenRect(x=1920, y=0, width=2560, height=1440))
    assert (sx, sy) == (3200.0, 720.0)
