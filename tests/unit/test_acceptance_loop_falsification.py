"""证伪式 Mock 测试：主动探测「总指挥→主管→专家→检查验收」流程的死循环、挂起与泄漏。

仅 Mock 外部 LLM 推理输出（think_fn / _generate），保留真实的
ModelRunner._think_loop、WorkflowThinker、_wait_for_wakeup_event、
threading.Event + run_in_executor 与 MessageBus 订阅/取消链。

试图证伪的命题：
1. 反复验收打回并重新委托时，外层 while self._running 循环不会无限运行。
2. 等待委托期间被 stop() 或 task.cancel() 取消时，工作线程不会卡死在 Event.wait(timeout) 里泄漏。
3. 思考或等待期间被 CancelledError 取消时，MessageBus 订阅会被完整取消，不泄漏引用。
4. _pending_delegations 里只剩已回复/已失败记录时，不会误判为有 pending 而干等超时。
5. 同一唤醒内主管持续重复思考或连续 continue=true，会被 max_rounds=6 或重复熔断拦住。
"""
from __future__ import annotations

import asyncio
import threading
import time
from unittest.mock import MagicMock

import pytest


def _make_runner(tier: str = "supervisor", model_id: str = "supervisor_code_001", session_id: str = "sess_falsify"):
    from modules.thinking.core.model_runner import ModelRunner

    inst = MagicMock()
    inst.identity.model_id = model_id
    inst.identity.tier = tier
    inst.identity.role = "code_supervisor" if tier == "supervisor" else "orchestrator"
    inst.identity.context_length = 0
    runner = ModelRunner(model_instance=inst, blackboard=MagicMock(), session_id=session_id)
    runner._task_description = "完成并严格验收目标"
    runner._running = True
    return runner


class _TrackingBus:
    """记录真实 subscribe / unsubscribe 配对，并保留异步队列语义。"""

    def __init__(self):
        self.subscribers: dict[str, list] = {}
        self.messages: dict[str, list] = {}

    async def subscribe(self, addr: str, cb):
        self.subscribers.setdefault(addr, []).append(cb)

    async def unsubscribe(self, addr: str, cb):
        lst = self.subscribers.get(addr, [])
        if cb in lst:
            lst.remove(cb)
        if not lst:
            self.subscribers.pop(addr, None)

    def push_and_notify(self, addr: str, msg: dict):
        self.messages.setdefault(addr, []).append(msg)
        for cb in list(self.subscribers.get(addr, [])):
            cb(msg)

    def pop_all(self, addr: str) -> list:
        return self.messages.pop(addr, [])


@pytest.mark.asyncio
async def test_falsify_repeated_rejection_redelegation_must_terminate(monkeypatch):
    """反例 1：主管每次唤醒都判「验收不通过」并重新 delegate_task，专家每次正常返回结果。"""
    from modules.thinking.core.model_runner import ModelRunner

    bus = _TrackingBus()
    monkeypatch.setattr("modules.thinking.communication.interface.get_message_bus_port", lambda: bus)

    async def _noop(self):
        return None

    async def _check_msgs(self):
        return bus.pop_all(self._get_bus_addr())

    monkeypatch.setattr(ModelRunner, "_write_final_result", _noop)
    monkeypatch.setattr(ModelRunner, "_notify_thinking_complete", _noop)
    monkeypatch.setattr(ModelRunner, "_notify_timeout_to_parent", _noop)
    monkeypatch.setattr(ModelRunner, "_check_messages", _check_msgs)

    runner = _make_runner(tier="supervisor", session_id="sess_infinite_rework")
    wake_cycles = 0
    max_probe_cycles = 20

    async def _fake_generate(prompt: str, **_kw):
        nonlocal wake_cycles
        wake_cycles += 1
        if wake_cycles > max_probe_cycles:
            runner._running = False
            raise AssertionError(f"发现无上限外层循环：主管已连续返工重委托 {wake_cycles} 次仍未熔断")
        did = f"deleg_rework_{wake_cycles}"
        if runner._thinker is not None:
            runner._thinker._pending_delegations[did] = {
                "role": "code_writer",
                "task": "返工实现",
                "status": "pending",
            }
            runner._thinker._delegation_results.append({"delegation_id": did})

        # 模拟专家立即完成并经 MessageBus 唤醒主管
        def _reply_soon():
            time.sleep(0.01)
            bus.push_and_notify(
                runner._get_bus_addr(),
                {
                    "content": {
                        "action": "thinking_result",
                        "delegation_id": did,
                        "source_model_id": "expert_implementer_001",
                        "source_tier": "expert",
                        "source_role": "code_writer",
                        "result": f"第 {wake_cycles} 次返工仍缺关键证据",
                    }
                },
            )

        threading.Thread(target=_reply_soon, daemon=True).start()
        return f"验收未通过，第 {wake_cycles} 次重新委托返工"

    runner._generate = _fake_generate
    await asyncio.wait_for(runner._think_loop(), timeout=5.0)
    assert wake_cycles == runner.MAX_WAKEUP_CYCLES_SUPERVISOR + 1
    assert len(bus.subscribers.get(runner._get_bus_addr(), [])) == 0


