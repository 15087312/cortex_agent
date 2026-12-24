"""Silero VAD — ML 语音活动检测

比 energy threshold 准确得多，能区分人声和键盘/风扇等噪声。
模型 ~2MB，首次调用 torch.hub.load 时自动下载。
"""
import threading
from typing import Optional

import numpy as np

from utils.logger import setup_logger

logger = setup_logger("pet_vad")


class SileroVAD:
    """Silero VAD 封装：16kHz 16bit mono PCM → 语音概率

    线程安全：内部锁保护模型推理（torch 模型非线程安全）。
    """

# @link:block FnModulesDesktopPetVoiceVadInit_c103f5 = Structure
    def __init__(self, threshold: float = 0.5, sample_rate: int = 16000):
        self._threshold = threshold
        self._sample_rate = sample_rate
        self._model = None
        self._utils = None
        self._lock = threading.Lock()
        self._loaded = False
        self._load_error: Optional[str] = None

# @link:block FnModulesDesktopPetVoiceVadEnsureLoaded_91dc3f = Structure
    def _ensure_loaded(self) -> bool:
        if self._loaded:
            return True
        if self._load_error:
            return False
        with self._lock:
            if self._loaded:
                return True
            if self._load_error:
                return False
            try:
                import torch
                model, utils = torch.hub.load(
                    repo_or_dir="snakers4/silero-vad",
                    model="silero_vad",
                    trust_repo=True,
                )
                self._model = model
                self._utils = utils
                self._loaded = True
                logger.info("Silero VAD 模型加载完成")
                return True
            except Exception as e:
                self._load_error = str(e)
                logger.warning(f"Silero VAD 加载失败: {e}")
                return False

# @link:block FnModulesDesktopPetVoiceVadEnergyFallback_4f81d2 = Structure
    def _energy_is_speech(self, audio_chunk: bytes) -> bool:
        """Silero 不可用（离线/torch.hub 失败）时的能量 VAD 兜底。

        与 BackendMicListener 的能量门控同源：按 RMS 判断，不依赖任何网络模型，
        保证全双工管线在离线环境仍可用（原先永久静默 = 功能为零）。
        """
        if not audio_chunk:
            return False
        aligned_len = len(audio_chunk) & ~1
        if aligned_len <= 0:
            return False
        try:
            audio_np = np.frombuffer(audio_chunk[:aligned_len], dtype=np.int16).astype(np.float32) / 32768.0
            if audio_np.size == 0:
                return False
            rms = float(np.sqrt(np.mean(audio_np ** 2)))
            # threshold 0.5 → 约 -46dB RMS；低于该值视为静音
            gate = max(0.004, self._threshold * 0.02)
            return rms >= gate
        except Exception as e:
            logger.debug(f"能量 VAD 判定失败: {e}")
            return False

# @link:block FnModulesDesktopPetVoiceVadIsSpeech_068761 = Structure
    def is_speech(self, audio_chunk: bytes) -> bool:
        """判断音频块是否包含人声

        Args:
            audio_chunk: 16kHz 16bit mono PCM 字节（512 samples = 32ms）
        """
        if not self._ensure_loaded():
            return self._energy_is_speech(audio_chunk)  # 模型加载失败 → 能量门控兜底
        model = self._model
        if model is None:
            return False
        aligned_len = len(audio_chunk) & ~1 if audio_chunk else 0
        if aligned_len <= 0:
            return False
        try:
            import torch
            audio_np = np.frombuffer(audio_chunk[:aligned_len], dtype=np.int16).astype(np.float32) / 32768.0
            tensor = torch.from_numpy(audio_np)
            with self._lock:
                confidence = model(tensor, self._sample_rate).item()
            return confidence >= self._threshold
        except Exception as e:
            logger.warning(f"VAD 推理失败，本帧改用能量门控: {e}")
            return self._energy_is_speech(audio_chunk)

# @link:block FnModulesDesktopPetVoiceVadThreshold_ad573b = Structure
    @property
    def threshold(self) -> float:
        return self._threshold

# @link:block FnModulesDesktopPetVoiceVadThreshold_098094 = Structure
    @threshold.setter
    def threshold(self, value: float):
        import math
        if isinstance(value, bool):
            return
        try:
            num = float(value)
        except (TypeError, ValueError, OverflowError):
            return
        if not math.isfinite(num):
            return
        self._threshold = max(0.0, min(1.0, num))
