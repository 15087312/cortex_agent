"""桌宠语音链路测试：<say> 发声标记、冷却唤醒、麦克风 VAD、TTS 选择"""
import asyncio
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.desktop_pet.pet_engine import PetEngine
from modules.desktop_pet.react_loop import CustomLoop
from modules.desktop_pet.speech import clean_for_tts, has_say, split_speech


@pytest.fixture(autouse=True)
def _cleanup_singleton():
    old = PetEngine._instance
    PetEngine._instance = None
    yield
    PetEngine._instance = old


@pytest.fixture(autouse=True)
def _pet_db(tmp_path, monkeypatch):
    """隔离桌宠独立存储（配置/历史）"""
    import modules.desktop_pet.store as store_mod
    store = store_mod.PetStore(str(tmp_path / "pet_voice_test.db"))
    monkeypatch.setattr(store_mod.PetStore, "_instance", store)
    yield store
    store_mod.PetStore._instance = None


# ── <say> 解析 ──

def test_split_speech_only_tagged_part_is_spoken():
    visible, spoken = split_speech("（有点困）<say>我要睡啦，晚安</say>")
    assert spoken == "我要睡啦，晚安"
    assert "say" not in visible
    assert visible == "（有点困）我要睡啦，晚安"


def test_split_speech_multiple_segments_and_no_tags():
    visible, spoken = split_speech("<say>第一句</say> 中间想想 <say>第二句</say>")
    assert spoken == "第一句 第二句"
    assert visible == "第一句 中间想想 第二句"

    visible2, spoken2 = split_speech("纯内心独白")
    assert spoken2 == ""
    assert visible2 == "纯内心独白"
    assert has_say("纯内心独白") is False


def test_clean_for_tts_strips_markup_and_code():
    out = clean_for_tts("**你好** `code` https://x.test/abc\n\n第二行")
    assert "*" not in out and "http" not in out and "`" not in out
    assert "你好 code" in out and "第二行" in out


# ── 退避：用户连续无回复次数（不再按空拍） ──

class _EmptyThenTextClient:
    """按预设序列返回内容；用完后返回空串"""

    def __init__(self, outputs):
        self.outputs = list(outputs)

    async def chat_stream(self, messages=None, max_tokens=None, on_token=None, **kw):
        content = self.outputs.pop(0) if self.outputs else ""
        if on_token and content:
            for ch in content:
                on_token(ch)
        return SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=None))


def _custom_engine(monkeypatch, outputs):
    import modules.desktop_pet.store as store_mod
    store_mod.PetStore.get_instance().update_config({
        "loop_type": "custom", "min_think_interval": 0, "max_loop_rounds": 1,
    })
    e = PetEngine()
    e._client = _EmptyThenTextClient(outputs)
    e._client_cfg = ("", "", "", "", "")
    return e


@pytest.mark.asyncio
async def test_no_reply_streak_counts_user_turns_only(monkeypatch, _pet_db):
    # 单拍空输出即结束本轮（不再在 cycle 内空刷 10 次 API），每轮消耗 1 个输出
    e = _custom_engine(monkeypatch, ["", "", "回答"])
    monkeypatch.setattr("modules.desktop_pet.react_loop.asyncio.sleep", AsyncMock())
    loop = CustomLoop()

    assert await loop.run(e, "第一问") == ""
    assert loop._no_reply_streak == 1          # 用户说话没被回应 → +1

    assert await loop.run(e, "") == ""          # 自己没有产出：不计入
    assert loop._no_reply_streak == 1

    assert await loop.run(e, "第二问") == "回答"
    assert loop._no_reply_streak == 0          # 回复了 → 复位


def test_backoff_multiplier_uses_no_reply_streak():
    assert CustomLoop._idle_backoff_mult(0) == 1
    assert CustomLoop._idle_backoff_mult(1) == 2
    assert CustomLoop._idle_backoff_mult(2) == 4


# ── 冷却唤醒：转写累积合并 ──

