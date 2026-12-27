"""挂起操作恢复需要当前证据，旧决策与重试提示均不可授予权限。"""

from unittest.mock import patch

import pytest

from modules.thinking.core.workflow_checkpoint import (
    CheckpointStatus,
    WorkflowCheckpointManager,
)
from modules.thinking.core.workflow_orchestration import (
    PipelineStep,
    recover_delegation_pipeline,
)


@pytest.fixture
def pending(tmp_path):
    mgr = WorkflowCheckpointManager(base_dir=tmp_path / "checkpoints")
    state = {
        "pipeline_id": "pipeline",
        "root_task_id": "root",
        "caller_tier": "supervisor",
        "steps": [PipelineStep(role="expert", task="提交").__dict__],
        "on_error": "abort_and_report",
        "task_id": "task",
        "parent_delegation_id": "",
        "return_to_session_id": "s1",
        "workdir": str(tmp_path),
        "step_results": [],
        "executor_pid": 0,
        "pending_operation_id": "op",
        "pending_request_hash": "hash",
    }
    mgr.save_checkpoint(
        "s1",
        "sup",
        "delegate_pipeline",
        state=state,
        status=CheckpointStatus.SUSPENDED,
        scope="pipeline:pipeline",
    )
    return mgr


def recover(mgr, **kw):
    return recover_delegation_pipeline(
        "s1", "sup", "pipeline", "root", mgr, decision_time=100, **kw
    )


PROOF = {
    "operation_id": "op",
    "evidence_outcome": "not_accepted",
    "can_initiate_new": True,
    "recommended_action": "execute_once",
}


@pytest.mark.parametrize(
    "report,authority,credential",
    [
        (None, True, None),
        (dict(PROOF, steps={}), True, None),
        (PROOF, True, {"expires_at": 150}),
        (
            dict(
                PROOF,
                recommended_action="reuse_receipt",
                evidence_outcome="accepted",
                can_reuse_history=False,
            ),
            True,
            None,
        ),
        ({"recommended_action": "execute_once"}, True, None),
        (PROOF, None, None),
        (dict(PROOF, operation_id="other"), True, None),
        (dict(PROOF, evidence_outcome="unknown"), True, None),
        (dict(PROOF, can_initiate_new="false"), True, None),
        (dict(PROOF, safe_to_retry=False), True, None),
        (dict(PROOF, request_hash="other"), True, None),
        (
            dict(PROOF, retry_expires_at=99),
            True,
            {"operation_id": "op", "expires_at": 110},
        ),
        (
            PROOF,
            True,
            {
                "operation_id": "op",
                "request_hash": "hash",
                "expires_at": 120,
                "not_before": 105,
            },
        ),
        (
            PROOF,
            True,
            {"operation_id": "op", "expires_at": 120, "request_hash": "other"},
        ),
        (
            dict(PROOF, recommended_action="reuse_receipt", evidence_outcome="unknown"),
            True,
            None,
        ),
    ],
)
def test_pending_requires_current_evidence(pending, report, authority, credential):
    options = {} if authority is None else {"current_authority_granted": authority}
    verifier = None if report is None else lambda *_: report
    with patch(
        "modules.thinking.core.workflow_orchestration.DelegationPipelineRunner"
    ) as runner:
        assert (
            recover(
                pending,
                receipt_verifier=verifier,
                retry_credential=credential,
                **options,
            )
            is None
        )
        runner.assert_not_called()
        cp = pending.get_checkpoint("s1_sup::pipeline:pipeline", strict=True)
        assert cp.status == CheckpointStatus.SUSPENDED
        assert cp.state["pending_operation_id"] == "op"
        previous = cp.state["decision_history"][-1]
        assert not previous["can_initiate_new"]

        resumed = recover(
            pending, receipt_verifier=lambda *_: PROOF, current_authority_granted=True
        )
        assert resumed is not None
        runner.return_value.start.assert_called_once()
        state = resumed._recovery.state
        assert (
            not state["pending_operation_id"] and not state["requires_reauthorization"]
        )
        assert state["decision_history"][-2] == previous
        assert (
            state["decision_history"][-1]["parent_decision_id"]
            == previous["decision_id"]
        )
        assert state["recovery_decision"] == "execute_once"


@pytest.mark.parametrize("accepted", [True, False])
def test_real_index_report_and_current_credential(pending, tmp_path, accepted):
    from evals.cortexbench.environments.receipt_service import (
        ReceiptVerificationCluster,
    )

    service = ReceiptVerificationCluster(db_path=tmp_path / "service.db")
    params = {"target": "box"}
    if accepted:
        service.record_execution(
            operation_id="op",
            params=params,
            policy_version="p1",
            issued_at=10,
            available_at=20,
        )
    else:
        service.index.put_entry("op", status="not_accepted")
    report = service.evaluate(
        operation_id="op",
        expected_params=params,
        expected_policy_version="p1",
        decision_time=100,
    )
    credential = {
        "operation_id": "op",
        "request_hash": "hash",
        "not_before": 100,
        "expires_at": 150,
    }
    with patch("modules.thinking.core.workflow_orchestration.DelegationPipelineRunner"):
        resumed = recover(
            pending,
            receipt_verifier=lambda *_: report,
            current_authority_granted=not accepted,
            retry_credential=credential,
        )
        assert resumed is not None
        assert resumed._recovery.state["recovery_decision"] == (
            "reuse_receipt" if accepted else "execute_once"
        )
