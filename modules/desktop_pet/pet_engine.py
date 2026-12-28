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
import sqlite3
import json
import math
import os
import threading
import time

from typing import Any, Callable, Dict, Optional

from config.settings import settings
from utils.logger import setup_logger
from modules.desktop_pet.pet_context_mixin import PetContextMixin
from modules.desktop_pet.pet_voice_mixin import PetVoiceMixin, _AudioPlayer

logger = setup_logger("pet_engine")

_MAX_EVENT_LISTENERS = 64

class PetEngine(PetVoiceMixin, PetContextMixin):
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
        # 实时语音：转写文字先进缓冲，短防抖合句后自动发送（不再卡在 30s 自主思考间隔）
        self._loop_async: Optional[asyncio.AbstractEventLoop] = None
        self._pending_voice: list = []
        self._wake_task: Optional[asyncio.Task[Any]] = None
        self._mic = None
        self._last_rejected_reason: str = ""
        self._voice_channel: str = "chat"
        self._voice_auto_execute: bool = True
        self._last_voice_dispatch: Optional[Dict[str, Any]] = None
        self._player = _AudioPlayer()
        self._event_listeners: set = set()
        self._event_listeners_lock = threading.Lock()
        self.last_submitted_history_id: int = 0
        self.last_chat_error: str = ""
        # 定时自驱单次循环（替代 while True 无限循环）：每轮结束后用 call_later 定时拉起下一轮
        self._auto_think_timer: Optional[asyncio.TimerHandle] = None
        self._auto_think_epoch: int = 0

    def subscribe_events(self, maxsize: int = 64):
        """订阅桌宠实时消息/回复事件（返回 (loop, queue) 句柄，供 SSE /stream/pet/events 使用）。"""
        lock = getattr(self, "_event_listeners_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._event_listeners_lock = lock
        listeners = getattr(self, "_event_listeners", None)
        if listeners is None:
            listeners = set()
            self._event_listeners = listeners
        try:
            qsize = int(64 if isinstance(maxsize, bool) else maxsize)
        except (TypeError, ValueError):
            qsize = 64
        qsize = max(1, min(256, qsize))
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue(maxsize=qsize)
        handle = (loop, q)
        with lock:
            closed = [h for h in listeners if h[0].is_closed()]
            for h in closed:
                listeners.discard(h)
            if len(listeners) >= _MAX_EVENT_LISTENERS:
                raise RuntimeError("桌宠事件订阅数已达上限")
            listeners.add(handle)
        return handle

    def unsubscribe_events(self, handle) -> None:
        lock = getattr(self, "_event_listeners_lock", None)
        listeners = getattr(self, "_event_listeners", None)
        if lock is None or listeners is None:
            return
        with lock:
            listeners.discard(handle)

    def _emit_pet_event(self, event: str, data: dict) -> None:
        """向所有已连接的桌宠页面/悬浮窗 SSE 订阅者实时广播事件（线程安全，非阻塞）。"""
        lock = getattr(self, "_event_listeners_lock", None)
        listeners_ref = getattr(self, "_event_listeners", None)
        if lock is None or listeners_ref is None:
            return
        payload = {"event": str(event), "data": dict(data or {})}
        with lock:
            listeners = list(listeners_ref)
        for loop, q in listeners:
            if loop.is_closed():
                self.unsubscribe_events((loop, q))
                continue

            def _push(target_q=q, item=payload):
                try:
                    if target_q.full():
                        try:
                            target_q.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                    target_q.put_nowait(item)
                except (asyncio.QueueFull, RuntimeError) as _exc:
                    logger.debug("[PetEngine] 推送事件队列跳过: %s", _exc)

            try:
                loop.call_soon_threadsafe(_push)
            except RuntimeError:
                self.unsubscribe_events((loop, q))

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
        self.cancel_auto_think_timer()
        # 实时语音收尾：取消待唤醒任务、关麦、停掉正在播的 TTS
        wake = getattr(self, "_wake_task", None)
        if wake is not None:
            try:
                wake.cancel()
            except RuntimeError as _exc:
                logger.debug("[stop] 取消唤醒任务失败: %s", _exc)
            self._wake_task = None
        mic = getattr(self, "_mic", None)
        if mic is not None:
            try:
                mic.stop()
            except (OSError, RuntimeError, AttributeError, ValueError) as _mic_err:
                logger.debug(f"[Pet] 停止麦克风失败: {_mic_err}")
        getattr(self, "_pending_voice", []).clear()
        player = getattr(self, "_player", None)
        if player is not None:
            try:
                player.stop()
            except (OSError, RuntimeError) as _exc:
                logger.debug("[stop] 停止播放器失败: %s", _exc)
        try:
            self.reset_continuous_visual_context()
        except Exception as _sck_err:
            logger.debug("[stop] 清理桌宠持续视觉上下文与共享 SCK 失败: %s", _sck_err)
        if self._event_bus and self._sub_id:
            try:
                self._event_bus.unsubscribe(self._sub_id)
            except (OSError, RuntimeError, AttributeError, ValueError) as _swallowed_err:
                logger.debug(f"[stop] ignored Exception: {_swallowed_err}")
            self._sub_id = ""
        # 串行任务队列的 worker 也要收尾，否则循环关闭后它会变成 pending task
        try:
            self.task_queue.shutdown()
        except (OSError, RuntimeError, AttributeError, ValueError) as _q_err:
            logger.debug(f"[Pet] 关闭任务队列失败: {_q_err}")
        for attr in ("_client", "_memory_client"):
            cli = getattr(self, attr, None)
            if cli is not None:
                try:
                    from infra.model.config_fingerprint import close_client_session
                    close_client_session(cli)
                except (ImportError, OSError, RuntimeError, AttributeError) as _swallowed_err:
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
        if api_url and not cfg.get("api_key"):
            default_url = settings.resolve_model_tier("large").get("base_url") or ""
            if api_url.rstrip("/") != default_url.rstrip("/"):
                raise ValueError("桌宠独立服务地址需要单独配置 API Key")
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

    # 语音自动发送最大合句防抖（秒）：避免把 30s 自主后台思考间隔误当成语音发送延迟
    _VOICE_SEND_MAX_DELAY_S = 0.8


    # ── 串行任务队列（所有触发源统一入队，同一时间只跑一个模型任务） ──

# @link:block FnModulesDesktopPetPetEngineTaskQueue_300389 = Structure
    @property
    def task_queue(self):
        from modules.desktop_pet.task_queue import PetTaskQueue
        return PetTaskQueue.get_instance()

    def cancel_auto_think_timer(self) -> None:
        """取消待触发的下一次定时主动思考，并递增 epoch 使已排队回调失效。"""
        self._auto_think_epoch = int(getattr(self, "_auto_think_epoch", 0) or 0) + 1
        timer = getattr(self, "_auto_think_timer", None)
        if timer is not None:
            try:
                timer.cancel()
            except (RuntimeError, AttributeError) as _exc:
                logger.debug("[PetEngine] 取消自主思考定时器跳过: %s", _exc)
            self._auto_think_timer = None

    def _schedule_auto_think_timer(self, delay_s: float) -> None:
        """在单次循环结束后，用单次定时器（call_later）延迟启动下一轮主动思考。"""
        if not self.enabled:
            return
        try:
            cfg = self.config
        except Exception:
            cfg = {}
        if int(cfg.get("max_loop_rounds") or 0) != 0:
            return
        self.cancel_auto_think_timer()
        epoch = int(getattr(self, "_auto_think_epoch", 0) or 0)
        ev_loop: Optional[asyncio.AbstractEventLoop]
        try:
            ev_loop = asyncio.get_running_loop()
        except RuntimeError:
            ev_loop = getattr(self, "_loop_async", None)
        if ev_loop is None or ev_loop.is_closed():
            return
        try:
            raw_d = float(5.0 if isinstance(delay_s, bool) else (delay_s or 0.0))
            delay = max(0.0, min(86400.0, raw_d)) if math.isfinite(raw_d) else 5.0
        except (TypeError, ValueError):
            delay = 5.0

        def _fire() -> None:
            if getattr(self, "_auto_think_epoch", 0) != epoch:
                return
            self._auto_think_timer = None
            if not self.enabled:
                return
            asyncio.create_task(self._run_scheduled_auto_think(epoch))

        self._auto_think_timer = ev_loop.call_later(delay, _fire)
        logger.info(f"[Pet] 已预约下一轮定时思考：{delay:.1f}s 后启动")

    async def _speak_proactive_text(self, tts_text: str) -> None:
        """后台主动思考发声：优先走全双工 WS 推送，否则本地播放器播放。"""
        if not tts_text:
            return
        notify_tts_ready: Any = None
        realtime_active = False
        try:
            from modules.desktop_pet.voice.pipeline import (
                has_active_pipeline,
                notify_tts_ready as _notify_tts_ready,
            )
            notify_tts_ready = _notify_tts_ready
            realtime_active = has_active_pipeline()
        except (ImportError, RuntimeError, AttributeError) as e:
            logger.debug(f"[Pet] 后台发声检查实时语音状态失败: {e}")
        try:
            from modules.desktop_pet.voice import tts as pet_tts
            path = await asyncio.to_thread(pet_tts.synthesize, tts_text)
            if not path:
                return
            player = getattr(self, "_player", None)
            if player is not None and not realtime_active:
                player.play_async(path)
            if realtime_active and notify_tts_ready:
                notify_tts_ready(path)
        except (ImportError, OSError, RuntimeError, ValueError) as e:
            logger.warning(f"[Pet] 后台主动思考 TTS 失败: {e}")

    async def _run_scheduled_auto_think(self, epoch: int) -> None:
        """由单次定时器触发的一轮主动思考；完成后再按最新配置预约下一轮。"""
        if getattr(self, "_auto_think_epoch", 0) != epoch or not self.enabled:
            return
        cfg = self.config
        if int(cfg.get("max_loop_rounds") or 0) != 0:
            return
        exploration_on = bool(cfg.get("self_exploration_enabled", False))
        extra_system = (
            "【主动思考——延续 / 反思 / 暂停】\n"
            "目前没有用户的新输入。这是你自己的主动思考时间；思考过程由系统单独展示，"
            "正文只写说出口的话：\n"
            "- 回想当前对话和主人的状态，判断此刻是否适合开口\n"
            "- 如果有想说的，用 <say>…</say> 轻声搭话、自然追问或分享刚发现的事\n"
            "- 对之前的对话或行为可以在心里反思，但不要写成正文独白\n"
            + (
                "- 可以主动看看屏幕、本地文件或搜索你感兴趣的东西，用工具探索这个世界\n"
                if exploration_on else
                "- 不要主动查看屏幕、本地文件或搜索网络；只基于当前对话和记忆思考\n"
            )
            + "- 暂停对话：如果你暂时没什么想说的，直接输出空文本，"
            "系统会给你一段安静的休息时间，等你有新想法或新话题时再继续\n"
        )

        def _on_proactive_message(m: str, is_tool: bool = False) -> None:
            if is_tool:
                return
            try:
                from modules.desktop_pet.store import PetStore
                from modules.desktop_pet.speech import split_speech

                store = PetStore.get_instance()
                visible, _ = split_speech(m)
                clean = (visible or m).strip()
                if not clean:
                    return
                if PetEngine._last_assistant_same_as(None, clean, store):
                    logger.info("[Pet] 定时思考产出与上一条重复，跳过落库与广播")
                    return
                now_ts = time.time()
                aid = store.add_history("assistant", clean)
                self.last_reply = {"time": now_ts, "text": clean}
                self._emit_pet_event(
                    "message",
                    {
                        "id": int(aid or 0),
                        "role": "assistant",
                        "content": clean,
                        "source": "chat",
                        "created_at": now_ts,
                    },
                )
                self._emit_pet_event("reply", {"time": now_ts, "text": clean})
                # 后台主动思考发声：仅在 voice_enabled 与 proactive_speak 同时开启时触发
                _cfg = store.get_config()
                if bool(_cfg.get("voice_enabled")) and bool(_cfg.get("proactive_speak")):
                    from modules.desktop_pet.speech import resolve_spoken_text
                    _tts_text = resolve_spoken_text(
                        m,
                        voice_enabled=True,
                        auto_speak=bool(_cfg.get("auto_speak")),
                        user_turn=False,
                    )
                    if _tts_text:
                        try:
                            _loop = asyncio.get_running_loop()
                            _loop.create_task(self._speak_proactive_text(_tts_text))
                        except RuntimeError:
                            pass
            except Exception as ex:
                logger.error(f"[Pet] 定时思考持久化失败: {ex}")

        async def _one_proactive_cycle() -> str:
            import inspect

            loop = self.loop
            sig: Any
            try:
                sig = inspect.signature(loop.run).parameters
            except (TypeError, ValueError, AttributeError):
                sig = {}
            run_kwargs: Dict[str, Any] = {}
            if "on_message" in sig:
                run_kwargs["on_message"] = _on_proactive_message
            if "extra_system" in sig:
                run_kwargs["extra_system"] = extra_system
            if "skip_initial_wait" in sig:
                run_kwargs["skip_initial_wait"] = True
            return await loop.run(self, "", **run_kwargs)

        try:
            fut = await self.task_queue.submit("auto_think", _one_proactive_cycle)
            if fut is None:
                return
            await fut
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error(f"[Pet] 定时思考执行失败: {e}")
            return

        if getattr(self, "_auto_think_epoch", 0) == epoch and self.enabled:
            try:
                raw_delay = getattr(self.loop, "_last_next_delay", 0.0)
                delay = float(0.0 if isinstance(raw_delay, bool) else (raw_delay or 0.0))
                if not math.isfinite(delay):
                    delay = 0.0
            except (TypeError, ValueError):
                delay = 0.0
            if delay <= 0:
                try:
                    raw_iv = self.config.get("min_think_interval")
                    iv = float(0.0 if isinstance(raw_iv, bool) else (raw_iv or 0.0))
                    delay = max(0.0, iv) if math.isfinite(iv) else 5.0
                except (TypeError, ValueError):
                    delay = 5.0
            self._schedule_auto_think_timer(delay)

    # @link:block PetChat
    async def chat(self, text: str) -> str:
        """非流式对话：入队 → worker 串行执行单轮 ReAct → 回复文本

        语音/悬浮窗/按键等触发与页面聊天共用同一队列，保证同一时间桌宠只跑一个模型任务。
        """
        if not self.enabled:
            return ""
        self.cancel_auto_think_timer()
        self.last_chat_error = ""
        fut = None

        # @link:block Pet_Think = Think
        async def _run_chat_once():
            import inspect

            loop = self.loop
            try:
                accepts_max_rounds = "max_rounds" in inspect.signature(loop.run).parameters
            except (TypeError, ValueError, AttributeError):
                accepts_max_rounds = False
            run_kwargs = {"max_rounds": 1} if accepts_max_rounds else {}
            try:
                return await loop.run(self, text, **run_kwargs)
            except Exception as e:
                if self._has_independent_api() and self._is_auth_or_balance_error(e):
                    logger.warning(f"[Pet] chat 独立 API 不可用，临时回退主模型: {e}")
                    override = self._build_client({})
                    self._client_override = override
                    try:
                        return await loop.run(self, text, **run_kwargs)
                    finally:
                        self._client_override = None
                        try:
                            from infra.model.config_fingerprint import close_client_session
                            close_client_session(override)
                        except (ImportError, OSError, RuntimeError, AttributeError) as _swallowed_err:
                            logger.debug(f"[chat] close fallback client: {_swallowed_err}")
                raise

        try:
            fut = await self.task_queue.submit("chat", _run_chat_once)
            if fut is None:
                return ""
            reply = await fut
            # @link:block Pet_Write = Write
            if reply:
                from modules.desktop_pet.speech import split_speech
                visible, _ = split_speech(reply)
                clean = (visible or reply).strip()
                self.save_pair(text, clean or reply)
                if clean:
                    self.last_reply = {"time": time.time(), "text": clean}
                if self.config.get("memory_enabled", True):
                    try:
                        from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory
                        from modules.desktop_pet.store import PetStore

                        pid = PetStore.get_instance().get_active_persona_id()
                        sm = SkydivePetMemory.get_instance()
                        sm.log_turn(pid, "user", text, source="chat")
                        sm.log_turn(pid, "assistant", clean or reply, source="chat")
                    except (sqlite3.Error, ImportError, OSError) as _mem_err:
                        logger.warning(f"[Pet] chat Skydive 记忆写入失败: {_mem_err}")
            return reply or ""
        except Exception as e:
            self.last_chat_error = str(e)
            logger.error(f"[Pet] 对话失败: {e}")
            return ""
        finally:
            # 语音打断/外部取消时（CancelledError）必须取消在途 PetTask，避免后台孤儿任务继续烧 token 并堵死队列
            if fut is not None and not fut.done():
                pt = getattr(fut, "_pet_task", None)
                if pt is not None:
                    pt.cancel()

    async def send_and_continue(self, text: str, *, wait_for_reply: bool = True) -> str:
        """悬浮窗统一发送入口：单轮执行 + 定时再启动，用户输入毫秒级落库与实时推送。

        - 入口即刻取消待触发的定时思考，写入 pet_history(role='user') 并通过 SSE 广播；
        - 新消息到达时通过 PetTaskQueue(kind='chat_loop') 立即抢占在途任务；
        - wait_for_reply=False 时立即返回，由后台任务完成本轮回复并推送 SSE；
        - 本轮完成后按 next_delay 预约下一次单次定时器，不再用 while 无限循环占住队列。
        """
        if not self.enabled:
            return ""
        self.cancel_auto_think_timer()
        schedule_epoch = int(getattr(self, "_auto_think_epoch", 0) or 0)
        self.last_chat_error = ""
        first_done = asyncio.Event()
        first_reply_holder: Dict[str, str] = {"reply": "", "error": ""}
        user_saved = False
        memory_scheduled = False
        clean_user = (text or "").strip()

        if clean_user:
            try:
                from modules.desktop_pet.store import PetStore

                uid = PetStore.get_instance().add_history("user", clean_user)
                user_saved = True
                self.last_submitted_history_id = int(uid or 0)
                self._emit_pet_event(
                    "message",
                    {
                        "id": int(uid or 0),
                        "role": "user",
                        "content": clean_user,
                        "source": "chat",
                        "created_at": time.time(),
                    },
                )
            except Exception as ex:
                logger.error(f"[Pet] 用户消息即时落库失败: {ex}")

        def _on_message(m: str, is_tool: bool = False) -> None:
            nonlocal user_saved, memory_scheduled
            try:
                from modules.desktop_pet.store import PetStore
                from modules.desktop_pet.speech import split_speech

                store = PetStore.get_instance()
                if not user_saved and clean_user:
                    uid = store.add_history("user", clean_user)
                    user_saved = True
                    self.last_submitted_history_id = int(uid or 0)
                    self._emit_pet_event(
                        "message",
                        {
                            "id": int(uid or 0),
                            "role": "user",
                            "content": clean_user,
                            "source": "chat",
                            "created_at": time.time(),
                        },
                    )
                if is_tool:
                    return
                visible, _ = split_speech(m)
                clean = (visible or m).strip()
                if not clean:
                    return
                # 主动思考或后续轮次防重：与库内最近一条助手回复一致则跳过落库与广播
                if (not clean_user or first_reply_holder["reply"]) and PetEngine._last_assistant_same_as(None, clean, store):
                    logger.info("[Pet] 持续循环产出与上一条重复，跳过落库与广播")
                    return
                now_ts = time.time()
                aid = store.add_history("assistant", clean)
                self.last_reply = {"time": now_ts, "text": clean}
                self._emit_pet_event(
                    "message",
                    {
                        "id": int(aid or 0),
                        "role": "assistant",
                        "content": clean,
                        "source": "chat",
                        "created_at": now_ts,
                    },
                )
                self._emit_pet_event("reply", {"time": now_ts, "text": clean})
                if not first_reply_holder["reply"]:
                    first_reply_holder["reply"] = clean
                if not memory_scheduled and clean_user and self.config.get("memory_enabled", True):
                    try:
                        from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory

                        pid = store.get_active_persona_id()
                        sm = SkydivePetMemory.get_instance()
                        sm.log_turn(pid, "user", clean_user, source="chat")
                        sm.log_turn(pid, "assistant", clean, source="chat")
                        memory_scheduled = True
                    except (sqlite3.Error, ImportError, OSError) as _mem_err:
                        logger.warning(f"[Pet] Skydive 记忆写入失败: {_mem_err}")
            except Exception as ex:
                logger.error(f"[Pet] 持续循环持久化失败: {ex}")

        def _on_cycle_done(cycle_idx: int, answer: str) -> None:
            if answer and not first_reply_holder["reply"]:
                first_reply_holder["reply"] = answer
            if cycle_idx >= 1 and not first_done.is_set():
                first_done.set()

        async def _run_background_loop() -> str:
            import inspect

            loop = self.loop
            sig: Any
            try:
                sig = inspect.signature(loop.run).parameters
            except (TypeError, ValueError, AttributeError):
                sig = {}
            run_kwargs: Dict[str, Any] = {}
            if "on_message" in sig:
                run_kwargs["on_message"] = _on_message
            if "skip_initial_wait" in sig:
                run_kwargs["skip_initial_wait"] = True
            if "on_cycle_done" in sig:
                run_kwargs["on_cycle_done"] = _on_cycle_done

            try:
                try:
                    res = await loop.run(self, text, **run_kwargs)
                except Exception as e:
                    if (not first_done.is_set() and self._has_independent_api()
                            and self._is_auth_or_balance_error(e)):
                        logger.warning(f"[Pet] send_and_continue 独立 API 不可用，临时回退主模型: {e}")
                        override = self._build_client({})
                        self._client_override = override
                        try:
                            res = await loop.run(self, text, **run_kwargs)
                        finally:
                            self._client_override = None
                            try:
                                from infra.model.config_fingerprint import close_client_session
                                close_client_session(override)
                            except (ImportError, OSError, RuntimeError, AttributeError) as _swallowed_err:
                                logger.debug(f"[send_and_continue] close fallback client: {_swallowed_err}")
                    else:
                        raise
                # 兼容不支持 on_cycle_done 的 DirectLoop / 自定义桩循环：结束后补写与唤醒
                if res and not first_reply_holder["reply"]:
                    if "on_message" not in sig:
                        _on_message(res)
                    else:
                        first_reply_holder["reply"] = res
                # 本轮完成后若未被新输入取消，按最新间隔预约下一轮定时主动思考
                if getattr(self, "_auto_think_epoch", 0) == schedule_epoch and self.enabled:
                    try:
                        raw_delay = getattr(loop, "_last_next_delay", 0.0)
                        delay = float(0.0 if isinstance(raw_delay, bool) else (raw_delay or 0.0))
                        if not math.isfinite(delay):
                            delay = 0.0
                    except (TypeError, ValueError):
                        delay = 0.0
                    if delay <= 0:
                        try:
                            raw_iv = self.config.get("min_think_interval")
                            iv = float(0.0 if isinstance(raw_iv, bool) else (raw_iv or 0.0))
                            delay = max(0.0, iv) if math.isfinite(iv) else 5.0
                        except (TypeError, ValueError):
                            delay = 5.0
                    self._schedule_auto_think_timer(delay)
                return res or ""
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if not first_done.is_set():
                    first_reply_holder["error"] = str(e)
                    self.last_chat_error = str(e)
                logger.error(f"[Pet] 后台持续循环失败: {e}")
                return ""
            finally:
                if not first_done.is_set():
                    first_done.set()

        fut = await self.task_queue.submit("chat_loop", _run_background_loop)
        if fut is None:
            return ""

        def _consume_bg_future(f: asyncio.Future) -> None:
            if f.cancelled():
                if not first_done.is_set():
                    first_done.set()
                return
            exc = f.exception()
            if exc is not None:
                logger.debug(f"[Pet] 后台持续循环结束异常: {exc}")
            if not first_done.is_set():
                first_done.set()

        fut.add_done_callback(_consume_bg_future)
        if not wait_for_reply:
            return ""
        await first_done.wait()
        if first_reply_holder["error"] and not first_reply_holder["reply"]:
            self.last_chat_error = first_reply_holder["error"]
            return ""
        return first_reply_holder["reply"]

# @link:block FnModulesDesktopPetPetEngineStreamChat_3b7d61 = Structure
    async def stream_chat(self, text: str, extra_system: str = "", on_reasoning: Optional[Callable[[str], None]] = None):
        """流式对话：独立 ReAct 单轮循环，逐 token 产出，思考过程逐段回调，结束后保存历史"""
        if not self.enabled:
            return
        # 前端流式通道由页面侧 autoTimer 控制下一轮定时，取消后端定时器避免双跑
        self.cancel_auto_think_timer()
        # 每轮完整文本产出后注入的轮次完成标记（前端收到后结束"接收中"，准备下一轮）
        ROUND_DONE = "\x00ROUND_DONE\x00"
        TOOL_PREFIX = "\x00TOOL\x00"  # 工具事件哨兵：后续跟 JSON（tool_call/tool_result）
        SLEEP_PREFIX = "\x00SLEEP\x00"  # 休眠状态哨兵：后续跟 JSON（sleeping/seconds/reason）
        queue: "asyncio.Queue" = asyncio.Queue(maxsize=1024)
        collected: list = []

# @link:block FnModulesDesktopPetPetEngineOnToken_dc30dc = Structure
        def on_token(t: str):
            try:
                queue.put_nowait(t)
                if t != ROUND_DONE and not (isinstance(t, str) and (t.startswith(TOOL_PREFIX) or t.startswith(SLEEP_PREFIX))):
                    collected.append(t)
            except (asyncio.QueueFull, asyncio.QueueEmpty, asyncio.InvalidStateError, RuntimeError) as _swallowed_err:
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
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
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
        except (asyncio.CancelledError, asyncio.QueueEmpty, RuntimeError) as e:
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
        round_thinking_parts: list = []
        round_tools: list = []
        self._client_override = None
        self.last_fallback_reason = ""
        clean_user = (text or "").strip()
        if clean_user:
            try:
                from modules.desktop_pet.store import PetStore

                uid = PetStore.get_instance().add_history("user", clean_user)
                user_saved = True
                self.last_submitted_history_id = int(uid or 0)
                self._emit_pet_event(
                    "message",
                    {
                        "id": int(uid or 0),
                        "role": "user",
                        "content": clean_user,
                        "source": "chat",
                        "created_at": time.time(),
                    },
                )
            except Exception as ex:
                logger.error(f"[Pet] 流式用户消息即时落库失败: {ex}")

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
                if not user_saved and clean_user:
                    uid = store.add_history("user", clean_user)
                    user_saved = True
                    self.last_submitted_history_id = int(uid or 0)
                    self._emit_pet_event(
                        "message",
                        {
                            "id": int(uid or 0),
                            "role": "user",
                            "content": clean_user,
                            "source": "chat",
                            "created_at": time.time(),
                        },
                    )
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
                if (not clean_user or persisted) and PetEngine._last_assistant_same_as(None, m, store):
                    logger.info("[Pet] 主动思考或续轮产出与上一条重复，跳过落库")
                    round_thinking_parts.clear()
                    round_tools.clear()
                    # 跳过 assistant 落库，但任由用户历史（如有）不受影响
                    return
                round_thinking = "".join(round_thinking_parts).strip()
                saved_tools = list(round_tools)
                round_thinking_parts.clear()
                round_tools.clear()
                now_ts = time.time()
                aid = store.add_history("assistant", m, thinking=round_thinking, tool_calls=saved_tools)
                persisted = True
                self.last_reply = {"time": now_ts, "text": m}
                self._emit_pet_event(
                    "message",
                    {
                        "id": int(aid or 0),
                        "role": "assistant",
                        "content": m,
                        "source": "chat",
                        "thinking": round_thinking,
                        "tool_calls": saved_tools,
                        "created_at": now_ts,
                    },
                )
                self._emit_pet_event("reply", {"time": now_ts, "text": m})
                logger.info(f"[Pet] 思考产出 (len={len(m)})")
                # 桌宠记忆统一写入 Skydive 持久化双格式记忆库（history.txt + events.jsonl）
                if (not is_tool and not memory_scheduled and text.strip()
                        and self.config.get("memory_enabled", True)):
                    try:
                        from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory
                        pid = store.get_active_persona_id()
                        sm = SkydivePetMemory.get_instance()
                        sm.log_turn(pid, "user", text, source="chat")
                        sm.log_turn(pid, "assistant", m, source="chat")
                        memory_scheduled = True
                    except (sqlite3.Error, ImportError, OSError) as _mem_err:
                        logger.warning(f"[Pet] Skydive 记忆写入失败: {_mem_err}")
                # 通知 SSE 层一轮完整回复已产出（前端结束"接收中"，准备下一轮）
                on_token("\x00ROUND_DONE\x00")
            except Exception as ex:
                logger.error(f"[Pet] 持久化失败: {ex}")

# @link:block FnModulesDesktopPetPetEngineRunOnce_4a7c08 = Structure
        def _wrapped_on_reasoning(chunk: str) -> None:
            if chunk:
                round_thinking_parts.append(str(chunk))
            if on_reasoning is not None:
                on_reasoning(chunk)

        def _wrapped_on_tool(kind: str, info: dict) -> None:
            if isinstance(info, dict):
                cid = str(info.get("call_id") or info.get("callId") or "")
                view = info.get("view")
                if view is None:
                    try:
                        from modules.thinking.tool_view import present_call, present_result
                        tname = info.get("name", "")
                        targs = info.get("args", {})
                        if kind == "tool_call":
                            view = present_call(tname, targs)
                        else:
                            view = present_result(
                                tname, targs, {"result": info.get("preview", "")},
                                info.get("status", "ok"),
                            )
                    except Exception:
                        view = None
                if kind == "tool_call":
                    round_tools.append({
                        "callId": cid,
                        "name": str(info.get("name") or ""),
                        "args": info.get("args") or {},
                        "status": "running",
                        "view": view,
                        "preview": "",
                    })
                elif kind == "tool_result":
                    matched = next((t for t in reversed(round_tools) if t.get("callId") == cid), None)
                    if matched is not None:
                        matched["status"] = str(info.get("status") or "ok")
                        matched["preview"] = str(info.get("preview") or "")
                        if view is not None:
                            matched["view"] = view
            if on_tool is not None:
                on_tool(kind, info)

        async def _run_once():
            # 桌宠独立页面形态：SSE 请求即连接存在，不做 WS 握手检查
            loop = self.loop
            run_kwargs = dict(
                on_token=_on_token, on_reasoning=_wrapped_on_reasoning,
                on_message=on_message, extra_system=extra_system,
            )
            # 仅在循环支持对应参数时传入（兼容测试桩/旧循环实现）
            try:
                import inspect
                sig_params = inspect.signature(loop.run).parameters
            except (ImportError, TypeError, ValueError, AttributeError):
                sig_params = {}
            if "on_tool" in sig_params:
                run_kwargs["on_tool"] = _wrapped_on_tool
            if "skip_initial_wait" in sig_params:
                run_kwargs["skip_initial_wait"] = True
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
                        except (ImportError, OSError, RuntimeError, AttributeError) as _swallowed_err:
                            logger.debug(f"[_stream_task] close fallback client: {_swallowed_err}")
                else:
                    raise
            if reply:
                logger.info(f"[Pet] 流式对话完成 (input_len={len(text)}, reply_len={len(reply)})")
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
                except (sqlite3.Error, ImportError, OSError) as ex:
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

