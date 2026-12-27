"""Skydive 2.0 实时语音桥接器（Voice Bridge）。

解决现有实时语音链路接入桌面助手的三大差距：
1. 低延迟增量转写参数（参考 MiniSkydive：首次中间转写 300ms、后续 250ms、语音结束等待 300ms），
   兼容现有 StreamingASR/Whisper 并支持可选 SenseVoice-Small int8 后端。
2. 全链路语音打断：不仅停止 TTS，还同步取消在途视觉推理、待确认动作与未执行鼠标操作。
3. 语音路由分流：Skydive 活跃或命中桌面控制意图时路由给 Skydive Orchestrator，
   避免同一句话同时进入普通桌宠聊天。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from utils.logger import setup_logger

logger = setup_logger("skydive_voice_bridge")

# 默认低延迟语音参数（参考 MiniSkydive config.toml）
DEFAULT_VOICE_PROFILE = {
    "sample_rate": 16000,
    "vad_frame_ms": 30,
    "silence_duration_s": 0.30,
    "first_partial_s": 0.30,
    "partial_interval_s": 0.25,
    "early_prepare_on_partial": True,
}

# 桌面控制触发词（无活跃会话时判断是否自动路由进 Skydive）
_DESKTOP_INTENT_PATTERNS = (
    r"(?:帮我|请)?(?:打开|点击|点一下|双击|拖动|滚动|滚一下|输入|按下|关闭|切换|找到|指一下|指出|盯着|看着)",
    r"(?:屏幕上|桌面上|窗口里|浏览器里|告诉我.*在哪(?:里)?)",
    r"^(?:停|停下|停止|别动|暂停|继续|算了|取消|别点)$",
)

_GENERAL_CHAT_RE = re.compile(
    r"(?:天气|气温|几点|星期几|礼拜几|日期|笑话|讲个故事|你是谁|你叫什么|你好|早安|晚安|午安|陪我聊|聊天)",
    re.IGNORECASE,
)


@dataclass
class VoiceRouteDecision:
    target: str              # "skydive" | "pet_chat" | "ignore"
    reason: str
    is_partial: bool = False
    allow_execution: bool = False
    record: bool = True      # 由 Skydive 模型决定本轮对话是否写入 pet_history


class SkydiveVoiceBridge:
    """桥接现有 RealtimeVoicePipeline / PetEngine 与 Skydive 2.0 Orchestrator。"""

    def __init__(
        self,
        *,
        on_partial: Optional[Callable[[str], Any]] = None,
        on_final: Optional[Callable[[str, bool], Any]] = None,
        on_interrupt: Optional[Callable[[str], Any]] = None,
        is_skydive_active: Optional[Callable[[], bool]] = None,
        stop_tts_fn: Optional[Callable[[], None]] = None,
        speak_fn: Optional[Callable[[str], None]] = None,
        enable_real_tts: bool = True,
        turn_detector: Optional[Any] = None,
    ):
        self._on_partial = on_partial
        self._on_final = on_final
        self._on_interrupt = on_interrupt
        self._is_skydive_active = is_skydive_active or (lambda: False)
        self._stop_tts_fn = stop_tts_fn
        self._speak_fn = speak_fn
        self._enable_real_tts = bool(enable_real_tts)
        if turn_detector is None:
            from modules.desktop_pet.skydive_runtime.turn_detector import HeuristicSemanticTurnDetector

            turn_detector = HeuristicSemanticTurnDetector(
                base_silence_s=float(DEFAULT_VOICE_PROFILE["silence_duration_s"])
            )
        self._turn_detector = turn_detector
        self._last_partial_text: str = ""
        self._last_partial_ts: float = 0.0
        self._tts_epoch: int = 0
        self._tts_epoch_lock = __import__("threading").Lock()
        self._tts_sem = __import__("threading").BoundedSemaphore(2)
        self._local_play_proc: Any = None
        self.profile = dict(DEFAULT_VOICE_PROFILE)

    def evaluate_turn_end(self, text: str, *, silence_s: float = 0.0) -> Any:
        """评估当前口述文本是否已语义完结（思考停顿自动延长等待窗口，急停词立即放行）。"""
        return self._turn_detector.evaluate(text, silence_s=silence_s)

    def _stop_local_player(self) -> None:
        with self._tts_epoch_lock:
            proc = self._local_play_proc
            self._local_play_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except (OSError, TimeoutError, ValueError, RuntimeError):
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except (OSError, TimeoutError, ValueError, RuntimeError) as _exc:
                    logger.debug("[_stop_local_player] 终止 afplay 失败: %s", _exc)

    def _play_local_afplay(self, path: str, my_epoch: int) -> None:
        """macOS/Windows 独立可打断本地播放兜底（PetEngine 未运行且无活跃 WS 时仍能出声）。"""
        import os
        import subprocess
        import sys

        if sys.platform not in ("darwin", "win32") or not path or not os.path.isfile(path):
            return
        with self._tts_epoch_lock:
            if self._tts_epoch != my_epoch:
                return
        self._stop_local_player()
        proc = None
        try:
            with self._tts_epoch_lock:
                if self._tts_epoch != my_epoch:
                    return
                if sys.platform == "win32":
                    ps_audio = (
                        "Add-Type -AssemblyName presentationCore;"
                        "$mp = New-Object System.Windows.Media.MediaPlayer;"
                        "$mp.Open([Uri]$env:CORTEX_AUDIO_PATH);"
                        "$mp.Play();"
                        "$t = 0;"
                        "while (-not $mp.NaturalDuration.HasTimeSpan -and $t -lt 50) { Start-Sleep -Milliseconds 100; $t++ }"
                        "if ($mp.NaturalDuration.HasTimeSpan) {"
                        "$ms = [int]$mp.NaturalDuration.TimeSpan.TotalMilliseconds;"
                        "if ($ms -gt 0 -and $ms -lt 120000) { Start-Sleep -Milliseconds ($ms + 150) }"
                        "} else { Start-Sleep -Seconds 3 }"
                        "$mp.Close()"
                    )
                    env = dict(os.environ)
                    env["CORTEX_AUDIO_PATH"] = os.path.abspath(path)
                    proc = subprocess.Popen(
                        ["powershell", "-NoProfile", "-NonInteractive", "-STA", "-WindowStyle", "Hidden", "-Command", ps_audio],
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                    )
                else:
                    proc = subprocess.Popen(
                        ["afplay", path],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                self._local_play_proc = proc
            proc.wait()
        except Exception as exc:
            logger.warning("[SkydiveVoiceBridge] 本地播放失败: %s", exc)
        finally:
            if proc is not None:
                with self._tts_epoch_lock:
                    if self._local_play_proc is proc:
                        self._local_play_proc = None

    def apply_low_latency_profile(self, pipeline: Any) -> None:
        """将低延迟参数注入现有 RealtimeVoicePipeline（StreamingASR + TurnManager），并备份原值以便恢复。"""
        asr = getattr(pipeline, "_asr", None)
        if asr is not None:
            try:
                if not hasattr(asr, "_skydive_orig_segment_interval"):
                    asr._skydive_orig_segment_interval = getattr(asr, "SEGMENT_INTERVAL", 3.0)
                asr.SEGMENT_INTERVAL = float(self.profile["partial_interval_s"])
            except (AttributeError, ValueError, TypeError) as _exc:
                logger.debug("[apply_low_latency_profile] 调整 ASR 间隔失败: %s", _exc)
        tm = getattr(pipeline, "_turn_manager", None)
        if tm is not None:
            try:
                if not hasattr(tm, "_skydive_orig_silence_duration"):
                    tm._skydive_orig_silence_duration = getattr(tm, "_silence_duration", 1.5)
                tm._silence_duration = float(self.profile["silence_duration_s"])
            except (AttributeError, ValueError, TypeError) as _exc:
                logger.debug("[apply_low_latency_profile] 调整静默阈值失败: %s", _exc)

    @staticmethod
    def restore_default_profile(pipeline: Any) -> None:
        """Skydive 会话结束后，恢复 RealtimeVoicePipeline 原先的 ASR/VAD 间隔参数。"""
        asr = getattr(pipeline, "_asr", None)
        if asr is not None and hasattr(asr, "_skydive_orig_segment_interval"):
            try:
                asr.SEGMENT_INTERVAL = float(asr._skydive_orig_segment_interval)
                delattr(asr, "_skydive_orig_segment_interval")
            except (AttributeError, ValueError, TypeError) as _exc:
                logger.debug("[restore_default_profile] 恢复 ASR 间隔失败: %s", _exc)
        tm = getattr(pipeline, "_turn_manager", None)
        if tm is not None and hasattr(tm, "_skydive_orig_silence_duration"):
            try:
                tm._silence_duration = float(tm._skydive_orig_silence_duration)
                delattr(tm, "_skydive_orig_silence_duration")
            except (AttributeError, ValueError, TypeError) as _exc:
                logger.debug("[restore_default_profile] 恢复静默阈值失败: %s", _exc)

    def route_utterance(
        self,
        text: str,
        *,
        owner_verified: bool,
        is_partial: bool = False,
    ) -> VoiceRouteDecision:
        """语音分流决策：避免同一句话既进入普通桌宠聊天又触发 Skydive 桌面操作。"""
        clean = (text or "").strip()
        if not clean:
            return VoiceRouteDecision(target="ignore", reason="empty", is_partial=is_partial)
        if not owner_verified:
            return VoiceRouteDecision(target="ignore", reason="not_owner", is_partial=is_partial)

        active = bool(self._is_skydive_active())
        matched_desktop = any(re.search(pat, clean) for pat in _DESKTOP_INTENT_PATTERNS)
        matched_chat = bool(_GENERAL_CHAT_RE.search(clean)) and not matched_desktop

        if matched_chat:
            return VoiceRouteDecision(
                target="pet_chat",
                reason="general_chat",
                is_partial=is_partial,
                allow_execution=False,
                record=True,
            )

        if active or matched_desktop:
            return VoiceRouteDecision(
                target="skydive",
                reason="session_active" if active else "desktop_intent",
                is_partial=is_partial,
                # 核心安全约束：未完成语音（partial）绝不允许实际执行，只允许观察/预定位/虚拟指引
                allow_execution=(not is_partial),
            )
        return VoiceRouteDecision(
            target="pet_chat",
            reason="general_chat",
            is_partial=is_partial,
            allow_execution=False,
            record=True,
        )

    async def route_with_model(
        self,
        text: str,
        *,
        owner_verified: bool = True,
        dual_llm: Optional[Any] = None,
    ) -> VoiceRouteDecision:
        """使用 Skydive 模型（显式关闭思考模式）判定：
        1) target: "skydive"（桌面操作/输入/点击/切换应用等）或 "pet_chat"（普通对话/问答/陪伴）
        2) record: true/false（是否值得写入 pet_history 对话记录）
        模型未配置或调用失败时回落本地规则 route_utterance()。
        """
        clean = (text or "").strip()
        if not clean:
            return VoiceRouteDecision(target="ignore", reason="empty", allow_execution=False, record=False)
        if not owner_verified:
            return VoiceRouteDecision(target="ignore", reason="not_owner", allow_execution=False, record=False)

        active = bool(self._is_skydive_active())
        llm = dual_llm
        owns_llm = False
        if llm is None:
            try:
                from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM
                llm = DualModeVisionLLM(action_max_tokens=160)
                owns_llm = True
            except Exception as _exc:
                logger.debug("[route_with_model] 创建 DualModeVisionLLM 失败，回落本地规则: %s", _exc)
                return self.route_utterance(clean, owner_verified=owner_verified, is_partial=False)

        if not llm.is_openai_compatible():
            if owns_llm:
                await llm.aclose()
            return self.route_utterance(clean, owner_verified=owner_verified, is_partial=False)

        sys_prompt = (
            "你是 Skydive 意图分流与记忆记录器。你必须关闭思考，只输出一行严格 JSON："
            '{"target":"skydive"|"pet_chat","record":true|false,"reason":"简短中文原因"}。\n'
            "- target: 需要操作电脑/屏幕/鼠标/键盘/输入框/浏览器/切换应用或当前正在控屏任务中继续指令时选 skydive；"
            "纯聊天、问答、闲聊、情绪陪伴选 pet_chat。\n"
            "- record: 有明确目标、重要信息、偏好、任务指令或值得保留的对话设为 true；"
            "无意义的语气词、临时控制词（如“停”“继续”“嗯”“好的”“再试一次”）或重复琐碎指令设为 false。"
        )
        user_prompt = f"当前是否有活跃控屏会话: {'是' if active else '否'}\n用户输入: {clean}"
        try:
            res = await llm.call_fast_action([
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_prompt},
            ])
            raw = (res.content or "").strip()
            if raw.startswith("```"):
                raw = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", raw)
                raw = re.sub(r"\s*```$", "", raw).strip()
            m = re.search(r"\{.*\}", raw, re.S)
            if m:
                raw = m.group(0)
            obj = __import__("json").loads(raw)
            if isinstance(obj, dict):
                target = str(obj.get("target") or "").strip().lower()
                if target not in ("skydive", "pet_chat"):
                    target = "skydive" if active else "pet_chat"
                record_val = bool(obj.get("record", True))
                reason_val = str(obj.get("reason") or ("model_skydive" if target == "skydive" else "model_pet_chat")).strip()[:120]
                return VoiceRouteDecision(
                    target=target,
                    reason=reason_val,
                    is_partial=False,
                    allow_execution=(target == "skydive"),
                    record=record_val,
                )
        except Exception as _exc:
            logger.debug("[route_with_model] 模型分流失败，回落本地规则: %s", _exc)
        finally:
            if owns_llm:
                await llm.aclose()
        return self.route_utterance(clean, owner_verified=owner_verified, is_partial=False)

    def handle_partial(self, text: str, *, owner_verified: bool = True) -> VoiceRouteDecision:
        """处理增量中间转写（250-300ms 节奏），用于边说边观察与虚拟预指引。"""
        clean = (text or "").strip()
        now = time.monotonic()
        if not clean or clean == self._last_partial_text:
            return VoiceRouteDecision(target="ignore", reason="duplicate_partial", is_partial=True)
        if (now - self._last_partial_ts) < (self.profile["partial_interval_s"] * 0.5):
            return VoiceRouteDecision(target="ignore", reason="throttled", is_partial=True)

        decision = self.route_utterance(clean, owner_verified=owner_verified, is_partial=True)
        self._last_partial_text = clean
        self._last_partial_ts = now
        if decision.target == "skydive" and self._on_partial is not None and self.profile["early_prepare_on_partial"]:
            self._on_partial(clean)
        return decision

    def handle_final(self, text: str, *, owner_verified: bool = True) -> VoiceRouteDecision:
        """处理完整断句转写。"""
        self._last_partial_text = ""
        self._last_partial_ts = 0.0
        decision = self.route_utterance(text, owner_verified=owner_verified, is_partial=False)
        if decision.target == "skydive" and self._on_final is not None:
            self._on_final(text.strip(), owner_verified)
        return decision

    def interrupt_all(self, reason: str = "voice_barge_in") -> None:
        """全链路语音打断：递增 TTS 代数废弃在途合成 + 停播放 + 通知 Skydive 立即取消推理/待确认动作/鼠标队列。"""
        with self._tts_epoch_lock:
            self._tts_epoch += 1
        self._stop_local_player()
        if self._stop_tts_fn is not None:
            try:
                self._stop_tts_fn()
            except Exception as _exc:
                logger.warning("[interrupt_all] 停止 TTS 回调失败: %s", _exc)
        else:
            try:
                from modules.desktop_pet.pet_engine import get_running_pet_engine

                eng = get_running_pet_engine()
                if eng is not None:
                    eng.interrupt_speech()
            except (ImportError, AttributeError, RuntimeError) as _exc:
                logger.warning("[interrupt_all] 打断桌宠语音播放失败: %s", _exc)
        if self._on_interrupt is not None:
            try:
                self._on_interrupt(reason)
            except Exception as e:
                logger.warning(f"[SkydiveVoiceBridge] 打断回调异常: {e}")

    def speak_feedback(self, text: str) -> None:
        """P1-09：语音播报执行结果或引导解释（更新桌宠气泡 + 真实 TTS 合成播放/推送）。"""
        clean = (text or "").strip()
        if not clean:
            return
        if self._speak_fn is not None:
            try:
                self._speak_fn(clean)
                return
            except Exception as _exc:
                logger.warning("[speak_feedback] 自定义播报回调失败，回退默认 TTS: %s", _exc)

        eng = None
        try:
            from modules.desktop_pet.pet_engine import get_running_pet_engine

            eng = get_running_pet_engine()
            if eng is not None:
                eng.last_reply = {"time": time.time(), "text": clean}
        except (ImportError, AttributeError) as _exc:
            logger.debug("[speak_feedback] 同步桌宠 last_reply 跳过: %s", _exc)

        if not self._enable_real_tts:
            return

        # 全双工 WS 活跃时走 WS 推 tts_url（防双播放）；否则优先用 PetEngine._player，无 PetEngine 时 macOS 自动用可打断 afplay 兜底
        try:
            import os
            import sys
            import threading
            from modules.desktop_pet.voice.pipeline import (
                has_active_pipeline,
                notify_reply_started,
                notify_tts_finished,
                notify_tts_ready,
            )

            realtime_active = has_active_pipeline()
            player = getattr(eng, "_player", None) if eng is not None else None
            can_local_afplay = sys.platform in ("darwin", "win32") and not os.environ.get("PYTEST_CURRENT_TEST")
            if not realtime_active and player is None and not can_local_afplay:
                return

            with self._tts_epoch_lock:
                self._tts_epoch += 1
                my_epoch = self._tts_epoch

            def _synth_and_play() -> None:
                if not self._tts_sem.acquire(blocking=False):
                    return
                started_reply = False
                try:
                    from modules.desktop_pet.voice import tts as pet_tts

                    path = pet_tts.synthesize(clean)
                    with self._tts_epoch_lock:
                        stale = self._tts_epoch != my_epoch
                    if stale or not path:
                        return
                    if realtime_active:
                        with self._tts_epoch_lock:
                            if self._tts_epoch != my_epoch:
                                return
                        notify_reply_started()
                        started_reply = True
                        notify_tts_ready(path)
                    elif player is not None:
                        with self._tts_epoch_lock:
                            if self._tts_epoch != my_epoch:
                                return
                        player.play_async(path)
                    elif can_local_afplay:
                        self._play_local_afplay(path, my_epoch)
                except Exception as exc:
                    logger.warning(f"[SkydiveVoiceBridge] TTS 反馈失败: {exc}")
                    if started_reply:
                        notify_tts_finished()
                finally:
                    self._tts_sem.release()

            threading.Thread(target=_synth_and_play, daemon=True, name="skydive-tts-feedback").start()
        except (ImportError, RuntimeError, OSError) as _exc:
            logger.warning("[speak_feedback] 启动 TTS 反馈线程失败: %s", _exc)