@pytest.mark.asyncio
async def test_voice_utterances_merge_and_wake_once(monkeypatch, _pet_db):
    import modules.desktop_pet.store as store_mod
    store_mod.PetStore.get_instance().update_config({"min_think_interval": 0.05})

    e = PetEngine()
    e._running = True
    e._loop_async = asyncio.get_running_loop()

    chats, after = [], []

    async def fake_chat(text):
        chats.append(text)
        return "好呀"

    async def fake_after(reply, user_turn=True):
        after.append((reply, user_turn))

    monkeypatch.setattr(e, "chat", fake_chat)
    monkeypatch.setattr(e, "_after_reply", fake_after)

    e.submit_utterance("第一句")
    e.submit_utterance("第二句")
    await asyncio.sleep(0.03)
    assert chats == []                       # 冷却未到：不调模型
    await asyncio.sleep(0.15)
    assert chats == ["第一句\n第二句"]        # 合并成一条用户消息唤醒一次
    assert after == [("好呀", True)]


@pytest.mark.asyncio
async def test_new_utterance_restarts_cooldown(monkeypatch, _pet_db):
    import modules.desktop_pet.store as store_mod
    store_mod.PetStore.get_instance().update_config({"min_think_interval": 0.12})

    e = PetEngine()
    e._running = True
    e._loop_async = asyncio.get_running_loop()
    chats = []

    async def fake_chat(text):
        chats.append(text)
        return ""

    monkeypatch.setattr(e, "chat", fake_chat)

    e.submit_utterance("第一句")
    await asyncio.sleep(0.08)      # 还没到 0.12
    e.submit_utterance("第二句")    # 重新计时
    await asyncio.sleep(0.06)
    assert chats == []             # 若没重新计时，这里已经唤醒了
    await asyncio.sleep(0.15)
    assert chats == ["第一句\n第二句"]


@pytest.mark.asyncio
async def test_voice_status_endpoint_does_not_create_engine(_pet_db):
    """高频轮询接口不能造出没有事件总线的引擎单例"""
    from modules.desktop_pet import api as pet_api

    resp = await pet_api.pet_voice_status()
    assert resp["data"]["running"] is False
    assert resp["data"]["tts_backend"]
    assert PetEngine._instance is None


@pytest.mark.asyncio
async def test_voice_status_reports_cooldown(monkeypatch, _pet_db):
    import modules.desktop_pet.store as store_mod
    store_mod.PetStore.get_instance().update_config({"min_think_interval": 7})
    e = PetEngine()
    st = e.voice_status()
    assert st["cooldown"] == 7
    assert st["running"] is False
    assert st["pending"] == 0


# ── 发声：只有 <say> 被朗读 ──

def _speech_engine(monkeypatch, *, voice_enabled=True):
    import modules.desktop_pet.store as store_mod
    store_mod.PetStore.get_instance().update_config({"voice_enabled": voice_enabled})
    e = PetEngine()
    e.last_reply = None
    spoken, played = [], []

    from modules.desktop_pet.voice import tts as pet_tts
    monkeypatch.setattr(
        pet_tts, "synthesize",
        lambda t: (spoken.append(t), "/tmp/tts.wav")[1],
    )
    e._player = SimpleNamespace(
        play_async=lambda p: played.append(p),
        stop=lambda: None,
        playing=False,
    )
    monkeypatch.setattr(PetEngine, "emit_reply", AsyncMock())
    return e, spoken, played


@pytest.mark.asyncio
async def test_after_reply_speaks_only_say_content(monkeypatch, _pet_db):
    e, spoken, played = _speech_engine(monkeypatch)
    await e._after_reply("（观察：他在打字）<say>歇一会儿吧</say>", user_turn=False)
    assert spoken == ["歇一会儿吧"]
    assert played == ["/tmp/tts.wav"]
    assert "say" not in e.last_reply["text"]
    assert "观察" in e.last_reply["text"]


@pytest.mark.asyncio
async def test_after_reply_user_turn_without_tags_is_spoken(monkeypatch, _pet_db):
    e, spoken, _ = _speech_engine(monkeypatch)
    await e._after_reply("好呀，我在。", user_turn=True)
    assert spoken == ["好呀，我在。"]


@pytest.mark.asyncio
async def test_after_reply_self_thought_without_tags_is_silent(monkeypatch, _pet_db):
    e, spoken, played = _speech_engine(monkeypatch)
    await e._after_reply("（他今天好像很累）", user_turn=False)
    assert spoken == []
    assert played == []


