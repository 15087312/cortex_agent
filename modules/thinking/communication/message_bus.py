"""
模型消息总线 — 模型间通信基础设施

支持:
- 寻址消息 (point-to-point)
- 请求-响应 (RPC 风格，带超时)
- 广播 (一对多)
- 订阅 (推模式)
- 消息 TTL 自动清理

替代 GlobalContextPool 的通信角色（数据存储角色保留）。
"""
import json
import math
import os
import time
import uuid
import asyncio
import threading
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional, Any, Callable
from dataclasses import dataclass, field
from collections import defaultdict, deque

from infra.runtime_sqlite import runtime_path
from modules.thinking.communication.durable_queue import BusBackpressureError, DurableQueue
from utils.logger import setup_logger

logger = setup_logger("message_bus")

# 配置
MAX_QUEUE_SIZE = 1000
DEFAULT_MAX_DURABLE_PENDING = 10_000
DEFAULT_TTL = 300  # 5 分钟


class MessageType(str, Enum):
    """消息类型"""
    TASK_ASSIGN = "task_assign"            # 任务分配 (large → supervisor)
    TASK_RESULT = "task_result"            # 任务结果 (supervisor → large)
    EXPERT_DISPATCH = "expert_dispatch"    # 专家调度 (supervisor → expert)
    EXPERT_RESULT = "expert_result"        # 专家结果 (expert → supervisor)
    QUERY = "query"                        # 信息查询 (任意 → 任意)
    RESPONSE = "response"                  # 查询响应
    BROADCAST = "broadcast"                # 广播 (large → 所有)
    ALERT = "alert"                        # 警报 (任意 → large)
    HEARTBEAT = "heartbeat"                # 心跳
    SYSTEM = "system"                      # 系统消息


@dataclass
class Message:
    """消息 — 模型间通信的基本单位"""

    msg_id: str = ""
    msg_type: MessageType = MessageType.SYSTEM
    sender: str = ""                       # 发送者 model_id
    recipient: str = ""                    # 接收者 model_id 或 "broadcast"
    correlation_id: str = ""               # 请求-响应匹配 ID
    content: Any = None                    # 消息体
    timestamp: float = field(default_factory=time.time)
    ttl: float = DEFAULT_TTL               # 过期时间 (秒)
    metadata: Dict[str, Any] = field(default_factory=dict)
    delivery_token: str = ""  # 仅一次领取有效，不从发送者元数据读取
    delivery_attempt: int = 0
    acknowledges: tuple[str, str] | None = None  # 服务端内部的委托确认，不序列化

# @link:block FnModulesThinkingCommunicationMessageBusPostInit_5839d9 = Structure
    def __post_init__(self):
        if not self.msg_id:
            self.msg_id = f"msg_{int(self.timestamp)}_{uuid.uuid4().hex[:8]}"

# @link:block FnModulesThinkingCommunicationMessageBusExpired_0b3ddc = Structure
    @property
    def expired(self) -> bool:
        return (time.time() - self.timestamp) > self.ttl

# @link:block FnModulesThinkingCommunicationMessageBusToDict_105e7a = Structure
    def to_dict(self) -> dict:
        return {
            "msg_id": self.msg_id,
            "msg_type": self.msg_type.value,
            "sender": self.sender,
            "recipient": self.recipient,
            "correlation_id": self.correlation_id,
            "content": str(self.content) if self.content else "",
            "timestamp": self.timestamp,
            "metadata": self.metadata,
        }


def _delivery_key(msg: Message) -> str:
    """同一委托的进度提醒和最终结果分别去重。普通用户输入复用固定 probe_id，只走内存。"""
    data = msg.content if isinstance(msg.content, dict) else {}
    action = data.get("action") if msg.msg_type == MessageType.SYSTEM else ""
    if action == "probe_started" and data.get("probe_id") == "probe_user_input":
        return ""
    if action == "thinking_result" and data.get("timeout"):
        return ""  # 进度提醒和最终结果不能共享去重键
    if action in ("probe_started", "thinking_result"):
        kind = action
    elif msg.msg_type in (MessageType.TASK_ASSIGN, MessageType.TASK_RESULT,
                          MessageType.EXPERT_DISPATCH, MessageType.EXPERT_RESULT):
        kind = msg.msg_type.value
    else:
        return ""
    identity = (msg.metadata.get("dedup_key") or data.get("delegation_id") or data.get("probe_id")
                or msg.correlation_id or data.get("task_id") or msg.msg_id)
    return json.dumps([kind, identity], ensure_ascii=False)


