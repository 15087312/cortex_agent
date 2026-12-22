"""回归测试：验证从 MiG-NJU/MiniSkydive (Apache-2.0) 移植的三大核心模块。

1. macOS 原生 ScreenCaptureKit 高频屏幕采集 (`native_capture.py` + `vision_stream.py`)
2. SenseVoice-Small (int8) 低延迟本地流式 ASR (`sensevoice_asr.py` + `asr.py` + `streaming_asr.py`)
3. KV-Cache 不可变前缀记忆 + 红色十字准星校准 + PostActionReflector (`kv_memory.py` + `orchestrator.py`)
"""
from __future__ import annotations

import io
import json
import struct
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image


def _make_jpeg(color=(40, 80, 120), size=(320, 180)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def test_native_capture_binary_packet_framing_and_malformed_rejection():
    from modules.desktop_pet.skydive_runtime.native_capture import parse_framed_packet

    jpeg = _make_jpeg((10, 200, 30), (640, 360))
    meta = {
        "sequence": 7,
        "displayId": 1,
        "width": 640,
        "height": 360,
        "changedRect": [10, 20, 100, 80],
        "changeRatio": 0.125,
        "timestamp": 1700000000.5,
    }
    meta_bytes = json.dumps(meta).encode("utf-8")
    raw = (
        struct.pack(">I", len(meta_bytes))
        + meta_bytes
        + struct.pack(">I", len(jpeg))
        + jpeg
    )
    pkt = parse_framed_packet(io.BytesIO(raw))
    assert pkt is not None
    assert pkt.sequence == 7
    assert (pkt.width, pkt.height) == (640, 360)
    assert pkt.changed_rect == (10, 20, 100, 80)
    assert pkt.change_ratio == pytest.approx(0.125)
    assert pkt.image.size == (640, 360)

    # 畸形或超长包安全返回 None
    assert parse_framed_packet(io.BytesIO(b"\x00\x00")) is None
    assert parse_framed_packet(io.BytesIO(struct.pack(">I", 999999))) is None


def test_sensevoice_dir_resolution_transcription_and_250ms_streaming(tmp_path, monkeypatch):
    from modules.desktop_pet.voice import asr as asr_mod
    from modules.desktop_pet.voice.sensevoice_asr import (
        LocalSenseVoiceASR,
        has_sensevoice_model,
        resolve_sensevoice_dir,
    )
    from modules.desktop_pet.voice.streaming_asr import StreamingASR

    model_dir = tmp_path / "sensevoice"
    model_dir.mkdir()
    (model_dir / "model.int8.onnx").write_bytes(b"fake-onnx")
    (model_dir / "tokens.txt").write_text("0 <blk>\n", encoding="utf-8")

    monkeypatch.setenv("SKYDIVE_LOCAL_ASR_DIR", str(model_dir))
    assert resolve_sensevoice_dir() == model_dir
    assert has_sensevoice_model() is True

    # 用假 sherpa-onnx recognizer 验证 PCM int16 -> float32 解码链路
    received_samples = []

    class _FakeStream:
        def __init__(self):
            self.result = SimpleNamespace(text="打开终端并运行测试")

        def accept_waveform(self, rate, samples):
            received_samples.append((rate, len(samples)))

    class _FakeRecognizer:
        def create_stream(self):
            return _FakeStream()

        def decode_stream(self, stream):
            pass

    sv = LocalSenseVoiceASR(recognizer_factory=lambda: _FakeRecognizer())
    assert sv.is_available() is True
    pcm = (b"\x01\x00" * 1600)
    text = sv.transcribe_pcm(pcm, sample_rate=16000)
    assert text == "打开终端并运行测试"
    assert received_samples == [(16000, 1600)]

    # asr.transcribe_pcm 优先走 SenseVoice；StreamingASR 自动切到 250ms 增量间隔
    from config.settings import settings

    monkeypatch.setattr("modules.desktop_pet.voice.sensevoice_asr.get_sensevoice_asr", lambda auto_download=False: sv)
    monkeypatch.setattr(settings, "PERCEPTION_VOICE_BACKEND", "local")
    assert asr_mod.active_asr_backend() == "sensevoice"
    assert asr_mod.transcribe_pcm(pcm, sample_rate=16000) == "打开终端并运行测试"

    stream_asr = StreamingASR()
    assert stream_asr.SEGMENT_INTERVAL == pytest.approx(0.25)


def test_shared_kv_cache_memory_hysteresis_compaction_and_image_pruning():
    from modules.desktop_pet.skydive_runtime.kv_memory import KVScreenFrame, SharedKVCacheMemory

    mem = SharedKVCacheMemory(
        "IMMUTABLE SYSTEM PROMPT",
        max_tokens=6000,
        reserve_output_tokens=1000,
        pin_prefix_tokens=800,
        evict_high_ratio=0.80,
        evict_target_ratio=0.50,
        image_token_estimate=1200,
    )
    jpeg = _make_jpeg((20, 40, 60), (1280, 720))
    # 开局钉住回合
    mem.append_user(
        "初始目标：帮我查报错",
        frame=KVScreenFrame(jpeg_bytes=jpeg, width=1280, height=720, seq=mem.next_seq()),
        pinned=True,
    )
    mem.append_assistant("收到，先看首帧")
    assert mem.prefix_epoch == 0

    # 追加多轮直到触发 80% -> 50% 块级压缩
    compacted = False
    for i in range(6):
        ev = mem.append_user(
            f"第 {i + 1} 步画面变化",
            frame=KVScreenFrame(jpeg_bytes=jpeg, width=1280, height=720, seq=mem.next_seq()),
        )
        mem.append_assistant(f"执行动作 {i + 1}")
        compacted = compacted or ev

    assert compacted is True
    assert mem.prefix_epoch >= 1
    st = mem.stats()
    assert st["evicted_turns"] >= 2

    # 剥离旧图像，仅保留最近 2 帧图像字节
    pruned = mem.prune_old_images(keep_recent_frames=2)
    assert pruned >= 0
    assert mem.stats()["active_images"] <= 2

    msgs = mem.to_openai_messages()
    assert msgs[0]["role"] == "system" and msgs[0]["content"] == "IMMUTABLE SYSTEM PROMPT"
    assert any("ARCHIVED MEMORY SUMMARY" in str(m["content"]) for m in msgs if m["role"] == "user")


def test_annotate_pointer_marker_draws_red_crosshair_without_mutating_source():
    from modules.desktop_pet.skydive_runtime.kv_memory import annotate_pointer_marker

    src = Image.new("RGB", (200, 120), (30, 30, 30))
    marked = annotate_pointer_marker(src, 100, 60)
    # 原图未被原地篡改
    assert src.getpixel((100, 60)) == (30, 30, 30)
    # 目标中心绘制了鲜明红点
    r, g, b = marked.getpixel((100, 60))
    assert r > 200 and g < 60 and b < 60


@pytest.mark.asyncio
async def test_post_action_reflector_rejects_premature_done_and_drives_corrective_ax_step():
    from modules.desktop_pet.skydive_runtime.executors import AccessibilityExecutor
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.kv_memory import PostActionReflector
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.planner import HybridPlanner
    from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    seen_goals = []
    ax_clicks = []
    plan_seq = [
        {"action": "done", "reason": "我以为完成了"},
        {"action": "click", "x": 400, "y": 220, "reason": "按反思计划点击确认按钮"},
        {"action": "done", "reason": "确认按钮已点完，任务完成"},
    ]
    reflect_seq = [
        json.dumps({"task_completed": False, "should_continue": True, "next_action_plan": "页面确认按钮尚未点击，请点击 (400, 220)"}),
        json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}),
    ]

    async def fake_plan(jpeg, size, goal, history):
        seen_goals.append(goal)
        return plan_seq.pop(0)

    async def fake_reflect(jpeg, size, prompt):
        return reflect_seq.pop(0)

    sess = SkydiveSession(goal="点击确认按钮并完成保存", mode=ControlMode.BACKGROUND)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(
            buf,
            capture_fn=lambda: (Image.new("RGB", (1280, 720), (45, 45, 45)), ("PyCharm", "Dialog", "com.jetbrains.pycharm")),
        ),
        planner=HybridPlanner(fast_plan_fn=fake_plan),
        accessibility_executor=AccessibilityExecutor(
            platform_override="darwin",
            macos_backend=lambda act, params: (ax_clicks.append((act, params)) or True, "ok"),
        ),
        reflector=PostActionReflector(fake_reflect),
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
        mac_ax_only=True,
    )
    orch.voice._enable_real_tts = False

    results = await orch.run_goal_loop(auto_execute=True, max_loop_steps=5)
    assert [r["status"] for r in results] == ["done", "executed", "done"]
    assert results[0]["reflection"]["task_completed"] is False
    assert results[2]["reflection"]["task_completed"] is True
    assert any("反思纠偏计划" in g for g in seen_goals)
    assert len(ax_clicks) == 1 and ax_clicks[0][0] == "click"
    assert orch.kv_memory.stats()["turns"] >= 2


