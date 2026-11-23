"""External analyzer federation (--audit)."""
from logiclink.audit import render, run_audit


def test_missing_tools_are_skipped_not_errors(tmp_path):
    results = run_audit(tmp_path, ["m"], tools=["definitely_not_an_analyzer"])
    assert len(results) == 1
    assert results[0].available is False
    assert "unknown analyzer" in results[0].error


def test_federated_results_have_counts(tmp_path):
    (tmp_path / "m.py").write_text("x = 1\n", encoding="utf-8")
    results = run_audit(tmp_path, ["m.py"], tools=["ruff", "vulture"])
    assert {r.tool for r in results} == {"ruff", "vulture"}
    for r in results:
        assert isinstance(r.count, int)
        assert r.count >= 0


def test_render_shows_skip_and_counts(tmp_path):
    results = run_audit(tmp_path, ["m"], tools=["not_a_tool", "ruff"])
    text = render(results, tmp_path)
    assert "SKIPPED" in text
    assert "ruff" in text