def _restore(body: dict) -> Message:
    return Message(**{**body, "msg_type": MessageType(body["msg_type"])})


class ModelMessageBus:
    """模型消息总线"""

# @link:block FnModulesThinkingCommunicationMessageBusInit_cd8d86 = Structure
    def __init__(self, db_path: str | Path | None = None, *, lease_seconds: float = 30.0,
                 max_attempts: int = 5, retry_delay: float = 1.0,
                 max_durable_pending: int | None = None):
        self.db_path = runtime_path(db_path)
        self.lease_seconds = max(0.01, float(lease_seconds))
        self._max_attempts = max_attempts
        self._retry_delay = max(0.0, float(retry_delay))
        if max_durable_pending is None:
            raw_limit = os.environ.get("CORTEX_BUS_MAX_PENDING", "").strip()
            try:
                max_durable_pending = max(0, int(raw_limit)) if raw_limit else DEFAULT_MAX_DURABLE_PENDING
            except ValueError:
                max_durable_pending = DEFAULT_MAX_DURABLE_PENDING
        self._max_durable_pending = max(0, int(max_durable_pending))
        self._durable: DurableQueue | None = None
        # 消息队列: recipient_id → deque[Message]
        self._queues: Dict[str, deque] = defaultdict(lambda: deque(maxlen=MAX_QUEUE_SIZE))
        # 响应等待: correlation_id → asyncio.Future
        self._pending_responses: Dict[str, asyncio.Future] = {}
        # 订阅者: recipient_id → List[callback]
        self._subscriptions: Dict[str, List[Callable]] = defaultdict(list)
        # 广播历史 (最近 200 条)
        self._broadcast_history: deque = deque(maxlen=200)
        # 统计
        self._stats = {"sent": 0, "received": 0, "expired": 0, "broadcasts": 0, "dropped": 0}
        # S6: 事件发射器 (per-session，供 WebSocket 流使用) - session_id → emitter
        self._event_emitters: Dict[str, Optional[Callable[[Dict[str, Any]], None]]] = {}

        # 异步锁（事件循环变化时自动重建）
        self.__lock_loop_id: int | None
        try:
            self.__lock_loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            self.__lock_loop_id = None
        self.__lock = asyncio.Lock()
        logger.info("[消息总线] 初始化完成")

# @link:block FnModulesThinkingCommunicationMessageBusLock_95adac = Structure
    @property
    def lock(self) -> asyncio.Lock:
        """获取当前事件循环的锁 — 跨循环时自动重建"""
        try:
            current_loop = asyncio.get_running_loop()
            current_id = id(current_loop)
        except RuntimeError:
            # 无运行中的事件循环，返回已有的锁
            return self.__lock

        if current_id != self.__lock_loop_id:
            logger.warning("[消息总线] 检测到事件循环变化，重建 async lock")
            self.__lock = asyncio.Lock()
            self.__lock_loop_id = current_id
        return self.__lock

    # ------------------------------------------------------------------
    # 事件发射器 (将消息总线事件桥接到 WebSocket 流)
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingCommunicationMessageBusSetEventEmitter_b3ff2d = Structure
    def set_event_emitter(
        self,
        emitter: Optional[Callable[[Dict[str, Any]], None]],
        session_id: str = "",
    ) -> None:
        """设置事件发射器 — 所有 send/broadcast 都会回调此函数

        Args:
            emitter: fn(event_dict) — 接收统一事件字典
            session_id: 会话ID（per-session 隔离；留空表示全局设置）
        """
        if session_id:
            if emitter is None:
                self._event_emitters.pop(session_id, None)
            else:
                self._event_emitters[session_id] = emitter
        else:
            # 全局/广播模式
            if emitter is None:
                self._event_emitters.clear()
            else:
                self._event_emitters[""] = emitter

