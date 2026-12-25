# @link:block CovModulesSharedEventsModule = Structure
"""共享事件类型与事件总线 — 跨业务模块的事件契约与通信通道。

设计原则:
  - 统一事件契约（PerceptionEventType / PerceptionEvent）定义在共享层，
    避免消费者依赖已移除的旧 perception 目录。
  - 发布-订阅模式（PerceptionEventBus）：同步分发保证顺序，异步 handler
    在独立后台事件循环执行，线程安全且支持动态订阅/取消。
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
import weakref
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

from utils.logger import setup_logger

logger = setup_logger("perception_event_bus")


class PerceptionEventType:
    """事件类型常量（跨模块共享契约）"""
    # 感知层产出
    SCREEN_DIFF = "screen.diff"             # 帧差检测结果
    SCREEN_OCR = "screen.ocr"               # OCR 文本变化
    SCREEN_UI = "screen.ui"                 # UI 元素变化
    SCREEN_WINDOW = "screen.window"         # 窗口状态变化
    SCREEN_VISION = "screen.vision"         # 主动视觉画面理解
    FILE_CHANGE = "file.change"             # 文件变化
    SPEECH_DETECTED = "speech.detected"     # 语音识别结果
    MCP_RESOURCE_UPDATE = "mcp.resource.update"  # MCP 资源更新

    # 检测层产出
    DIFFERENCE_DETECTED = "difference.detected"  # 检测到差异

    # 通配
    ALL = "*"                                # 订阅所有事件


@dataclass
class PerceptionEvent:
    """统一感知事件

    所有事件生产者产出的事件都使用此格式。
    payload 内容由 event_type 决定。
    """
    event_type: str                          # PerceptionEventType.*
    timestamp: float = field(default_factory=time.time)
    platform: str = "unknown"                # "windows" / "macos" / "linux"
    source: str = ""                         # "ocr" / "ui" / "window" / "file" / "realtime_voice"
    importance: float = 0.5                  # 0.0-1.0
    payload: Dict[str, Any] = field(default_factory=dict)
    roi_name: Optional[str] = None           # 关联的 ROI 区域名
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def to_dict(self) -> Dict[str, Any]:
        # @link:block PerceptionEvent_Emit = Emit
        """转换为字典（用于序列化/日志）"""
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "timestamp": self.timestamp,
            "platform": self.platform,
            "source": self.source,
            "importance": self.importance,
            "payload": self.payload,
            "roi_name": self.roi_name,
        }

    def short_repr(self) -> str:
        """简短表示，用于日志"""
        payload_preview = str(self.payload)[:80] if self.payload else "{}"
        return (
            f"[{self.event_type}] src={self.source} "
            f"imp={self.importance:.1f} {payload_preview}"
        )


SyncHandler = Callable[[PerceptionEvent], None]
AsyncHandler = Callable[[PerceptionEvent], Awaitable[None]]


def _check_async_result(future, event_type: str, sub_id: str) -> None:
    """异步 handler 执行结果回调，记录异常"""
    try:
        exc = future.exception()
        if exc:
            logger.error(f"[Bus] 异步handler异常: {event_type} sub={sub_id} err={exc}")
    except asyncio.CancelledError:
        logger.error(f"[Bus] 异步handler被取消: {event_type} sub={sub_id}")
    except Exception as e:
        logger.error(f"[Bus] 检查异步结果失败: {event_type} sub={sub_id} err={e}")


class _Subscription:
    __slots__ = ("sub_id", "event_type", "sync_handler", "async_handler")

    def __init__(
        self,
        sub_id: str,
        event_type: str,
        sync_handler: Optional[SyncHandler] = None,
        async_handler: Optional[AsyncHandler] = None,
    ):
        self.sub_id = sub_id
        self.event_type = event_type
        self.sync_handler = sync_handler
        self.async_handler = async_handler


class PerceptionEventBus:
    """感知事件总线

    用法:
        bus = get_event_bus()
        bus.subscribe(PerceptionEventType.SPEECH_DETECTED, my_handler)
        bus.publish(event)

    活跃实例追踪（weakref）：测试/退出时统一 shutdown，避免 async 线程遗留。
    """

    _all_instances: "weakref.WeakSet[PerceptionEventBus]" = weakref.WeakSet()
    _MAX_SUBSCRIPTIONS: int = 256

    def __init__(self):
        PerceptionEventBus._all_instances.add(self)
        self._subscriptions: Dict[str, List[_Subscription]] = {}
        self._sub_lock = threading.Lock()
        self._async_lock = threading.Lock()
        self._event_count = 0
        self._async_loop: Optional[asyncio.AbstractEventLoop] = None
        self._async_thread: Optional[threading.Thread] = None
        self._shutdown = False
        logger.info("PerceptionEventBus 初始化完成")

    def _ensure_async_loop(self):
        """确保有后台事件循环（线程安全）"""
        if self._shutdown:
            return
        if self._async_loop is not None and self._async_loop.is_running():
            return
        with self._async_lock:
            if self._shutdown:
                return
            if self._async_loop is not None and self._async_loop.is_running():
                return
            self._async_loop = asyncio.new_event_loop()
            ready = threading.Event()
            self._async_loop.call_soon(ready.set)
            self._async_thread = threading.Thread(
                target=self._run_async_loop, daemon=True, name="event-bus-async"
            )
            self._async_thread.start()
            ready.wait(timeout=2.0)
            logger.info(
                f"[Bus] 异步循环已启动: thread={self._async_thread.name}, "
                f"alive={self._async_thread.is_alive()}"
            )

    def _run_async_loop(self):
        asyncio.set_event_loop(self._async_loop)
        self._async_loop.run_forever()

    def subscribe(
        self,
        event_type: str,
        handler: Optional[SyncHandler] = None,
        *,
        async_handler: Optional[AsyncHandler] = None,
    ) -> str:
        # @link:block EventBus_Guard = Guard
        """订阅事件类型，返回 subscription_id"""
        if handler is None and async_handler is None:
            raise ValueError("必须提供 handler 或 async_handler")

        sub_id = uuid.uuid4().hex[:8]
        sub = _Subscription(sub_id, event_type, handler, async_handler)

        with self._sub_lock:
            total = sum(len(v) for v in self._subscriptions.values())
            if total >= self._MAX_SUBSCRIPTIONS:
                raise RuntimeError(
                    f"PerceptionEventBus 订阅数已达上限 ({self._MAX_SUBSCRIPTIONS})"
                )
            if event_type not in self._subscriptions:
                self._subscriptions[event_type] = []
            self._subscriptions[event_type].append(sub)

        logger.debug(f"订阅: {event_type} -> {sub_id}")
        return sub_id

    def unsubscribe(self, subscription_id: str) -> bool:
        """取消订阅"""
        with self._sub_lock:
            for event_type, subs in self._subscriptions.items():
                original_len = len(subs)
                self._subscriptions[event_type] = [
                    s for s in subs if s.sub_id != subscription_id
                ]
                if len(self._subscriptions[event_type]) < original_len:
                    logger.debug(f"取消订阅: {subscription_id}")
                    return True
        return False

    def publish(self, event: PerceptionEvent) -> None:
        # @link:block EventBus_Emit = Emit
        """发布事件到总线

        同步 handler 在调用线程直接执行，异步 handler 投递到后台事件循环。
        支持通配符订阅（PerceptionEventType.ALL = "*"）。
        """
        with self._sub_lock:
            self._event_count += 1
            exact_subs = list(self._subscriptions.get(event.event_type, []))
            wildcard_subs = list(self._subscriptions.get(PerceptionEventType.ALL, []))

        all_subs = exact_subs + wildcard_subs
        logger.debug(
            f"[Bus] publish {event.event_type}: "
            f"{len(exact_subs)} exact + {len(wildcard_subs)} wildcard subscribers"
        )
        if not all_subs:
            return

        for sub in all_subs:
            try:
                if sub.sync_handler:
                    sub.sync_handler(event)
                if sub.async_handler:
                    self._ensure_async_loop()
                    loop = self._async_loop
                    if loop is None or not loop.is_running():
                        logger.error(
                            f"[Bus] 异步循环不可用: loop={loop}, "
                            f"running={loop.is_running() if loop else 'N/A'}, "
                            f"thread_alive={self._async_thread.is_alive() if self._async_thread else 'N/A'}"
                        )
                        continue

                    async def _invoke_async_handler(
                        handler=sub.async_handler, ev=event
                    ) -> None:
                        await handler(ev)

                    fut: Future[None] = asyncio.run_coroutine_threadsafe(
                        _invoke_async_handler(), loop
                    )

                    def _on_async_done(
                        done: Future[None],
                        et: str = event.event_type,
                        sid: str = sub.sub_id,
                    ) -> None:
                        _check_async_result(done, et, sid)

                    fut.add_done_callback(_on_async_done)
            except Exception as e:
                logger.error(
                    f"事件处理异常: {event.event_type} sub={sub.sub_id} err={e}"
                )

    def get_stats(self) -> Dict[str, Any]:
        """获取总线统计"""
        with self._sub_lock:
            sub_counts = {
                et: len(subs) for et, subs in self._subscriptions.items()
            }
            count = self._event_count
        return {
            "total_events": count,
            "subscriptions": sub_counts,
            "total_subscribers": sum(sub_counts.values()),
        }

    def shutdown(self) -> None:
        """优雅关闭（停止异步循环，线程安全）"""
        with self._async_lock:
            self._shutdown = True
            loop = self._async_loop
            thread = self._async_thread
            self._async_loop = None
            self._async_thread = None

        if loop and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if thread and thread.is_alive():
            thread.join(timeout=5)
        if loop and not loop.is_closed():
            try:
                loop.close()
            except RuntimeError as _exc:
                logger.debug("[shutdown] 关闭事件循环跳过: %s", _exc)
        PerceptionEventBus._all_instances.discard(self)

    def clear(self) -> None:
        """清空所有订阅（测试用）"""
        self.shutdown()
        with self._sub_lock:
            self._subscriptions.clear()
            self._event_count = 0


# 全局单例
_event_bus: Optional[PerceptionEventBus] = None
_init_lock = threading.Lock()


def get_event_bus() -> PerceptionEventBus:
    """端口优先取事件总线：接管 ``event_bus`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册的
    provider 必须是 ``_default_event_bus`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("event_bus")
    if factory is None:
        return _default_event_bus()
    return factory()


def _default_event_bus() -> PerceptionEventBus:
    """获取事件总线单例（线程安全）"""
    global _event_bus
    if _event_bus is None:
        with _init_lock:
            if _event_bus is None:
                _event_bus = PerceptionEventBus()
    return _event_bus