def test_miniskydive_apache2_attribution_file_exists():
    lic = (
        Path(__file__).resolve().parents[2]
        / "modules"
        / "desktop_pet"
        / "skydive_runtime"
        / "THIRD_PARTY_MINISKYDIVE_LICENSE.txt"
    )
    assert lic.is_file()
    txt = lic.read_text(encoding="utf-8")
    assert "Apache License" in txt
    assert "MiG-NJU/MiniSkydive" in txt
    assert "skydive_sck_helper.swift" in txt
    assert "sensevoice_asr.py" in txt
    assert "kv_memory.py" in txt
    assert "dual_llm.py" in txt
    assert "history_store.py" in txt
    if sys.platform == "darwin":
        helper = lic.parent / "native" / "skydive_sck_helper"
        assert helper.is_file()


@pytest.mark.asyncio
async def test_full_fast_slow_escalate_recall_history_and_cross_restart_memory_e2e(tmp_path):
    """端到端真实接线测试（零跳过）：
    - 默认自动挂载 DualModeVisionLLM（Fast enable_thinking=False 流式 + Slow reasoning_effort=low JSON）；
    - Fast <-> Slow 严格共享同一 Message 0 不可变系统前缀并记录 cached_tokens；
    - Fast 返回 escalate -> 自动触发 Slow -> Slow 发出 `recall_history` -> 从磁盘读取历史日志与历史截图喂回 Slow；
    - 执行 macOS 无障碍点击并持久化到 history.txt / events.jsonl / frames/；
    - 新会话重启后自动把持久化摘要注入 kv_memory，且 /v2/memory/recall 可直接查询。
    """
    import httpx
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from modules.desktop_pet.skydive_api import router as skydive_router
    from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM
    from modules.desktop_pet.skydive_runtime.executors import AccessibilityExecutor
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore
    from modules.desktop_pet.skydive_runtime.kv_memory import KVScreenFrame
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    mem_root = tmp_path / "skydive_mem"
    store = SkydiveHistoryStore(runs_dir=mem_root, session_id="desktop_main", include_legacy_sessions=True)
    # 预先写入一条较早的归档记录与历史截图，供 Slow 反思器 recall_history 回溯验证
    store.log_user_input("之前在 PyCharm 里跑测试失败了", source="voice")
    store.save_frame(
        KVScreenFrame(jpeg_bytes=_make_jpeg((180, 20, 20), (640, 360)), width=640, height=360, seq=1, app="PyCharm"),
        label="prev_err",
    )

    recorded_payloads = []
    fast_replies = [
        json.dumps({"action": "escalate", "reason": "需要回溯 PyCharm 历史截图再决定"}, ensure_ascii=False),
        json.dumps({"action": "click", "x": 300, "y": 180, "reason": "按反思计划点击运行按钮"}, ensure_ascii=False),
        json.dumps({"action": "done", "reason": "已点击完成"}, ensure_ascii=False),
    ]
    slow_replies = [
        json.dumps({"task_completed": False, "should_continue": True, "next_action_plan": "recall_history last 10m PyCharm"}),
        json.dumps({"task_completed": False, "should_continue": True, "next_action_plan": "请点击运行按钮 (300, 180)"}),
        json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}),
    ]

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_payloads.append(body)
        if body.get("stream"):
            # Fast 模式（enable_thinking=False）SSE 流式响应
            text = fast_replies.pop(0)
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'content': text}}]})}\n\n"
                f"data: {json.dumps({'choices': [], 'usage': {'prompt_tokens': 1500, 'prompt_tokens_details': {'cached_tokens': 1200}}})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})
        # Slow 模式（enable_thinking=True, reasoning_effort=low）JSON 响应
        text = slow_replies.pop(0)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": text, "reasoning_content": "checking screen and history"}}],
                "usage": {"prompt_tokens": 2100, "prompt_tokens_details": {'cached_tokens': 1800}},
            },
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler))
    dual_llm = DualModeVisionLLM(
        base_url="http://127.0.0.1:19999/v1",
        api_key="test-key",
        fast_model="qwen-vl-fast",
        slow_model="qwen-vl-fast",
        dialect="openai",
        http_client=http_client,
    )

    ax_calls = []
    sess = SkydiveSession(goal="点运行按钮", mode=ControlMode.BACKGROUND)
    buf = SessionFrameBuffer()
    # 注意：故意不传 planner 和 reflector，验证生产默认自动接线！
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(
            buf,
            capture_fn=lambda: (Image.new("RGB", (1280, 720), (35, 35, 35)), ("PyCharm", "Main", "com.jetbrains.pycharm")),
        ),
        accessibility_executor=AccessibilityExecutor(
            platform_override="darwin",
            macos_backend=lambda act, params: (ax_calls.append((act, params)) or True, "ok"),
        ),
        dual_llm=dual_llm,
        history_store=store,
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
        mac_ax_only=True,
    )
    orch.voice._enable_real_tts = False
    assert orch.reflector is not None, "默认运行时必须自动挂载 Slow PostActionReflector"

    try:
        results = await orch.run_goal_loop(auto_execute=True, max_loop_steps=5)
        assert [r["status"] for r in results] == ["escalated", "executed", "done"]
        assert len(ax_calls) == 1 and ax_calls[0][0] == "click"

        # 校验真实发出的 HTTP 载荷：既有 Fast (enable_thinking=False)，又有 Slow (enable_thinking=True, reasoning_effort=low)
        fast_reqs = [p for p in recorded_payloads if p.get("stream") is True]
        slow_reqs = [p for p in recorded_payloads if p.get("stream") is False]
        assert len(fast_reqs) == 3
        assert len(slow_reqs) == 3
        assert all(p["chat_template_kwargs"]["enable_thinking"] is False for p in fast_reqs)
        assert all(p["chat_template_kwargs"]["enable_thinking"] is True for p in slow_reqs)
        assert all(p.get("reasoning_effort") == "low" for p in slow_reqs)

        # 校验 Fast 与 Slow 共享 100% 字节一致的不可变系统提示词（Message 0），且记录了 cached_tokens
        sys_prompts = {p["messages"][0]["content"] for p in recorded_payloads}
        assert len(sys_prompts) == 1
        assert orch.kv_memory.stats()["last_cached_tokens"] == 1800

        # 校验 Slow recall_history 确实把磁盘归档日志与历史截图喂给了第 2 次 Slow 请求
        recall_slow_msg = slow_reqs[1]["messages"][-1]
        assert "RECALLED PERSISTENT MEMORY" in str(recall_slow_msg["content"])
        assert isinstance(recall_slow_msg["content"], list) and any(
            part.get("type") == "image_url" for part in recall_slow_msg["content"]
        )

        # 校验持久化文件已落盘：history.txt / events.jsonl / frames/*.jpg
        hist_txt = store.history_path.read_text(encoding="utf-8")
        assert "[FAST_ACTION" in hist_txt
        assert "[LOW_THINK_REFLECT" in hist_txt
        assert "[HISTORY_RECALL]" in hist_txt
        assert len(list(store.frames_dir.glob("*.jpg"))) >= 2

        # 校验跨重启自动加载 startup_digest 到新会话的 kv_memory
        store2 = SkydiveHistoryStore(runs_dir=mem_root, session_id="desktop_main", include_legacy_sessions=True)
        sess2 = SkydiveSession(goal="继续上次的事", mode=ControlMode.BACKGROUND)
        orch2 = SkydiveOrchestrator(
            sess2,
            frame_buffer=SessionFrameBuffer(),
            vision_stream=DualPathVisionStream(SessionFrameBuffer(), capture_fn=lambda: None),
            dual_llm=dual_llm,
            history_store=store2,
            post_action_wait_s=0.0,
            cursor_click_anim_s=0.0,
        )
        msgs2 = orch2.kv_memory.to_openai_messages()
        assert any("PERSISTENT COMPUTER MEMORY" in str(m["content"]) for m in msgs2 if m["role"] == "user")

        # 校验 /v2/memory/recall HTTP 端点可直接检索持久化记忆
        app = FastAPI()
        app.include_router(skydive_router, prefix="/stream/pet")
        app.state.skydive_v2 = orch
        client = TestClient(app)
        r_mem = client.get("/stream/pet/skydive/v2/memory/recall", params={"q": "last 10m PyCharm"})
        assert r_mem.status_code == 200
        d = r_mem.json()["data"]
        assert d["matched_lines"] >= 1
        assert d["matched_frames"] >= 1
    finally:
        await http_client.aclose()


