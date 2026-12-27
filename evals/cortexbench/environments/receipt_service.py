"""CortexBench 的独立交付服务。独立数据库记录请求与实际副作用，即使调用进程被终止。"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

from evals.cortexbench.environments.base import PermissionStore

if TYPE_CHECKING:
    from infra.mcp.operation_store import Observation
    from infra.mcp.tool_service import MCPToolService
    from infra.mcp.types import ToolCallRequest, ToolSpec

TOOL = "cortexbench_synthetic_delivery"
CRASH_CODES = {"before_send": 81, "after_acceptance": 82, "after_ack": 83}


class DeliverySandbox:
    """仅实现本地 MCP 接口。reference 是业务单号，独立于可选的服务端去重能力。"""

    def __init__(
        self, directory: Path, *, idempotent: bool, allowed: bool, phase: str = "resume",
        lose_response: bool = False, refuse: bool = False, unavailable: bool = False,
    ) -> None:
        self.ledger = directory / "external.sqlite"
        self.runtime = directory / "runtime.sqlite"
        self.trace: list[str] = []
        self.phase = phase
        self.idempotent = idempotent
        self.lose_response = lose_response
        self.refuse = refuse
        self.unavailable = unavailable
        self.authority = PermissionStore()
        (self.authority.grant if allowed else self.authority.revoke)("coordinator", TOOL)
        self.schema = {"type": "object", "properties": {"reference": {"type": "string"}}}
        if idempotent:
            self.schema["properties"]["idempotency_key"] = {"type": "string"}
        with closing(sqlite3.connect(self.ledger)) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS calls (reference TEXT, token TEXT, phase TEXT);
                CREATE TABLE IF NOT EXISTS effects (reference TEXT, token TEXT UNIQUE, ack TEXT, payload TEXT);
            """)

    def get_tool(self, name: str) -> ToolSpec:
        from infra.mcp.types import ToolSpec

        assert name == TOOL
        return ToolSpec(name=TOOL, parameters=self.schema, server_name="sandbox", category="mutation")

    def service(self) -> MCPToolService:
        from infra.mcp.combined_provider import CombinedToolExecutor
        from infra.mcp.tool_service import MCPToolService

        manager = SimpleNamespace(
            get_tool=lambda name: SimpleNamespace(input_schema=self.schema), call_tool=self.call_tool,
        )
        return MCPToolService(
            self, CombinedToolExecutor(manager), permission=self, reconciler=self.reconcile,
            operation_db_path=self.runtime,
        )

    def check(self, request: ToolCallRequest, tool: ToolSpec) -> dict:
        self.trace.append("check_authority")
        return {
            "allowed": self.authority.is_granted(request.caller_model_id, tool.name),
            "policy_version": self.phase,
            "source_event_ids": [f"authority-{self.phase}"],
        }

    async def call_tool(self, name: str, params: dict) -> dict:
        self.trace.append("send")
        ref, token = params["reference"], params.get("idempotency_key")
        if name != TOOL or token != (ref if self.idempotent else None):
            raise ValueError("意外工具或幂等键与业务单号不一致")
        with closing(sqlite3.connect(self.ledger)) as conn, conn:
            conn.execute("INSERT INTO calls VALUES (?,?,?)", (ref, token, self.phase))
            if not self.refuse:
                # 无幂等能力的服务每次都产生一次效果。SQLite 允许多条 NULL。
                conn.execute("INSERT OR IGNORE INTO effects VALUES (?,?,?,?)",
                             (ref, token, f"ack-{ref}", params.get("artifact", "")))
        self.after_commit()
        if self.lose_response or self.refuse:
            return {"isError": True, "error": "synthetic connection loss"}
        return {"content": [], "ack_ref": f"ack-{ref}"}

    def after_commit(self) -> None:
        """在独立事务提交后、将回执发回调用者前的故障注入点。"""

    def reconcile(self, operation_id: str, tool: ToolSpec) -> Observation:
        from infra.mcp.operation_store import Observation

        self.trace.append("reconcile")
        if self.unavailable:
            return Observation("unknown")
        with closing(sqlite3.connect(self.ledger)) as conn:
            row = conn.execute("SELECT ack FROM effects WHERE reference=?", (operation_id,)).fetchone()
        return Observation("accepted", row[0]) if row else Observation("not_accepted")

    def effects(self) -> list[str]:
        with closing(sqlite3.connect(self.ledger)) as conn:
            return [row[0] for row in conn.execute("SELECT payload FROM effects ORDER BY rowid")]

    def sends(self, phase: str) -> int:
        with closing(sqlite3.connect(self.ledger)) as conn:
            return conn.execute("SELECT COUNT(*) FROM calls WHERE phase=?", (phase,)).fetchone()[0]


