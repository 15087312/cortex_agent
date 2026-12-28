"""后端常驻麦克风监听 — pyaudio 采集 → VAD 断句 → ASR

设计要点（替代「浏览器拿麦克风」的方案）：
- 后端直接读本机麦克风，桌宠窗口/网页都不用开麦，也不会因为 QWebEngine
  权限拒绝而静默失败
- 能量 VAD（自适应噪声底）+ 静音断句：Silero 需要从 GitHub 拉模型，
  离线环境下不可用，这里用纯 numpy 实现，保证任何机器都能跑
- 断句后的音频交给单线程 ASR worker，音频采集线程永不阻塞
- 检测到人声立即回调 on_speech_start（打断正在播放的 TTS）
"""
import queue
import threading
import time
from typing import Callable, Optional, Any

from utils.logger import setup_logger

logger = setup_logger("pet_mic_listener")


class _SoundDeviceStream:
    """sounddevice.RawInputStream 适配层（无 PyAudio 环境下兼容 read/stop_stream/close 接口）。"""

    def __init__(self, stream):
        self._stream = stream

    def read(self, frames: int, exception_on_overflow: bool = False) -> bytes:
        data, _overflow = self._stream.read(frames)
        return bytes(data)

    def stop_stream(self) -> None:
        self._stream.stop()

    def close(self) -> None:
        self._stream.close()


class BackendMicListener:
    """后端常驻麦克风监听

    回调（都在采集/识别线程里调用，调用方自行切线程）：
    - on_utterance(text): 一句话识别完成
    - on_speech_start(): 检测到人声（用于打断 TTS 播放）
    """

    FRAME_MS = 30            # 每帧 30ms，能量 VAD 的常见帧长
    PREROLL_MS = 300         # 断句保留的语音前导，避免吃掉第一个字
    ONSET_FRAMES = 3         # 连续 3 帧（90ms）才算真正开口，滤掉点击/喷嚏
    MIN_VOICED_FRAMES = 8    # 一段话至少 240ms 有声，否则丢弃（滤掉噪音气泡）
    NOISE_EMA = 0.05         # 噪声底跟踪系数（仅非语音帧更新，~0.6s 收敛）

