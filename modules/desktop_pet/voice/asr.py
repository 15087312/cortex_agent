"""桌宠语音识别 — 本地 Whisper / API 后端，模型实例缓存复用

原 StreamingASR 每次转写都 `whisper.load_model(...)`（每次几百 MB 重新加载），
实时监听下等于不可用。这里统一做：
- 进程内模型缓存（按 size 缓存，重复转写只加载一次）
- 模型可用性降级：配置的 size 未下载时，退回已缓存的最大可用模型，
  不让一次联网下载卡住实时监听
- API 后端（PERCEPTION_VOICE_BACKEND=api）直接走现有 transcribe_with_api
"""
import io
import os
import wave
from typing import Optional

from utils.logger import setup_logger

logger = setup_logger("pet_voice_asr")

import threading

_MODEL_CACHE = {}
_ASR_LOCK = threading.Lock()
# 降级顺序：配置的模型不可用时，依次尝试这些已缓存的小模型
_FALLBACK_SIZES = ("base", "tiny")


# @link:block FnModulesDesktopPetVoiceAsrWhisperCacheDir_7eee4f = Structure
def _whisper_cache_dir() -> str:
    return os.path.expanduser("~/.cache/whisper")


# @link:block FnModulesDesktopPetVoiceAsrCachedModelSizes_19d08e = Structure
def _cached_model_sizes() -> list:
    root = _whisper_cache_dir()
    try:
        return [
            os.path.basename(p)[:-3]
            for p in os.listdir(root)
            if p.endswith(".pt")
        ]
    except OSError:
        return []


# @link:block FnModulesDesktopPetVoiceAsrResolveWhisperSize_16bfbc = Structure
def resolve_whisper_size(preferred: Optional[str] = None) -> Optional[str]:
    """选一个本地已缓存的模型：优先配置值，其次 base/tiny，最后任意一个已缓存模型。

    返回 None 表示本地一个模型都没有（调用方决定是否联网下载/报错）。
    """
    preferred = (preferred or "").strip()
    cached = _cached_model_sizes()

# @link:block FnModulesDesktopPetVoiceAsrHas_9722f8 = Structure
    def _has(size: str) -> bool:
        return size in cached or size in _MODEL_CACHE

    if preferred and _has(preferred):
        return preferred
    for size in _FALLBACK_SIZES:
        if _has(size):
            return size
    if cached:
        return cached[0]
    return None


# @link:block FnModulesDesktopPetVoiceAsrLoadWhisper_327421 = Structure
def load_whisper(preferred: Optional[str] = None):
    """加载（并缓存）本地 Whisper 模型；一个可用模型都没有时返回 None。"""
    size = resolve_whisper_size(preferred)
    if not size:
        logger.warning("本地没有可用的 Whisper 模型（~/.cache/whisper 为空），语音识别不可用")
        return None
    with _ASR_LOCK:
        cached_model = _MODEL_CACHE.get(size)
        if cached_model is not None:
            return cached_model
        try:
            import whisper
            model = whisper.load_model(size)
            _MODEL_CACHE[size] = model
            logger.info(f"Whisper 模型已加载并缓存: {size}")
            return model
        except Exception as e:
            logger.warning(f"Whisper 模型加载失败（{size}）: {e}")
            return None


# @link:block FnModulesDesktopPetVoiceAsrPcmToWav_6b414d = Structure
def pcm_to_wav(pcm_data: bytes, sample_rate: int = 16000) -> bytes:
    """16bit mono PCM → WAV 字节"""
    sr = max(1, int(sample_rate))
    aligned = pcm_data[: len(pcm_data) & ~1]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(aligned)
    return buf.getvalue()


def active_asr_backend() -> str:
    """返回当前生效的语音识别后端名称：sensevoice / whisper / api / none。"""
    try:
        from config.settings import settings

        backend = getattr(settings, "PERCEPTION_VOICE_BACKEND", "local")
        if backend == "api":
            return "api"
        try:
            from modules.desktop_pet.voice.sensevoice_asr import get_sensevoice_asr

            if get_sensevoice_asr().is_available():
                return "sensevoice"
        except (ImportError, RuntimeError, OSError) as _exc:
            logger.debug("[active_asr_backend] 探测 SenseVoice 后端失败，回退 Whisper: %s", _exc)
        if resolve_whisper_size(getattr(settings, "PERCEPTION_VOICE_MODEL", "base")):
            import importlib.util
            if importlib.util.find_spec("whisper") is not None:
                return "whisper"
        return "none"
    except Exception:
        return "none"


# @link:block FnModulesDesktopPetVoiceAsrTranscribePcm_f20336 = Structure
def transcribe_pcm(
    pcm_data: bytes,
    sample_rate: int = 16000,
    language: Optional[str] = None,
    model_size: Optional[str] = None,
) -> Optional[str]:
    """PCM(16bit mono) → 文本；本地模式优先使用低延迟 SenseVoice-Small int8，未就绪自动回落 Whisper。"""
    if not pcm_data:
        return None
    try:
        sr = max(1, int(sample_rate))
        from config.settings import settings
        backend = getattr(settings, "PERCEPTION_VOICE_BACKEND", "local")
        lang = language or getattr(settings, "PERCEPTION_VOICE_LANGUAGE", "zh") or "zh"
        size = model_size or getattr(settings, "PERCEPTION_VOICE_MODEL", "base")
        if backend == "api":
            from infra.data_process.core.speech_recognizer import transcribe_with_api
            wav_data = pcm_to_wav(pcm_data, sr)
            text = transcribe_with_api(wav_data, lang, sr)
            return (text or "").strip() or None
        # 优先尝试移植自 MiniSkydive 的低延迟本地 SenseVoice-Small int8（~20-40ms）
        try:
            from modules.desktop_pet.voice.sensevoice_asr import get_sensevoice_asr

            sv = get_sensevoice_asr()
            if sv.is_available():
                sv_text = sv.transcribe_pcm(pcm_data, sample_rate=sr)
                if sv_text:
                    return sv_text
        except Exception as sv_err:
            logger.debug(f"SenseVoice 识别回落 Whisper: {sv_err}")
        model = load_whisper(size)
        if model is None:
            return None
        wav_data = pcm_to_wav(pcm_data, sr)
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            f.write(wav_data)
            tmp_path = f.name
        try:
            with _ASR_LOCK:
                result = model.transcribe(tmp_path, language=lang)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError as _exc:
                logger.debug("[transcribe_pcm] 忽略 OSError: %s", _exc)
        return (result.get("text", "") or "").strip() or None
    except Exception as e:
        logger.warning(f"语音识别失败，本段语音丢弃: {e}")
        return None
