"""Structural atoms: package-only files get honest coverage without fake code.

Empty ``__init__.py`` files have no callable/branch/return to witness an atom.
Before ``no_evidence``, the only way to annotate them was to inject a dummy
function/import — i.e. code written to satisfy the checker. A structural atom
declares that the declaration itself is the coverage; it must still be an
explicit, config-driven opt-in (not a silent skip), so other atoms keep their
evidence requirement.
"""
from logiclink.check import run
from logiclink.config import AtomRule


def test_atom_rule_parses_no_evidence(tmp_path):
    from logiclink.config import load_config

    (tmp_path / "link.toml").write_text(
        '[atoms.Structure]\nno_evidence = true\n', encoding="utf-8"
    )
    cfg = load_config(tmp_path)
    assert cfg.atoms["Structure"].no_evidence is True
    assert cfg.atoms["Structure"].calls == []


def test_structural_block_needs_no_evidence(tmp_path):
    (tmp_path / "link.toml").write_text(
        '[scan]\nroots = ["."]\n[atoms.Structure]\nno_evidence = true\n',
        encoding="utf-8",
    )
    (tmp_path / "empty_pkg.py").write_text(
        "# @link:block EmptyPkg = Structure\n", encoding="utf-8"
    )
    diags, code = run(str(tmp_path))
    assert code == 0, [(d.code, d.message) for d in diags]
    assert not [d for d in diags if d.code == "E002"]


def test_ordinary_atom_still_requires_evidence(tmp_path):
    """no_evidence must not weaken other atoms' E002 gate."""
    (tmp_path / "link.toml").write_text(
        '[scan]\nroots = ["."]\n[atoms.Structure]\nno_evidence = true\n'
        '[atoms.Think]\ncalls = ["llm.invoke"]\n',
        encoding="utf-8",
    )
    (tmp_path / "m.py").write_text(
        "# @link:block M = Think\n", encoding="utf-8"
    )
    diags, code = run(str(tmp_path))
    assert code == 1
    assert [d for d in diags if d.code == "E002" and "Think" in d.message]


def test_atom_rule_default_is_false():
    assert AtomRule().no_evidence is False


def _write_project(tmp_path, src: str):
    (tmp_path / "link.toml").write_text(
        '[scan]\nroots = ["."]\n'
        '[atoms.Guard]\nrequires_branch = true\n'
        '[atoms.Retrieve]\ncalls = ["retrieve"]\n'
        '[atoms.Structure]\nno_evidence = true\n',
        encoding="utf-8",
    )
    (tmp_path / "m.py").write_text(src, encoding="utf-8")
    return str(tmp_path)


def test_structural_child_does_not_break_parent_composition(tmp_path):
    root = _write_project(tmp_path, '''\
# @link:block Parent = Guard
def parent(x):
    # @link:block Child = Structure
    helper()
    if x:
        return 1
''')
    diags, code = run(root)
    assert code == 0, [(d.code, d.message) for d in diags]
    assert not [d for d in diags if d.code in ("E002", "E004")]


def test_structural_block_does_not_truncate_parent_interval(tmp_path):
    root = _write_project(tmp_path, '''\
# @link:block Parent = Guard
def parent(x):
    # @link:block Child = Structure
    helper()
    if x:
        return 1
''')
    diags, code = run(root)
    assert code == 0, [(d.code, d.message) for d in diags]
    assert not [d for d in diags if d.code == "E002" and "Parent" in d.message]


def test_structural_block_does_not_emit_w010(tmp_path):
    root = _write_project(tmp_path, '''\
# @link:block Child = Structure
def child():
    retrieve()
''')
    diags, code = run(root)
    assert code == 0, [(d.code, d.message) for d in diags]
    assert not [d for d in diags if d.code == "W010"]