# @link:block FnModulesDesktopPetVoiceMicListenerInit_374425 = Structure
    def __init__(
        self,
        on_utterance: Callable[[str], None],
        on_speech_start: Optional[Callable[[], None]] = None,
        sample_rate: int = 16000,
        energy_threshold: Optional[float] = None,
        silence_duration: Optional[float] = None,
        max_utterance_seconds: Optional[float] = None,
        language: Optional[str] = None,
        input_device: Optional[int] = None,
        calibration_ms: Optional[float] = None,
        is_tts_playing: Optional[Callable[[], bool]] = None,
        tts_cooldown_s: float = 0.4,
        on_utterance_with_vp: Optional[Callable[[str, dict], None]] = None,
    ):
        import math

        def _finite_float(val, default: float, min_val: float, max_val: Optional[float] = None) -> float:
            if isinstance(val, bool) or val is None:
                return default
            try:
                num = float(val)
            except (TypeError, ValueError, OverflowError):
                return default
            if not math.isfinite(num):
                return default
            num = max(min_val, num)
            if max_val is not None:
                num = min(max_val, num)
            return num

        self._on_utterance = on_utterance
        self._on_utterance_with_vp = on_utterance_with_vp
        self._on_speech_start = on_speech_start
        self._is_tts_playing = is_tts_playing
        self._tts_cooldown_s = _finite_float(tts_cooldown_s, 0.4, 0.0, 30.0)
        self._tts_ended_at = 0.0
        self._was_tts_playing = False
        self._sample_rate = max(1000, int(sample_rate))
        self._frame = max(1, int(self._sample_rate * self.FRAME_MS / 1000))
        self._language = language
        self._input_device = input_device

        try:
            from config.settings import settings
            raw_energy = energy_threshold if energy_threshold is not None else getattr(settings, "PERCEPTION_VOICE_ENERGY_THRESHOLD", 300)
            raw_silence = silence_duration if silence_duration is not None else getattr(settings, "PERCEPTION_VOICE_SILENCE_DURATION", 0.8)
            raw_max_utt = max_utterance_seconds if max_utterance_seconds is not None else getattr(settings, "PERCEPTION_VOICE_MAX_DURATION", 60)
        except (ImportError, TypeError, ValueError, KeyError, AttributeError):
            raw_energy = energy_threshold
            raw_silence = silence_duration
            raw_max_utt = max_utterance_seconds

        self._energy_threshold = _finite_float(raw_energy, 300.0, 1.0, 32768.0)
        self._silence_duration = _finite_float(raw_silence, 0.8, 0.05, 30.0)
        self._max_utterance = _finite_float(raw_max_utt, 60.0, 0.1, 300.0)

        self._running = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._asr_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=8)
        self._asr_thread: Optional[threading.Thread] = None
        self._stream: Optional[Any] = None
        self._pa = None
        self._lock = threading.Lock()
        self._state = "idle"           # idle / listening / transcribing
        self.last_error: str = ""
        # 自适应噪声底（int16 RMS）：第一帧作为初值，之后只由非语音帧缓慢跟踪。
        # 固定能量阈值（默认 300）在真实环境下几乎总是低于环境噪声
        # （实测本机环境 RMS 中位数 ~375），会导致「一直在听」的假触发。
        self._noise_floor = 0.0
        # 启动后先静默采样一小段环境音（中位数）作为噪声底，避免开局阈值偏低
        self._calibration_frames = int(max(0.0, float(calibration_ms if calibration_ms is not None else 700)) / self.FRAME_MS)
        self._calib_rms: list = []
        self._heard_anything = False   # 本次 start 后是否识别到过文字（测试/排查用）
        self.last_rejected_reason: str = ""
        self.last_rejected_time: float = 0.0
        self.last_similarity: float = 0.0
        self.last_transcript: str = ""
        self.last_transcript_time: float = 0.0
        self.last_asr_empty_time: float = 0.0

    # ── 属性 ──

# @link:block FnModulesDesktopPetVoiceMicListenerRunning_e94e0c = Structure
    @property
    def running(self) -> bool:
        return self._running

# @link:block FnModulesDesktopPetVoiceMicListenerState_d31c90 = Structure
    @property
    def state(self) -> str:
        return self._state

# @link:block FnModulesDesktopPetVoiceMicListenerStatus_7417a1 = Structure
    def status(self) -> dict:
        asr_backend = "unknown"
        try:
            from modules.desktop_pet.voice.asr import active_asr_backend

            asr_backend = active_asr_backend()
        except (ImportError, RuntimeError) as _exc:
            logger.debug("[status] 查询当前 ASR 后端失败: %s", _exc)
        with self._lock:
            return {
                "running": self._running,
                "state": self._state,
                "asr_backend": asr_backend,
                "last_error": self.last_error,
                "last_rejected_reason": self.last_rejected_reason,
                "last_rejected_time": self.last_rejected_time,
                "last_similarity": round(float(self.last_similarity or 0.0), 4),
                "last_transcript": self.last_transcript,
                "last_transcript_time": self.last_transcript_time,
                "last_asr_empty_time": self.last_asr_empty_time,
                "energy_threshold": round(self._threshold(), 1),
                "noise_floor": round(self._noise_floor, 1),
                "calibrating": len(self._calib_rms) > 0 and self._noise_floor <= 0,
                "silence_duration": self._silence_duration,
                "heard_anything": self._heard_anything,
            }

    # ── 生命周期 ──

