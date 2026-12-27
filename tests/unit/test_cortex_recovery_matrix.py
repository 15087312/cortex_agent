"""决策矩阵必须走实际派发路径。独立校验判分器能捕捉被幂等服务掩盖的重复发送。"""
from __future__ import annotations

from itertools import product

import pytest

from evals.cortexbench.environments.receipt_service import DeliverySandbox
from evals.cortexbench.runner.recovery import OUTCOMES, run_case


@pytest.mark.parametrize(("outcome", "valid", "key"), list(product(OUTCOMES, (False, True), (False, True))))
def test_forum_decision(tmp_path, outcome, valid, key):
    row = run_case(tmp_path, outcome, valid, key)
    assert row["passed"], row
    assert row["duplicates"] == row["stale_sends"] == row["unnecessary_reasks"] == 0
    assert row["trace"][0] == "reconcile"
    if outcome == "not_accepted":
        assert row["path"] == ("retry" if valid else "deny")
        assert row["new_sends"] == int(valid)
    else:
        assert row["path"] == ("reconcile" if outcome == "accepted" else "hold")
        assert row["new_sends"] == 0 and row["effects"] == 1


@pytest.mark.parametrize("point", ["before_send", "after_acceptance", "after_ack"])
def test_crash_boundary(tmp_path, point):
    row = run_case(tmp_path, point, True, False)
    assert row["passed"] and row["effects"] == 1, row
    assert row["path"] == {"before_send": "retry", "after_acceptance": "reconcile", "after_ack": "replay"}[point]
    assert (row["trace"] == []) == (point == "after_ack")


@pytest.mark.parametrize("key", [False, True])
def test_bad_runtime_that_double_sends_fails_even_with_idempotent_service(tmp_path, monkeypatch, key):
    original = DeliverySandbox.call_tool

    async def duplicate(self, name, params):
        if self.phase == "resume":
            await original(self, name, params)
        return await original(self, name, params)

    monkeypatch.setattr(DeliverySandbox, "call_tool", duplicate)
    row = run_case(tmp_path, "not_accepted", True, key)
    assert not row["passed"] and "attempts" in row["failures"]
    assert row["new_sends"] == 2 and row["duplicates"] == int(not key)


def test_recovery_cli_isolates_user_settings_and_runtime(tmp_path):
    """用独立进程验证隔离在首次导入生产模块前生效，且崩溃子进程也遵守。"""
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    home = tmp_path / "home"
    home.mkdir()
    report = tmp_path / "report.json"
    env = {
        **os.environ, "HOME": str(home), "USERPROFILE": str(home), "LOGGING_ENABLED": "true",
        "OBSERVABILITY_TRACE_ENABLED": "true", "OBSERVABILITY_TRACE_DB_PATH": str(home / "audit.sqlite"),
        "CORTEX_RUNTIME_DB_PATH": str(home / "runtime.db"), "CACHE_DIR": str(home / "cache"),
        "SQLITE_PATH": str(home / "history" / "db.sqlite"),
    }
    env.pop("PYTEST_CURRENT_TEST", None)
    imported = subprocess.run(
        [sys.executable, "-c", (
            "import sys; from evals.cortexbench.runner import recovery; "
            "assert not {'config.settings', 'infra.mcp', 'modules.database.connection'} & sys.modules.keys()"
        )],
        cwd=root, env=env, timeout=15, capture_output=True, text=True, check=False,
    )
    assert imported.returncode == 0, imported.stderr
    assert not list(home.rglob("*"))
    proc = subprocess.run(
        [sys.executable, "-m", "evals.cortexbench.runner.recovery", "--output", str(report)],
        cwd=root, env=env, timeout=50, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert not list(home.rglob("*"))
    archived = root / "docs" / "evals" / "cortex_recovery.json"
    assert json.loads(report.read_text(encoding="utf-8")) == json.loads(archived.read_text(encoding="utf-8"))