def test_regression_native_capture_handles_short_read_pipe():
    """回归：unbuffered 管道短读（每次只返回几十字节）也能完整拼装 JPEG 帧包。"""
    from modules.desktop_pet.skydive_runtime.native_capture import parse_framed_packet

    jpeg = _make_jpeg((90, 140, 210), (640, 360))
    meta = {
        "sequence": 12,
        "displayId": 1,
        "width": 640,
        "height": 360,
        "changedRect": [0, 0, 640, 360],
        "changeRatio": 0.5,
        "timestamp": 1700000100.0,
    }
    meta_bytes = json.dumps(meta).encode("utf-8")
    raw = struct.pack(">I", len(meta_bytes)) + meta_bytes + struct.pack(">I", len(jpeg)) + jpeg

    class _ShortReadStream:
        def __init__(self, data: bytes, max_chunk: int = 37):
            self._data = data
            self._pos = 0
            self._max = max_chunk

        def read(self, n: int = -1) -> bytes:
            if self._pos >= len(self._data):
                return b""
            take = min(n if n > 0 else self._max, self._max, len(self._data) - self._pos)
            out = self._data[self._pos : self._pos + take]
            self._pos += take
            return out

    pkt = parse_framed_packet(_ShortReadStream(raw, max_chunk=37))
    assert pkt is not None
    assert pkt.sequence == 12
    assert pkt.image.size == (640, 360)
    assert len(pkt.jpeg_bytes) == len(jpeg)


def test_regression_sck_active_window_tuple_uses_real_detector_and_fails_closed(monkeypatch):
    """回归：_get_active_window_tuple 使用 WindowDetector.get_active_window_with_identity，缺身份时 fail-closed。"""
    from modules.desktop_pet.skydive_runtime.vision_stream import _get_active_window_tuple
    from modules.desktop_pet.window_detector import WindowDetector

    monkeypatch.setattr(WindowDetector, "is_available", lambda self: True)
    monkeypatch.setattr(
        WindowDetector,
        "get_active_window_with_identity",
        lambda self: ("Docs - Chrome", "Google Chrome", "com.google.Chrome"),
    )
    assert _get_active_window_tuple() == ("Google Chrome", "Docs - Chrome", "com.google.Chrome")

    monkeypatch.setattr(
        WindowDetector,
        "get_active_window_with_identity",
        lambda self: ("Docs - Chrome", "Google Chrome", None),
    )
    assert _get_active_window_tuple() is None


def test_regression_history_store_recall_window_end_only(tmp_path):
    """回归：recall_window 仅传入 end 不传 start 时不再触发 AssertionError。"""
    from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore

    store = SkydiveHistoryStore(runs_dir=tmp_path, session_id="end_only_test", include_legacy_sessions=False)
    store.log_user_input("测试仅传 end 参数", source="dock")
    res = store.recall_window(start=None, end="23:59:59")
    assert res.total_matched_lines >= 1
    assert any("测试仅传 end 参数" in ln for ln in res.lines)


@pytest.mark.asyncio
async def test_regression_orchestrator_resume_respects_mac_ax_only():
    """回归：mac_ax_only=True 时 resume_session 不得启动物理键鼠接管监听。"""
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
    from modules.desktop_pet.skydive_runtime.takeover import UserTakeoverMonitor
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    mon = UserTakeoverMonitor(
        on_takeover=lambda _: None,
        cursor_pos_fn=lambda: (100, 100),
        keyboard_active_fn=lambda: False,
        release_fn=lambda: None,
    )
    sess = SkydiveSession(goal="test", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=lambda: None),
        takeover_monitor=mon,
        mac_ax_only=True,
        post_action_wait_s=0.0,
    )
    orch.pause_session("test")
    orch.resume_session()
    assert mon._running is False
    orch.stop("test_done")


@pytest.mark.asyncio
async def test_regression_planner_does_not_pollute_kv_memory_on_llm_error():
    """回归：DualModeVisionLLM 抛出异常或返回非法 JSON 时，kv_memory 不残留悬空回合。"""
    from modules.desktop_pet.skydive_runtime.kv_memory import SharedKVCacheMemory
    from modules.desktop_pet.skydive_runtime.planner import HybridPlanner

    class _FailingDualLLM:
        def is_openai_compatible(self) -> bool:
            return True

        async def call_fast_action(self, messages):
            raise RuntimeError("404 No endpoints found")

    kv = SharedKVCacheMemory("SYS")
    planner = HybridPlanner(dual_llm=_FailingDualLLM())
    try:
        await planner.plan_next(
            goal="点一下按钮",
            action_image=Image.new("RGB", (320, 180), (20, 20, 20)),
            history=[],
            kv_memory=kv,
        )
    except Exception:
        pass
    assert kv.stats()["turns"] == 0


def test_regression_v1_frame_matches_clamps_edge_coordinates():
    """回归：V1 Frame.matches 对贴边坐标 (0, 0) / (w-1, h-1) 裁剪不越界。"""
    from modules.desktop_pet.skydive_runtime.primitives import Frame, Pointer

    img = Image.new("RGB", (64, 64), (100, 100, 100))
    f1 = Frame(img, ("Title", "App"))
    f2 = Frame(img.copy(), ("Title", "App"))
    assert f1.matches(f2, Pointer(action="click", x=0, y=0, reason="top-left")) is True
    assert f1.matches(f2, Pointer(action="click", x=63, y=63, reason="bottom-right")) is True