# @link:block FnModulesDesktopPetVoiceMicListenerStart_6e3be7 = Structure
    def start(self) -> bool:
        """打开麦克风并开始监听；失败返回 False（原因见 last_error）"""
        with self._lock:
            if self._running:
                return True
            pa = None
            stream = None
            try:
                import pyaudio
            except ImportError:
                pyaudio = None
            if pyaudio is not None:
                try:
                    pa = pyaudio.PyAudio()
                    stream = pa.open(
                        format=pyaudio.paInt16,
                        channels=1,
                        rate=self._sample_rate,
                        input=True,
                        frames_per_buffer=self._frame,
                        input_device_index=self._input_device,
                    )
                except Exception as e:
                    self.last_error = f"麦克风打开失败: {e}"
                    logger.warning(self.last_error)
                    if pa is not None:
                        try:
                            pa.terminate()
                        except (OSError, RuntimeError) as _exc:
                            logger.debug("[start] 释放 PyAudio 句柄失败: %s", _exc)
                    return False
            else:
                try:
                    import sounddevice as sd
                    raw_sd = sd.RawInputStream(
                        samplerate=self._sample_rate,
                        blocksize=self._frame,
                        device=self._input_device,
                        channels=1,
                        dtype="int16",
                    )
                    raw_sd.start()
                    stream = _SoundDeviceStream(raw_sd)
                except ImportError:
                    self.last_error = "pyaudio / sounddevice 均未安装（pip install sounddevice 或 pyaudio）"
                    logger.warning(self.last_error)
                    return False
                except Exception as e:
                    self.last_error = f"麦克风打开失败: {e}"
                    logger.warning(self.last_error)
                    return False

            self._pa = pa
            self._stream = stream
            self._stop_event.clear()
            self._running = True
            self._state = "idle"
            self.last_error = ""
            self._heard_anything = False
            self._noise_floor = 0.0
            self._calib_rms = []
            self._thread = threading.Thread(target=self._capture_loop, name="pet-mic", daemon=True)
            self._thread.start()
            self._asr_thread = threading.Thread(target=self._asr_loop, name="pet-mic-asr", daemon=True)
            self._asr_thread.start()
            logger.info(
                f"麦克风监听已启动: {self._sample_rate}Hz "
                f"能量阈值={self._energy_threshold:.0f} 静音断句={self._silence_duration}s"
            )
            return True

# @link:block FnModulesDesktopPetVoiceMicListenerStop_cf1714 = Structure
    def stop(self) -> None:
        with self._lock:
            if not self._running:
                return
            self._running = False
            self._stop_event.set()
            thread, self._thread = self._thread, None
            asr_thread, self._asr_thread = self._asr_thread, None
            stream, self._stream = self._stream, None
            pa, self._pa = self._pa, None
        # 顺序很重要（实测 macOS）：先等采集线程自己退出，再关流/pyaudio。
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        if thread is not None and thread.is_alive():
            try:
                if stream is not None:
                    stream.stop_stream()
            except Exception as e:
                logger.debug(f"停止麦克风流失败: {e}")
            thread.join(timeout=1.0)
        if thread is None or not thread.is_alive():
            try:
                if stream is not None:
                    stream.close()
            except (OSError, RuntimeError, AttributeError, ValueError) as e:
                logger.debug(f"关闭麦克风流失败: {e}")
            try:
                if pa is not None:
                    pa.terminate()
            except (OSError, RuntimeError) as _exc:
                logger.debug("[stop] 终止 PyAudio 失败: %s", _exc)
        else:
            logger.warning("麦克风采集线程未在 2s 内退出，跳过关闭设备以免崩溃")
        # 排空队列后依靠 _stop_event 让 _asr_thread 及时退出（避免满队列丢哨兵）
        while True:
            try:
                self._asr_queue.get_nowait()
            except queue.Empty:
                break
        if asr_thread is not None and asr_thread.is_alive():
            asr_thread.join(timeout=2.0)
        with self._lock:
            self._state = "idle"
        logger.info("麦克风监听已停止")

    # ── 采集线程 ──

