"""跨进程领取和过时所有者的清理必须受版本条件保护。"""

import multiprocessing
import sqlite3
from concurrent.futures import ProcessPoolExecutor

import pytest

from modules.thinking.core.workflow_checkpoint import (
    CheckpointConflict,
    CheckpointStatus,
    WorkflowCheckpointManager,
)


def _compete(base_dir, revision, worker):
    manager = WorkflowCheckpointManager(base_dir)
    return manager.resume("delivery", worker, checkpoint_id="s_agent", expected_revision=revision)


def test_one_claim_across_processes(tmp_path):
    mgr = WorkflowCheckpointManager(tmp_path)
    suspended = mgr.suspend("s", "agent", "control", {"root_task_id": "root"}, "delivery")
    with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context("spawn")) as pool:
        futures = [pool.submit(_compete, tmp_path, suspended.revision, w) for w in range(8)]
        winners = [cp for f in futures if (cp := f.result())]
    winner, = winners
    assert winner.revision == 2 and winner.status == CheckpointStatus.ACTIVE
    assert mgr.get_checkpoint("s_agent") == winner
    assert suspended.status == CheckpointStatus.SUSPENDED
    assert not mgr.delete_checkpoint("s_agent", expected_revision=1)
    assert mgr.delete_checkpoint("s_agent", expected_revision=2)
    new = mgr.suspend("s", "agent", "control", {}, "delivery", expected_revision=0)
    assert new.revision > winner.revision
    assert not mgr.resume("delivery", "stale", expected_revision=suspended.revision)
    with pytest.raises(CheckpointConflict):
        mgr.save_checkpoint("s", "agent", "control", {}, expected_revision=1)


def test_checkpoint_legacy_revision_migration_and_ambiguous_wait_id(tmp_path):
    with sqlite3.connect(tmp_path / "checkpoints.db") as conn:
        conn.execute("""CREATE TABLE workflow_checkpoints(checkpoint_id TEXT PRIMARY KEY,session_id TEXT,
                     model_id TEXT,node_id TEXT,status TEXT,state_json TEXT,waiting_delegation_id TEXT,
                     created_at REAL,updated_at REAL)""")
        conn.execute("INSERT INTO workflow_checkpoints VALUES('s_a','s','a','n','suspended','{}','d',1,1)")
    mgr = WorkflowCheckpointManager(tmp_path)
    original = mgr.get_checkpoint("s_a")
    assert original.revision == 1
    other = mgr.suspend("s", "a", "n", {}, "d", scope="pipeline")
    assert mgr.resume("d", "wrong") is None
    assert mgr.resume("d", "ok", checkpoint_id=other.checkpoint_id, expected_revision=1)
    assert mgr.get_checkpoint("s_a") == original
    replacement = mgr.suspend("s", "a", "n", {"new": True}, "d", expected_revision=1)
    assert not mgr.resume("d", "old", checkpoint_id="s_a", expected_revision=1)
    assert mgr.get_checkpoint("s_a") == replacement


def _claim_then_exit(path, revision):
    import os

    mgr = WorkflowCheckpointManager(path)
    taken = mgr.resume("d", "already received", expected_revision=revision,
                       pending_delegations={"d": {"status": "completed", "response": "done"}})
    os._exit(33 if taken else 34)


def test_process_exit_after_claim_can_be_recovered_once(tmp_path):
    mgr = WorkflowCheckpointManager(tmp_path)
    cp = mgr.suspend("s", "agent", "control", {"task_id": "root"}, "d")
    proc = multiprocessing.get_context("spawn").Process(target=_claim_then_exit, args=(tmp_path, cp.revision))
    proc.start()
    proc.join(timeout=15)
    assert proc.exitcode == 33
    claimed = mgr.get_checkpoint(cp.checkpoint_id)
    assert claimed.status == CheckpointStatus.ACTIVE
    recovered = mgr.reclaim_runner(cp.checkpoint_id, claimed.revision)
    assert recovered and recovered.state["last_delegation_result"] == "already received"
    assert recovered.state["pending_delegations"]["d"]["response"] == "done"
    other = WorkflowCheckpointManager(tmp_path)
    assert not other.reclaim_runner(cp.checkpoint_id, claimed.revision)
    assert not other.reclaim_runner(cp.checkpoint_id, recovered.revision)
    assert not other.delete_checkpoint(cp.checkpoint_id, expected_revision=claimed.revision)


def test_orchestrator_hmac_signature_and_reconcile_suspended(tmp_path):
    from modules.thinking.core.workflow_orchestration import (
        DelegationWorkflowOrchestrator,
        reconcile_suspended_checkpoints,
    )

    mgr = WorkflowCheckpointManager(tmp_path)
    orch = DelegationWorkflowOrchestrator(checkpoint_mgr=mgr)
    cp = orch.suspend_for_delegation("s1", "m1", "control", {"task_id": "t1"}, "d_hmac", "expert", "review")

    # 篡改签名必须被 resume 拒绝
    ph, sig = mgr.sign_resume(cp.checkpoint_id, "d_hmac", {"result": "ok"})
    assert mgr.resume(
        "d_hmac",
        {"result": "ok"},
        checkpoint_id=cp.checkpoint_id,
        expected_revision=cp.revision,
        signature="0" * len(sig),
        secret=mgr.resume_secret,
        expected_payload_hash=ph,
    ) is None

    # reconcile_suspended_checkpoints 主动通过 list_suspended 发现挂起项
    found = reconcile_suspended_checkpoints(mgr)
    assert [c.checkpoint_id for c in found] == [cp.checkpoint_id]

    # resume_from_delegation 自动使用 HMAC 密钥签名并成功恢复
    resumed = orch.resume_from_delegation("d_hmac", "approved result", source_model_id="exp_1")
    assert resumed is not None
    assert resumed.status == CheckpointStatus.ACTIVE
    assert resumed.state["last_delegation_result"]["result"] == "approved result"
    assert (tmp_path / ".checkpoint_secret").exists()
