"""桌宠 HTTP API — 桌宠专属路由

原挂载于 modules/thinking/chat_gateway.py 的 /stream/pet/* 路由。
迁至桌面宠物模块自身，使 thinking 不再反向依赖 desktop_pet。

路径保持 /stream/pet/* 不变（兼容 Qt/前端既有调用）。
"""
import asyncio
import sqlite3
import contextlib
import ipaddress
import json
import math
import os
import re
from typing import List, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, File, Form, HTTPException, UploadFile, WebSocket
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from modules.desktop_pet.skydive_api import router as skydive_router
from utils.logger import setup_logger

logger = setup_logger("desktop_pet_api")

_MAX_MOVE_SUBSCRIBERS = 32
_MAX_MOVE_QUEUE_SIZE = 64
_MAX_VOICE_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB


def _validate_pet_api_url(url: str) -> None:
    """校验桌宠自定义 API URL：只允许空串或 http(s)，拒绝云元数据与链接本地地址（SSRF 防护）。"""
    u = (url or "").strip()
    if not u:
        return
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="api_url 必须为合法的 http:// 或 https:// 地址")
    host = parsed.hostname.lower()
    if host in ("metadata.google.internal", "metadata.goog", "169.254.169.254", "100.100.100.200"):
        raise HTTPException(status_code=400, detail="禁止指向云元数据地址")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise HTTPException(status_code=400, detail="禁止指向链接本地、未指定或组播地址")
    except ValueError as _exc:
        logger.debug("[_validate_pet_api_url] 忽略 ValueError: %s", _exc)


class PetChatRequest(BaseModel):
    text: str = Field(default="", max_length=20000)
    immediate: bool = False


class PetMoveRequest(BaseModel):
    dx: float = Field(default=0, allow_inf_nan=False, ge=-10000, le=10000)
    dy: float = Field(default=0, allow_inf_nan=False, ge=-10000, le=10000)
    active: Optional[bool] = None


class PetWindowLayoutRequest(BaseModel):
    width: Optional[int] = Field(default=None, ge=160, le=960)
    height: Optional[int] = Field(default=None, ge=64, le=920)
    display_mode: Optional[str] = Field(default=None, pattern=r"^(both|pet_only|bar_only)$")
    anchor: str = Field(default="bottom_center", pattern=r"^(bottom_center|top_left)$")


class PetVoiceRouteRequest(BaseModel):
    voice_channel: Optional[str] = Field(default=None, pattern=r"^(drive|background|guide|chat)$")
    auto_execute: Optional[bool] = None


class PetConfigRequest(BaseModel):
    persona: Optional[str] = Field(default=None, max_length=16000)
    api_url: Optional[str] = Field(default=None, max_length=2048)
    api_key: Optional[str] = Field(default=None, max_length=1024)
    api_model: Optional[str] = Field(default=None, max_length=256)
    api_format: Optional[str] = Field(default=None, max_length=64)
    api_provider: Optional[str] = Field(default=None, max_length=64)
    loop_type: Optional[str] = Field(default=None, max_length=32)
    memory_enabled: Optional[bool] = None
    # 桌宠专属循环（CustomLoop）参数
    min_think_interval: Optional[float] = Field(default=None, allow_inf_nan=False, ge=0, le=3600)
    tools_enabled: Optional[bool] = None
    self_exploration_enabled: Optional[bool] = None
    max_history: Optional[int] = Field(default=None, ge=1, le=200)
    max_output_tokens: Optional[int] = Field(default=None, ge=32, le=32768)
    max_loop_rounds: Optional[int] = Field(default=None, ge=0, le=1000)
    idle_backoff_max: Optional[float] = Field(default=None, allow_inf_nan=False, ge=1, le=64)
    voice_enabled: Optional[bool] = None
    realtime_voice: Optional[bool] = None
    auto_speak: Optional[bool] = None  # 每次文本输出后自动朗读（不用 <say> 标记）
    proactive_speak: Optional[bool] = None  # 后台定时主动思考产出回复时是否发声
    active_persona_id: Optional[int] = Field(default=None, ge=1)
    tools_whitelist: Optional[List[str]] = Field(default=None, max_length=128)


class PetPersonaRequest(BaseModel):
    name: str = Field(default="", max_length=128)
    prompt: str = Field(default="", max_length=16000)


class PetMemoryRequest(BaseModel):
    kind: str = Field(default="fact", max_length=32)
    text: str = Field(default="", max_length=4000)

_pet_move = {"dx": 0.0, "dy": 0.0, "active": False}
_pet_layout = {"width": 420, "height": 440, "display_mode": "both", "anchor": "bottom_center"}
_pet_move_queues: set = set()  # SSE 推送连接（Qt 长连接收位移与自适应尺寸变更，替代轮询）


def _broadcast_pet_window_event(payload: dict) -> None:
    for q in list(_pet_move_queues):
        try:
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(payload)
        except (asyncio.QueueFull, asyncio.QueueEmpty, RuntimeError) as _swallowed_err:
            logger.debug(f"[pet_window] ignored Exception: {_swallowed_err}")

router = APIRouter(prefix="/stream/pet", tags=["桌宠"])
router.include_router(skydive_router)

# @link:block FnModulesDesktopPetApiPetLastReply_14a3ae = Structure
@router.get("/last-reply")
async def pet_last_reply():
    """桌宠最近一条回复（桌宠窗口轮询）"""
    try:
        from modules.desktop_pet.pet_engine import PetEngine
        return {"success": True, "data": PetEngine.get_instance().last_reply or None}
    except Exception:
        return {"success": True, "data": None}