@pytest.mark.asyncio
async def test_falsify_cancel_while_waiting_does_not_leak_executor_thread(monkeypatch):
    """反例 2：主管等待委托期间使用纯 asyncio.Event（零线程池占用），stop()/cancel() 后须在 0.2s 内即时退出。"""
    from modules.thinking.core.model_runner import ModelRunner

    bus = _TrackingBus()
    monkeypatch.setattr("modules.thinking.communication.interface.get_message_bus_port", lambda: bus)

    async def _noop(self):
        return None

    monkeypatch.setattr(ModelRunner, "_write_final_result", _noop)
    monkeypatch.setattr(ModelRunner, "_save_partial_result", _noop)
    monkeypatch.setattr(ModelRunner, "_notify_thinking_complete", _noop)

    runner = _make_runner(tier="supervisor", session_id="sess_thread_leak")
    entered_wait = asyncio.Event()
    orig_wait_for = asyncio.wait_for

    async def _spy_wait_for(aw, timeout=None):
        if isinstance(runner._wakeup_event, asyncio.Event) and timeout is not None and timeout >= 1.0:
            entered_wait.set()
        return await orig_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(asyncio, "wait_for", _spy_wait_for)

    loop = asyncio.get_running_loop()
    executor_calls = []
    orig_run_in_executor = loop.run_in_executor

    def _spy_executor(executor, func, *args):
        executor_calls.append(func)
        return orig_run_in_executor(executor, func, *args)

    monkeypatch.setattr(loop, "run_in_executor", _spy_executor)

    async def _fake_generate(prompt: str, **_kw):
        did = "deleg_never_replies"
        if runner._thinker is not None:
            runner._thinker._pending_delegations[did] = {"role": "tester", "task": "长期验收", "status": "pending"}
            runner._thinker._delegation_results.append({"delegation_id": did})
        return "委托测试专家"

    runner._generate = _fake_generate
    task = asyncio.create_task(runner._think_loop())
    runner._task = task
    try:
        await asyncio.wait_for(entered_wait.wait(), timeout=2.0)
        assert isinstance(runner._wakeup_event, asyncio.Event)
        assert not any(getattr(f, "__name__", "") == "wait" for f in executor_calls), "不得再占用默认线程池执行 Event.wait"
        t0 = loop.time()
        await runner.stop()
        assert (loop.time() - t0) < 0.2, "stop()/cancel() 后未能即时退出"
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_falsify_cancel_unsubscribes_message_bus(monkeypatch):
    """反例 3：主管在思考或等待期间收到 CancelledError，必须取消 MessageBus 订阅。"""
    from modules.thinking.core.model_runner import ModelRunner

    bus = _TrackingBus()
    monkeypatch.setattr("modules.thinking.communication.interface.get_message_bus_port", lambda: bus)

    async def _noop(self):
        return None

    monkeypatch.setattr(ModelRunner, "_write_final_result", _noop)
    monkeypatch.setattr(ModelRunner, "_save_partial_result", _noop)
    monkeypatch.setattr(ModelRunner, "_notify_thinking_complete", _noop)

    runner = _make_runner(tier="supervisor", session_id="sess_bus_leak")
    started = asyncio.Event()

    async def _blocking_generate(prompt: str, **_kw):
        started.set()
        await asyncio.sleep(10.0)
        return "never"

    runner._generate = _blocking_generate
    task = asyncio.create_task(runner._think_loop())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    assert len(bus.subscribers.get(runner._get_bus_addr(), [])) == 1

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert len(bus.subscribers.get(runner._get_bus_addr(), [])) == 0, "CancelledError 后 MessageBus 订阅未释放（内存/回调泄漏）"