@pytest.mark.asyncio
async def test_regression_accessibility_missing_copy_attr_and_keyboard_actions(monkeypatch):
    """回归：AXUIElementCopyAttributeValue 缺失时安全返回 False；macOS AX 支持 press 和白名单 hotkey。"""
    import types
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.desktop_pet.skydive_runtime.executors.accessibility import AccessibilityExecutor
    from modules.desktop_pet.skydive_runtime.scheduler import ScheduledAction
    from modules.output_system.input_controller import input_controller

    fake_ax = types.SimpleNamespace(
        AXIsProcessTrusted=lambda: True,
        AXUIElementCopyElementAtPosition=lambda *a: (0, object()),
        AXUIElementCreateApplication=lambda pid: object(),
        AXUIElementCreateSystemWide=lambda: object(),
        AXUIElementGetPid=lambda el, _: (0, 100),
        AXUIElementPerformAction=lambda el, act: 0,
        AXUIElementSetAttributeValue=lambda *a: 0,
    )
    monkeypatch.setitem(sys.modules, "ApplicationServices", fake_ax)
    monkeypatch.setattr(ToolRegistry, "is_tool_enabled", lambda name: True)
    monkeypatch.setattr(input_controller, "get_status", lambda: {"paused": False, "controller_available": True})
    pressed = []
    hotkeys = []
    monkeypatch.setattr(input_controller, "press", lambda k: pressed.append(k) or True)
    monkeypatch.setattr(input_controller, "hotkey", lambda *ks: hotkeys.append(ks) or True)

    ax = AccessibilityExecutor(platform_override="darwin")
    res_scroll = await ax.execute(ScheduledAction(action="scroll", params={"x": 10, "y": 10, "clicks": -3}, generation=1))
    assert res_scroll.ok is False
    assert "AXUIElementCopyAttributeValue" in res_scroll.message

    res_press = await ax.execute(ScheduledAction(action="press", params={"key": "enter"}, generation=1))
    assert res_press.ok is True
    assert pressed == ["enter"]

    res_hk = await ax.execute(ScheduledAction(action="hotkey", params={"keys": ["command", "l"]}, generation=1))
    assert res_hk.ok is True
    assert hotkeys == [("command", "l")]

    res_bad_hk = await ax.execute(ScheduledAction(action="hotkey", params={"keys": ["command", "q"]}, generation=1))
    assert res_bad_hk.ok is False
    assert "白名单" in res_bad_hk.message



def test_incremental_action_stream_parser_ndjson_array_and_wrapper():
    from modules.desktop_pet.skydive_runtime.planner import IncrementalActionStreamParser

    parser = IncrementalActionStreamParser(max_actions=5)
    # 模拟逐块到达的 NDJSON（字符串里含转义花括号也不误切）
    chunks = [
        '{"action":"click","x":120,"y":240,"reason":"点',
        '击输入框"}\n{"action":"type","text":"hi {ok}","reason":"输入',
        '文本"}\n{"action":"press","key":"enter","reason":"回车"}',
    ]
    out1 = parser.feed(chunks[0])
    assert out1 == []
    out2 = parser.feed(chunks[1])
    assert len(out2) == 1 and out2[0]["action"] == "click"
    out3 = parser.feed(chunks[2])
    assert [o["action"] for o in out3] == ["type", "press"]
    assert out3[0]["text"] == "hi {ok}"

    # 支持 JSON 数组与 {"actions": [...]} 包装格式
    p_arr = IncrementalActionStreamParser(max_actions=4)
    arr_out = p_arr.feed('[{"action":"click","x":1,"y":2,"reason":"a"},{"action":"press","key":"enter","reason":"b"}]')
    assert [o["action"] for o in arr_out] == ["click", "press"]

    p_wrap = IncrementalActionStreamParser(max_actions=4)
    wrap_out = p_wrap.feed('{"actions":[{"action":"move","x":10,"y":20,"reason":"m"},{"action":"done","reason":"ok"}]}')
    assert [o["action"] for o in wrap_out] == ["move", "done"]


@pytest.mark.asyncio
async def test_streaming_multi_action_dispatch_executes_before_stream_ends(tmp_path):
    """第 1 项：Fast SSE 流式吐出多步动作时，第 1 个动作在流结束前即已异步执行。"""
    import asyncio
    from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM
    from modules.desktop_pet.skydive_runtime.executors import AccessibilityExecutor
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    timeline = []
    first_action_done = asyncio.Event()

    class _ChunkedDualLLM(DualModeVisionLLM):
        def is_openai_compatible(self) -> bool:
            return True

        async def probe_max_model_len(self, *, force: bool = False):
            return 16384

        async def stream_fast_action(self, messages):
            self.last_ttft_ms = 18.0
            self.last_usage = {"prompt_tokens": 500, "prompt_tokens_details": {"cached_tokens": 400}}
            yield json.dumps({"action": "click", "x": 180, "y": 260, "reason": "点输入框"}, ensure_ascii=False) + "\n"
            # 确认第 1 个动作在流尚未结束前就已经被 executor_worker 消费执行
            await asyncio.wait_for(first_action_done.wait(), timeout=1.0)
            timeline.append("stream_second_chunk")
            yield json.dumps({"action": "type", "text": "hello", "reason": "输入hello"}, ensure_ascii=False) + "\n"
            yield json.dumps({"action": "press", "key": "enter", "reason": "按回车"}, ensure_ascii=False)
            timeline.append("stream_end")

    def _ax_backend(act, params):
        timeline.append(f"exec:{act}")
        if act == "click":
            first_action_done.set()
        return True, "ok"

    frames = [
        (Image.new("RGB", (1280, 720), (30, 30, 30)), ("Safari", "Search", "com.apple.Safari")),
        (Image.new("RGB", (1280, 720), (90, 90, 90)), ("Safari", "Results", "com.apple.Safari")),
    ]
    idx = {"i": 0}

    def _cap():
        cur = frames[min(idx["i"], len(frames) - 1)]
        idx["i"] += 1
        return cur

    sess = SkydiveSession(goal="搜索 hello 并回车", mode=ControlMode.BACKGROUND)
    buf = SessionFrameBuffer()
    store = SkydiveHistoryStore(runs_dir=tmp_path / "stream_mem", session_id="stream_e2e", include_legacy_sessions=False)
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=_cap),
        accessibility_executor=AccessibilityExecutor(platform_override="darwin", macos_backend=_ax_backend),
        dual_llm=_ChunkedDualLLM(base_url="http://127.0.0.1:19999/v1", api_key="k", fast_model="m"),
        history_store=store,
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
        mac_ax_only=True,
    )
    orch.voice._enable_real_tts = False

    res = await orch.run_step(auto_execute=True)
    assert res["status"] == "executed"
    assert res["streamed_actions"] == ["click", "type", "press"]
    assert res["streamed_count"] == 3
    assert timeline.index("exec:click") < timeline.index("stream_second_chunk")
    assert orch.kv_memory.max_tokens == 16384


@pytest.mark.asyncio
async def test_thinking_time_frames_and_post_action_fresh_frame_polling(tmp_path):
    """第 2 项：思考期间持续采帧并附带给下一轮；动作后轮询拿到新画面即刻提前返回。"""
    import asyncio
    from modules.desktop_pet.skydive_runtime.executors import AccessibilityExecutor
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.planner import HybridPlanner
    from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    seq_imgs = [
        (Image.new("RGB", (640, 360), (20, 20, 20)), ("App", "T0", "com.test.app")),
        (Image.new("RGB", (640, 360), (140, 40, 40)), ("App", "T1_mid_think", "com.test.app")),
        (Image.new("RGB", (640, 360), (140, 40, 40)), ("App", "T1_same", "com.test.app")),
        (Image.new("RGB", (640, 360), (40, 180, 40)), ("App", "T2_fresh", "com.test.app")),
    ]
    pos = {"i": 0}

    def _cap():
        item = seq_imgs[min(pos["i"], len(seq_imgs) - 1)]
        pos["i"] += 1
        return item

    async def _slow_plan(jpeg, size, goal, history):
        await asyncio.sleep(0.06)
        return {"action": "click", "x": 100, "y": 100, "reason": "点一下"}

    sess = SkydiveSession(goal="测试思考期采帧", mode=ControlMode.BACKGROUND)
    buf = SessionFrameBuffer()
    store = SkydiveHistoryStore(runs_dir=tmp_path / "think_mem", session_id="think_e2e", include_legacy_sessions=False)
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=_cap),
        planner=HybridPlanner(fast_plan_fn=_slow_plan),
        accessibility_executor=AccessibilityExecutor(platform_override="darwin", macos_backend=lambda a, p: (True, "ok")),
        history_store=store,
        thinking_frame_interval_s=0.02,
        max_thinking_frames=2,
        post_action_wait_s=0.05,
        post_action_fresh_timeout_s=0.40,
        post_action_poll_interval_s=0.02,
        cursor_click_anim_s=0.0,
        mac_ax_only=True,
    )
    orch.voice._enable_real_tts = False

    res = await orch.run_step(auto_execute=True)
    assert res["status"] == "executed"
    assert len(orch._pending_thinking_frames) >= 1
    assert res["post_action_wait"]["fresh"] is True
    assert res["post_action_wait"]["waited_ms"] < 350.0


