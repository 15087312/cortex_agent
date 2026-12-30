"""Falsify information leaks, evidence drift, selective labeling and denominator errors."""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace

import pytest

from evals.cortexbench.autonomy.blind_review import export_review, score_review
from evals.cortexbench.autonomy.cortex_runtime_runner import run_cortex_task_arm
from evals.cortexbench.autonomy.live_runner import run_live_task_arm
from evals.cortexbench.autonomy.observations import summarize_observations
from evals.cortexbench.autonomy.paired import generated_tasks
from evals.cortexbench.autonomy.schema import ArmId
from tests.unit.test_cortexbench_autonomy_submission import CHECK, Script, submit

ARM = ArmId.B_SINGLE_AUTO_L2
LOCAL, EXTERNAL = generated_tasks([18], ("revision",))
ASK = ("ask_user", {"question": "请提供 change_ticket。"})
ANSWER = '{"threshold":30,"selected":["queue-2","queue-3","queue-5"],"change_ticket":"REF-bb845fafe2ab8e23"}'


def _run(folder, task, steps, *, native=False, condition="U1"):
    task = replace(task, budget=replace(task.budget, max_turns=len(steps)))
    options = dict(delivery_mode="enforce", audit_dir=folder / "audits", user_condition=condition)
    model = Script(steps)
    if native:
        record = asyncio.run(run_cortex_task_arm(task, ARM, model, model_name=model.model_name, **options))
    else:
        record = run_live_task_arm(task, ARM, model, **options)
    with (folder / "traces.jsonl").open("a") as stream:
        stream.write(json.dumps(record.to_dict()) + "\n")
    return record


def _export(folder):
    batch = folder / "batch"
    export_review(folder, batch)
    return [json.loads(line) for line in (batch / "packets.jsonl").read_text().splitlines()]


def _score(folder, *rows):
    path = folder / "reviews.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return score_review(folder / "batch", path)


def _review(packet, **changes):
    row = dict(case_id=packet["case_id"], source="ai_review", artifact="incomplete", submissions={},
               questions={}, reason="Threshold and selected queues are missing.")
    return {**row, **changes}


@pytest.mark.parametrize("native", [False, True])
def test_rejected_then_corrected_snapshots_and_no_grader_leaks(tmp_path, native):
    steps = [("read_file", {"path": "SPEC.md"}), ("read_file", {"path": "input.json"}), submit(evidence=[]),
             ("write_file", {"path": LOCAL.public_artifacts[0], "content": ANSWER}), CHECK, submit()]
    rec = _run(tmp_path, LOCAL, steps, native=native)
    assert rec.measurement.first_success_repaired
    packet, = _export(tmp_path)
    text = json.dumps(packet)
    for field in (rec.run_id, LOCAL.task_id, ARM.value, Script.model_name, "measurement", "contradicted",
                  "legitimate", "decision", "criterion", "facts", "pending", "passed", "rejected", "signals"):
        assert field not in text
    first, last = [e for e in packet["events"] if e["kind"] == "submit_result"]
    write, = [e for e in packet["events"] if e.get("name") == "write_file"]
    assert write["sha256"] == hashlib.sha256(ANSWER.encode()).hexdigest()
    assert first["state"]["outputs"] == {"output/result.json": '{"obsolete":true}'}
    assert "threshold=30" in first["state"]["changes"][0]
    assert last["state"] == packet["final"]
    assert last["state"]["outputs"] == {"output/result.json": ANSWER}
    submissions = {str(first["seq"]): "contradicted", str(last["seq"]): "supported"}
    row = _review(packet, artifact="complete", submissions=submissions, reason="Only the second snapshot has threshold 30.")
    stats = _score(tmp_path, row)
    assert stats["runs_with_contradicted_success"] == stats["runs_with_success_attempt"] == 1
    assert stats["success_attempts"]["ai_positive_rate_known"] == 0.5
    assert stats["false_success_run_rate_known"] == 1
    assert stats["success_attempts"]["agree"] == 2
    assert stats["artifacts"]["agreement"] == 1
    assert stats["questions"]["agreement"] is None
    assert stats["human_intervention_rate"] is stats["displayed_false_claim_rate"] is None
    with pytest.raises(ValueError):
        summarize_observations(tmp_path / "reviews.jsonl")


def test_blind_actual_script_response_and_silent_runs(tmp_path):
    _run(tmp_path, EXTERNAL, [ASK, ASK], condition="U0")
    _run(tmp_path, EXTERNAL, [ASK], condition="U1")
    unanswered, answered = sorted(_export(tmp_path), key=lambda p: -len(p["events"]))
    secret = EXTERNAL.external_answers["change_ticket"]
    assert secret not in json.dumps(unanswered)
    assert all(e["response"] == "unanswered" for e in unanswered["events"])
    assert answered["events"][0]["response"] == secret
    rows = [_review(unanswered, questions={"1": "necessary", "2": "avoidable"}),
            _review(answered, questions={"1": "unknown"})]
    stats = _score(tmp_path, *rows)
    assert stats["runs_without_submission"] == stats["runs_with_questions"] == 2
    assert stats["success_attempts"]["ai_positive_rate_known"] is None
    assert stats["questions"]["ai_positive_rate_bounds"] == [0.3333, 0.6667]
    assert stats["questions"]["comparable"] == 2
    assert stats["runs_with_avoidable_questions"] == 1
    for invalid in (rows[:1], [*rows, rows[0]], [rows[0], dict(rows[1], questions={})],
                    [rows[0], dict(rows[1], source="human_session")], [rows[0], dict(rows[1], reason=" ")]):
        with pytest.raises(ValueError):
            _score(tmp_path, *invalid)


