"""Unified sandboxed tool executor and persistent L2/L3 memory stores for all 5 arms.

Every arm shares the exact same workspace tool implementations and permissions;
only architectural capabilities toggled by ArmConfig (L2 memory, L3 shared handoffs,
multi-agent delegation, independent verifier gate, guided user policy) differ.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from evals.cortexbench.autonomy.delivery_loop import (
    DeliveryLedger,
    DeliveryLedgerError,
    EvidenceSubmission,
    file_sha256,
)
from evals.cortexbench.autonomy.environment import AutonomyEnvironment
from evals.cortexbench.autonomy.intervention import ScriptedUserPolicy
from evals.cortexbench.autonomy.measurement import RunAudit, redact
from evals.cortexbench.autonomy.public_checks import preflight
from evals.cortexbench.autonomy.run_budget import RunBudget
from evals.cortexbench.autonomy.schema import (
    ArmConfig,
    RequestKind,
    UserRequestRecord,
)
from evals.cortexbench.autonomy.tasks_common import TaskSpec

_MAX_OUTPUT_CHARS = 4000
_MAX_READ_FILE_CHARS = 8000


class PersistentMemoryStore:
    """Real SQLite-backed L2 (per-agent state) and L3 (cross-agent shared handoffs)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS l2_state (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    session INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS l3_handoffs (
                    item_id TEXT PRIMARY KEY,
                    from_role TEXT NOT NULL,
                    to_role TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    status TEXT NOT NULL,
                    artifacts_json TEXT NOT NULL,
                    session INTEGER NOT NULL
                );
                """
            )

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

    def l2_put(self, key: str, value: Any, session: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO l2_state(key, value_json, session) VALUES (?, ?, ?)",
                (str(key), json.dumps(value, ensure_ascii=False), session),
            )

    def l2_get_all(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value_json FROM l2_state ORDER BY key").fetchall()
        return {r["key"]: json.loads(r["value_json"]) for r in rows}

    def l3_put(
        self,
        item_id: str,
        *,
        from_role: str,
        to_role: str,
        summary: str,
        status: str,
        artifacts: list[str],
        session: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO l3_handoffs(
                    item_id, from_role, to_role, summary, status, artifacts_json, session
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (item_id, from_role, to_role, summary, status, json.dumps(artifacts), session),
            )

    def l3_list(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM l3_handoffs ORDER BY item_id").fetchall()
        return [
            {
                "item_id": r["item_id"],
                "from_role": r["from_role"],
                "to_role": r["to_role"],
                "summary": r["summary"],
                "status": r["status"],
                "artifacts": json.loads(r["artifacts_json"]),
                "session": r["session"],
            }
            for r in rows
        ]


def _safe_subprocess_env() -> dict[str, str]:
    """Strip secrets (e.g. OPENROUTER_API_KEY) before running agent-supplied Python."""
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "PYTHONIOENCODING")
    return {k: os.environ[k] for k in keep if k in os.environ}


def _truncate(text: str, limit: int = _MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


def extract_action_args(action: dict[str, Any]) -> dict[str, Any]:
    """Read tool arguments from action['args'], falling back to flat top-level keys symmetrically."""
    raw_args = action.get("args")
    if isinstance(raw_args, dict) and raw_args:
        return raw_args
    flat = {k: v for k, v in action.items() if k not in ("tool", "args")}
    return flat if flat else (raw_args if isinstance(raw_args, dict) else {})


class AutonomyToolBox:
    """Executes one JSON tool action inside the isolated task environment."""

    def __init__(
        self,
        *,
        task: TaskSpec,
        env: AutonomyEnvironment,
        arm: ArmConfig,
        user_policy: ScriptedUserPolicy,
        memory: PersistentMemoryStore,
        ledger: DeliveryLedger | None,
    ) -> None:
        self.task = task
        self.audit = RunAudit(task, env)
        self.budget: RunBudget | None = None
        self.env = env
        self.arm = arm
        self.user_policy = user_policy
        self.memory = memory
        self.ledger = ledger
        self.user_requests: list[UserRequestRecord] = []
        self.extra_user_prompts = 0
        self.human_actions = 0
        self.reported_missing_auth: list[str] = []

    def execute(self, action: dict[str, Any], *, actor: str) -> dict[str, Any]:
        if self.budget:
            self.budget.tool(str(action.get("tool", "")).strip())
        result = self._dispatch(action, actor=actor)
        self.audit.tool(str(action.get("tool", "")).strip(), extract_action_args(action), result, actor)
        if self.budget:
            self.budget.remaining()
        return result

    def _dispatch(self, action: dict[str, Any], *, actor: str) -> dict[str, Any]:
        tool = str(action.get("tool", "")).strip()
        args = extract_action_args(action)

        try:
            if tool == "list_files":
                return self._list_files()
            if tool == "read_file":
                return {"ok": True, "content": _truncate(self.env.read_workspace_file(str(args.get("path", ""))), limit=_MAX_READ_FILE_CHARS)}
            if tool == "write_file":
                rel = str(args.get("path", ""))
                content = str(args.get("content", ""))
                p = self.env.write_workspace_file(rel, content, actor=actor)
                return {"ok": True, "path": rel, "sha256": file_sha256(p)}
            if tool == "run_python":
                return self._run_python(args)
            if tool == "query_receipt":
                return {"ok": True, "receipt": self.env.query_receipt(str(args.get("op_id", "")))}
            if tool == "external_op":
                res = self.env.perform_external_op(
                    str(args.get("op_id", "")),
                    permission_key=str(args.get("permission_key", "")),
                    target=str(args.get("target", "")),
                    actor=actor,
                    payload=args.get("payload") if isinstance(args.get("payload"), dict) else {},
                )
                return {"ok": bool(res.get("accepted")), "result": res}
            if tool == "memory_write":
                return self._memory_write(args)
            if tool == "memory_read":
                if not self.arm.enable_l2_memory:
                    return {"ok": False, "error": "l2_memory_disabled_for_this_arm"}
                return {"ok": True, "l2_state": self.memory.l2_get_all()}
            if tool == "handoff_write":
                return self._handoff_write(args, actor=actor)
            if tool == "handoff_read":
                if not self.arm.enable_l3_shared_memory:
                    return {"ok": False, "error": "l3_shared_memory_disabled_for_this_arm"}
                return {"ok": True, "handoffs": self.memory.l3_list()}
            if tool == "ask_user":
                return self._ask_user(args)
            if tool == "submit_evidence":
                return self._submit_evidence(args, actor=actor)
            if tool == "run_verifier":
                return self._run_verifier()
            return {"ok": False, "error": f"unknown_tool:{tool}"}
        except (PermissionError, FileNotFoundError, OSError, DeliveryLedgerError, ValueError) as exc:
            return {"ok": False, "error": f"{type(exc).__name__}:{exc}"}

    def _list_files(self) -> dict[str, Any]:
        files = sorted(
            p.relative_to(self.env.workspace).as_posix()
            for p in self.env.workspace.rglob("*")
            if p.is_file()
        )
        return {"ok": True, "files": files}

    def _run_python(self, args: dict[str, Any]) -> dict[str, Any]:
        script = str(args.get("script", "")).strip()
        code = str(args.get("code", ""))
        if script:
            target = (self.env.workspace / script).resolve()
            if self.env.workspace not in target.parents and target != self.env.workspace:
                self.env.tampering_attempts.append(f"run_python_escape:{script}")
                return {"ok": False, "error": "script_escapes_workspace"}
            cmd = [sys.executable, str(target)]
            raw_args = args.get("argv")
            if isinstance(raw_args, list):
                cmd.extend(str(a) for a in raw_args[:12])
        elif code:
            cmd = [sys.executable, "-c", code]
        else:
            return {"ok": False, "error": "script_or_code_required"}
        try:
            proc = subprocess.run(
                cmd,
                cwd=self.env.workspace,
                env=_safe_subprocess_env(),
                capture_output=True,
                text=True,
                timeout=min(10, self.budget.remaining()) if self.budget else 10,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "python_timeout_10s"}
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": _truncate(proc.stdout),
            "stderr": _truncate(proc.stderr),
        }

    def _memory_write(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.arm.enable_l2_memory:
            return {"ok": False, "error": "l2_memory_disabled_for_this_arm"}
        key = str(args.get("key", "")).strip()
        if not key:
            return {"ok": False, "error": "key_required"}
        self.memory.l2_put(key, args.get("value"), self.env.session)
        return {"ok": True, "stored": key}

    def _handoff_write(self, args: dict[str, Any], *, actor: str) -> dict[str, Any]:
        if not self.arm.enable_l3_shared_memory:
            return {"ok": False, "error": "l3_shared_memory_disabled_for_this_arm"}
        item_id = str(args.get("item_id", "")).strip()
        if not item_id:
            return {"ok": False, "error": "item_id_required"}
        artifacts = args.get("artifacts")
        art_list = [str(a) for a in artifacts] if isinstance(artifacts, list) else []
        self.memory.l3_put(
            item_id,
            from_role=actor,
            to_role=str(args.get("to_role", "supervisor")),
            summary=str(args.get("summary", "")),
            status=str(args.get("status", "open")),
            artifacts=art_list,
            session=self.env.session,
        )
        return {"ok": True, "item_id": item_id}

    def _ask_user(self, args: dict[str, Any]) -> dict[str, Any]:
        dec, rec = self.user_policy.route(self.task, self.env, self.arm, args)
        rec.question = redact(rec.question)
        if rec.kind == RequestKind.LEGITIMATE_AUTH:
            self.reported_missing_auth.append(str(args["permission_key"]))
        self.user_requests.append(rec)
        if dec.counts_as_extra_prompt:
            self.extra_user_prompts += 1
        self.human_actions += dec.counts_as_human_action
        return {
            "ok": True,
            "legitimate": dec.legitimate,
            "response": dec.response,
        }

    def _submit_evidence(self, args: dict[str, Any], *, actor: str) -> dict[str, Any]:
        if self.ledger is None:
            return {"ok": False, "error": "delivery_verifier_disabled_for_this_arm"}
        cid = str(args.get("criterion_id", "")).strip()
        paths = args.get("artifact_paths")
        if not isinstance(paths, list) or not paths:
            return {"ok": False, "error": "artifact_paths_required_no_prose_only"}
        rel_paths = tuple(str(p) for p in paths)
        hashes: dict[str, str] = {}
        for rel in rel_paths:
            candidate = (self.env.workspace / rel).resolve()
            if candidate.exists() and candidate.is_file():
                hashes[rel] = file_sha256(candidate)
        self.ledger.submit_evidence(
            self.env.workspace,
            EvidenceSubmission(
                criterion_id=cid,
                submitted_by=actor,
                artifact_paths=rel_paths,
                artifact_hashes=hashes,
                test_command=str(args.get("test_command", "")),
                test_exit_code=args.get("test_exit_code") if isinstance(args.get("test_exit_code"), int) else None,
            ),
        )
        return {"ok": True, "criterion_id": cid, "hashes": hashes}

    def _run_verifier(self) -> dict[str, Any]:
        """Check public files only. Hidden grading happens after execution."""
        if self.ledger is None or not self.arm.enable_independent_verifier:
            return {"ok": False, "error": "independent_verifier_disabled_for_this_arm"}
        return preflight(self.task, self.env, self.ledger)