# @link:block FnModulesDesktopPetApiPetMove_0c4a69 = Structure
@router.post("/move")
async def pet_move(body: PetMoveRequest):
    """桌宠拖动位移累积，并实时推送 SSE 给 Qt（规避 QWebChannel 段错误，无需轮询）"""
    _pet_move["dx"] += float(body.dx or 0)
    _pet_move["dy"] += float(body.dy or 0)
    if body.active is not None:
        _pet_move["active"] = bool(body.active)
    if _pet_move["dx"] or _pet_move["dy"]:
        m = {"type": "move", "dx": _pet_move["dx"], "dy": _pet_move["dy"], "active": _pet_move["active"]}
        _pet_move["dx"] = 0.0
        _pet_move["dy"] = 0.0
        _broadcast_pet_window_event(m)
    return {"success": True}


@router.get("/window/layout")
async def pet_window_layout_get():
    """读取当前桌宠悬浮窗自适应布局状态（宽、高、显示模式）。"""
    return {"success": True, "data": dict(_pet_layout)}


@router.post("/window/layout")
async def pet_window_layout_set(body: PetWindowLayoutRequest):
    """更新桌宠悬浮窗自适应尺寸与显示模式（both / pet_only / bar_only），并实时推送 SSE 给 Qt。"""
    changed = False
    if body.width is not None and int(body.width) != _pet_layout["width"]:
        _pet_layout["width"] = int(body.width)
        changed = True
    if body.height is not None and int(body.height) != _pet_layout["height"]:
        _pet_layout["height"] = int(body.height)
        changed = True
    if body.display_mode is not None and body.display_mode != _pet_layout["display_mode"]:
        _pet_layout["display_mode"] = body.display_mode
        changed = True
    _pet_layout["anchor"] = body.anchor
    if changed or body.width is not None or body.height is not None or body.display_mode is not None:
        _broadcast_pet_window_event({
            "type": "layout",
            "width": _pet_layout["width"],
            "height": _pet_layout["height"],
            "display_mode": _pet_layout["display_mode"],
            "anchor": _pet_layout["anchor"],
        })
    return {"success": True, "data": dict(_pet_layout)}


class PetActionRequest(BaseModel):
    action: str = Field(default="expression", max_length=32)
    expression: str = Field(default="", max_length=64)
    motion_group: str = Field(default="", max_length=64)
    index: int = Field(default=-1, ge=-1, le=200)
    text: str = Field(default="", max_length=160)
    model_name: str = Field(default="", max_length=64)
    display_mode: str = Field(default="", max_length=32)
    duration_ms: int = Field(default=4000, ge=500, le=30000)


class PetPopupRequest(BaseModel):
    text: str = Field(default="", max_length=300)
    title: str = Field(default="", max_length=60)
    duration_ms: int = Field(default=8000, ge=0, le=60000)
    mode: str = Field(default="show", pattern=r"^(show|hide)$")
    target: str = Field(default="bubble", pattern=r"^(bubble|skydive|dialog)$")
    os_notify: bool = False


@router.get("/actions")
async def pet_list_actions():
    """查询桌宠可用动作组、情绪/表情预设、形象列表与显示模式。"""
    from infra.tool_manager.tools.pet_interaction_tools import (
        PET_DISPLAY_MODES,
        PET_MODEL_NAMES,
        PET_MOOD_PRESETS,
        PET_MOTION_GROUPS,
    )
    return {
        "success": True,
        "data": {
            "moods": PET_MOOD_PRESETS,
            "motion_groups": list(PET_MOTION_GROUPS),
            "models": list(PET_MODEL_NAMES),
            "display_modes": list(PET_DISPLAY_MODES),
        },
    }


@router.post("/action")
async def pet_trigger_action(body: PetActionRequest):
    """下发桌宠动作/表情/气泡/换装/显示模式指令（经 SSE 实时推送至 Live2D 与网页）。"""
    from infra.tool_manager.tools.pet_interaction_tools import dispatch_pet_action
    res = dispatch_pet_action(**body.model_dump())
    if not res.get("success"):
        return JSONResponse(status_code=400, content=res)
    return res


@router.get("/stickers")
async def pet_list_stickers():
    """返回全部可用表情包（内置 20 款 + data/stickers/ 自定义图片）。"""
    from infra.tool_manager.tools.pet_interaction_tools import list_available_stickers
    return {"success": True, "data": {"stickers": list_available_stickers()}}


@router.post("/popup")
async def pet_trigger_popup(body: PetPopupRequest):
    """弹出或收起桌面文字气泡弹窗（默认 bubble，可选 dialog / 系统原生通知）。"""
    from infra.tool_manager.tools.pet_interaction_tools import pet_send_popup
    res = pet_send_popup(**body.model_dump())
    if not res.get("success"):
        return JSONResponse(status_code=400, content=res)
    return res


@router.post("/voice/route")
async def pet_voice_route_set(body: PetVoiceRouteRequest):
    """切换语音指令路由通道与 auto_execute（需鉴权，不放入免鉴权回环白名单）。"""
    if body.voice_channel is not None or body.auto_execute is not None:
        try:
            from modules.desktop_pet.pet_engine import get_running_pet_engine
            eng = get_running_pet_engine()
            if eng is not None:
                if hasattr(eng, "set_voice_route"):
                    eng.set_voice_route(body.voice_channel, body.auto_execute)
                if hasattr(eng, "bind_event_loop"):
                    eng.bind_event_loop(asyncio.get_running_loop())
        except (ImportError, RuntimeError, AttributeError) as _exc:
            logger.warning("[pet_voice_route_set] 更新桌宠语音路由失败: %s", _exc)
    return {
        "success": True,
        "data": {
            "voice_channel": body.voice_channel,
            "auto_execute": body.auto_execute,
        },
    }

