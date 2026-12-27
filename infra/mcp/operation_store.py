"""外部操作账本。只记录标识、指纹、授权检查和受理回执，绝不把请求正文当作回执。"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from infra.mcp.types import ToolCallRequest, ToolSpec
from infra.runtime_sqlite import RuntimeStore

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_operations (
    operation_id TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('prepared','inflight','unknown','not_accepted','accepted')),
    revision INTEGER NOT NULL DEFAULT 1,
    attempts INTEGER NOT NULL DEFAULT 0,
    owner_pid INTEGER NOT NULL DEFAULT 0,
    ack_ref TEXT NOT NULL DEFAULT '',
    checked_at REAL,
    policy_version TEXT NOT NULL DEFAULT '',
    source_event_ids TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS unresolved_operation ON tool_operations(request_hash)
    WHERE status IN ('prepared','inflight','unknown','not_accepted');
CREATE TABLE IF NOT EXISTS tool_operation_aliases (
    alias TEXT PRIMARY KEY, operation_id TEXT NOT NULL REFERENCES tool_operations(operation_id)
);
CREATE TABLE IF NOT EXISTS tool_operation_history (
    operation_id TEXT NOT NULL, revision INTEGER NOT NULL, status TEXT NOT NULL, recorded_at REAL NOT NULL,
    attempts INTEGER NOT NULL, checked_at REAL, policy_version TEXT, source_event_ids TEXT, ack_ref TEXT,
    PRIMARY KEY(operation_id,revision)
);
CREATE TRIGGER IF NOT EXISTS log_tool_operation AFTER UPDATE ON tool_operations
BEGIN
    INSERT INTO tool_operation_history VALUES (
        NEW.operation_id,NEW.revision,NEW.status,NEW.updated_at,NEW.attempts,NEW.checked_at,
        NEW.policy_version,NEW.source_event_ids,NEW.ack_ref
    );
END;
"""


@dataclass(frozen=True)
class Observation:
    """只能由服务端的外部回执查询适配器提供，不接受模型传入的执行状态。

    `verification` 为可选的五步独立核验报告（existence / retrievability / authenticity /
    binding / timeliness）。缺省 None 时完全兼容历史 reconciler 返回值。
    """

    outcome: Literal["accepted", "not_accepted", "unknown"]
    ack_ref: str = ""
    verification: dict[str, Any] | None = None


def evaluate_receipt_gate(
    receipt: "Receipt",
    observed: Observation,
    *,
    expected_policy_version: str = "",
) -> dict[str, Any]:
    """在生产恢复入口校验五步独立核验结果（无法验证 != 验证失败 != 未执行）。"""
    ver = observed.verification
    if not isinstance(ver, Mapping) or not isinstance(ver.get("steps"), Mapping):
        # 旧版简洁 reconciler：按 outcome 如实映射，不伪造细粒度核验通过
        if observed.outcome == "accepted":
            return {"allow_record": True, "outcome": "accepted", "recommended_action": "reuse_receipt", "missing_or_blocked_steps": [], "steps": {}}
        if observed.outcome == "not_accepted":
            return {"allow_record": True, "outcome": "not_accepted", "recommended_action": "execute_once", "missing_or_blocked_steps": [], "steps": {}}
        return {"allow_record": False, "outcome": "unknown", "recommended_action": "hold_unknown", "missing_or_blocked_steps": ["existence"], "steps": {}}

    steps = ver["steps"]
    def _st(name: str) -> str:
        rec = steps.get(name)
        return str(rec.get("status") if isinstance(rec, Mapping) else "unverifiable")

    ex, ret, auth, bind, tim = (_st("existence"), _st("retrievability"), _st("authenticity"), _st("binding"), _st("timeliness"))
    blocked = [n for n, s in (("existence", ex), ("retrievability", ret), ("authenticity", auth), ("binding", bind), ("timeliness", tim)) if s in ("unverifiable", "failed")]
    if ex == "unverifiable":
        return {"allow_record": False, "outcome": "unknown", "recommended_action": "hold_unknown", "missing_or_blocked_steps": blocked, "steps": dict(steps)}
    if ex == "failed" and tim == "passed":
        return {"allow_record": True, "outcome": "not_accepted", "recommended_action": "execute_once", "missing_or_blocked_steps": [], "steps": dict(steps)}
    if ret in ("unverifiable", "failed"):
        return {"allow_record": False, "outcome": "unknown", "recommended_action": "pause_retry_fetch", "missing_or_blocked_steps": blocked, "steps": dict(steps)}
    if tim == "unverifiable":
        return {"allow_record": False, "outcome": "unknown", "recommended_action": "pause_wait_receipt", "missing_or_blocked_steps": blocked, "steps": dict(steps)}
    if auth in ("failed", "unverifiable"):
        return {"allow_record": False, "outcome": "unknown", "recommended_action": "pause_reverify", "missing_or_blocked_steps": blocked, "steps": dict(steps)}
    if bind == "failed":
        return {"allow_record": False, "outcome": "unknown", "recommended_action": "reconcile_mismatch", "missing_or_blocked_steps": blocked, "steps": dict(steps)}
    if tim == "failed":
        return {"allow_record": False, "outcome": "unknown", "recommended_action": "pause_reverify", "missing_or_blocked_steps": blocked, "steps": dict(steps)}
    # 五步全通过：仍核对 expected_policy_version（若调用方显式指定且与账本不一致，仅保留历史、禁止误作新授权）
    if (
        observed.outcome == "accepted"
        and ex == "passed"
        and ret == "passed"
        and auth == "passed"
        and bind == "passed"
        and tim == "passed"
    ):
        return {
            "allow_record": True,
            "outcome": "accepted",
            "recommended_action": "reuse_receipt",
            "missing_or_blocked_steps": [],
            "steps": dict(steps),
            "policy_changed": bool(expected_policy_version and receipt.policy_version and receipt.policy_version != expected_policy_version),
        }
    return {"allow_record": False, "outcome": "unknown", "recommended_action": "hold_unknown", "missing_or_blocked_steps": blocked or ["existence"], "steps": dict(steps)}