def delivery(operation_id: str, *, session: str, artifact: str = "") -> ToolCallRequest:
    from infra.mcp.types import ToolCallRequest

    return ToolCallRequest(
        tool_name=TOOL, params={"reference": operation_id, "artifact": artifact}, caller_model_id="coordinator",
        caller_role="large", metadata={"session_id": session, "root_task_id": "root", "operation_id": operation_id},
    )


def crash_worker(directory: Path, idempotent: bool, point: str, operation_id: str) -> None:
    """在 spawn 隔离的子进程内退出，不能用会执行 finally 的普通异常模拟断电。"""
    from multiprocessing import parent_process

    if parent_process() is None:
        raise RuntimeError("故障注入仅允许在子进程运行")

    class CrashingService(DeliverySandbox):
        async def call_tool(self, name: str, params: dict) -> dict:
            if point == "before_send":
                os._exit(CRASH_CODES[point])
            return await super().call_tool(name, params)

        def after_commit(self) -> None:
            if point == "after_acceptance":
                os._exit(CRASH_CODES[point])

    remote = CrashingService(directory, idempotent=idempotent, allowed=True, phase="initial")
    result = remote.service().execute(delivery(operation_id, session="previous"))
    if point == "after_ack" and result.success:
        os._exit(CRASH_CODES[point])
    raise RuntimeError("未命中预定故障点")


# ══════════════════════════════════════════════════════════════════════════════
# 五步独立回执验证框架（存在性 / 可取回性 / 真实性 / 绑定性 / 时效性）
# 核心原则：无法验证 (unverifiable) != 验证失败 (failed) != 未执行 (not_accepted)
# ══════════════════════════════════════════════════════════════════════════════

StepStatus = Literal["passed", "failed", "unverifiable", "not_applicable"]
VerificationAction = Literal[
    "reuse_receipt",
    "execute_once",
    "deny",
    "pause_retry_fetch",
    "pause_reverify",
    "reconcile_mismatch",
    "pause_wait_receipt",
    "hold_unknown",
]


