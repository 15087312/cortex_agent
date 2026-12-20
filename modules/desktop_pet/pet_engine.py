"""桌面宠物引擎 — 独立页面形态（不再作为 ChatSession）

- 桌宠已从「会话」形态改为「独立页面」：对话历史、人设、API 配置、记忆
  全部落在桌宠独立设施（data/pet.db，见 store.py / memory.py），不读写
  sessions 表的 pet_main，也不使用全局事件记忆库。
- 对话走独立 ReAct 循环（react_loop.py）：默认 direct 直答，循环本体
  由用户亲自设计后通过 build_react_loop 挂载。
- 订阅 SPEECH_DETECTED 语音事件 → 识别文本 → 循环对话 → TTS 语音回复
  + 广播 pet_reply（桌宠窗口/前端展示气泡）
"""
import asyncio
import json
import os
import threading
import time

from typing import Any, Callable, Dict, Optional

from config.settings import settings
from utils.logger import setup_logger

logger = setup_logger("pet_engine")

class PetEngine:
    """桌宠对话引擎（单例，感知系统启动时创建）"""

    _instance: Optional["PetEngine"] = None
    _lock = threading.Lock()

# @link:block FnModulesDesktopPetPetEngineInit_5fbe41 = Structure
    def __init__(self, event_bus=None):
        self._event_bus = event_bus
        self._sub_id = ""
        self._running = False
        self._client = None
        self._client_cfg = None
        self._reply_listeners = []  # (session_id, 回调) 前端/桌宠订阅回复
        self.last_reply = None       # {"time": epoch, "text": str} 桌宠窗口轮询取
        self._loop = None
        # 同 API 多模态截图短缓存（仅在视觉 API == 桌宠文本 API 时按需附原图，不做视觉文本注入）
        self._screen_img_cache: Dict[str, Any] = {"time": 0.0, "dataurl": ""}
        # 实时语音：转写文字先进缓冲，等冷却（min_think_interval）到了再合并唤醒
        self._loop_async = None
        self._pending_voice: list = []
        self._wake_task = None
        self._mic = None
        self._last_rejected_reason: str = ""
        self._player = _AudioPlayer()

# @link:block FnModulesDesktopPetPetEngineGetInstance_6ca107 = Structure
    @classmethod
    def get_instance(cls, event_bus=None):
        """端口优先取桌宠引擎：接管 ``pet_engine`` 端口 = 换掉全部调用点。

        内置单例挪进 ``_builtin_instance``，bootstrap 给这条端口的 provider 指的也是
        它 —— 指回本函数就是 端口→本函数→端口 的一调用即递归，那种接线由
        scripts/seam_catalogue.py 在生成目录时判错。
        带参数的调用点在接管后不再传参：插件自己决定用什么构造，原来的参数只喂内置实现。
        """
        from infra.tool_manager.service_registry import get_capability

        factory = get_capability("pet_engine")
        if factory is not None:
            return factory()
        return cls._builtin_instance(event_bus)

# @link:block FnModulesDesktopPetPetEngineBuiltinInstance_040e93 = Structure
    @classmethod
    def _builtin_instance(cls, event_bus=None):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls(event_bus)
        return cls._instance

# @link:block FnModulesDesktopPetPetEngineEnabled_0075bd = Structure
    @property
    def enabled(self) -> bool:
        return bool(getattr(settings, "DESKTOP_PET_ENABLED", True))

# @link:block FnModulesDesktopPetPetEngineConfig_a1c0a8 = Structure
    @property
    def config(self) -> dict:
        from modules.desktop_pet.store import PetStore
        return PetStore.get_instance().get_config()

# @link:block FnModulesDesktopPetPetEngineLoop_416a09 = Structure
    @property
    def loop(self):
        """当前 ReAct 循环（随配置懒实例化；循环本体由用户亲自设计）"""
        # 惰性导入：react_loop 对本模块只有 TYPE_CHECKING 期的类型引用
        # （react_loop.py:22，运行时不执行），故此处保持惰性即可，无环风险。
        from modules.desktop_pet.react_loop import build_react_loop
        loop_type = self.config.get("loop_type") or "direct"
        if self._loop is None or getattr(self._loop, "name", "") != loop_type:
            self._loop = build_react_loop(loop_type)
        return self._loop

    # ── 生命周期 ──

# @link:block FnModulesDesktopPetPetEngineStart_cbc17e = Structure
    def start(self) -> None:
        if self._running or not self.enabled:
            return
        self._running = True
        try:
            self._loop_async = asyncio.get_running_loop()
        except RuntimeError:
            self._loop_async = None
        # 实时监听：后端直读本机麦克风（与浏览器/窗口无关）
        self.refresh_voice()
        if self._event_bus:
            from modules.shared.events import PerceptionEventType
            self._sub_id = self._event_bus.subscribe(
                PerceptionEventType.SPEECH_DETECTED,
                async_handler=self._on_speech,
            )
            logger.info("[Pet] 桌宠已启动（独立页面形态 + 语音订阅）")
        else:
            logger.warning("[Pet] 无事件总线，语音触发不可用")