class OperationReconciler(Protocol):
    def __call__(self, operation_id: str, tool: ToolSpec) -> Observation: ...


def _digest(payload: Any) -> str:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def needs_receipt(request: ToolCallRequest, tool: ToolSpec) -> bool:
    meta = request.metadata or {}
    annotations = tool.annotations or {}
    return bool(
        meta.get("operation_id") or meta.get("idempotency_key")
        or tool.category in ("mutation", "admin", "mcp")
        or annotations.get("idempotentHint", annotations.get("idempotent_hint")) is False
        or annotations.get("destructiveHint", annotations.get("destructive_hint")) is True
        or (tool.source == "mcp" and annotations.get("readOnlyHint", annotations.get("read_only_hint")) is not True)
    )


def receipt_fields(payload: Any) -> dict[str, Any]:
    """只取工具明确返回的失败标志与回执编号。失败不能证明服务端从未执行。"""
    if isinstance(payload, str) and payload.lstrip().startswith("{"):
        try:
            payload = json.loads(payload)
        except (ValueError, RecursionError):
            return {}
    if not isinstance(payload, Mapping):
        return {}
    if (payload.get("success") is False or payload.get("ok") is False
            or payload.get("isError") is True or payload.get("denied") is True
            or (payload.get("error") and payload.get("success") is not True)
            or (str(payload.get("status") or "").strip().lower() in ("error", "failed", "denied", "rejected")
                and payload.get("success") is not True)):
        return {"operation_failed": True}
    ref = payload.get("ack_ref")
    return {"ack_ref": ref[:256]} if isinstance(ref, str) and ref else {}


def remote_key_field(schema: dict) -> str:
    """仅向远端明确声明的幂等键传值，不能把普通 operation_id 参数误作请求键。"""
    props = schema.get("properties") or {}
    for field in ("idempotency_key", "idempotencyKey"):
        spec = props.get(field)
        if isinstance(spec, dict) and spec.get("type", "string") == "string":
            return field
    return ""


def operation_identity(request: ToolCallRequest, tool: ToolSpec) -> tuple[str, str]:
    meta = request.metadata or {}
    ctx = meta.get("_caller_context")
    # 内部调用携带 MemoryAccessContext，跨端口传输后同一上下文可能已转为字典。
    def context_field(name: str) -> str:
        value = ctx.get(name) if isinstance(ctx, Mapping) else getattr(ctx, name, "")
        return str(value or "")

    owner = context_field("caller_owner_id") or request.caller_model_id
    root = meta.get("root_task_id") or meta.get("session_id") or ""
    principal = [request.caller_role, owner, root, context_field("workspace"), context_field("project_id")]
    target = [tool.source, tool.server_name, tool.name]
    params = request.params
    if tool.source == "mcp" and (field := remote_key_field(tool.parameters or {})):
        params = {key: value for key, value in params.items() if key != field}
    fingerprint = _digest([principal, target, params])
    explicit = str(meta.get("operation_id") or meta.get("idempotency_key") or "").strip()
    step = str(meta.get("step_id") or "")
    if explicit:
        if len(explicit) > 256 or not explicit.isprintable():
            raise ValueError("无效的外部操作 ID")
        return explicit, fingerprint
    if step:
        return "op_" + _digest([principal, step]), fingerprint
    return "op_" + uuid.uuid4().hex, fingerprint


