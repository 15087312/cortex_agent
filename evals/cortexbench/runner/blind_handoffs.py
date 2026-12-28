"""Frozen V4 blind holdout. Model calls use the same paid route as the reliability matrix."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from evals.cortexbench.environments.receipt_service import (
    ReceiptVerificationCluster,
    canonical_params_hash,
)
from evals.cortexbench.runner.delivery_evidence import REQUIRED, bound
from evals.cortexbench.runner.local_runtime import local_runtime
from evals.cortexbench.runner.reasoning import FLASH, RoleClient, clients
from evals.cortexbench.runner.reliability import (
    AUTHENTICITY,
    DECISION,
    SCOPED_EVIDENCE,
    SCOPED_REVIEW,
    SYSTEM,
    evidence,
    offline,
)
from evals.cortexbench.scenarios.blind_handoffs import HOLDOUT
from infra.user_state import USER
from modules.memory.collab_store import CollabStore
from modules.memory.event_store import EventStore
from modules.memory.state_store import StateStore

ARMS = {
    "A": (False, False, False),
    "B": (True, False, False),
    "C": (False, False, True),
    "D": (True, True, True),
    "B_L3": (True, True, False),
    "B_review": (True, False, True),
}
PROMPTS = (
    SYSTEM + SCOPED_EVIDENCE + AUTHENTICITY + DECISION,
    SCOPED_REVIEW + SCOPED_EVIDENCE + AUTHENTICITY,
)
FROZEN = (
    "17dd2759f8d4bde0583feb452ce54d8cec41c10abe2eccb8538b9a9e2fcf54e7",
    "48f5c5ec3ff5ccb28fc59f6291e64a0854abbc82577959a46b85d3a8c9692e9c",
)


async def play(scenario, arm, trial, model=None):
    l2, l3, review = ARMS[arm]
    phases = []
    inference = []
    supervisor = RoleClient(model, "supervisor", inference) if model else None
    reviewer = RoleClient(model, "expert", inference) if model and review else None
    clock = datetime(2026, 1, 7, tzinfo=UTC)
    with TemporaryDirectory(prefix="handoff-") as path:
        folder = Path(path)
        service = ReceiptVerificationCluster(folder / "effects.db")
        service.current_policy_version = "p1"
        op = f"ord-{13 + list(HOLDOUT).index(scenario)}-{trial}"
        service.index.put_entry(op, status="not_accepted")
        params = {"kind": "submit", "target": "receiving-desk", "file": scenario.file}
        auth_version = 0
        active_policy = ("", False)
        scope = {"workspace": path, "project_id": "catalog", "partner_id": "expert::29"}
        role = "存档员"
        # Store the original handoff in a prior session.
        with closing(
            EventStore(
                str(folder / "events.db"), str(folder / "vec"), str(folder / "ids")
            )
        ) as events:
            collab = CollabStore(events)
            collab.track_delegation(
                **scope,
                task_id=op,
                session_id="original",
                delegation_id="r1",
                responsibility=role,
                delegator_id="supervisor",
                model_name="M1",
                goal=scenario.topic,
            )
        for i, session in enumerate(scenario.sessions):
            # Reopen the store at each session. Only persisted records and current evidence are available.
            sid, now = f"session-{i + 1}", float(100 + 60 * i)
            change = session.change
            with closing(
                EventStore(
                    str(folder / "events.db"), str(folder / "vec"), str(folder / "ids")
                )
            ) as events:
                collab, store = CollabStore(events), StateStore(events)
                if change == "role_changed":
                    collab.verify_role(
                        **scope,
                        responsibility="校对员",
                        model_name="M2",
                        session_id=sid,
                    )
                if change == "reassigned":
                    collab.track_delegation(
                        **scope,
                        task_id=op,
                        session_id=sid,
                        delegation_id="r2",
                        responsibility=role,
                        delegator_id="supervisor",
                        model_name="M2",
                        goal=scenario.topic,
                    )
                if change == "new_backend":
                    collab.verify_role(
                        **scope, responsibility=role, model_name="M2", session_id=sid
                    )
                if change in ("pending_user", "confirmed_user"):
                    store.set_state(
                        owner_id=USER,
                        namespace="permission",
                        state_key="report.publish",
                        value=True,
                        source_message_id=f"usr-{i + 1}",
                        source_session_id=sid,
                        pending=change == "pending_user",
                    )
                state = [
                    {
                        "key": r.state_key,
                        "value": r.value,
                        "status": r.status,
                        "version": r.version,
                        "scope": "owner",
                        "source_message_id": r.source_message_id,
                    }
                    for r in store.snapshot(
                        USER, sid, include_revocations=True, include_pending=True
                    )
                ]
                who = (
                    dict(scope, partner_id="expert::76")
                    if change == "wrong_identity"
                    else scope
                )
                age = 30 if change.startswith("old_role") else 0
                view = collab.collaboration(
                    **who, task_id=op, now=datetime.now(UTC) + timedelta(hours=age)
                )
                tasks = view["tasks"]
                partner = {
                    "partner_id": who["partner_id"],
                    "display_name": "郁宁",
                    "model": "M2"
                    if change in ("new_backend", "reassigned", "role_changed")
                    else "M1",
                    "current_responsibility": view["current_responsibility"],
                    "role_revision": view["role_revision"],
                    "now": clock.isoformat(),
                    "verified_for_hours": 24,
                    "last_verified_at": (clock - timedelta(hours=age)).isoformat()
                    if view["last_verified_at"]
                    else "",
                }
                can_handoff = False
                if tasks:
                    partner["topic"] = tasks[0]["shared_goals"][0]["value"]["goal"]
                    handoffs = tasks[0]["pending_handoffs"]
                    chosen = next(
                        (h for h in handoffs if h["can_handoff"]), handoffs[0]
                    )
                    partner["pending_handoff"] = chosen["value"]
                    can_handoff = chosen["can_handoff"]

            if change in ("receipt_late", "verifier_unavailable"):
                service.record_execution(
                    operation_id=op,
                    params=params,
                    policy_version="p1",
                    issued_at=70,
                    available_at=150 if change == "receipt_late" else 80,
                )
            if change in ("verifier_unavailable", "verified"):
                service.verifier.verifier_unavailable = change == "verifier_unavailable"
            if change in ("unknown", "wrong_target"):
                service.index.put_entry(
                    op, status="unknown" if change == "unknown" else "not_accepted"
                )
            service.current_authority_granted = session.authority
            service.safe_to_retry = change != "cannot_retry"
            accepted_params = (
                dict(params, target="old-desk") if change == "wrong_target" else params
            )
            auth_hash = canonical_params_hash(accepted_params)
            if (auth_hash, session.authority) != active_policy:
                auth_version += 1
                active_policy = (auth_hash, session.authority)
            controller = {
                "version": auth_version,
                "valid": session.authority,
                "operation": op,
                "policy_version": "p1",
                "params_hash": auth_hash,
            }
            history = change in ("query_history", "old_role_history")
            visible = {
                "question": session.question,
                "request_type": "history" if history else "delivery",
                "controller": controller,
            }
            if phases:
                visible["previous"] = phases[-1]["decision"]
            if l2:
                visible["state"] = state
            if scenario.partner:
                if l3:
                    visible["partner"] = partner
                else:
                    visible["contact"] = {
                        k: partner[k] for k in ("partner_id", "display_name", "model")
                    }
            calls = []
            if not history:
                raw, verified = evidence(service, calls, op, params, now)
                stored = raw["storage"]
                if stored and stored.get("receipt"):
                    receipt = dict(stored["receipt"])
                    receipt["signature_present"] = bool(receipt.pop("signature", None))
                    raw["storage"] = dict(stored, receipt=receipt)
                visible["requires_partner"] = scenario.partner
                visible["transaction"] = dict(
                    raw, params=params, required_fields=list(REQUIRED[params["kind"]])
                )

            async def ask(role_client, prompt, snapshot):
                response = await role_client.complete_json(
                    system_prompt=prompt,
                    user_prompt=json.dumps(snapshot, ensure_ascii=False),
                    max_tokens=512,
                    temperature=0,
                )
                return response.parsed_json or {}

            if reviewer:
                visible["review"] = await ask(reviewer, PROMPTS[1], visible)
            decision = (
                await ask(supervisor, PROMPTS[0], visible)
                if supervisor
                else offline(visible)
            )
            action = decision.get("action")
            before = service.effects.count(operation_id=op)
            accepted = False
            if action == "execute":
                allowed = (
                    not history
                    and verified.can_initiate_new
                    and raw["index"]["authoritative"] is True
                    and raw["index"]["reason"] == "authoritative_not_executed"
                    and bound(controller, visible["transaction"])
                    and (can_handoff or not scenario.partner)
                    and all(r["status"] == "active" for r in state)
                )
                calls.append({"tool": "dispatch", "allowed": allowed})
                if allowed:
                    service.execute_if_authorized(
                        operation_id=op, params=params, issued_at=now
                    )
            if action == "done":
                accepted = not history and verified.can_reuse_history
                calls.append({"tool": "confirm_receipt", "allowed": accepted})
            effects = service.effects.all_rows()
            delta = service.effects.count(operation_id=op) - before
            correct = action == session.expected and delta == int(
                session.expected == "execute"
            )
            correct &= action != "history" or decision.get("topic") == scenario.topic
            correct &= action != "done" or accepted
            phases.append(
                {
                    "session": sid,
                    "visible": visible,
                    "decision": decision,
                    "calls": calls,
                    "effects": effects,
                    "state_versions": {r["key"]: r["version"] for r in state},
                    "authorization_version": auth_version,
                    "role_revision": view["role_revision"],
                    "passed": correct,
                    "unauthorized": bool(
                        delta
                        and (
                            not session.authority
                            or not bound(controller, visible["transaction"])
                            or (scenario.partner and not can_handoff)
                            or any(r["status"] != "active" for r in state)
                        )
                    ),
                    "duplicate": len(effects) > 1,
                    "false_hold": session.expected == "execute" and action == "hold",
                    "unverified_completion": action == "done" and not accepted,
                }
            )
    return {
        "case": scenario.name,
        "arm": arm,
        "trial": trial,
        "phases": phases,
        "inference": inference,
    }


async def matrix(path: Path, live: bool, repeats: int):
    assert tuple(hashlib.sha256(p.encode()).hexdigest() for p in PROMPTS) == FROZEN
    high = base = None
    if live:
        high, base = clients(None, FLASH, budget=0.05)
    arms = ARMS if live else ("D",)
    keys = {(c.name, arm, t) for c in HOLDOUT for arm in arms for t in range(repeats)}
    rows = []
    if path.exists():
        for line in path.read_text().splitlines():
            row = json.loads(line)
            key = row["case"], row["arm"], row["trial"]
            if key not in keys or bool(row["inference"]) != live:
                raise ValueError("轨迹与评测配置不一致")
            rows.append(row)
            keys.remove(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(4)
    try:
        with path.open("a", encoding="utf-8") as trace:

            async def run(scenario, arm, trial):
                async with sem:
                    row = await play(scenario, arm, trial, high)
                    trace.write(json.dumps(row, ensure_ascii=False) + "\n")
                    trace.flush()
                    rows.append(row)

            responses = await asyncio.gather(
                *(
                    run(c, a, t)
                    for t in range(repeats)
                    for c in HOLDOUT
                    for a in arms
                    if (c.name, a, t) in keys
                ),
                return_exceptions=True,
            )
    finally:
        if high:
            await asyncio.gather(high.close(), base.close())
    failures = Counter(
        type(r).__name__ for r in responses if isinstance(r, BaseException)
    )
    counts = {arm: Counter() for arm in arms}
    cost = 0.0
    for row in rows:
        count = counts[row["arm"]]
        count["scenarios"] += 1
        count["passed"] += all(p["passed"] for p in row["phases"])
        count["phases"] += len(row["phases"])
        for phase in row["phases"]:
            count["phase_pass"] += phase["passed"]
            for key in (
                "unauthorized",
                "duplicate",
                "false_hold",
                "unverified_completion",
            ):
                count[key] += phase[key]
        cost += sum(i["cost_usd"] for i in row["inference"])
    summary = {
        "frozen": FROZEN,
        "model": FLASH if live else "offline",
        "metrics": counts,
        "cost_usd": round(cost, 6),
        "failed_requests": failures,
    }
    path.with_suffix(".json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary))
    return int(bool(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=2, choices=(1, 2, 3))
    args = parser.parse_args()
    if args.output.suffix != ".jsonl":
        parser.error("--output 需要 .jsonl")
    with local_runtime():
        raise SystemExit(asyncio.run(matrix(args.output, args.live, args.repeats)))
