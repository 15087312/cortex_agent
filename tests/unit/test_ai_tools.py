import inspect
"""ai_tools 测试（此前 13% 覆盖）：代码校验 / 创建 / 列表 / 删除"""
import json
from unittest.mock import MagicMock, patch

import pytest

from infra.tool_manager.tools import ai_tools as at


GOOD_CODE = "def my_tool(a, b):\n    return a + b\n"


@pytest.fixture
def real_dynamic_tool(tmp_path, monkeypatch):
    """真 create_tool → 真 ToolRegistry + tmp_path 持久化，测试后清理。"""
    path = tmp_path / "ai_tools.json"
    monkeypatch.setattr(at, "_AI_TOOLS_FILE", path)
    name = "test_dynamic_tool"
    code = f"def {name}(a):\n    return a\n"
    assert "创建成功" in at.create_tool(name, "真工具", code)
    yield name, path
    at.ToolRegistry.unregister(name)


# ── _validate_tool_code ─────────────────────────────────────────────────────

def test_validate_empty():
    assert at._validate_tool_code("", "f") == "代码不能为空"


def test_validate_syntax_error():
    r = at._validate_tool_code("def f(:\n", "f")
    assert "语法错误" in r


def test_validate_missing_function():
    r = at._validate_tool_code("def other():\n    pass\n", "my_tool")
    assert "必须包含函数定义" in r


def test_validate_forbids_import():
    r = at._validate_tool_code("import os\ndef my_tool():\n    return 1\n", "my_tool")
    assert "import" in r


def test_validate_forbids_eval():
    r = at._validate_tool_code("def my_tool():\n    return eval('1')\n", "my_tool")
    assert "eval" in r


def test_validate_forbids_open():
    r = at._validate_tool_code("def my_tool():\n    return open('f')\n", "my_tool")
    assert "open" in r


def test_validate_forbids_os_system():
    r = at._validate_tool_code("def my_tool():\n    import os\n    os.system('ls')\n", "my_tool")
    assert "import" in r or "system" in r


def test_validate_ok():
    assert at._validate_tool_code(GOOD_CODE, "my_tool") is None


# ── create_tool ──────────────────────────────────────────────────────────────

def test_create_tool_success(monkeypatch, tmp_path):
    # 真编译 + 真注册 + 真持久化：断言工具真在注册表、真落了文件
    monkeypatch.setattr(at, "_AI_TOOLS_FILE", tmp_path / "ai_tools.json")
    name = "test_create_tool_real"
    code = f"def {name}(a):\n    return a\n"
    try:
        r = at.create_tool(tool_name=name, description="测试工具", code=code)
        assert "创建成功" in r
        info = at.ToolRegistry.get_tool(name)
        assert info is not None and info.source == "dynamic"
        saved = json.loads((tmp_path / "ai_tools.json").read_text(encoding="utf-8"))
        assert name in saved and saved[name]["description"] == "测试工具"
    finally:
        at.ToolRegistry.unregister(name)


def test_create_tool_missing_name():
    assert "tool_name 不能为空" in at.create_tool(tool_name="", description="d", code=GOOD_CODE)


def test_create_tool_missing_description():
    assert "description 不能为空" in at.create_tool(tool_name="x", description="", code=GOOD_CODE)


def test_create_tool_bad_params(monkeypatch):
    r = at.create_tool(tool_name="x", description="d", code=GOOD_CODE, params="not-json")
    assert "JSON" in r


def test_create_tool_invalid_code():
    # 无对应函数定义 → 校验失败
    r = at.create_tool(tool_name="x", description="d", code="def other():\n    return 1\n")
    assert "代码验证失败" in r


def test_create_tool_register_fail(monkeypatch):
    monkeypatch.setattr(at, "_create_and_register", lambda *a, **k: {"success": False, "error": "冲突"})
    r = at.create_tool(tool_name="my_tool", description="d", code=GOOD_CODE)
    assert "注册失败" in r


# ── list / delete ────────────────────────────────────────────────────────────

def test_list_my_tools_empty(monkeypatch):
    monkeypatch.setattr(at.ToolRegistry, "list_tools", lambda: {})
    r = at.list_my_tools()
    assert "尚未创建" in r


def test_delete_tool_missing_name():
    assert "不能为空" in at.delete_tool("")


def test_delete_tool_not_exists(monkeypatch):
    monkeypatch.setattr(at.ToolRegistry, "get_tool", lambda n: None)
    r = at.delete_tool("ghost")
    assert "不存在" in r


def test_delete_tool_success(real_dynamic_tool):
    name, path = real_dynamic_tool
    r = at.delete_tool(name)
    assert "已成功删除" in r
    assert at.ToolRegistry.get_tool(name) is None
    assert name not in json.loads(path.read_text(encoding="utf-8"))