@pytest.mark.asyncio
async def test_after_reply_auto_speak_reads_every_text(monkeypatch, _pet_db):
    """auto_speak 开关打开后，自主思考的纯文本也会朗读（显式 say 仍优先）。"""
    _pet_db.update_config({"auto_speak": True})
    e, spoken, played = _speech_engine(monkeypatch)
    await e._after_reply("（他今天好像很累）", user_turn=False)
    assert spoken == ["（他今天好像很累）"]
    assert played == ["/tmp/tts.wav"]

    e2, spoken2, _ = _speech_engine(monkeypatch)
    await e2._after_reply("（观察）<say>歇一会儿吧</say>", user_turn=False)
    assert spoken2 == ["歇一会儿吧"]


@pytest.mark.asyncio
async def test_after_reply_muted_when_voice_enabled_false(monkeypatch, _pet_db):
    """总开关 voice_enabled=False 时，即使开了 auto_speak 且有 <say> 标签也必须完全静音。"""
    _pet_db.update_config({"voice_enabled": False, "auto_speak": True})
    e, spoken, played = _speech_engine(monkeypatch, voice_enabled=False)
    await e._after_reply("<say>你好呀</say>", user_turn=True)
    assert spoken == []
    assert played == []


def test_resolve_spoken_text_rules():
    from modules.desktop_pet.speech import resolve_spoken_text

    assert resolve_spoken_text("<say>hi</say>", voice_enabled=False, auto_speak=True, user_turn=True) == ""
    assert resolve_spoken_text("<think>推理</think><say>出口</say>独白", voice_enabled=True, auto_speak=True, user_turn=False) == "出口"
    assert resolve_spoken_text("<think>推理</think>普通回答", voice_enabled=True, auto_speak=False, user_turn=True) == "普通回答"
    assert resolve_spoken_text("内心独白", voice_enabled=True, auto_speak=False, user_turn=False) == ""
    assert resolve_spoken_text("内心独白", voice_enabled=True, auto_speak=True, user_turn=False) == "内心独白"


@pytest.mark.asyncio
async def test_speak_proactive_text_respects_switches(monkeypatch, _pet_db):
    e, spoken, played = _speech_engine(monkeypatch, voice_enabled=True)
    await e._speak_proactive_text("主动想说的话")
    assert spoken == ["主动想说的话"]
    assert played == ["/tmp/tts.wav"]


# ── 麦克风监听（假 pyaudio + 假 ASR） ──

def _frame(amplitude: int, samples: int = 480) -> bytes:
    import struct
    return struct.pack("<" + "h" * samples, *([amplitude] * samples))


class _FakeStream:
    def __init__(self, frames):
        self._frames = list(frames)

    def read(self, n, exception_on_overflow=False):
        if self._frames:
            return self._frames.pop(0)
        return _frame(0)

    def stop_stream(self):
        pass

    def close(self):
        pass


class _FakePyAudio:
    paInt16 = 8

    def __init__(self, frames):
        self._frames = frames

    def open(self, **kwargs):
        return _FakeStream(self._frames)

    def terminate(self):
        pass


def test_mic_listener_detects_utterance(monkeypatch):
    from modules.desktop_pet.voice import mic_listener as ml_mod

    # 静音 → 说话（响，够 ONSET_FRAMES + MIN_VOICED_FRAMES）→ 静音
    frames = [_frame(10)] * 5 + [_frame(3000)] * 12 + [_frame(10)] * 40
    monkeypatch.setitem(sys.modules, "pyaudio", SimpleNamespace(
        paInt16=8, PyAudio=lambda: _FakePyAudio(frames),
    ))

    got, starts = [], []

    monkeypatch.setattr(
        "infra.voiceprint_gate.evaluate_voiceprint",
        lambda *a, **kw: {
            "enabled": True, "allowed": True, "identified": True, "is_owner": True,
            "speaker": "主人", "role": "owner", "similarity": 0.91, "reason": "owner_matched",
        },
    )
    monkeypatch.setattr(
        "modules.desktop_pet.voice.asr.transcribe_pcm",
        lambda pcm, **kw: "你好呀" if pcm else None,
    )

    listener = ml_mod.BackendMicListener(
        on_utterance=lambda t: got.append(t),
        on_speech_start=lambda: starts.append(time.time()),
        energy_threshold=500,
        silence_duration=0.15,
        calibration_ms=0,   # 校准时序单独控制，测试里跳过启动采样
    )
    try:
        assert listener.start() is True
        deadline = time.time() + 3
        while not got and time.time() < deadline:
            time.sleep(0.02)
    finally:
        listener.stop()

    assert starts, "检测到人声时应触发打断回调"
    assert got and got[0] == "你好呀"