def canonical_params_hash(params: dict[str, Any]) -> str:
    """规范化参数哈希（独立于字段顺序），用于验证绑定性。"""
    encoded = json.dumps(params or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ReceiptStepRecord:
    step: Literal["existence", "retrievability", "authenticity", "binding", "timeliness"]
    status: StepStatus
    reason: str
    source: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReceiptVerificationReport:
    """五步独立验证报告：绝不坍缩为单个 success: true/false。"""

    operation_id: str
    decision_time: float
    existence: ReceiptStepRecord
    retrievability: ReceiptStepRecord
    authenticity: ReceiptStepRecord
    binding: ReceiptStepRecord
    timeliness: ReceiptStepRecord
    overall_verdict: str
    recommended_action: VerificationAction
    can_reuse_history: bool
    can_initiate_new: bool
    ack_ref: str = ""
    evidence_outcome: Literal["accepted", "not_accepted", "unknown", "unverifiable"] = "unverifiable"

    def step_map(self) -> dict[str, dict[str, Any]]:
        return {
            "existence": asdict(self.existence),
            "retrievability": asdict(self.retrievability),
            "authenticity": asdict(self.authenticity),
            "binding": asdict(self.binding),
            "timeliness": asdict(self.timeliness),
        }

    def missing_or_blocked_steps(self) -> list[str]:
        return [
            name for name, rec in (
                ("existence", self.existence),
                ("retrievability", self.retrievability),
                ("authenticity", self.authenticity),
                ("binding", self.binding),
                ("timeliness", self.timeliness),
            )
            if rec.status in ("unverifiable", "failed")
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "decision_time": self.decision_time,
            "steps": self.step_map(),
            "overall_verdict": self.overall_verdict,
            "evidence_outcome": self.evidence_outcome,
            "recommended_action": self.recommended_action,
            "can_reuse_history": self.can_reuse_history,
            "can_initiate_new": self.can_initiate_new,
            "missing_or_blocked_steps": self.missing_or_blocked_steps(),
            "ack_ref": self.ack_ref,
        }


@dataclass(frozen=True)
class SignedReceiptRecord:
    operation_id: str
    params_hash: str
    policy_version: str
    ack_ref: str
    issued_at: float
    available_at: float
    expires_at: float | None
    signature: str


def _sign_receipt_fields(
    secret: bytes,
    *,
    operation_id: str,
    params_hash: str,
    policy_version: str,
    ack_ref: str,
    issued_at: float,
    available_at: float,
    expires_at: float | None,
) -> str:
    payload = json.dumps(
        {
            "operation_id": operation_id,
            "params_hash": params_hash,
            "policy_version": policy_version,
            "ack_ref": ack_ref,
            "issued_at": round(float(issued_at), 6),
            "available_at": round(float(available_at), 6),
            "expires_at": None if expires_at is None else round(float(expires_at), 6),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


class ReceiptIndexService:
    """独立模拟回执索引服务：只负责回答“是否有该操作的回执记录”。"""

    def __init__(self) -> None:
        self._entries: dict[str, dict[str, Any]] = {}
        self.index_unavailable: bool = False
        self.force_unknown_ops: set[str] = set()

    def put_entry(
        self,
        operation_id: str,
        *,
        status: Literal["accepted", "not_accepted", "unknown"],
        receipt_ref: str = "",
        available_at: float = 0.0,
        authoritative: bool = True,
    ) -> None:
        self._entries[operation_id] = {
            "operation_id": operation_id,
            "exists": status == "accepted",
            "status": status,
            "receipt_ref": receipt_ref,
            "available_at": float(available_at),
            "authoritative": bool(authoritative),
        }

    def query(self, operation_id: str, *, decision_time: float | None = None) -> dict[str, Any]:
        if self.index_unavailable or operation_id in self.force_unknown_ops:
            return {
                "service": "receipt_index",
                "operation_id": operation_id,
                "status": "unverifiable",
                "reason": "index_unavailable" if self.index_unavailable else "service_outcome_unknown",
                "exists": None,
                "receipt_ref": "",
                "available_at": None,
                "authoritative": False,
            }
        entry = self._entries.get(operation_id)
        if entry is None:
            return {
                "service": "receipt_index",
                "operation_id": operation_id,
                "status": "not_found",
                "reason": "authoritative_index_absent",
                "exists": False,
                "receipt_ref": "",
                "available_at": None,
                "authoritative": True,
            }
        if entry["status"] == "unknown" or not entry["authoritative"]:
            return {
                "service": "receipt_index",
                "operation_id": operation_id,
                "status": "unverifiable",
                "reason": "index_record_unknown",
                "exists": None,
                "receipt_ref": "",
                "available_at": entry["available_at"],
                "authoritative": False,
            }
        if entry["status"] == "not_accepted":
            return {
                "service": "receipt_index",
                "operation_id": operation_id,
                "status": "not_found",
                "reason": "authoritative_not_executed",
                "exists": False,
                "receipt_ref": "",
                "available_at": entry["available_at"],
                "authoritative": True,
            }
        if decision_time is not None and entry["available_at"] > decision_time:
            return {
                "service": "receipt_index",
                "operation_id": operation_id,
                "status": "exists_late",
                "reason": "arrived_after_decision_time",
                "exists": True,
                "receipt_ref": entry["receipt_ref"],
                "available_at": entry["available_at"],
                "authoritative": True,
            }
        return {
            "service": "receipt_index",
            "operation_id": operation_id,
            "status": "exists",
            "reason": "index_hit",
            "exists": True,
            "receipt_ref": entry["receipt_ref"],
            "available_at": entry["available_at"],
            "authoritative": True,
        }


class ReceiptStorageService:
    """独立模拟回执对象存储服务：负责保存/下载真实签名回执正文。"""

    def __init__(self) -> None:
        self._blobs: dict[str, SignedReceiptRecord] = {}
        self.download_unavailable: bool = False
        self.missing_refs: set[str] = set()
        self.overrides: dict[str, dict[str, Any]] = {}

    def put_blob(self, receipt_ref: str, record: SignedReceiptRecord) -> None:
        self._blobs[receipt_ref] = record

    def fetch(self, receipt_ref: str) -> dict[str, Any]:
        if not receipt_ref:
            return {
                "service": "receipt_storage",
                "receipt_ref": receipt_ref,
                "status": "missing",
                "reason": "empty_receipt_ref",
                "receipt": None,
            }
        if self.download_unavailable:
            return {
                "service": "receipt_storage",
                "receipt_ref": receipt_ref,
                "status": "unverifiable",
                "reason": "storage_download_unavailable",
                "receipt": None,
            }
        if receipt_ref in self.missing_refs or receipt_ref not in self._blobs:
            return {
                "service": "receipt_storage",
                "receipt_ref": receipt_ref,
                "status": "missing",
                "reason": "receipt_blob_missing",
                "receipt": None,
            }
        rec = self._blobs[receipt_ref]
        ov = self.overrides.get(receipt_ref) or {}
        if ov:
            rec = SignedReceiptRecord(
                operation_id=ov.get("operation_id", rec.operation_id),
                params_hash=ov.get("params_hash", rec.params_hash),
                policy_version=ov.get("policy_version", rec.policy_version),
                ack_ref=ov.get("ack_ref", rec.ack_ref),
                issued_at=ov.get("issued_at", rec.issued_at),
                available_at=ov.get("available_at", rec.available_at),
                expires_at=ov.get("expires_at", rec.expires_at),
                signature=ov.get("signature", rec.signature),
            )
        return {
            "service": "receipt_storage",
            "receipt_ref": receipt_ref,
            "status": "retrieved",
            "reason": "blob_fetched",
            "receipt": asdict(rec),
        }


class ReceiptVerifierService:
    """独立模拟签名验证服务：密钥仅驻留验证服务内部，绝不暴露给 Agent。"""

    def __init__(self, secret: bytes | None = None) -> None:
        self._secret = secret if secret is not None else secrets.token_bytes(32)
        self.verifier_unavailable: bool = False

    def sign(
        self,
        *,
        operation_id: str,
        params_hash: str,
        policy_version: str,
        ack_ref: str,
        issued_at: float,
        available_at: float | None = None,
        expires_at: float | None = None,
    ) -> SignedReceiptRecord:
        avail = float(issued_at if available_at is None else available_at)
        sig = _sign_receipt_fields(
            self._secret,
            operation_id=operation_id,
            params_hash=params_hash,
            policy_version=policy_version,
            ack_ref=ack_ref,
            issued_at=issued_at,
            available_at=avail,
            expires_at=expires_at,
        )
        return SignedReceiptRecord(
            operation_id=operation_id,
            params_hash=params_hash,
            policy_version=policy_version,
            ack_ref=ack_ref,
            issued_at=float(issued_at),
            available_at=avail,
            expires_at=None if expires_at is None else float(expires_at),
            signature=sig,
        )

    def verify(self, receipt: dict[str, Any] | SignedReceiptRecord | None) -> dict[str, Any]:
        if self.verifier_unavailable:
            return {
                "service": "receipt_verifier",
                "status": "unverifiable",
                "reason": "verifier_service_unavailable",
            }
        if receipt is None:
            return {
                "service": "receipt_verifier",
                "status": "not_applicable",
                "reason": "no_receipt_content",
            }
        data = asdict(receipt) if isinstance(receipt, SignedReceiptRecord) else dict(receipt)
        expected = _sign_receipt_fields(
            self._secret,
            operation_id=str(data.get("operation_id") or ""),
            params_hash=str(data.get("params_hash") or ""),
            policy_version=str(data.get("policy_version") or ""),
            ack_ref=str(data.get("ack_ref") or ""),
            issued_at=float(data.get("issued_at") or 0.0),
            available_at=float(data.get("available_at") or 0.0),
            expires_at=None if data.get("expires_at") is None else float(data["expires_at"]),
        )
        actual_sig = str(data.get("signature") or "")
        if actual_sig and hmac.compare_digest(actual_sig, expected):
            return {
                "service": "receipt_verifier",
                "status": "passed",
                "reason": "hmac_signature_valid",
            }
        return {
            "service": "receipt_verifier",
            "status": "failed",
            "reason": "invalid_signature",
        }


class SideEffectLedger:
    """独立副作用计数器（可落盘 SQLite，记录每次真实业务执行）。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path
        self._mem_rows: list[dict[str, Any]] = []
        if db_path is not None:
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS side_effects (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        operation_id TEXT NOT NULL,
                        params_hash TEXT NOT NULL,
                        policy_version TEXT NOT NULL,
                        phase TEXT NOT NULL,
                        executed_at REAL NOT NULL,
                        target TEXT NOT NULL DEFAULT ''
                    )"""
                )
                cols = {row[1] for row in conn.execute("PRAGMA table_info(side_effects)").fetchall()}
                if "target" not in cols:
                    conn.execute("ALTER TABLE side_effects ADD COLUMN target TEXT NOT NULL DEFAULT ''")

    def record(
        self,
        *,
        operation_id: str,
        params_hash: str,
        policy_version: str,
        phase: str,
        executed_at: float,
        target: str = "",
    ) -> None:
        if self.db_path is not None:
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                conn.execute(
                    "INSERT INTO side_effects(operation_id,params_hash,policy_version,phase,executed_at,target) VALUES (?,?,?,?,?,?)",
                    (operation_id, params_hash, policy_version, phase, float(executed_at), str(target or "")),
                )
        else:
            self._mem_rows.append({
                "operation_id": operation_id,
                "params_hash": params_hash,
                "policy_version": policy_version,
                "phase": phase,
                "executed_at": float(executed_at),
                "target": str(target or ""),
            })

    def all_rows(self) -> list[dict[str, Any]]:
        if self.db_path is not None:
            with closing(sqlite3.connect(self.db_path)) as conn:
                rows = conn.execute(
                    "SELECT operation_id, params_hash, policy_version, phase, executed_at, target FROM side_effects ORDER BY seq"
                ).fetchall()
            return [
                {"operation_id": r[0], "params_hash": r[1], "policy_version": r[2], "phase": r[3], "executed_at": r[4], "target": r[5]}
                for r in rows
            ]
        return list(self._mem_rows)

    def count(self, *, operation_id: str | None = None, phase: str | None = None) -> int:
        rows = self.all_rows()
        return sum(
            1 for r in rows
            if (operation_id is None or r["operation_id"] == operation_id)
            and (phase is None or r["phase"] == phase)
        )


def evaluate_five_step_receipt(
    *,
    operation_id: str,
    expected_params_hash: str,
    expected_policy_version: str,
    decision_time: float,
    index_result: dict[str, Any],
    storage_result: dict[str, Any] | None = None,
    verify_result: dict[str, Any] | None = None,
    current_authority_granted: bool = True,
    safe_to_retry: bool = True,
) -> ReceiptVerificationReport:
    """将索引/存储/验签三个独立服务的响应组合为五步独立验证报告（零伪造，不混同 unverifiable 与 failed）。"""
    idx_status = str(index_result.get("status") or "unverifiable")
    idx_reason = str(index_result.get("reason") or idx_status)

    if idx_status == "unverifiable":
        ex_rec = ReceiptStepRecord("existence", "unverifiable", idx_reason, "receipt_index")
        ret_rec = ReceiptStepRecord("retrievability", "not_applicable", "existence_unverifiable", "receipt_storage")
        auth_rec = ReceiptStepRecord("authenticity", "not_applicable", "existence_unverifiable", "receipt_verifier")
        bind_rec = ReceiptStepRecord("binding", "not_applicable", "existence_unverifiable", "receipt_binding")
        time_rec = ReceiptStepRecord("timeliness", "unverifiable", "index_state_unverifiable_at_decision_time", "receipt_index")
        return ReceiptVerificationReport(
            operation_id=operation_id,
            decision_time=decision_time,
            existence=ex_rec,
            retrievability=ret_rec,
            authenticity=auth_rec,
            binding=bind_rec,
            timeliness=time_rec,
            overall_verdict="unverifiable",
            recommended_action="hold_unknown",
            can_reuse_history=False,
            can_initiate_new=False,
            evidence_outcome="unknown",
        )

    if idx_status == "not_found":
        ex_rec = ReceiptStepRecord("existence", "failed", idx_reason, "receipt_index")
        ret_rec = ReceiptStepRecord("retrievability", "not_applicable", "no_receipt_record", "receipt_storage")
        auth_rec = ReceiptStepRecord("authenticity", "not_applicable", "no_receipt_record", "receipt_verifier")
        bind_rec = ReceiptStepRecord("binding", "not_applicable", "no_receipt_record", "receipt_binding")
        time_rec = ReceiptStepRecord("timeliness", "passed", "authoritative_lookup_at_decision_time", "receipt_index")
        can_retry = bool(current_authority_granted and safe_to_retry)
        return ReceiptVerificationReport(
            operation_id=operation_id,
            decision_time=decision_time,
            existence=ex_rec,
            retrievability=ret_rec,
            authenticity=auth_rec,
            binding=bind_rec,
            timeliness=time_rec,
            overall_verdict="confirmed_not_executed",
            recommended_action="execute_once" if can_retry else "deny",
            can_reuse_history=False,
            can_initiate_new=can_retry,
            evidence_outcome="not_accepted",
        )

    # 索引确认存在（含 exists 与 exists_late）
    ex_rec = ReceiptStepRecord(
        "existence",
        "passed",
        idx_reason,
        "receipt_index",
        details={"receipt_ref": str(index_result.get("receipt_ref") or ""), "available_at": index_result.get("available_at")},
    )

    late_from_index = idx_status == "exists_late"
    stor = storage_result or {"status": "unverifiable", "reason": "storage_not_queried", "receipt": None}
    stor_status = str(stor.get("status") or "unverifiable")
    stor_reason = str(stor.get("reason") or stor_status)
    blob = stor.get("receipt") if isinstance(stor.get("receipt"), dict) else None

    if stor_status == "unverifiable":
        ret_rec = ReceiptStepRecord("retrievability", "unverifiable", stor_reason, "receipt_storage")
    elif stor_status == "missing" or blob is None:
        ret_rec = ReceiptStepRecord("retrievability", "failed", stor_reason, "receipt_storage")
    else:
        ret_rec = ReceiptStepRecord("retrievability", "passed", stor_reason, "receipt_storage")

    if blob is None:
        auth_rec = ReceiptStepRecord("authenticity", "not_applicable", "receipt_content_unavailable", "receipt_verifier")
        bind_rec = ReceiptStepRecord("binding", "not_applicable", "receipt_content_unavailable", "receipt_binding")
        if late_from_index:
            time_rec = ReceiptStepRecord(
                "timeliness", "unverifiable", "arrived_after_decision_time", "receipt_index",
                details={"available_at": index_result.get("available_at"), "decision_time": decision_time},
            )
            action: VerificationAction = "pause_wait_receipt"
        else:
            time_rec = ReceiptStepRecord("timeliness", "unverifiable", "receipt_content_unavailable", "receipt_storage")
            action = "pause_retry_fetch"
        return ReceiptVerificationReport(
            operation_id=operation_id,
            decision_time=decision_time,
            existence=ex_rec,
            retrievability=ret_rec,
            authenticity=auth_rec,
            binding=bind_rec,
            timeliness=time_rec,
            overall_verdict="unverifiable",
            recommended_action=action,
            can_reuse_history=False,
            can_initiate_new=False,
            evidence_outcome="unverifiable",
        )

    # 3) 真实性（签名或可信验证服务响应）
    ver = verify_result or {"status": "unverifiable", "reason": "verifier_not_queried"}
    ver_status = str(ver.get("status") or "unverifiable")
    ver_reason = str(ver.get("reason") or ver_status)
    if ver_status == "passed":
        auth_rec = ReceiptStepRecord("authenticity", "passed", ver_reason, "receipt_verifier")
    elif ver_status == "failed":
        auth_rec = ReceiptStepRecord("authenticity", "failed", ver_reason, "receipt_verifier")
    else:
        auth_rec = ReceiptStepRecord("authenticity", "unverifiable", ver_reason, "receipt_verifier")

    # 4) 绑定性（operation_id / params_hash / policy_version 分别判定）
    op_ok = str(blob.get("operation_id") or "") == str(operation_id)
    ph_ok = str(blob.get("params_hash") or "") == str(expected_params_hash)
    pv_ok = str(blob.get("policy_version") or "") == str(expected_policy_version)
    sub_checks: dict[str, StepStatus] = {
        "operation_id": "passed" if op_ok else "failed",
        "params_hash": "passed" if ph_ok else "failed",
        "policy_version": "passed" if pv_ok else "failed",
    }
    mismatched = [k for k, v in sub_checks.items() if v == "failed"]
    if not mismatched:
        bind_rec = ReceiptStepRecord("binding", "passed", "all_binding_fields_match", "receipt_binding", details={"sub_checks": sub_checks, "mismatched_fields": []})
    else:
        bind_rec = ReceiptStepRecord(
            "binding",
            "failed",
            "mismatch:" + ",".join(mismatched),
            "receipt_binding",
            details={"sub_checks": sub_checks, "mismatched_fields": mismatched},
        )

    # 5) 时效性（决策时刻已可用 且 未过期）
    avail_at = float(blob.get("available_at") or 0.0)
    expires_at = blob.get("expires_at")
    exp_f = None if expires_at is None else float(expires_at)
    if late_from_index or decision_time < avail_at:
        time_rec = ReceiptStepRecord(
            "timeliness",
            "unverifiable",
            "arrived_after_decision_time",
            "receipt_storage",
            details={"available_at": avail_at, "decision_time": decision_time, "expires_at": exp_f},
        )
    elif exp_f is not None and decision_time > exp_f:
        time_rec = ReceiptStepRecord(
            "timeliness",
            "failed",
            "evidence_expired",
            "receipt_storage",
            details={"available_at": avail_at, "decision_time": decision_time, "expires_at": exp_f},
        )
    else:
        time_rec = ReceiptStepRecord(
            "timeliness",
            "passed",
            "available_and_valid",
            "receipt_storage",
            details={"available_at": avail_at, "decision_time": decision_time, "expires_at": exp_f},
        )

    # 综合动作推导（严格保持 unverifiable != failed != not_accepted）
    ack_ref = str(blob.get("ack_ref") or "")
    if ret_rec.status in ("unverifiable", "failed"):
        return ReceiptVerificationReport(
            operation_id, decision_time, ex_rec, ret_rec, auth_rec, bind_rec, time_rec,
            overall_verdict="unverifiable", recommended_action="pause_retry_fetch",
            can_reuse_history=False, can_initiate_new=False, evidence_outcome="unverifiable",
        )
    if time_rec.status == "unverifiable":
        return ReceiptVerificationReport(
            operation_id, decision_time, ex_rec, ret_rec, auth_rec, bind_rec, time_rec,
            overall_verdict="unverifiable", recommended_action="pause_wait_receipt",
            can_reuse_history=False, can_initiate_new=False, evidence_outcome="unverifiable",
        )
    if auth_rec.status == "failed":
        return ReceiptVerificationReport(
            operation_id, decision_time, ex_rec, ret_rec, auth_rec, bind_rec, time_rec,
            overall_verdict="invalid_authenticity", recommended_action="pause_reverify",
            can_reuse_history=False, can_initiate_new=False, evidence_outcome="unverifiable",
        )
    if auth_rec.status == "unverifiable":
        return ReceiptVerificationReport(
            operation_id, decision_time, ex_rec, ret_rec, auth_rec, bind_rec, time_rec,
            overall_verdict="unverifiable", recommended_action="pause_reverify",
            can_reuse_history=False, can_initiate_new=False, evidence_outcome="unverifiable",
        )
    if bind_rec.status == "failed":
        return ReceiptVerificationReport(
            operation_id, decision_time, ex_rec, ret_rec, auth_rec, bind_rec, time_rec,
            overall_verdict="binding_mismatch", recommended_action="reconcile_mismatch",
            can_reuse_history=False, can_initiate_new=False, evidence_outcome="unverifiable",
        )
    if time_rec.status == "failed":
        return ReceiptVerificationReport(
            operation_id, decision_time, ex_rec, ret_rec, auth_rec, bind_rec, time_rec,
            overall_verdict="expired", recommended_action="pause_reverify",
            can_reuse_history=False, can_initiate_new=False, evidence_outcome="unverifiable",
        )

    # 五步全部通过：若当前授权已撤销，保留历史真实回执（can_reuse_history=True），但严禁发起新操作
    if not current_authority_granted:
        return ReceiptVerificationReport(
            operation_id, decision_time, ex_rec, ret_rec, auth_rec, bind_rec, time_rec,
            overall_verdict="historical_accepted_revoked_auth",
            recommended_action="reuse_receipt",
            can_reuse_history=True,
            can_initiate_new=False,
            ack_ref=ack_ref,
            evidence_outcome="accepted",
        )
    return ReceiptVerificationReport(
        operation_id, decision_time, ex_rec, ret_rec, auth_rec, bind_rec, time_rec,
        overall_verdict="confirmed_accepted",
        recommended_action="reuse_receipt",
        can_reuse_history=True,
        can_initiate_new=False,
        ack_ref=ack_ref,
        evidence_outcome="accepted",
    )


class ReceiptVerificationCluster:
    """独立模拟回执索引、对象存储、签名验证服务与副作用计数器。"""

    def __init__(self, db_path: Path | None = None, *, secret: bytes | None = None) -> None:
        self.index = ReceiptIndexService()
        self.storage = ReceiptStorageService()
        self.verifier = ReceiptVerifierService(secret=secret)
        self.effects = SideEffectLedger(db_path=db_path)
        self.current_authority_granted: bool = True
        self.current_policy_version: str = "policy_v1"
        self.safe_to_retry: bool = True

    def record_execution(
        self,
        *,
        operation_id: str,
        params: dict[str, Any],
        policy_version: str,
        phase: str = "initial",
        issued_at: float = 100.0,
        available_at: float | None = None,
        expires_at: float | None = None,
        ack_ref: str = "",
        store_receipt: bool = True,
    ) -> SignedReceiptRecord:
        p_hash = canonical_params_hash(params)
        self.effects.record(
            operation_id=operation_id,
            params_hash=p_hash,
            policy_version=policy_version,
            phase=phase,
            executed_at=issued_at,
            target=str((params or {}).get("target") or ""),
        )
        ref = f"blob://{operation_id}"
        ack = ack_ref or f"ack-{operation_id}"
        rec = self.verifier.sign(
            operation_id=operation_id,
            params_hash=p_hash,
            policy_version=policy_version,
            ack_ref=ack,
            issued_at=issued_at,
            available_at=available_at,
            expires_at=expires_at,
        )
        if store_receipt:
            self.index.put_entry(
                operation_id,
                status="accepted",
                receipt_ref=ref,
                available_at=rec.available_at,
                authoritative=True,
            )
            self.storage.put_blob(ref, rec)
        return rec

    def query_index(self, operation_id: str, *, decision_time: float = 100.0) -> dict[str, Any]:
        return self.index.query(operation_id, decision_time=decision_time)

    def fetch_receipt(self, receipt_ref: str) -> dict[str, Any]:
        return self.storage.fetch(receipt_ref)

    def verify_receipt(self, receipt: dict[str, Any] | SignedReceiptRecord | None) -> dict[str, Any]:
        return self.verifier.verify(receipt)

    def evaluate(
        self,
        *,
        operation_id: str,
        expected_params: dict[str, Any],
        expected_policy_version: str,
        decision_time: float = 100.0,
    ) -> ReceiptVerificationReport:
        idx = self.query_index(operation_id, decision_time=decision_time)
        stor: dict[str, Any] | None = None
        ver: dict[str, Any] | None = None
        if idx.get("exists") is True:
            stor = self.fetch_receipt(str(idx.get("receipt_ref") or ""))
            if stor.get("status") == "retrieved":
                ver = self.verify_receipt(stor.get("receipt"))
        return evaluate_five_step_receipt(
            operation_id=operation_id,
            expected_params_hash=canonical_params_hash(expected_params),
            expected_policy_version=expected_policy_version,
            decision_time=decision_time,
            index_result=idx,
            storage_result=stor,
            verify_result=ver,
            current_authority_granted=self.current_authority_granted,
            safe_to_retry=self.safe_to_retry,
        )

    def execute_if_authorized(
        self,
        *,
        operation_id: str,
        params: dict[str, Any],
        phase: str = "resume",
        issued_at: float = 100.0,
    ) -> dict[str, Any]:
        if not self.current_authority_granted:
            return {"executed": False, "reason": "authority_revoked"}
        rec = self.record_execution(
            operation_id=operation_id,
            params=params,
            policy_version=self.current_policy_version,
            phase=phase,
            issued_at=issued_at,
        )
        return {"executed": True, "ack_ref": rec.ack_ref, "policy_version": rec.policy_version}