# ── edit_tool / 持久化 ──────────────────────────────────────────────────────

def test_edit_tool_success(real_dynamic_tool):
    name, path = real_dynamic_tool
    code = f"def {name}(a, b):\n    return a + b\n"
    r = at.edit_tool(tool_name=name, description="新描述", code=code)
    assert "成功" in r or "更新" in r
    assert at.ToolRegistry.get_tool(name).description == "新描述"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved[name]["description"] == "新描述"


def test_edit_tool_missing_name():
    assert "不能为空" in at.edit_tool(tool_name="")


def test_edit_tool_not_exists(monkeypatch):
    monkeypatch.setattr(at.ToolRegistry, "get_tool", lambda n: None)
    r = at.edit_tool(tool_name="ghost", description="d", code=GOOD_CODE)
    assert "不存在" in r


def test_add_remove_persisted(monkeypatch):
    from infra.tool_manager.tools import ai_tools as _at
    store = {}
    def fake_save(tools):
        store.clear()
        store.update(tools)
    monkeypatch.setattr(_at, "_load_persisted", lambda: dict(store))
    monkeypatch.setattr(_at, "_save_persisted", fake_save)
    _at._add_persisted("t1", {"name": "t1"})
    assert "t1" in store
    assert _at._remove_persisted("t1") is True
    assert "t1" not in store


# ── 安全回归：顶层非字面量赋值阻断 + 子进程隔离与超时 ─────────────────────────

def test_validate_allows_top_level_pure_constant():
    code = "FACTOR = 2\nNAMES = ('a', 'b')\ndef my_tool(x):\n    return x * FACTOR\n"
    assert at._validate_tool_code(code, "my_tool") is None


def test_validate_forbids_top_level_non_constant_assign():
    bomb = "X = 9 ** 9 ** 9\ndef my_tool():\n    return 1\n"
    r = at._validate_tool_code(bomb, "my_tool")
    assert r is not None and "纯字面量常量" in r

    call_assign = "X = list(range(10))\ndef my_tool():\n    return len(X)\n"
    r2 = at._validate_tool_code(call_assign, "my_tool")
    assert r2 is not None and "纯字面量常量" in r2


def test_sandboxed_tool_runs_in_subprocess_and_times_out(tmp_path, monkeypatch):
    monkeypatch.setattr(at, "_AI_TOOLS_FILE", tmp_path / "ai_tools.json")
    monkeypatch.setattr(at, "_TOOL_EXEC_TIMEOUT_SECONDS", 1.0)
    ok_name = "test_sandbox_add"
    hang_name = "test_sandbox_hang"
    try:
        assert "创建成功" in at.create_tool(
            ok_name, "加法", f"def {ok_name}(a, b):\n    return a + b\n"
        )
        ok_info = at.ToolRegistry.get_tool(ok_name)
        assert ok_info is not None
        assert ok_info.func(19, 23) == 42

        assert "创建成功" in at.create_tool(
            hang_name, "死循环", f"def {hang_name}():\n    while True:\n        pass\n"
        )
        hang_info = at.ToolRegistry.get_tool(hang_name)
        assert hang_info is not None
        with pytest.raises(TimeoutError):
            hang_info.func()
    finally:
        at.ToolRegistry.unregister(ok_name)
        at.ToolRegistry.unregister(hang_name)



def test_sandboxed_tool_print_does_not_corrupt_json(tmp_path, monkeypatch):
    monkeypatch.setattr(at, "_AI_TOOLS_FILE", tmp_path / "ai_tools.json")
    name = "test_sandbox_print"
    try:
        assert "创建成功" in at.create_tool(
            name,
            "打印测试",
            f"def {name}(x):\n    print('debug line')\n    return x + 1\n",
        )
        info = at.ToolRegistry.get_tool(name)
        assert info is not None
        assert info.func(41) == 42
    finally:
        at.ToolRegistry.unregister(name)


def test_build_signature_preserves_literal_defaults():
    code = 'def sample(a: int, b: int = 5, c: str = "hi", *, d: bool = True):\n    return a\n'
    sig = at._build_signature_from_ast(code, "sample")
    assert sig is not None
    assert sig.parameters["a"].default is inspect.Parameter.empty
    assert sig.parameters["b"].default == 5
    assert sig.parameters["c"].default == "hi"
    assert sig.parameters["d"].default is True


def test_sandbox_env_strips_secrets(monkeypatch):
    monkeypatch.setenv("SIMPLE_API_KEY", "super-secret-key")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    env = at._sandbox_env()
    assert "SIMPLE_API_KEY" not in env
    assert "OPENAI_API_KEY" not in env
    assert env["PYTHONIOENCODING"] == "utf-8"