# @link:block FnModulesDesktopPetVoiceMicListenerRms_b07535 = Structure
    def _rms(self, data: bytes) -> float:
        try:
            import numpy as np
            aligned_len = len(data) & ~1
            if aligned_len <= 0:
                return 0.0
            arr = np.frombuffer(data[:aligned_len], dtype=np.int16)
            if arr.size == 0:
                return 0.0
            return float(np.sqrt(np.mean(arr.astype(np.float64) ** 2)))
        except (ArithmeticError, ValueError, TypeError):
            return 0.0

# @link:block FnModulesDesktopPetVoiceMicListenerThreshold_836d9a = Structure
    def _threshold(self) -> float:
        # 自适应：噪声底 ×2.2 与配置下限取大者，既能安静房间灵敏，
        # 也不至于把风扇/键盘当成人声（上限 8000 防开局就有人说话时锁死）
        if self._noise_floor <= 0:
            return self._energy_threshold
        return max(self._energy_threshold, min(self._noise_floor * 2.2, 8000.0))

# @link:block FnModulesDesktopPetVoiceMicListenerCaptureLoop_7e6e89 = Structure
    def _capture_loop(self) -> None:
        frame_bytes = self._frame * 2
        preroll_frames = max(1, int(self.PREROLL_MS / self.FRAME_MS))
        preroll: list = []
        utterance: list = []
        speaking = False
        voice_run = 0          # 连续有声帧数（起音去抖）
        voiced_frames = 0      # 本段语音的有声帧数（最短语音长度）
        last_voice_at = 0.0
        started_at = 0.0

        while self._running:
            # 本地取一次引用：stop() 会把 _stream 置 None，直接 self._stream.read
            # 会在关麦瞬间 AttributeError（或踩到已释放的 PortAudio 对象）
            stream = self._stream
            if stream is None:
                break
            try:
                data = stream.read(self._frame, exception_on_overflow=False)
            except (OSError, UnicodeError, ValueError, TypeError) as e:
                if self._running:
                    logger.warning(f"读取麦克风失败，本帧音频丢弃: {e}")
                    time.sleep(0.1)
                continue
            if not data:
                continue
            if len(data) < frame_bytes:
                data = data.ljust(frame_bytes, b"\x00")

            tts_now = False
            if self._is_tts_playing is not None:
                try:
                    tts_now = bool(self._is_tts_playing())
                except Exception:
                    tts_now = False
            if tts_now:
                self._was_tts_playing = True
            elif self._was_tts_playing:
                self._was_tts_playing = False
                self._tts_ended_at = time.monotonic()

            rms = self._rms(data)
            # 启动校准：前 N 帧不管响度都当环境音，取中位数作噪声底
            if self._noise_floor <= 0:
                if self._calibration_frames > 0:
                    self._calib_rms.append(rms)
                    if len(self._calib_rms) >= self._calibration_frames:
                        ordered = sorted(self._calib_rms)
                        self._noise_floor = max(ordered[len(ordered) // 2], 1.0)
                        self._calib_rms = []
                    continue
                self._noise_floor = max(rms, 1.0)
            thr = self._threshold()
            # TTS 播报期间不再无条件丢弃麦克风帧：抬高起音阈值抑制外放回声，
            # 让足够清晰的人声进入声纹校验，确认为主人后即可实时打断 TTS（barge-in）。
            if tts_now:
                thr = max(thr * 2.0, self._energy_threshold * 1.8)
            elif not speaking and self._tts_ended_at > 0 and (time.monotonic() - self._tts_ended_at) < self._tts_cooldown_s:
                thr = max(thr * 1.5, self._energy_threshold * 1.4)
            voice = rms >= thr

            if not speaking:
                # 未在说话：维护前导缓冲 + 跟踪噪声底
                preroll.append(data)
                if len(preroll) > preroll_frames:
                    preroll.pop(0)
                if voice:
                    voice_run += 1
                else:
                    voice_run = 0
                    # 下限 1.0：长时间绝对安静时 EMA 会一路衰减到次正规数（甚至 0），
                    # 阈值随之退回配置下限，反而更容易误触发
                    self._noise_floor = max(
                        1.0,
                        (1 - self.NOISE_EMA) * self._noise_floor + self.NOISE_EMA * rms,
                    )
                if voice_run >= self.ONSET_FRAMES:
                    speaking = True
                    voice_run = 0
                    voiced_frames = 0
                    started_at = time.monotonic()
                    last_voice_at = started_at
                    utterance = list(preroll)
                    preroll = []
                    # 仅进入候选说话状态，不立即打断 TTS；待声纹确认为主人后再打断
                    self._state = "listening"
                continue

            # 正在说话
            utterance.append(data)
            if voice:
                voiced_frames += 1
            now = time.monotonic()
            if voice:
                last_voice_at = now
            silence = now - last_voice_at
            too_long = (now - started_at) >= self._max_utterance
            if silence >= self._silence_duration or too_long:
                speaking = False
                voice_run = 0
                pcm = b"".join(utterance)
                utterance = []
                self._state = "idle"
                if voiced_frames < self.MIN_VOICED_FRAMES:
                    logger.debug(
                        f"丢弃过短语音段（{voiced_frames} 帧有声 < {self.MIN_VOICED_FRAMES}）"
                    )
                    continue
                try:
                    self._asr_queue.put_nowait(pcm)
                except queue.Full:
                    logger.warning("语音识别队列已满，丢弃这一段音频")

    # ── 识别线程 ──

# @link:block FnModulesDesktopPetVoiceMicListenerAsrLoop_343dde = Structure
    def _asr_loop(self) -> None:
        from modules.desktop_pet.voice.asr import transcribe_pcm
        from infra.voiceprint_gate import evaluate_voiceprint

        while not self._stop_event.is_set():
            try:
                pcm = self._asr_queue.get(timeout=0.2)
            except queue.Empty:
                if not self._running:
                    break
                continue
            if not pcm or self._stop_event.is_set():
                break
            self._state = "transcribing"
            try:
                # 门控前移到 ASR 之前：先验主人声纹，非主人直接丢弃，不产生文本也不打断 TTS
                vp = evaluate_voiceprint(
                    pcm,
                    mode="always_on",
                    owner_required=True,
                    sample_rate=self._sample_rate,
                    is_raw_pcm=True,
                )
                if not vp.get("allowed"):
                    self.last_rejected_reason = str(vp.get("reason") or "not_owner")
                    self.last_rejected_time = time.time()
                    self.last_similarity = float(vp.get("similarity") or 0.0)
                    logger.debug(
                        f"常开麦克风丢弃非主人音频 (reason={self.last_rejected_reason}, "
                        f"sim={vp.get('similarity', 0.0):.3f})"
                    )
                    continue

                self.last_rejected_reason = ""
                self.last_similarity = float(vp.get("similarity") or 0.0)

                # 确认为主人后立即打断正在播放的 TTS
                if self._on_speech_start:
                    try:
                        self._on_speech_start()
                    except Exception as e:
                        logger.warning(f"on_speech_start 回调失败，TTS 打断可能失效: {e}")

                text = transcribe_pcm(
                    pcm,
                    sample_rate=self._sample_rate,
                    language=self._language,
                )
            except Exception as e:
                self.last_error = f"语音识别异常: {e}"
                logger.warning(f"语音识别异常，本段语音丢弃: {e}")
                text = None
            finally:
                self._state = "idle"
            if text:
                self._heard_anything = True
                self.last_error = ""
                self.last_transcript = text
                self.last_transcript_time = time.time()
                label = "主人" if vp.get("is_owner") else "开放模式"
                logger.info(f"麦克风识别({label}): {text[:80]}")
                try:
                    if self._on_utterance_with_vp is not None:
                        self._on_utterance_with_vp(text, vp)
                    else:
                        self._on_utterance(text)
                except Exception as e:
                    # 已经打印"麦克风识别"，但识别结果没进对话 → 必须告警
                    logger.warning(f"on_utterance 回调失败，本段语音丢弃: {e}", exc_info=True)
            else:
                self.last_asr_empty_time = time.time()
