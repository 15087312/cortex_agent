"""2026-11-24 修复的回归测试：mention 热度、日志脱敏、实时语音状态机闭环"""
import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.settings import settings


@pytest.fixture
def real_store(tmp_path, monkeypatch):
    from modules.memory.event_store import EventStore

    monkeypatch.setattr(settings, "EMBEDDING_BACKGROUND_WORKER", False, raising=False)
    s = EventStore(
        db_path=str(tmp_path / "ev.db"),
        faiss_index_path=str(tmp_path / "ev.faiss"),
        id_map_path=str(tmp_path / "ev.json"),
    )
    monkeypatch.setattr(EventStore, "_instance", s)
    monkeypatch.setattr(s, "_start_embedding_worker", lambda: None, raising=False)
    return s


def test_duplicate_fact_increments_mention_instead_of_inserting(real_store):
    """同一事实二次提炼 → mention_count+1，不新增事件（frequency 打分生效）"""
    from modules.memory.event_reducer import EventReducer

    payload = json.dumps({
        "events": [{"fact": "用户偏好使用中文交流", "importance": "high", "type": "fact"}],
        "causal_nodes": [], "causal_edges": [],
    }, ensure_ascii=False)
    client = SimpleNamespace(generate=AsyncMock(return_value=payload))
    reducer = EventReducer(model_client=client, store=real_store)

    text = (
        "用户明确说明偏好：请始终用中文回复，并且希望回答简洁。"
        "这是长期偏好，后续所有对话都要遵守，不要切换到其他语言，也不要输出冗长内容。"
    )
    asyncio.run(reducer.reduce("s1", text, owner_id="test"))
    asyncio.run(reducer.reduce("s2", text, owner_id="test"))

    events = real_store.list_events(limit=20)
    assert len(events) == 1
    assert events[0].mention_count == 2


def test_log_payload_redacts_secrets():
    """日志脱敏：key 名与密钥串都不出现在日志文本里（INFO 摘要 + DEBUG 脱敏正文）"""
    from infra.model.base_model import BaseModelClient
    import infra.model.base_model as mod

    seen_info = []
    seen_debug = []
    orig_info = mod.logger.info
    orig_debug = mod.logger.debug
    mod.logger.info = lambda msg: seen_info.append(msg)
    mod.logger.debug = lambda msg: seen_debug.append(msg)
    try:
        BaseModelClient._redact_for_log({"api_key": "sk-abcdefgh12345678"})
        client = SimpleNamespace(_request_count=0)  # _log_payload 只用到 _request_count
        BaseModelClient._log_payload(client, {
            "model": "m",
            "messages": [{"role": "user", "content": "Bearer sk-abcdefgh12345678"}],
            "api_key": "sk-abcdefgh12345678",
        })
    finally:
        mod.logger.info = orig_info
        mod.logger.debug = orig_debug

    all_text = "\n".join(seen_info + seen_debug)
    assert "sk-abcdefgh12345678" not in all_text
    assert "***REDACTED***" in "\n".join(seen_debug)


def test_voice_state_machine_closes_loop_via_notifications():
    """实时语音：THINKING→SPEAKING→IDLE 由生产通知函数驱动"""
    from modules.desktop_pet.voice import pipeline as pl
    from modules.desktop_pet.voice.turn_manager import TurnManager, VoiceState

    seen = []
    tm = TurnManager(on_state_change=lambda s: seen.append(s.value))

    class FakePipeline:
        def on_reply_started(self):
            tm.on_thinking_end()

        def notify_tts_ready(self, url):
            seen.append(url)

        def notify_tts_finished(self):
            tm.on_speaking_end()

    fake = FakePipeline()
    pl._active_pipelines.add(fake)
    try:
        tm.on_thinking_start()
        assert tm.state == VoiceState.THINKING
        pl.notify_reply_started()
        assert tm.state == VoiceState.SPEAKING
        pl.notify_tts_ready("http://audio/a.mp3")
        assert "http://audio/a.mp3" in seen
        fake.notify_tts_finished()  # 前端 tts_done 命令走同一路径
        assert tm.state == VoiceState.IDLE
    finally:
        pl._active_pipelines.discard(fake)


