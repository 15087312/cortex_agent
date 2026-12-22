"""
WebSocket / SSE 连接管理器（从 api_stream.py 拆出）

负责管理活跃 WebSocket 连接、SSE 订阅队列、帧 ACK 确认及跨线程安全事件扇出。
"""
import asyncio
import uuid
from typing import Dict, Optional

from fastapi import WebSocket

from utils.logger import setup_logger

logger = setup_logger("api_stream")


class ConnectionManager:
    """WebSocket 连接管理器"""

# @link:block FnModulesThinkingApiStreamInit_8626bb = Structure
    def __init__(self):
        self.active_connections: Dict[str, WebSocket] = {}
        # SSE 订阅者：session_id → asyncio.Queue 集合。
        # 工具/流式正文/投影/待办这些帧由 model_runner、projections、pending_requests
        # 直接投给 connection_manager（没有 callback 通道）；没有这张表，SSE 客户端
        # 就只看得到调度事件，看不到工具与流式正文。
        self._streams: Dict[str, set] = {}
        self._lock = asyncio.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # 前端 ack 往返：ack_id → Future。仅事件循环线程访问。
        self._pending_acks: Dict[str, asyncio.Future] = {}

    # ── 前端 ack 往返（真实送达确认） ───────────────────────────────

    def create_ack(self) -> str:
        """创建一个 ack 等待项，返回 ack_id（需在事件循环线程调用）。"""
        ack_id = f"ack_{uuid.uuid4().hex[:16]}"
        loop = asyncio.get_running_loop()
        self._pending_acks[ack_id] = loop.create_future()
        return ack_id

    def resolve_ack(self, ack_id: str) -> bool:
        """前端回执到达时调用：兑现对应 Future。"""
        fut = self._pending_acks.get(ack_id)
        if fut is None or fut.done():
            return False
        fut.set_result(True)
        return True

    def drop_ack(self, ack_id: str) -> None:
        self._pending_acks.pop(ack_id, None)

    async def wait_ack(self, ack_id: str, timeout: float = 2.0) -> bool:
        """等待前端回执；超时/取消返回 False。"""
        fut = self._pending_acks.get(ack_id)
        if fut is None:
            return False
        try:
            return bool(await asyncio.wait_for(asyncio.shield(fut), timeout=timeout))
        except (asyncio.TimeoutError, asyncio.CancelledError):
            return False
        finally:
            self._pending_acks.pop(ack_id, None)

    # ── SSE 订阅（与 WebSocket 并行，互不影响） ──

# @link:block FnModulesThinkingApiStreamSubscribeStream_d2b24d = Structure
    def subscribe_stream(self, session_id: str) -> asyncio.Queue:
        """注册一个 SSE 输出队列（同一会话可多个订阅者），返回队列本身。"""
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._streams.setdefault(session_id, set()).add(q)
        # 纯 SSE 会话从未 connect 过 WebSocket，_loop 会是 None →
        # send_json_from_thread 的扇出会被提前 return 掉。订阅时就记下当前循环。
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError as _exc:
            logger.debug("[subscribe_stream] 忽略 RuntimeError: %s", _exc)
        return q

# @link:block FnModulesThinkingApiStreamUnsubscribeStream_c7e613 = Structure
    def unsubscribe_stream(self, session_id: str, q: asyncio.Queue) -> None:
        subs = self._streams.get(session_id)
        if not subs:
            return
        subs.discard(q)
        if not subs:
            self._streams.pop(session_id, None)

# @link:block FnModulesThinkingApiStreamHasStream_cf63fa = Structure
    def has_stream(self, session_id: str) -> bool:
        return bool(self._streams.get(session_id))

# @link:block FnModulesThinkingApiStreamStreamSessions_0ccde6 = Structure
    def stream_sessions(self) -> list:
        """当前有 SSE 订阅者的会话（与 active_connections 并列的第二个出口）。"""
        return [sid for sid, subs in self._streams.items() if subs]

# @link:block FnModulesThinkingApiStreamPushSessions_2ea6b8 = Structure
    def push_sessions(self) -> list:
        """所有可推送出口的会话：WebSocket 连接 ∪ SSE 订阅（去重保序）。"""
        out = list(self.active_connections.keys())
        for sid in self.stream_sessions():
            if sid not in out:
                out.append(sid)
        return out

# @link:block FnModulesThinkingApiStreamFanoutStreams_a778a5 = Structure
    def _fanout_streams(self, session_id: str, data: dict) -> None:
        """把一帧投给该会话的 SSE 订阅者（只能在事件循环线程上调用）。"""
        for q in list(self._streams.get(session_id) or ()):
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                # 客户端读得比生成慢：丢弃旧帧也没用，这里只记一笔，不阻塞思考
                logger.debug(f"[ConnectionManager] SSE 队列满，丢弃一帧: {session_id[:8]}")

# @link:block FnModulesThinkingApiStreamConnect_73a5f3 = Structure
    async def connect(self, session_id: str, websocket: WebSocket):
        await websocket.accept()
        async with self._lock:
            # 同 session 已有连接（重复连接/会话接管）：先关闭旧连接，
            # 避免"顶掉原连接"后旧连接仍能继续收发消息（会话劫持残留）
            old = self.active_connections.get(session_id)
            if old is not None and old is not websocket:
                # fire-and-forget 关闭：不在锁内 await（starlette close 会等待对端确认，
                # 旧客户端不响应会永久阻塞锁 → 整个连接管理器瘫痪）
                try:
                    asyncio.create_task(self._close_old_connection(old))
                except Exception as _swallowed_err:
                    logger.debug(f"[connect] ignored Exception: {_swallowed_err}")
            self.active_connections[session_id] = websocket
            self._loop = asyncio.get_running_loop()