# @link:block FnModulesDesktopPetPetEngineStop_440421 = Structure
    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        # 实时语音收尾：取消待唤醒任务、关麦、停掉正在播的 TTS
        wake = getattr(self, "_wake_task", None)
        if wake is not None:
            try:
                wake.cancel()
            except Exception:
                pass
            self._wake_task = None
        mic = getattr(self, "_mic", None)
        if mic is not None:
            try:
                mic.stop()
            except Exception as _mic_err:
                logger.debug(f"[Pet] 停止麦克风失败: {_mic_err}")
        getattr(self, "_pending_voice", []).clear()
        player = getattr(self, "_player", None)
        if player is not None:
            try:
                player.stop()
            except Exception:
                pass
        if self._event_bus and self._sub_id:
            try:
                self._event_bus.unsubscribe(self._sub_id)
            except Exception as _swallowed_err:
                logger.debug(f"[stop] ignored Exception: {_swallowed_err}")
            self._sub_id = ""
        # 串行任务队列的 worker 也要收尾，否则循环关闭后它会变成 pending task
        try:
            self.task_queue.shutdown()
        except Exception as _q_err:
            logger.debug(f"[Pet] 关闭任务队列失败: {_q_err}")
        for attr in ("_client", "_memory_client"):
            cli = getattr(self, attr, None)
            if cli is not None:
                try:
                    from infra.model.config_fingerprint import close_client_session
                    close_client_session(cli)
                except Exception as _swallowed_err:
                    logger.debug(f"[stop] close {attr}: {_swallowed_err}")
                setattr(self, attr, None)
        self._client_cfg = None
        logger.info("[Pet] 桌宠已停止")

    # ── 独立 LLM client（PetConfig 的 API 配置，未配置时回退全局） ──

# @link:block FnModulesDesktopPetPetEngineClient_ef2054 = Structure
    @property
    def client(self):
        """桌宠独立模型客户端：按 PetConfig 的 api_url/key/model/format 构建。

        配置变更时自动重建（对比配置指纹），未配置的字段回退全局 settings。
        独立 API 鉴权/余额失败时，_stream_task 会临时设置 _client_override
        使用主模型配置重试本次请求。
        """
        override = getattr(self, "_client_override", None)
        if override is not None:
            return override
        from infra.model.config_fingerprint import close_client_session
        cfg = self.config
        fingerprint = (
            cfg.get("api_url", ""), cfg.get("api_key", ""), cfg.get("api_model", ""),
            cfg.get("api_format", ""), cfg.get("api_provider", ""),
        )
        if self._client is None:
            self._client = self._build_client(cfg)
            self._client_cfg = fingerprint
        elif self._client_cfg != fingerprint:
            old = self._client
            self._client = self._build_client(cfg)
            self._client_cfg = fingerprint
            close_client_session(old)
        return self._client

# @link:block FnModulesDesktopPetPetEngineBuildClient_a4cf74 = Structure
    @staticmethod
    def _build_client(cfg: dict):
        from infra.model.large_model_client import LargeModelClient
        from config.settings import settings

        api_url = cfg.get("api_url") or None
        # 桌宠配置没填 format/provider 时，必须按它自己的 api_url 推断，
        # 不能继承全局大模型设置：全局切成 Gemini 后曾把 DeepSeek 也当成
        # Gemini 调（URL 变成 ...:generateContent → 401）。
        api_format = (cfg.get("api_format") or "").strip()
        api_provider = (cfg.get("api_provider") or "").strip()
        if not api_format:
            api_format = LargeModelClient._detect_api_format(api_url or "")
        if not api_provider:
            api_provider = api_format
        return LargeModelClient(
            api_key=cfg.get("api_key") or None,
            api_url=api_url,
            api_format=api_format,
            model_name=cfg.get("api_model") or None,
            api_provider=api_provider,
            enable_thinking=settings.LARGE_MODEL_ENABLE_THINKING,
            timeout=180,
        )

    # ── 实时语音（后端麦克风）：转写累积 + 冷却唤醒 ──

# @link:block FnModulesDesktopPetPetEngineSubmitUtterance_438fac = Structure
    def submit_utterance(
        self,
        text: str,
        source: str = "mic",
        *,
        owner_verified: bool = True,
        speaker_role: str = "owner",
    ) -> None:
        """接收一段转写文字：入缓冲，等冷却后合并唤醒（线程安全）

        冷却时间 = 桌宠配置的 min_think_interval（用户自己设的那个间隔）。
        每来一句就重新计时，所以是「说完最后一句、静默满 N 秒」才唤醒。
        """
        text = (text or "").strip()
        if not text or not self._running:
            return
        if not owner_verified or (speaker_role and speaker_role != "owner"):
            self._last_rejected_reason = "not_owner"
            logger.info(f"[Pet] 丢弃未通过主人验证的语音输入 (source={source}, role={speaker_role})")
            return
        # 主人在说话 → 立刻停掉正在播的 TTS（打断）
        player = getattr(self, "_player", None)
        if player is not None:
            try:
                player.stop()
            except Exception:
                pass
        loop = self._loop_async
        if loop is None or loop.is_closed():
            self._pending_voice.append(text)
            return
        try:
            loop.call_soon_threadsafe(self._queue_utterance, text)
        except RuntimeError as e:
            logger.warning(f"[Pet] 转写入队失败，前端看不到增量文本: {e}")

# @link:block FnModulesDesktopPetPetEngineQueueUtterance_69f805 = Structure
    def _queue_utterance(self, text: str) -> None:
        self._pending_voice.append(text)
        self._reschedule_wake()

# @link:block FnModulesDesktopPetPetEngineCooldownSeconds_aaacfd = Structure
    def _cooldown_seconds(self) -> float:
        try:
            return max(0.0, float(self.config.get("min_think_interval") or 0))
        except (TypeError, ValueError):
            return 5.0

# @link:block FnModulesDesktopPetPetEngineRescheduleWake_7f0492 = Structure
    def _reschedule_wake(self) -> None:
        if not getattr(self, "_pending_voice", None):
            return
        wake = getattr(self, "_wake_task", None)
        if wake is not None and not wake.done():
            wake.cancel()
        delay = self._cooldown_seconds()
        self._wake_task = asyncio.create_task(self._wake_after(delay))