def test_mic_listener_ignores_steady_ambient_noise(monkeypatch):
    """回归（§109）：固定阈值 300 低于真实环境底噪（本机中位 ~375）→ 一直"正在听"

    自适应噪声底（校准 + 非语音帧跟踪）必须让恒定的环境噪声判为 idle。
    """
    from modules.desktop_pet.voice import mic_listener as ml_mod

    class _SteadyStream(_FakeStream):
        """持续 375 RMS 的环境噪声（假流不限速，不能靠预生成帧数凑时长）"""

        def read(self, n, exception_on_overflow=False):
            return _frame(375)

    class _SteadyPyAudio(_FakePyAudio):
        def open(self, **kwargs):
            return _SteadyStream([])

    monkeypatch.setitem(sys.modules, "pyaudio", SimpleNamespace(
        paInt16=8, PyAudio=lambda: _SteadyPyAudio([]),
    ))
    got = []
    listener = ml_mod.BackendMicListener(
        on_utterance=lambda t: got.append(t),
        energy_threshold=300,
        silence_duration=0.1,
        calibration_ms=0,
    )
    try:
        assert listener.start() is True
        time.sleep(0.4)
        st = listener.status()
    finally:
        listener.stop()

    assert got == []
    assert st["state"] == "idle"
    assert st["noise_floor"] > 300
    assert st["energy_threshold"] > 375


def test_mic_listener_stop_waits_for_capture_thread(monkeypatch):
    """回归（§109）：先关流/terminate 会让仍在 read() 的线程踩野指针（实测 Bus error）"""
    from modules.desktop_pet.voice import mic_listener as ml_mod

    class _RecordingPyAudio(_FakePyAudio):
        def __init__(self, frames):
            super().__init__(frames)
            self.alive_at_terminate = None

        def terminate(self):
            import threading
            self.alive_at_terminate = any(
                t.name == "pet-mic" and t.is_alive() for t in threading.enumerate()
            )

    frames = [_frame(10)] * 5000
    pa = _RecordingPyAudio(frames)
    monkeypatch.setitem(sys.modules, "pyaudio", SimpleNamespace(
        paInt16=8, PyAudio=lambda: pa,
    ))
    monkeypatch.setattr("modules.desktop_pet.voice.asr.transcribe_pcm", lambda pcm, **kw: None)

    listener = ml_mod.BackendMicListener(on_utterance=lambda t: None, calibration_ms=0)
    assert listener.start() is True
    time.sleep(0.1)
    listener.stop()

    assert pa.alive_at_terminate is False, "采集线程还在 read() 时就 terminate 了设备"
    assert listener.running is False


def test_pet_window_does_not_grab_microphone():
    """桌宠透明窗只展示后端监听状态：QWebEngine 里拿麦克风必然被拒（§109）"""
    from pathlib import Path

    html = (Path(__file__).resolve().parents[2] / "frontend" / "pet" / "index.html").read_text(
        encoding="utf-8"
    )
    assert "getUserMedia" not in html
    assert "/stream/pet/voice/ws" not in html
    assert "/stream/pet/voice/status" in html


def test_mic_listener_reports_error_without_pyaudio(monkeypatch):
    from modules.desktop_pet.voice import mic_listener as ml_mod

    monkeypatch.setitem(sys.modules, "pyaudio", None)  # import 会抛 ImportError
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    listener = ml_mod.BackendMicListener(on_utterance=lambda t: None)
    assert listener.start() is False
    assert "pyaudio" in listener.last_error


@pytest.mark.asyncio
async def test_voice_send_delay_is_capped_even_when_min_think_interval_is_30s(monkeypatch, _pet_db):
    """回归：自主思考 min_think_interval=30s 时，语音自动发送防抖不得傻等 30 秒。"""
    import modules.desktop_pet.store as store_mod

    store_mod.PetStore.get_instance().update_config({"min_think_interval": 30.0})
    e = PetEngine()
    e._running = True
    e._loop_async = asyncio.get_running_loop()
    assert e._cooldown_seconds() == 30.0
    assert e._voice_send_delay() <= 0.8

    monkeypatch.setattr(e, "_VOICE_SEND_MAX_DELAY_S", 0.05)
    sent = []

    async def fake_chat(text):
        sent.append(text)
        return "收到啦"

    async def fake_after(reply, user_turn=True):
        pass

    monkeypatch.setattr(e, "chat", fake_chat)
    monkeypatch.setattr(e, "_after_reply", fake_after)

    e.submit_utterance("你好桌宠")
    await asyncio.sleep(0.18)
    assert sent == ["你好桌宠"]
    st = e.voice_status()
    assert st["last_voice_dispatch"]["target"] == "pet_chat"
    assert st["last_voice_dispatch"]["status"] == "replied"