# @link:block FnModulesThinkingCommunicationMessageBusEmitEvent_1a4d8a = Structure
    def _emit_event(self, event_type: str, message: "Message", extra: Dict[str, Any] = None) -> None:
        """向已注册的事件发射器发送事件"""
        # 只转发 broadcast 事件（Blackboard 对话框条目），过滤内部协调噪音
        if event_type != "broadcast":
            return
        # S6: 从 message.metadata 或尝试获取 session_id
        session_id = message.metadata.get("session_id", "") if message.metadata else ""

        # 优先使用 session-specific emitter，其次使用全局 emitter
        emitter = self._event_emitters.get(session_id)
        if emitter is None and session_id:
            # 如果没有特定会话的 emitter，试试全局
            emitter = self._event_emitters.get("")

        if emitter is None:
            return

        event = {
            "event_id": message.msg_id,
            "timestamp": message.timestamp,
            "source": message.sender,
            "type": "model_comm",
            "action": event_type,
            "target": message.recipient,
            "success": True,
            "latency_ms": 0,
            "payload": {
                "msg_type": message.msg_type.value,
                "sender": message.sender,
                "recipient": message.recipient,
                "content": message.content if isinstance(message.content, dict) else (str(message.content) if message.content else ""),
                "correlation_id": message.correlation_id,
                "metadata": message.metadata,
                **(extra or {}),
            }
        }
        try:
            emitter(event)
        except Exception as e:
            # 该 emitter 承载审批/提问/工具卡片；失败意味着用户看不到卡片，
            # 请求只能等审批超时（§133.2 结论层）。
            logger.warning(f"[消息总线] 事件发射器回调失败 session={session_id or 'global'}: {e}", exc_info=True)

    # ------------------------------------------------------------------
    # 发送
    # ------------------------------------------------------------------

    def _queue(self) -> DurableQueue:
        if self._durable is None:
            self._durable = DurableQueue(
                self.db_path,
                self.lease_seconds,
                self._max_attempts,
                max_pending=self._max_durable_pending,
            )
        return self._durable

    def _counts(self, recipient: str | None = None) -> dict[str, int]:
        return self._queue().ready_counts(recipient) if self.db_path.is_file() else {}

    async def ack(self, message: Message) -> bool:
        """处理成功且持久化后才确认，旧令牌、重复确认均返回 False。"""
        return bool(message.delivery_token and self._queue().complete(message.msg_id, message.delivery_token))

    async def nack(self, message: Message, *, delay: float | None = None) -> bool:
        """失败退回，默认指数退避。到达尝试上限后保留为死信。"""
        if delay is None:
            delay = min(60.0, self._retry_delay * 2 ** min(10, max(0, message.delivery_attempt - 1)))
        return bool(message.delivery_token and self._queue().complete(
            message.msg_id, message.delivery_token, retry_after=delay,
        ))

    async def renew(self, message: Message) -> bool:
        return bool(message.delivery_token and self._queue().renew(message.msg_id, message.delivery_token))

    def delivery_status(self, msg_id: str) -> dict:
        return self._queue().status(msg_id) if self.db_path.is_file() else {}

    # @link:block BusSend = Write · Emit
    async def send(self, message: Message) -> str:
        """发送消息到指定接收者

        Returns:
            msg_id
        """
        async with self.lock:
            key = _delivery_key(message)
            if key:
                body = {**message.to_dict(), "content": message.content, "ttl": message.ttl}
                # 持久消息不沿用聊天的五分钟 TTL，仅接受派发方显式指定的工作期限。
                ttl = message.content.get("ttl_seconds") if isinstance(message.content, dict) else None
                expires = message.timestamp + float(ttl) if ttl is not None else None
                if expires is not None and (isinstance(ttl, bool) or not math.isfinite(expires)):
                    raise ValueError("委托期限无效")
                msg_id, inserted = self._queue().enqueue(body, key, expires, message.acknowledges)
                if not inserted:
                    return msg_id
            else:
                q = self._queues[message.recipient]
                if q.maxlen is not None and len(q) >= q.maxlen:
                    self._stats["dropped"] += 1
                    logger.warning(
                        f"[消息总线] 轻量队列已满，淘汰最旧消息 recipient={message.recipient} "
                        f"maxlen={q.maxlen} dropped={self._stats['dropped']}"
                    )
                q.append(message)
            self._stats["sent"] += 1

        logger.debug(
            f"[消息总线] {message.sender} → {message.recipient} "
            f"[{message.msg_type.value}] {message.msg_id}"
        )
        self._emit_event("message_sent", message)
        await self.notify_subscribers(message.recipient)
        return message.msg_id

    # @link:block BusBroadcast = Write · Emit
    async def broadcast(self, message: Message) -> str:
        """广播消息到所有已知接收者（按 session_id 隔离且跳过编排控制通道，防跨会话泄漏与队列淹没）"""
        message.msg_type = MessageType.BROADCAST
        msg_sid = (message.metadata or {}).get("session_id") or ""
        async with self.lock:
            # 发送给同会话（或全局）活跃接收者，跳过 orchestrator 控制通道避免淹没 thinking_complete
            known_recipients = []
            for recipient in list(self._queues.keys()):
                if recipient == message.sender:
                    continue
                if recipient.startswith("orchestrator@") or recipient == "orchestrator":
                    continue
                if msg_sid and "@" in recipient:
                    _, rec_sid = recipient.rsplit("@", 1)
                    if rec_sid and rec_sid != msg_sid:
                        continue
                known_recipients.append(recipient)
                msg_copy = Message(
                    msg_type=MessageType.BROADCAST,
                    sender=message.sender,
                    recipient=recipient,
                    content=message.content,
                    correlation_id=message.correlation_id,
                    metadata=message.metadata,
                )
                q = self._queues[recipient]
                if q.maxlen is not None and len(q) >= q.maxlen:
                    self._stats["dropped"] += 1
                q.append(msg_copy)

            self._broadcast_history.append(message)
            self._stats["broadcasts"] += 1
            self._stats["sent"] += len(known_recipients)

        logger.info(f"[消息总线] 广播: {message.sender} → {len(known_recipients)} 个接收者")
        self._emit_event("broadcast", message, {"recipient_count": len(known_recipients)})
        return message.msg_id

    # @link:block BusRequest = Emit · Retrieve
    async def request(self, message: Message, timeout: float = 30) -> Optional[Message]:
        """发送请求并等待响应 (RPC 风格)

        Args:
            message: 请求消息
            timeout: 超时秒数

        Returns:
            响应消息，超时返回 None
        """
        correlation_id = message.correlation_id or f"corr_{uuid.uuid4().hex[:8]}"
        message.correlation_id = correlation_id

        # 创建等待 Future
        future = asyncio.get_running_loop().create_future()
        async with self.lock:
            self._pending_responses[correlation_id] = future

        # 发送请求
        await self.send(message)

        try:
            response = await asyncio.wait_for(future, timeout=timeout)
            return response
        except asyncio.TimeoutError:
            logger.warning(f"[消息总线] 请求超时: {correlation_id} ({timeout}s)")
            return None
        finally:
            async with self.lock:
                self._pending_responses.pop(correlation_id, None)