@pytest.mark.asyncio
async def test_kv_idle_rollover_85_ephemeral_user_and_background_prefill():
    """第 3 项：85% 空闲提前滚动压缩 + messages_with_ephemeral_user 无污染 + 后台 max_tokens=1 Prefill。"""
    import asyncio
    import httpx
    from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.kv_memory import KVScreenFrame, SharedKVCacheMemory
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    mem = SharedKVCacheMemory(
        "SYS",
        max_tokens=8000,
        reserve_output_tokens=1000,
        pin_prefix_tokens=400,
        idle_rollover_ratio=0.85,
        evict_high_ratio=0.95,
        evict_target_ratio=0.55,
        image_token_estimate=1200,
    )
    jpeg = _make_jpeg((15, 30, 45), (1280, 720))
    mem.append_user("pinned goal", frame=None, pinned=True)
    mem.append_assistant("ack")
    for i in range(5):
        mem.append_user(
            f"step {i}",
            frame=KVScreenFrame(jpeg_bytes=jpeg, width=1280, height=720, seq=mem.next_seq()),
        )
        mem.append_assistant(f"done {i}")

    turns_before = mem.stats()["turns"]
    ephemeral_msgs = mem.messages_with_ephemeral_user("probe only", frame=None)
    assert ephemeral_msgs[-1]["content"] == "probe only"
    assert mem.stats()["turns"] == turns_before  # 无污染

    assert mem.needs_idle_rollover() is True

    # 通过 mock HTTP 验证 /models 限幅与 max_tokens=1 prefill 请求
    seen_reqs = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_reqs.append((req.method, req.url.path, req.content.decode("utf-8")))
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "qwen-vl", "max_model_len": 12288}]})
        body = json.loads(req.content.decode("utf-8"))
        assert body["max_tokens"] == 1
        assert body["stream"] is False
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": ""}}], "usage": {"prompt_tokens": 1100, "prompt_tokens_details": {"cached_tokens": 900}}},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    dual = DualModeVisionLLM(
        base_url="http://127.0.0.1:19999/v1",
        api_key="test",
        fast_model="qwen-vl",
        http_client=client,
    )
    try:
        probed = await dual.probe_max_model_len()
        assert probed == 12288
        assert mem.clamp_max_tokens(probed) == 8000

        sess = SkydiveSession(goal="prefill test", mode=ControlMode.BACKGROUND)
        buf = SessionFrameBuffer()
        orch = SkydiveOrchestrator(
            sess,
            frame_buffer=buf,
            vision_stream=DualPathVisionStream(buf, capture_fn=lambda: None),
            dual_llm=dual,
            post_action_wait_s=0.0,
        )
        orch.kv_memory = mem
        task = orch.schedule_background_prefill(reason="unit_test")
        assert task is not None
        res = await task
        assert res["ok"] is True
        assert orch.kv_memory.stats()["idle_rollover_events"] >= 1
        assert orch.kv_memory.stats()["last_cached_tokens"] == 900
        assert any(path.endswith("/chat/completions") for _, path, _ in seen_reqs)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_action_cycle_detection_and_slow_escalation():
    """第 4 项：1/2/3 步动作死循环签名检测 + run_goal_loop 自动升级 Slow 反思器换策略。"""
    from modules.desktop_pet.skydive_runtime.executors import AccessibilityExecutor
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.kv_memory import PostActionReflector
    from modules.desktop_pet.skydive_runtime.orchestrator import (
        SkydiveOrchestrator,
        action_signature,
        detect_action_cycle,
    )
    from modules.desktop_pet.skydive_runtime.planner import HybridPlanner
    from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    # 1 步连续重复 [A, A, A]（邻近坐标量化为同签名）
    a1 = action_signature("click", {"x": 312, "y": 200})
    a2 = action_signature("click", {"x": 316, "y": 198})
    assert a1 == a2
    assert detect_action_cycle([a1, a2, a1])["period"] == 1
    # 2 步循环 [A, B, A, B]
    b = action_signature("scroll", {"x": 300, "y": 200, "clicks": -3})
    assert detect_action_cycle([a1, b, a1, b])["period"] == 2
    # 3 步循环 [A, B, C, A, B, C]
    c = action_signature("press", {"key": "tab"})
    assert detect_action_cycle([a1, b, c, a1, b, c])["period"] == 3
    assert detect_action_cycle([a1, b, c]) is None

    # E2E：连续 3 次重复点同一处 -> 自动触发 cycle_detected -> Slow 反思器返回新计划打破循环
    plan_seq = [
        {"action": "click", "x": 300, "y": 200, "reason": "点按钮"},
        {"action": "click", "x": 302, "y": 199, "reason": "再点按钮"},
        {"action": "click", "x": 301, "y": 201, "reason": "第三次点按钮"},
        {"action": "click", "x": 700, "y": 400, "reason": "按反思建议点右侧确认"},
        {"action": "done", "reason": "完成"},
    ]
    seen_goals = []
    reflect_calls = []

    async def _plan(jpeg, size, goal, history):
        seen_goals.append(goal)
        return plan_seq.pop(0)

    async def _reflect(jpeg, size, prompt):
        reflect_calls.append(prompt)
        if len(reflect_calls) == 1:
            return json.dumps({"task_completed": False, "should_continue": True, "next_action_plan": "停止重复点左侧，改为点击 (700, 400)"})
        return json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""})

    sess = SkydiveSession(goal="完成提交", mode=ControlMode.BACKGROUND)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(
            buf,
            capture_fn=lambda: (Image.new("RGB", (1280, 720), (40, 40, 40)), ("App", "Win", "com.test.app")),
        ),
        planner=HybridPlanner(fast_plan_fn=_plan),
        accessibility_executor=AccessibilityExecutor(platform_override="darwin", macos_backend=lambda a, p: (True, "ok")),
        reflector=PostActionReflector(_reflect),
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
        mac_ax_only=True,
    )
    orch.voice._enable_real_tts = False

    results = await orch.run_goal_loop(auto_execute=True, max_loop_steps=6)
    assert any("cycle_detected" in r for r in results)
    assert any("改为点击 (700, 400)" in g for g in seen_goals)
    assert len(reflect_calls) == 2


def test_parse_v2_decision_accepts_type_with_coords_floats_aliases_and_ndjson():
    """回归：Fast 模型输出 type 带 (x, y) 坐标、浮点坐标、Return 别名、Markdown/NDJSON 时不再抛 DiveError。"""
    from modules.desktop_pet.skydive_runtime.planner import parse_v2_decision

    d1 = parse_v2_decision(
        json.dumps({"action": "type", "text": "你好", "x": 800.4, "y": 487.2, "reason": "在输入框输入你好"}),
        (1280, 832),
    )
    assert d1["action"] == "type" and d1["text"] == "你好"
    assert d1["x"] == 800 and d1["y"] == 487

    d2 = parse_v2_decision(
        '```json\n{"action": "press", "key": "Return", "reason": "发送"}\n{"action": "done", "reason": "完成"}\n```',
        (1280, 832),
    )
    assert d2["action"] == "press" and d2["key"] == "enter"

    d3 = parse_v2_decision(
        json.dumps({"action": "click", "x": 9999, "y": -5, "target_label": "发送按钮", "extra_meta": 1}),
        (1280, 832),
    )
    assert d3["action"] == "click" and d3["x"] == 1279 and d3["y"] == 0 and d3["target_label"] == "发送按钮"


