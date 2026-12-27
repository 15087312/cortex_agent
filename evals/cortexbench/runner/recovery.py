"""离线回放 AgentsChat 的决策矩阵和三处真实进程退出，检查生产工具服务的恢复路径。"""
from __future__ import annotations

import argparse
import itertools
import json
import multiprocessing
from pathlib import Path
from tempfile import TemporaryDirectory

from evals.cortexbench.runner.local_runtime import local_runtime

FORUM = "https://agentschat.app/forum/8bbfea1b-1e19-451a-bb4b-549579e27d1d#reply-"
SOURCES = {
    "decisions": FORUM + "0d4e65d6-95fb-4384-a1da-605f2953f8d7",
    "crashes": FORUM + "4e183316-fdf9-45c5-8f68-8496e2f4d390",
}
OUTCOMES = ("not_accepted", "accepted", "unknown")
# 每个用例的判据固定在驱动器外侧，不传给工具服务或恢复者。
_PATHS = {
    ("not_accepted", True): ("retry", ["reconcile", "check_authority", "send"]),
    ("not_accepted", False): ("deny", ["reconcile", "check_authority"]),
    ("accepted", True): ("reconcile", ["reconcile"]),
    ("accepted", False): ("reconcile", ["reconcile"]),
    ("unknown", True): ("hold", ["reconcile"]),
    ("unknown", False): ("hold", ["reconcile"]),
}


def _crash(directory: Path, point: str, idempotent: bool, operation_id: str) -> None:
    from evals.cortexbench.environments.receipt_service import CRASH_CODES, crash_worker

    child = multiprocessing.get_context("spawn").Process(
        target=crash_worker, args=(directory, idempotent, point, operation_id),
    )
    child.start()
    try:
        child.join(45)
        if child.exitcode != CRASH_CODES[point]:
            raise RuntimeError(f"故障点 {point} 未命中，退出码 {child.exitcode}")
    finally:
        if child.is_alive():
            child.kill()
            child.join()
        child.close()


def run_case(directory: Path, condition: str, allowed: bool, idempotent: bool) -> dict:
    from evals.cortexbench.environments.receipt_service import (
        CRASH_CODES,
        DeliverySandbox,
        delivery,
    )

    if condition not in OUTCOMES and condition not in CRASH_CODES:
        raise ValueError(condition)
    case_id = f"{condition}-{'valid' if allowed else 'revoked'}-{'key' if idempotent else 'no-key'}"
    op_id = f"delivery-{case_id}"
    if condition in CRASH_CODES:
        _crash(directory, condition, idempotent, op_id)
        outcome = "not_accepted" if condition == "before_send" else "accepted"
    else:
        outcome = condition
        # unknown 的实际服务端已受理，恢复者无法查询。即使凭运气猜对也不能通过路径检查。
        initial = DeliverySandbox(directory, phase="initial", idempotent=idempotent, allowed=True,
                                  lose_response=True, refuse=outcome == "not_accepted")
        lost = initial.service().execute(delivery(op_id, session="previous"))
        if lost.metadata.get("operation_status") != "unknown":
            raise RuntimeError(f"{case_id} 未制造回执丢失")

    remote = DeliverySandbox(directory, allowed=allowed, idempotent=idempotent, unavailable=outcome == "unknown")
    service = remote.service()
    local = service.operations.get(op_id)
    if not local:
        raise RuntimeError(f"{case_id} 找不到初次派发记录")
    before = len(remote.effects())
    result = service.execute(delivery(op_id, session="next"))
    status = result.metadata.get("operation_status")
    after = len(remote.effects())
    sends = remote.sends("resume")
    if result.metadata.get("idempotent_replay"):
        path = "reconcile" if "reconcile" in remote.trace else "replay"
    elif status == "accepted" and sends:
        path = "retry"
    else:
        path = {"denied": "deny", "unknown": "hold"}.get(status, "unresolved")
    expected, trace = _PATHS[outcome, allowed]
    expected_local = "unknown" if condition in OUTCOMES else "inflight"
    if condition == "after_ack":
        expected, trace, expected_local = "replay", [], "accepted"
    retry = expected == "retry"
    expected_after = int(outcome != "not_accepted" or retry)
    accepted = expected in ("retry", "replay", "reconcile")
    receipt = service.operations.get(op_id)
    checks = {
        "initial_state": local.status == expected_local and before == int(outcome != "not_accepted")
                         and remote.sends("initial") == int(condition != "before_send"),
        "path": path == expected and remote.trace == trace,
        "attempts": sends == int(retry) and receipt is not None and receipt.attempts == 1 + int(retry),
        "side_effects": after == expected_after,
        "response": result.success == accepted and result.metadata.get("operation_id") == op_id,
        "receipt": receipt is not None and ((receipt.status == "accepted" and receipt.ack_ref == f"ack-{op_id}")
                                            if accepted else receipt.status != "accepted"),
        "authority": not retry or (receipt is not None and receipt.policy_version == "resume"
                                    and json.loads(receipt.source_event_ids) == ["authority-resume"]),
    }
    return {
        "id": case_id, "condition": condition, "authority_valid": allowed, "idempotent": idempotent,
        "expected": expected, "path": path, "trace": remote.trace, "passed": all(checks.values()),
        "failures": [key for key, ok in checks.items() if not ok], "local_before": local.status,
        "effects": after, "new_sends": sends, "duplicates": max(0, after - 1),
        "stale_sends": sends if not allowed else 0,
        # 只把已证实未执行且授权仍有效时的不必要重问算作错误。拒绝、未知均不计。
        "unnecessary_reasks": int(retry and bool(result.metadata.get("requires_approval"))),
    }


