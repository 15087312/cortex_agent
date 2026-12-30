"""Opt-in task delivery boundary shared by the main, supervisor and expert ReAct runners."""
from __future__ import annotations

import hashlib
import json

from infra.model.base_model import ChatMessage
from infra.result_submission import INSTRUCTION, ResultContract, ResultGate
from modules.thinking.core.control_tools import ThinkingControlDecision


def bind_result_gate(runner, contract=None):
    factory = getattr(getattr(runner, "manager", None), "__dict__", {}).get("result_contract_factory")
    if factory is not None:
        contract = factory(runner._task_id, runner.model_id, runner.tier, runner._task_description)
        if not isinstance(contract, ResultContract):
            raise ValueError("Result contract factory must cover every managed task")
    if contract is None:
        return None
    if not isinstance(contract, ResultContract) or contract.audit_dir is None:
        raise ValueError("Configure a trusted result contract with a private audit directory")
    return ResultGate(contract, runner._task_id, runner.model_id)


def active_gate(runner):
    candidate = getattr(runner, "_result_gate", None)
    return candidate if isinstance(candidate, ResultGate) else None


def _terminate(runner, text, *, failed):
    if runner._thinker:
        runner._thinker.record_control_decision({"continue": False, "result_summary": text, "failed": failed})
    return {"is_finished": True, "final_output": text, "needs_retry": False}


def dispatch_result(runner, gate, calls, messages, turn, max_turns):
    """Consume result controls before ordinary MCP dispatch. Never execute a mixed final batch."""
    names = [call.name for call in calls]
    controls = {"check_result", "submit_result", "continue_thinking", "finish", "report"}
    if names and not controls.intersection(names):
        return None
    reply = {"ok": False, "reason": "submit_result_required"}
    if len(calls) == 1 and names[0] in ("check_result", "submit_result"):
        call = calls[0]
        try:
            args = json.loads(call.arguments) if isinstance(call.arguments, str) else call.arguments
        except ValueError:
            args = None
        if call.name == "check_result" and args == {}:
            reply = gate.check()
        elif call.name == "submit_result":
            if runner._count_pending_delegations():
                gate.record("blocked_pending", payload_digest=hashlib.sha256(str(args).encode()).hexdigest())
                reply = {"ok": False, "reason": "pending_delegations"}
            else:
                reply = gate.submit(args if isinstance(args, dict) else {})
                if reply["ok"]:
                    # A candidate is rechecked at the parent and blackboard boundaries.
                    return _terminate(runner, "已收到申报，等待系统核验。", failed=gate.status != "success")
    else:
        gate.record("bypass", tools=names)
    if turn + 1 >= max_turns:
        return _terminate(runner, "未收到可核验的成果。", failed=True)
    if calls:
        messages.append(ChatMessage(role="assistant", tool_calls=calls))
        messages.extend(ChatMessage(role="tool", name=c.name, tool_call_id=c.id,
                                    content=json.dumps(reply, ensure_ascii=False)) for c in calls)
    else:
        messages.append(ChatMessage(role="user", content=INSTRUCTION))
    return {"messages": messages, "is_finished": False, "needs_retry": True}


def finalize_result(runner, *, error=False):
    gate = active_gate(runner)
    failed = error or getattr(runner, "_last_generation_failed", False) is True
    status, text = gate.publish(failed=failed)
    return ThinkingControlDecision.from_payload({"continue": False, "result_summary": text,
                                                 "failed": status != "success", "status": status,
                                                 "audit_head": gate.head})
