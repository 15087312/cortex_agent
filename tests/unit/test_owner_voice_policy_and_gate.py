"""Phase 1 & 2 单元测试：主人声纹存储、集中语音策略、ASR 前门控、手动录音与上下文隔离。"""
from __future__ import annotations

import io
import json
import wave
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest


def _make_wav_bytes(freq: float = 220.0, duration: float = 1.5, sr: int = 16000, amp: float = 0.4) -> bytes:
    """生成一段含谐波的合成人声级 WAV 音频（稳定通过质量检查与声学编码器）。"""
    t = np.linspace(0.0, duration, int(sr * duration), endpoint=False, dtype=np.float32)
    sig = (
        0.6 * np.sin(2 * np.pi * freq * t)
        + 0.3 * np.sin(2 * np.pi * (freq * 2.0) * t)
        + 0.1 * np.sin(2 * np.pi * (freq * 3.0) * t)
    ) * amp
    pcm = (np.clip(sig, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return buf.getvalue()


def _make_silent_wav(duration: float = 1.5, sr: int = 16000) -> bytes:
    pcm = np.zeros(int(sr * duration), dtype=np.int16).tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return buf.getvalue()


class _TestHarmonicEncoder:
    """单测用确定性频谱编码器：根据主频生成归一化特征向量，无需加载深度学习模型。"""

    accepts_raw_wav = True

    def embed_utterance(self, wav: np.ndarray, sr: int = 16000):
        arr = np.asarray(wav, dtype=np.float32)
        if len(arr) < int(sr * 0.3) or float(np.max(np.abs(arr))) <= 1e-6:
            return None
        spec = np.abs(np.fft.rfft(arr))
        freqs = np.fft.rfftfreq(len(arr), d=1.0 / sr)
        peak_hz = float(freqs[int(np.argmax(spec))])
        angle = np.clip((peak_hz - 100.0) / 400.0, 0.0, 1.0) * (np.pi / 2.0)
        return np.array([np.cos(angle), np.sin(angle)], dtype=np.float32)


@pytest.mark.asyncio
async def test_owner_enrollment_quality_consistency_and_replace(tmp_path):
    from infra.data_process.core.speaker_classifier import SpeakerClassifier

    clf = SpeakerClassifier(data_dir=str(tmp_path))
    clf.encoder = _TestHarmonicEncoder()
    clf.backend = "campplus_onnx"
    clf._initialized = True

    s1 = _make_wav_bytes(freq=180.0, duration=1.5)
    s2 = _make_wav_bytes(freq=182.0, duration=1.5)
    s3 = _make_wav_bytes(freq=179.0, duration=1.5)

    # 样本不足 3 段 → 拒绝且不落库
    r_short = await clf.enroll_owner("主人", [s1, s2])
    assert r_short["success"] is False and r_short["code"] == "INSUFFICIENT_SAMPLES"
    assert clf.has_owner() is False

    # 包含静音样本 → 质量检查失败且不落库
    r_silent = await clf.enroll_owner("主人", [s1, _make_silent_wav(), s3])
    assert r_silent["success"] is False and r_silent["code"] == "SAMPLE_QUALITY_FAILED"
    assert r_silent["failed_sample_index"] == 1
    assert clf.has_owner() is False

    # 3 段不一致（极高基频混入）→ 一致性失败且不落库
    other_voice = _make_wav_bytes(freq=420.0, duration=1.5)
    r_inconsistent = await clf.enroll_owner("主人", [s1, s2, other_voice], min_pairwise_similarity=0.95)
    assert r_inconsistent["success"] is False and r_inconsistent["code"] == "SAMPLES_INCONSISTENT"
    assert clf.has_owner() is False

    # 3 段正常样本 → 成功写入 owner
    r_ok = await clf.enroll_owner("主人A", [s1, s2, s3])
    assert r_ok["success"] is True
    assert r_ok["role"] == "owner" and r_ok["is_owner"] is True
    assert clf.has_owner() is True
    assert clf.get_owner_info()["name"] == "主人A"

    # 普通注册接口不能覆盖 owner
    r_protect = await clf.register_speaker("主人A", s1)
    assert r_protect["success"] is False and r_protect["code"] == "OWNER_PROTECTED"

    # 未确认替换时再次录入 → 返回 OWNER_ALREADY_EXISTS
    r_exists = await clf.enroll_owner("主人B", [s1, s2, s3], replace_existing=False)
    assert r_exists["success"] is False and r_exists["code"] == "OWNER_ALREADY_EXISTS"

    # 确认替换（demote 旧主人）→ 全库仍只有一个 owner
    r_rep = await clf.enroll_owner("主人B", [s1, s2, s3], replace_existing=True, old_owner_action="demote")
    assert r_rep["success"] is True
    speakers = await clf.list_speakers()
    owners = [s for s in speakers if s["is_owner"]]
    assert len(owners) == 1 and owners[0]["name"] == "主人B"
    old_a = [s for s in speakers if s["name"] == "主人A"][0]
    assert old_a["role"] == "member" and old_a["is_owner"] is False

    # verify_owner：本人通过
    v_ok = await clf.verify_owner(s1, threshold=0.7)
    assert v_ok["matched"] is True and v_ok["is_owner"] is True and v_ok["speaker"] == "主人B"

    # delete_owner 后无主人
    del_r = await clf.delete_owner()
    assert del_r["success"] is True
    assert clf.has_owner() is False


def test_legacy_profiles_default_to_member(tmp_path):
    from infra.data_process.core.speaker_classifier import SpeakerClassifier

    profiles_path = tmp_path / "speaker_profiles.json"
    profiles_path.write_text(json.dumps({"alice": {"name": "alice", "embedding_dim": 4}}), encoding="utf-8")
    np.savez(str(tmp_path / "speaker_embeddings.npz"), alice=np.ones(4, dtype=np.float32))

    clf = SpeakerClassifier(data_dir=str(tmp_path))
    clf._load_profiles()
    clf._initialized = True
    assert clf.has_owner() is False
    assert clf._speaker_meta["alice"]["role"] == "member"
    assert clf._speaker_meta["alice"]["is_owner"] is False


def test_voice_policy_matrix():
    from infra.voice_policy import evaluate_voice_policy

    # 无 owner + 请求常开 → 允许常开（开放模式：录入所有人）
    p1 = evaluate_voice_policy(requested_always_on=True, voiceprint_enabled=True, owner_configured=False)
    assert p1["always_on_allowed"] is True
    assert p1["owner_only"] is False
    assert p1["listen_scope"] == "all"
    assert p1["effective_mode"] == "always_on"
    assert p1["blocked_reason"] == ""

    # 有 owner + 声纹关 + 请求常开 → 允许常开（开放模式：录入所有人）
    p2 = evaluate_voice_policy(requested_always_on=True, voiceprint_enabled=False, owner_configured=True)
    assert p2["always_on_allowed"] is True
    assert p2["owner_only"] is False
    assert p2["listen_scope"] == "all"
    assert p2["effective_mode"] == "always_on"
    assert p2["blocked_reason"] == ""

    # 有 owner + 声纹开 + 未请求常开 → manual 但启用仅主人模式
    p3 = evaluate_voice_policy(requested_always_on=False, voiceprint_enabled=True, owner_configured=True)
    assert p3["always_on_allowed"] is True
    assert p3["owner_only"] is True
    assert p3["listen_scope"] == "owner_only"
    assert p3["effective_mode"] == "manual"

    # 有 owner + 声纹开 + 请求常开 → always_on + 仅主人模式
    p4 = evaluate_voice_policy(requested_always_on=True, voiceprint_enabled=True, owner_configured=True)
    assert p4["always_on_allowed"] is True
    assert p4["owner_only"] is True
    assert p4["listen_scope"] == "owner_only"
    assert p4["effective_mode"] == "always_on"
    assert p4["blocked_reason"] == ""


@pytest.mark.asyncio
async def test_voiceprint_gate_fail_closed_and_manual_rules(monkeypatch):
    from config.settings import settings
    from infra.voiceprint_gate import evaluate_voiceprint_async

    monkeypatch.setattr(settings, "VOICEPRINT_ENABLED", True)
    monkeypatch.setattr(settings, "VOICEPRINT_THRESHOLD", 0.75)

    # 1) 提取异常时 fail-closed
    bad_clf = MagicMock()
    bad_clf.has_owner = MagicMock(return_value=True)
    bad_clf.verify_owner = AsyncMock(side_effect=RuntimeError("boom"))
    r_err = await evaluate_voiceprint_async(b"\x01\x02" * 100, mode="always_on", owner_required=True, classifier=bad_clf)
    assert r_err["allowed"] is False and r_err["reason"].startswith("error:")

    # 2) manual + 有 owner + 非主人 → 拒绝
    non_owner_clf = MagicMock()
    non_owner_clf.has_owner = MagicMock(return_value=True)
    non_owner_clf.verify_owner = AsyncMock(return_value={
        "matched": False, "is_owner": False, "speaker": None, "role": None, "similarity": 0.2, "reason": "not_owner",
    })
    r_manual_deny = await evaluate_voiceprint_async(b"\x01\x02" * 100, mode="manual", owner_required=True, classifier=non_owner_clf)
    assert r_manual_deny["allowed"] is False and r_manual_deny["reason"] == "not_owner"


def test_mic_listener_drops_non_owner_before_asr_and_no_tts_interrupt(monkeypatch):
    from modules.desktop_pet.voice.mic_listener import BackendMicListener

    asr_called = []
    tts_interrupted = []
    utterances = []

    monkeypatch.setattr(
        "infra.voiceprint_gate.evaluate_voiceprint",
        lambda *a, **kw: {
            "enabled": True, "allowed": False, "is_owner": False,
            "speaker": None, "role": None, "similarity": 0.21, "reason": "not_owner",
        },
    )
    monkeypatch.setattr(
        "modules.desktop_pet.voice.asr.transcribe_pcm",
        lambda *a, **kw: asr_called.append(True) or "旁人说的话",
    )

    listener = BackendMicListener(
        on_utterance=utterances.append,
        on_speech_start=lambda: tts_interrupted.append(True),
        calibration_ms=0,
    )
    listener._running = True
    listener._asr_queue.put_nowait(b"\x01\x00" * 1000)
    listener._asr_queue.put_nowait(b"")
    listener._asr_loop()

    assert asr_called == []          # 非主人音频绝不调用 ASR
    assert tts_interrupted == []     # 非主人绝不打断 TTS
    assert utterances == []          # 绝不进入上下文
    assert listener.last_rejected_reason == "not_owner"


@pytest.mark.asyncio
async def test_pet_engine_and_integration_reject_unverified_speech(monkeypatch):
    from config.settings import settings
    from modules.desktop_pet.pet_engine import PetEngine
    from modules.shared.events import PerceptionEvent, PerceptionEventType

    monkeypatch.setattr(settings, "DESKTOP_PET_ENABLED", True)
    engine = PetEngine()
    engine._running = True
    engine.chat = AsyncMock(return_value="reply")
    engine._after_reply = AsyncMock()
    assert engine.enabled is True

    # 明确未通过主人验证的事件 → 丢弃
    engine._last_rejected_reason = ""
    ev = PerceptionEvent(
        event_type=PerceptionEventType.SPEECH_DETECTED,
        source="realtime_voice",
        payload={"text": "旁人说话", "owner_verified": False, "speaker_role": "member"},
    )
    await engine._on_speech(ev)
    engine.chat.assert_not_awaited()
    assert engine._last_rejected_reason == "not_owner"

    # 开放收音模式（无主人声纹）：role="any" 放行进入桌宠聊天，但不会伪装为 owner_verified=True
    monkeypatch.setattr(
        "infra.voice_policy.evaluate_voice_policy",
        lambda **kw: {
            "owner_configured": False, "owner_name": "", "voiceprint_enabled": False,
            "requested_always_on": True, "always_on_allowed": True,
            "owner_only": False, "listen_scope": "all",
            "effective_mode": "always_on", "blocked_reason": "",
        },
    )
    engine._try_route_voice_to_skydive = AsyncMock(return_value=False)
    ev_open = PerceptionEvent(
        event_type=PerceptionEventType.SPEECH_DETECTED,
        source="realtime_voice",
        payload={"text": "开放模式测试", "owner_verified": False, "speaker_role": "any"},
    )
    await engine._on_speech(ev_open)
    engine.chat.assert_awaited_once_with("开放模式测试")
    engine._try_route_voice_to_skydive.assert_awaited_once_with("开放模式测试", owner_verified=False)

    # 仅主人模式已启用时，即使伪造 speaker_role="any" 也必须拦截
    engine.chat.reset_mock()
    engine._last_rejected_reason = ""
    monkeypatch.setattr(
        "infra.voice_policy.evaluate_voice_policy",
        lambda **kw: {
            "owner_configured": True, "owner_name": "主人", "voiceprint_enabled": True,
            "requested_always_on": True, "always_on_allowed": True,
            "owner_only": True, "listen_scope": "owner_only",
            "effective_mode": "always_on", "blocked_reason": "",
        },
    )
    await engine._on_speech(ev_open)
    engine.chat.assert_not_awaited()
    assert engine._last_rejected_reason == "not_owner"
    engine._last_rejected_reason = ""
    engine.submit_utterance("伪造开放模式", source="mic", owner_verified=False, speaker_role="any")
    assert engine._pending_voice == []
    assert engine._last_rejected_reason == "not_owner"


def test_pet_api_allows_always_on_without_owner_and_guards_manual_transcribe_when_owner_set(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from modules.desktop_pet.api import router as pet_router
    from modules.desktop_pet.pet_engine import PetEngine
    from modules.desktop_pet.store import PetStore

    tmp_store = PetStore(str(tmp_path / "pet.db"))
    monkeypatch.setattr(PetStore, "get_instance", classmethod(lambda cls: tmp_store))
    monkeypatch.setattr(PetEngine, "_instance", None, raising=False)

    app = FastAPI()
    app.include_router(pet_router)
    client = TestClient(app)

    # 无主人开启 realtime_voice → 允许启用常开（开放模式：录入所有人）
    monkeypatch.setattr(
        "infra.voice_policy.evaluate_voice_policy",
        lambda **kw: {
            "owner_configured": False, "owner_name": "", "voiceprint_enabled": True,
            "requested_always_on": True, "always_on_allowed": True,
            "owner_only": False, "listen_scope": "all",
            "effective_mode": "always_on", "blocked_reason": "",
        },
    )
    resp = client.put("/stream/pet/config", json={"realtime_voice": True})
    assert resp.status_code == 200
    assert resp.json()["success"] is True
    assert resp.json()["data"]["realtime_voice"] is True

    # 状态接口正确暴露 owner_only / listen_scope
    st = client.get("/stream/pet/voice/status")
    assert st.status_code == 200
    assert st.json()["data"]["always_on_allowed"] is True
    assert st.json()["data"]["owner_only"] is False
    assert st.json()["data"]["listen_scope"] == "all"

    # 手动录音：已配置主人且非主人 → 403 NOT_OWNER 且不调用 ASR
    asr_called = []
    monkeypatch.setattr(
        "infra.voiceprint_gate.evaluate_voiceprint_async",
        AsyncMock(return_value={"allowed": False, "is_owner": False, "similarity": 0.15, "reason": "not_owner"}),
    )
    monkeypatch.setattr(
        "infra.data_process.core.speech_recognizer.get_default_recognizer",
        AsyncMock(side_effect=lambda: asr_called.append(True)),
    )
    r_deny = client.post(
        "/stream/pet/voice/transcribe",
        files={"file": ("test.wav", _make_wav_bytes(), "audio/wav")},
        data={"language": "zh"},
    )
    assert r_deny.status_code == 403
    assert r_deny.json()["code"] == "NOT_OWNER"
    assert asr_called == []


def test_mic_listener_open_mode_passes_through_without_spoofing_owner(monkeypatch):
    from modules.desktop_pet.pet_engine import PetEngine
    from modules.desktop_pet.voice.mic_listener import BackendMicListener

    monkeypatch.setattr(
        "infra.voiceprint_gate.evaluate_voiceprint",
        lambda *a, **kw: {
            "enabled": False, "allowed": True, "is_owner": False,
            "speaker": None, "role": "any", "similarity": 0.0, "reason": "no_owner_configured",
        },
    )
    monkeypatch.setattr(
        "infra.voice_policy.evaluate_voice_policy",
        lambda **kw: {
            "owner_configured": False, "owner_name": "", "voiceprint_enabled": False,
            "requested_always_on": True, "always_on_allowed": True,
            "owner_only": False, "listen_scope": "all",
            "effective_mode": "always_on", "blocked_reason": "",
        },
    )
    monkeypatch.setattr(
        "modules.desktop_pet.voice.asr.transcribe_pcm",
        lambda *a, **kw: "任何人说的话",
    )

    engine = PetEngine()
    engine._running = True
    engine._loop_async = None
    engine._pending_voice = []
    tts_interrupted = []

    listener = BackendMicListener(
        on_utterance=engine.submit_utterance,
        on_utterance_with_vp=engine._on_mic_utterance,
        on_speech_start=lambda: tts_interrupted.append(True),
        calibration_ms=0,
    )
    listener._running = True
    listener._asr_queue.put_nowait(b"\x01\x00" * 1000)
    listener._asr_queue.put_nowait(b"")
    listener._asr_loop()

    assert tts_interrupted == [True]
    assert engine._pending_voice == ["任何人说的话"]
    assert engine._pending_voice_owner_verified is False


def test_voice_websocket_allows_open_mode_without_owner(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from modules.desktop_pet.api import router as pet_router
    from modules.desktop_pet.store import PetStore

    tmp_store = PetStore(str(tmp_path / "pet.db"))
    tmp_store.update_config({"realtime_voice": True})
    monkeypatch.setattr(PetStore, "get_instance", classmethod(lambda cls: tmp_store))

    app = FastAPI()
    app.include_router(pet_router)
    client = TestClient(app)

    monkeypatch.setattr(
        "infra.voice_policy.evaluate_voice_policy",
        lambda **kw: {
            "owner_configured": False, "owner_name": "", "voiceprint_enabled": False,
            "requested_always_on": True, "always_on_allowed": True,
            "owner_only": False, "listen_scope": "all",
            "effective_mode": "always_on", "blocked_reason": "",
        },
    )
    seen = {}

    class FakeHandler:
        def __init__(self, ws):
            seen["ws"] = ws

        async def handle(self):
            await seen["ws"].accept()
            await seen["ws"].send_text("open-ok")

    monkeypatch.setattr("modules.desktop_pet.voice.ws_handler.VoiceWebSocketHandler", FakeHandler)
    from config.settings import settings as _settings
    key = getattr(_settings, "SIMPLE_API_KEY", "") or ""
    auth = f"?api_key={key}" if key else ""
    with client.websocket_connect(f"/stream/pet/voice{auth}") as ws:
        assert ws.receive_text() == "open-ok"
