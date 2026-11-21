"""E007/E008/E009 成对回归：应触发 + 不应触发。

这三条规则此前零测试——CHECKER_AUDIT.md 警告过「规则空转不会被发现」。
"""
import textwrap

from logiclink.check import run


def write_proj(tmp_path, files):
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content), encoding="utf-8")
    return str(tmp_path)

TOML = textwrap.dedent(
    """\
    [scan]
    roots = ["."]
    exclude = []
    extensions = [".py"]

    [atoms.Retrieve]
    calls = ["fetch"]
    requires_import = ["requests"]
    requires_context = ["with"]
    forbidden_calls = ["eval"]
    """
)


def _codes(tmp_path, src):
    root = write_proj(tmp_path, {"link.toml": TOML, "s.py": textwrap.dedent(src)})
    diags, code = run(root)
    return [d.code for d in diags], diags, code


def test_e007_missing_import(tmp_path):
    """声明 Retrieve 但块内没 import requests → E007。"""
    src = """\
    # @link:block A = Retrieve
    def a():
        with open("x") as f:
            return fetch(f)
    """
    codes, diags, code = _codes(tmp_path, src)
    assert code == 1
    e007 = [d for d in diags if d.code == "E007" and "requests" in d.message]
    assert e007, [(d.code, d.message) for d in diags]


def test_e007_import_present_no_error(tmp_path):
    """块内 import requests → 不再报 E007（其余规则满足）。"""
    src = """\
    # @link:block A = Retrieve
    def a():
        import requests
        with open("x") as f:
            return fetch(f)
    """
    codes, diags, code = _codes(tmp_path, src)
    assert "E007" not in codes, [(d.code, d.message) for d in diags]
    assert code == 0, [(d.code, d.message) for d in diags]


def test_e008_missing_with_context(tmp_path):
    """声明 Retrieve 但缺 with 上下文 → E008。"""
    src = """\
    # @link:block A = Retrieve
    def a():
        import requests
        return fetch("x")
    """
    codes, diags, code = _codes(tmp_path, src)
    assert code == 1
    e008 = [d for d in diags if d.code == "E008" and "with" in d.message]
    assert e008, [(d.code, d.message) for d in diags]


def test_e008_with_context_present_no_error(tmp_path):
    """块内有 with → 不再报 E008。"""
    src = """\
    # @link:block A = Retrieve
    def a():
        import requests
        with open("x") as f:
            return fetch(f)
    """
    codes, diags, code = _codes(tmp_path, src)
    assert "E008" not in codes, [(d.code, d.message) for d in diags]
    assert code == 0


def test_e009_forbidden_call(tmp_path):
    """块内调用 forbidden_calls 里的 eval → E009。"""
    src = """\
    # @link:block A = Retrieve
    def a():
        import requests
        with open("x") as f:
            y = eval("1")
            return fetch(y)
    """
    codes, diags, code = _codes(tmp_path, src)
    assert code == 1
    e009 = [d for d in diags if d.code == "E009" and "eval" in d.message]
    assert e009, [(d.code, d.message) for d in diags]


def test_e009_no_forbidden_call_no_error(tmp_path):
    """块内不调用 eval → 不报 E009。"""
    src = """\
    # @link:block A = Retrieve
    def a():
        import requests
        with open("x") as f:
            return fetch(f)
    """
    codes, diags, code = _codes(tmp_path, src)
    assert "E009" not in codes, [(d.code, d.message) for d in diags]
    assert code == 0
