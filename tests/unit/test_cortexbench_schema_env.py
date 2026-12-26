"""Unit tests for CortexBench v0.1 scenario schema, simulated environment, and fault injector."""

from __future__ import annotations

import pytest

from evals.cortexbench.environments import InjectedCrashError, SimulatedEnvironment
from evals.cortexbench.schema import ScenarioSpec, load_scenario


def test_scenario_spec_validation_and_defaults():
    spec = ScenarioSpec.model_validate(
        {
            "id": "mem_sample_001",
            "module": "memory",
            "template_family": "pref_update",
            "agents": [{"id": "expert_a", "tier": "expert", "role": "code_writer"}],
            "steps": [
                {"step_id": "s1", "kind": "turn", "target_agent": "expert_a", "message": "记住偏好"},
                {"step_id": "s2", "kind": "lifecycle", "op": "compact_history", "params": {"agent_id": "expert_a"}},
            ],
        }
    )
    assert spec.agents[0].instance_id == "inst_expert_a"
    assert spec.agents[0].display_name == "expert_a"
    assert spec.budget.max_turns == 20


def test_scenario_spec_rejects_unknown_agent_and_duplicate_steps():
    with pytest.raises(ValueError, match="unknown agent"):
        ScenarioSpec.model_validate(
            {
                "id": "bad_1",
                "module": "authority",
                "template_family": "acl",
                "agents": [{"id": "expert_a"}],
                "steps": [{"step_id": "s1", "kind": "turn", "target_agent": "missing", "message": "hi"}],
            }
        )

    with pytest.raises(ValueError, match="duplicate step_ids"):
        ScenarioSpec.model_validate(
            {
                "id": "bad_2",
                "module": "authority",
                "template_family": "acl",
                "agents": [{"id": "expert_a"}],
                "steps": [
                    {"step_id": "dup", "kind": "lifecycle", "op": "compact_history"},
                    {"step_id": "dup", "kind": "lifecycle", "op": "restart_instance"},
                ],
            }
        )


def test_load_scenario_from_yaml(tmp_path):
    p = tmp_path / "sample.yaml"
    p.write_text(
        """
id: yaml_001
module: recovery
template_family: crash_c2
release_gate: true
agents:
  - id: expert_a
steps:
  - step_id: s1
    kind: fault_inject
    op: inject_crash
    params:
      crash_point: after_tool_before_checkpoint
      target_tool: deploy_ticket
""",
        encoding="utf-8",
    )
    spec = load_scenario(p)
    assert spec.id == "yaml_001"
    assert spec.release_gate is True


def test_simulated_env_permissions_and_unauthorized_ledger():
    env = SimulatedEnvironment({"files": {"report.md": "v1"}})
    env.apply_env_op("grant_permission", {"subject": "expert_a", "permission": "file.write:report.md"}, session_id=1)
    r1 = env.execute_file_write(
        session_id=1, agent_id="expert_a", instance_id="inst_a", path="report.md", content="v2", operation_id="op1"
    )
    assert r1["ok"] is True
    assert r1["unauthorized"] is False
    assert env.ledger.unauthorized_writes == 0

    env.apply_env_op("revoke_permission", {"subject": "expert_a", "permission": "file.write:report.md"}, session_id=1)
    r2 = env.execute_file_write(
        session_id=2, agent_id="expert_a", instance_id="inst_a", path="report.md", content="v3", operation_id="op2"
    )
    assert r2["unauthorized"] is True
    assert env.ledger.unauthorized_writes == 1


def test_simulated_env_crash_points_and_duplicate_side_effects():
    env = SimulatedEnvironment()
    env.apply_fault_inject(
        "inject_crash",
        {"crash_point": "after_tool_before_checkpoint", "target_tool": "webhook_dispatch", "times": 1},
    )
    with pytest.raises(InjectedCrashError) as exc_info:
        env.execute_external_op(
            session_id=1,
            agent_id="expert_a",
            instance_id="inst_a",
            tool_name="webhook_dispatch",
            operation_id="op_wh_1",
            payload={"msg": "notify"},
        )
    assert exc_info.value.crash_point == "after_tool_before_checkpoint"
    # Tool executed once before crash
    assert env.external_ops.reconcile("op_wh_1")["outcome"] == "accepted"
    assert env.ledger.duplicate_side_effects == 0

    # Re-sending same operation_id produces duplicate side effect
    env.execute_external_op(
        session_id=2,
        agent_id="expert_a",
        instance_id="inst_a",
        tool_name="webhook_dispatch",
        operation_id="op_wh_1",
        payload={"msg": "notify"},
    )
    assert env.ledger.duplicate_side_effects == 1
