"""桌宠语音路由、唤醒调度与异步音频播放 Mixin。

拆分自 modules/desktop_pet/pet_engine.py，由 PetEngine 继承。
"""
from __future__ import annotations

import asyncio
import math
import os
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, Optional

from config.settings import settings
from utils.logger import setup_logger

logger = setup_logger("pet_engine")

_MAX_PENDING_VOICE = 32
_MAX_VOICE_TEXT_CHARS = 4000


class PetVoiceMixin:
    """语音输入接收、Skydive 语音路由、唤醒去抖与打断管理能力。"""

    if TYPE_CHECKING:
        _VOICE_SEND_MAX_DELAY_S: float
        _running: bool
        _pending_voice: list
        _loop_async: Optional[asyncio.AbstractEventLoop]
        _wake_task: Optional[asyncio.Task[Any]]
        _last_voice_dispatch: Any
        @property
        def config(self) -> Dict[str, Any]: ...
        @property
        def enabled(self) -> bool: ...
        async def _after_reply(self, reply: str, user_turn: bool = True) -> None: ...
        async def chat(self, text: str) -> str: ...

    def bind_event_loop(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        """确保引擎持有可用事件循环；若之前启动时无循环导致语音积压，立即补触发。"""
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
        if loop.is_closed():
            return
        cur = getattr(self, "_loop_async", None)
        if cur is None or cur.is_closed():
            self._loop_async = loop
            if getattr(self, "_pending_voice", None) and self._running:
                try:
                    loop.call_soon_threadsafe(self._reschedule_wake)
                except RuntimeError as _exc:
                    logger.debug("[bind_event_loop] 忽略 RuntimeError: %s", _exc)

    def set_voice_route(self, channel: Optional[str] = None, auto_execute: Optional[bool] = None) -> None:
        """同步悬浮框当前选择的语音通道（drive / background / guide / chat）与连续执行开关。"""
        if channel in ("drive", "background", "guide", "chat"):
            self._voice_channel = channel
        if auto_execute is not None:
            self._voice_auto_execute = bool(auto_execute)

    def _is_owner_only(self) -> bool:
        from infra.voice_policy import evaluate_voice_policy
        try:
            cfg = self.config
        except Exception:
            cfg = {}
        policy = evaluate_voice_policy(pet_config=cfg)
        if "owner_only" in policy:
            return bool(policy["owner_only"])
        return bool(policy.get("owner_configured") and policy.get("voiceprint_enabled"))

    def _on_mic_utterance(self, text: str, vp: Optional[dict] = None) -> None:
        is_owner = bool((vp or {}).get("is_owner"))
        role = str((vp or {}).get("role") or ("owner" if is_owner else "member"))
        self.submit_utterance(text, source="mic", owner_verified=is_owner, speaker_role=role)

# @link:block FnModulesDesktopPetPetEngineSubmitUtterance_438fac = Structure
    def submit_utterance(
        self,
        text: str,
        source: str = "mic",
        *,
        owner_verified: bool = True,
        speaker_role: str = "owner",
    ) -> None:
        """接收一段转写文字：入缓冲，短防抖合句后自动发送（线程安全）"""
        text = (text or "").strip()[:_MAX_VOICE_TEXT_CHARS]
        if not text or not self._running:
            return
        if not owner_verified or (speaker_role and speaker_role != "owner"):
            allow_open = speaker_role == "any" and not self._is_owner_only()
            if not allow_open:
                self._last_rejected_reason = "not_owner"
                logger.info(f"[Pet] 丢弃未通过主人验证的语音输入 (source={source}, role={speaker_role})")
                return
        # 主人在说话 → 立刻停掉正在播的 TTS（打断）
        player = getattr(self, "_player", None)
        if player is not None:
            try:
                player.stop()
            except (OSError, RuntimeError) as _exc:
                logger.debug("[submit_utterance] 停止播放器失败: %s", _exc)
        loop = self._loop_async
        if loop is None or loop.is_closed():
            try:
                loop = asyncio.get_running_loop()
                self._loop_async = loop
            except RuntimeError:
                self._pending_voice.append(text)
                if len(self._pending_voice) > _MAX_PENDING_VOICE:
                    del self._pending_voice[:-_MAX_PENDING_VOICE]
                self._pending_voice_owner_verified = bool(owner_verified)
                return
        try:
            loop.call_soon_threadsafe(self._queue_utterance, text, owner_verified)
        except RuntimeError as e:
            logger.warning(f"[Pet] 转写入队失败，前端看不到增量文本: {e}")

# @link:block FnModulesDesktopPetPetEngineQueueUtterance_69f805 = Structure
    def _queue_utterance(self, text: str, owner_verified: bool = True) -> None:
        self._pending_voice.append(text)
        if len(self._pending_voice) > _MAX_PENDING_VOICE:
            del self._pending_voice[:-_MAX_PENDING_VOICE]
        self._pending_voice_owner_verified = bool(owner_verified)
        self._reschedule_wake()

# @link:block FnModulesDesktopPetPetEngineCooldownSeconds_aaacfd = Structure
    def _cooldown_seconds(self) -> float:
        raw = self.config.get("min_think_interval")
        if raw is None:
            return 0.0
        if isinstance(raw, bool):
            return 5.0
        try:
            val = float(raw)
            if not math.isfinite(val):
                return 5.0
            return max(0.0, min(3600.0, val))
        except (TypeError, ValueError):
            return 5.0

    def _voice_send_delay(self) -> float:
        """语音自动发送防抖延迟：既支持快速连续多句合并，又绝不卡在 30s 自主思考冷却上。"""
        return min(self._cooldown_seconds(), self._VOICE_SEND_MAX_DELAY_S)

# @link:block FnModulesDesktopPetPetEngineRescheduleWake_7f0492 = Structure
    def _reschedule_wake(self) -> None:
        if not getattr(self, "_pending_voice", None):
            return
        wake = getattr(self, "_wake_task", None)
        if wake is not None and not wake.done():
            wake.cancel()
        delay = self._voice_send_delay()
        self._wake_task = asyncio.create_task(self._wake_after(delay))

    async def _try_route_voice_to_skydive(self, merged: str, *, owner_verified: bool = True) -> bool:
        """若已有活跃 Skydive 会话或悬浮框处于桌面控制通道（drive/background/guide），自动转交 Skydive。"""
        try:
            from modules.desktop_pet.skydive_runtime.access import DiveError, check_access
            from modules.desktop_pet.skydive_runtime.fast_path import parse_fast_command
            from modules.desktop_pet.skydive_runtime.session import ControlMode, get_session_manager

            mgr = get_session_manager()
            active_orch = mgr.active_orchestrator
            if active_orch is not None and not active_orch.session.is_stopped:
                try:
                    check_access(self)
                except DiveError as exc:
                    msg = f"语音指令未能转发至桌面控制：{exc}"
                    self._last_voice_dispatch = {
                        "time": time.time(),
                        "text": merged,
                        "target": "skydive",
                        "mode": active_orch.session.mode.value,
                        "status": "blocked",
                        "detail": str(exc),
                    }
                    self.last_reply = {"time": time.time(), "text": msg}
                    return True
                fast_cmd = parse_fast_command(merged)
                if active_orch.session.is_paused and (fast_cmd is None or fast_cmd.kind not in ("resume", "stop")):
                    self._last_voice_dispatch = {
                        "time": time.time(),
                        "text": merged,
                        "target": "skydive",
                        "mode": active_orch.session.mode.value,
                        "status": "paused",
                        "detail": "会话当前已暂停，请先说“继续”或手动恢复",
                    }
                    return True
                route = active_orch.voice.handle_final(merged, owner_verified=owner_verified)
                if route.target == "skydive":
                    self._last_voice_dispatch = {
                        "time": time.time(),
                        "text": merged,
                        "target": "skydive",
                        "mode": active_orch.session.mode.value,
                        "status": "routed",
                        "detail": route.reason,
                    }
                    logger.info(f"[Pet] 语音已自动转发至活跃 Skydive({active_orch.session.mode.value}): {merged[:60]}")
                    return True
                return False

            channel = getattr(self, "_voice_channel", "chat") or "chat"
            if channel not in ("drive", "background", "guide"):
                return False

            # 无活跃会话时的控制类快速口令（停/暂停/清标注等）直接消化，避免以"停"为目标误起新会话
            fast_idle = parse_fast_command(merged)
            if fast_idle is not None and fast_idle.kind in ("stop", "pause", "resume", "clear_overlay", "switch_guide"):
                self._last_voice_dispatch = {
                    "time": time.time(),
                    "text": merged,
                    "target": "skydive",
                    "mode": channel,
                    "status": "ignored",
                    "detail": f"当前无活跃 Skydive 会话（{fast_idle.kind}）",
                }
                return True

            if not owner_verified:
                self._last_rejected_reason = "not_owner"
                return True

            # 悬浮框处于桌面控制通道：自动检查权限并拉起 Skydive 2.x 会话执行
            from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM
            from modules.desktop_pet.skydive_runtime.kv_memory import PostActionReflector
            from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator

            try:
                check_access(self)
                if not settings.effective_vision_api_key:
                    raise DiveError("请先配置支持图片输入的视觉 API")
            except DiveError as exc:
                msg = f"语音指令未能启动桌面控制：{exc}"
                self._last_voice_dispatch = {
                    "time": time.time(),
                    "text": merged,
                    "target": "skydive",
                    "mode": channel,
                    "status": "blocked",
                    "detail": str(exc),
                }
                self.last_reply = {"time": time.time(), "text": msg}
                logger.warning(f"[Pet] {msg}")
                return True

            auto_exec = bool(getattr(self, "_voice_auto_execute", True))
            sess = mgr.start_session(goal=merged, mode=ControlMode(channel))
            try:
                dual_llm = DualModeVisionLLM(session_id=sess.id)
                reflector = PostActionReflector(dual_llm=dual_llm)
                orch = SkydiveOrchestrator(
                    sess,
                    dual_llm=dual_llm,
                    reflector=reflector,
                    auto_execute_default=auto_exec,
                    enable_initial_plan=True,
                    async_initial_plan=True,
                    enable_speculative_partial=True,
                    enable_cycle_detection=True,
                    cursor_click_anim_s=0.06,
                )
                orch.start(auto_run_goal=True, auto_execute=auto_exec)
            except Exception:
                sess.stop("init_failed")
                raise
            self._last_voice_dispatch = {
                "time": time.time(),
                "text": merged,
                "target": "skydive",
                "mode": channel,
                "status": "started",
                "detail": f"已启动 {channel} 模式处理：{merged[:40]}",
            }
            logger.info(f"[Pet] 语音自动启动 Skydive({channel}, auto_exec={auto_exec}): {merged[:60]}")
            return True
        except Exception as e:
            logger.warning(f"[Pet] 语音路由 Skydive 失败，回落桌宠对话: {e}")
            return False

# @link:block FnModulesDesktopPetPetEngineWakeAfter_5b6d4a = Structure
    async def _wake_after(self, delay: float) -> None:
        """短防抖到期：把缓冲里所有转写合并，自动发送到 Skydive 或桌宠对话。"""
        try:
            if delay > 0:
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        texts, self._pending_voice = self._pending_voice, []
        owner_ok = bool(getattr(self, "_pending_voice_owner_verified", True))
        merged = "\n".join(t for t in texts if t)
        if not merged:
            return
        logger.info(
            f"[Pet] 语音自动发送（{len(texts)} 段，防抖 {delay:g}s）: {merged[:60]}"
        )
        if await self._try_route_voice_to_skydive(merged, owner_verified=owner_ok):
            return
        self._last_voice_dispatch = {
            "time": time.time(),
            "text": merged,
            "target": "pet_chat",
            "mode": "chat",
            "status": "sending",
            "detail": "",
        }
        try:
            reply = await self.chat(merged)
            self._last_voice_dispatch = {
                "time": time.time(),
                "text": merged,
                "target": "pet_chat",
                "mode": "chat",
                "status": "replied" if reply else "empty",
                "detail": (reply or "")[:80],
            }
            if reply:
                await self._after_reply(reply, user_turn=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._last_voice_dispatch = {
                "time": time.time(),
                "text": merged,
                "target": "pet_chat",
                "mode": "chat",
                "status": "error",
                "detail": str(e)[:120],
            }
            logger.error(f"[Pet] 语音唤醒失败: {e}")

# @link:block FnModulesDesktopPetPetEngineInterruptSpeech_ed4fd1 = Structure
    def _is_tts_playing(self) -> bool:
        player = getattr(self, "_player", None)
        return bool(player is not None and getattr(player, "is_playing", False))

    def interrupt_speech(self) -> None:
        """打断当前 TTS 播放（麦克风检测到用户开口时调用）"""
        player = getattr(self, "_player", None)
        if player is not None:
            try:
                player.stop()
            except (OSError, RuntimeError) as _exc:
                logger.debug("[interrupt_speech] 停止播放器失败: %s", _exc)

# @link:block FnModulesDesktopPetPetEngineRefreshVoice_e00159 = Structure
    def refresh_voice(self) -> None:
        """按集中语音策略启停常开麦克风（未配置主人声纹或关闭声纹时以开放收音模式运行）"""
        if not self._running:
            return
        from infra.voice_policy import evaluate_voice_policy
        try:
            cfg = self.config
        except Exception:
            cfg = {}
        policy = evaluate_voice_policy(pet_config=cfg)
        want_always_on = policy["effective_mode"] == "always_on"
        # 开启全双工 realtime_voice WebSocket 时停用后端本地麦，防双路同时收音触发重复回复
        try:
            from modules.desktop_pet.voice.pipeline import has_active_pipeline
            ws_voice_active = bool(has_active_pipeline())
        except Exception:
            ws_voice_active = False
        mic = getattr(self, "_mic", None)
        if ws_voice_active:
            if mic is not None and mic.running:
                logger.info("[Pet] 全双工 realtime_voice WS 已连接，停用后端本地麦克风监听防双触发")
                mic.stop()
            return
        if want_always_on:
            if mic is None:
                from modules.desktop_pet.voice.mic_listener import BackendMicListener
                mic = BackendMicListener(
                    on_utterance=self.submit_utterance,
                    on_utterance_with_vp=self._on_mic_utterance,
                    on_speech_start=self.interrupt_speech,
                    is_tts_playing=self._is_tts_playing,
                )
                self._mic = mic
            if not mic.running and not mic.start():
                logger.warning(f"[Pet] 麦克风监听启动失败: {mic.last_error}")
        else:
            if policy["requested_always_on"] and policy["blocked_reason"]:
                logger.info(
                    f"[Pet] 已请求常开但被策略降级为手动模式 (reason={policy['blocked_reason']})"
                )
            if mic is not None and mic.running:
                mic.stop()

# @link:block FnModulesDesktopPetPetEngineVoiceStatus_eed62d = Structure
    def voice_status(self) -> dict:
        """实时语音状态（给前端显示模式、策略拦截原因与麦克风状态）"""
        from infra.voice_policy import evaluate_voice_policy
        from infra.voiceprint_gate import get_dropped_segments_count

        mic_obj = getattr(self, "_mic", None)
        mic = mic_obj.status() if mic_obj is not None else {
            "running": False, "state": "idle", "last_error": "",
            "energy_threshold": 0, "silence_duration": 0, "heard_anything": False,
        }
        try:
            cfg = self.config
        except Exception:
            cfg = {}
        policy = evaluate_voice_policy(pet_config=cfg)
        last_rejected = (
            (mic.get("last_rejected_reason") if isinstance(mic, dict) else "")
            or getattr(self, "_last_rejected_reason", "")
        )
        owner_only = bool(policy.get("owner_only", policy["owner_configured"] and policy["voiceprint_enabled"]))
        return {
            **mic,
            "pending": len(getattr(self, "_pending_voice", [])),
            "cooldown": self._cooldown_seconds(),
            "voice_send_delay": self._voice_send_delay(),
            "voice_channel": getattr(self, "_voice_channel", "chat"),
            "voice_auto_execute": bool(getattr(self, "_voice_auto_execute", True)),
            "last_voice_dispatch": getattr(self, "_last_voice_dispatch", None),
            "owner_configured": policy["owner_configured"],
            "owner_name": policy["owner_name"],
            "voiceprint_enabled": policy["voiceprint_enabled"],
            "requested_always_on": policy["requested_always_on"],
            "effective_mode": policy["effective_mode"],
            "always_on_allowed": policy["always_on_allowed"],
            "owner_only": owner_only,
            "listen_scope": policy.get("listen_scope", "owner_only" if owner_only else "all"),
            "blocked_reason": policy["blocked_reason"],
            "last_rejected_reason": last_rejected,
            "dropped_segments": get_dropped_segments_count(),
        }

    # ── 语音触发 ──

# @link:block FnModulesDesktopPetPetEngineOnSpeech_1fa161 = Structure
    async def _on_speech(self, event) -> None:
        """语音事件 → 校验主人标识 → 入队桌宠对话（串行队列统一消费）"""
        if not self.enabled:
            return
        try:
            payload = (event.payload or {}) if hasattr(event, "payload") else {}
            text = payload.get("text", "")
            if not text or not text.strip():
                return
            owner_verified = payload.get("owner_verified")
            speaker_role = payload.get("speaker_role")
            owner_only = self._is_owner_only()
            allow_open = speaker_role == "any" and not owner_only
            if not allow_open:
                if owner_verified is False or (speaker_role is not None and speaker_role != "owner"):
                    self._last_rejected_reason = "not_owner"
                    logger.debug("[Pet] 丢弃非主人 SPEECH_DETECTED 事件")
                    return
                if owner_verified is not True and owner_only:
                    self._last_rejected_reason = "owner_not_verified"
                    logger.info("[Pet] 已配置主人声纹，丢弃未携带 owner_verified=True 的语音事件")
                    return
            clean = text.strip()[:_MAX_VOICE_TEXT_CHARS]
            if await self._try_route_voice_to_skydive(clean, owner_verified=(owner_verified is True)):
                return
            self._last_voice_dispatch = {
                "time": time.time(),
                "text": clean,
                "target": "pet_chat",
                "mode": "chat",
                "status": "sending",
                "detail": "",
            }
            reply = await self.chat(clean)
            self._last_voice_dispatch = {
                "time": time.time(),
                "text": clean,
                "target": "pet_chat",
                "mode": "chat",
                "status": "replied" if reply else "empty",
                "detail": (reply or "")[:80],
            }
            if not reply:
                return
            await self._after_reply(reply)
        except Exception as e:
            logger.error(f"[Pet] 语音对话失败: {e}")


class _AudioPlayer:
    """可打断的 TTS 播放器

    macOS 用 afplay 子进程，Windows 用无窗口 PowerShell MediaPlayer 子进程
    （均可 terminate 实现「用户一开口就闭嘴」，且不抢前台焦点）。
    """

# @link:block FnModulesDesktopPetPetEngineInit_7968af = Structure
    def __init__(self):
        self._proc = None
        self._lock = threading.Lock()
        self._thread = None
        self._gen = 0

    @property
    def is_playing(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

# @link:block FnModulesDesktopPetPetEnginePlayAsync_d23267 = Structure
    def play_async(self, path: str) -> None:
        if not path or not isinstance(path, str) or not os.path.isfile(path):
            return
        abs_path = os.path.abspath(path)
        self.stop()
        with self._lock:
            self._gen += 1
            gen = self._gen
        self._thread = threading.Thread(target=self._play, args=(abs_path, gen), name="pet-tts-play", daemon=True)
        self._thread.start()

# @link:block FnModulesDesktopPetPetEnginePlay_c1dc59 = Structure
    def _play(self, path: str, gen: int = 0) -> None:
        proc = None
        try:
            if os.name == "nt":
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
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            stale = False
            with self._lock:
                if gen and gen != self._gen:
                    stale = True
                else:
                    self._proc = proc
            if stale:
                self._terminate_and_reap(proc)
                return
            proc.wait()
        except Exception as e:
            logger.warning(f"[Pet] 播放失败: {e}")
        finally:
            with self._lock:
                if self._proc is proc:
                    self._proc = None

    @staticmethod
    def _terminate_and_reap(proc) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except (subprocess.TimeoutExpired, OSError, TimeoutError, ValueError, RuntimeError):
                proc.kill()
                try:
                    proc.wait(timeout=0.5)
                except (subprocess.TimeoutExpired, OSError, TimeoutError, ValueError, RuntimeError):
                    pass
        except Exception as e:
            logger.debug(f"[Pet] 停止播放失败: {e}")

# @link:block FnModulesDesktopPetPetEngineStop_ebdf68 = Structure
    def stop(self) -> None:
        with self._lock:
            self._gen += 1
            proc = self._proc
            self._proc = None
        self._terminate_and_reap(proc)