@pytest.mark.asyncio
async def test_voice_chat_preempts_sleeping_auto_think(_pet_db):
    """回归：用户说话入队 chat 时必须立刻抢占正在 sleep 的 auto_think 任务，不能干等 60~300s。"""
    from modules.desktop_pet.task_queue import PetTaskQueue

    q = PetTaskQueue()
    auto_started = asyncio.Event()
    auto_cancelled = False

    async def slow_auto_think():
        nonlocal auto_cancelled
        auto_started.set()
        try:
            await asyncio.sleep(60.0)
        except asyncio.CancelledError:
            auto_cancelled = True
            raise

    async def user_voice_chat():
        return "立刻回复"

    auto_fut = await q.submit("auto_think", slow_auto_think)
    await asyncio.wait_for(auto_started.wait(), timeout=1.0)

    chat_fut = await q.submit("chat", user_voice_chat)
    result = await asyncio.wait_for(chat_fut, timeout=1.0)
    assert result == "立刻回复"
    assert auto_cancelled is True
    assert auto_fut.cancelled()
    q.shutdown()


@pytest.mark.asyncio
async def test_voice_bind_event_loop_flushes_buffered_utterance(monkeypatch, _pet_db):
    """回归：引擎在无事件循环时启动并收到语音缓冲后，bind_event_loop 必须补发，不再静默丢失。"""
    import modules.desktop_pet.store as store_mod

    store_mod.PetStore.get_instance().update_config({"min_think_interval": 0.0})
    e = PetEngine()
    e._running = True
    e._loop_async = None
    # 模拟后台线程在 _loop_async 为 None 时直接入队
    e._pending_voice.append("帮我看看")

    sent = []

    async def fake_chat(text):
        sent.append(text)
        return "好"

    async def fake_after(reply, user_turn=True):
        pass

    monkeypatch.setattr(e, "chat", fake_chat)
    monkeypatch.setattr(e, "_after_reply", fake_after)

    e.bind_event_loop(asyncio.get_running_loop())
    await asyncio.sleep(0.08)
    assert sent == ["帮我看看"]


@pytest.mark.asyncio
async def test_voice_routes_to_skydive_when_dock_channel_is_drive(monkeypatch, _pet_db):
    """回归：悬浮框切到 drive 通道时，常开麦克风识别到主人语音应自动启动/路由到 Skydive。"""
    import modules.desktop_pet.store as store_mod
    from modules.desktop_pet.skydive_runtime.session import get_session_manager
    from config.settings import settings

    store_mod.PetStore.get_instance().update_config({"min_think_interval": 0.0})
    e = PetEngine()
    e._running = True
    e._loop_async = asyncio.get_running_loop()
    e.set_voice_route("drive", True)

    started_calls = []

    class _FakeOrch:
        def __init__(self, sess, auto_execute_default=False, **kwargs):
            self.session = sess
            self.auto_execute_default = auto_execute_default

        def start(self, *, auto_run_goal=True, auto_execute=False):
            started_calls.append((self.session.mode.value, self.session.goal, auto_run_goal, auto_execute))

        def stop(self, reason=""):
            self.session.stop(reason)

    monkeypatch.setattr("modules.desktop_pet.skydive_runtime.access.check_access", lambda eng: None)
    monkeypatch.setattr(type(settings), "effective_vision_api_key", property(lambda self: "fake-v-key"))
    monkeypatch.setattr("modules.desktop_pet.skydive_runtime.orchestrator.SkydiveOrchestrator", _FakeOrch)

    chat_called = []
    monkeypatch.setattr(e, "chat", lambda text: chat_called.append(text))

    try:
        e.submit_utterance("打开浏览器查天气")
        await asyncio.sleep(0.08)
        assert chat_called == []
        assert started_calls == [("drive", "打开浏览器查天气", True, True)]
        assert e.voice_status()["last_voice_dispatch"]["target"] == "skydive"
    finally:
        get_session_manager().stop_current("test_cleanup")