# @link:block FnModulesThinkingCommunicationMessageBusSendResponse_146375 = Structure
    async def send_response(self, request_msg: Message, content: Any) -> str:
        """发送响应消息"""
        response = Message(
            msg_type=MessageType.RESPONSE,
            sender=request_msg.recipient,
            recipient=request_msg.sender,
            correlation_id=request_msg.correlation_id,
            content=content,
        )

        # 检查是否有等待的 Future
        async with self.lock:
            future = self._pending_responses.pop(request_msg.correlation_id, None)

        if future and not future.done():
            future.set_result(response)
            logger.debug(f"[消息总线] 响应匹配: {request_msg.correlation_id}")
        else:
            # 无等待者，作为普通消息发送
            await self.send(response)

        self._emit_event("response_sent", response)
        return response.msg_id

    # ------------------------------------------------------------------
    # 接收
    # ------------------------------------------------------------------

    # @link:block BusReceive = Retrieve
    async def receive(self, recipient_id: str, limit: int = 10, *, include_durable: bool = True,
                      delegation_ids: tuple[str, ...] | None = None) -> List[Message]:
        """接收消息（推荐用于 async 上下文）"""
        async with self.lock:
            messages = []
            if include_durable and self.db_path.is_file():
                messages = [_restore(row) for row in self._queue().receive(recipient_id, limit, delegation_ids=delegation_ids)]
            queue = self._queues.get(recipient_id, deque())
            for _ in range(min(limit - len(messages), len(queue))):
                msg = queue.popleft()
                if not msg.expired:
                    messages.append(msg)
                else:
                    self._stats["expired"] += 1
            self._stats["received"] += len(messages)
            if len(queue) == 0 and not self._subscriptions.get(recipient_id):
                self._queues.pop(recipient_id, None)
            return messages

    # @link:block BusReceiveOne = Retrieve
    async def receive_one(self, recipient_id: str) -> Optional[Message]:
        """接收一条消息"""
        messages = await self.receive(recipient_id, limit=1)
        return messages[0] if messages else None

