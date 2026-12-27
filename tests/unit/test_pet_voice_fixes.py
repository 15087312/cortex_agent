"""桌宠语音修复回归测试：sounddevice 回落、ASR 后端诚实探测、Qwen3-TTS post_load_hook 补调。"""
from __future__ import annotations

import builtins
import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

from modules.desktop_pet.voice import asr as asr_mod
from modules.desktop_pet.voice import mic_listener as mic_mod
from modules.desktop_pet.voice import tts as tts_mod


def test_mic_listener_falls_back_to_sounddevice_when_pyaudio_missing(monkeypatch):
    real_import = builtins.__import__

    class _FakeRawStream:
        def __init__(self, **kw):
            self.kw = kw
            self.started = False
            self.stopped = False
            self.closed = False

        def start(self):
            self.started = True

        def read(self, frames):
            return b"\x00\x00" * frames, False

        def stop(self):
            self.stopped = True

        def close(self):
            self.closed = True

    fake_sd = types.SimpleNamespace(RawInputStream=_FakeRawStream)
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)

    def _no_pyaudio(name, *args, **kwargs):
        if name == "pyaudio":
            raise ImportError("No module named 'pyaudio'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_pyaudio)
    listener = mic_mod.BackendMicListener(on_utterance=lambda t: None, calibration_ms=0)
    assert listener.start() is True
    assert listener.running is True
    assert listener.last_error == ""
    raw_stream = listener._stream._stream
    assert raw_stream.started is True
    listener.stop()
    assert raw_stream.closed is True


def test_active_asr_backend_reports_none_when_whisper_package_missing(monkeypatch):
    fake_settings = types.SimpleNamespace(
        PERCEPTION_VOICE_BACKEND="local",
        PERCEPTION_VOICE_MODEL="base",
    )
    monkeypatch.setitem(sys.modules, "config.settings", types.SimpleNamespace(settings=fake_settings))
    monkeypatch.setattr(asr_mod, "resolve_whisper_size", lambda preferred=None: "base")
    monkeypatch.setattr(
        "modules.desktop_pet.voice.sensevoice_asr.get_sensevoice_asr",
        lambda: types.SimpleNamespace(is_available=lambda: False),
    )
    real_find = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if name == "whisper" else real_find(name))
    assert asr_mod.active_asr_backend() == "none"


def test_qwen3_model_invokes_post_load_hook_and_caches_failure_if_still_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(tts_mod, "_qwen3_available", lambda: True)
    monkeypatch.setattr(tts_mod, "_qwen3_local_dir", lambda mid: tmp_path)
    tts_mod._QWEN3_CACHE.clear()

    hook_called = []

    class _FakeModel:
        def __init__(self):
            self.tokenizer = None

        def generate_custom_voice(self, **kw):
            return []

        @staticmethod
        def post_load_hook(model, path):
            hook_called.append(Path(path))
            model.tokenizer = object()
            return model

    fake_utils = types.SimpleNamespace(load_model=lambda target: _FakeModel())
    monkeypatch.setitem(sys.modules, "mlx_audio", types.ModuleType("mlx_audio"))
    monkeypatch.setitem(sys.modules, "mlx_audio.tts", types.ModuleType("mlx_audio.tts"))
    monkeypatch.setitem(sys.modules, "mlx_audio.tts.utils", fake_utils)

    loaded = tts_mod._qwen3_model()
    assert loaded is not None
    assert loaded.tokenizer is not None
    assert hook_called == [tmp_path]

    # 若补调后 tokenizer 仍为 None，则标记 failed 避免后续每句重复报堆栈
    tts_mod._QWEN3_CACHE.clear()

    class _BrokenModel:
        tokenizer = None

        def generate_custom_voice(self, **kw):
            return []

        @staticmethod
        def post_load_hook(model, path):
            return model

    fake_utils.load_model = lambda target: _BrokenModel()
    assert tts_mod._qwen3_model() is None
    assert tts_mod._QWEN3_CACHE.get("failed") is True
    tts_mod._QWEN3_CACHE.clear()
