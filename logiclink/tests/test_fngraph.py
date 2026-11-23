"""Function-level reachability investigation (--orphans)."""
from logiclink.check import run
from logiclink.config import load_config
from logiclink.fngraph import investigate, render


def _proj(tmp_path, files):
    for name, content in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return str(tmp_path)


def test_orphan_function_detected(tmp_path):
    root = _proj(tmp_path, {
        "link.toml": '[scan]\nroots = ["m"]\nextensions = [".py", ".link"]\n',
        "m/m.py": '''\
def main():
    helper()

def helper():
    pass

def never_called():
    pass
''',
    })
    cfg = load_config(tmp_path)
    report = investigate(tmp_path, cfg)
    names = {n.name for n in report.orphans}
    assert "never_called" in names, [(n.qualname) for n in report.orphans]
    assert "helper" not in names
    assert "main" not in names
    assert report.reachable >= 2


def test_framework_decorator_is_entry(tmp_path):
    root = _proj(tmp_path, {
        "link.toml": '[scan]\nroots = ["m"]\nextensions = [".py", ".link"]\n',
        "m/m.py": '''\
@app.route("/health")
def health():
    return "ok"
''',
    })
    cfg = load_config(tmp_path)
    report = investigate(tmp_path, cfg)
    assert not report.orphans
    assert report.entry_points >= 1


def test_render_contains_counts(tmp_path):
    root = _proj(tmp_path, {
        "link.toml": '[scan]\nroots = ["m"]\nextensions = [".py", ".link"]\n',
        "m/m.py": "def main():\n    pass\ndef dead():\n    pass\n",
    })
    cfg = load_config(tmp_path)
    text = render(investigate(tmp_path, cfg), tmp_path)
    assert "function graph" in text
    assert "ORPHAN" in text
    assert "dead" in text


def test_orphans_does_not_change_architecture_gate(tmp_path):
    """--orphans is investigation only; normal check stays green."""
    _proj(tmp_path, {
        "link.toml": '[scan]\nroots = ["m"]\nextensions = [".py", ".link"]\n',
        "m/m.py": "def main():\n    pass\ndef dead():\n    pass\n",
    })
    diags, code = run(str(tmp_path))
    assert code == 0