# @link:block FnModulesThinkingApiStreamCloseOldConnection_1acf14 = Structure
    async def _close_old_connection(self, old: WebSocket):
        """关闭被接管的旧连接（带超时，fire-and-forget）"""
        try:
            await asyncio.wait_for(
                old.close(code=4000, reason="session 已被新连接接管"),
                timeout=2.0,
            )
        except Exception as _swallowed_err:
            logger.warning(f"[_close_old_connection] 关闭被接管旧连接失败: {_swallowed_err}")

# @link:block FnModulesThinkingApiStreamDisconnect_63e004 = Structure
    async def disconnect(self, session_id: str, websocket: WebSocket = None) -> bool:
        """断开连接。

        会话接管时旧连接的 finally 也会走到这里：必须校验它就是要移除的**当前**
        连接，否则旧连接会把新登记的连接删掉，导致新连接收不到任何帧，并误清
        新会话的待审批/待提问。返回是否真的移除了当前出口。
        """
        async with self._lock:
            current = self.active_connections.get(session_id)
            if current is None or (websocket is not None and current is not websocket):
                return False
            del self.active_connections[session_id]
            return True

# @link:block FnModulesThinkingApiStreamHasActiveExport_5d26a4 = Structure
    def has_active_export(self, session_id: str) -> bool:
        """该会话是否还有其它可应答出口（WS 连接或 SSE 订阅）。"""
        return session_id in self.active_connections or self.has_stream(session_id)

# @link:block FnModulesThinkingApiStreamSendJson_4d9cc1 = Structure
    async def send_json(self, session_id: str, data: dict):
        # SSE 与 WebSocket 是两种出口，互不依赖：先扇出再发 WS
        self._fanout_streams(session_id, data)
        # 锁内仅取引用，绝不持全局锁 await 网络 IO（防止单慢客户端阻塞全部会话）
        async with self._lock:
            websocket = self.active_connections.get(session_id)
        if websocket:
            try:
                await websocket.send_json(data)
            except Exception as e:
                # 连接已断开可正常移除；仅当仍指向同一 websocket 时 pop，避免误踢新连接
                logger.warning(f"[WS] 发送失败，移除会话连接 session={session_id}: {type(e).__name__}: {e}")
                async with self._lock:
                    if self.active_connections.get(session_id) is websocket:
                        self.active_connections.pop(session_id, None)

# @link:block FnModulesThinkingApiStreamSendJsonFromThread_318589 = Structure
    def send_json_from_thread(self, session_id: str, data: dict, timeout: float = 5.0) -> bool:
        """从非事件循环线程安全地发送 WebSocket 消息

        使用 run_coroutine_threadsafe 将发送调度到 uvicorn 事件循环。
        返回 True 表示发送成功，False 表示无连接或发送失败。
        """
        if not self._loop or self._loop.is_closed():
            logger.warning("[ConnectionManager] send_json_from_thread: 无可用事件循环")
            return False
        # 纯 SSE 客户端没有 WebSocket 连接，但有流订阅者 → 仍算「有出口」
        if session_id not in self.active_connections and not self.has_stream(session_id):
            logger.debug(f"[ConnectionManager] send_json_from_thread: session {session_id[:8]} 无活跃连接")
            return False

# @link:block FnModulesThinkingApiStreamSend_0e0e7a = Structure
        async def _send():
            self._fanout_streams(session_id, data)
            async with self._lock:
                ws = self.active_connections.get(session_id)
            if ws:
                try:
                    await ws.send_json(data)
                    return True
                except Exception as e:
                    logger.warning(f"[WS] 跨线程发送失败，移除会话连接 session={session_id}: {type(e).__name__}: {e}")
                    async with self._lock:
                        if self.active_connections.get(session_id) is ws:
                            self.active_connections.pop(session_id, None)
            # WS 没有/已断：只要还有 SSE 订阅者，这帧就算没白推
            return self.has_stream(session_id)

        # 已在事件循环线程上调用（如模型流式推理内 _push_reasoning）：不能再走
        # run_coroutine_threadsafe + future.result() 同步阻塞——否则会阻塞事件循环自身，
        # _send 永远无法被调度执行，5s 后超时（TimeoutError，空消息），对话即报错。
        # 改为调度到循环异步执行（fire-and-forget），不阻塞当前协程。
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if current_loop is not None and current_loop is self._loop:
# @link:block FnModulesThinkingApiStreamFireAndForget_9c140c = Structure
            async def _fire_and_forget():
                try:
                    await _send()
                except asyncio.CancelledError:
                    raise  # 取消不能被吞，否则任务/循环收尾语义被破坏
                except Exception as e:
                    # 事件投递路径：fire-and-forget 失败必须可见，否则调用方拿到 True
                    logger.warning(f"[ConnectionManager] fire-and-forget 发送失败 session={session_id}: {e}", exc_info=True)
            asyncio.create_task(_fire_and_forget())
            return True

        try:
            future = asyncio.run_coroutine_threadsafe(_send(), self._loop)
            return future.result(timeout=timeout)
        except Exception as e:
            logger.error(f"[ConnectionManager] send_json_from_thread 失败: {e}")
            return False

# @link:block FnModulesThinkingApiStreamBroadcast_4670d1 = Structure
    async def broadcast(self, data: dict):
        for session_id in self.push_sessions():
            await self.send_json(session_id, data)
