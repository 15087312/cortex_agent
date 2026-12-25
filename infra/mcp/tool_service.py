"""MCP-compatible tool service."""
from __future__ import annotations

import time
from typing import Dict, List, Optional

from utils.logger import setup_logger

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


class MCPToolService:
    """Facade that exposes provider/executor/permission ports as one service."""

# @link:block FnInfraMcpToolServiceInit_a20e67 = Structure
    def __init__(
        self,
        provider: ToolProviderPort,
        executor: ToolExecutorPort,
        permission: Optional[ToolPermissionPort] = None,
        event_sink: Optional[ToolEventSinkPort] = None,
    ):
        self.provider = provider
        self.executor = executor
        self.permission = permission or AllowAllToolPermission()
        self.event_sink = event_sink or NullToolEventSink()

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

            perm = self.permission.check(request, tool)
            if not perm.get("allowed"):
                result = ToolCallResult(
                    success=False,
                    result=None,
                    error=f"权限拒绝: {perm.get('reason', '')}",
                    tool_name=request.tool_name,
                    source=request.source,
                )
                otel_span.set_error(result.error or "permission_denied")
                self.event_sink.record(request, result)
                return result

            # 写操作幂等防重：调用方显式携带 idempotency_key 或 (session_id + step_id) 的写/管理类工具
            from config.settings import settings as _idem_settings
            from infra.tool_manager.guard_utils import (
                compute_idempotency_key,
                get_write_idempotency_guard,
            )

            idem_key = ""
            if bool(getattr(_idem_settings, "WRITE_IDEMPOTENCY_ENABLED", True)):
                req_meta = getattr(request, "metadata", None) or {}
                explicit_key = str(req_meta.get("idempotency_key") or "").strip()
                if explicit_key:
                    idem_key = explicit_key
                elif req_meta.get("step_id") and (
                    tool.category in ("mutation", "admin")
                    or (tool.annotations or {}).get("idempotentHint") is False
                ):
                    idem_key = compute_idempotency_key(
                        session_id=str(req_meta.get("session_id") or ""),
                        step_id=str(req_meta.get("step_id") or ""),
                        tool_name=request.tool_name,
                        arguments=request.params or {},
                    )
            idem_guard = get_write_idempotency_guard()
            is_leader = False
            if idem_key:
                hit, cached, is_leader = idem_guard.acquire(idem_key)
                if hit and isinstance(cached, ToolCallResult):
                    otel_span.set_attribute("cortex.tool.idempotent_replay", True)
                    replayed_meta = dict(cached.metadata or {})
                    replayed_meta["idempotent_replay"] = True
                    replayed = ToolCallResult(
                        success=cached.success,
                        result=cached.result,
                        error=cached.error,
                        tool_name=cached.tool_name,
                        source=cached.source,
                        latency_ms=0.0,
                        metadata=replayed_meta,
                    )
                    self.event_sink.record(request, replayed)
                    return replayed

            start = time.time()
            ttl = int(getattr(_idem_settings, "WRITE_IDEMPOTENCY_TTL_SECONDS", 300))
            cached_result: Optional[ToolCallResult] = None
            should_cache = False
            try:
                result = self.executor.execute(request)
                if result.latency_ms <= 0:
                    result = ToolCallResult(
                        success=result.success,
                        result=result.result,
                        error=result.error,
                        tool_name=result.tool_name or request.tool_name,
                        source=result.source or request.source,
                        latency_ms=(time.time() - start) * 1000,
                        metadata=result.metadata,
                    )
                if idem_key and result.success:
                    cached_result = result
                    should_cache = True
            finally:
                if idem_key and is_leader:
                    idem_guard.finish(idem_key, cached_result, cache=should_cache, ttl_seconds=ttl)
            otel_span.set_attribute("cortex.tool.success", bool(result.success))
            if not result.success and result.error:
                otel_span.set_error(result.error)
            self.event_sink.record(request, result)
            return result
