"""证伪式回归测试：验证 remove_runner_manager 关停顺序、审批异常防泄漏与取消终态语义。"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import modules.thinking.core.model_runner as mr_mod
from modules.thinking.core.model_runner import (
    ModelRunner,
    reject_session_user_responses,
    remove_runner_manager,
)


@pytest.mark.asyncio
async def test_remove_runner_manager_keeps_registry_visible_during_shutdown(monkeypatch):
    """关停窗口期内 _runner_managers 仍可见，reject_session_user_responses 可取消 pending Future；关停完成后彻底清理。"""
    sid = "sess_shutdown_race"
    shutdown_started = asyncio.Event()
    allow_finish = asyncio.Event()

    loop = asyncio.get_running_loop()
    pending_fut = loop.create_future()

    fake_runner = SimpleNamespace(_pending_user_responses={"req_1": pending_fut})

    class _SlowManager:
        def __init__(self):
            self._runners = {"large_001": fake_runner}
            self._draining = False

        async def shutdown(self):
            shutdown_started.set()
            await allow_finish.wait()
            self._runners.clear()

    mgr = _SlowManager()
    mr_mod._runner_managers[sid] = mgr
    mr_mod._session_memory_context[sid] = "mem_ctx"
    mr_mod._session_extra_context[sid] = "extra_ctx"

    remove_task = asyncio.create_task(remove_runner_manager(sid))
    await asyncio.wait_for(shutdown_started.wait(), timeout=2.0)

    # 关停进行中：标记 _draining=True，且 reject_session_user_responses 能命中并取消 pending Future
    assert mgr._draining is True
    assert sid in mr_mod._runner_managers
    cancelled_cnt = reject_session_user_responses(sid)
    assert cancelled_cnt == 1
    assert pending_fut.done()
    assert pending_fut.result()["cancelled"] is True

    allow_finish.set()
    await asyncio.wait_for(remove_task, timeout=2.0)

    assert sid not in mr_mod._runner_managers
    assert sid not in mr_mod._session_memory_context
    assert sid not in mr_mod._session_extra_context

    # 幂等再次调用不报错且清理残留缓存
    mr_mod._session_memory_context[sid] = "stale"
    mr_mod._session_extra_context[sid] = "stale_extra"
    await remove_runner_manager(sid)
    assert sid not in mr_mod._session_memory_context
    assert sid not in mr_mod._session_extra_context


@pytest.mark.asyncio
async def test_mode_change_emit_failure_cleans_pending_without_spurious_resume(monkeypatch):
    """_emit_security_event 抛错时，_pending_reviews/_pending_review_sessions 必须清理且不误调 Suspension.resume()。"""
    import infra.security_gate as sg_mod
    from utils.suspension import Suspension

    class _FakeGate:
        _pending_reviews = {}
        _pending_review_sessions = {}
        REVIEW_TIMEOUT = 5.0

    monkeypatch.setattr(sg_mod, "get_tool_security_gate_cls", lambda: _FakeGate)
    monkeypatch.setattr(
        sg_mod,
        "emit_security_event",
        MagicMock(side_effect=RuntimeError("emit fail")),
    )

    suspend_mock = MagicMock()
    resume_mock = MagicMock()
    monkeypatch.setattr(Suspension, "suspend", suspend_mock)
    monkeypatch.setattr(Suspension, "resume", resume_mock)

    runner = ModelRunner.__new__(ModelRunner)
    runner.model_id = "large_001"
    runner.session_id = "sess_emit_fail"

    with pytest.raises(RuntimeError, match="emit fail"):
        await runner._handle_mode_change_request("需要写文件", "edit")

    assert _FakeGate._pending_reviews == {}
    assert _FakeGate._pending_review_sessions == {}
    suspend_mock.assert_not_called()
    resume_mock.assert_not_called()


@pytest.mark.asyncio
async def test_run_task_cancelled_sets_cancelled_status_and_cleans_manager(monkeypatch):
    """_run_task() 收到 CancelledError 时，终态为 cancelled 且 manager 注册与计数被清理。"""
    runner = ModelRunner.__new__(ModelRunner)
    runner.model_id = "expert_001"
    runner.tier = "expert"
    runner.session_id = "sess_cancel_state"
    runner._running = True
    runner._status = "thinking"
    runner._status_detail = ""
    runner._thinker = MagicMock()
    runner._narrowed_tools = None
    runner._task_id = "t_cancel"

    mgr = MagicMock()
    mgr._lock = threading.RLock()
    mgr._runners = {"expert_001": runner}
    mgr._count_by_tier = {"expert": 1}
    runner.manager = mgr

    async def _cancelled_loop():
        raise asyncio.CancelledError()

    monkeypatch.setattr(runner, "_think_loop", _cancelled_loop)

    await runner._run_task()
    assert runner._status == "cancelled"
    assert runner._running is False
    assert "expert_001" not in mgr._runners
    assert mgr._count_by_tier["expert"] == 0
