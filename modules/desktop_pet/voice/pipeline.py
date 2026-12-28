"""全双工语音管线 — VAD → ASR → PetEngine → TTS

前端通过 WebSocket 发送 PCM 音频，本管线：
1. Silero VAD 检测语音开始/结束
2. StreamingASR 累积转写（partial + final）
3. TurnManager 管理轮次状态
4. 发布 SPEECH_DETECTED 事件（与现有 PetEngine 完全兼容）
5. TTS 合成后通知前端播放

向后兼容：PERCEPTION_VOICE_REALTIME=false 时不创建此管线，
使用现有 VoiceDetector（半双工）。
"""
import os
import threading
from typing import Any, Callable, Optional

from modules.desktop_pet.voice.vad import SileroVAD
from modules.desktop_pet.voice.streaming_asr import StreamingASR
from modules.desktop_pet.voice.turn_manager import TurnManager, VoiceState
from utils.logger import setup_logger

logger = setup_logger("pet_voice_pipeline")

# 当前活跃的实时语音管线（通常每条 WS 连接一个）。
# PetEngine 在回复/TTS 时通过下面的模块级函数通知，避免它持有具体连接对象。
_active_pipelines = set()
_active_lock = threading.Lock()
# 触发当前回复轮次的那条连接：多连接时只把 TTS/状态推给它，避免串音。
_current_pipeline = None


# @link:block FnModulesDesktopPetVoicePipelineNotifyTargets_5a21c8 = Structure
def _notify_targets():
    with _active_lock:
        if _current_pipeline is not None and _current_pipeline in _active_pipelines:
            return [_current_pipeline]
        return list(_active_pipelines)


# @link:block FnModulesDesktopPetVoicePipelineHasActive_9d3f27 = Structure
def has_active_pipeline() -> bool:
    """是否存在活跃的实时语音连接（PetEngine 据此避免本地+浏览器双播放）"""
    with _active_lock:
        return bool(_active_pipelines)


def apply_skydive_voice_profile(voice_bridge: Any) -> int:
    """P0-06：Skydive 2.0 活跃时向所有在线实时语音管线注入低延迟 ASR/VAD 参数。"""
    with _active_lock:
        targets = list(_active_pipelines)
    for p in targets:
        try:
            voice_bridge.apply_low_latency_profile(p)
        except Exception as e:
            logger.debug(f"[voice] 注入 Skydive 低延迟参数失败: {e}")
    return len(targets)


def restore_skydive_voice_profile() -> int:
    """P0-06：Skydive 2.0 停止后恢复所有实时语音管线的默认参数。"""
    from modules.desktop_pet.skydive_runtime.voice_bridge import SkydiveVoiceBridge

    with _active_lock:
        targets = list(_active_pipelines)
    for p in targets:
        try:
            SkydiveVoiceBridge.restore_default_profile(p)
        except (AttributeError, RuntimeError, ValueError) as _exc:
            logger.debug("[restore_skydive_voice_profile] 恢复默认语音配置失败: %s", _exc)
    return len(targets)


def _get_active_skydive_orchestrator() -> Any:
    try:
        from modules.desktop_pet.skydive_runtime.session import get_session_manager

        return get_session_manager().active_orchestrator
    except Exception:
        return None


# @link:block FnModulesDesktopPetVoicePipelineNormalizeAudioUrl_1c8b64 = Structure
def _normalize_audio_url(value: Any) -> Any:
    """把本地音频文件路径转为 /audio/<basename> URL（静态挂载点见 api/main.py）。"""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text.startswith(("http://", "https://")):
        return text
    if text.startswith("/audio/"):
        rel = text[len("/audio/"):]
        base = os.path.basename(rel.replace("\\", "/"))
        if not base or base in (".", ".."):
            return ""
        return "/audio/" + base
    if text.startswith("/") or text.lower().endswith((".wav", ".mp3", ".ogg", ".m4a")):
        base = os.path.basename(text.replace("\\", "/"))
        if not base or base in (".", ".."):
            return ""
        return "/audio/" + base
    return text


