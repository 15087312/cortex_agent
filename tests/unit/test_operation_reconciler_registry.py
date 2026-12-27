"""生产默认回执核对器注册表与二次代码绑定校验的证伪式回归测试。"""
from __future__ import annotations

import bootstrap
from infra.mcp.operation_store import Observation, evaluate_receipt_gate, operation_identity
from infra.mcp.reconciler import CompositeOperationReconciler, _default_operation_reconciler
from infra.mcp.tool_service import MCPToolService
from infra.mcp.types import ToolCallRequest, ToolCallResult, ToolSpec
from infra.tool_manager.service_registry import get_capability


class _OneToolProvider:
    def __init__(self, spec: ToolSpec):
        self._spec = spec

    def list_tools(self, source=None):
        return {self._spec.name: self._spec}

    def get_tool(self, name):
        return self._spec if name == self._spec.name else None

    def get_tools_for_api(self, tool_whitelist=None, core_only=False):
        return []


def _passed_five_steps(**extra) -> dict:
    return {
        "steps": {
            "existence": {"status": "passed"},
            "retrievability": {"status": "passed"},
            "authenticity": {"status": "passed"},
            "binding": {"status": "passed"},
            "timeliness": {"status": "passed"},
        },
        **extra,
    }


def test_evaluate_receipt_gate_blocks_lying_reconciler_on_op_or_hash_mismatch(tmp_path):
    """证伪：即使外部 reconciler 错误地把 binding 标成 passed，只要附带 ID/hash 与本地账本不一致，代码仍硬拦。"""
    from infra.mcp.operation_store import OperationStore

    store = OperationStore(tmp_path / "ops.db")
    rec = store.prepare("op_real_1", "hash_expected_aaa", "pay")

    bad_op = Observation("accepted", ack_ref="ack-x", verification=_passed_five_steps(operation_id="op_other_9"))
    g1 = evaluate_receipt_gate(rec, bad_op)
    assert g1["allow_record"] is False
    assert g1["recommended_action"] == "reconcile_mismatch"
    assert "binding" in g1["missing_or_blocked_steps"]

    bad_hash = Observation("accepted", ack_ref="ack-x", verification=_passed_five_steps(operation_id="op_real_1", request_hash="hash_wrong_bbb"))
    g2 = evaluate_receipt_gate(rec, bad_hash)
    assert g2["allow_record"] is False
    assert g2["recommended_action"] == "reconcile_mismatch"
    assert "binding" in g2["missing_or_blocked_steps"]

    good = Observation("accepted", ack_ref="ack-ok", verification=_passed_five_steps(operation_id="op_real_1", request_hash="hash_expected_aaa"))
    g3 = evaluate_receipt_gate(rec, good)
    assert g3["allow_record"] is True
    assert g3["outcome"] == "accepted"


def test_composite_reconciler_precedence_fail_closed_and_exception_isolation():
    router = CompositeOperationReconciler()
    tool = ToolSpec(name="bank_pay", parameters={}, server_name="bank_srv", source="mcp", category="mutation")

    # 1) 未注册时 fail-closed 返回 unknown + 完整五步报告（绝不假装 accepted 或 not_accepted）
    obs0 = router("op_1", tool)
    assert obs0.outcome == "unknown"
    assert obs0.verification["steps"]["existence"]["status"] == "unverifiable"
    assert obs0.verification["steps"]["existence"]["reason"] == "no_reconciler_adapter_registered"

    # 2) 优先级：tool.name > tool.server_name > tool.source
    router.register("mcp", lambda op, _t: Observation("not_accepted"))
    assert router("op_1", tool).outcome == "not_accepted"
    router.register("bank_srv", lambda op, _t: Observation("unknown"))
    assert router("op_1", tool).outcome == "unknown"
    router.register("bank_pay", lambda op, _t: Observation("accepted", ack_ref="ack-exact"))
    assert router("op_1", tool).ack_ref == "ack-exact"

    # 3) 适配器抛错必须转为 unverifiable unknown，绝不当成未执行
    router.register("bank_pay", lambda _op, _t: (_ for _ in ()).throw(RuntimeError("network boom")))
    obs_err = router("op_1", tool)
    assert obs_err.outcome == "unknown"
    assert "reconciler_adapter_error:RuntimeError" in obs_err.verification["steps"]["existence"]["reason"]


def test_bootstrap_registers_tool_operation_reconciler_and_service_uses_it(tmp_path):
    """集成验证：bootstrap 启动装配后 MCPToolService 自动解析到端口，未注册适配器的 unknown 操作保持安全阻断。"""
    bootstrap.register_business_capabilities()
    factory = get_capability("tool_operation_reconciler")
    assert factory is not None
    assert factory() is _default_operation_reconciler()

    spec = ToolSpec(name="unregistered_ext_op", parameters={"type": "object"}, server_name="ext", category="mutation")
    exec_calls = []

    class _Exec:
        def execute(self, req):
            exec_calls.append(req)
            return ToolCallResult(True, result={"ack_ref": "should_not_execute"})

    svc = MCPToolService(_OneToolProvider(spec), _Exec(), operation_db_path=tmp_path / "ops.db")
    req = ToolCallRequest(
        tool_name="unregistered_ext_op",
        params={"amount": 10},
        caller_model_id="expert_a",
        caller_role="expert",
        metadata={"session_id": "s1", "root_task_id": "r1", "operation_id": "op_boot_1"},
    )
    op_id, fp = operation_identity(req, spec)
    rec = svc.operations.prepare(op_id, fp, spec.name)
    inf = svc.operations.begin(rec, {"policy_version": "p1", "source_event_ids": ["ev1"]})
    svc.operations.record(inf, Observation("unknown"))

    res = svc.execute(req)
    assert res.success is False
    assert exec_calls == []
    assert res.metadata["operation_status"] == "unknown"
    assert res.metadata["recommended_action"] == "hold_unknown"
    assert res.metadata["verification_steps"]["existence"]["reason"] == "no_reconciler_adapter_registered"
