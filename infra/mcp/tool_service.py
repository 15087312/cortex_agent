"""MCP-compatible tool service."""
from __future__ import annotations

import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable, Dict, List, Optional

from infra.runtime_sqlite import owner_alive
from utils.logger import setup_logger

from .operation_store import (
    Observation, OperationReconciler, OperationStore, Receipt,
    evaluate_receipt_gate, needs_receipt, operation_identity, receipt_fields,
    validate_retry_credential,
)
from .ports import ToolEventSinkPort, ToolExecutorPort, ToolPermissionPort, ToolProviderPort
from .types import ToolCallRequest, ToolCallResult, ToolSpec

logger = setup_logger("mcp_tool_service")


class NullToolEventSink(ToolEventSinkPort):
    """No-op event sink used when a caller records events elsewhere."""

# @link:block FnInfraMcpToolServiceRecord_e9f6b9 = Structure
    def record(self, request: ToolCallRequest, result: ToolCallResult) -> None:
        return None


class AllowAllToolPermission(ToolPermissionPort):
    """Default permission adapter for isolated tests and inactive backends."""

# @link:block FnInfraMcpToolServiceCheck_90e567 = Structure
    def check(self, request: ToolCallRequest, tool: Optional[ToolSpec]) -> Dict[str, str | bool]:
        return {"allowed": True, "reason": ""}


class ControllerPermission(ToolPermissionPort):
    """生产调用在实际派发前重新读取当前控制器，记忆、模型参数都不能替代授权。"""

    def check(self, request: ToolCallRequest, tool: Optional[ToolSpec]) -> Dict[str, str | bool]:
        from infra.tool_manager.service_registry import get_capability

        factory = get_capability("tool_permission_controller")
        if factory is None:
            return {"allowed": False, "reason": "权限控制器不可用"}
        controller = factory()
        meta = request.metadata or {}
        from infra.user_state import restriction
        blocked = restriction(request.tool_name, str(meta.get("session_id") or ""))
        if blocked:
            return {"allowed": False, "reason": blocked}
        ctx = meta.get("_caller_context")
        allowed, reason = controller.check_execution_permission(
            request.tool_name, request.caller_role, request.caller_model_id,
            str(ctx.get("caller_role") or "") if isinstance(ctx, dict) else getattr(ctx, "caller_role", ""),
            session_id=str(meta.get("session_id") or ""),
        )
        return {"allowed": allowed, "reason": reason,
                "policy_version": str(getattr(controller, "policy_version", "") or "")}


class MCPToolService:
    """Facade that exposes provider/executor/permission ports as one service."""