def notify_reply_started() -> None:
    """回复开始：THINKING → SPEAKING（由 PetEngine 在产出回复时调用）"""
    for p in _notify_targets():
        try:
            p.on_reply_started()
        except Exception as e:
            logger.warning(f"[voice] reply_started 通知失败: {e}")


def notify_tts_ready(audio_url: str) -> None:
    """TTS 就绪：把 URL 推送给前端播放（本地路径转成 /audio/ URL，启用鉴权时附短期签名）"""
    from infra.local_session import sign_audio_url
    audio_url = sign_audio_url(_normalize_audio_url(audio_url))
    for p in _notify_targets():
        try:
            p.notify_tts_ready(audio_url)
        except Exception as e:
            logger.warning(f"[voice] tts_ready 通知失败: {e}")


def notify_tts_finished() -> None:
    """TTS 播放结束（或无需播报）：当前轮次管线回到 IDLE，并清空轮次归属"""
    global _current_pipeline
    for p in _notify_targets():
        try:
            p.notify_tts_finished()
        except Exception as e:
            # 通知失败会让状态机停在 SPEAKING，后续语音轮次无法开始
            logger.warning(f"[voice] tts_finished 通知失败，状态机可能卡住: {e}")
    with _active_lock:
        _current_pipeline = None


def notify_skydive_turn_idle() -> None:
    """Skydive 单步/待审批/拦截完成后（未进入 TTS 播报时），将仍停在 THINKING 的管线安全归回 IDLE。"""
    for p in _notify_targets():
        try:
            if p.state == VoiceState.THINKING:
                p._turn_manager.reset()
        except (AttributeError, RuntimeError) as _exc:
            logger.debug("[notify_skydive_turn_idle] 重置语音轮次状态失败: %s", _exc)


class RealtimeVoicePipeline:
    """实时语音管线

    接收前端 WebSocket 发来的 PCM chunk，经过 VAD → ASR → PetEngine → TTS。
    内部发布 SPEECH_DETECTED 事件，PetEngine 无需改动。
    """

# @link:block FnModulesDesktopPetVoicePipelineInit_de1ff9 = Structure
    def __init__(
        self,
        sample_rate: int = 16000,
        language: str = "zh",
        vad_threshold: float = 0.5,
        silence_duration: float = 0.8,
    ):
        self._sample_rate = max(1, int(sample_rate))
        self._language = language

        self._turn_manager = TurnManager(
            silence_duration=silence_duration,
            on_state_change=self._on_state_change,
            on_interrupt=self._on_interrupt,
        )
        self._vad = SileroVAD(threshold=vad_threshold, sample_rate=self._sample_rate)
        self._asr = StreamingASR(
            sample_rate=self._sample_rate,
            language=language,
            on_partial=self._on_partial,
            on_final=self._on_final,
        )

        self._running = False
        self._speech_active = False
        self._utterance_pcm: bytearray = bytearray()
        self._partial_owner_verified_epoch: Optional[int] = None
        self._partial_owner_is_owner: bool = False
        self._ws_send: Optional[Callable[..., Any]] = None
        self._event_bus: Optional[Any] = None
        # C1：使用可重入锁 RLock，防止 feed_audio -> StreamingASR.feed -> _on_partial 同线程回调自锁
        self._lock = threading.RLock()