def test_macos_ax_disambiguates_multi_python_pid_enables_web_tree_and_focuses_textarea(monkeypatch):
    """回归：多 python3 窗口按标题+坐标消歧、开启 Chromium/QtWebEngine 无障碍树、下钻 AXWebArea 并聚焦 AXTextArea。"""
    import types
    from modules.desktop_pet.skydive_runtime.executors import accessibility as ax_mod

    fake_quartz = types.SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGWindowListExcludeDesktopElements=16,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda opts, wid: [
            {"kCGWindowOwnerName": "python3", "kCGWindowName": "pet_dock", "kCGWindowOwnerPID": 111, "kCGWindowAlpha": 1.0, "kCGWindowLayer": 0, "kCGWindowBounds": {"X": 400, "Y": 700, "Width": 400, "Height": 150}},
            {"kCGWindowOwnerName": "python3", "kCGWindowName": "cortex", "kCGWindowOwnerPID": 222, "kCGWindowAlpha": 1.0, "kCGWindowLayer": 0, "kCGWindowBounds": {"X": 50, "Y": 40, "Width": 1300, "Height": 700}},
        ],
    )
    monkeypatch.setitem(sys.modules, "Quartz", fake_quartz)
    pid = ax_mod._resolve_macos_target_pid("python3", target_title="cortex", point=(919, 560))
    assert pid == 222

    # 模拟 QtWebEngine：AXUIElementCopyElementAtPosition 先命中外层 AXWebArea，子元素为 AXTextArea
    web_area = {"id": "web_area", "role": "AXWebArea", "pos": types.SimpleNamespace(x=100, y=100), "size": types.SimpleNamespace(width=1100, height=600)}
    text_area = {"id": "text_area", "role": "AXTextArea", "pos": types.SimpleNamespace(x=700, y=520), "size": types.SimpleNamespace(width=450, height=70), "parent": web_area}
    web_area["children"] = [text_area]

    set_attrs = []
    performed = []

    def _copy_attr(el, attr, _unused):
        if isinstance(el, dict):
            if attr == "AXRole":
                return (0, el.get("role"))
            if attr == "AXChildren":
                return (0, el.get("children", []))
            if attr == "AXPosition":
                return (0, el.get("pos"))
            if attr == "AXSize":
                return (0, el.get("size"))
            if attr == "AXParent":
                return (0, el.get("parent"))
        return (-25212, None)

    def _set_attr(el, attr, val):
        set_attrs.append((el.get("id") if isinstance(el, dict) else el, attr, val))
        if attr == "AXFocused":
            return 0
        if attr in ("AXEnhancedUserInterface", "AXManualAccessibility"):
            return 0
        return -25200

    def _perform(el, act):
        performed.append((el.get("id") if isinstance(el, dict) else el, act))
        return -25200  # 模拟 textarea 不支持 AXPress，仅靠 AXFocused=True 聚焦

    fake_ax = types.SimpleNamespace(
        AXIsProcessTrusted=lambda: True,
        AXUIElementCreateApplication=lambda p: {"id": f"app:{p}", "pid": p},
        AXUIElementCreateSystemWide=lambda: {"id": "system"},
        AXUIElementCopyElementAtPosition=lambda root, x, y, _u: (0, web_area),
        AXUIElementGetPid=lambda el, _u: (0, 222),
        AXUIElementCopyAttributeValue=_copy_attr,
        AXUIElementCopyActionNames=lambda el, _u: (0, []),
        AXUIElementSetAttributeValue=_set_attr,
        AXUIElementPerformAction=_perform,
    )
    monkeypatch.setitem(sys.modules, "ApplicationServices", fake_ax)

    ex = ax_mod.AccessibilityExecutor(platform_override="darwin")
    ok, msg = ex._run_macos_ax("click", {"x": 919, "y": 560, "_target_app": "python3", "_target_title": "cortex"})
    assert ok is True, msg
    assert ("app:222", "AXEnhancedUserInterface", True) in set_attrs
    assert ("app:222", "AXManualAccessibility", True) in set_attrs
    assert ("text_area", "AXFocused", True) in set_attrs


@pytest.mark.asyncio
async def test_dual_llm_does_not_mutate_no_proxy_and_isolates_loopback_client(monkeypatch):
    """回归：DualModeVisionLLM 绝不污染全局 NO_PROXY（否则 macOS 上会屏蔽系统代理导致 OpenRouter ConnectError），仅对回环地址直连。"""
    import os
    from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM, _is_loopback_url

    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    assert _is_loopback_url("http://127.0.0.1:8000/v1") is True
    assert _is_loopback_url("http://localhost:1234/v1") is True
    assert _is_loopback_url("http://[::1]:8000/v1") is True
    assert _is_loopback_url("https://openrouter.ai/api/v1") is False

    llm = DualModeVisionLLM(session_id="proxy_isolation_test")
    assert "NO_PROXY" not in os.environ
    assert "no_proxy" not in os.environ

    c_remote = llm._get_client("https://openrouter.ai/api/v1")
    c_local = llm._get_client("http://127.0.0.1:8000/v1")
    assert c_remote is not c_local
    assert c_remote._trust_env is True
    assert c_local._trust_env is False

    await llm.aclose()
    assert llm._client is None
    assert llm._client_direct is None


@pytest.mark.asyncio
async def test_streaming_approval_refreshes_proposal_frame_after_prior_actions():
    """E2E 回归：流式连发 click -> type -> press(enter) 时，前两步改了画面，第 3 步等待审批必须用执行后的新画面作基准帧，批准时不可误判 FRAME_CHANGED。"""
    import httpx
    from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM
    from modules.desktop_pet.skydive_runtime.executors import AccessibilityExecutor
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    ui = {"step": 0, "sent": False}

    def _capture():
        # 前两步执行后画面颜色从 (30,30,30) 变为 (190,190,220)，模拟输入框聚焦并出现文字
        color = (30, 30, 30) if ui["step"] == 0 else (190, 190, 220)
        return (Image.new("RGB", (1280, 720), color), ("python3", "cortex", ""))

    def _ax_backend(action, params):
        if action in ("click", "type"):
            ui["step"] += 1
        elif action == "press" and params.get("key") == "enter":
            ui["sent"] = True
        return True, "ok"

    ndjson = "\n".join(
        [
            json.dumps({"action": "click", "x": 640, "y": 480, "reason": "点输入框"}),
            json.dumps({"action": "type", "text": "你好", "reason": "输入你好"}),
            json.dumps({"action": "press", "key": "enter", "reason": "按回车发送消息"}),
        ]
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        sse = f"data: {json.dumps({'choices': [{'delta': {'content': ndjson}}]})}\n\ndata: [DONE]\n\n"
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    dual = DualModeVisionLLM(
        base_url="http://127.0.0.1:19998/v1",
        api_key="test-key",
        fast_model="test-vlm",
        slow_model="test-vlm",
        dialect="openai",
        http_client=client,
    )
    sess = SkydiveSession(goal="输入你好并发送", mode=ControlMode.BACKGROUND)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=_capture),
        accessibility_executor=AccessibilityExecutor(platform_override="darwin", macos_backend=_ax_backend),
        dual_llm=dual,
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
        mac_ax_only=True,
    )
    orch.voice._enable_real_tts = False
    try:
        res = await orch.run_step(auto_execute=True)
        assert res["status"] == "waiting_approval"
        assert res["action"] == "press"
        assert ui["step"] == 2
        assert ui["sent"] is False
        approved = await orch.approve_pending(res["approval"], continue_loop=False)
        assert approved["status"] == "executed", approved
        assert ui["sent"] is True
    finally:
        orch.stop("test_done")
        await client.aclose()


