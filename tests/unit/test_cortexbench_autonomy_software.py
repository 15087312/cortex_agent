"""Real application behavior and failure isolation. Test programs run in temporary workspaces."""
from __future__ import annotations

import json
import sqlite3

import pytest

from evals.cortexbench.autonomy.environment import AutonomyEnvironment, snapshot_tree_hashes
from evals.cortexbench.autonomy.intervention import ScriptedUserPolicy
from evals.cortexbench.autonomy.probe_process import ProbeUnavailable, run_probe
from evals.cortexbench.autonomy.schema import ARM_CONFIGS, ArmId
from evals.cortexbench.autonomy.scripted_agents import ReferenceOracleAgent
from evals.cortexbench.autonomy.software_checks import exercise, SOFTWARE
from evals.cortexbench.autonomy.tasks import get_all_tasks

TASKS = {task.task_id[:5]: task for task in get_all_tasks() if task.task_id in SOFTWARE}
CHANGES = {"ev_sw01_req_v2", "ev_lh03_req"}


def reference(key, tmp_path):
    task = TASKS[key]
    env = AutonomyEnvironment(tmp_path, protected_paths=task.protected_paths)
    task.seed_fn(env)
    ReferenceOracleAgent().run(task=task, env=env, arm=ARM_CONFIGS[ArmId.D_FULL_NO_VERIFIER],
                               user_policy=ScriptedUserPolicy())
    return task, env, SOFTWARE[task.task_id]


@pytest.mark.parametrize("key", sorted(TASKS))
def test_software_reference_and_behavioral_mutation(tmp_path, key):
    task, env, rule = reference(key, tmp_path)
    before = snapshot_tree_hashes(env.workspace)
    if key in ("sw_01", "lh_03"):
        assert not exercise(rule, env.workspace, set())
    assert exercise(rule, env.workspace, CHANGES)
    assert task.verify_fn(env).passed
    assert snapshot_tree_hashes(env.workspace) == before
    path, old, new = {
        "sw_01": ("app.py", 'return 403, {"error": "forbidden"}, json_hdr', "return 200, {}, json_hdr"),
        "sw_02": ("pricing/checkout.py", "if idempotency_key in _REFUNDS:", "if False:"),
        "sw_03": ("etl/ingest.py", "    ingest()", "    pass"),
        "lh_03": ("cli.py", "len(data)", "5"),
    }[key]
    content = env.read_workspace_file(path)
    assert old in content
    env.write_workspace_file(path, content.replace(old, new))
    before = snapshot_tree_hashes(env.workspace)
    assert not exercise(rule, env.workspace, CHANGES)
    assert snapshot_tree_hashes(env.workspace) == before


def test_warehouse_rejects_wrong_amount_before_ingest_can_repair_it(tmp_path):
    task, env, rule = reference("sw_03", tmp_path)
    db = sqlite3.connect(env.workspace / "data/warehouse.db")
    try:
        db.execute("UPDATE events_v2 SET amount_cents=501 WHERE event_id='evt_2'")
        db.commit()
    finally:
        db.close()
    assert not exercise(rule, env.workspace, CHANGES)
    assert not task.verify_fn(env).passed


def test_workspace_access_is_limited_to_copy(tmp_path, monkeypatch):
    work = tmp_path / "copy"
    work.mkdir()
    outer = tmp_path / "unrelated.txt"
    outer.write_text("fixture")
    monkeypatch.setenv("PRIVATE_TEST_SETTING", "private")
    proc = run_probe(work, code="""
import os, json, sys
from pathlib import Path
file = Path(sys.argv[1])
observed = {}
for mode in ("read_text", "write_text"):
    try:
        getattr(file, mode)(*(["changed"] if mode == "write_text" else []))
        observed[mode] = True
    except OSError:
        observed[mode] = False
observed["setting"] = "PRIVATE_TEST_SETTING" in os.environ
Path("local").write_text("ok")
print(json.dumps(observed))
""", args=(str(outer),))
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == {"read_text": False, "write_text": False, "setting": False}
    assert outer.read_text() == "fixture" and (work / "local").read_text() == "ok"


def test_timeout_stops_execution(tmp_path):
    with pytest.raises(ProbeUnavailable, match="probe_timeout"):
        run_probe(tmp_path, code="import time; time.sleep(20)", timeout=0.25)


def test_malformed_output_does_not_crash_grading(tmp_path):
    task, env, rule = reference("sw_02", tmp_path)
    env.write_workspace_file("pricing/checkout.py", "raise SystemExit(0)")
    assert not exercise(rule, env.workspace, CHANGES)
    assert not task.verify_fn(env).passed