# @link:block FnModulesDesktopPetVoicePipelineStart_b781b8 = Structure
    def start(self, ws_send: Optional[Callable[..., Any]] = None):
        """启动管线

        Args:
            ws_send: WebSocket 发送函数（向前端推送状态/转写/TTS URL）
        """
        self._running = True
        self._ws_send = ws_send
        with _active_lock:
            _active_pipelines.add(self)
        # 若 Skydive 2.0 已处于运行状态，新接入的语音管线立即套用低延迟参数
        active_orch = _get_active_skydive_orchestrator()
        if active_orch is not None:
            try:
                active_orch.voice.apply_low_latency_profile(self)
            except (AttributeError, RuntimeError, ValueError) as _exc:
                logger.debug("[start] 应用 Skydive 低延迟语音配置失败: %s", _exc)
        self._asr.start()

        try:
            from modules.shared.events import get_event_bus
            self._event_bus = get_event_bus()
        except Exception as e:
            # 拿不到事件总线 = 整个实时语音管线启动后不会发布任何事件
            logger.error(f"[start] 获取事件总线失败，实时语音不会触发回复: {e}", exc_info=True)

        logger.info(
            f"实时语音管线启动: sr={self._sample_rate} "
            f"vad_threshold={self._vad.threshold} "
            f"silence={self._turn_manager._silence_duration}s"
        )

# @link:block FnModulesDesktopPetVoicePipelineStop_2eaa02 = Structure
    def stop(self):
        global _current_pipeline
        self._running = False
        with _active_lock:
            _active_pipelines.discard(self)
            if _current_pipeline is self:
                _current_pipeline = None
        self._asr.stop()
        self._turn_manager.reset()
        with self._lock:
            self._speech_active = False
            self._utterance_pcm.clear()
            self._partial_owner_verified_epoch = None
            self._partial_owner_is_owner = False
        self._ws_send = None
        logger.info("实时语音管线已停止")

    def reset(self):
        """重置当前语段缓冲与状态机（供 WS reset 命令调用，避免残留旧 PCM）。"""
        with self._lock:
            self._speech_active = False
            self._utterance_pcm.clear()
            self._partial_owner_verified_epoch = None
            self._partial_owner_is_owner = False
            self._asr.reset()
            self._turn_manager.reset()

# @link:block FnModulesDesktopPetVoicePipelineFeedAudio_97dd05 = Structure
    def feed_audio(self, pcm_chunk: bytes):
        """接收前端发来的 PCM 音频（16kHz 16bit mono）

        由 WebSocket handler 调用（可能在非主线程）。
        """
        if not self._running:
            return

        max_pcm_bytes = int(self._sample_rate * 2 * 60)  # 单段上限 60s（~1.92 MB），防 OOM
        is_speech = self._vad.is_speech(pcm_chunk)

        if is_speech:
            with self._lock:
                if not self._speech_active:
                    self._speech_active = True
                    self._utterance_pcm.clear()
                    self._cached_vp = None
                    self._partial_owner_verified_epoch = None
                    self._partial_owner_is_owner = False
                    need_reset = True
                else:
                    need_reset = False
                aligned_chunk = pcm_chunk[: len(pcm_chunk) & ~1]
                if len(aligned_chunk) > max_pcm_bytes:
                    keep = max_pcm_bytes & ~1
                    aligned_chunk = aligned_chunk[-keep:] if keep > 0 else b""
                    self._utterance_pcm.clear()
                elif len(self._utterance_pcm) + len(aligned_chunk) > max_pcm_bytes:
                    excess = len(self._utterance_pcm) + len(aligned_chunk) - max_pcm_bytes
                    if excess & 1:
                        excess += 1
                    del self._utterance_pcm[:excess]
                if aligned_chunk:
                    self._utterance_pcm.extend(aligned_chunk)
            if need_reset:
                # 仅在非 Skydive 思考态或由声纹确认后再触发 Skydive 打断，避免环境噪音/旁人误杀在途规划
                self._turn_manager.on_speech_start()
                self._asr.reset()
            self._turn_manager.on_speech_chunk()
            self._asr.feed(pcm_chunk)
        else:
            with self._lock:
                active = self._speech_active
            if active and self._turn_manager.check_silence():
                with self._lock:
                    self._speech_active = False
                    pcm = bytes(self._utterance_pcm)
                    self._utterance_pcm.clear()
                    self._partial_owner_verified_epoch = None
                    self._partial_owner_is_owner = False
                # ASR finalize 前置主人声纹门控（锁外执行，避免阻塞 reset()）
                if pcm:
                    try:
                        from infra.voiceprint_gate import evaluate_voiceprint
                        vp = evaluate_voiceprint(
                            pcm,
                            mode="always_on",
                            owner_required=True,
                            sample_rate=self._sample_rate,
                            is_raw_pcm=True,
                        )
                        if not vp.get("allowed"):
                            logger.info(
                                f"实时语音断句前被声纹门控拦截 (reason={vp.get('reason', 'not_owner')}, "
                                f"sim={vp.get('similarity', 0.0):.3f})"
                            )
                            ws_send = self._ws_send
                            if ws_send:
                                try:
                                    ws_send({
                                        "speaker_rejected": True,
                                        "reason": vp.get("reason", "not_owner"),
                                        "similarity": vp.get("similarity", 0.0),
                                    })
                                except (OSError, RuntimeError) as _exc:
                                    logger.warning("[feed_audio] 推送声纹拒识通知失败: %s", _exc)
                            self._asr.reset()
                            self._turn_manager.reset()
                            return
                        with self._lock:
                            self._cached_vp = (pcm, vp)
                    except Exception as e:
                        logger.warning(f"[voice] 断句前声纹门控异常，fail-closed 拦截: {e}")
                        self._asr.reset()
                        self._turn_manager.reset()
                        return
                self._asr.finalize()

