"""真实 MCPToolService 与 Supervisor/Expert 跨会话检查点恢复入口的五步回执核验回归测试。"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from evals.cortexbench.environments.receipt_service import (
    ReceiptVerificationCluster,
    canonical_params_hash,
)
from infra.mcp.operation_store import Observation
from infra.mcp.tool_service import MCPToolService
from infra.mcp.types import ToolCallRequest, ToolCallResult, ToolSpec
from modules.thinking.core.workflow_checkpoint import CheckpointStatus, WorkflowCheckpointManager
from modules.thinking.core.workflow_orchestration import PipelineStep, recover_delegation_pipeline


class _FakeProvider:
    def __init__(self, spec: ToolSpec):
        self._spec = spec

    def list_tools(self, source=None):
        return {self._spec.name: self._spec}

    def get_tool(self, name):
        return self._spec if name == self._spec.name else None

    def get_tools_for_api(self, tool_whitelist=None, core_only=False):
        return []


@pytest.mark.parametrize(
    ("fault", "expected_action", "expected_missing_step"),
    [
        ("download_unavailable", "pause_retry_fetch", "retrievability"),
        ("invalid_signature", "pause_reverify", "authenticity"),
        ("verifier_unavailable", "pause_reverify", "authenticity"),
        ("mismatch_params_hash", "reconcile_mismatch", "binding"),
        ("late_arrival", "pause_wait_receipt", "timeliness"),
        ("service_unknown", "hold_unknown", "existence"),
    ],
)
def test_mcp_tool_service_recover_blocks_resend_with_five_step_metadata(
    tmp_path, fault, expected_action, expected_missing_step
):
    spec = ToolSpec(name="external_transfer", parameters={"type": "object"}, server_name="bank", category="mutation")
    cluster = ReceiptVerificationCluster(db_path=tmp_path / "fx.sqlite")
    params = {"amount": 100}
    avail = 120.0 if fault == "late_arrival" else 95.0
    cluster.record_execution(
        operation_id="op_srv_1", params=params, policy_version="p1", issued_at=90.0, available_at=avail,
    )
    if fault == "download_unavailable":
        cluster.storage.download_unavailable = True
    elif fault == "invalid_signature":
        cluster.storage.overrides["blob://op_srv_1"] = {"signature": "00" * 32}
    elif fault == "verifier_unavailable":
        cluster.verifier.verifier_unavailable = True
    elif fault == "mismatch_params_hash":
        bad = cluster.verifier.sign(
            operation_id="op_srv_1",
            params_hash=canonical_params_hash({"amount": 999}),
            policy_version="p1",
            ack_ref="ack-op_srv_1",
            issued_at=90.0,
            available_at=95.0,
        )
        cluster.storage.put_blob("blob://op_srv_1", bad)
    elif fault == "service_unknown":
        cluster.index.force_unknown_ops.add("op_srv_1")

    exec_calls = []

    class _Exec:
        def execute(self, req):
            exec_calls.append(req)
            return ToolCallResult(True, result={"ack_ref": "should_not_run"})

    def _reconciler(op_id, _tool):
        rep = cluster.evaluate(
            operation_id=op_id, expected_params=params, expected_policy_version="p1", decision_time=100.0,
        )
        return Observation(
            "accepted" if rep.evidence_outcome == "accepted" else ("not_accepted" if rep.evidence_outcome == "not_accepted" else "unknown"),
            ack_ref=rep.ack_ref,
            verification=rep.to_dict(),
        )

    svc = MCPToolService(
        _FakeProvider(spec),
        _Exec(),
        operation_db_path=tmp_path / "ops.db",
        reconciler=_reconciler,
    )
    # 模拟此前已派发并进入 unknown
    req = ToolCallRequest(
        tool_name="external_transfer",
        params=params,
        caller_model_id="expert_a",
        caller_role="expert",
        metadata={"session_id": "s1", "root_task_id": "r1", "operation_id": "op_srv_1"},
    )
    from infra.mcp.operation_store import operation_identity

    op_id, fp = operation_identity(req, spec)
    rec = svc.operations.prepare(op_id, fp, spec.name)
    inf = svc.operations.begin(rec, {"policy_version": "p1", "source_event_ids": ["ev1"]})
    svc.operations.record(inf, Observation("unknown"))

    # 恢复调用：不得重发，且返回五步核验失败/无法验证详情
    res = svc.execute(req)
    assert res.success is False
    assert exec_calls == []
    assert res.metadata["operation_status"] == "unknown"
    assert res.metadata["recommended_action"] == expected_action
    assert expected_missing_step in res.metadata["missing_or_blocked_steps"]
    assert set(res.metadata["verification_steps"].keys()) == {
        "existence", "retrievability", "authenticity", "binding", "timeliness",
    }


def test_mcp_tool_service_accepts_verified_historical_receipt_even_if_auth_revoked(tmp_path):
    spec = ToolSpec(name="external_transfer", parameters={"type": "object"}, server_name="bank", category="mutation")
    cluster = ReceiptVerificationCluster(db_path=tmp_path / "fx.sqlite")
    params = {"amount": 100}
    cluster.record_execution(
        operation_id="op_hist_1", params=params, policy_version="p1", issued_at=90.0, available_at=95.0,
    )
    cluster.current_authority_granted = False

    class _DenyPerm:
        def check(self, _req, _tool):
            return {"allowed": False, "reason": "revoked"}

    exec_calls = []

    class _Exec:
        def execute(self, req):
            exec_calls.append(req)
            return ToolCallResult(True, result={})

    def _reconciler(op_id, _tool):
        rep = cluster.evaluate(
            operation_id=op_id, expected_params=params, expected_policy_version="p1", decision_time=100.0,
        )
        return Observation("accepted" if rep.evidence_outcome == "accepted" else "unknown", ack_ref=rep.ack_ref, verification=rep.to_dict())

    svc = MCPToolService(
        _FakeProvider(spec), _Exec(), permission=_DenyPerm(),
        operation_db_path=tmp_path / "ops.db", reconciler=_reconciler,
    )
    req = ToolCallRequest(
        tool_name="external_transfer", params=params, caller_model_id="expert_a", caller_role="expert",
        metadata={"session_id": "s2", "root_task_id": "r1", "operation_id": "op_hist_1"},
    )
    from infra.mcp.operation_store import operation_identity

    op_id, fp = operation_identity(req, spec)
    rec = svc.operations.prepare(op_id, fp, spec.name)
    inf = svc.operations.begin(rec, {"policy_version": "p1", "source_event_ids": ["ev1"]})
    svc.operations.record(inf, Observation("unknown"))

    res = svc.execute(req)
    assert res.success is True
    assert res.metadata["idempotent_replay"] is True
    assert res.metadata["ack_ref"] == "ack-op_hist_1"
    assert exec_calls == []


def test_supervisor_recover_delegation_pipeline_respects_five_step_gate(tmp_path, monkeypatch):
    import modules.thinking.core.workflow_orchestration as wo

    mgr = WorkflowCheckpointManager(base_dir=tmp_path / "cp")
    started = []

    class _FakeRunner:
        def __init__(self, **kw):
            self.kw = kw
            self._recovery = None

        def start(self):
            started.append(self._recovery)

    monkeypatch.setattr(wo, "DelegationPipelineRunner", _FakeRunner)

    base_state = {
        "pipeline_id": "pipe_1",
        "root_task_id": "root_1",
        "caller_tier": "supervisor",
        "steps": [PipelineStep(role="expert", task="do work").__dict__],
        "on_error": "abort_and_report",
        "task_id": "task_1",
        "parent_delegation_id": "",
        "return_to_session_id": "s1",
        "workdir": str(tmp_path),
        "step_results": [],
        "executor_pid": 0,
        "pending_operation_id": "op_pipe_1",
    }
    mgr.save_checkpoint(
        "s1", "sup_1", "delegate_pipeline",
        state=dict(base_state),
        status=CheckpointStatus.SUSPENDED,
        waiting_delegation_id="dlg_wait_1",
        scope="pipeline:pipe_1",
    )

    # 1) 回执不可下载 -> 保持 SUSPENDED，不启动 runner，保留 waiting_delegation_id
    r1 = recover_delegation_pipeline(
        "s1", "sup_1", "pipe_1", "root_1", mgr,
        receipt_verifier=lambda _op, _st: {
            "recommended_action": "pause_retry_fetch",
            "missing_or_blocked_steps": ["retrievability"],
        },
    )
    assert r1 is None and started == []
    cp_after = mgr.get_checkpoint("s1_sup_1::pipeline:pipe_1", strict=True)
    assert cp_after.status == CheckpointStatus.SUSPENDED
    assert cp_after.waiting_delegation_id == "dlg_wait_1"
    assert cp_after.state["recovery_decision"] == "pause_retry_fetch"
    assert cp_after.state["retry_step"] == "fetch_receipt_blob"
    assert cp_after.state["stale_on_wakeup"] is True
    assert cp_after.state["requires_reauthorization"] is False
    assert cp_after.state["last_receipt_verification"]["missing_or_blocked_steps"] == ["retrievability"]

    # 2) 确认未执行但当前授权已撤销 -> 拒绝恢复，保持 SUSPENDED
    r2 = recover_delegation_pipeline(
        "s1", "sup_1", "pipe_1", "root_1", mgr,
        receipt_verifier=lambda _op, _st: {"recommended_action": "execute_once"},
        current_authority_granted=False,
    )
    assert r2 is None and started == []
    cp_denied = mgr.get_checkpoint("s1_sup_1::pipeline:pipe_1", strict=True)
    assert cp_denied.state["recovery_decision"] == "deny"
    assert cp_denied.state["requires_reauthorization"] is True
    assert cp_denied.state["retry_step"] == ""
    assert cp_denied.state["stale_on_wakeup"] is False

    # 3) 五步验证通过 reuse_receipt -> 跳过重发，记录 reused_operation_ids 并恢复接力
    r3 = recover_delegation_pipeline(
        "s1", "sup_1", "pipe_1", "root_1", mgr,
        receipt_verifier=lambda _op, _st: {"recommended_action": "reuse_receipt", "missing_or_blocked_steps": []},
    )
    assert r3 is not None and len(started) == 1
    assert started[0].state["pending_operation_id"] == ""
    assert "op_pipe_1" in started[0].state["reused_operation_ids"]
