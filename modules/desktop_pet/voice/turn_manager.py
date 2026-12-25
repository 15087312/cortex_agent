"""语音轮次状态机 — 管理全双工语音的对话轮次

状态转换：
  IDLE → LISTENING（VAD 检测到语音）
  LISTENING → THINKING（静音结束，ASR 完成）
  THINKING → SPEAKING（PetEngine 回复，TTS 开始播放）
  SPEAKING → IDLE（TTS 播放完成）
  SPEAKING → LISTENING（用户打断，VAD 再次检测到语音）
"""
import enum
import threading
import time
from typing import Callable, Optional

from utils.logger import setup_logger

logger = setup_logger("pet_turn_manager")


class VoiceState(enum.Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"


class TurnManager:
    """语音轮次管理器

    on_state_change: 状态变化回调（通知前端更新 UI）
    on_interrupt: 用户打断 TTS 播放时的回调
    """

# @link:block FnModulesDesktopPetVoiceTurnManagerInit_15ae5d = Structure
    def __init__(
        self,
        silence_duration: float = 0.8,
        on_state_change: Optional[Callable[[VoiceState], None]] = None,
        on_interrupt: Optional[Callable[[], None]] = None,
    ):
        import math
        try:
            dur = float(silence_duration) if not isinstance(silence_duration, bool) else 0.8
        except (TypeError, ValueError, OverflowError):
            dur = 0.8
        self._silence_duration = dur if (math.isfinite(dur) and dur >= 0.0) else 0.8
        self._on_state_change = on_state_change
        self._on_interrupt = on_interrupt

        self._state = VoiceState.IDLE
        self._lock = threading.Lock()
        self._speech_start_time = 0.0
        self._last_speech_time = 0.0
        self._last_speech_wall_recorded = 0.0
        self._last_speech_mono = 0.0
        self._state_entered_at = time.monotonic()
        self._thinking_timeout_s = 30.0
        self._speaking_timeout_s = 60.0

# @link:block FnModulesDesktopPetVoiceTurnManagerState_687e77 = Structure
    @property
    def state(self) -> VoiceState:
        with self._lock:
            return self._state

# @link:block FnModulesDesktopPetVoiceTurnManagerSetState_0c8301 = Structure
    def _set_state(self, new_state: VoiceState):
        with self._lock:
            old = self._state
            if old == new_state:
                return
            self._state = new_state
            self._state_entered_at = time.monotonic()
        logger.debug(f"语音状态: {old.value} → {new_state.value}")
        if self._on_state_change:
            try:
                self._on_state_change(new_state)
            except Exception as e:
                logger.warning(f"语音状态回调失败，前端状态可能不同步: {e}")

# @link:block FnModulesDesktopPetVoiceTurnManagerOnSpeechStart_fe563a = Structure
    def on_speech_start(self):
        """VAD 检测到语音开始（含 THINKING/SPEAKING 看门狗超时自恢复）。"""
        now_m = time.monotonic()
        now_w = time.time()
        with self._lock:
            current = self._state
            elapsed_in_state = now_m - self._state_entered_at
            self._speech_start_time = now_w
            self._last_speech_time = now_w
            self._last_speech_wall_recorded = now_w
            self._last_speech_mono = now_m

        if current == VoiceState.THINKING and elapsed_in_state >= self._thinking_timeout_s:
            logger.warning("TurnManager THINKING 超时 (%.1fs)，自动复位", elapsed_in_state)
            self._set_state(VoiceState.IDLE)
        elif current == VoiceState.SPEAKING and elapsed_in_state >= self._speaking_timeout_s:
            logger.warning("TurnManager SPEAKING 超时 (%.1fs)，自动复位", elapsed_in_state)
            self._set_state(VoiceState.IDLE)
        elif current == VoiceState.SPEAKING:
            if self._on_interrupt:
                try:
                    self._on_interrupt()
                except Exception as e:
                    logger.warning(f"用户打断回调失败: {e}")
            logger.info("用户打断 TTS")

        self._set_state(VoiceState.LISTENING)

# @link:block FnModulesDesktopPetVoiceTurnManagerOnSpeechChunk_b47b30 = Structure
    def on_speech_chunk(self):
        """持续收到语音 chunk（更新最后语音时间）"""
        now_m = time.monotonic()
        now_w = time.time()
        with self._lock:
            self._last_speech_time = now_w
            self._last_speech_wall_recorded = now_w
            self._last_speech_mono = now_m

# @link:block FnModulesDesktopPetVoiceTurnManagerCheckSilence_2a9426 = Structure
    def check_silence(self) -> bool:
        """检查是否已静音超过 silence_duration

        返回 True 表示用户已说完，应触发 final ASR。
        """
        with self._lock:
            if self._state != VoiceState.LISTENING:
                return False
            if self._last_speech_time == self._last_speech_wall_recorded and self._last_speech_mono > 0.0:
                elapsed = time.monotonic() - self._last_speech_mono
            else:
                elapsed = time.time() - self._last_speech_time
        return elapsed >= self._silence_duration

# @link:block FnModulesDesktopPetVoiceTurnManagerOnThinkingStart_9edb20 = Structure
    def on_thinking_start(self):
        """开始调用 PetEngine"""
        self._set_state(VoiceState.THINKING)

# @link:block FnModulesDesktopPetVoiceTurnManagerOnThinkingEnd_8da5f4 = Structure
    def on_thinking_end(self):
        """PetEngine 回复完成，开始 TTS"""
        self._set_state(VoiceState.SPEAKING)

# @link:block FnModulesDesktopPetVoiceTurnManagerOnSpeakingEnd_729940 = Structure
    def on_speaking_end(self):
        """TTS 播放完成"""
        self._set_state(VoiceState.IDLE)

# @link:block FnModulesDesktopPetVoiceTurnManagerReset_9471be = Structure
    def reset(self):
        """原子重置计时器与状态为 IDLE（再触发回调）。"""
        cb = None
        with self._lock:
            old = self._state
            self._speech_start_time = 0.0
            self._last_speech_time = 0.0
            self._last_speech_wall_recorded = 0.0
            self._last_speech_mono = 0.0
            self._state = VoiceState.IDLE
            self._state_entered_at = time.monotonic()
            if old != VoiceState.IDLE:
                cb = self._on_state_change
        if cb:
            try:
                cb(VoiceState.IDLE)
            except Exception as e:
                logger.warning(f"语音状态回调失败，前端状态可能不同步: {e}")