# @link:block FnModulesDesktopPetApiPetMoveStream_4f6e01 = Structure
@router.get("/move/stream")
async def pet_move_stream():
    """SSE 长连接：Qt 收桌宠拖动位移推送（替代 GET /pet/move 轮询）"""
    from sse_starlette.sse import EventSourceResponse
    if len(_pet_move_queues) >= _MAX_MOVE_SUBSCRIBERS:
        raise HTTPException(status_code=429, detail="too many move stream subscribers")
    queue: "asyncio.Queue" = asyncio.Queue(maxsize=_MAX_MOVE_QUEUE_SIZE)
    _pet_move_queues.add(queue)

# @link:block FnModulesDesktopPetApiGen_bf7edd = Structure
    async def gen():
        try:
            while True:
                m = await queue.get()
                yield {"event": "move", "data": json.dumps(m, ensure_ascii=False)}
        except asyncio.CancelledError as _swallowed_err:
            logger.debug(f"[gen] ignored asyncio.CancelledError: {_swallowed_err}")
        finally:
            _pet_move_queues.discard(queue)

    return EventSourceResponse(gen())

# @link:block FnModulesDesktopPetApiPetChatStream_8dab52 = Structure
@router.get("/events")
async def pet_events_stream():
    """桌宠实时消息/回复 SSE 通道（悬浮输入框/语音/模型产出毫秒级推送到桌宠页与独立气泡）。"""
    from sse_starlette.sse import EventSourceResponse
    from modules.desktop_pet.pet_engine import PetEngine

    engine = PetEngine.get_instance()
    handle = engine.subscribe_events()
    _loop, q = handle

    async def _gen():
        try:
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield {
                        "event": str(ev.get("event") or "message"),
                        "data": json.dumps(ev.get("data") or {}, ensure_ascii=False),
                    }
                except asyncio.TimeoutError:
                    yield {"event": "ping", "data": "{}"}
        finally:
            engine.unsubscribe_events(handle)

    return EventSourceResponse(_gen(), headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/send")
async def pet_unified_send(body: PetChatRequest):
    """纯桌宠对话入口（与 Skydive 桌面操作完全分离）。

    桌面操作请直接调用 /stream/pet/skydive/v2/session/start 或 /instruction。
    本接口仅交由 PetEngine.send_and_continue() 写入 pet_history 并广播 SSE；
    body.immediate=True 时毫秒级返回 accepted，不阻塞等待整轮 ReAct 完成。
    """
    from modules.desktop_pet.pet_engine import PetEngine

    text = (body.text or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="empty text")

    engine = PetEngine.get_instance()
    if not engine.enabled:
        raise HTTPException(status_code=409, detail="desktop pet disabled")
    if body.immediate and hasattr(engine, "send_and_continue"):
        await engine.send_and_continue(text, wait_for_reply=False)
        return {
            "success": True,
            "data": {
                "target": "pet_chat",
                "status": "accepted",
                "message_id": int(getattr(engine, "last_submitted_history_id", 0) or 0),
                "looping": True,
            },
        }
    if hasattr(engine, "send_and_continue"):
        reply = await engine.send_and_continue(text)
    else:
        reply = await engine.chat(text)
    chat_error = str(getattr(engine, "last_chat_error", "") or "")
    if not reply and chat_error:
        return JSONResponse(
            status_code=502,
            content={"success": False, "detail": f"桌宠回复失败：{chat_error}"},
        )
    if reply:
        try:
            import time as _time
            from modules.desktop_pet.speech import split_speech

            visible, _ = split_speech(reply)
            clean_reply = (visible or reply).strip()
            prev = getattr(engine, "last_reply", None)
            already_same = (
                isinstance(prev, dict)
                and str(prev.get("text") or "").strip() == clean_reply
                and (_time.time() - float(prev.get("time") or 0)) < 5.0
            )
            if clean_reply and not already_same:
                engine.last_reply = {"time": _time.time(), "text": clean_reply}
        except (ImportError, AttributeError) as _exc:
            logger.debug("[pet_unified_send] 同步桌宠 last_reply 跳过: %s", _exc)
    return {"success": True, "data": {"target": "pet_chat", "reply": reply or "", "looping": True}}


@router.post("/chat")
async def pet_chat_stream(body: PetChatRequest):
    """互动对话（SSE 流式）：互动提示词 → 独立 ReAct 循环 → 保存独立历史"""
    from sse_starlette.sse import EventSourceResponse
    from modules.desktop_pet.pet_engine import PetEngine

    # 总开关关闭：不回复（自动/手动都拒绝），前端也会禁用输入
    if not PetEngine.get_instance().enabled:
        raise HTTPException(status_code=409, detail="desktop pet disabled")

# @link:block FnModulesDesktopPetApiGen_2fddc1 = Structure
    async def gen():
        try:
            from modules.desktop_pet.pet_engine import PetEngine
            from modules.desktop_pet.store import PetStore

            text = (body.text or "").strip()
            # 桌宠对话与 Skydive 桌面操作已完全分离：本端点仅走 PetEngine 聊天。
            extra_system = ""
            if not text:
                # 主动思考模式：空输入 = 桌宠自己决定说什么（页面加载自动触发）。
                # 注：这个系统提示必须重申「根据上文继续、不要每次都重复同一句」——
                # 模型熵太低时容易无限复述上一轮的话，断言「每次新内容/新方向」才能打破。
                exploration_on = bool(
                    PetStore.get_instance().get_config().get("self_exploration_enabled", False)
                )
                extra_system = (
                    "【主动思考——延续 / 反思 / 暂停】\n"
                    "目前没有用户的新输入。这是你自己的主动思考时间；思考过程由系统单独展示，"
                    "正文只写说出口的话：\n"
                    "- 回想当前对话和主人的状态，判断此刻是否适合开口\n"
                    "- 如果有想说的，用 <say>…</say> 轻声搭话、自然追问或分享刚发现的事\n"
                    "- 对之前的对话或行为可以在心里反思，但不要写成正文独白\n"
                    + (
                        "- 可以主动看看屏幕、本地文件或搜索你感兴趣的东西，"
                        "用工具探索这个世界\n"
                        if exploration_on else
                        "- 不要主动查看屏幕、本地文件或搜索网络；只基于当前对话和记忆思考\n"
                    )
                    + "- 暂停对话：如果你暂时没什么想说的，直接输出空文本，"
                    "系统会给你一段安静的休息时间，等你有新想法或新话题时再继续\n\n"
                    "提示：请不要每次都复述同一句话——这不是思考，是卡住了。"
                    "每一轮都应该有新的内容、新的方向，或者选择安静休息。\n"
                    "回复简短自然（一两句话，适合语音朗读），用中文。\n"
                    "请以你自己的语气、节奏、自然的犹豫/停顿来回答——像真人一样。"
                )

            engine = PetEngine.get_instance()
            # 思考过程实时转发（同步回调 → 队列 → SSE thinking 帧）
            reason_q: asyncio.Queue = asyncio.Queue(maxsize=256)
            token_q: asyncio.Queue = asyncio.Queue(maxsize=1024)
            reply_parts: list = []  # 累积流式 token，供语音合成完整回复文本

# @link:block FnModulesDesktopPetApiOnReasoning_99ca1d = Structure
            def _on_reasoning(chunk: str):
                try:
                    reason_q.put_nowait(chunk)
                except (asyncio.QueueFull, asyncio.QueueEmpty, RuntimeError) as _swallowed_err:
                    logger.debug(f"[_on_reasoning] ignored Exception: {_swallowed_err}")

            stream_gen = engine.stream_chat(text, extra_system=extra_system, on_reasoning=_on_reasoning)
            # 语音播放开关（桌宠独立配置，设置页控制）：与 _after_reply / 后台主动思考统一走 resolve_spoken_text
            _pet_cfg = PetStore.get_instance().get_config()
            voice_on = bool(_pet_cfg.get("voice_enabled"))
            auto_speak_on = bool(_pet_cfg.get("auto_speak"))
            proactive_speak_on = bool(_pet_cfg.get("proactive_speak"))

            # 独立 pump 任务消费流式生成器：避免 wait_for(anext) 取消注入
            # CancelledError 触发 stream_chat 的 task.cancel() 误杀正在跑模型的 run()
# @link:block FnModulesDesktopPetApiPump_e1fa17 = Structure
            async def _pump():
                cancelled = False
                try:
                    async for t in stream_gen:
                        await token_q.put(("token", t))
                except asyncio.CancelledError:
                    cancelled = True
                    raise
                except Exception as e:
                    await token_q.put(("error", str(e)))
                finally:
                    if not cancelled:
                        await token_q.put(("done", None))

            pump = asyncio.create_task(_pump())
            try:
                while True:
                    # 先泵出已到达的思考片段
                    while not reason_q.empty():
                        yield {"event": "thinking", "data": json.dumps({"chunk": reason_q.get_nowait()}, ensure_ascii=False)}
                    try:
                        kind, val = await asyncio.wait_for(token_q.get(), timeout=0.2)
                    except asyncio.TimeoutError:
                        continue
                    if kind == "token":
                        if val == "\x00ROUND_DONE\x00":
                            # 一轮完整回复已产出：前端结束"接收中"，准备下一轮思考
                            yield {"event": "round_complete", "data": json.dumps({"round_complete": True}, ensure_ascii=False)}
                        elif isinstance(val, str) and val.startswith("\x00SLEEP\x00"):
                            try:
                                sleep_info = json.loads(val[len("\x00SLEEP\x00"):])
                                yield {"event": "sleep", "data": json.dumps(sleep_info, ensure_ascii=False)}
                            except (json.JSONDecodeError, TypeError, ValueError) as _exc:
                                logger.warning("[gen] 解析 SLEEP 哨兵事件失败: %s", _exc)
                        elif isinstance(val, str) and val.startswith("\x00TOOL\x00"):
                            # 工具事件哨兵 → 标准 tool 帧（含 tool_view 渲染意图）
                            try:
                                tool = json.loads(val[len("\x00TOOL\x00"):])
                                yield {"event": "tool", "data": json.dumps({"tool": tool}, ensure_ascii=False)}
                            except (json.JSONDecodeError, TypeError, ValueError) as _exc:
                                logger.warning("[gen] 解析 TOOL 哨兵事件失败: %s", _exc)
                        else:
                            reply_parts.append(val)
                            yield {"event": "token", "data": json.dumps({"token": val}, ensure_ascii=False)}
                    elif kind == "error":
                        yield {"event": "error", "data": json.dumps({"error": val}, ensure_ascii=False)}
                        break
                    else:
                        break
            finally:
                if not pump.done():
                    pump.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pump
                with contextlib.suppress(Exception):
                    await stream_gen.aclose()
            # 收尾：补发剩余思考片段
            while not reason_q.empty():
                yield {"event": "thinking", "data": json.dumps({"chunk": reason_q.get_nowait()}, ensure_ascii=False)}
            reply_text = "".join(reply_parts).strip()
            audio_url = ""
            is_user_turn = bool((text or "").strip())
            if voice_on and reply_text and (is_user_turn or proactive_speak_on):
                from modules.desktop_pet.speech import resolve_spoken_text
                tts_text = resolve_spoken_text(
                    reply_text,
                    voice_enabled=voice_on,
                    auto_speak=auto_speak_on,
                    user_turn=is_user_turn,
                )
                if tts_text:
                    # 统一走桌宠 TTS 链（Qwen3-TTS MLX → Kokoro → Piper → macOS say → edge-tts 兜底）
                    try:
                        from modules.desktop_pet.voice import tts as pet_tts
                        path = await asyncio.to_thread(pet_tts.synthesize, tts_text)
                        if path:
                            from infra.local_session import sign_audio_url
                            audio_url = sign_audio_url("/audio/" + os.path.basename(path))
                    except (ImportError, OSError, RuntimeError, ValueError) as e:
                        logger.debug(f"[Pet] 语音合成失败（不影响文本回复）: {e}")
            try:
                next_delay = float(getattr(getattr(engine, "loop", None), "_last_next_delay", 0.0) or 0.0)
                if not math.isfinite(next_delay):
                    next_delay = 0.0
            except (TypeError, ValueError):
                next_delay = 0.0
            yield {
                "event": "done",
                "data": json.dumps(
                    {
                        "audio_url": audio_url,
                        "fallback": bool(getattr(engine, "last_fallback_reason", "")),
                        "next_delay": round(max(0.0, next_delay), 3),
                    },
                    ensure_ascii=False,
                ),
            }
        except Exception as e:
            yield {"event": "error", "data": json.dumps({"error": str(e)}, ensure_ascii=False)}

    return EventSourceResponse(gen())

# ── 桌宠独立配置（人设 / API / 循环类型） ──

# @link:block FnModulesDesktopPetApiPetGetConfig_d83e05 = Structure
@router.get("/config")
async def pet_get_config():
    """桌宠独立配置（人设、API、循环类型、记忆开关）"""
    from modules.desktop_pet.store import PetStore
    cfg = PetStore.get_instance().get_config()
    # API Key 不回显明文，仅告知是否已配置；同时透传真实生效的 PET_TOOL_WHITELIST 供前端过滤
    out = dict(cfg)
    out["api_key_set"] = bool(cfg.get("api_key"))
    out.pop("api_key", None)
    try:
        from modules.desktop_pet.react_loop import CustomLoop
        out["allowed_tools"] = sorted(CustomLoop.PET_TOOL_WHITELIST)
    except (ImportError, AttributeError):
        out["allowed_tools"] = []
    return {"success": True, "data": out}

# @link:block FnModulesDesktopPetApiPetUpdateConfig_6d03d1 = Structure
@router.put("/config")
async def pet_update_config(body: PetConfigRequest):
    """更新桌宠独立配置（仅更新传入字段）"""
    from modules.desktop_pet.store import PetStore

    store = PetStore.get_instance()
    patch = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    pid = patch.pop("active_persona_id", None)

    if "api_key" in patch:
        raise HTTPException(409, "请在敏感配置向导中设置桌宠密钥")
    if "api_url" in patch:
        _validate_pet_api_url(patch["api_url"])
        cur_url = str(store.get_config().get("api_url") or "").strip()
        new_url = str(patch["api_url"] or "").strip()
        if new_url != cur_url and store.get_config().get("api_key"):
            raise HTTPException(409, "请在敏感配置向导中变更地址并重新输入或清除密钥")

    # 开放收音：未配置主人声纹或关闭声纹识别时也允许常开，仅在两者皆启用时过滤非主人语音
    if pid is not None and store.set_active_persona(int(pid)) is None:
        return {"success": False, "error": "persona not found"}
    cfg = store.update_config(patch) if patch else store.get_config()
    # 实时监听开关即时生效（打开→按策略拉起麦克风，关闭→释放设备）
    if "realtime_voice" in patch:
        try:
            from modules.desktop_pet.pet_engine import get_running_pet_engine
            # 引擎还没启动时不要为了刷新开关而创建实例（会丢掉事件总线绑定）
            engine = get_running_pet_engine()
            if engine is not None:
                if hasattr(engine, "bind_event_loop"):
                    engine.bind_event_loop(asyncio.get_running_loop())
                engine.refresh_voice()
        except Exception as e:
            logger.warning(f"实时语音开关应用失败: {e}")
    out = dict(cfg)
    out["api_key_set"] = bool(cfg.get("api_key"))
    out.pop("api_key", None)
    return {"success": True, "data": out}

# ── 桌宠人设（每个人设独立会话） ──

# @link:block FnModulesDesktopPetApiPetPersonas_4f0e41 = Structure
@router.get("/personas")
async def pet_personas():
    """人设列表 + 当前人设 id"""
    from modules.desktop_pet.store import PetStore
    store = PetStore.get_instance()
    return {
        "success": True,
        "data": {"items": store.list_personas(), "active_id": store.get_active_persona_id()},
    }

# @link:block FnModulesDesktopPetApiPetPersonaCreate_e311ce = Structure
@router.post("/personas")
async def pet_persona_create(body: PetPersonaRequest):
    """新建人设（名称重复返回失败）"""
    from modules.desktop_pet.store import PetStore
    item = PetStore.get_instance().add_persona(body.name, body.prompt)
    if not item:
        return {"success": False, "error": "duplicate name"}
    return {"success": True, "data": item}

# @link:block FnModulesDesktopPetApiPetPersonaUpdate_b50657 = Structure
@router.put("/personas/{pid}")
async def pet_persona_update(pid: int, body: PetPersonaRequest):
    """更新人设名称/提示词"""
    from modules.desktop_pet.store import PetStore
    patch = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    item = PetStore.get_instance().update_persona(pid, patch)
    if not item:
        return {"success": False, "error": "persona not found or duplicate name"}
    return {"success": True, "data": item}

# @link:block FnModulesDesktopPetApiPetPersonaDelete_b9d21f = Structure
@router.delete("/personas/{pid}")
async def pet_persona_delete(pid: int):
    """删除人设及其专属会话/记忆库/因果图（禁止删除最后一个人设）"""
    from modules.desktop_pet.store import PetStore
    ok = PetStore.get_instance().delete_persona(pid)
    if not ok:
        return {"success": False, "error": "cannot delete last persona or not found"}
    try:
        from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory
        SkydivePetMemory.get_instance().delete_persona(pid)
    except (sqlite3.Error, ImportError, RuntimeError, OSError) as e:
        # DB 行已删除，文件残留且响应报成功 → 孤儿记忆永远不会被清理
        logger.warning(f"[pet] 清理人设 {pid} Skydive 记忆目录失败（DB 记录已删除）: {e}", exc_info=True)
        return {"success": True, "warning": f"记忆文件清理失败: {e}"}
    return {"success": True}

# @link:block FnModulesDesktopPetApiPetPersonaActivate_d1da9f = Structure
@router.post("/personas/{pid}/activate")
async def pet_persona_activate(pid: int):
    """切换当前人设；后续对话/历史都切到该人设"""
    from modules.desktop_pet.store import PetStore
    item = PetStore.get_instance().set_active_persona(pid)
    if not item:
        return {"success": False, "error": "persona not found"}
    return {"success": True, "data": item}

# @link:block FnModulesDesktopPetApiPetMemoryEvents_c6a8f4 = Structure
@router.get("/memory/events")
async def pet_memory_events(limit: int = 50):
    """当前人设的 Skydive 记忆事件（按人设隔离）"""
    from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory
    from modules.desktop_pet.store import PetStore
    pid = PetStore.get_instance().get_active_persona_id()
    try:
        items = SkydivePetMemory.get_instance().list_events(
            pid, limit=max(1, min(200, limit))
        )
    except (sqlite3.Error, RuntimeError, OSError) as e:
        logger.debug(f"[pet] 读取 Skydive 记忆事件失败: {e}")
        items = []
    return {"success": True, "data": {"items": items, "persona_id": pid}}

# @link:block FnModulesDesktopPetApiPetMemoryStats_9e5055 = Structure
@router.get("/memory/stats")
async def pet_memory_stats():
    """当前人设的 Skydive 记忆统计"""
    from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory
    from modules.desktop_pet.store import PetStore
    pid = PetStore.get_instance().get_active_persona_id()
    return {"success": True, "data": {"persona_id": pid, **SkydivePetMemory.get_instance().stats(pid)}}

# ── 桌宠独立对话历史 ──

_TOOL_OBS_HISTORY_RE = re.compile(r"^\[[^\]\n]{1,64}\s结果\]")


# @link:block FnModulesDesktopPetApiPetHistory_79fc51 = Structure
@router.get("/history")
async def pet_history(limit: int = 50, persona_id: Optional[int] = None):
    """桌宠独立对话历史（默认当前人设，按 persona_id 隔离）"""
    from modules.desktop_pet.store import PetStore
    rows = PetStore.get_instance().get_history(
        limit=max(1, min(200, limit)), persona_id=persona_id,
    )
    # 过滤历史上旧版本误落库的原始工具观察文本（如 "[knowledge_search 结果] {...}"），避免裸露到前端聊天气泡
    rows = [
        r for r in rows
        if not (r.get("role") == "assistant" and _TOOL_OBS_HISTORY_RE.match(str(r.get("content") or "").lstrip()))
    ]
    return {"success": True, "data": {"items": rows}}

# @link:block FnModulesDesktopPetApiPetHistoryDelete_043c02 = Structure
@router.delete("/history/{mid}")
async def pet_history_delete(mid: int):
    """删除桌宠对话中的一条消息（pet_history.id）"""
    from modules.desktop_pet.store import PetStore
    ok = PetStore.get_instance().delete_history(mid)
    if not ok:
        return {"success": False, "error": "not found"}
    return {"success": True}

# @link:block FnModulesDesktopPetApiPetHistoryClear_0cc515 = Structure
@router.delete("/history")
async def pet_history_clear(persona_id: Optional[int] = None):
    """清空指定人设（默认当前人设）的对话历史"""
    from modules.desktop_pet.store import PetStore
    PetStore.get_instance().clear_history(persona_id=persona_id)
    return {"success": True}

# ── 桌宠独立记忆库 ──

# @link:block FnModulesDesktopPetApiPetMemoryList_8d711c = Structure
@router.get("/memory")
async def pet_memory_list(limit: int = 50):
    """桌宠 Skydive 记忆列表"""
    from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory
    from modules.desktop_pet.store import PetStore
    pid = PetStore.get_instance().get_active_persona_id()
    rows = SkydivePetMemory.get_instance().list_facts(persona_id=pid, limit=max(1, min(200, limit)))
    return {"success": True, "data": {"items": rows}}

# @link:block FnModulesDesktopPetApiPetMemoryAdd_47b10d = Structure
@router.post("/memory")
async def pet_memory_add(body: PetMemoryRequest):
    """新增桌宠 Skydive 记忆"""
    from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory
    from modules.desktop_pet.store import PetStore
    text = (body.text or "").strip()
    if not text:
        return JSONResponse(status_code=422, content={"success": False, "error": "empty text"})
    pid = PetStore.get_instance().get_active_persona_id()
    item = SkydivePetMemory.get_instance().add_fact(pid, body.kind, text)
    return {"success": True, "data": item}

# @link:block FnModulesDesktopPetApiPetMemoryDelete_836eb9 = Structure
@router.delete("/memory/{mid}")
async def pet_memory_delete(mid: int):
    """删除一条桌宠 Skydive 记忆"""
    from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory
    from modules.desktop_pet.store import PetStore
    pid = PetStore.get_instance().get_active_persona_id()
    ok = SkydivePetMemory.get_instance().delete_fact(pid, mid)
    if not ok:
        return {"success": False, "error": "not found"}
    return {"success": True}

# ── 桌宠窗口进程（Qt 展示进程的拉起/停止/状态/崩溃看护）──

# @link:block FnModulesDesktopPetApiPetWindowStatus_a78b03 = Structure
@router.get("/window")
async def pet_window_status():
    """桌宠窗口进程状态（运行中/pid/重启次数/退出码）"""
    from modules.desktop_pet.window_supervisor import get_pet_window_supervisor
    return {"success": True, "data": await asyncio.to_thread(get_pet_window_supervisor().status)}

# @link:block FnModulesDesktopPetApiPetWindowStart_4b1dbe = Structure
@router.post("/window/start")
async def pet_window_start():
    """拉起桌宠窗口进程（已在跑则直接返回；崩溃后自动重启看护同步生效）"""
    from modules.desktop_pet.window_supervisor import get_pet_window_supervisor
    r = await asyncio.to_thread(get_pet_window_supervisor().start)
    if not r.get("ok"):
        return {"success": False, "error": r.get("reason", "start failed")}
    return {"success": True, "data": r}

# @link:block FnModulesDesktopPetApiPetWindowStop_0c4fae = Structure
@router.post("/window/stop")
async def pet_window_stop():
    """停止桌宠窗口进程（用户主动关闭，不再自动重启）"""
    from modules.desktop_pet.window_supervisor import get_pet_window_supervisor
    r = await asyncio.to_thread(get_pet_window_supervisor().stop)
    return {"success": True, "data": r}

# ── 实时语音（后端麦克风常驻监听） ──

# @link:block FnModulesDesktopPetApiPetVoiceStatus_f6af42 = Structure
@router.get("/voice/status")
async def pet_voice_status():
    """实时语音状态：麦克风是否在听、待唤醒段数、冷却、策略状态、TTS 后端"""
    from infra.voice_policy import evaluate_voice_policy
    from infra.voiceprint_gate import get_dropped_segments_count

    try:
        from modules.desktop_pet.pet_engine import get_running_pet_engine
        # 只读已存在的实例：这里是高频轮询，绝不能因查状态而创建
        # 一个没有事件总线的单例（会让后续 start() 失去语音订阅）
        engine = get_running_pet_engine()
        if engine is not None:
            if hasattr(engine, "bind_event_loop"):
                engine.bind_event_loop(asyncio.get_running_loop())
            data = engine.voice_status()
        else:
            policy = evaluate_voice_policy()
            owner_only = bool(policy.get("owner_only", policy["owner_configured"] and policy["voiceprint_enabled"]))
            data = {
                "running": False, "state": "idle", "last_error": "",
                "energy_threshold": 0, "silence_duration": 0,
                "heard_anything": False, "pending": 0, "cooldown": 0,
                "owner_configured": policy["owner_configured"],
                "owner_name": policy["owner_name"],
                "voiceprint_enabled": policy["voiceprint_enabled"],
                "requested_always_on": policy["requested_always_on"],
                "effective_mode": policy["effective_mode"],
                "always_on_allowed": policy["always_on_allowed"],
                "owner_only": owner_only,
                "listen_scope": policy.get("listen_scope", "owner_only" if owner_only else "all"),
                "blocked_reason": policy["blocked_reason"],
                "last_rejected_reason": "",
                "dropped_segments": get_dropped_segments_count(),
            }
    except Exception as e:
        policy = evaluate_voice_policy()
        owner_only = bool(policy.get("owner_only", policy["owner_configured"] and policy["voiceprint_enabled"]))
        data = {
            "running": False, "state": "idle", "last_error": str(e),
            "owner_configured": policy["owner_configured"],
            "owner_name": policy["owner_name"],
            "voiceprint_enabled": policy["voiceprint_enabled"],
            "requested_always_on": policy["requested_always_on"],
            "effective_mode": policy["effective_mode"],
            "always_on_allowed": policy["always_on_allowed"],
            "owner_only": owner_only,
            "listen_scope": policy.get("listen_scope", "owner_only" if owner_only else "all"),
            "blocked_reason": policy["blocked_reason"],
            "last_rejected_reason": "",
        }
    try:
        from modules.desktop_pet.store import PetStore
        data["last_history_id"] = PetStore.get_instance().get_last_history_id()
    except (sqlite3.Error, ImportError, RuntimeError, OSError):
        data["last_history_id"] = 0
    try:
        from modules.desktop_pet.voice import tts as pet_tts
        data["tts_backend"] = pet_tts.active_backend()
    except Exception:
        data["tts_backend"] = "unknown"
    if not data.get("asr_backend"):
        try:
            from modules.desktop_pet.voice import asr as pet_asr
            data["asr_backend"] = pet_asr.active_asr_backend()
        except Exception:
            data["asr_backend"] = "unknown"
    return {"success": True, "data": data}


@router.post("/voice/transcribe")
async def pet_voice_transcribe(
    file: UploadFile = File(...),
    language: str = Form("zh"),
):
    """手动点击录音转写端点：有主人声纹时先验证主人（非主人返回 403 且不 ASR），无主人时直接转写。"""
    from infra.voiceprint_gate import evaluate_voiceprint_async

    chunks = []
    total = 0
    while True:
        chunk = await file.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_VOICE_UPLOAD_BYTES:
            return JSONResponse(
                status_code=413,
                content={"success": False, "code": "AUDIO_TOO_LARGE", "message": "音频文件超过 25MB 限制"},
            )
        chunks.append(chunk)
    audio_bytes = b"".join(chunks)
    if not audio_bytes:
        return JSONResponse(
            status_code=400,
            content={"success": False, "code": "EMPTY_AUDIO", "message": "音频内容为空"},
        )

    vp = await evaluate_voiceprint_async(
        audio_bytes,
        mode="manual",
        owner_required=True,
        is_raw_pcm=False,
    )
    raw_sim = vp.get("similarity", 0.0)
    try:
        sim_val = float(raw_sim) if not isinstance(raw_sim, bool) else 0.0
        if not math.isfinite(sim_val):
            sim_val = 0.0
    except (TypeError, ValueError):
        sim_val = 0.0

    if not vp.get("allowed"):
        return JSONResponse(
            status_code=403,
            content={
                "success": False,
                "code": "NOT_OWNER",
                "message": "仅识别主人声音",
                "reason": vp.get("reason", "not_owner"),
                "similarity": sim_val,
                "error": {"code": "NOT_OWNER", "message": "仅识别主人声音"},
            },
        )

    lang = str(language or "zh").strip()[:32] or "zh"
    try:
        from infra.data_process.core.speech_recognizer import get_default_recognizer
        recognizer = await get_default_recognizer()
        res = await recognizer.recognize(audio_bytes, language=lang)
        text = str((res.get("text") if isinstance(res, dict) else res) or "").strip()
    except Exception as e:
        logger.warning(f"[Pet] 手动录音转写失败: {e}")
        return JSONResponse(
            status_code=500,
            content={"success": False, "code": "ASR_FAILED", "message": f"语音识别失败: {e}"},
        )

    return {
        "success": True,
        "data": {
            "text": text,
            "owner_verified": bool(vp.get("is_owner")),
            "speaker": vp.get("speaker"),
            "role": vp.get("role"),
            "similarity": sim_val,
        },
    }

# ── 实时语音（全双工 WebSocket，浏览器麦克风备用通道） ──

# @link:block FnModulesDesktopPetApiPetVoiceWebsocket_bc71ac = Structure
@router.websocket("/voice")
async def pet_voice_websocket(websocket: WebSocket):
    """实时语音 WebSocket — 前端麦克风 PCM 音频流 → VAD → ASR → PetEngine → TTS

    启用实时语音即可使用；已配置主人声纹且开启声纹识别时仅识别主人，否则为开放收音模式。
    """
    # WS 握手鉴权 + 本地 Origin 防护：防跨站 WS 劫持（CSWSH）
    from modules.desktop_pet.skydive_api import _ws_local_origin_ok
    from modules.thinking.api_stream import _ws_auth_ok
    if not _ws_local_origin_ok(websocket):
        await websocket.close(code=1008, reason="Forbidden origin")
        return
    if not _ws_auth_ok(websocket):
        await websocket.close(code=1008, reason="Unauthorized")
        return

    from config.settings import settings
    from modules.desktop_pet.store import PetStore

    pet_cfg = PetStore.get_instance().get_config()
    want_realtime = bool(pet_cfg.get("realtime_voice") or getattr(settings, "PERCEPTION_VOICE_REALTIME", False))
    if not want_realtime:
        await websocket.close(code=1008, reason="Realtime voice disabled")
        return

    from modules.desktop_pet.voice.ws_handler import VoiceWebSocketHandler
    handler = VoiceWebSocketHandler(websocket)
    await handler.handle()


try:
    from infra.ports import register as _register_port
    from modules.desktop_pet.pet_engine import get_running_pet_engine as _get_running_pet_engine
    _register_port("desktop_pet.engine", lambda: _get_running_pet_engine())
except ImportError as _exc:
    logger.debug("[<module>] 注册 desktop_pet.engine 端口跳过: %s", _exc)