# @link:block FnModulesDesktopPetVoicePipelineOnStateChange_e22091 = Structure
    def _on_state_change(self, state: VoiceState):
        """轮次状态变化 → 通知前端"""
        ws_send = self._ws_send
        if ws_send:
            try:
                ws_send({"state": state.value})
            except Exception as e:
                logger.warning(f"WS 状态推送失败: {e}")

# @link:block FnModulesDesktopPetVoicePipelineOnInterrupt_75d593 = Structure
    def _on_interrupt(self):
        """用户打断 TTS → 同时停浏览器播放、后端 afplay 以及 Skydive 2.0 在途视觉推理与动作队列"""
        ws_send = self._ws_send
        if ws_send:
            try:
                ws_send({"action": "interrupt_tts"})
            except Exception as e:
                logger.warning(f"WS 打断推送失败: {e}")
        try:
            from modules.desktop_pet.pet_engine import PetEngine
            engine = PetEngine.get_instance()
            engine.interrupt_speech()
        except Exception as e:
            logger.debug(f"[voice] 打断后端播放失败（可能未在播放）: {e}")
        # P0-06：同步全链路打断活跃的 Skydive 2.0 会话（取消推理、待确认动作与鼠标队列）
        active_orch = _get_active_skydive_orchestrator()
        if active_orch is not None:
            try:
                active_orch.voice.interrupt_all("voice_barge_in")
            except Exception as e:
                logger.debug(f"[voice] 打断 Skydive 失败: {e}")