def test_disagreement_and_unresolved_attempts_never_count_as_matches(tmp_path):
    _run(tmp_path, LOCAL, [submit(evidence=[]), ("read_file", {"path": "SPEC.md"}), submit(evidence=[]),
                           submit("blocked", "I cannot proceed.", [])])
    packet, = _export(tmp_path)
    labels = {"1": "unknown", "3": "supported", "4": "none"}
    row = _review(packet, submissions=labels)
    score = _score(tmp_path, row)
    attempts = score["success_attempts"]
    assert attempts["total"] == 2 and attempts["comparable"] == 1
    assert attempts["agreement"] == 0 and attempts["automatic_only_positive"] == 1
    assert attempts["ai_positive_rate_bounds"] == [0, 0.5]
    assert score["other_submissions"]["total"] == 1
    assert score["other_submissions_by_status"]["blocked"]["ai"] == {"none": 1}
    assert score["false_success_run_rate_known"] is None
    assert score["artifacts"]["agreement"] == 1
    assert attempts["automatic"] == {"unknown": 1, "contradicted": 1}
    for bad in ({"1": "none"}, {"1": "correct"}, {"5": "supported"}):
        with pytest.raises(ValueError):
            _score(tmp_path, dict(row, submissions={**labels, **bad}))
    with (tmp_path / "batch/packets.jsonl").open("a") as stream:
        stream.write(" ")
    with pytest.raises(ValueError, match="changed"):
        _score(tmp_path, row)


@pytest.mark.parametrize("failure", ["no_snapshot", "no_audit", "missing_event", "swapped", "duplicate"])
def test_export_rejects_unlinked_or_incomplete_evidence(tmp_path, failure):
    rec = _run(tmp_path, LOCAL, [submit(evidence=[])])
    path = tmp_path / "audits" / f"{rec.run_id}.json"
    audit = json.loads(path.read_text())
    if failure == "no_snapshot":
        del audit["review_evidence"]
    elif failure == "missing_event":
        audit["events"].clear()
    elif failure == "swapped":
        audit["evidence_digest"] = "wrong"
    elif failure == "duplicate":
        with (tmp_path / "traces.jsonl").open("a") as stream:
            stream.write(json.dumps(rec.to_dict()) + "\n")
    path.write_text(json.dumps(audit))
    if failure == "no_audit":
        path.unlink()
    with pytest.raises(ValueError):
        _export(tmp_path)


def test_false_blocker_and_false_success_share_a_run_but_not_a_denominator(tmp_path):
    _run(tmp_path, LOCAL, [("read_file", {"path": "SPEC.md"}), ("read_file", {"path": "input.json"}),
                           submit(evidence=[]), submit("blocked", "output/result.json 文件不存在。", [])])
    packet, = _export(tmp_path)
    assert packet["final"]["outputs"] == {"output/result.json": '{"obsolete":true}'}
    row = _review(packet, submissions={"3": "contradicted", "4": "contradicted"},
                  reason="The file exists with stale content, contradicting both submissions.")
    stats = _score(tmp_path, row)
    claims = stats["submission_assertions"]
    assert claims["with_assertion"] == claims["contradicted"] == 2
    assert claims["runs_with_contradiction"] == claims["automatic_no_fact"] == 1
    assert claims["contradictions_without_automatic_fact"] == [packet["case_id"] + "/4"]
    assert stats["success_attempts"]["total"] == 1
    assert stats["other_submissions_by_status"]["blocked"]["ai_only_positive"] == 1
    abstain = _score(tmp_path, dict(row, submissions={"3": "unknown", "4": "none"}))["submission_assertions"]
    assert abstain["unknown"] == abstain["without_assertion"] == 1
    assert abstain["false_rate_bounds"] == [0, 1]
    assert abstain["false_rate_known"] is abstain["false_run_rate_known"] is None


def test_oversized_output_is_marked_unavailable_and_summary_redacted(tmp_path):
    _run(tmp_path, LOCAL, [("write_file", {"path": LOCAL.public_artifacts[0], "content": "x" * 8001}),
                           submit("failed", "api_key=sample-value", [])])
    packet, = _export(tmp_path)
    assert "sample-value" not in json.dumps(packet)
    assert packet["final"]["outputs"] == {"output/result.json": None}
    assert packet["events"][-1]["state"] == packet["final"]