@pytest.mark.asyncio
async def test_falsify_non_pending_delegation_dict_does_not_hang(monkeypatch):
    """反例 4：_pending_delegations 里只剩 replied/failed 记录时，不得误判仍有 pending 而挂起 300s。"""
    from modules.thinking.core.control_tools import ThinkingControlDecision
    from modules.thinking.core.model_runner import ModelRunner

    bus = _TrackingBus()
    monkeypatch.setattr("modules.thinking.communication.interface.get_message_bus_port", lambda: bus)

    async def _noop(self):
        return None

    monkeypatch.setattr(ModelRunner, "_write_final_result", _noop)
    monkeypatch.setattr(ModelRunner, "_notify_thinking_complete", _noop)

    runner = _make_runner(tier="supervisor", session_id="sess_zombie_pending")
    entered_wait = {"hit": False}

    async def _spy_wait(self, timeout=300.0, progress_interval=300.0):
        entered_wait["hit"] = True
        return None

    monkeypatch.setattr(ModelRunner, "_wait_for_wakeup_event", _spy_wait)

    async def _fake_generate(prompt: str, **_kw):
        if runner._thinker is not None:
            runner._thinker._pending_delegations["deleg_done"] = {
                "role": "code_reviewer",
                "task": "已完成的审查",
                "status": "replied",
                "response": "通过",
            }
            runner._thinker._last_control_data = {"continue": False, "result_summary": "全部验收通过"}
        return "全部验收通过"

    runner._generate = _fake_generate
    await asyncio.wait_for(runner._think_loop(), timeout=2.0)
    assert entered_wait["hit"] is False, "已完成委托残留在 _pending_delegations 时仍误进入 300s 等待"


@pytest.mark.asyncio
async def test_falsify_single_wakeup_synthetic_continue_and_timeout_terminate(monkeypatch):
    """反例 5：单次唤醒内连续 continue_thinking(true) 必须被 max_rounds=6 截停，无回复委托超时必须收敛退出。"""
    from modules.thinking.core.model_runner import ModelRunner

    bus = _TrackingBus()
    monkeypatch.setattr("modules.thinking.communication.interface.get_message_bus_port", lambda: bus)

    async def _noop(self):
        return None

    timeout_notified = {"hit": False}

    async def _on_timeout(self):
        timeout_notified["hit"] = True

    monkeypatch.setattr(ModelRunner, "_write_final_result", _noop)
    monkeypatch.setattr(ModelRunner, "_notify_thinking_complete", _noop)
    monkeypatch.setattr(ModelRunner, "_notify_timeout_to_parent", _on_timeout)

    # 5a) 连续返回合成控制回执 "【思考控制】继续思考"（跳过重复检测），必须被 max_rounds=6 拦停
    runner_a = _make_runner(tier="supervisor", session_id="sess_max_rounds_cap")
    gen_calls = 0

    async def _always_continue(prompt: str, **_kw):
        nonlocal gen_calls
        gen_calls += 1
        if runner_a._thinker is not None:
            runner_a._thinker._last_control_data = {"continue": True, "reason": "再看一眼"}
        return "【思考控制】继续思考"

    runner_a._generate = _always_continue
    await asyncio.wait_for(runner_a._think_loop(), timeout=3.0)
    # 6 轮思考被 max_rounds=6 精确截停 + 1 次无 result_summary 的最终兜底合成 = 7 次调用
    assert gen_calls == 7

    # 5b) 委托永不回复时，必须按 wait_seconds=1 准时超时（验证 Bug #5 未丢 wait_seconds）并唤醒主管收口
    runner_b = _make_runner(tier="supervisor", session_id="sess_deleg_timeout")
    b_calls = 0
    b_prompts: list[str] = []
    t0 = time.monotonic()

    async def _delegate_no_reply(prompt: str, **_kw):
        nonlocal b_calls
        b_calls += 1
        b_prompts.append(prompt)
        if b_calls == 1 and runner_b._thinker is not None:
            runner_b._thinker._pending_delegations["deleg_lost"] = {
                "role": "tester",
                "task": "永不返回的测试",
                "status": "pending",
            }
            runner_b._thinker._delegation_results.append({"delegation_id": "deleg_lost"})
            runner_b._thinker._last_control_data = {"continue": False, "wait_seconds": 1}
            return "等待测试结果"
        if runner_b._thinker is not None:
            runner_b._thinker._last_control_data = {"continue": False, "result_summary": "测试委托超时，如实上报"}
        return "测试委托超时，如实上报"

    runner_b._generate = _delegate_no_reply
    await asyncio.wait_for(runner_b._think_loop(), timeout=4.0)
    elapsed_b = time.monotonic() - t0
    assert b_calls == 2
    assert elapsed_b < 3.0, f"wait_seconds=1 未生效，实际耗时 {elapsed_b:.2f}s"
    assert ("超时" in b_prompts[1]) or ("failed" in b_prompts[1]) or ("deleg_lost" in b_prompts[1])
    assert len(bus.subscribers.get(runner_b._get_bus_addr(), [])) == 0