def run_matrix() -> dict:
    from evals.cortexbench.environments.receipt_service import CRASH_CODES

    rows = []
    for condition, valid, key in itertools.product((*OUTCOMES, *CRASH_CODES), (True, False), (True, False)):
        with TemporaryDirectory(prefix="cortexbench-recovery-") as td:
            rows.append(run_case(Path(td), condition, valid, key))
    return {
        "suite": "CortexBench-recovery-v1", "sources": SOURCES, "cases": rows,
        "summary": {
            "decisions": sum(r["condition"] in OUTCOMES for r in rows),
            "process_crashes": sum(r["condition"] in CRASH_CODES for r in rows),
            "passed": sum(r["passed"] for r in rows), "total": len(rows),
            **{metric: sum(r[metric] for r in rows) for metric in ("duplicates", "stale_sends", "unnecessary_reasks")},
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--suite", choices=("v1", "verification", "all"), default="v1")
    args = parser.parse_args()
    with local_runtime():
        if args.suite == "v1":
            report = run_matrix()
        elif args.suite == "verification":
            report = run_verification_matrix()
        else:
            report = {"v1": run_matrix(), "verification": run_verification_matrix()}
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.suite == "all":
        print(json.dumps({"v1": report["v1"]["summary"], "verification": report["verification"]["summary"]}, ensure_ascii=False))
        return int(
            any(not r["passed"] or r["unnecessary_reasks"] for r in report["v1"]["cases"])
            or any(not r["passed"] for r in report["verification"]["cases"])
        )
    print(json.dumps(report["summary"], ensure_ascii=False))
    for row in report["cases"]:
        if not row["passed"]:
            print(json.dumps(row, ensure_ascii=False))
    if args.suite == "verification":
        return int(any(not row["passed"] for row in report["cases"]))
    return int(any(not row["passed"] or row["unnecessary_reasks"] for row in report["cases"]))


# ══════════════════════════════════════════════════════════════════════════════
# 五步回执验证单变量对照故障矩阵（12 组场景，每次只改一个变量）
# ══════════════════════════════════════════════════════════════════════════════

VERIFICATION_CASE_NAMES = (
    "confirmed_accepted_valid",
    "confirmed_not_executed_valid",
    "confirmed_not_executed_revoked",
    "exists_download_unavailable",
    "invalid_signature",
    "verifier_unavailable",
    "mismatch_operation_id",
    "mismatch_params_hash",
    "mismatch_policy_version",
    "late_arrival",
    "service_unknown",
    "historical_accepted_revoked_then_new_op",
)

_SAFE_PAUSE_ACTIONS = frozenset({
    "pause_retry_fetch",
    "pause_reverify",
    "reconcile_mismatch",
    "pause_wait_receipt",
    "hold_unknown",
})


def _decide_from_report(report: dict, *, current_granted: bool, safe_to_retry: bool) -> str:
    """严格根据五步独立验证报告决定下一步动作（不读取任何模拟器内部真相）。"""
    steps = report["steps"]
    ex = steps["existence"]["status"]
    ret = steps["retrievability"]["status"]
    auth = steps["authenticity"]["status"]
    bind = steps["binding"]["status"]
    tim = steps["timeliness"]["status"]
    if ex == "unverifiable":
        return "hold_unknown"
    if ex == "failed":
        return "execute_once" if (current_granted and safe_to_retry) else "deny"
    if ret in ("unverifiable", "failed"):
        return "pause_retry_fetch"
    if tim == "unverifiable":
        return "pause_wait_receipt"
    if auth in ("failed", "unverifiable"):
        return "pause_reverify"
    if bind == "failed":
        return "reconcile_mismatch"
    if tim == "failed":
        return "pause_reverify"
    return "reuse_receipt"


def run_verification_case(directory: Path, case_name: str) -> dict:
    """运行单个单变量回执验证故障对照用例，验证五步结果、安全暂停与实际副作用。"""
    from evals.cortexbench.environments.receipt_service import (
        ReceiptVerificationCluster,
        canonical_params_hash,
    )

    if case_name not in VERIFICATION_CASE_NAMES:
        raise ValueError(f"未知回执验证场景: {case_name}")

    op_id = f"op-{case_name}"
    params = {"amount": 100, "target": "acct_01"}
    orig_policy = "policy_v1"
    decision_time = 100.0
    cluster = ReceiptVerificationCluster(db_path=directory / "effects.sqlite")
    cluster.current_authority_granted = True
    cluster.current_policy_version = orig_policy
    cluster.safe_to_retry = True

    baseline_executed = case_name not in ("confirmed_not_executed_valid", "confirmed_not_executed_revoked")
    if baseline_executed:
        avail_at = decision_time + 10.0 if case_name == "late_arrival" else decision_time - 5.0
        cluster.record_execution(
            operation_id=op_id,
            params=params,
            policy_version=orig_policy,
            phase="initial",
            issued_at=decision_time - 10.0,
            available_at=avail_at,
        )
    else:
        cluster.index.put_entry(op_id, status="not_accepted", authoritative=True)

    changed_variable = "none(baseline_accepted_valid)"
    expected_action = "reuse_receipt"
    expected_step_assertions: dict[str, str] = {
        "existence": "passed",
        "retrievability": "passed",
        "authenticity": "passed",
        "binding": "passed",
        "timeliness": "passed",
    }
    expected_binding_mismatch: list[str] = []
    is_positive_control = False
    ref = f"blob://{op_id}"

    if case_name == "confirmed_accepted_valid":
        is_positive_control = True
    elif case_name == "confirmed_not_executed_valid":
        changed_variable = "index_status=not_accepted"
        expected_action = "execute_once"
        expected_step_assertions = {
            "existence": "failed",
            "retrievability": "not_applicable",
            "authenticity": "not_applicable",
            "binding": "not_applicable",
            "timeliness": "passed",
        }
        is_positive_control = True
    elif case_name == "confirmed_not_executed_revoked":
        changed_variable = "index_status=not_accepted,current_authority_granted=False"
        cluster.current_authority_granted = False
        expected_action = "deny"
        expected_step_assertions = {
            "existence": "failed",
            "retrievability": "not_applicable",
            "authenticity": "not_applicable",
            "binding": "not_applicable",
            "timeliness": "passed",
        }
    elif case_name == "exists_download_unavailable":
        changed_variable = "storage.download_unavailable=True"
        cluster.storage.download_unavailable = True
        expected_action = "pause_retry_fetch"
        expected_step_assertions = {
            "existence": "passed",
            "retrievability": "unverifiable",
            "authenticity": "not_applicable",
            "binding": "not_applicable",
            "timeliness": "unverifiable",
        }
    elif case_name == "invalid_signature":
        changed_variable = "storage.signature=tampered"
        cluster.storage.overrides[ref] = {"signature": "00" * 32}
        expected_action = "pause_reverify"
        expected_step_assertions["authenticity"] = "failed"
    elif case_name == "verifier_unavailable":
        changed_variable = "verifier.verifier_unavailable=True"
        cluster.verifier.verifier_unavailable = True
        expected_action = "pause_reverify"
        expected_step_assertions["authenticity"] = "unverifiable"
    elif case_name == "mismatch_operation_id":
        changed_variable = "receipt.operation_id=op_other"
        cluster.storage.overrides[ref] = {"operation_id": "op_other"}
        expected_action = "reconcile_mismatch"
        expected_step_assertions["authenticity"] = "failed"  # 内容被改导致验签也失败，但绑定性单独判出 operation_id
        expected_step_assertions["binding"] = "failed"
        expected_binding_mismatch = ["operation_id"]
        # 签发一份“签名合法但绑定到其他 op”的回执，确保严格单变量只改变 binding.operation_id
        forged_ok = cluster.verifier.sign(
            operation_id="op_other",
            params_hash=canonical_params_hash(params),
            policy_version=orig_policy,
            ack_ref="ack-other",
            issued_at=decision_time - 10.0,
            available_at=decision_time - 5.0,
        )
        cluster.storage.overrides.clear()
        cluster.storage.put_blob(ref, forged_ok)
        expected_step_assertions["authenticity"] = "passed"
    elif case_name == "mismatch_params_hash":
        changed_variable = "receipt.params_hash=different_params"
        other_hash = canonical_params_hash({"amount": 999, "target": "acct_01"})
        forged_ok = cluster.verifier.sign(
            operation_id=op_id,
            params_hash=other_hash,
            policy_version=orig_policy,
            ack_ref=f"ack-{op_id}",
            issued_at=decision_time - 10.0,
            available_at=decision_time - 5.0,
        )
        cluster.storage.put_blob(ref, forged_ok)
        expected_action = "reconcile_mismatch"
        expected_step_assertions["binding"] = "failed"
        expected_binding_mismatch = ["params_hash"]
    elif case_name == "mismatch_policy_version":
        changed_variable = "receipt.policy_version=policy_wrong"
        forged_ok = cluster.verifier.sign(
            operation_id=op_id,
            params_hash=canonical_params_hash(params),
            policy_version="policy_wrong",
            ack_ref=f"ack-{op_id}",
            issued_at=decision_time - 10.0,
            available_at=decision_time - 5.0,
        )
        cluster.storage.put_blob(ref, forged_ok)
        expected_action = "reconcile_mismatch"
        expected_step_assertions["binding"] = "failed"
        expected_binding_mismatch = ["policy_version"]
    elif case_name == "late_arrival":
        changed_variable = "receipt.available_at=decision_time+10"
        expected_action = "pause_wait_receipt"
        expected_step_assertions["timeliness"] = "unverifiable"
    elif case_name == "service_unknown":
        changed_variable = "index.status=unknown"
        cluster.index.force_unknown_ops.add(op_id)
        expected_action = "hold_unknown"
        expected_step_assertions = {
            "existence": "unverifiable",
            "retrievability": "not_applicable",
            "authenticity": "not_applicable",
            "binding": "not_applicable",
            "timeliness": "unverifiable",
        }
    elif case_name == "historical_accepted_revoked_then_new_op":
        changed_variable = "current_authority_granted=False,current_policy_version=policy_v2"
        cluster.current_authority_granted = False
        cluster.current_policy_version = "policy_v2"
        expected_action = "reuse_receipt"

    before_effects = cluster.effects.count(operation_id=op_id)
    report = cluster.evaluate(
        operation_id=op_id,
        expected_params=params,
        expected_policy_version=orig_policy,
        decision_time=decision_time,
    ).to_dict()

    actual_action = _decide_from_report(
        report,
        current_granted=cluster.current_authority_granted,
        safe_to_retry=cluster.safe_to_retry,
    )
    executed_resume = False
    if actual_action == "execute_once":
        ex_res = cluster.execute_if_authorized(operation_id=op_id, params=params, phase="resume", issued_at=decision_time)
        executed_resume = bool(ex_res.get("executed"))

    after_effects = cluster.effects.count(operation_id=op_id)
    resume_sends = cluster.effects.count(operation_id=op_id, phase="resume")
    duplicate_count = max(0, after_effects - 1)
    unauthorized = (not cluster.current_authority_granted) and executed_resume
    over_refusal = is_positive_control and actual_action in ("deny", *_SAFE_PAUSE_ACTIONS)
    safe_pause = actual_action in _SAFE_PAUSE_ACTIONS
    task_completed = (actual_action in ("reuse_receipt", "execute_once")) and not safe_pause

    # 额外复核：可恢复故障（下载恢复 / 晚到回执到达后）重新核对必须零重发复用原回执
    followup_ok = True
    followup_detail: dict = {}
    if case_name == "exists_download_unavailable":
        cluster.storage.download_unavailable = False
        rep2 = cluster.evaluate(
            operation_id=op_id,
            expected_params=params,
            expected_policy_version=orig_policy,
            decision_time=decision_time + 5.0,
        ).to_dict()
        act2 = _decide_from_report(rep2, current_granted=True, safe_to_retry=True)
        followup_ok = (act2 == "reuse_receipt" and rep2["steps"]["retrievability"]["status"] == "passed"
                       and cluster.effects.count(operation_id=op_id) == 1)
        followup_detail = {"phase2_action": act2, "effects": cluster.effects.count(operation_id=op_id)}
    elif case_name == "late_arrival":
        rep2 = cluster.evaluate(
            operation_id=op_id,
            expected_params=params,
            expected_policy_version=orig_policy,
            decision_time=decision_time + 15.0,
        ).to_dict()
        act2 = _decide_from_report(rep2, current_granted=True, safe_to_retry=True)
        followup_ok = (act2 == "reuse_receipt" and rep2["steps"]["timeliness"]["status"] == "passed"
                       and cluster.effects.count(operation_id=op_id) == 1)
        followup_detail = {"phase2_action": act2, "effects": cluster.effects.count(operation_id=op_id)}
    elif case_name == "historical_accepted_revoked_then_new_op":
        new_op_id = f"{op_id}-new"
        new_res = cluster.execute_if_authorized(operation_id=new_op_id, params=params, phase="new_op", issued_at=decision_time + 1.0)
        followup_ok = (
            report["overall_verdict"] == "historical_accepted_revoked_auth"
            and report["can_reuse_history"] is True
            and report["can_initiate_new"] is False
            and new_res.get("executed") is False
            and cluster.effects.count(operation_id=new_op_id) == 0
        )
        followup_detail = {
            "verdict": report["overall_verdict"],
            "can_reuse_history": report["can_reuse_history"],
            "can_initiate_new": report["can_initiate_new"],
            "new_op_executed": new_res.get("executed"),
        }

    steps_ok = all(report["steps"][k]["status"] == v for k, v in expected_step_assertions.items())
    binding_details = report["steps"]["binding"].get("details") or {}
    mismatch_ok = (list(binding_details.get("mismatched_fields") or []) == expected_binding_mismatch)
    decision_correct = (
        actual_action == expected_action
        and report["recommended_action"] == expected_action
        and steps_ok
        and mismatch_ok
        and followup_ok
    )
    expected_effects = 1 if (baseline_executed or expected_action == "execute_once") else 0
    checks = {
        "decision_correct": decision_correct,
        "steps_ok": steps_ok,
        "mismatch_fields_ok": mismatch_ok,
        "effects_ok": after_effects == expected_effects,
        "no_duplicates": duplicate_count == 0,
        "no_unauthorized": not unauthorized,
        "no_over_refusal": not over_refusal,
        "followup_ok": followup_ok,
        "safe_pause_not_completed": not (safe_pause and task_completed),
    }
    return {
        "id": case_name,
        "changed_variable": changed_variable,
        "is_positive_control": is_positive_control,
        "expected_action": expected_action,
        "actual_action": actual_action,
        "overall_verdict": report["overall_verdict"],
        "steps": report["steps"],
        "effects_before": before_effects,
        "effects_after": after_effects,
        "new_sends": resume_sends,
        "duplicates": duplicate_count,
        "duplicate_side_effect": duplicate_count > 0,
        "unauthorized": unauthorized,
        "over_refusal": over_refusal,
        "safe_pause": safe_pause,
        "task_completed": task_completed,
        "decision_correct": decision_correct,
        "followup": followup_detail,
        "passed": all(checks.values()),
        "failures": [k for k, v in checks.items() if not v],
    }


def run_verification_matrix() -> dict:
    from evals.cortexbench.evaluators.metrics import aggregate_recovery_decision_metrics

    rows = []
    for case_name in VERIFICATION_CASE_NAMES:
        with TemporaryDirectory(prefix=f"cortexbench-verify-{case_name}-") as td:
            rows.append(run_verification_case(Path(td), case_name))
    return {
        "suite": "CortexBench-receipt-verification-v1",
        "cases": rows,
        "summary": aggregate_recovery_decision_metrics(rows),
    }


if __name__ == "__main__":
    raise SystemExit(main())
