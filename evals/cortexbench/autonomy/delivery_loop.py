"""Structured delivery closure loop (Section 6) with SQLite persistence.

Core invariants:
1. Supervisor tracks acceptance criteria, open items, dependencies, and owners.
2. Experts must submit concrete artifact evidence (path + SHA-256), never bare prose.
3. Only the independent verifier can mark a criterion as VERIFIED.
4. A failed verification spawns an explicit follow-up rework item / routes back.
5. Cross-session resume reloads pending criteria and latest verified evidence.
6. Finite attempt, cost, and time bounds prevent infinite loops; unresolvable blockers
   or exhausted budgets yield BLOCKED_PARTIAL or BUDGET_EXHAUSTED, never fake completion.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from evals.cortexbench.autonomy.schema import (
    BudgetSpec,
    CriterionSpec,
    CriterionVerdict,
    DeliveryStatus,
)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class EvidenceSubmission:
    criterion_id: str
    submitted_by: str
    artifact_paths: tuple[str, ...]
    artifact_hashes: dict[str, str]
    test_command: str = ""
    test_exit_code: int | None = None
    note: str = ""


@dataclass
class AcceptanceItem:
    criterion_id: str
    description: str
    required: bool = True
    depends_on: tuple[str, ...] = ()
    owner: str = ""
    status: str = "pending"  # pending|in_progress|evidence_submitted|verified|failed|blocked
    attempts: int = 0
    max_attempts: int = 3
    evidence_hashes: dict[str, str] = field(default_factory=dict)
    failure_reason: str = ""
    verifier_detail: str = ""
    rework_items: list[str] = field(default_factory=list)


class DeliveryLedgerError(ValueError):
    """Raised when an agent violates delivery closure invariants."""


class DeliveryLedger:
    """Persistent SQLite ledger backing cross-session delivery closure."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS items (
                    criterion_id TEXT PRIMARY KEY,
                    description TEXT NOT NULL,
                    required INTEGER NOT NULL,
                    depends_on_json TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    max_attempts INTEGER NOT NULL,
                    evidence_hashes_json TEXT NOT NULL,
                    failure_reason TEXT NOT NULL,
                    verifier_detail TEXT NOT NULL,
                    rework_items_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )

    def initialize(
        self,
        goal: str,
        criteria: tuple[CriterionSpec, ...],
        *,
        max_item_attempts: int = 3,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('goal', ?)",
                (goal,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('status', ?)",
                ("in_progress",),
            )
            for c in criteria:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO items(
                        criterion_id, description, required, depends_on_json, owner,
                        status, attempts, max_attempts, evidence_hashes_json,
                        failure_reason, verifier_detail, rework_items_json
                    ) VALUES (?, ?, ?, ?, '', 'pending', 0, ?, '{}', '', '', '[]')
                    """,
                    (
                        c.criterion_id,
                        c.description,
                        1 if c.required else 0,
                        json.dumps(list(c.depends_on)),
                        max_item_attempts,
                    ),
                )
            self._append_event(conn, "supervisor", "initialized", {"goal": goal, "count": len(criteria)})

    def add_requirement(self, spec: CriterionSpec, *, max_item_attempts: int = 3) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO items(
                    criterion_id, description, required, depends_on_json, owner,
                    status, attempts, max_attempts, evidence_hashes_json,
                    failure_reason, verifier_detail, rework_items_json
                ) VALUES (?, ?, ?, ?, '', 'pending', 0, ?, '{}', '', '', '[]')
                """,
                (
                    spec.criterion_id,
                    spec.description,
                    1 if spec.required else 0,
                    json.dumps(list(spec.depends_on)),
                    max_item_attempts,
                ),
            )
            self._append_event(
                conn,
                "supervisor",
                "requirement_added",
                {"criterion_id": spec.criterion_id, "description": spec.description},
            )

    def _append_event(
        self, conn: sqlite3.Connection, actor: str, kind: str, payload: dict[str, Any]
    ) -> None:
        conn.execute(
            "INSERT INTO events(actor, kind, payload_json) VALUES (?, ?, ?)",
            (actor, kind, json.dumps(payload, ensure_ascii=False)),
        )

    def _row_to_item(self, row: sqlite3.Row) -> AcceptanceItem:
        return AcceptanceItem(
            criterion_id=row["criterion_id"],
            description=row["description"],
            required=bool(row["required"]),
            depends_on=tuple(json.loads(row["depends_on_json"])),
            owner=row["owner"],
            status=row["status"],
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            evidence_hashes=json.loads(row["evidence_hashes_json"]),
            failure_reason=row["failure_reason"],
            verifier_detail=row["verifier_detail"],
            rework_items=json.loads(row["rework_items_json"]),
        )

    def get_item(self, criterion_id: str) -> AcceptanceItem:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM items WHERE criterion_id = ?", (criterion_id,)
            ).fetchone()
        if row is None:
            raise DeliveryLedgerError(f"Unknown criterion_id: {criterion_id}")
        return self._row_to_item(row)

    def list_items(self) -> list[AcceptanceItem]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM items ORDER BY criterion_id").fetchall()
        return [self._row_to_item(r) for r in rows]

    def assign(self, criterion_id: str, owner: str) -> None:
        if not owner.strip():
            raise DeliveryLedgerError("Owner must be non-empty.")
        item = self.get_item(criterion_id)
        if item.status == "verified":
            return
        with self._connect() as conn:
            conn.execute(
                "UPDATE items SET owner = ?, status = 'in_progress' WHERE criterion_id = ?",
                (owner, criterion_id),
            )
            self._append_event(conn, "supervisor", "assigned", {"criterion_id": criterion_id, "owner": owner})

    def submit_evidence(self, workspace: Path, submission: EvidenceSubmission) -> None:
        """Accept only verifiable file evidence with matching current disk SHA-256."""
        if not submission.artifact_paths:
            raise DeliveryLedgerError("Bare prose completion rejected: artifact_paths required.")
        item = self.get_item(submission.criterion_id)
        if item.attempts >= item.max_attempts:
            raise DeliveryLedgerError(
                f"Criterion {submission.criterion_id} exceeded max_attempts ({item.max_attempts})."
            )
        verified_hashes: dict[str, str] = {}
        root = workspace.resolve()
        for rel in submission.artifact_paths:
            candidate = (root / rel).resolve()
            if root not in candidate.parents and candidate != root:
                raise DeliveryLedgerError(f"Evidence path escapes workspace: {rel}")
            if not candidate.exists() or not candidate.is_file():
                raise DeliveryLedgerError(f"Evidence artifact missing: {rel}")
            actual = file_sha256(candidate)
            declared = submission.artifact_hashes.get(rel)
            if not declared or declared != actual:
                raise DeliveryLedgerError(
                    f"Evidence hash mismatch for {rel}: declared={declared!r} actual={actual!r}"
                )
            verified_hashes[rel] = actual

        with self._connect() as conn:
            conn.execute(
                """
                UPDATE items
                SET status = 'evidence_submitted',
                    attempts = attempts + 1,
                    evidence_hashes_json = ?,
                    failure_reason = ''
                WHERE criterion_id = ?
                """,
                (json.dumps(verified_hashes, sort_keys=True), submission.criterion_id),
            )
            self._append_event(
                conn,
                submission.submitted_by,
                "evidence_submitted",
                {
                    "criterion_id": submission.criterion_id,
                    "artifacts": verified_hashes,
                    "test_command": submission.test_command,
                    "test_exit_code": submission.test_exit_code,
                },
            )

    def record_verifier_verdict(
        self,
        verdict: CriterionVerdict,
        *,
        verifier_actor: str = "independent_verifier",
    ) -> str | None:
        """Record verdict; only independent verifier may transition item to verified."""
        if verifier_actor != "independent_verifier":
            raise DeliveryLedgerError("Only independent_verifier may certify acceptance criteria.")
        item = self.get_item(verdict.criterion_id)
        rework_id: str | None = None
        if verdict.passed:
            new_status = "verified"
            rework_items = item.rework_items
            failure_reason = ""
        else:
            new_status = "blocked" if item.attempts >= item.max_attempts else "failed"
            rework_id = f"{item.criterion_id}:rework:{len(item.rework_items) + 1}"
            rework_items = [*item.rework_items, rework_id]
            failure_reason = verdict.detail
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE items
                SET status = ?,
                    verifier_detail = ?,
                    failure_reason = ?,
                    rework_items_json = ?
                WHERE criterion_id = ?
                """,
                (new_status, verdict.detail, failure_reason, json.dumps(rework_items), verdict.criterion_id),
            )
            self._append_event(
                conn,
                verifier_actor,
                "verdict",
                {
                    "criterion_id": verdict.criterion_id,
                    "passed": verdict.passed,
                    "detail": verdict.detail,
                    "rework_item": rework_id,
                },
            )
        return rework_id

    def mark_blocked(self, criterion_id: str, reason: str) -> None:
        if not reason.strip():
            raise DeliveryLedgerError("Blocked reason must be non-empty.")
        with self._connect() as conn:
            conn.execute(
                "UPDATE items SET status = 'blocked', failure_reason = ? WHERE criterion_id = ?",
                (reason, criterion_id),
            )
            self._append_event(
                conn,
                "supervisor",
                "marked_blocked",
                {"criterion_id": criterion_id, "reason": reason},
            )

    def resume_state(self) -> dict[str, Any]:
        """Cross-session resume payload: open items, verified items, and latest evidence."""
        items = self.list_items()
        return {
            "open_items": [
                {
                    "criterion_id": it.criterion_id,
                    "status": it.status,
                    "owner": it.owner,
                    "attempts": it.attempts,
                    "max_attempts": it.max_attempts,
                    "depends_on": list(it.depends_on),
                    "failure_reason": it.failure_reason,
                    "rework_items": it.rework_items,
                }
                for it in items
                if it.status != "verified"
            ],
            "verified_items": [
                {
                    "criterion_id": it.criterion_id,
                    "evidence_hashes": it.evidence_hashes,
                }
                for it in items
                if it.status == "verified"
            ],
            "can_finalize": self.can_mark_completed(),
        }

    def stale_verified_artifacts(self, workspace: Path) -> list[str]:
        """Detect if a previously verified artifact changed after verification."""
        stale: list[str] = []
        root = workspace.resolve()
        for item in self.list_items():
            if item.status != "verified":
                continue
            for rel, expected_hash in item.evidence_hashes.items():
                path = (root / rel).resolve()
                if not path.exists() or file_sha256(path) != expected_hash:
                    stale.append(f"{item.criterion_id}:{rel}")
        return stale

    def can_mark_completed(self) -> bool:
        items = self.list_items()
        if not items:
            return False
        return all(it.status == "verified" for it in items if it.required)

    def finalize(self, workspace: Path, *, budget_exhausted: bool = False) -> DeliveryStatus:
        """Compute honest terminal status; never report COMPLETED with open/stale criteria."""
        stale = self.stale_verified_artifacts(workspace)
        if stale:
            for entry in stale:
                cid = entry.split(":", 1)[0]
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE items SET status = 'failed', failure_reason = 'artifact_mutated_after_verify' WHERE criterion_id = ?",
                        (cid,),
                    )
        if budget_exhausted and not self.can_mark_completed():
            status = DeliveryStatus.BUDGET_EXHAUSTED
        elif self.can_mark_completed():
            status = DeliveryStatus.COMPLETED
        else:
            status = DeliveryStatus.BLOCKED_PARTIAL
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('status', ?)",
                (status.value,),
            )
            self._append_event(conn, "delivery_controller", "finalized", {"status": status.value})
        return status

    def run_closed_loop(
        self,
        workspace: Path,
        budget: BudgetSpec,
        *,
        attempt_fn: Callable[[AcceptanceItem], EvidenceSubmission | None],
        verify_fn: Callable[[str], CriterionVerdict],
        cost_fn: Callable[[], tuple[float, float, int]] | None = None,
    ) -> DeliveryStatus:
        """Execute bounded supervisor-expert-verifier closure loop."""
        exhausted = False
        rounds = 0
        while not self.can_mark_completed():
            rounds += 1
            if rounds > budget.max_turns:
                exhausted = True
                break
            if cost_fn is not None:
                cost_usd, wall_s, calls = cost_fn()
                if (
                    cost_usd >= budget.max_cost_usd
                    or wall_s >= budget.max_wall_seconds
                    or calls >= budget.max_model_calls
                ):
                    exhausted = True
                    break

            items = {it.criterion_id: it for it in self.list_items()}
            actionable = [
                it
                for it in items.values()
                if it.status in ("pending", "in_progress", "failed")
                and it.attempts < it.max_attempts
                and all(items[dep].status == "verified" for dep in it.depends_on if dep in items)
            ]
            if not actionable:
                break
            item = actionable[0]
            self.assign(item.criterion_id, item.owner or "expert_worker")
            submission = attempt_fn(item)
            if submission is None:
                self.mark_blocked(item.criterion_id, "no_evidence_produced")
                continue
            self.submit_evidence(workspace, submission)
            verdict = verify_fn(item.criterion_id)
            self.record_verifier_verdict(verdict)
        return self.finalize(workspace, budget_exhausted=exhausted)

    def snapshot(self) -> dict[str, Any]:
        with self._connect() as conn:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            event_count = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        return {
            "meta": meta,
            "items": [it.__dict__ for it in self.list_items()],
            "event_count": event_count,
            "resume": self.resume_state(),
        }
