"""§138 批次 C：全双工语音功能性修复回归"""
import numpy as np
import pytest

import modules.desktop_pet.voice.pipeline as pipeline_mod
from modules.desktop_pet.voice.vad import SileroVAD


def test_normalize_audio_url():
    n = pipeline_mod._normalize_audio_url
    assert n("/Users/abc/data/output/pet_tts_123.wav") == "/audio/pet_tts_123.wav"
    assert n("pet_tts_123.mp3") == "/audio/pet_tts_123.mp3"
    assert n("http://host/audio/a.wav") == "http://host/audio/a.wav"
    assert n("/audio/a.wav") == "/audio/a.wav"
    assert n(None) is None


class _FakePipeline:
    def __init__(self):
        self.replies = []
        self.urls = []
        self.finished = 0

    def on_reply_started(self):
        self.replies.append("start")

    def notify_tts_ready(self, url):
        self.urls.append(url)

    def notify_tts_finished(self):
        self.finished += 1


@pytest.fixture(autouse=True)
def _clean_pipelines():
    with pipeline_mod._active_lock:
        pipeline_mod._active_pipelines.clear()
        pipeline_mod._current_pipeline = None
    yield
    with pipeline_mod._active_lock:
        pipeline_mod._active_pipelines.clear()
        pipeline_mod._current_pipeline = None


def test_notify_targets_only_current_pipeline():
    owner = _FakePipeline()
    other = _FakePipeline()
    with pipeline_mod._active_lock:
        pipeline_mod._active_pipelines.add(owner)
        pipeline_mod._active_pipelines.add(other)
        pipeline_mod._current_pipeline = owner
    pipeline_mod.notify_tts_ready("/tmp/pet.wav")
    assert [u.split("?", 1)[0] for u in owner.urls] == ["/audio/pet.wav"]
    assert other.urls == []           # 不再全局广播串音
    pipeline_mod.notify_tts_finished()
    assert owner.finished == 1 and other.finished == 0
    assert pipeline_mod._current_pipeline is None


def test_notify_falls_back_to_all_active_when_no_current():
    a, b = _FakePipeline(), _FakePipeline()
    with pipeline_mod._active_lock:
        pipeline_mod._active_pipelines.add(a)
        pipeline_mod._active_pipelines.add(b)
    pipeline_mod.notify_tts_ready("http://x/a.mp3")
    assert a.urls == b.urls == ["http://x/a.mp3"]


def test_has_active_pipeline():
    assert pipeline_mod.has_active_pipeline() is False
    with pipeline_mod._active_lock:
        pipeline_mod._active_pipelines.add(_FakePipeline())
    assert pipeline_mod.has_active_pipeline() is True


def test_energy_vad_fallback_when_model_unavailable(monkeypatch):
    vad = SileroVAD(threshold=0.5, sample_rate=16000)
    monkeypatch.setattr(vad, "_ensure_loaded", lambda: False)

    def pcm(amplitude):
        return (np.full(512, amplitude, dtype=np.float32) * 32767).astype(np.int16).tobytes()

    assert vad.is_speech(pcm(0.0)) is False   # 静音
    assert vad.is_speech(pcm(0.3)) is True    # 人声级能量


def test_energy_vad_empty_chunk():
    vad = SileroVAD()
    assert vad._energy_is_speech(b"") is False
