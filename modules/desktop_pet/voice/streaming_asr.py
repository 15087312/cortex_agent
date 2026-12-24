"""流式 ASR — 累积音频分段转写

前端 WebSocket 持续发送 PCM chunk，本模块：
1. 累积语音 chunk
2. 每 SEGMENT_INTERVAL 做一次 partial 转写（实时反馈）
3. 静音结束后做 final 转写（送入 PetEngine）

复用现有 Whisper（local）或 API 后端（PERCEPTION_VOICE_BACKEND）。
"""
import io
import threading
import time
import wave
from typing import Callable, Optional

from utils.logger import setup_logger

logger = setup_logger("pet_streaming_asr")


class StreamingASR:
    """流式语音转写

    on_partial: 中间转写结果（前端实时显示）
    on_final: 最终转写结果（用户说完一句）
    """

    SEGMENT_INTERVAL = 3.0  # Whisper 默认 3 秒做一次 partial 转写
    SENSEVOICE_PARTIAL_INTERVAL = 0.25  # SenseVoice-Small int8 就绪时自动降至 250ms 增量转写

# @link:block FnModulesDesktopPetVoiceStreamingAsrInit_ce085b = Structure
    def __init__(
        self,
        sample_rate: int = 16000,
        language: str = "zh",
        on_partial: Optional[Callable[[str], None]] = None,
        on_final: Optional[Callable[[str], None]] = None,
    ):
        self._sample_rate = max(1, int(sample_rate))
        self._language = language
        self._on_partial = on_partial
        self._on_final = on_final

        # 若低延迟 SenseVoice-Small int8 已就绪，实例级自动切换为 250ms 流式增量节奏（与 MiniSkydive 对齐）
        try:
            from modules.desktop_pet.voice.asr import active_asr_backend

            if active_asr_backend() == "sensevoice":
                self.SEGMENT_INTERVAL = self.SENSEVOICE_PARTIAL_INTERVAL
        except (ImportError, RuntimeError) as _exc:
            logger.debug("[__init__] 检测 ASR 后端类型失败，使用默认分段间隔: %s", _exc)

        self._buffer: list[bytes] = []
        self._buffer_bytes: int = 0
        self._max_buffer_bytes: int = int(self._sample_rate * 2 * 60)  # 60s 缓冲上限，防 OOM
        self._last_final_pcm: bytes = b""
        self._lock = threading.Lock()
        self._last_partial_time = 0.0
        self._epoch = 0
        self._running = False

    @property
    def last_final_pcm(self) -> bytes:
        """最近一次 finalize 对应的原始 PCM 音频（供声纹识别使用）。"""
        return self._last_final_pcm

# @link:block FnModulesDesktopPetVoiceStreamingAsrStart_f24c4a = Structure
    def start(self):
        with self._lock:
            self._running = True
            self._epoch += 1
            self._buffer.clear()
            self._buffer_bytes = 0
            self._last_partial_time = time.monotonic()

# @link:block FnModulesDesktopPetVoiceStreamingAsrStop_add853 = Structure
    def stop(self):
        with self._lock:
            self._running = False
            self._epoch += 1
            self._buffer.clear()
            self._buffer_bytes = 0

# @link:block FnModulesDesktopPetVoiceStreamingAsrReset_d95035 = Structure
    def reset(self):
        with self._lock:
            self._epoch += 1
            self._buffer.clear()
            self._buffer_bytes = 0
            self._last_partial_time = time.monotonic()

# @link:block FnModulesDesktopPetVoiceStreamingAsrFeed_e9c04c = Structure
    def feed(self, audio_chunk: bytes):
        """接收一段 PCM 音频（16kHz 16bit mono）"""
        if not self._running or not audio_chunk:
            return
        with self._lock:
            if len(audio_chunk) > self._max_buffer_bytes:
                # 单包超过 60s 上限时仅保留尾部上限字节（按 2 字节采样对齐）
                keep = self._max_buffer_bytes & ~1
                audio_chunk = audio_chunk[-keep:] if keep > 0 else b""
                if not audio_chunk:
                    return
                self._buffer.clear()
                self._buffer_bytes = 0
            self._buffer.append(audio_chunk)
            self._buffer_bytes += len(audio_chunk)
            while self._buffer_bytes > self._max_buffer_bytes and len(self._buffer) > 1:
                dropped = self._buffer.pop(0)
                self._buffer_bytes -= len(dropped)
            elapsed = time.monotonic() - self._last_partial_time

        if elapsed >= self.SEGMENT_INTERVAL:
            self._do_partial()

# @link:block FnModulesDesktopPetVoiceStreamingAsrFinalize_caf792 = Structure
    def finalize(self) -> Optional[str]:
        """用户停止说话，做最终转写并清空本段缓冲"""
        with self._lock:
            audio_data = self._get_buffered_locked()
            self._buffer.clear()
            self._buffer_bytes = 0
            if audio_data:
                self._last_final_pcm = audio_data
            epoch = self._epoch
        text = self._transcribe_chunk(audio_data)
        if text:
            with self._lock:
                stale = (epoch != self._epoch)
            if stale:
                return None
            if self._on_final:
                self._on_final(text)
            return text
        return None

# @link:block FnModulesDesktopPetVoiceStreamingAsrDoPartial_bad076 = Structure
    def _do_partial(self):
        with self._lock:
            self._last_partial_time = time.monotonic()
            audio_data = self._get_buffered_locked()
            epoch = self._epoch
        text = self._transcribe_chunk(audio_data)
        if text and self._on_partial:
            with self._lock:
                stale = (epoch != self._epoch)
            if not stale:
                self._on_partial(text)

# @link:block FnModulesDesktopPetVoiceStreamingAsrGetBuffered_82b560 = Structure
    def _get_buffered(self) -> bytes:
        with self._lock:
            return self._get_buffered_locked()

# @link:block FnModulesDesktopPetVoiceStreamingAsrGetBufferedLocked_c2e13f = Structure
    def _get_buffered_locked(self) -> bytes:
        return b"".join(self._buffer)

# @link:block FnModulesDesktopPetVoiceStreamingAsrTranscribeChunk_e75ce3 = Structure
    def _transcribe_chunk(self, audio_data: bytes) -> Optional[str]:
        if not audio_data:
            return None
        try:
            wav_buf = self._pcm_to_wav(audio_data, sample_rate=self._sample_rate)
            return self._transcribe_wav(wav_buf)
        except Exception as e:
            logger.warning(f"ASR 转写失败: {e}")
            return None

# @link:block FnModulesDesktopPetVoiceStreamingAsrTranscribeWav_64c5f4 = Structure
    def _transcribe_wav(self, wav_data: bytes) -> Optional[str]:
        """WAV → 文本（复用带缓存的 ASR，避免每次重新 load_model）"""
        try:
            import io
            import wave
            with wave.open(io.BytesIO(wav_data), "rb") as wf:
                pcm = wf.readframes(wf.getnframes())
            from modules.desktop_pet.voice.asr import transcribe_pcm
            return transcribe_pcm(pcm, sample_rate=self._sample_rate, language=self._language)
        except Exception as e:
            logger.warning(f"WAV 转写失败: {e}")
            return None

# @link:block FnModulesDesktopPetVoiceStreamingAsrPcmToWav_6f3874 = Structure
    @staticmethod
    def _pcm_to_wav(pcm_data: bytes, sample_rate: int = 16000) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_data)
        return buf.getvalue()
