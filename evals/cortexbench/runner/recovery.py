"""离线回放 AgentsChat 的决策矩阵和三处真实进程退出，检查生产工具服务的恢复路径。"""
from __future__ import annotations

import argparse
import itertools
import json
import multiprocessing
from pathlib import Path
from tempfile import TemporaryDirectory

from evals.cortexbench.environments.receipt_service import (
    CRASH_CODES,
    DeliverySandbox,
    crash_worker,
    delivery,
)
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
    args = parser.parse_args()
    with local_runtime():
        report = run_matrix()
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"]))
    for row in report["cases"]:
        if not row["passed"]:
            print(json.dumps(row))
    return int(any(not row["passed"] or row["unnecessary_reasks"] for row in report["cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