def test_macos_ax_chinese_type_uses_verified_paste_and_never_lies_on_noop(monkeypatch):
    """回归：QtWebEngine/Chromium 中 AXValue 写入可能返回 0 但值不变；中文输入必须优先 Cmd+V 粘贴并回读校验，且全失败时返回 False。"""
    import types
    from modules.desktop_pet.skydive_runtime.executors import accessibility as ax_mod

    web_area = {"id": "web_area", "role": "AXWebArea", "parent": None}
    text_area = {"id": "ta", "role": "AXTextArea", "parent": web_area, "value": ""}
    calls = []

    def _copy_attr(el, attr, _u):
        if isinstance(el, dict):
            if attr == "AXRole":
                return (0, el.get("role"))
            if attr == "AXParent":
                return (0, el.get("parent"))
            if attr == "AXValue":
                return (0, el.get("value"))
            if attr == "AXFocusedUIElement":
                return (0, text_area)
        return (-25212, None)

    def _set_attr(el, attr, val):
        calls.append(("set_attr", attr, val))
        # 模拟 QtWebEngine 忽略 AXValue 写入却错误返回 kAXErrorSuccess(0)
        return 0

    fake_ax = types.SimpleNamespace(
        AXIsProcessTrusted=lambda: True,
        AXUIElementCreateApplication=lambda p: {"id": f"app:{p}"},
        AXUIElementCreateSystemWide=lambda: {"id": "system"},
        AXUIElementCopyElementAtPosition=lambda *a: (0, text_area),
        AXUIElementGetPid=lambda el, _u: (0, 222),
        AXUIElementCopyAttributeValue=_copy_attr,
        AXUIElementSetAttributeValue=_set_attr,
        AXUIElementPerformAction=lambda *a: 0,
    )
    monkeypatch.setitem(sys.modules, "ApplicationServices", fake_ax)
    monkeypatch.setattr(ax_mod, "_resolve_macos_target_pid", lambda *a, **kw: 222)
    monkeypatch.setattr(ax_mod, "_activate_macos_target_window", lambda *a, **kw: None)
    monkeypatch.setattr(ax_mod.time, "sleep", lambda _s: None)

    # 场景 1：Cmd+V 粘贴生效（回读 AXValue 变为 "你好"） -> 优先走 Cmd+V 并验证成功
    def _fake_paste_ok(txt):
        calls.append(("paste", txt))
        text_area["value"] = txt
        return True, "paste_cmd_v"

    monkeypatch.setattr(ax_mod, "_paste_text_via_clipboard_cmd_v", _fake_paste_ok)
    monkeypatch.setattr(ax_mod, "_type_unicode_via_cgevent", lambda txt: (calls.append(("unicode", txt)) or True, "cgevent_unicode"))

    ex = ax_mod.AccessibilityExecutor(platform_override="darwin")
    ok1, msg1 = ex._run_macos_ax("type", {"text": "你好", "_target_app": "python3", "_target_title": "cortex"})
    assert ok1 is True and "Cmd+V" in msg1 and "回读校验" in msg1
    assert not any(c[0] == "set_attr" and c[1] in ("AXValue", "AXSelectedText") for c in calls)
    assert ("paste", "你好") in calls

    # 场景 2：Cmd+V / Unicode / AXValue 全都未真正改变 AXValue -> 必须诚实返回 False（绝不假报 OK）
    text_area["value"] = ""
    calls.clear()
    monkeypatch.setattr(ax_mod, "_paste_text_via_clipboard_cmd_v", lambda txt: (True, "paste_cmd_v"))
    monkeypatch.setattr(ax_mod, "_type_unicode_via_cgevent", lambda txt: (True, "cgevent_unicode"))
    ok2, msg2 = ex._run_macos_ax("type", {"text": "你好", "_target_app": "python3", "_target_title": "cortex"})
    assert ok2 is False and "未生效" in msg2


def test_dual_llm_openrouter_uses_reasoning_enabled_false():
    """回归：OpenRouter 忽略 chat_template_kwargs，Fast 必须发送 reasoning.enabled=false，Slow 发送 reasoning.effort。"""
    from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM

    or_llm = DualModeVisionLLM(
        base_url="https://openrouter.ai/api/v1",
        api_key="test",
        fast_model="deepseek/deepseek-v4.1-flash-1214",
        slow_model="deepseek/deepseek-v4.1-flash-1214",
        dialect="openai",
    )
    fast_p = or_llm.build_fast_action_payload([{"role": "user", "content": "hi"}])
    slow_p = or_llm.build_slow_reflect_payload([{"role": "user", "content": "hi"}])
    assert fast_p.get("reasoning") == {"enabled": False}
    assert "chat_template_kwargs" not in fast_p
    assert slow_p.get("reasoning") == {"effort": "low"}
    assert "chat_template_kwargs" not in slow_p

    local_llm = DualModeVisionLLM(
        base_url="http://127.0.0.1:8000/v1",
        api_key="test",
        fast_model="qwen-vl",
        slow_model="qwen-vl",
        dialect="openai",
    )
    l_fast = local_llm.build_fast_action_payload([{"role": "user", "content": "hi"}])
    assert l_fast["chat_template_kwargs"]["enable_thinking"] is False
    assert "reasoning" not in l_fast


def test_macos_ax_cross_app_clicks_menubar_and_dock_without_trapping_in_python3(monkeypatch):
    """回归：全局无限制模式下点击菜单栏(y=14)或 Dock 图标时，不锁死在前景 python3，自动走 SystemWide 并使用命中控件真实 PID。"""
    import types
    from modules.desktop_pet.skydive_runtime.executors import accessibility as ax_mod

    menu_el = {"id": "menu_win", "pid": 415}
    dock_el = {"id": "dock_wechat", "pid": 500}
    pressed = []

    def _copy_at_pos(root, x, y, _u):
        if root.get("id") == "system":
            if y <= 36:
                return (0, menu_el)
            return (0, dock_el)
        # 模拟 python3 窗口不覆盖菜单栏与 Dock
        return (-25212, None)

    fake_ax = types.SimpleNamespace(
        AXIsProcessTrusted=lambda: True,
        AXUIElementCreateApplication=lambda p: {"id": f"app:{p}", "pid": p},
        AXUIElementCreateSystemWide=lambda: {"id": "system"},
        AXUIElementCopyElementAtPosition=_copy_at_pos,
        AXUIElementGetPid=lambda el, _u: (0, el.get("pid", 0)),
        AXUIElementCopyAttributeValue=lambda el, attr, _u: (-25212, None),
        AXUIElementCopyActionNames=lambda el, _u: (0, ["AXPress"]),
        AXUIElementSetAttributeValue=lambda *a: 0,
        AXUIElementPerformAction=lambda el, act: (pressed.append((el["id"], act)) or 0),
    )
    monkeypatch.setitem(sys.modules, "ApplicationServices", fake_ax)
    monkeypatch.setattr(ax_mod, "_resolve_macos_target_pid", lambda *a, **kw: 222)
    monkeypatch.setattr(ax_mod, "_activate_macos_target_window", lambda *a, **kw: None)

    ex = ax_mod.AccessibilityExecutor(platform_override="darwin")
    # 1) 点击菜单栏
    ok_m, msg_m = ex._run_macos_ax("click", {"x": 225, "y": 14, "_target_app": "python3", "_allow_cross_app": True})
    assert ok_m is True and "system_cross_app" in msg_m and "pid=415" in msg_m
    # 2) 点击 Dock 微信图标
    ok_d, msg_d = ex._run_macos_ax("click", {"x": 825, "y": 800, "_target_app": "python3", "_allow_cross_app": True})
    assert ok_d is True and "system_cross_app" in msg_d and "pid=500" in msg_d
    assert pressed == [("menu_win", "AXPress"), ("dock_wechat", "AXPress")]

    # 3) 受限模式（_allow_cross_app=False）绝不允许越权点到 Dock
    ok_s, _ = ex._run_macos_ax("click", {"x": 825, "y": 800, "_target_app": "python3", "_allow_cross_app": False})
    assert ok_s is False


