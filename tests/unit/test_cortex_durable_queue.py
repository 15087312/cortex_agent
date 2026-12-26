"""跨进程重投、失效令牌、关键委托与结果的确认边界。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.thinking.communication.message_bus import (
    Message,
    MessageType,
    ModelMessageBus,
)
from modules.thinking.core.model_runner import ModelRunner
from modules.thinking.core.workflow_checkpoint import get_checkpoint_manager


def command(msg_id="d", recipient="worker"):
    return Message(
        msg_id=msg_id, recipient=recipient, sender="boss",
        content={"action": "probe_started", "probe_id": "probe-1", "task_description": "核对"},
    )


def response(did, address="boss", **kwargs):
    return Message(
        recipient=address, sender="worker",
        content={"action": "thinking_result", "delegation_id": did, "result": f"response {did}"},
        **kwargs,
    )


async def test_durable_vs_ephemeral_and_logical_dedup_after_ack(tmp_path):
    path = tmp_path / "queue.db"
    bus = ModelMessageBus(path)
    for msg in (Message(recipient="worker", content="chat"),
                Message(recipient="worker", msg_type=MessageType.HEARTBEAT),
                Message(recipient="worker", content={"action": "probe_started", "probe_id": "probe_user_input"})):
        await bus.send(msg)
    assert not path.exists()
    assert await bus.send(command()) == await bus.send(command("same-work")) == "d"
    restarted = ModelMessageBus(path)
    assert await restarted.get_queue_size("worker") == 1
    assert (await restarted.peek_all())["worker"][0].delivery_token == ""
    assert (await restarted.peek("worker"))[0].content == command().content
    received = await restarted.receive_one("worker")
    assert received.delivery_attempt == 1
    assert await restarted.ack(received)
    assert not await restarted.ack(received)
    assert await restarted.send(command("again")) == "d"
    assert not await restarted.receive("worker")


async def test_crash_before_ack_and_stale_token_cannot_commit(tmp_path, monkeypatch):
    path = tmp_path / "queue.db"
    bus = ModelMessageBus(path, lease_seconds=10, retry_delay=0, max_attempts=3)
    await bus.send(command())
    old = await bus.receive_one("worker")
    deadline = bus.delivery_status("d")["available_at"]
    monkeypatch.setattr("modules.thinking.communication.durable_queue.time.time", lambda: deadline + 1)
    other = ModelMessageBus(path, lease_seconds=10, retry_delay=0)
    fresh = await other.receive_one("worker")
    assert fresh.delivery_attempt == 2 and fresh.delivery_token != old.delivery_token
    assert not await bus.ack(old)
    with pytest.raises(ValueError):
        await bus.send(response("probe-1", acknowledges=("d", old.delivery_token)))
    assert not await other.peek("boss")
    assert await other.nack(fresh)
    last = await other.receive_one("worker")
    assert await other.nack(last)
    assert other.delivery_status("d")["status"] == "dead"
    assert not await other.receive("worker")


async def test_explicit_deadline_invalidates_even_a_renewed_lease(tmp_path, monkeypatch):
    bus = ModelMessageBus(tmp_path / "db", lease_seconds=30)
    msg = command()
    msg.content["ttl_seconds"] = 5
    await bus.send(msg)
    delivery = await bus.receive_one("worker")
    assert await bus.renew(delivery)
    monkeypatch.setattr("modules.thinking.communication.durable_queue.time.time", lambda: msg.timestamp + 5)
    assert not await bus.renew(delivery)
    assert not await bus.ack(delivery)
    assert not await bus.nack(delivery)
    with pytest.raises(ValueError, match="领取已失效"):
        await bus.send(response("probe-1", acknowledges=(delivery.msg_id, delivery.delivery_token)))
    assert not await bus.receive("worker") and not await bus.receive("boss")
    assert bus.delivery_status(msg.msg_id)["status"] == "dead"


async def test_atomic_dispatch_ack_and_durable_result(tmp_path):
    path = tmp_path / "queue.db"
    bus = ModelMessageBus(path)
    await bus.send(command())
    received = await bus.receive_one("worker")
    receipt = (received.msg_id, received.delivery_token)
    with pytest.raises(TypeError):
        broken = response("probe-1", acknowledges=receipt)
        broken.content["result"] = object()
        await bus.send(broken)
    assert bus.delivery_status("d")["status"] == "inflight"
    await bus.send(response("probe-1", acknowledges=receipt))
    restarted = ModelMessageBus(path)
    assert restarted.delivery_status("d")["status"] == "acked"
    assert not await restarted.receive("worker")
    result = await restarted.receive_one("boss")
    assert result.content["result"] == "response probe-1"
    assert await restarted.ack(result)


def test_cross_connection_single_claim(tmp_path):
    path = tmp_path / "queue.db"
    bus = ModelMessageBus(path)
    asyncio.run(bus.send(Message(msg_type=MessageType.EXPERT_DISPATCH, content="work", recipient="r")))

    def claim(_):
        return asyncio.run(ModelMessageBus(path).receive_one("r"))

    with ThreadPoolExecutor(max_workers=4) as pool:
        deliveries = list(filter(None, pool.map(claim, range(8))))
    assert len(deliveries) == 1
    assert asyncio.run(bus.ack(deliveries[0]))


async def test_recovered_runner_resumes_only_once_and_acks_parallel_results(take_over):
    bus = ModelMessageBus()
    take_over("message_bus", lambda: bus)
    manager = get_checkpoint_manager()
    identity = SimpleNamespace(model_id="s1", tier="supervisor", role="supervisor_code")
    r = ModelRunner(model_instance=SimpleNamespace(identity=identity), blackboard=None, session_id="a")
    r._task_id, r._running = "t", True
    r._task_description = "pending"
    r._write_final_result, r._notify_thinking_complete = AsyncMock(), AsyncMock()
    from modules.thinking.core.workflow_thinker import WorkflowThinker
    thinker = WorkflowThinker(think_fn=AsyncMock(), session_id="a", model_id="s1", tier="supervisor")
    thinker.continuous_think = AsyncMock(return_value=[])
    r._thinker = thinker
    cp = manager.suspend(
        "a", "s1", "control",
        {"root_task_id": "root", "task_id": "t", "pending_delegations": {
            "left": {"status": "pending"}, "right": {"status": "pending"},
        }}, "left",
    )
    ids = [await bus.send(response(d, r._get_bus_addr())) for d in ("left", "right")]
    await asyncio.wait_for(r._think_loop(), timeout=3)
    assert r._origin_task_id == "root"
    thinker.continuous_think.assert_awaited_once()
    assert all(bus.delivery_status(mid)["status"] == "acked" for mid in ids)
    assert manager.get_checkpoint(cp.checkpoint_id) is None


async def test_old_result_cannot_claim_new_tasks_slot_or_lose_an_attempt(tmp_path):
    bus = ModelMessageBus(tmp_path / "db", max_attempts=1)
    old = await bus.send(response("old"))
    await bus.send(response("new"))
    selected, = await bus.receive("boss", limit=1, delegation_ids=("new",))
    assert selected.content["delegation_id"] == "new"
    assert await bus.ack(selected)
    assert bus.delivery_status(old)["attempts"] == 0
    assert (await bus.receive_one("boss")).msg_id == old


async def test_cancelling_unclaimed_recovery_does_not_delete_original_checkpoint(take_over):
    bus = ModelMessageBus()
    take_over("message_bus", lambda: bus)
    manager = get_checkpoint_manager()
    cp = manager.suspend("s", "sup", "control", {
        "task_id": "task", "pending_delegations": {"d": {"status": "pending"}},
    }, "d")
    identity = SimpleNamespace(model_id="sup", tier="supervisor", role="supervisor_code")
    r = ModelRunner(model_instance=SimpleNamespace(identity=identity), blackboard=None, session_id="s")
    r._task_id, r._running = "task", True
    r._thinker = SimpleNamespace(_last_control_decision=None)
    r._notify_thinking_complete = AsyncMock()
    entered = asyncio.Event()

    async def wait(**kw):
        entered.set()
        await asyncio.Event().wait()

    r._wait_for_wakeup_event = wait
    task = asyncio.create_task(r._think_loop())
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert manager.get_checkpoint(cp.checkpoint_id) == cp
    r._notify_thinking_complete.assert_not_called()


async def test_pipeline_commits_before_next_step_and_recovers_wait_without_redispatch(tmp_path):
    from dataclasses import asdict

    from modules.thinking.core.delegation_port import DelegationResult
    from modules.thinking.core.workflow_orchestration import (
        DelegationPipelineRunner,
        PipelineStep,
        PipelineStepResult,
        recover_delegation_pipeline,
    )

    bus = ModelMessageBus(tmp_path / "queue.db")
    manager = get_checkpoint_manager()
    steps = [PipelineStep("writer", "draft"), PipelineStep("editor", "check")]
    pipeline_id = "pipeline_before_crash"
    old = DelegationPipelineRunner(
        session_id="s", caller_model_id="lead", caller_tier="large", task_id="root", steps=steps,
        pipeline_id=pipeline_id, bus=bus, checkpoint_mgr=manager,
    )
    first = PipelineStepResult(0, "writer", True, result="draft ready", probe_id="w")
    saved = manager.suspend(
        "s", "lead", "delegate_pipeline",
        {**old._initial_state(), "executor_pid": 0, "step_results": [asdict(first)],
         "pending_step": {"sent": True, "probe_id": "e", "reservation_id": "reserved", "started_at": 1}},
        pipeline_id, scope=f"pipeline:{pipeline_id}",
    )
    delivery = await bus.send(response("e", old._bus_addr))
    adapter = SimpleNamespace(delegate=AsyncMock(return_value=DelegationResult(success=False)))
    assert recover_delegation_pipeline("s", "lead", pipeline_id, "other", manager, bus=bus) is None
    resumed = recover_delegation_pipeline(
        "s", "lead", pipeline_id, "root", manager, bus=bus, delegation_adapter=adapter,
    )
    assert resumed and not recover_delegation_pipeline("s", "lead", pipeline_id, "root", manager, bus=bus)
    report = await asyncio.wait_for(resumed._task, 2)
    assert "draft ready" in report and "response e" in report
    adapter.delegate.assert_not_awaited()
    assert manager.get_checkpoint(saved.checkpoint_id) is None
    assert bus.delivery_status(delivery)["status"] == "acked"


async def test_pipeline_ack_is_not_deferred_until_entire_pipeline_finishes(tmp_path):
    from modules.thinking.core.delegation_port import DelegationResult
    from modules.thinking.core.workflow_orchestration import (
        DelegationPipelineRunner,
        PipelineStep,
    )

    bus = ModelMessageBus(tmp_path / "queue.db")
    manager = get_checkpoint_manager()
    deliveries = []

    class Adapter:
        async def delegate(self, req):
            if deliveries:
                assert bus.delivery_status(deliveries[0])["status"] == "acked"
                cp = manager.get_checkpoint("s_lead::pipeline:pipeline_ack")
                assert len(cp.state["step_results"]) == 1
                assert "response writer" in cp.state["step_results"][0]["result"]
            deliveries.append(await bus.send(response(req.role, req.return_to_model_id)))
            return DelegationResult(success=True, probe_id=req.role)

    runner = DelegationPipelineRunner(
        session_id="s", caller_model_id="lead", caller_tier="large", task_id="root",
        steps=[PipelineStep("writer", "draft"), PipelineStep("editor", "check")],
        pipeline_id="pipeline_ack", bus=bus, checkpoint_mgr=manager, delegation_adapter=Adapter(),
    )
    report = await asyncio.wait_for(runner.run(), 2)
    assert "response editor" in report and len(deliveries) == 2
    assert all(bus.delivery_status(d)["status"] == "acked" for d in deliveries)


async def test_cancel_then_redeliver_before_and_after_ack_in_same_process(take_over):
    from modules.thinking.core.workflow_thinker import WorkflowThinker

    bus = ModelMessageBus()
    take_over("message_bus", lambda: bus)
    manager = get_checkpoint_manager()
    identity = SimpleNamespace(model_id="sup", tier="supervisor", role="supervisor_code")

    def runner():
        r = ModelRunner(model_instance=SimpleNamespace(identity=identity), blackboard=None, session_id="s")
        r._task_id, r._running, r._task_description = "task", True, "review"
        r._write_final_result, r._notify_thinking_complete = AsyncMock(), AsyncMock()
        r._thinker = WorkflowThinker(think_fn=AsyncMock(), session_id="s", model_id="sup", tier="supervisor")
        r._thinker.continuous_think = AsyncMock(return_value=[])
        return r

    initial = runner()
    initial._thinker._pending_delegations = {"d": {"status": "pending"}}
    waiting = asyncio.Event()

    async def wait(**kwargs):
        waiting.set()
        await asyncio.Event().wait()

    initial._wait_for_wakeup_event = wait
    task = asyncio.create_task(initial._think_loop())
    await asyncio.wait_for(waiting.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    key = "s_sup::runner:task:"
    original = manager.get_checkpoint(key)
    assert original.waiting_delegation_id == "d"
    initial._notify_thinking_complete.assert_not_called()

    worker = runner()
    mid = await bus.send(response("d", worker._get_bus_addr()))
    worker._thinker.continuous_think.side_effect = asyncio.CancelledError
    await asyncio.wait_for(worker._think_loop(), timeout=3)
    assert bus.delivery_status(mid)["status"] == "acked"
    worker._notify_thinking_complete.assert_not_called()
    released = manager.get_checkpoint(key)
    assert released.revision > original.revision and released.state["claim_pid"] == 0
    assert not manager.relinquish_runner(key, original.revision)
    assert not manager.reclaim_runner(key, original.revision)

    resumed = runner()
    await asyncio.wait_for(resumed._think_loop(), timeout=3)
    resumed._thinker.continuous_think.assert_awaited_once()
    assert resumed._thinker._pending_delegations["d"]["response"] == "response d"
    assert manager.get_checkpoint(key) is None
    assert bus.delivery_status(mid)["attempts"] == 1
    resumed._notify_thinking_complete.assert_awaited_once()


async def test_durable_1001_results_no_silent_drop_and_backpressure(tmp_path):
    from modules.thinking.communication.message_bus import BusBackpressureError

    bus = ModelMessageBus(tmp_path / "bulk.db", max_durable_pending=2000)
    sent_ids = [
        await bus.send(Message(msg_type=MessageType.TASK_RESULT, sender="w", recipient="boss", content=f"r-{i}"))
        for i in range(1001)
    ]
    assert len(sent_ids) == 1001
    received = await bus.receive("boss", limit=1001)
    assert len(received) == 1001
    assert received[0].content == "r-0" and received[-1].content == "r-1000"

    capped = ModelMessageBus(tmp_path / "cap.db", max_durable_pending=2)
    m1 = await capped.send(response("d1"))
    await capped.send(response("d2"))
    # 幂等重发不受背压阻断
    assert await capped.send(response("d1")) == m1
    with pytest.raises(BusBackpressureError):
        await capped.send(response("d3"))
    first = await capped.receive_one("boss")
    assert first is not None and await capped.ack(first)
    await capped.send(response("d3"))

    # 轻量队列溢出记录 dropped 统计
    light = ModelMessageBus(tmp_path / "light.db")
    for i in range(1001):
        await light.send(Message(msg_type=MessageType.HEARTBEAT, sender="w", recipient="monitor", content=i))
    assert (await light.get_stats())["dropped"] == 1
