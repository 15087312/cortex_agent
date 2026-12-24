"""Stage 1 (R8 接线 + R9 检查点作用域隔离/取消清理/LRU/TTL) 证伪式回归测试。"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from modules.thinking.communication.message_bus import ModelMessageBus
from modules.thinking.core import model_runner as mr_mod
from modules.thinking.core.model_runner import ModelRunner, remove_runner_manager
from modules.thinking.core.runner_manager import ModelRunnerManager
from modules.thinking.core.workflow_checkpoint import (
    CheckpointStatus,
    WorkflowCheckpointManager,
    prune_default_checkpoints_throttled,
)
from modules.thinking.core.workflow_orchestration import (
    DelegationPipelineRunner,
    PipelineStep,
)
from modules.thinking.core.delegation_port import DelegationResult
from modules.thinking.communication.interface import Message, MessageType


def test_checkpoint_lru_eviction_preserves_sql_recovery_and_list_suspended(tmp_path):
    """证伪命题：_memory_cache 达上限淘汰后，get_checkpoint / resume / list_suspended 仍须从 SQLite 准确读回，且旧 JSON 不得倒灌覆盖。"""
    mgr = WorkflowCheckpointManager(base_dir=tmp_path, max_memory_cache=3)
    for i in range(5):
        mgr.suspend(
            session_id=f"s_{i}",
            model_id="m1",
            node_id="n1",
            state={"i": i},
            waiting_delegation_id=f"dlg_{i}",
        )
    assert len(mgr._memory_cache) == 3

    # 1) 被淘汰出热缓存的 s_0 仍能通过 list_suspended / get_checkpoint / resume 恢复
    suspended_ids = {cp.checkpoint_id for cp in mgr.list_suspended()}
    assert suspended_ids == {f"s_{i}_m1" for i in range(5)}
    assert mgr.get_checkpoint("s_0_m1") is not None
    resumed = mgr.resume("dlg_0", {"ok": True})
    assert resumed is not None and resumed.status == CheckpointStatus.ACTIVE

    # 2) 重启并存在旧版 JSON 文件（与已变 ACTIVE 的 s_0_m1 同主键）时，严禁倒灌覆盖回 SUSPENDED
    stale_json = tmp_path / "s_0_m1.json"
    stale_json.write_text(
        json.dumps({
            "checkpoint_id": "s_0_m1",
            "session_id": "s_0",
            "model_id": "m1",
            "node_id": "n1",
            "status": "suspended",
            "state": {"i": 999},
            "waiting_delegation_id": "dlg_0",
            "created_at": 1.0,
            "updated_at": 2.0,
        }),
        encoding="utf-8",
    )
    mgr2 = WorkflowCheckpointManager(base_dir=tmp_path, max_memory_cache=2)
    loaded = mgr2.get_checkpoint("s_0_m1")
    assert loaded is not None
    assert loaded.status == CheckpointStatus.ACTIVE
    assert loaded.state["i"] == 0


def test_checkpoint_prune_expired_deletes_old_rows_and_keeps_fresh(tmp_path):
    """证伪命题：prune_expired 必须删掉超时旧记录（含已淘汰出热缓存者），并保留新记录。"""
    mgr = WorkflowCheckpointManager(base_dir=tmp_path, max_memory_cache=2)
    cp_old = mgr.save_checkpoint("s_old", "m1", "n1", {"v": 1})
    cp_new = mgr.save_checkpoint("s_new", "m1", "n1", {"v": 2})

    # 把 s_old 的 updated_at 改早 2 小时
    old_ts = time.time() - 7200
    conn = mgr._connect()
    try:
        conn.execute("UPDATE workflow_checkpoints SET updated_at = ? WHERE checkpoint_id = ?", (old_ts, cp_old.checkpoint_id))
    finally:
        conn.close()
    if cp_old.checkpoint_id in mgr._memory_cache:
        mgr._memory_cache[cp_old.checkpoint_id].updated_at = old_ts

    deleted = mgr.prune_expired(ttl_seconds=3600)
    assert deleted == 1
    assert mgr.get_checkpoint(cp_old.checkpoint_id) is None
    assert mgr.get_checkpoint(cp_new.checkpoint_id) is not None


@pytest.mark.asyncio
async def test_pipeline_scoped_checkpoint_does_not_collide_with_caller_and_cleans_after_resume(tmp_path):
    """证伪命题：pipeline 挂起不得覆盖 caller runner 的同名检查点；结束时须先 resume 再清理自身检查点。"""
    bus = ModelMessageBus()
    cp_mgr = WorkflowCheckpointManager(base_dir=tmp_path)

    # 先挂起 caller runner 自身的默认检查点
    caller_cp = cp_mgr.suspend("sess_iso", "large_primary", "control", {"from": "runner"}, "dlg_runner")
    assert caller_cp.checkpoint_id == "sess_iso_large_primary"

    resume_hits = []
    orig_resume = cp_mgr.resume

    def _spy_resume(waiting_delegation_id, *a, **kw):
        res = orig_resume(waiting_delegation_id, *a, **kw)
        if waiting_delegation_id == "pipe_iso_1":
            resume_hits.append(res is not None)
        return res

    cp_mgr.resume = _spy_resume

    class _Adapter:
        async def delegate(self, req):
            async def _reply():
                await asyncio.sleep(0.01)
                await bus.send(Message(
                    msg_type=MessageType.SYSTEM,
                    sender="exp_1",
                    recipient=req.return_to_model_id,
                    content={
                        "action": "thinking_result",
                        "delegation_id": "p_step_0",
                        "task_id": req.task_id,
                        "source_model_id": "exp_1",
                        "source_tier": "expert",
                        "result": "ok",
                    },
                ))
            asyncio.create_task(_reply())
            return DelegationResult(success=True, probe_id="p_step_0", metadata={"probe_id": "p_step_0"})

    pipe = DelegationPipelineRunner(
        session_id="sess_iso",
        caller_model_id="large_primary",
        caller_tier="large",
        steps=[PipelineStep(role="code_writer", task="t", wait_seconds=5, target_tier="expert", identity_key="code_writer")],
        pipeline_id="pipe_iso_1",
        delegation_adapter=_Adapter(),
        bus=bus,
        checkpoint_mgr=cp_mgr,
    )
    await pipe.run()

    # 1) pipeline 结束时 resume_from_delegation 必须命中（未提前被删）
    assert resume_hits == [True]
    # 2) pipeline 自身的 scoped 检查点已被清理
    assert cp_mgr.get_checkpoint("sess_iso_large_primary::pipeline:pipe_iso_1") is None
    # 3) caller runner 原本的检查点完好无损
    still_caller = cp_mgr.get_checkpoint("sess_iso_large_primary")
    assert still_caller is not None
    assert still_caller.waiting_delegation_id == "dlg_runner"


@pytest.mark.asyncio
async def test_cancelled_runner_cleans_checkpoint_and_skips_thinking_complete(tmp_path):
    """证伪命题：在 _wait_for_wakeup_event 等待期被取消时，必须清理临时检查点且不得误发 thinking_complete。"""
    cp_mgr = WorkflowCheckpointManager(base_dir=tmp_path)
    identity = SimpleNamespace(model_id="sup_cancel", tier="supervisor", role="supervisor_code")
    r = ModelRunner(model_instance=SimpleNamespace(identity=identity), blackboard=None, session_id="sess_cancel")
    r.identity = identity
    r._task_description = "测试取消"
    r._running = True
    r._notify_thinking_complete = AsyncMock()

    wait_entered = asyncio.Event()

    async def _slow_wait(*a, **kw):
        wait_entered.set()
        await asyncio.sleep(10)

    r._wait_for_wakeup_event = _slow_wait
    fake_thinker = SimpleNamespace(
        max_rounds=2,
        _running=True,
        _pending_delegations={"d1": {"status": "pending"}},
        history_thoughts=[],
        _last_control_decision=None,
        continuous_think=AsyncMock(return_value=[{"thought": "delegated"}]),
    )
    r._thinker = fake_thinker
    r._write_final_result = AsyncMock()
    fake_bus = SimpleNamespace(subscribe=AsyncMock(), unsubscribe=AsyncMock())

    with patch("modules.thinking.core.workflow_checkpoint.get_checkpoint_manager", return_value=cp_mgr), \
         patch("modules.thinking.communication.interface.get_message_bus_port", return_value=fake_bus):
        task = asyncio.create_task(r._think_loop())
        await asyncio.wait_for(wait_entered.wait(), timeout=2.0)
        assert cp_mgr.get_checkpoint("sess_cancel_sup_cancel") is not None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)

    assert cp_mgr.get_checkpoint("sess_cancel_sup_cancel") is None
    r._notify_thinking_complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_remove_runner_manager_and_listen_loop_wire_bus_cleanup():
    """证伪命题：remove_runner_manager 与 _listen_loop 30s 周期必须触发 bus.cleanup，且容忍无 cleanup 的 mock bus。"""
    cleanup_mock = AsyncMock(return_value=1)
    fake_bus = SimpleNamespace(cleanup=cleanup_mock)
    fake_mgr = SimpleNamespace(shutdown=AsyncMock())

    with mr_mod._runner_managers_lock:
        mr_mod._runner_managers["sess_clean_1"] = fake_mgr

    with patch("modules.thinking.communication.interface.get_message_bus_port", return_value=fake_bus), \
         patch("modules.thinking.core.workflow_checkpoint.prune_default_checkpoints_throttled") as mock_prune:
        await remove_runner_manager("sess_clean_1")

    cleanup_mock.assert_awaited_once()
    mock_prune.assert_called_once()

    # _listen_loop 30s 周期：即便 cleanup 抛错也不得阻止 last_orphan_check 更新
    m = ModelRunnerManager.__new__(ModelRunnerManager)
    m.session_id = "sess_loop_clean"
    m._running = True
    m._message_event = asyncio.Event()
    m._message_event.set()
    calls = {"cleanup": 0, "drain": 0}

    async def _bad_cleanup():
        calls["cleanup"] += 1
        raise RuntimeError("cleanup boom")

    async def _drain():
        calls["drain"] += 1
        if calls["drain"] >= 2:
            m._running = False

    m._bus = SimpleNamespace(cleanup=_bad_cleanup)
    m._drain_runner_messages = _drain
    m._sweep_orphaned_runners = MagicMock()

    # 模拟第 1 轮跨过 30s，第 2 轮仅过 1s（若 last_orphan_check 未更新会第 2 次误调 cleanup）
    times = iter([1000.0, 1031.0, 1032.0, 1033.0])
    with patch("modules.thinking.core.runner_manager.time.time", side_effect=lambda: next(times, 1033.0)):
        await m._listen_loop()

    assert calls["cleanup"] == 1
    m._sweep_orphaned_runners.assert_called_once()

    # _default_checkpoint_manager 为 None 时 prune_default_checkpoints_throttled 绝不创建真实 DB
    with patch("modules.thinking.core.workflow_checkpoint._default_checkpoint_manager", None):
        assert prune_default_checkpoints_throttled(min_interval_seconds=0.0) == 0