# @link:block FnModulesThinkingCommunicationMessageBusPeek_3578c0 = Structure
    async def peek(self, recipient_id: str, limit: int = 50) -> List[Message]:
        """查看消息但不消费（非破坏性读取）"""
        async with self.lock:
            queue = self._queues.get(recipient_id, deque())
            messages = []
            if self.db_path.is_file():
                messages = [_restore(row) for row in self._queue().receive(recipient_id, limit, peek=True)]
            for msg in list(queue)[:max(0, limit - len(messages))]:
                if not msg.expired:
                    messages.append(msg)
            return messages

# @link:block FnModulesThinkingCommunicationMessageBusPeekAll_86bcc5 = Structure
    async def peek_all(self) -> Dict[str, List[Message]]:
        """查看所有队列的消息（非破坏性）"""
        async with self.lock:
            result = {rid: [_restore(row) for row in self._queue().receive(rid, n, peek=True)]
                      for rid, n in self._counts().items()}
            for rid, queue in self._queues.items():
                msgs = [msg for msg in list(queue) if not msg.expired]
                if msgs:
                    result.setdefault(rid, []).extend(msgs)
            return result

# @link:block FnModulesThinkingCommunicationMessageBusListRecipients_5bf3aa = Structure
    async def list_recipients(self) -> List[str]:
        """列出所有已知的接收者ID"""
        async with self.lock:
            return list(dict.fromkeys([*self._queues, *self._counts()]))

    # ------------------------------------------------------------------
    # 订阅
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingCommunicationMessageBusSubscribe_c26825 = Structure
    async def subscribe(self, recipient_id: str, callback: Callable[[Message], Any]) -> None:
        """订阅消息 — 当有新消息时回调"""
        async with self.lock:
            self._subscriptions[recipient_id].append(callback)
            self._queues.setdefault(recipient_id, deque(maxlen=MAX_QUEUE_SIZE))
            pending = bool(self._counts(recipient_id))
        if pending:
            await self.notify_subscribers(recipient_id)
        logger.debug(f"[消息总线] 订阅: {recipient_id} (回调数: {len(self._subscriptions[recipient_id])})")

