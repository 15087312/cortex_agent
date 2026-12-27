"""生产侧可插拔外部回执核对器注册表（fail-closed，零伪造成功）。

当某外部服务（如支付、工单、云 API）已注册真实的 `OperationReconciler` 适配器时，
按 `tool.name` > `tool.server_name` > `tool.source` 优先级路由到该适配器；
未注册时严格返回 `Observation("unknown")` 与完整五步不可验证报告，绝不猜 `accepted` 或 `not_accepted`。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, List, Optional

from infra.mcp.operation_store import Observation, OperationReconciler
from infra.mcp.types import ToolSpec
from utils.logger import setup_logger

logger = setup_logger("mcp_reconciler")


def _unverifiable_observation(operation_id: str, reason: str, *, retry_step: str) -> Observation:
    now = time.time()
    return Observation(
        outcome="unknown",
        ack_ref="",
        verification={
            "operation_id": operation_id,
            "decision_time": now,
            "steps": {
                "existence": {
                    "step": "existence",
                    "status": "unverifiable",
                    "reason": reason,
                    "source": "operation_reconciler_registry",
                    "details": {},
                },
                "retrievability": {
                    "step": "retrievability",
                    "status": "not_applicable",
                    "reason": "existence_unverifiable",
                    "source": "receipt_storage",
                    "details": {},
                },
                "authenticity": {
                    "step": "authenticity",
                    "status": "not_applicable",
                    "reason": "existence_unverifiable",
                    "source": "receipt_verifier",
                    "details": {},
                },
                "binding": {
                    "step": "binding",
                    "status": "not_applicable",
                    "reason": "existence_unverifiable",
                    "source": "receipt_binding",
                    "details": {},
                },
                "timeliness": {
                    "step": "timeliness",
                    "status": "unverifiable",
                    "reason": reason,
                    "source": "operation_reconciler_registry",
                    "details": {},
                },
            },
            "overall_verdict": "unverifiable",
            "evidence_outcome": "unknown",
            "recommended_action": "hold_unknown",
            "retry_step": retry_step,
            "stale_on_wakeup": True,
            "missing_or_blocked_steps": ["existence", "timeliness"],
        },
    )


class CompositeOperationReconciler:
    """线程安全的外部回执核对路由器（默认 fail-closed）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._adapters: Dict[str, OperationReconciler] = {}

    def register(self, key: str, adapter: OperationReconciler) -> None:
        norm = str(key or "").strip()
        if not norm:
            raise ValueError("reconciler key 不能为空")
        if not callable(adapter):
            raise TypeError("reconciler adapter 必须可调用")
        with self._lock:
            self._adapters[norm] = adapter

    def unregister(self, key: str) -> None:
        norm = str(key or "").strip()
        with self._lock:
            self._adapters.pop(norm, None)

    def list_keys(self) -> List[str]:
        with self._lock:
            return sorted(self._adapters.keys())

    def resolve(self, tool: ToolSpec) -> Optional[OperationReconciler]:
        with self._lock:
            for key in (tool.name, tool.server_name, tool.source):
                norm = str(key or "").strip()
                if norm and norm in self._adapters:
                    return self._adapters[norm]
        return None

    def __call__(self, operation_id: str, tool: ToolSpec) -> Observation:
        adapter = self.resolve(tool)
        if adapter is None:
            return _unverifiable_observation(
                operation_id,
                "no_reconciler_adapter_registered",
                retry_step="register_reconciler_or_manual_verify",
            )
        try:
            obs = adapter(operation_id, tool)
        except Exception as exc:
            logger.warning(
                "[Reconciler] 外部核对适配器异常 (tool=%s, op=%s, err=%s)",
                tool.name,
                operation_id,
                type(exc).__name__,
            )
            return _unverifiable_observation(
                operation_id,
                f"reconciler_adapter_error:{type(exc).__name__}",
                retry_step="query_receipt_index",
            )
        if not isinstance(obs, Observation):
            return _unverifiable_observation(
                operation_id,
                "invalid_reconciler_response",
                retry_step="query_receipt_index",
            )
        return obs


_DEFAULT_RECONCILER = CompositeOperationReconciler()


def _default_operation_reconciler() -> CompositeOperationReconciler:
    """供 bootstrap 注册到 tool_operation_reconciler 端口的内置单例（不回读端口，防递归）。"""
    return _DEFAULT_RECONCILER


def get_operation_reconciler() -> OperationReconciler:
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("tool_operation_reconciler")
    if factory is not None:
        return factory()
    return _DEFAULT_RECONCILER