def test_ws_tts_done_command_drives_state_back_to_idle():
    """WS tts_done 命令 → notify_tts_finished → IDLE"""
    from modules.desktop_pet.voice import pipeline as pl
    import modules.desktop_pet.voice.ws_handler as wh

    handler = wh.VoiceWebSocketHandler.__new__(wh.VoiceWebSocketHandler)
    handler._running = True
    calls = []

    class FakePipe:
        _turn_manager = SimpleNamespace(reset=lambda: None)
        _asr = SimpleNamespace(reset=lambda: None)

        def notify_tts_finished(self):
            calls.append("finished")

    pipe = FakePipe()
    handler._pipeline = pipe
    pl._active_pipelines.add(pipe)
    try:
        asyncio.run(handler._handle_text(json.dumps({"command": "tts_done"})))
        assert calls == ["finished"]
    finally:
        pl._active_pipelines.discard(pipe)


def test_after_reply_drives_realtime_pipeline(monkeypatch):
    """PetEngine 回复真实驱动实时语音状态机（验证 import 路径与三个通知）"""
    import modules.desktop_pet.voice.tts as tts_mod
    from modules.desktop_pet.pet_engine import PetEngine
    from modules.desktop_pet.store import PetStore
    from modules.desktop_pet.voice import pipeline as pl
    from modules.desktop_pet.voice.turn_manager import TurnManager, VoiceState

    # 隔离用户桌宠配置：语音总开关默认关闭，测试需显式打开才能进入 TTS 路径
    monkeypatch.setattr(
        PetStore, "get_instance",
        classmethod(lambda cls: SimpleNamespace(
            get_config=lambda: {"voice_enabled": True, "auto_speak": False}
        )),
    )
    monkeypatch.setattr(tts_mod, "synthesize", lambda text: "/tmp/pet-voice.mp3", raising=False)

    seen = []
    tm = TurnManager()

    class FakePipeline:
        def on_reply_started(self):
            tm.on_thinking_end()
            seen.append("reply_started")

        def notify_tts_ready(self, url):
            seen.append(url)

        def notify_tts_finished(self):
            tm.on_speaking_end()
            seen.append("tts_finished")

    fake = FakePipeline()
    pl._active_pipelines.add(fake)
    try:
        pe = PetEngine.__new__(PetEngine)
        pe._player = SimpleNamespace(play_async=lambda path: None)
        pe.last_reply = None
        pe.emit_reply = AsyncMock()
        tm.on_thinking_start()

        asyncio.run(pe._after_reply("<say>你好，我在</say>"))

        assert tm.state == VoiceState.SPEAKING
        assert seen[0] == "reply_started"
        # 功能性修复：本地路径必须转成 /audio/<basename> URL，否则浏览器 404
        assert any(s.startswith("/audio/pet-voice.mp3") for s in seen if isinstance(s, str))
        assert all("/tmp/pet-voice.mp3" not in s for s in seen if isinstance(s, str))
    finally:
        pl._active_pipelines.discard(fake)


def test_after_reply_without_tts_returns_to_idle(monkeypatch):
    """无需播报（内心独白）时也要回到 IDLE，不能卡在 THINKING"""
    from modules.desktop_pet.pet_engine import PetEngine
    from modules.desktop_pet.store import PetStore
    from modules.desktop_pet.voice import pipeline as pl
    from modules.desktop_pet.voice.turn_manager import TurnManager, VoiceState

    # 隔离用户桌宠配置：auto_speak 由本地 DB 持久化，用户开启后本用例就不再是“无需播报”
    monkeypatch.setattr(
        PetStore, "get_instance",
        classmethod(lambda cls: SimpleNamespace(get_config=lambda: {"auto_speak": False})),
    )
    tm = TurnManager()

    class FakePipeline:
        def on_reply_started(self):
            tm.on_thinking_end()

        def notify_tts_ready(self, url):
            raise AssertionError("不应推 TTS")

        def notify_tts_finished(self):
            tm.on_speaking_end()

    fake = FakePipeline()
    pl._active_pipelines.add(fake)
    try:
        pe = PetEngine.__new__(PetEngine)
        pe._player = SimpleNamespace(play_async=lambda path: None)
        pe.last_reply = None
        pe.emit_reply = AsyncMock()
        tm.on_thinking_start()
        asyncio.run(pe._after_reply("（内心：无需朗读）", user_turn=False))
        assert tm.state == VoiceState.IDLE
    finally:
        pl._active_pipelines.discard(fake)
