"""统一前端推送出口 — 握手确认 + 连续持久化 + WS 推送

所有"大模型生成内容 → 推送到前端"的路径必须走本模块的统一出口，不再各自实现：

    1. confirm_frontend_connection()   — LLM 调用前握手，确认前端可达（不可达则跳过 LLM）
    2. push_content()                  — LLM 后统一推送：先无条件持久化到会话历史（连续持久化，
                                         防前端中途退出丢消息，重连可从历史恢复），再 WS 实时送达
    3. generate_and_push()             — 统一流程：握手 → LLM → 持久化 → 推送

调用方只需传入自己的 LLM 协程 + 事件参数，握手/持久化/推送细节全部在本模块内统一实现，
避免各推送点零散重复实现、遗漏握手或遗漏持久化。
"""
import asyncio
import threading
from typing import Any, Awaitable, Callable, Dict, Optional

from utils.logger import setup_logger

logger = setup_logger("frontend_channel")

# 通过模块引用访问 api_stream（避免 import 时绑定快照，便于测试替换 connection_manager 等）
import modules.thinking.api_stream as _api_stream  # noqa: E402


# @link:block FnModulesThinkingFrontendChannelConnections_adeb50 = Structure
def _connections():
    return _api_stream.connection_manager


# @link:block FnModulesThinkingFrontendChannelBuildEvent_e80967 = Structure
def _build_event(*args, **kwargs):
    return _api_stream._build_event(*args, **kwargs)


# @link:block FnModulesThinkingFrontendChannelGetThinkingSystem_cad7d4 = Structure
def _get_thinking_system():
    return _api_stream.get_thinking_system()


# @link:block FnModulesThinkingFrontendChannelMainEventLoop_523aa4 = Structure
def _main_event_loop():
    return _api_stream._main_event_loop


# @link:block FnModulesThinkingFrontendChannelResolvePersistIdentity_7bfb07 = Structure
def _resolve_persist_identity(role: str, explicit: str = "") -> str:
    """消息落库时确定「发言当时」的身份名。

    背景：身份名必须随消息落库，否则切人设后历史发言者会统一回退成默认名。
    api_stream / chat_gateway 的主对话路径已显式传 identity_name；但经本模块
    push_content / generate_and_push 落库的消息（定时任务、主动搭话等）此前
    没带身份名，导致这类历史消息显示错人设。

    - user / system 消息不带身份名（前端分别显示「我」/ 系统标签）
    - 非 user 消息：优先用调用方显式传入的；否则取当前激活的人设名。
      push_content 紧跟在 LLM 生成之后调用，此刻的激活人设即发言者。
    """
    if role in ("user", "system"):
        return ""
    if explicit:
        return explicit
    try:
        return _api_stream._resolve_active_identity_name() or ""
    except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError) as e:
        logger.debug(f"[前端通道] 解析身份名失败: {e}")
        return ""


# @link:block FnModulesThinkingFrontendChannelStreamSessions_f73d7e = Structure
def _stream_sessions(cm=None) -> list:
    """SSE 订阅中的会话——与 WebSocket 并列的第二个前端出口。

    纯 SSE 客户端从不 `connect` WebSocket，只看 `active_connections` 会把它们
    当成“前端已断开”，于是握手失败、消息不推。测试桩没有这张表时按空处理。
    """
    try:
        cm = cm or _connections()
        fn = getattr(cm, "stream_sessions", None)
        return list(fn() or ()) if callable(fn) else []
    except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError) as e:
        logger.debug(f"[连接确认] 读取 SSE 订阅失败: {e}")
        return []


# @link:block FnModulesThinkingFrontendChannelChannels_c43650 = Structure
def _channels(cm=None) -> list:
    """所有可推送的会话出口（WebSocket 连接 ∪ SSE 订阅），去重保序。"""
    cm = cm or _connections()
    out = []
    for sid in list(getattr(cm, "active_connections", {}) or {}) + _stream_sessions(cm):
        if sid not in out:
            out.append(sid)
    return out


# @link:block FnModulesThinkingFrontendChannelConfirmFrontendConnection_c0736b = Structure
def confirm_frontend_connection(session_id: str = None) -> bool:
    """LLM 调用前握手：确认前端 WS 推送链路可达。

    - session_id=None：向所有活跃连接发握手事件，任一送达 → True（用于广播场景）
    - session_id=指定：仅确认该 session 的连接（用于按会话推送场景）

    握手事件 content 为空，前端 `_onProactive` 等处理器会忽略，不污染消息流。
    返回 False 时调用方应跳过 LLM 调用——避免模型生成内容后因前端离线而丢失（白耗 API）。
    """
    try:
        cm = _connections()
        # SSE 订阅也算在线：纯 SSE 会话正在流式等本轮输出，不能握手失败跳过 LLM
        channels = _channels(cm)
        if not channels:
            return False
        event = _build_event(
            session_id="",
            msg_type="proactive",
            event="proactive_handshake",
            content="",
            role="system",
            data={"handshake": True},
        )
        candidates = [session_id] if session_id else channels
        # 同步接口（供 daemon 线程调用）。若在事件循环内使用会与主 loop 冲突，
        # async 场景请用 generate_and_push（内部 async 确认）。
        for sid in candidates:
            if cm.send_json_from_thread(sid, event):
                return True
        return False
    except Exception as e:
        logger.debug(f"[连接确认] 失败: {e}")
        return False