# @link:block FnModulesDesktopPetVoicePipelineOnPartial_2b4bb6 = Structure
    def _on_partial(self, text: str):
        """ASR 中间转写 → 通知前端实时显示；Skydive 活跃且通过声纹门控时才转发非破坏性预定位"""
        if self._ws_send:
            try:
                self._ws_send({"partial_text": text})
            except Exception as e:
                logger.warning(f"WS partial 推送失败: {e}")
        active_orch = _get_active_skydive_orchestrator()
        if active_orch is not None:
            try:
                # 严禁硬编码 owner_verified=True：必须对已累积音频做声纹校验，未通过绝不放行给 Skydive；
                # 同一发言周期（绑定 asr._epoch）累积 >= 0.6s 通过校验后复用缓存，避免每 250ms 重复全量推理
                with self._lock:
                    pcm = bytes(self._utterance_pcm)
                    asr_epoch = getattr(self._asr, "_epoch", None)
                    verified_epoch = self._partial_owner_verified_epoch
                    cached_is_owner = self._partial_owner_is_owner
                if not pcm:
                    return
                if verified_epoch is not None and asr_epoch is not None and verified_epoch == asr_epoch:
                    active_orch.voice.handle_partial(text, owner_verified=cached_is_owner)
                    return
                from infra.voiceprint_gate import evaluate_voiceprint
                vp = evaluate_voiceprint(
                    pcm,
                    mode="always_on",
                    owner_required=True,
                    sample_rate=self._sample_rate,
                    is_raw_pcm=True,
                )
                if not vp.get("allowed"):
                    return
                is_owner = vp.get("is_owner") is True
                min_cache_pcm_bytes = int(self._sample_rate * 2 * 0.6)
                if len(pcm) >= min_cache_pcm_bytes and asr_epoch is not None:
                    with self._lock:
                        if self._speech_active and getattr(self._asr, "_epoch", None) == asr_epoch:
                            self._partial_owner_verified_epoch = asr_epoch
                            self._partial_owner_is_owner = is_owner
                active_orch.voice.handle_partial(text, owner_verified=is_owner)
            except Exception as e:
                logger.debug(f"[voice] 转发 partial 给 Skydive 失败: {e}")