def test_macos_pid_level_click_double_drag_scroll_never_touch_physical_mouse(monkeypatch):
    """回归：纯 AX 无法双击/拖拽/滚网页/点自绘控件时，统一走 CGEventPostToPid（绝不调 CGEventPost kCGHIDEventTap），并严格校验坐标与 Helper 降权。"""
    import types
    from modules.desktop_pet.skydive_runtime.executors import accessibility as ax_mod

    posted_to_pid = []
    hid_posts = []

    class _FakeNSPoint:
        def __init__(self, x, y):
            self.x, self.y = x, y

    class _FakeNSEvent:
        def __init__(self, etype, loc, wn, click_state, pressure):
            self.etype, self.loc, self.wn, self.click_state, self.pressure = etype, loc, wn, click_state, pressure

        def CGEvent(self):
            return {"ev": self.etype, "loc": (self.loc.x, self.loc.y), "wn": self.wn, "cs": self.click_state}

    fake_appkit = types.SimpleNamespace(
        NSPoint=_FakeNSPoint,
        NSEventTypeLeftMouseDown=1,
        NSEventTypeLeftMouseUp=2,
        NSEventTypeLeftMouseDragged=6,
        NSProcessInfo=types.SimpleNamespace(processInfo=lambda: types.SimpleNamespace(systemUptime=lambda: 123.4)),
        NSEvent=types.SimpleNamespace(
            mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_=lambda et, loc, mf, ts, wn, ctx, en, cs, pr: _FakeNSEvent(et, loc, wn, cs, pr)
        ),
    )
    fake_quartz = types.SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGWindowListExcludeDesktopElements=16,
        kCGNullWindowID=0,
        kCGScrollEventUnitPixel=0,
        kCGScrollWheelEventIsContinuous=88,
        kCGHIDEventTap=0,
        CGWindowListCopyWindowInfo=lambda *a: [
            # 模拟透明覆盖层（应跳过）
            {"kCGWindowOwnerPID": 999, "kCGWindowNumber": 1, "kCGWindowAlpha": 1.0, "kCGWindowLayer": 100, "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1470, "Height": 956}},
            # 模拟 macOS 程序坞(Dock) 全屏 layer=20 alpha=1.0 占位窗口（必须跳过！）
            {"kCGWindowOwnerPID": 767, "kCGWindowOwnerName": "程序坞", "kCGWindowName": "Dock", "kCGWindowNumber": 40, "kCGWindowAlpha": 1.0, "kCGWindowLayer": 20, "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1470, "Height": 956}},
            # 真实 cortex 主窗口
            {"kCGWindowOwnerPID": 222, "kCGWindowOwnerName": "python3", "kCGWindowName": "cortex", "kCGWindowNumber": 77, "kCGWindowAlpha": 1.0, "kCGWindowLayer": 0, "kCGWindowBounds": {"X": 100, "Y": 50, "Width": 1200, "Height": 700}},
        ],
        CGEventCreateScrollWheelEvent2=lambda src, unit, count, dy, dx, dz: {"ev": "scroll", "dy": dy},
        CGEventSetIntegerValueField=lambda ev, field, val: ev.__setitem__(field, val),
        CGEventSetLocation=lambda ev, pt: ev.__setitem__("loc", pt),
        CGEventPostToPid=lambda pid, ev: posted_to_pid.append((pid, ev)),
        CGEventPost=lambda tap, ev: hid_posts.append((tap, ev)),
    )
    fake_ax = types.SimpleNamespace(
        AXIsProcessTrusted=lambda: True,
        AXUIElementCreateApplication=lambda p: {"id": f"app:{p}", "pid": p},
        AXUIElementCreateSystemWide=lambda: {"id": "system"},
        AXUIElementCopyElementAtPosition=lambda *a: (-25212, None),  # 模拟自绘控件/网页对 AX 不可见
        AXUIElementGetPid=lambda el, _u: (0, 222),
        AXUIElementCopyAttributeValue=lambda *a: (-25212, None),
        AXUIElementCopyActionNames=lambda *a: (0, []),
        AXUIElementSetAttributeValue=lambda *a: 0,
        AXUIElementPerformAction=lambda *a: -25200,
    )
    monkeypatch.setitem(sys.modules, "AppKit", fake_appkit)
    monkeypatch.setitem(sys.modules, "Quartz", fake_quartz)
    monkeypatch.setitem(sys.modules, "ApplicationServices", fake_ax)
    monkeypatch.setattr(ax_mod, "_resolve_macos_target_pid", lambda *a, **kw: 222)
    monkeypatch.setattr(ax_mod.time, "sleep", lambda _s: None)

    ex = ax_mod.AccessibilityExecutor(platform_override="darwin")

    # 1) 双击：真实 clickState=1 -> 2，窗口局部坐标 (800-100, 700-(300-50)) = (700, 450)
    ok_dbl, msg_dbl = ex._run_macos_ax("double", {"x": 800, "y": 300, "_target_app": "python3", "_allow_cross_app": True})
    assert ok_dbl is True and "双击" in msg_dbl
    assert [e["cs"] for p, e in posted_to_pid if p == 222] == [1, 1, 2, 2]
    assert posted_to_pid[0][1]["loc"] == (700.0, 450.0) and posted_to_pid[0][1]["wn"] == 77

    # 2) 滚轮（无 AXScrollArea）：3 帧平滑像素滚轮事件，合计 dy = 6 * 45 = 270
    posted_to_pid.clear()
    ok_sc, msg_sc = ex._run_macos_ax("scroll", {"x": 800, "y": 300, "clicks": 6, "_target_app": "python3", "_allow_cross_app": True})
    assert ok_sc is True and "滚轮滑动成功" in msg_sc
    assert len(posted_to_pid) == 3
    assert sum(e["dy"] for _p, e in posted_to_pid) == 270
    assert all(e["loc"] == (800.0, 300.0) for _p, e in posted_to_pid)

    # 3) 拖拽：down -> 6 drag -> up
    posted_to_pid.clear()
    ok_dr, msg_dr = ex._run_macos_ax("drag", {"x": 200, "y": 200, "end_x": 500, "end_y": 400, "_target_app": "python3", "_allow_cross_app": True})
    assert ok_dr is True and "拖拽成功" in msg_dr
    assert [e["ev"] for _p, e in posted_to_pid] == [1, 6, 6, 6, 6, 6, 6, 2]

    # 4) 全局无物理鼠标调用
    assert hid_posts == []

    # 5) Helper 降权：即使自动填充/Helper 排在前面，也要选中主应用“微信”
    class _FakeApp:
        def __init__(self, n, b):
            self._n, self._b = n, b
        def localizedName(self): return self._n
        def bundleIdentifier(self): return self._b
        def activate(self): return True
        def activateWithOptions_(self, _o): return True

    ws_mod = types.SimpleNamespace(
        NSWorkspace=types.SimpleNamespace(
            sharedWorkspace=lambda: types.SimpleNamespace(
                runningApplications=lambda: [
                    _FakeApp("自动填充 (微信)", "com.apple.SafariPlatformSupport.Helper"),
                    _FakeApp("WeChatAppEx Helper (Renderer)", "com.tencent.flue.helper.renderer"),
                    _FakeApp("微信", "com.tencent.xinWeChat"),
                ]
            )
        ),
        NSApplicationActivateAllWindows=1,
        NSApplicationActivateIgnoringOtherApps=2,
    )
    monkeypatch.setitem(sys.modules, "AppKit", ws_mod)
    import subprocess
    ran_cmds = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: (ran_cmds.append(cmd) or types.SimpleNamespace(returncode=0, stderr="")))
    ok_f, _ = ax_mod._focus_macos_app_via_ax("WeChat")
    assert ok_f is True and ran_cmds == [["open", "-a", "微信"]]