# @link:block FnModulesThinkingFrontendChannelConfirmAsync_038b9d = Structure
async def _confirm_async(session_id: str = None) -> bool:
    """async 握手确认：在事件循环内 await 发送，避免 run_coroutine_threadsafe 自锁。"""
    cm = _connections()
    channels = _channels(cm)
    if not channels:
        return False
    event = _build_event(
        session_id="",
        msg_type="proactive",
        event="proactive_handshake",
        content="",
        role="system",
        data={"handshake": True},
    )
    candidates = [session_id] if session_id else channels
    for sid in candidates:
        try:
            await cm.send_json(sid, event)
            return True
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError):
            continue
    return False


# @link:block FnModulesThinkingFrontendChannelConfirmDelivery_9f4a21 = Structure
async def confirm_frontend_delivery(session_id: str = None, timeout: float = 1.5) -> bool:
    """真实送达确认（前端 ack 往返），优先于存在性握手。

    - 发一帧 require_ack 的 proactive_handshake（content 为空，前端忽略显示）；
    - 前端经 WS 或 POST /stream/ack 回传 ack_id；
    - 收到回执 → True（帧确实到了前端）；超时 → 退回同步存在性判断，
      保证旧前端 / CLI TUI / 测试替身不会被误判离线。
    """
    cm = _connections()
    # 测试替身 / 旧连接管理器没有 ack API → 直接退回存在性判断（也保持 59 处 monkeypatch 生效）
    if not hasattr(cm, "create_ack") or not hasattr(cm, "wait_ack"):
        return confirm_frontend_connection(session_id)

    raw_candidates = [session_id] if session_id else (_channels(cm) or [])
    # send_json 在无出口时会静默 no-op（不抛异常），必须提前确认出口，
    # 否则会白等 ack 超时；也保证只 patch 同步函数的旧测试不被延迟。
    candidates = []
    for sid in raw_candidates:
        has_stream = getattr(cm, "has_stream", None)
        if sid in (getattr(cm, "active_connections", {}) or {}) or (
            callable(has_stream) and has_stream(sid)
        ):
            candidates.append(sid)
    if not candidates:
        # 没有任何出口：不必发探针，直接走原存在性判断（也兼容只 patch 同步函数的新旧测试）
        return confirm_frontend_connection(session_id)
    try:
        ack_id = cm.create_ack()
    except RuntimeError:
        # 无运行中的事件循环（异常调用上下文）→ 退回存在性判断
        return confirm_frontend_connection(session_id)

    event = _build_event(
        session_id="", msg_type="proactive", event="proactive_handshake",
        content="", role="system",
        data={"handshake": True},
    )
    event["require_ack"] = True
    event["ack_id"] = ack_id
    sent_any = False
    for sid in candidates:
        try:
            await cm.send_json(sid, event)
            sent_any = True
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError):
            continue
    if not sent_any:
        # 没有出口可发探针：不等待 ack，直接走原存在性判断
        cm.drop_ack(ack_id)
        return confirm_frontend_connection(session_id)
    try:
        if await cm.wait_ack(ack_id, timeout=timeout):
            return True
    finally:
        cm.drop_ack(ack_id)
    # ack 超时：退回存在性判断，兼容不回执的客户端
    return confirm_frontend_connection(session_id)


# @link:block FnModulesThinkingFrontendChannelRunAsync_763337 = Structure
def _run_async(coro):
    """在独立线程中同步执行异步协程（不阻塞主事件循环）"""
# @link:block FnModulesThinkingFrontendChannelRunTaskWrapped_e081b6 = Structure
    async def _run_task_wrapped():
        return await asyncio.create_task(coro)
    return asyncio.run(_run_task_wrapped())