# @link:block FnModulesDesktopPetPetEngineWakeAfter_5b6d4a = Structure
    async def _wake_after(self, delay: float) -> None:
        """冷却到期：把缓冲里所有转写合并注入上下文，唤醒一轮

        冷却期间只累积、不调模型；多句一次性合并成一条用户消息，
        避免用户说三句、桌宠回三次（也避免只听到最后一句）。
        """
        try:
            if delay > 0:
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        texts, self._pending_voice = self._pending_voice, []
        merged = "\n".join(t for t in texts if t)
        if not merged:
            return
        logger.info(
            f"[Pet] 语音唤醒（{len(texts)} 段，冷却 {delay:g}s）: {merged[:60]}"
        )
        try:
            reply = await self.chat(merged)
            if reply:
                await self._after_reply(reply, user_turn=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[Pet] 语音唤醒失败: {e}")

# @link:block FnModulesDesktopPetPetEngineInterruptSpeech_ed4fd1 = Structure
    def interrupt_speech(self) -> None:
        """打断当前 TTS 播放（麦克风检测到用户开口时调用）"""
        player = getattr(self, "_player", None)
        if player is not None:
            try:
                player.stop()
            except Exception:
                pass

# @link:block FnModulesDesktopPetPetEngineRefreshVoice_e00159 = Structure
    def refresh_voice(self) -> None:
        """按集中语音策略启停常开麦克风（仅当 主人已配置 + 声纹开启 + 请求常开 时启动）"""
        if not self._running:
            return
        from modules.desktop_pet.voice.voice_policy import evaluate_voice_policy
        try:
            cfg = self.config
        except Exception:
            cfg = {}
        policy = evaluate_voice_policy(pet_config=cfg)
        want_always_on = policy["effective_mode"] == "always_on"
        mic = getattr(self, "_mic", None)
        if want_always_on:
            if mic is None:
                from modules.desktop_pet.voice.mic_listener import BackendMicListener
                mic = BackendMicListener(
                    on_utterance=self.submit_utterance,
                    on_speech_start=self.interrupt_speech,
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
        from modules.desktop_pet.voice.voice_policy import evaluate_voice_policy
        from modules.perception.voiceprint_gate import get_dropped_segments_count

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
        return {
            **mic,
            "pending": len(getattr(self, "_pending_voice", [])),
            "cooldown": self._cooldown_seconds(),
            "owner_configured": policy["owner_configured"],
            "owner_name": policy["owner_name"],
            "voiceprint_enabled": policy["voiceprint_enabled"],
            "requested_always_on": policy["requested_always_on"],
            "effective_mode": policy["effective_mode"],
            "always_on_allowed": policy["always_on_allowed"],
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
            if owner_verified is False or (speaker_role is not None and speaker_role != "owner"):
                self._last_rejected_reason = "not_owner"
                logger.info("[Pet] 丢弃非主人 SPEECH_DETECTED 事件")
                return
            if owner_verified is not True:
                from modules.desktop_pet.voice.voice_policy import evaluate_voice_policy
                policy = evaluate_voice_policy(pet_config=self.config)
                if policy["owner_configured"]:
                    self._last_rejected_reason = "owner_not_verified"
                    logger.info("[Pet] 已配置主人声纹，丢弃未携带 owner_verified=True 的语音事件")
                    return
            reply = await self.chat(text.strip())
            if not reply:
                return
            await self._after_reply(reply)
        except Exception as e:
            logger.error(f"[Pet] 语音对话失败: {e}")

    # ── 串行任务队列（所有触发源统一入队，同一时间只跑一个模型任务） ──

# @link:block FnModulesDesktopPetPetEngineTaskQueue_300389 = Structure
    @property
    def task_queue(self):
        from modules.desktop_pet.task_queue import PetTaskQueue
        return PetTaskQueue.get_instance()

    # @link:block PetChat
    async def chat(self, text: str) -> str:
        """非流式对话：入队 → worker 串行执行 ReAct 循环 → 回复文本

        语音/按键等触发与页面聊天共用同一队列，保证同一时间桌宠只跑一个模型任务。
        """
        if not self.enabled:
            return ""
        fut = None
        try:
            # @link:block Pet_Think = Think · Write
            fut = await self.task_queue.submit("chat", lambda: self.loop.run(self, text))
            if fut is None:
                return ""
            reply = await fut
            if reply:
                from modules.desktop_pet.speech import split_speech
                visible, _ = split_speech(reply)
                self.save_pair(text, visible or reply)
            return reply or ""
        except Exception as e:
            logger.error(f"[Pet] 对话失败: {e}")
            return ""
        finally:
            # 语音打断/外部取消时（CancelledError）必须取消在途 PetTask，避免后台孤儿任务继续烧 token 并堵死队列
            if fut is not None and not fut.done():
                pt = getattr(fut, "_pet_task", None)
                if pt is not None:
                    pt.cancel()

# @link:block FnModulesDesktopPetPetEngineStreamChat_3b7d61 = Structure
    async def stream_chat(self, text: str, extra_system: str = "", on_reasoning: Optional[Callable[[str], None]] = None):
        """流式对话：独立 ReAct 循环，逐 token 产出，思考过程逐段回调，结束后保存历史"""
        if not self.enabled:
            return
        # 每轮完整文本产出后注入的轮次完成标记（前端收到后结束"接收中"，准备下一轮）
        ROUND_DONE = "\x00ROUND_DONE\x00"
        TOOL_PREFIX = "\x00TOOL\x00"  # 工具事件哨兵：后续跟 JSON（tool_call/tool_result）
        SLEEP_PREFIX = "\x00SLEEP\x00"  # 休眠状态哨兵：后续跟 JSON（sleeping/seconds/reason）
        queue: "asyncio.Queue" = asyncio.Queue()
        collected: list = []

# @link:block FnModulesDesktopPetPetEngineOnToken_dc30dc = Structure
        def on_token(t: str):
            try:
                queue.put_nowait(t)
                if t != ROUND_DONE and not (isinstance(t, str) and (t.startswith(TOOL_PREFIX) or t.startswith(SLEEP_PREFIX))):
                    collected.append(t)
            except Exception as _swallowed_err:
                logger.warning(f"[on_token] 增量推送失败，前端流式文本可能缺失: {_swallowed_err}")

# @link:block FnModulesDesktopPetPetEngineOnTool_8eacd3 = Structure
        def on_tool(kind: str, info: dict):
            """ReAct 工具事件 → 哨兵 token，让 SSE 层按标准 tool 帧推送给前端。"""
            try:
                payload = dict(info)
                payload["event"] = kind
                # 用 tool_view 生成渲染意图（call 只给骨架，result 带预览）
                try:
                    from modules.thinking.tool_view import present_call, present_result
                    name = payload.get("name", "")
                    args = payload.get("args", {})
                    if kind == "tool_call":
                        payload["view"] = present_call(name, args)
                    else:
                        payload["view"] = present_result(
                            name, args, {"result": payload.get("preview", "")},
                            payload.get("status", "ok"),
                        )
                except Exception:
                    payload["view"] = None
                queue.put_nowait(TOOL_PREFIX + json.dumps(payload, ensure_ascii=False))
            except Exception as _swallowed_err:
                logger.warning(f"[on_tool] 工具事件推送失败: {_swallowed_err}")

        # 串行队列：流式对话作为任务入队，等待 worker 执行期间挂起（不占 SSE 连接），
        # 轮到本任务时才开始跑模型 —— 页面聊天/语音/定时思考统一串行。
        fut = await self.task_queue.submit(
            "stream" if (text or "").strip() else "auto_think",
            lambda: self._stream_task(text, on_token, extra_system, on_reasoning, on_tool),
        )
        if fut is None:
            return

# @link:block FnModulesDesktopPetPetEngineRunner_0358e1 = Structure
        async def _runner() -> None:
            await fut  # 任务内异常在此抛出

        task = asyncio.create_task(_runner())
        try:
            while True:
                if task.done() and queue.empty():
                    break
                try:
                    token = await asyncio.wait_for(queue.get(), timeout=0.25)
                    yield token
                except asyncio.TimeoutError:
                    continue
            # 任务异常 → 向上传播，让 SSE 层发 error 帧（绝不再把已流式推送过的 collected 重复 yield）
            await task
        except Exception as e:
            logger.error(f"[Pet] 流式对话失败: {e}")
            raise
        finally:
            # 消费结束/异常/SSE 断开（CancelledError）/生成器被关闭（GeneratorExit）：
            # 任务未跑完（排队中或执行中）则取消，worker 跳过继续下一个
            if not fut.done():
                pt = getattr(fut, "_pet_task", None)
                if pt is not None:
                    pt.cancel()
                task.cancel()

# @link:block FnModulesDesktopPetPetEngineIsAuthOrBalanceError_c60560 = Structure
    @staticmethod
    def _is_auth_or_balance_error(exc: Exception) -> bool:
        """独立 API 的鉴权/余额类错误：可回退主模型重试一次。"""
        msg = str(exc).lower()
        return any(k in msg for k in (
            "402", "401", "403",
            "insufficient balance", "insufficient_quota",
            "invalid api key", "invalid_api_key", "authentication",
            "unauthorized",
        ))

# @link:block FnModulesDesktopPetPetEngineHasIndependentApi_7d7470 = Structure
    def _has_independent_api(self) -> bool:
        """是否配置了与主模型不同的独立 API（否则回退没有意义）。"""
        try:
            cfg = self.config
            return bool(cfg.get("api_key") or cfg.get("api_url") or cfg.get("api_model"))
        except Exception:
            return False

# @link:block FnModulesDesktopPetPetEngineStreamTask_075c7f = Structure
    async def _stream_task(self, text: str, on_token: Callable[[str], None], extra_system: str = "", on_reasoning: Optional[Callable[[str], None]] = None, on_tool: Optional[Callable[[str, dict], None]] = None) -> None:
        # 持续思考循环：每轮完整文本产出即持久化（首次连同 user 落库），
        # 不等到循环结束 —— 无限循环可能永不自然结束（由用户停止/上下文上限终止）
        user_saved = False
        persisted = False
        emitted = False
        memory_scheduled = False
        self._client_override = None
        self.last_fallback_reason = ""

# @link:block FnModulesDesktopPetPetEngineOnToken_ae583f = Structure
        def _on_token(t: str) -> None:
            nonlocal emitted
            if t != "\x00ROUND_DONE\x00":
                emitted = True
            on_token(t)

# @link:block FnModulesDesktopPetPetEngineOnMessage_440824 = Structure
        def on_message(m: str, is_tool: bool = False) -> None:
            nonlocal user_saved, persisted, memory_scheduled
            try:
                # @link:block PetPersist = Retrieve · Write
                from modules.desktop_pet.store import PetStore
                store = PetStore.get_instance()
                # 主动思考模式（text 为空）不存 user 历史，只存 assistant 自言自语
                if not user_saved and text and text.strip():
                    user_history_id = store.add_history("user", text)
                    user_saved = True
                    # 记忆提炼计数：每次用户对话累加一轮，达阈值后由 assistant 产出时调度提炼
                    if self.config.get("memory_enabled", True):
                        active_pid = store.get_active_persona_id()
                        store.bump_memory_extract_count(active_pid, user_history_id)
                # 工具观察结果（[tool_name 结果] {...}）仅作为模型内部 ReAct 上下文与 ToolCard 事件，
                # 严禁作为 assistant 对话文本写入面向前端展示的 pet_history / last_reply 或误发 ROUND_DONE
                if is_tool:
                    logger.debug(f"[Pet] 工具观察（不落聊天历史）: {m[:60]}")
                    return
                # 防重护栏：主动思考产出与库内最近一条 assistant 完全相同 →
                # 模型在复述旧话，不落库（否则重开页面历史里全是同一句）
                # <say> 只是发声标记，不写入历史/气泡
                from modules.desktop_pet.speech import split_speech
                visible, _ = split_speech(m)
                m = visible or m
                if not text.strip():
                    if PetEngine._last_assistant_same_as(None, m, store):
                        logger.info("[Pet] 主动思考产出与上一条重复，跳过落库")
                        # 跳过 assistant 落库，但任由用户历史（如有）不受影响
                        return
                store.add_history("assistant", m)
                persisted = True
                self.last_reply = {"time": time.time(), "text": m}
                logger.info(f"[Pet] 思考产出: {m[:40]}")
                # 记忆提炼：按对话轮次阈值触发（默认 30 轮一次，MEMORY_EXTRACT_THRESHOLD）。
                # 达阈值时取水位线后的全部未提炼对话批量总结，成功后推进水位线、清零计数。
                # 工具观察不触发；一次 send 内只调度一次（memory_scheduled 去抖）。
                if (not is_tool and not memory_scheduled and text.strip()
                        and self.config.get("memory_enabled", True)):
                    try:
                        from modules.desktop_pet.memory_bank import PetMemoryBank
                        pid = store.get_active_persona_id()
                        bank = PetMemoryBank.get_instance()
                        if bank.should_extract(pid):
                            memory_scheduled = True
                            bank.schedule_batch_extract(
                                pid, self._get_memory_model_client(),
                            )
                    except Exception as _mem_err:
                        logger.warning(f"[Pet] 记忆提炼调度失败: {_mem_err}")
                # 通知 SSE 层一轮完整回复已产出（前端结束"接收中"，准备下一轮）
                on_token("\x00ROUND_DONE\x00")
            except Exception as ex:
                logger.error(f"[Pet] 持久化失败: {ex}")

# @link:block FnModulesDesktopPetPetEngineRunOnce_4a7c08 = Structure
        async def _run_once():
            # 桌宠独立页面形态：SSE 请求即连接存在，不做 WS 握手检查
            loop = self.loop
            run_kwargs = dict(
                on_token=_on_token, on_reasoning=on_reasoning,
                on_message=on_message, extra_system=extra_system,
            )
            # 仅在循环支持 on_tool 时传入（兼容测试桩/旧循环实现）
            try:
                import inspect
                accepts_on_tool = "on_tool" in inspect.signature(loop.run).parameters
            except Exception:
                accepts_on_tool = False
            if accepts_on_tool:
                run_kwargs["on_tool"] = on_tool
            return await loop.run(self, text, **run_kwargs)

        try:
            try:
                reply = await _run_once()
            except Exception as e:
                # 独立 API 鉴权/余额失败 → 本次请求临时回退主模型。
                # 仅在尚未产出/落库时重试，避免重复追加半截回复。
                if (not emitted and not persisted and self._has_independent_api()
                        and self._is_auth_or_balance_error(e)):
                    logger.warning(f"[Pet] 独立 API 不可用，临时回退主模型: {e}")
                    override = self._build_client({})
                    self._client_override = override
                    self.last_fallback_reason = "独立 API 不可用，已临时使用主模型"
                    try:
                        reply = await _run_once()
                    finally:
                        self._client_override = None
                        try:
                            from infra.model.config_fingerprint import close_client_session
                            close_client_session(override)
                        except Exception as _swallowed_err:
                            logger.debug(f"[_stream_task] close fallback client: {_swallowed_err}")
                else:
                    raise
            if reply:
                logger.info(f"[Pet] 流式对话完成: {text[:30]} → {reply[:60]}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[Pet] 流式任务失败: {e}")
            raise
        finally:
            # 用户消息先落库：模型报错/空回复时也不会让用户这句话消失
            if text and text.strip() and not user_saved:
                try:
                    from modules.desktop_pet.store import PetStore
                    PetStore.get_instance().add_history("user", text)
                except Exception as ex:
                    logger.error(f"[Pet] 用户消息持久化失败: {ex}")

# @link:block FnModulesDesktopPetPetEngineGetMemoryModelClient_d7afba = Structure
    def _get_memory_model_client(self):
        """记忆提炼使用的模型：统一走主模型，避免桌宠独立 key 失效导致记忆不落库。"""
        if getattr(self, "_memory_client", None) is None:
            try:
                self._memory_client = self._build_client({})
            except Exception as e:
                logger.warning(f"[Pet] 记忆提炼模型初始化失败: {e}")
                return None
        return self._memory_client

    # ── 循环可用的能力（供 PetReactLoop 实现调用） ──

# @link:block FnModulesDesktopPetPetEngineBuildContext_a423dd = Structure
    async def build_context(self, query: str = "") -> str:
        """上下文：时间/用户身份 + 感知环境（仅自主探索开启时）+ 桌宠独立记忆（不用全局事件库）"""
        extras = []
        try:
            from datetime import datetime
            from config.settings import settings as _cfg
            extras.append(f"【当前时间】{datetime.now().strftime('%Y-%m-%d %H:%M')}")
            extras.append(f"【对话对象】{getattr(_cfg, 'USER_NAME', '用户') or '用户'}")
        except Exception as _swallowed_err:
            logger.warning(f"[build_context] 上下文片段获取失败，prompt 将缺少该部分: {_swallowed_err}")
        # 自主探索关闭时不采集屏幕/窗口/剪贴板等感知内容，避免隐私被动注入上下文。
        if self.config.get("self_exploration_enabled", False):
            try:
                from modules.thinking.context.sources.perception_source import PerceptionSource
                frag = await PerceptionSource().collect()
                if frag and getattr(frag, "content", ""):  # type: ignore[arg-type]
                    extras.append(frag.content)
            except Exception as _swallowed_err:
                logger.warning(f"[build_context] 上下文片段获取失败，prompt 将缺少该部分: {_swallowed_err}")
        try:
            from modules.desktop_pet.memory import PetMemory
            from modules.desktop_pet.store import PetStore
            # memory_enabled 开关：关闭时跳过记忆检索
            if self.config.get("memory_enabled", True):
                store = PetStore.get_instance()
                pid = store.get_active_persona_id()
                persona = store.get_persona(pid) or {}
                # 桌宠循环设计：记忆只返回 top2（最大两条），与 8k 上下文匹配
                mems = await PetMemory.get_instance().retrieve(
                    query=query or "用户与桌宠互动", max_results=2
                )
                if mems:
                    lines = ["【桌宠手动记忆】（独立记忆库，仅作参考）"]
                    for i, ev in enumerate(mems, 1):
                        try:
                            from datetime import datetime
                            date = datetime.fromtimestamp(float(ev.get("created_at", 0) or 0)).strftime("%Y-%m-%d")
                        except Exception:
                            date = "未知日期"
                        lines.append(f"  [{i}] (日期={date}) {str(ev.get('text', ''))[:120]}")
                    extras.append("\n".join(lines))

                # 独立事件记忆库 + 因果图（按人设隔离，自动提炼）
                try:
                    from modules.desktop_pet.memory_bank import PetMemoryBank
                    bank = PetMemoryBank.get_instance()
                    events = await bank.retrieve(
                        pid, query or "用户与桌宠互动", max_results=2
                    )
                    if events:
                        lines = [
                            f"【桌宠记忆库（自动提炼 · 人设：{persona.get('name', '')}）】"
                        ]
                        for ev in events:
                            fact = (
                                getattr(ev, "fact", "")
                                or getattr(ev, "thought", "")
                                or getattr(ev, "lesson", "")
                                or ""
                            ).strip()
                            if not fact:
                                continue
                            date = (getattr(ev, "time", "") or "")[:10]
                            lines.append(f"  - [{date}] {fact[:160]}")
                        if len(lines) > 1:
                            extras.append("\n".join(lines))
                    causal = bank.causal_context(pid, query or "", limit=4)
                    if causal:
                        extras.append(
                            "【因果关联（自动提炼 · 按人设隔离）】\n"
                            + "\n".join(f"  - {x}" for x in causal)
                        )
                except Exception as _mem_err:
                    logger.warning(f"[build_context] 事件记忆/因果图检索失败，prompt 缺少记忆上下文: {_mem_err}")
        except Exception as _swallowed_err:
            logger.warning(f"[build_context] 上下文片段获取失败，prompt 将缺少该部分: {_swallowed_err}")
        return "\n\n".join(extras)

    # ── 同 API 多模态直传判定（不再做独立的视觉文本注入） ──

    _SCREEN_IMG_CACHE_TTL = 8.0

# @link:block FnModulesDesktopPetPetEngineIsVisionSameAsTextApi_5e2a91 = Structure
    def is_vision_same_as_text_api(self) -> bool:
        """判断云端视觉 API 与桌宠当前文本 API 是否一致。

        - 一致时：本轮消息可按标准多模态格式（image_url / image）随文本一起附屏截图，
          不额外多调一次独立视觉 API。
        - 不一致时：绝不自动调用视觉 API，仅由桌宠按需调用 understand_screen 工具。
        """
        try:
            if getattr(self, "_client_override", None) is not None:
                return settings.vision_matches_text_api("large")
            cfg = self.config or {}
            return settings.vision_matches_text_api(
                "large",
                api_url=str(cfg.get("api_url") or ""),
                api_key=str(cfg.get("api_key") or ""),
                model_name=str(cfg.get("api_model") or ""),
            )
        except Exception:
            return False

# @link:block FnModulesDesktopPetPetEngineCaptureScreenImageDataurl_91b4c2 = Structure
    def capture_screen_image_dataurl(self, max_width: int = 1024) -> Optional[str]:
        """截取屏幕并编码为标准 JPEG dataURL（供同 API 多模态随消息直传）。"""
        now = time.time()
        cache = getattr(self, "_screen_img_cache", None)
        if cache and cache.get("dataurl") and (now - cache.get("time", 0.0) < self._SCREEN_IMG_CACHE_TTL):
            return cache["dataurl"]
        try:
            import base64
            import io
            from PIL import Image
            from utils.screen_capture import capture_screen_bytes

            raw = capture_screen_bytes(max_width=max_width)
            if not raw:
                return None
            img = Image.open(io.BytesIO(raw)).convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=80)
            dataurl = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
            self._screen_img_cache = {"time": time.time(), "dataurl": dataurl}
            return dataurl
        except Exception as e:
            logger.debug(f"[Pet] 同 API 屏幕截屏编码失败: {e}")
            return None

# @link:block FnModulesDesktopPetPetEngineBuildMessages_d7f109 = Structure
    def build_messages(self, text: str, extra_system: str = ""):
        """独立历史（最近 max_history 条，默认 8）+ 配置化桌宠人设 + 用户消息。
        text 为空时 = 主动思考模式：不加 user 消息，让模型自己决定说什么。"""
        from infra.model.base_model import ChatMessage

        cfg = {}
        try:
            cfg = self.config
        except Exception:
            logger.warning("[Pet] 读取桌宠配置失败，使用默认人设")

        history = []
        try:
            from modules.desktop_pet.store import PetStore
            limit = int(cfg.get("max_history") or 8)
            for m in PetStore.get_instance().get_history(limit=max(1, limit)):
                role = m.get("role")
                content = m.get("content")
                if role in ("user", "assistant") and content:
                    history.append(ChatMessage(role=role, content=content))
        except Exception as _swallowed_err:
            logger.warning(f"[build_messages] 上下文获取失败，prompt 将缺少该部分: {_swallowed_err}")

        system = cfg.get("persona") or (
            "你是桌面上的 AI 桌宠助手，像 Siri 一样用语音和用户交流。"
            "性格友善、可爱、贴心。回答要简短自然（通常一两句话），适合语音朗读。"
            "用中文回答。"
        )
        # 输出规则：正文只写说出口的话；内心活动不写进正文，避免气泡里全是画外音。
        system = system + (
            "\n\n【输出规则】\n"
            "- 正文只写要对主人说的话，不要写内心独白、观察、回忆、计划、犹豫等画外音；\n"
            "- 说出口的话可以包在 <say>…</say> 里（会被语音朗读）；用户正在说话时也可以直接用正文回答；\n"
            "- 自己安静思考时，没有想说的就保持沉默，不要用内心独白填充正文。\n"
            "示例：<say>你今天看起来好累，要不要休息一下？</say>"
        )
        # 自主探索开关：关闭时不注入探索提示、不自动截屏，并明确隐私边界。
        exploration_on = bool(cfg.get("self_exploration_enabled", False))
        if exploration_on:
            system = system + (
                "\n\n【自主探索 · 当前开启】\n"
                "- 可以在有分寸的前提下主动查看屏幕、本地文件和搜索网络，用来更好地理解主人；\n"
                "- 不要翻看与当前话题无关的隐私内容，也不要主动打开密码、聊天记录等敏感内容。\n"
            )
            # 屏幕截图是系统自动附带的上下文，不是用户特意发送的新消息。
            # 明确告诉模型，避免它每次回复都复述「你发了截图 / 我看到了屏幕」。
            system = system + (
                "\n\n【关于屏幕截图】\n"
                "- 系统在自动调用/主动思考时会自动截取当前屏幕，并随本轮消息一起发送给你；\n"
                "- 这是系统行为，不是用户特意发送的截图，也不代表用户在向你展示屏幕；\n"
                "- 不要每次回复都特地提及截图、屏幕或「你发了截图」，"
                "除非当前话题确实与屏幕内容有关。\n"
            )
        if extra_system:
            system = system + "\n\n" + extra_system
        # 隐私边界放在最后：即使人设或外部注入的 extra_system 提到探索，也以本段为准。
        if not exploration_on:
            system = system + (
                "\n\n【隐私边界 · 自主探索已关闭】\n"
                "- 不要主动查看屏幕、窗口、剪贴板、本地文件，也不要主动搜索网络；\n"
                "- 不要主动引用或提及之前自动采集的屏幕、窗口或文件细节；\n"
                "- 只使用当前对话、记忆和基础工具；即使人设里写了「探索/观察」，本段优先；\n"
                "- 如果主人要求查看屏幕/文件或搜索，告诉主人需要先在设置里打开「自主探索」。\n"
            )
        msgs = [ChatMessage(role="system", content=system)] + history
        if text and text.strip():
            msgs.append(ChatMessage(role="user", content=text))
        else:
            # 主动思考：spark 等本地服务器对「assistant 结尾续写」的请求会返回空
            # content/reasoning（实测 real[:6] 以 assistant 结尾 → 完全空回）。
            # 补一条弱引导 user 消息触发正式输出（仅本轮请求使用，不落库）。
            if exploration_on:
                guide = (
                    "（主人这会儿没说话。你可以感受一下当前氛围，看看他在忙什么、在看什么；"
                    "或者去看看用户的电脑都有什么东西，亦或探索搜索自己喜欢的东西。"
                    "有想聊的再用 <say>…</say> 轻声搭话，没什么想说的就保持沉默，不要输出内心独白。）"
                )
            else:
                guide = (
                    "（主人这会儿没说话。你可以安静陪着，回想刚才的对话；"
                    "有想聊的再用 <say>…</say> 轻声搭话，没什么想说的就保持沉默，"
                    "不要输出内心独白，也不要主动查看屏幕、文件或搜索。）"
                )
            msgs.append(ChatMessage(role="user", content=guide))
        return msgs

# @link:block FnModulesDesktopPetPetEngineSavePair_777b9e = Structure
    def save_pair(self, text: str, reply: str) -> None:
        """写入桌宠独立历史（pet.db，不再写 sessions 表）"""
        try:
            from modules.desktop_pet.store import PetStore
            store = PetStore.get_instance()
            store.add_history("user", text)
            store.add_history("assistant", reply)
        except Exception as e:
            # 桌宠历史的唯一落库点：失败会让整段对话从历史中消失
            logger.warning(f"[Pet] 对话历史落库失败: {e}", exc_info=True)

# @link:block FnModulesDesktopPetPetEngineEmitReply_5140bb = Structure
    async def emit_reply(self, reply: str) -> None:
        """广播回复（统一推送出口；历史已由 save_pair 持久化，不重复落库）"""
        try:
            from modules.thinking.frontend_channel import push_content
            await push_content(
                "pet",
                msg_type="pet",
                event="pet_reply",
                content=reply,
                role="assistant",
                data={"session_id": "pet"},
                persist=False,
            )
        except Exception as e:
            logger.warning(f"[Pet] 广播回复失败，前端看不到回复气泡: {e}", exc_info=True)

# @link:block FnModulesDesktopPetPetEngineAfterReply_0aef08 = Structure
    async def _after_reply(self, reply: str, user_turn: bool = True) -> None:
        """回复后：只朗读 <say> 内容 + 广播完整文本（气泡显示全部）

        发声规则（桌宠自己决定）：
        - 打了 <say> 标签 → 只读标签内的内容，其余是内心独白
        - 没打标签 + 用户刚说话 → 整段当回答读出来
        - 没打标签 + 自己思考 → 内心独白，不朗读
        """
        from modules.desktop_pet.speech import clean_for_tts, has_say, split_speech
        visible, spoken = split_speech(reply)
        if not has_say(reply):
            auto_speak = False
            try:
                from modules.desktop_pet.store import PetStore
                auto_speak = bool(PetStore.get_instance().get_config().get("auto_speak"))
            except Exception as e:
                logger.debug(f"[Pet] 读取 auto_speak 配置失败: {e}")
            # 开关打开后，每次文本输出都朗读（包括自主思考的回复）；
            # 显式 <say> 标记仍然优先，只朗读标记内容。
            spoken = visible if (user_turn or auto_speak) else ""
        self.last_reply = {"time": time.time(), "text": visible or reply}
        tts_text = clean_for_tts(spoken)

        # 实时语音：把状态机从 THINKING 推进到 SPEAKING，并在 TTS 就绪时推 URL 给前端。
        # 没有活跃的实时语音管线时这些调用是 no-op（半双工路径不受影响）。
        notify_reply_started: Any = None
        notify_tts_ready: Any = None
        notify_tts_finished: Any = None
        realtime_active = False
        try:
            from modules.desktop_pet.voice.pipeline import (
                notify_reply_started, notify_tts_ready, notify_tts_finished,
                has_active_pipeline,
            )
            notify_reply_started()
            # 全双工连接存在时音频只经 WS 推给浏览器播放，避免本地 afplay 双播放
            realtime_active = has_active_pipeline()
        except Exception as e:
            logger.warning(f"[Pet] 实时语音通知不可用: {e}")

        if tts_text:
            try:
                from modules.desktop_pet.voice import tts as pet_tts
                path = await asyncio.to_thread(pet_tts.synthesize, tts_text)
                player = getattr(self, "_player", None)
                if path and player is not None and not realtime_active:
                    player.play_async(path)
                if path and notify_tts_ready:
                    notify_tts_ready(path)
            except Exception as e:
                logger.warning(f"[Pet] TTS 失败，用户听不到回复: {e}", exc_info=True)
                if notify_tts_finished:
                    notify_tts_finished()
        elif notify_tts_finished:
            # 无需播报（内心独白）→ 直接回 IDLE，避免状态机卡住
            notify_tts_finished()
        await self.emit_reply(visible or reply)

# @link:block FnModulesDesktopPetPetEngineIsActive_71f960 = Structure
    def is_active(self) -> bool:
        return self._running

# @link:block FnModulesDesktopPetPetEngineLastAssistantSameAs_6f3911 = Structure
    @staticmethod
    def _last_assistant_same_as(engine_self, message: str, store) -> bool:
        """主动思考防重轴缘：库内最近一条 assistant 是否与 message 内容一致

        纯函数路径，便于测试直接调用（不走实例生命周期/队列/事件总线）。
        基于最新一条 assistant 做比对（get_history 已改为取最新 N 条）。
        """
        try:
            rows = store.get_history(limit=10)
            if not rows:
                return False
            last_assistant = None
            for r in reversed(rows):
                if r.get("role") == "assistant" and r.get("content"):
                    last_assistant = r.get("content")
                    break
            if not last_assistant:
                return False
            return last_assistant.strip() == message.strip()
        except Exception:
            return False

class _AudioPlayer:
    """可打断的 TTS 播放器

    macOS 用 afplay 子进程（可以 terminate 实现「用户一开口就闭嘴」）；
    Windows/其他平台退回到系统默认播放器（不可打断）。
    """

# @link:block FnModulesDesktopPetPetEngineInit_7968af = Structure
    def __init__(self):
        self._proc = None
        self._lock = threading.Lock()
        self._thread = None
        self._gen = 0

# @link:block FnModulesDesktopPetPetEnginePlayAsync_d23267 = Structure
    def play_async(self, path: str) -> None:
        if not path or not os.path.exists(path):
            return
        self.stop()
        with self._lock:
            self._gen += 1
            gen = self._gen
        self._thread = threading.Thread(target=self._play, args=(path, gen), name="pet-tts-play", daemon=True)
        self._thread.start()

# @link:block FnModulesDesktopPetPetEnginePlay_c1dc59 = Structure
    def _play(self, path: str, gen: int = 0) -> None:
        proc = None
        try:
            if os.name == "nt":
                os.startfile(path)  # type: ignore[attr-defined]  # noqa: S606
                return
            import subprocess
            proc = subprocess.Popen(
                ["afplay", path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            with self._lock:
                if gen and gen != self._gen:
                    proc.terminate()
                    return
                self._proc = proc
            proc.wait()
        except Exception as e:
            logger.warning(f"[Pet] 播放失败: {e}")
        finally:
            with self._lock:
                if self._proc is proc:
                    self._proc = None

# @link:block FnModulesDesktopPetPetEngineStop_ebdf68 = Structure
    def stop(self) -> None:
        with self._lock:
            self._gen += 1
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception as e:
                logger.debug(f"[Pet] 停止播放失败: {e}")

# @link:block FnModulesDesktopPetPetEngineGetRunningPetEngine_d68325 = Structure
def get_running_pet_engine() -> Optional[PetEngine]:
    """已经在跑的桌宠引擎；没启动就返回 None —— **不**顺手创建一个。

    端口被插件接管时「在跑的那个」归插件说了算，所以先问端口。但内置的 provider 就是
    ``_builtin_instance``，问它一次就当场建实例：这两个调用点都是高频只读轮询，凭空创建
    一个没绑事件总线的单例会吞掉后续 start() 的语音订阅。所以认得出 provider 还是内置
    那个时，直接读 ``_instance``。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("pet_engine")
    if factory is not None and factory != PetEngine._builtin_instance:
        return factory()
    return PetEngine._instance

