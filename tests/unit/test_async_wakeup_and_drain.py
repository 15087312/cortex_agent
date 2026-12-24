"""Stage 5 (R11 _wakeup_event 纯 asyncio.Event 迁移、跨线程安全唤醒与 limit=10 防饥饿) 证伪式回归测试。"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from modules.thinking.communication.interface import Message, MessageType
from modules.thinking.communication.message_bus import ModelMessageBus
from modules.thinking.core.model_runner import ModelRunner


def _make_sup(model_id: str, session_id: str) -> ModelRunner:
    identity = SimpleNamespace(model_id=model_id, tier="supervisor", role="supervisor_code")
    r = ModelRunner(model_instance=SimpleNamespace(identity=identity), blackboard=None, session_id=session_id)
    r.identity = identity
    r._running = True
    return r


@pytest.mark.asyncio
async def test_32_concurrent_waiters_use_zero_executor_threads_and_cross_thread_wakeup_works():
    """证伪命题：32 个并发等待 runner 不得占用默认线程池，且从外部工作线程触发 _on_wakeup_message 须 <0.2s 唤醒。"""
    loop = asyncio.get_running_loop()
    executor_hits = []
    orig_exec = loop.run_in_executor

    def _spy_exec(executor, func, *args):
        executor_hits.append(func)
        return orig_exec(executor, func, *args)

    bus = ModelMessageBus()
    runners = []
    tasks = []
    with patch.object(loop, "run_in_executor", side_effect=_spy_exec), \
         patch("modules.thinking.communication.interface.get_message_bus_port", return_value=bus):
        for i in range(32):
            r = _make_sup(f"sup_c_{i}", f"sess_c_{i}")
            r._wakeup_event = asyncio.Event()
            runners.append(r)
            tasks.append(asyncio.create_task(r._wait_for_wakeup_event(timeout=5.0, progress_interval=60.0)))

        await asyncio.sleep(0.03)
        assert executor_hits == [], f"纯 asyncio.Event 等待不应调用 run_in_executor: {executor_hits}"

        # 给第 0 个 runner 写入真实消息并从独立 OS 线程调用 _on_wakeup_message()
        target = runners[0]
        await bus.send(Message(
            msg_type=MessageType.EXPERT_RESULT,
            sender="exp_0",
            recipient=target._get_bus_addr(),
            content={
                "action": "thinking_result",
                "delegation_id": "d_ct_0",
                "source_model_id": "exp_0",
                "source_tier": "expert",
                "result": "跨线程唤醒成功",
            },
        ))
        t0 = loop.time()
        th = threading.Thread(target=target._on_wakeup_message)
        th.start()
        th.join(timeout=1.0)

        res0 = await asyncio.wait_for(tasks[0], timeout=0.5)
        assert (loop.time() - t0) < 0.2
        assert res0 is not None and "跨线程唤醒成功" in res0

        # 其余 31 个立即取消退出
        t_cancel = loop.time()
        for t in tasks[1:]:
            t.cancel()
        await asyncio.gather(*tasks[1:], return_exceptions=True)
        assert (loop.time() - t_cancel) < 0.2


def test_signal_wakeup_tolerates_closed_loop_and_new_instance_without_wakeup_loop():
    """证伪命题：事件循环已关闭时跨线程 _signal_wakeup 不得抛 RuntimeError；__new__ 缺 _wakeup_loop 桩不崩溃。"""
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()

    r = ModelRunner.__new__(ModelRunner)
    r._wakeup_event = asyncio.Event()
    r._wakeup_loop = closed_loop
    r._signal_wakeup()  # 闭环下静默容错不抛 RuntimeError

    r2 = ModelRunner.__new__(ModelRunner)
    r2._wakeup_event = asyncio.Event()
    # 刻意不设 _wakeup_loop（模拟老旧 __new__ 同步单测桩）
    r2._on_wakeup_message()
    assert r2._wakeup_event.is_set()


@pytest.mark.asyncio
async def test_wakeup_drains_past_limit_10_noise_messages_without_starving_thinking_result():
    """证伪命题：队列前 15 条为无法解析的噪声消息、第 16 条是 thinking_result 时，须单次唤醒连续抽完不得滞留超时。"""
    bus = ModelMessageBus()
    r = _make_sup("sup_drain", "sess_drain")
    r._wakeup_event = asyncio.Event()
    addr = r._get_bus_addr()
    await bus.subscribe(addr, r._on_wakeup_message)
    try:
        for i in range(15):
            await bus.send(Message(
                msg_type=MessageType.BROADCAST,
                sender="noise",
                recipient=addr,
                content={"action": "irrelevant_broadcast", "seq": i},
            ))
        await bus.send(Message(
            msg_type=MessageType.EXPERT_RESULT,
            sender="exp_16",
            recipient=addr,
            content={
                "action": "thinking_result",
                "delegation_id": "d_16",
                "source_model_id": "exp_16",
                "source_tier": "expert",
                "result": "第16条结果准时到达",
            },
        ))
        with patch("modules.thinking.communication.interface.get_message_bus_port", return_value=bus):
            out = await asyncio.wait_for(
                r._wait_for_wakeup_event(timeout=2.0, progress_interval=60.0),
                timeout=0.5,
            )
    finally:
        await bus.unsubscribe(addr, r._on_wakeup_message)

    assert out is not None
    assert "第16条结果准时到达" in out
