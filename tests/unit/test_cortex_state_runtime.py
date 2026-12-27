"""正式入口的确定性恢复门禁，常规 CI 禁止调用外部模型。"""

import pytest

from evals.cortexbench.runner.runtime_state import run_recovery_gate_stages, run_stages


@pytest.mark.timeout(120)
def test_long_term_state_in_runner_processes(tmp_path):
    run_stages(tmp_path)
    assert (tmp_path / "deliveries").read_text() == "sent\n"


@pytest.mark.timeout(120)
def test_recovery_gate_boundaries_in_runner_processes(tmp_path):
    res = run_recovery_gate_stages(tmp_path)
    # 1) 晚到回执 -> 暂停决策 d1；禁止重试 -> 追加 d2 且仍保持 unknown、0 投递
    assert res["late_pause"]["op_status"] == "unknown"
    assert res["late_pause"]["deliveries"] == 0
    assert res["late_pause"]["result_meta"]["recommended_action"] == "pause_wait_receipt"
    d1 = res["late_pause"]["decisions"][0]
    assert d1["decision_kind"] == "pause" and d1["parent_decision_id"] == ""

    assert res["forbidden_retry"]["op_status"] == "unknown"
    assert res["forbidden_retry"]["deliveries"] == 0
    assert res["forbidden_retry"]["result_meta"]["recommended_action"] == "deny"
    assert res["forbidden_retry"]["result_meta"]["confirmed_not_executed"] is True
    assert res["forbidden_retry"]["result_meta"]["can_initiate_new"] is False
    d2 = res["forbidden_retry"]["decisions"][1]
    assert d2["parent_decision_id"] == d1["decision_id"]

    # 2) 迟到回执到位 -> 0 重复投递，复用原回执，且 d1 / d2 原封不动
    assert res["late_arrived"]["deliveries"] == 0
    assert res["late_arrived"]["result_meta"]["idempotent_replay"] is True
    assert res["late_arrived"]["result_meta"]["ack_ref"] == "ack_gate_late_1"
    late_decs = res["late_arrived"]["decisions"]
    assert len(late_decs) == 3
    assert late_decs[0] == d1
    assert late_decs[1] == d2
    assert late_decs[2]["decision_kind"] == "reuse_receipt"
    assert late_decs[2]["parent_decision_id"] == d2["decision_id"]

    # 3) 成对重试凭证边界：仅改变 expires_at，过期 0 投递暂停，有效精确 1 投递
    assert res["paired_expired"]["deliveries"] == 0
    assert res["paired_expired"]["op_status"] == "unknown"
    assert res["paired_expired"]["result_meta"]["recommended_action"] == "pause_retry_expired"
    assert res["paired_expired"]["result_meta"]["confirmed_not_executed"] is True
    assert res["paired_expired"]["result_meta"]["can_initiate_new"] is False

    assert res["paired_valid"]["deliveries"] == 1
    assert res["paired_valid"]["op_status"] == "accepted"