# @link:block FnModulesThinkingFrontendChannelPersistMessage_cd3151 = Structure
async def _persist_message(session_id: Optional[str], role: str, content: str,
                           identity_name: str = "") -> str:
    """连续持久化：无条件写入会话历史（agent 内存会话或 chatonly DB），返回消息 id。

    消息始终落库/落会话——前端任意时刻断线，重连后都能从历史恢复看到。
    identity_name 随消息落库：切人设后历史发言者保持发言当时的人设。
    """
    msg_id = ""
    ident = _resolve_persist_identity(role, identity_name)
    # 仅当身份名非空才传 kwarg：兼容旧的 _append_message 实现/测试桩，避免空串写进 metadata
    append_kw = {"identity_name": ident} if ident else {}
    try:
        system = _get_thinking_system()
        if session_id in system.sessions:
            # 尽量在当前事件循环内直接 await（async 场景），跨线程场景（daemon 线程
            # 调 run_in_main_loop）才提交到主 loop——避免 run_coroutine_threadsafe 自锁。
            loop = _connections()._loop or _main_event_loop()
            current = None
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is not None and loop is not None and loop is current:
                msg_id = await system._append_message(session_id, role, content, **append_kw)
            elif loop and not loop.is_closed():
                fut = asyncio.run_coroutine_threadsafe(
                    system._append_message(session_id, role, content, **append_kw), loop)
                msg_id = fut.result(timeout=10)
            else:
                msg_id = _run_async(system._append_message(session_id, role, content, **append_kw))
        else:
            # chatonly 等非 agent 内存会话：直接落 DB（会话记忆由 DB 恢复，前端可追溯）
            from modules.database.session_repo import get_session_repo
            save_kw = {"metadata": {"identity_name": ident}} if ident else {}
            repo = get_session_repo()
            msg_id = repo.save_message(session_id, role, content, **save_kw)  # type: ignore[arg-type]  # 广播(None)场景由外层 except 兜底
            # 记忆提炼计数：与 agent 路径共用阈值机制
            if msg_id and ident and role not in ("system", "tool") and session_id:
                try:
                    from modules.memory.threshold_extract import record_message, check_and_extract
                    if record_message(repo, ident, msg_id):
                        asyncio.create_task(check_and_extract(session_id))
                except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
                    logger.debug(f"[事件记忆] 计数失败 (非致命): {e}")
    except Exception as e:
        logger.error(f"消息持久化失败: {e}")
    return msg_id


# @link:block Frontend_Push = Write · Emit
async def push_content(
    session_id: Optional[str],
    *,
    msg_type: str,
    event: str,
    content: str,
    role: str = "assistant",
    data: Optional[Dict[str, Any]] = None,
    persist: bool = True,
    require_ack: bool = False,
    identity_name: str = "",
) -> bool:
    """统一推送出口：连续持久化 + WS 推送 + 版本号 + 可选 ACK。

    始终先持久化（防中途退出丢消息），再实时推送到活跃 WS 连接。
    返回是否实时送达（False 表示前端当前离线但消息已持久化，重连后可恢复）。
    identity_name：发言者身份名，随消息落库；留空则按当前激活人设解析。
    """
    msg_id = ""
    if persist:
        msg_id = await _persist_message(session_id, role, content, identity_name=identity_name)

    event_obj = _build_event(
        session_id=session_id,
        msg_type=msg_type,
        event=event,
        content=content,
        role=role,
        require_ack=require_ack,
        data={**(data or {}), "message_id": msg_id},
    )

    sent_any = False
    try:
        cm = _connections()
        # 逐个出口推：WebSocket 与 SSE 都在 send_json 内扇出，SSE 会话没连 WS 也要发
        for sid in _channels(cm):
            try:
                await cm.send_json(sid, event_obj)
                sent_any = True
            except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError):
                continue
        if not sent_any and persist:
            logger.warning(
                f"[前端通道] 无活跃 WebSocket 连接，消息已持久化到会话历史 "
                f"(session={(session_id or '?')[:8]}, event={event})"
            )
    except Exception as e:
        logger.error(f"消息推送失败: {e}")
    return sent_any


# @link:block FnModulesThinkingFrontendChannelGenerateAndPush_8560c2 = Structure
async def generate_and_push(
    session_id: Optional[str],
    llm_fn: Callable[[], Awaitable[str]],
    *,
    msg_type: str,
    event: str,
    role: str = "assistant",
    data: Optional[Dict[str, Any]] = None,
    persist: bool = True,
    handshake_session_id: Optional[str] = None,
    identity_name: str = "",
) -> Optional[str]:
    """统一流程：握手确认 → LLM 生成 → 持久化 → 推送。

    握手失败（前端不可达）时跳过 LLM 调用并返回 None——省 token、不产生无处送达的内容。
    返回生成的文本；LLM 返回空或握手失败返回 None。

    - session_id：推送/持久化归属的会话
    - handshake_session_id：握手确认的会话。
      默认 None=广播（任一前端在线即可）——主动搭话/定时任务等"广播给所有连接"的
      场景目标 session 未必是前端当前连接，必须广播握手，否则会因该 session 无连接
      而错误跳过 LLM。按会话对话（如 api_stream.think）才显式传具体 session。
    """
    if not await _confirm_async(handshake_session_id):
        logger.debug(
            f"[前端通道] 前端不可达，跳过 LLM 调用 (handshake={handshake_session_id or '(广播)'})"
        )
        return None
    text = await llm_fn()
    if not text or not str(text).strip():
        return None
    text = str(text).strip()
    await push_content(
        session_id,
        msg_type=msg_type,
        event=event,
        content=text,
        role=role,
        data=data,
        persist=persist,
        identity_name=identity_name,
    )
    return text