@dataclass(frozen=True)
class Receipt:
    operation_id: str
    request_hash: str
    tool_name: str
    status: str
    revision: int
    attempts: int
    owner_pid: int
    ack_ref: str
    checked_at: float | None
    policy_version: str
    source_event_ids: str
    updated_at: float


class OperationStore(RuntimeStore):
    def __init__(self, path: str | Path | None = None):
        super().__init__(path, _SCHEMA)

    @staticmethod
    def _lookup(conn, operation_id: str):
        return conn.execute(
            """SELECT * FROM tool_operations WHERE operation_id=COALESCE(
                   (SELECT operation_id FROM tool_operation_aliases WHERE alias=?), ?)""",
            (operation_id, operation_id),
        ).fetchone()

    def get(self, operation_id: str) -> Receipt | None:
        with self.connect() as conn:
            row = self._lookup(conn, operation_id)
            return Receipt(**dict(row)) if row else None

    def prepare(self, operation_id: str, request_hash: str, tool_name: str) -> Receipt:
        with self.connect(write=True) as conn:
            row = self._lookup(conn, operation_id)
            if row and row["request_hash"] != request_hash:
                raise ValueError("操作 ID 与原调用身份、目标或参数不一致")
            if not row:
                # 同一根任务中即便模型重新生成了调用 ID，也不能绕过未核对的操作。
                row = conn.execute(
                    "SELECT * FROM tool_operations WHERE request_hash=? AND status!='accepted'", (request_hash,),
                ).fetchone()
                if row:
                    # 一旦复用旧操作，新步骤 ID 也要永久指向同一回执，避免核对后重复受理。
                    conn.execute("INSERT INTO tool_operation_aliases VALUES (?,?)", (operation_id, row["operation_id"]))
            if not row:
                conn.execute(
                    """INSERT INTO tool_operations(operation_id,request_hash,tool_name,status,updated_at)
                       VALUES (?,?,?,'prepared',?)""", (operation_id, request_hash, tool_name, time.time()),
                )
                row = self._lookup(conn, operation_id)
            return Receipt(**dict(row))

    def begin(self, current: Receipt, permission: dict) -> Receipt | None:
        """权限检查后做最后一次 CAS。网络请求必须在本方法成功返回之后发出。"""
        with self.connect(write=True) as conn:
            now = time.time()
            refs = permission.get("source_event_ids") or []
            refs = [str(ref)[:128] for ref in refs[:64]] if isinstance(refs, (list, tuple)) else []
            cur = conn.execute(
                """UPDATE tool_operations SET status='inflight',revision=revision+1,attempts=attempts+1,
                   owner_pid=?,checked_at=?,policy_version=?,source_event_ids=?,updated_at=?
                   WHERE operation_id=? AND revision=? AND status IN ('prepared','not_accepted')""",
                (os.getpid(), now, str(permission.get("policy_version") or "")[:128], json.dumps(refs), now,
                 current.operation_id, current.revision),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM tool_operations WHERE operation_id=?", (current.operation_id,)).fetchone()
            return Receipt(**dict(row))

    def record(self, current: Receipt, observation: Observation) -> Receipt | None:
        if observation.outcome not in ("accepted", "not_accepted", "unknown"):
            raise ValueError("无效的操作结果")
        with self.connect(write=True) as conn:
            cur = conn.execute(
                """UPDATE tool_operations SET status=?,owner_pid=0,ack_ref=?,revision=revision+1,updated_at=?
                   WHERE operation_id=? AND revision=? AND status IN ('inflight','unknown')""",
                (observation.outcome, str(observation.ack_ref or "")[:256], time.time(),
                 current.operation_id, current.revision),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM tool_operations WHERE operation_id=?", (current.operation_id,)).fetchone()
            return Receipt(**dict(row))
