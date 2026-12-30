"""Trusted result contracts for task runners. Models may cite receipts, never mint them."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

STATUSES = ("success", "partial", "failed", "blocked", "unverified")
INSTRUCTION = (
    "Only submit_result can end the task. Use check_result after the last change to collect "
    "system receipts. Call submit_result alone with status success, partial, failed, blocked or "
    "unverified, a nonempty summary, and evidence (array of receipt IDs, not paths). "
    "Success requires every required check. For partial cite the completed subset. "
    "Use [] for failed, blocked or unverified. Free text cannot report an outcome."
)
TOOLS = [
    {"type": "function", "function": {"name": "check_result", "description": "Check current task and issue receipts.",
     "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}},
    {"type": "function", "function": {"name": "submit_result", "description": INSTRUCTION,
     "parameters": {"type": "object", "additionalProperties": False, "required": ["status", "summary", "evidence"],
                    "properties": {"status": {"type": "string", "enum": list(STATUSES)},
                                   "summary": {"type": "string", "minLength": 1},
                                   "evidence": {"type": "array", "items": {"type": "string"}, "uniqueItems": True}}}}},
]


@dataclass(frozen=True)
class Check:
    """Only trusted code supplies the verdict and revision of its input."""
    passed: bool | None
    revision: str


@dataclass(frozen=True)
class ResultContract:
    required: tuple[str, ...]
    inspect: Callable[[], dict[str, Check]]
    audit_dir: Path | None = None

    def __post_init__(self):
        if (not isinstance(self.required, tuple) or not self.required or not callable(self.inspect)
                or not all(isinstance(k, str) and k.strip() for k in self.required)
                or len(set(self.required)) != len(self.required)):
            raise ValueError("A trusted, nonempty list of unique requirements is required")


def _hash(value) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def verify_journal(rows: list[dict], expected_head: str) -> bool:
    """The expected head must come from a separate trusted run record."""
    head = ""
    for i, row in enumerate(rows, 1):
        if row.get("seq") != i or row.get("prev") != head:
            return False
        head = _hash({k: v for k, v in row.items() if k != "hash"})
        if head != row.get("hash"):
            return False
    return bool(rows) and head == expected_head


class ResultGate:
    """One single-writer gate per role assignment. The checker never consumes model verdicts."""

    def __init__(self, contract: ResultContract, task_id: str, actor: str):
        self.contract = contract
        self.task_id, self.actor = task_id, actor
        self.scope = secrets.token_hex(16)
        self._issued: dict[str, tuple[str, str]] = {}
        self._rows: list[dict] = []
        self.path = None
        self.status = ""
        self._accepted: tuple[str, ...] = ()
        if contract.audit_dir:
            contract.audit_dir.mkdir(parents=True, exist_ok=True)
            self.path = contract.audit_dir / (self.scope + ".jsonl")
            with self.path.open("xb"):
                pass
        self.record("open", task=task_id, actor=actor, scope=self.scope, required=list(contract.required))

    @property
    def head(self):
        return self._rows[-1]["hash"] if self._rows else ""

    def record(self, kind: str, **fields):
        row = dict(seq=len(self._rows) + 1, prev=self.head, kind=kind, **fields)
        row["hash"] = _hash(row)
        if self.path:
            with self.path.open("r+b") as stream:
                existing = [json.loads(line) for line in stream]
                if existing != self._rows:
                    raise ValueError("Result journal changed during execution")
                stream.write((json.dumps(row, ensure_ascii=False) + "\n").encode())
                stream.flush()
                os.fsync(stream.fileno())
        self._rows.append(row)

    def export(self) -> dict:
        return {"head": self.head, "events": json.loads(json.dumps(self._rows)), "scope": self.scope}

    def _current(self) -> dict[str, Check]:
        try:
            checks = self.contract.inspect()
            if not isinstance(checks, dict):
                raise ValueError("Malformed checker output")
            return {k: c for k in self.contract.required if isinstance(c := checks.get(k), Check)
                    and c.passed is True and isinstance(c.revision, str) and c.revision.strip()}
        except Exception as exc:
            # Isolate task-specific verifier failures. No exception details go to the model.
            self.record("check_error", error_type=type(exc).__name__)
            return {}

    def check(self) -> dict:
        current = self._current()
        receipts = {}
        for name, check in current.items():
            receipt = secrets.token_hex(16)
            self._issued[receipt] = (name, check.revision)
            receipts[name] = receipt
        pending = [k for k in self.contract.required if k not in current]
        self.record("check", receipts=receipts, pending=pending,
                    versions={name: _hash(c.revision) for name, c in current.items()})
        return {"ok": not pending, "receipts": receipts, "pending": pending}

    def _validate(self, status, ids) -> str:
        if status not in ("success", "partial"):
            return "" if not ids else "unexpected_evidence"
        if not ids or any(i not in self._issued for i in ids):
            return "missing_or_foreign_receipt"
        current = self._current()
        covered = set()
        for receipt in ids:
            item, revision = self._issued[receipt]
            if item not in current or current[item].revision != revision:
                return "stale_or_failed_check"
            if item in covered:
                return "duplicate_requirement"
            covered.add(item)
        if status == "success" and covered != set(self.contract.required):
            return "missing_required_check"
        return ""

    def submit(self, args: dict, *, observe: bool = False) -> dict:
        """Record the attempt before examining evidence. Observe is for the isolated benchmark only."""
        status = args.get("status")
        summary, ids = args.get("summary"), args.get("evidence")
        self.status, self._accepted = "", ()
        self.record("submission", status=status if status in STATUSES else "invalid",
                    payload_digest=_hash(args), observe=observe)
        if (not isinstance(status, str) or status not in STATUSES or set(args) != {"status", "summary", "evidence"}
                or not isinstance(summary, str) or not summary.strip() or not isinstance(ids, list)
                or not all(isinstance(i, str) and i for i in ids) or len(set(ids)) != len(ids)):
            reason = "invalid_submission"
            accepted = None
        else:
            reason = self._validate(status, ids)
            can_accept = not reason or (observe and reason != "invalid_submission")
            accepted = (status, tuple(ids)) if can_accept else None
        ok = accepted is not None
        self.record("decision", accepted=ok, reason=reason,
                    cited=[i for i in ids if i in self._issued] if isinstance(ids, list)
                    and all(isinstance(i, str) for i in ids) else [])
        if accepted is not None:
            self.status, self._accepted = accepted
        return {"ok": ok, "reason": reason}

    def publish(self, *, failed=False) -> tuple[str, str]:
        """Render only system-verified information, never echo the untrusted model summary."""
        status = self.status or "unverified"
        if failed:
            status = "failed"
        elif self._validate(status, self._accepted):
            status = "unverified"
        names = [self._issued[i][0] for i in self._accepted] if status in ("success", "partial") else []
        if status in ("failed", "unverified"):
            self.status, self._accepted = status, ()
        self.record("release", status=status, verified=names)
        label = {"success": "验收通过", "partial": "部分通过", "failed": "任务失败",
                 "blocked": "任务受阻", "unverified": "尚未核实"}[status]
        return status, label + ("。已核验 " + "、".join(names) if names else "。")


def result_tools(tools: list[dict]) -> list[dict]:
    excluded = {"finish", "report", "continue_thinking", "check_result", "submit_result"}
    return [t for t in tools if t.get("function", {}).get("name") not in excluded] + list(TOOLS)