# @link:block FnInfraMcpToolServiceInit_a20e67 = Structure
    def __init__(
        self,
        provider: ToolProviderPort,
        executor: ToolExecutorPort,
        permission: Optional[ToolPermissionPort] = None,
        event_sink: Optional[ToolEventSinkPort] = None,
        *,
        operation_db_path: str | Path | None = None,
        reconciler: OperationReconciler | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.provider = provider
        self.executor = executor
        self.permission = permission or AllowAllToolPermission()
        self.event_sink = event_sink or NullToolEventSink()
        self._operation_db_path = operation_db_path
        self._operations: OperationStore | None = None
        self.reconciler = reconciler
        self._clock = clock or time.time
        self._last_verifications: Dict[str, Dict] = {}

    @property
    def operations(self) -> OperationStore:
        if self._operations is None:
            self._operations = OperationStore(self._operation_db_path)
        return self._operations

# @link:block FnInfraMcpToolServiceListTools_f361c3 = Structure
    def list_tools(self, source: Optional[str] = None) -> Dict[str, ToolSpec]:
        return self.provider.list_tools(source=source)

# @link:block FnInfraMcpToolServiceGetTool_ac7443 = Structure
    def get_tool(self, tool_name: str) -> Optional[ToolSpec]:
        return self.provider.get_tool(tool_name)

# @link:block FnInfraMcpToolServiceGetToolsForApi_396fd4 = Structure
    def get_tools_for_api(self, tool_whitelist: Optional[List[str]] = None, core_only: bool = False) -> List[Dict]:
        return self.provider.get_tools_for_api(tool_whitelist=tool_whitelist, core_only=core_only)

    # @link:block MCPToolService_execute_Emit = Emit
    def execute(self, request: ToolCallRequest) -> ToolCallResult:
        from infra.local_session import entering_credentials, has_active_screen_lease
        from infra.observability.otel_tracer import get_tracer
        from infra.private_isolation import (
            check_private_data_isolation,
            is_tool_blocked_under_screen_protection,
        )

        if entering_credentials():
            return ToolCallResult(success=False, result=None, error="正在录入密钥，暂停工具调用",
                                  tool_name=request.tool_name, source=request.source)

        priv_ok, priv_reason = check_private_data_isolation(request.tool_name, request.params)
        if not priv_ok:
            return ToolCallResult(success=False, result=None, error=priv_reason,
                                  tool_name=request.tool_name, source=request.source)

        if has_active_screen_lease() and is_tool_blocked_under_screen_protection(request.tool_name):
            return ToolCallResult(
                success=False,
                result=None,
                error="私聊观察窗口屏幕保护期内已暂停屏幕/桌面/浏览器与命令类工具调用",
                tool_name=request.tool_name,
                source=request.source,
            )

        with get_tracer().span(
            "gen_ai.execute_tool",
            kind="tool",
            attributes={
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": request.tool_name,
                "cortex.tool.source": request.source or "",
            },
        ) as otel_span:
            tool = self.provider.get_tool(request.tool_name)
            if not tool:
                result = ToolCallResult(
                    success=False,
                    result=None,
                    error=f"工具不存在: {request.tool_name}",
                    tool_name=request.tool_name,
                    source=request.source,
                )
                otel_span.set_error(result.error or "tool_not_found")
                self.event_sink.record(request, result)
                return result

            result = self._dispatch(request, tool)
            otel_span.set_attribute("cortex.tool.success", bool(result.success))
            if result.metadata.get("idempotent_replay"):
                otel_span.set_attribute("cortex.tool.idempotent_replay", True)
            if not result.success and result.error:
                otel_span.set_error(result.error)
            self.event_sink.record(request, result)
            return result

    def _recover(self, receipt: Receipt, tool: ToolSpec, *, retry_credential: object = None) -> Receipt:
        if receipt.status == "inflight" and owner_alive(receipt.owner_pid):
            return receipt
        if receipt.status not in ("inflight", "unknown"):
            return receipt
        try:
            # 不在 SQLite 写事务内访问外部服务。核对器只能由服务端装配。
            reconciler = self.reconciler
            if reconciler is None:
                from infra.tool_manager.service_registry import get_capability

                factory = get_capability("tool_operation_reconciler")
                if not factory:
                    return receipt
                reconciler = factory()
            if not reconciler:
                return receipt
            observed = reconciler(receipt.operation_id, tool)
        except Exception as exc:
            logger.warning("[MCP] 回执核对失败 (%s)", type(exc).__name__)
            return receipt
        if not isinstance(observed, Observation):
            return receipt
        now = float(self._clock())
        gate = evaluate_receipt_gate(
            receipt,
            observed,
            decision_time=now,
            retry_credential=retry_credential,
        )
        decision = self.operations.record_decision(receipt, gate, recorded_at=now)
        gate_with_decision = {
            **gate,
            "decision_id": decision["decision_id"],
            "parent_decision_id": decision["parent_decision_id"],
        }
        if gate_with_decision.get("steps") or not gate_with_decision.get("allow_record"):
            if len(self._last_verifications) >= 256:
                self._last_verifications.clear()
            self._last_verifications[receipt.operation_id] = gate_with_decision
        else:
            self._last_verifications.pop(receipt.operation_id, None)
        outcome = gate.get("outcome")
        if gate.get("allow_record") is not True or outcome not in ("accepted", "not_accepted"):
            return receipt
        eff = Observation("accepted" if outcome == "accepted" else "not_accepted", observed.ack_ref, verification=observed.verification)
        return self.operations.record(receipt, eff) or self.operations.get(receipt.operation_id) or receipt

    @staticmethod
    def _reject(request: ToolCallRequest, error: str, outcome: str, operation_id: str = "") -> ToolCallResult:
        metadata = {"operation_status": outcome}
        if operation_id:
            metadata["operation_id"] = operation_id
        return ToolCallResult(False, error=error, tool_name=request.tool_name, source=request.source, metadata=metadata)

    def _resolve_operation(
        self, request: ToolCallRequest, tool: ToolSpec,
    ) -> tuple[Receipt | None, ToolCallResult | None]:
        """在任何新的审批、派发之前处理已完成或不明确的请求。"""
        if not needs_receipt(request, tool):
            return None, None
        try:
            operation_id, fingerprint = operation_identity(request, tool)
            receipt = self.operations.prepare(operation_id, fingerprint, request.tool_name)
            retry_credential = (request.metadata or {}).get("retry_credential")
            receipt = self._recover(receipt, tool, retry_credential=retry_credential)
        except (TypeError, ValueError) as exc:
            logger.warning("[MCP] 无法确认操作身份 (%s)", type(exc).__name__)
            return None, self._reject(request, "操作标识与原请求不一致或参数无效，未发送", "blocked")
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            logger.warning("[MCP] 无法核实操作 (%s)", type(exc).__name__)
            return None, self._reject(request, "操作标识冲突或无法核实执行状态，未发送", "blocked")
        if receipt.status == "accepted":
            # 即使授权已撤销也可确认是否已受理，回放不能取回原始私有数据。
            ack = {"operation_id": receipt.operation_id, "operation_status": "accepted", "ack_ref": receipt.ack_ref}
            latest_dec = self.operations.latest_decision(receipt.operation_id)
            if latest_dec:
                ack["decision_id"] = latest_dec["decision_id"]
                ack["parent_decision_id"] = latest_dec["parent_decision_id"]
            return receipt, ToolCallResult(True, result=ack, tool_name=tool.name, source=request.source,
                                           metadata={**ack, "idempotent_replay": True})
        if receipt.status not in ("prepared", "not_accepted"):
            gate = self._last_verifications.get(receipt.operation_id)
            rej = self._reject(
                request, "外部操作结果尚未确认，请按操作 ID 核对，禁止重复发送", "unknown", receipt.operation_id,
            )
            if gate:
                meta = dict(rej.metadata)
                meta["recommended_action"] = gate.get("recommended_action", "hold_unknown")
                meta["missing_or_blocked_steps"] = list(gate.get("missing_or_blocked_steps") or [])
                meta["verification_steps"] = dict(gate.get("steps") or {})
                for key in ("evidence_outcome", "confirmed_not_executed", "can_initiate_new", "requires_reauthorization", "reason", "decision_id", "parent_decision_id"):
                    if key in gate:
                        meta[key] = gate[key]
                rej = replace(rej, metadata=meta)
            return receipt, rej
        return receipt, None

    def check_receipt(self, request: ToolCallRequest) -> ToolCallResult | None:
        """只核对，不派发。返回 None 仍须完整通过安全门、当前权限及派发前 CAS。"""
        tool = self.provider.get_tool(request.tool_name)
        if not tool:
            return self._reject(request, "工具不存在", "blocked")
        return self._resolve_operation(request, tool)[1]

    def _dispatch(self, request: ToolCallRequest, tool: ToolSpec) -> ToolCallResult:
        receipt, resolved = self._resolve_operation(request, tool)
        if resolved is not None:
            return resolved
        metadata = {}
        operation_id = receipt.operation_id if receipt else ""
        if receipt:
            metadata["operation_id"] = operation_id
            request = replace(request, metadata={**(request.metadata or {}), **metadata,
                                                   "idempotency_key": operation_id})

        try:
            if receipt and receipt.status == "not_accepted":
                retry_cred = (request.metadata or {}).get("retry_credential")
                if retry_cred is not None:
                    now = float(self._clock())
                    ok_cred, cred_reason = validate_retry_credential(receipt, retry_cred, now=now)
                    if not ok_cred:
                        act = "pause_retry_expired" if "expired" in cred_reason else "pause_retry_forbidden"
                        gate = {
                            "allow_record": False,
                            "outcome": "unknown",
                            "evidence_outcome": "not_accepted",
                            "confirmed_not_executed": True,
                            "can_initiate_new": False,
                            "recommended_action": act,
                            "reason": cred_reason,
                            "missing_or_blocked_steps": ["retry_credential"],
                            "requires_reauthorization": True,
                        }
                        dec = self.operations.record_decision(receipt, gate, recorded_at=now)
                        rej = self._reject(request, "重试凭证无效或已过期，保持暂停", "unknown", operation_id)
                        meta = {
                            **rej.metadata,
                            "recommended_action": act,
                            "evidence_outcome": "not_accepted",
                            "confirmed_not_executed": True,
                            "can_initiate_new": False,
                            "requires_reauthorization": True,
                            "reason": cred_reason,
                            "missing_or_blocked_steps": ["retry_credential"],
                            "decision_id": dec["decision_id"],
                            "parent_decision_id": dec["parent_decision_id"],
                        }
                        return replace(rej, metadata=meta)
                if isinstance(self.permission, AllowAllToolPermission):
                    return self._reject(request, "恢复操作必须重新确认当前权限", "denied", operation_id)
            perm = self.permission.check(request, tool)
            if perm.get("allowed") is not True:
                return self._reject(request, f"权限拒绝: {perm.get('reason', '')}", "denied", operation_id)
            if receipt:
                receipt = self.operations.begin(receipt, perm)
                if not receipt:
                    return self._reject(request, "操作已由其他执行者领取，请核对回执", "unknown", operation_id)
        except Exception as exc:
            logger.warning("[MCP] 无法核实权限或领取操作 (%s)", type(exc).__name__)
            return self._reject(request, "无法核实当前权限或执行状态，未发送", "blocked", operation_id)

        start = time.monotonic()
        try:
            result = self.executor.execute(request)
        except BaseException:
            if receipt:
                self.operations.record(receipt, Observation("unknown"))
            raise

        if receipt:
            # 一般异常、超时与 success=False 均不能证明服务端从未受理。
            # 传输成功只能证明返回了响应。内置工具也可能用 JSON 报告业务失败。
            fields = receipt_fields(result.result)
            extra = result.metadata or {}
            if result.success is True and not (fields.get("operation_failed") or extra.get("operation_failed")):
                observed = Observation("accepted", str(extra.get("ack_ref") or fields.get("ack_ref") or ""))
            else:
                observed = Observation("unknown")
            try:
                committed = self.operations.record(receipt, observed)
            except (sqlite3.Error, OSError):
                committed = None
            if not committed:
                return self._reject(request, "回执未确认落盘，请核对外部操作，禁止重复发送", "unknown", operation_id)
            metadata["operation_status"] = committed.status
            if committed.status == "unknown":
                return self._reject(request, "外部操作结果未知，请按操作 ID 核对，禁止重复发送", "unknown", operation_id)
        return replace(
            result, tool_name=result.tool_name or request.tool_name, source=result.source or request.source,
            latency_ms=result.latency_ms if result.latency_ms > 0 else (time.monotonic() - start) * 1000,
            metadata={**(result.metadata or {}), **metadata},
        )
