"""证伪式回归测试：验证 ModelMessageBus 消费空即回收队列与 cleanup 清理逻辑。"""
from __future__ import annotations

import asyncio
import time

import pytest

from modules.thinking.communication.message_bus import Message, MessageType, ModelMessageBus


@pytest.mark.asyncio
async def test_unsubscribed_empty_queues_reclaimed_immediately_on_receive():
    """向 100 个临时无订阅者 recipient 各发 1 条消息并消费完毕后，不得残留空队列。"""
    bus = ModelMessageBus()

    for i in range(100):
        await bus.send(
            Message(
                msg_type=MessageType.SYSTEM,
                sender="sender",
                recipient=f"ephemeral_{i}",
                content=f"msg_{i}",
            )
        )

    assert len(bus._queues) == 100

    for i in range(100):
        got = await bus.receive(f"ephemeral_{i}")
        assert len(got) == 1
        assert got[0].content == f"msg_{i}"

    assert len(bus._queues) == 0


@pytest.mark.asyncio
async def test_receive_one_also_reclaims_unsubscribed_empty_queue():
    """receive_one() 消费完最后一条消息且无订阅者时同样回收队列。"""
    bus = ModelMessageBus()
    await bus.send(
        Message(
            msg_type=MessageType.SYSTEM,
            sender="s",
            recipient="tmp_one",
            content="only",
        )
    )
    msg = await bus.receive_one("tmp_one")
    assert msg is not None and msg.content == "only"
    assert "tmp_one" not in bus._queues


@pytest.mark.asyncio
async def test_active_subscriber_persists_after_queue_drained():
    """有活跃订阅者的 recipient 消费完消息后，订阅关系仍在且后续 send() 仍能送达并触发回调。"""
    bus = ModelMessageBus()
    notified = []

    async def _cb(_msg):
        notified.append("hit")

    await bus.subscribe("worker_1", _cb)
    await bus.send(
        Message(
            msg_type=MessageType.TASK_ASSIGN,
            sender="boss",
            recipient="worker_1",
            content="first",
        )
    )
    first = await bus.receive("worker_1")
    assert [m.content for m in first] == ["first"]
    assert len(notified) == 1
    assert "worker_1" in bus._subscriptions
    assert "worker_1" in bus._queues

    await bus.send(
        Message(
            msg_type=MessageType.TASK_ASSIGN,
            sender="boss",
            recipient="worker_1",
            content="second",
        )
    )
    assert len(notified) == 2
    second = await bus.receive_one("worker_1")
    assert second is not None and second.content == "second"


@pytest.mark.asyncio
async def test_receive_nonexistent_recipient_does_not_create_empty_key():
    """对不存在的 recipient 调用 receive() / receive_one()，不得在 _queues 中新建空键。"""
    bus = ModelMessageBus()
    assert await bus.receive("ghost_a") == []
    assert await bus.receive_one("ghost_b") is None
    assert "ghost_a" not in bus._queues
    assert "ghost_b" not in bus._queues
    assert len(bus._queues) == 0


@pytest.mark.asyncio
async def test_cleanup_removes_expired_messages_and_done_pending_futures():
    """构造过期消息与已 done 的 Future，调用 cleanup() 正确回收并返回准确计数。"""
    bus = ModelMessageBus()
    old_ts = time.time() - 600.0
    await bus.send(
        Message(
            msg_type=MessageType.SYSTEM,
            sender="s",
            recipient="expired_r1",
            content="stale_1",
            timestamp=old_ts,
            ttl=1.0,
        )
    )
    await bus.send(
        Message(
            msg_type=MessageType.SYSTEM,
            sender="s",
            recipient="expired_r2",
            content="stale_2",
            timestamp=old_ts,
            ttl=1.0,
        )
    )

    loop = asyncio.get_running_loop()
    done_fut = loop.create_future()
    done_fut.set_result("ok")
    pending_fut = loop.create_future()
    bus._pending_responses["corr_done"] = done_fut
    bus._pending_responses["corr_pending"] = pending_fut

    removed = await bus.cleanup()
    assert removed == 3
    assert "expired_r1" not in bus._queues
    assert "expired_r2" not in bus._queues
    assert "corr_done" not in bus._pending_responses
    assert "corr_pending" in bus._pending_responses
