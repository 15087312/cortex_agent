"""WebSocket 端点 — 前端麦克风音频流接入

前端通过 WebSocket 发送 PCM 16kHz 16bit mono 音频，
后端通过同一连接推送状态变化、partial/final 转写、TTS URL。
"""
import asyncio
import json

from fastapi import WebSocket, WebSocketDisconnect

from utils.logger import setup_logger

logger = setup_logger("pet_voice_ws")


class VoiceWebSocketHandler:
    """实时语音 WebSocket 处理器

    每个连接持有一个 RealtimeVoicePipeline 实例（或共享全局实例）。
    """

# @link:block FnModulesDesktopPetVoiceWsHandlerInit_2ef6e7 = Structure
    def __init__(self, websocket: WebSocket):
        self._ws = websocket
        self._pipeline = None
        self._running = False

# @link:block FnModulesDesktopPetVoiceWsHandlerHandle_92d731 = Structure
    async def handle(self):
        """处理 WebSocket 连接"""
        await self._ws.accept()
        self._running = True

        try:
            from modules.desktop_pet.voice.pipeline import RealtimeVoicePipeline
            from config.settings import settings

            pipeline = RealtimeVoicePipeline(
                sample_rate=16000,
                language=getattr(settings, "PERCEPTION_VOICE_LANGUAGE", "zh"),
                vad_threshold=getattr(settings, "PERCEPTION_VOICE_VAD_THRESHOLD", 0.5),
                silence_duration=getattr(settings, "PERCEPTION_VOICE_SILENCE_DURATION", 0.8),
            )
            self._pipeline = pipeline

            loop = asyncio.get_running_loop()
            send_q: asyncio.Queue = asyncio.Queue(maxsize=256)

            def _enqueue(payload: str) -> None:
                try:
                    send_q.put_nowait(payload)
                except asyncio.QueueFull:
                    try:
                        send_q.get_nowait()
                        send_q.put_nowait(payload)
                    except (asyncio.QueueEmpty, asyncio.QueueFull):
                        pass

# @link:block FnModulesDesktopPetVoiceWsHandlerSyncSend_493753 = Structure
            def _sync_send(data: dict):
                if not self._running or loop.is_closed():
                    return
                try:
                    payload = json.dumps(data, ensure_ascii=False, allow_nan=False)
                    loop.call_soon_threadsafe(_enqueue, payload)
                except (RuntimeError, TypeError, ValueError):
                    pass

            async def _sender():
                while True:
                    payload = await send_q.get()
                    if payload is None:
                        break
                    await self._ws.send_text(payload)

            sender_task = asyncio.create_task(_sender())
            pipeline.start(ws_send=_sync_send)
            # 通知 PetEngine 立即停用后端本地麦克风监听，避免与全双工 WS 双触发
            try:
                from modules.desktop_pet.pet_engine import get_running_pet_engine
                _eng = get_running_pet_engine()
                if _eng is not None:
                    _eng.refresh_voice()
            except Exception as _rv_err:
                logger.debug("WS 启动时刷新后端麦状态失败 (非致命): %s", _rv_err)

            try:
                while self._running:
                    try:
                        message = await self._ws.receive()
                        if message["type"] == "websocket.disconnect":
                            break

                        if "bytes" in message and message["bytes"]:
                            raw_bytes = message["bytes"]
                            if len(raw_bytes) > 2 * 1024 * 1024:
                                logger.warning("忽略超长 WS 音频帧 (%d bytes)", len(raw_bytes))
                                continue
                            # VAD/Whisper/声纹属于 CPU 密集同步操作，放到线程池避免阻塞 FastAPI 主事件循环
                            await asyncio.to_thread(pipeline.feed_audio, raw_bytes)
                        elif "text" in message and message["text"]:
                            raw_text = message["text"]
                            if len(raw_text) > 16 * 1024:
                                logger.warning("忽略超长 WS 文本控制消息 (%d chars)", len(raw_text))
                                continue
                            await self._handle_text(raw_text)

                    except WebSocketDisconnect:
                        break
                    except Exception as e:
                        logger.warning(f"WS 接收异常，语音连接终止: {e}")
                        break
            finally:
                try:
                    send_q.put_nowait(None)
                except asyncio.QueueFull:
                    pass
                sender_task.cancel()
                try:
                    await asyncio.wait_for(sender_task, timeout=0.5)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
                except Exception as _cancel_err:
                    logger.debug("WS sender_task 关闭收尾异常: %s", _cancel_err)

        except Exception as e:
            logger.error(f"实时语音 WS 启动失败: {e}")
        finally:
            self._running = False
            if self._pipeline:
                self._pipeline.stop()
            # 全双工 WS 断开后按策略恢复后端本地麦克风监听
            try:
                from modules.desktop_pet.pet_engine import get_running_pet_engine
                _eng = get_running_pet_engine()
                if _eng is not None:
                    _eng.refresh_voice()
            except Exception as _rv_err:
                logger.debug("WS 关闭时恢复后端麦状态失败 (非致命): %s", _rv_err)

# @link:block FnModulesDesktopPetVoiceWsHandlerHandleText_211f37 = Structure
    async def _handle_text(self, text: str):
        """处理前端发来的文本命令"""
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                return
            cmd = data.get("command")

            if cmd == "reset":
                if self._pipeline:
                    await asyncio.to_thread(self._pipeline.reset)
            elif cmd == "tts_done":
                # 前端播放完 TTS → 清空当前活跃管线并把状态机回到 IDLE
                from modules.desktop_pet.voice.pipeline import notify_tts_finished
                notify_tts_finished()
            elif cmd == "stop":
                self._running = False

        except json.JSONDecodeError as _swallowed_err:
            logger.debug(f"[_handle_text] ignored json.JSONDecodeError: {_swallowed_err}")
        except Exception as e:
            logger.debug(f"WS 命令处理失败: {e}")