# @link:block FnModulesThinkingCommunicationMessageBusUnsubscribe_1af6c2 = Structure
    async def unsubscribe(self, recipient_id: str, callback: Callable = None) -> None:
        """取消订阅（同时清理空订阅键与空闲队列，避免历史会话地址无限堆积）"""
        async with self.lock:
            if callback is None:
                self._subscriptions.pop(recipient_id, None)
            elif recipient_id in self._subscriptions:
                # bound method 每次访问都是新对象，`is` 永远不相等 → 订阅退不掉。
                # 用 `==` 比较（普通函数仍是身份比较），保证 stop_listening 真注销。
                remaining = [
                    cb for cb in self._subscriptions[recipient_id] if cb != callback
                ]
                if remaining:
                    self._subscriptions[recipient_id] = remaining
                else:
                    self._subscriptions.pop(recipient_id, None)
            if recipient_id not in self._subscriptions:
                q = self._queues.get(recipient_id)
                if q is not None and len(q) == 0:
                    self._queues.pop(recipient_id, None)

# @link:block FnModulesThinkingCommunicationMessageBusNotifySubscribers_634a6f = Structure
    async def notify_subscribers(self, recipient_id: str) -> None:
        """通知订阅者有新消息"""
        async with self.lock:
            callbacks = list(self._subscriptions.get(recipient_id, ()))
        for cb in callbacks:
            try:
                if asyncio.iscoroutinefunction(cb):
                    await cb(None)
                else:
                    cb(None)
            except Exception as e:
                logger.warning(f"[消息总线] 订阅回调异常: {e}")

    # ------------------------------------------------------------------
    # 维护
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingCommunicationMessageBusCleanup_7e2c51 = Structure
    async def cleanup(self) -> int:
        """清理过期消息、空历史队列和悬挂的 Future"""
        removed = 0
        async with self.lock:
            stale_queues = []
            for rid, queue in self._queues.items():
                while queue and queue[0].expired:
                    queue.popleft()
                    removed += 1
                    self._stats["expired"] += 1
                if len(queue) == 0 and rid not in self._subscriptions:
                    stale_queues.append(rid)
            for rid in stale_queues:
                self._queues.pop(rid, None)

            # 清理已完成或已取消的 Future
            stale_futures = [
                cid for cid, f in self._pending_responses.items()
                if f.done()
            ]
            for cid in stale_futures:
                self._pending_responses.pop(cid, None)
                removed += 1

        if removed:
            logger.debug(f"[消息总线] 清理 {removed} 条过期消息/悬挂 Future")
        return removed

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingCommunicationMessageBusGetQueueSize_adf75c = Structure
    async def get_queue_size(self, recipient_id: str = None) -> int:
        if recipient_id:
            async with self.lock:
                return len(self._queues.get(recipient_id, deque())) + self._counts(recipient_id).get(recipient_id, 0)
        async with self.lock:
            return sum(len(q) for q in self._queues.values()) + sum(self._counts().values())

# @link:block FnModulesThinkingCommunicationMessageBusGetStats_672ded = Structure
    async def get_stats(self) -> dict:
        async with self.lock:
            stats = dict(self._stats)
        stats["queue_count"] = len(await self.list_recipients())
        stats["pending_responses"] = len(self._pending_responses)
        stats["subscription_count"] = sum(len(v) for v in self._subscriptions.values())
        stats["total_queued"] = await self.get_queue_size()
        return stats

# @link:block FnModulesThinkingCommunicationMessageBusGetStatus_346cc9 = Structure
    async def get_status(self) -> dict:
        return await self.get_stats()


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 全局单例
# ---------------------------------------------------------------------------

_message_bus = None
_message_bus_lock = threading.Lock()


# @link:block FnModulesThinkingCommunicationMessageBusGetMessageBus_318793 = Structure
def get_message_bus() -> ModelMessageBus:
    """端口优先取消息总线：接管 ``message_bus`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册的
    provider 必须是 ``_default_message_bus`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("message_bus")
    if factory is None:
        return _default_message_bus()
    return factory()


# @link:block FnModulesThinkingCommunicationMessageBusDefaultMessageBus_f82618 = Structure
def _default_message_bus() -> ModelMessageBus:
    """获取全局消息总线单例"""
    global _message_bus
    if _message_bus is None:
        with _message_bus_lock:
            if _message_bus is None:
                _message_bus = ModelMessageBus()
    return _message_bus
