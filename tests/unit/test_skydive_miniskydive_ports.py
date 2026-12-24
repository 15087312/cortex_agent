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
async def test_post_action_reflector_rejects_premature_done_and_drives_corrective_physical_step():
    from modules.desktop_pet.skydive_runtime.executors import PhysicalExecutor
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.kv_memory import PostActionReflector
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.planner import HybridPlanner
    from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    seen_goals = []
    phys_clicks = []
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

    sess = SkydiveSession(goal="点击确认按钮并完成保存", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(
            buf,
            capture_fn=lambda: (Image.new("RGB", (1280, 720), (45, 45, 45)), ("PyCharm", "Dialog", "com.jetbrains.pycharm")),
        ),
        planner=HybridPlanner(fast_plan_fn=fake_plan),
        physical_executor=PhysicalExecutor(
            execute_fn=lambda f, dec, cancelled: phys_clicks.append((dec.action, dec.model_dump())),
        ),
        reflector=PostActionReflector(fake_reflect),
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
    )
    orch.voice._enable_real_tts = False

    results = await orch.run_goal_loop(auto_execute=True, max_loop_steps=5)
    assert [r["status"] for r in results] == ["done", "executed", "done"]
    assert results[0]["reflection"]["task_completed"] is False
    assert results[2]["reflection"]["task_completed"] is True
    assert any("反思纠偏计划" in g for g in seen_goals)
    assert len(phys_clicks) == 1 and phys_clicks[0][0] == "click"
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
    from modules.desktop_pet.skydive_runtime.executors import PhysicalExecutor
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore
    from modules.desktop_pet.skydive_runtime.kv_memory import KVScreenFrame, PostActionReflector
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

    phys_calls = []
    sess = SkydiveSession(goal="点运行按钮", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    # 显式传入 Slow 反思器（默认关闭以加快实时响应），验证 Fast/Slow 协作与跨重启持久化记忆链路
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(
            buf,
            capture_fn=lambda: (Image.new("RGB", (1280, 720), (35, 35, 35)), ("PyCharm", "Main", "com.jetbrains.pycharm")),
        ),
        physical_executor=PhysicalExecutor(
            execute_fn=lambda f, dec, cancelled: phys_calls.append((dec.action, dec.model_dump())),
        ),
        dual_llm=dual_llm,
        history_store=store,
        reflector=PostActionReflector(dual_llm=dual_llm),
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
    )
    orch.voice._enable_real_tts = False
    assert orch.reflector is not None

    try:
        results = await orch.run_goal_loop(auto_execute=True, max_loop_steps=5)
        assert [r["status"] for r in results] == ["escalated", "executed", "done"]
        assert len(phys_calls) == 1 and phys_calls[0][0] == "click"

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
        from modules.desktop_pet import skydive_api as _sapi
        app = FastAPI()
        app.include_router(skydive_router, prefix="/stream/pet")
        app.state.skydive_v2 = orch
        client = TestClient(app)
        _orig_check = _sapi._check_v2_access
        _sapi._check_v2_access = lambda **_kw: None
        try:
            r_mem = client.get("/stream/pet/skydive/v2/memory/recall", params={"q": "last 10m PyCharm"})
        finally:
            _sapi._check_v2_access = _orig_check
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
async def test_regression_orchestrator_resume_restarts_takeover_monitor():
    """回归：已移除无障碍纯模式，DRIVE 模式下 resume_session 必须重新启动物理键鼠接管监听。"""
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
        post_action_wait_s=0.0,
    )
    orch.pause_session("test")
    assert mon._running is False
    orch.resume_session()
    assert mon._running is True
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
    from modules.desktop_pet.skydive_runtime.executors import PhysicalExecutor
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

    def _phys_backend(frame_obj, decision, cancelled):
        timeline.append(f"exec:{decision.action}")
        if decision.action == "click":
            first_action_done.set()

    frames = [
        (Image.new("RGB", (1280, 720), (30, 30, 30)), ("Safari", "Search", "com.apple.Safari")),
        (Image.new("RGB", (1280, 720), (35, 35, 35)), ("Safari", "Search", "com.apple.Safari")),
    ]
    idx = {"i": 0}

    def _cap():
        cur = frames[min(idx["i"], len(frames) - 1)]
        idx["i"] += 1
        return cur

    sess = SkydiveSession(goal="搜索 hello 并回车", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    store = SkydiveHistoryStore(runs_dir=tmp_path / "stream_mem", session_id="stream_e2e", include_legacy_sessions=False)
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=_cap),
        physical_executor=PhysicalExecutor(execute_fn=_phys_backend),
        dual_llm=_ChunkedDualLLM(base_url="http://127.0.0.1:19999/v1", api_key="k", fast_model="m"),
        history_store=store,
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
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
    from modules.desktop_pet.skydive_runtime.executors import PhysicalExecutor
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.planner import HybridPlanner
    from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    seq_imgs = [
        (Image.new("RGB", (640, 360), (20, 20, 20)), ("App", "Doc", "com.test.app")),
        (Image.new("RGB", (640, 360), (140, 40, 40)), ("App", "Doc", "com.test.app")),
        (Image.new("RGB", (640, 360), (140, 40, 40)), ("App", "Doc", "com.test.app")),
        (Image.new("RGB", (640, 360), (40, 180, 40)), ("App", "Doc", "com.test.app")),
    ]
    pos = {"i": 0}

    def _cap():
        item = seq_imgs[min(pos["i"], len(seq_imgs) - 1)]
        pos["i"] += 1
        return item

    async def _slow_plan(jpeg, size, goal, history):
        await asyncio.sleep(0.06)
        return {"action": "click", "x": 100, "y": 100, "reason": "点一下"}

    sess = SkydiveSession(goal="测试思考期采帧", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    store = SkydiveHistoryStore(runs_dir=tmp_path / "think_mem", session_id="think_e2e", include_legacy_sessions=False)
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=_cap),
        planner=HybridPlanner(fast_plan_fn=_slow_plan),
        physical_executor=PhysicalExecutor(execute_fn=lambda f, d, c: None),
        history_store=store,
        thinking_frame_interval_s=0.02,
        max_thinking_frames=2,
        post_action_wait_s=0.05,
        post_action_fresh_timeout_s=0.40,
        post_action_poll_interval_s=0.02,
        cursor_click_anim_s=0.0,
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
    from modules.desktop_pet.skydive_runtime.executors import PhysicalExecutor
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

    sess = SkydiveSession(goal="完成提交", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(
            buf,
            capture_fn=lambda: (Image.new("RGB", (1280, 720), (40, 40, 40)), ("App", "Win", "com.test.app")),
        ),
        planner=HybridPlanner(fast_plan_fn=_plan),
        physical_executor=PhysicalExecutor(execute_fn=lambda f, d, c: None),
        reflector=PostActionReflector(_reflect),
        enable_cycle_detection=True,
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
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
    from modules.desktop_pet.skydive_runtime.executors import PhysicalExecutor
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    ui = {"step": 0, "sent": False}

    def _capture():
        # click 产生轻微聚焦变化 (diff=4 < 12)，type 输入文字后画面显著变化 (190,190,220)
        if ui["step"] == 0:
            color = (30, 30, 30)
        elif ui["step"] == 1:
            color = (34, 34, 34)
        else:
            color = (190, 190, 220)
        return (Image.new("RGB", (1280, 720), color), ("python3", "cortex", ""))

    def _phys_backend(frame_obj, decision, cancelled):
        if decision.action in ("click", "type"):
            ui["step"] += 1
        elif decision.action == "press" and decision.key == "enter":
            ui["sent"] = True

    ndjson = "\n".join(
        [
            json.dumps({"action": "click", "x": 640, "y": 480, "reason": "点输入框"}),
            json.dumps({"action": "type", "text": "100", "reason": "输入金额"}),
            json.dumps({"action": "press", "key": "enter", "reason": "按回车确认付款"}),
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
    sess = SkydiveSession(goal="输入你好并发送", mode=ControlMode.DRIVE)
    buf = SessionFrameBuffer()
    orch = SkydiveOrchestrator(
        sess,
        frame_buffer=buf,
        vision_stream=DualPathVisionStream(buf, capture_fn=_capture),
        physical_executor=PhysicalExecutor(execute_fn=_phys_backend),
        dual_llm=dual,
        auto_approve_risk=False,
        post_action_wait_s=0.0,
        cursor_click_anim_s=0.0,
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