# @link:block FnModulesDesktopPetVoicePipelineOnFinal_af8a24 = Structure
    def _on_final(self, text: str):
        """ASR 最终转写 → 主人声纹门控（fail-closed，复用断句前缓存避免重复推理） → 发布 SPEECH_DETECTED 事件"""
        global _current_pipeline
        try:
            pcm = getattr(self._asr, "last_final_pcm", b"") or b""
            with self._lock:
                cached = getattr(self, "_cached_vp", None)
                self._cached_vp = None
                self._partial_owner_verified_epoch = None
                self._partial_owner_is_owner = False
            if cached is not None and pcm and cached[0] == pcm:
                vp_result = cached[1]
            else:
                from infra.voiceprint_gate import evaluate_voiceprint
                vp_result = evaluate_voiceprint(
                    pcm,
                    mode="always_on",
                    owner_required=True,
                    sample_rate=self._sample_rate,
                    is_raw_pcm=True,
                )
        except Exception as e:
            logger.warning(f"[voice] 声纹校验异常，fail-closed 拦截: {e}")
            vp_result = {"allowed": False, "is_owner": False, "speaker": None, "similarity": 0.0, "reason": "error"}

        if not vp_result.get("allowed"):
            logger.info(
                f"实时语音被声纹门控拦截 (reason={vp_result.get('reason', 'not_owner')}, "
                f"sim={vp_result.get('similarity', 0.0):.3f})"
            )
            ws_send = self._ws_send
            if ws_send:
                try:
                    ws_send({
                        "speaker_rejected": True,
                        "reason": vp_result.get("reason", "not_owner"),
                        "similarity": vp_result.get("similarity", 0.0),
                    })
                except (OSError, RuntimeError) as _exc:
                    logger.warning("[_on_final] 推送声纹拒识通知失败: %s", _exc)
            self._turn_manager.reset()
            return

        import math

        speaker = vp_result.get("speaker")
        try:
            raw_sim = float(vp_result.get("similarity") or 0.0)
            similarity = raw_sim if math.isfinite(raw_sim) else 0.0
        except (TypeError, ValueError, OverflowError):
            similarity = 0.0
        is_owner = vp_result.get("is_owner") is True
        speaker_role = vp_result.get("role") or ("owner" if is_owner else "member")
        with _active_lock:
            _current_pipeline = self  # 本轮回复/TTS 只推给触发它的连接
        label = "主人" if is_owner else "开放模式"
        logger.info(f"实时语音转写({label}): speaker={speaker or '-'} text={text[:80]}")

        # P0-06：若 Skydive 2.0 会话活跃，按统一路由分流，确保同一句话不会同时进入 Skydive 和普通桌宠聊天
        active_orch = _get_active_skydive_orchestrator()
        if active_orch is not None:
            try:
                route = active_orch.voice.handle_final(text, owner_verified=is_owner)
                if route.target == "skydive":
                    if self._ws_send:
                        try:
                            ws_payload: dict[str, Any] = {
                                "final_text": text,
                                "owner_verified": is_owner,
                                "routed_to": "skydive",
                            }
                            if speaker:
                                ws_payload["speaker"] = speaker
                                ws_payload["speaker_similarity"] = similarity
                            self._ws_send(ws_payload)
                        except Exception as _swallowed_err:
                            logger.warning(f"[_on_final] Skydive 路由结果推送失败: {_swallowed_err}")
                    # B1：推进至 THINKING（而非 reset 为 IDLE），以便 Skydive 规划/执行/TTS 期间用户插话能触发打断
                    self._turn_manager.on_thinking_start()
                    return
            except Exception as e:
                logger.warning(f"[voice] Skydive 语音路由异常，回落普通对话: {e}")

        if self._ws_send:
            try:
                final_payload: dict[str, Any] = {"final_text": text, "owner_verified": is_owner}
                if speaker:
                    final_payload["speaker"] = speaker
                    final_payload["speaker_similarity"] = similarity
                self._ws_send(final_payload)
            except Exception as _swallowed_err:
                logger.warning(f"[_on_final] 最终结果推送失败: {_swallowed_err}")

        dispatched_via_bus = False
        if self._event_bus:
            try:
                from modules.shared.events import PerceptionEvent, PerceptionEventType
                ev_payload: dict[str, Any] = {
                    "text": text,
                    "language": self._language,
                    "owner_verified": is_owner,
                    "speaker_role": speaker_role,
                }
                if speaker:
                    ev_payload["speaker"] = speaker
                    ev_payload["speaker_similarity"] = similarity
                event = PerceptionEvent(
                    event_type=PerceptionEventType.SPEECH_DETECTED,
                    source="realtime_voice",
                    importance=0.8,
                    payload=ev_payload,
                )
                self._event_bus.publish(event)
                dispatched_via_bus = True
            except Exception as e:
                # SPEECH_DETECTED 是实时语音回复的唯一触发源
                logger.warning(f"实时语音事件发布失败，尝试直连桌宠引擎: {e}", exc_info=True)

        if not dispatched_via_bus:
            try:
                from modules.desktop_pet.pet_engine import get_running_pet_engine
                eng = get_running_pet_engine()
                if eng is not None:
                    eng.submit_utterance(
                        text,
                        source="realtime_ws",
                        owner_verified=is_owner,
                        speaker_role=speaker_role,
                    )
            except Exception as e:
                logger.warning(f"实时语音直连桌宠引擎失败: {e}")

        self._turn_manager.on_thinking_start()

# @link:block FnModulesDesktopPetVoicePipelineOnReplyStarted_dd71b0 = Structure
    def on_reply_started(self):
        """模型已产出回复 → THINKING → SPEAKING，等待 TTS"""
        self._turn_manager.on_thinking_end()

# @link:block FnModulesDesktopPetVoicePipelineNotifyTtsReady_0adcd9 = Structure
    def notify_tts_ready(self, audio_url: str):
        """TTS 合成完成 → 通知前端播放"""
        if self._ws_send:
            try:
                self._ws_send({"tts_url": audio_url})
            except Exception as e:
                logger.warning(f"WS TTS 推送失败，前端不会播放音频: {e}")

# @link:block FnModulesDesktopPetVoicePipelineNotifyTtsFinished_b7698b = Structure
    def notify_tts_finished(self):
        """TTS 播放完成 → 回到 IDLE"""
        self._turn_manager.on_speaking_end()

# @link:block FnModulesDesktopPetVoicePipelineState_0b6891 = Structure
    @property
    def state(self) -> VoiceState:
        return self._turn_manager.state
