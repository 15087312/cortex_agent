"""dev_tools 补充测试 — 运行类工具/复杂 AST 分支/目录工具 全路径覆盖"""
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from infra.tool_manager.tools import dev_tools as dt


def _run_result(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class TestPyRun:
    def test_success(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run",
                            lambda *a, **k: _run_result(0, "out", ""))
        r = dt._py_run(["compileall", "."])
        assert r["success"] is True
        assert r["stdout"] == "out"

    def test_timeout(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run",
                            MagicMock(side_effect=subprocess.TimeoutExpired("x", 1)))
        r = dt._py_run(["x"], timeout=1)
        assert r["success"] is False
        assert "超时" in r["error"]

    def test_file_not_found(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run",
                            MagicMock(side_effect=FileNotFoundError()))
        r = dt._py_run(["x"])
        assert r["success"] is False
        assert "未安装" in r["error"]

    def test_generic_exception(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run", MagicMock(side_effect=RuntimeError("boom")))
        r = dt._py_run(["x"])
        assert r["success"] is False
        assert "boom" in r["error"]


_EXT_SRC = '''import os
from typing import List

@decorator
def annotated(a: int, b: str) -> int:
    """doc"""
    return a

async def afunc(x):
    return x

class Base:
    pass

class Derived(Base):
    def method(self):
        pass
'''


def _write_ext(tmp_path):
    p = tmp_path / "sample.py"
    p.write_text(_EXT_SRC, encoding="utf-8")
    return p


class TestParseAstExt:
    def test_relative_path_resolves(self):
        r = dt.parse_ast("tests/conftest.py")
        assert r["success"] is True
        assert r["path"].endswith("tests/conftest.py")

    def test_decorators_and_annotations(self, tmp_path):
        p = _write_ext(tmp_path)
        r = dt.parse_ast(str(p))
        annotated = [f for f in r["functions"] if f["name"] == "annotated"][0]
        assert annotated["decorators"] == ["decorator"]
        derived = [c for c in r["classes"] if c["name"] == "Derived"][0]
        assert derived["bases"] == ["Base"]
        assert "method" in derived["methods"]

    def test_syntax_error(self, tmp_path):
        p = tmp_path / "bad.py"
        p.write_text("def f(:\n", encoding="utf-8")
        assert "语法错误" in dt.parse_ast(str(p))["error"]


class TestFindDefinitionExt:
    def test_async_function_type(self, tmp_path):
        _write_ext(tmp_path)
        r = dt.find_definition("afunc", path=str(tmp_path))
        assert r["success"] is True
        assert r["results"][0]["type"] == "async_function"

    def test_skips_pycache(self, tmp_path):
        _write_ext(tmp_path)
        cache = tmp_path / "__pycache__"
        cache.mkdir()
        (cache / "afunc.py").write_text("def afunc():\n    pass\n", encoding="utf-8")
        r = dt.find_definition("afunc", path=str(tmp_path))
        assert r["count"] == 1


class TestFindReferencesExt:
    def test_empty_name(self):
        assert "不能为空" in dt.find_references("")["error"]

    def test_skips_pycache(self, tmp_path):
        _write_ext(tmp_path)
        cache = tmp_path / "__pycache__"
        cache.mkdir()
        (cache / "afunc.py").write_text("afunc\n", encoding="utf-8")
        r = dt.find_references("annotated", path=str(tmp_path))
        assert r["success"] is True


class TestGetFunctionSignatureExt:
    def test_relative_path(self):
        r = dt.get_function_signature("tests/conftest.py", "register_capabilities")
        assert r["success"] is True
        assert r["function"] == "register_capabilities"

    def test_annotations(self, tmp_path):
        p = _write_ext(tmp_path)
        r = dt.get_function_signature(str(p), "annotated")
        assert r["args"][0]["name"] == "a"
        assert "type" in r["args"][0]
        assert r["returns"] == "int"
        assert r["docstring"] == "doc"

    def test_async_function(self, tmp_path):
        p = _write_ext(tmp_path)
        r = dt.get_function_signature(str(p), "afunc")
        assert r["success"] is True
        assert r["returns"] is None

    def test_missing_file(self):
        assert "不存在" in dt.get_function_signature("/不存在/x.py", "f")["error"]


class TestDependencyExt:
    def test_check_empty(self):
        assert "不能为空" in dt.check_dependency("")["error"]

    def test_install_empty(self):
        assert "不能为空" in dt.install_dependency("")["error"]

    def test_install_invalid_name(self):
        r = dt.install_dependency("rm -rf /")
        assert "格式不合法" in r["error"]

    def test_install_success_with_upgrade(self, monkeypatch):
        calls = []
        monkeypatch.setattr(dt.subprocess, "run",
                            lambda cmd, **k: (calls.append(cmd), _run_result(0, "installed", ""))[1])
        r = dt.install_dependency("requests", upgrade=True)
        assert r["success"] is True
        assert "--upgrade" in calls[0]

    def test_install_timeout(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run",
                            MagicMock(side_effect=subprocess.TimeoutExpired("x", 1)))
        r = dt.install_dependency("requests")
        assert "超时" in r["error"]

    def test_install_generic_exception(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run", MagicMock(side_effect=RuntimeError("boom")))
        r = dt.install_dependency("requests")
        assert "boom" in r["error"]

    def test_list_dependencies_real(self):
        r = dt.list_dependencies()
        assert r["success"] is True
        assert r["count"] >= 1

    def test_list_dependencies_exception(self, monkeypatch):
        import importlib.metadata as md
        monkeypatch.setattr(md, "distributions", MagicMock(side_effect=RuntimeError("boom")))
        r = dt.list_dependencies()
        assert "boom" in r["error"]


class TestRunTools:
    def test_run_pytest_with_args(self, monkeypatch):
        calls = []
        monkeypatch.setattr(dt.subprocess, "run",
                            lambda cmd, **k: (calls.append(cmd), _run_result(0, "PASSED\nPASSED\nFAILED"))[1])
        r = dt.run_pytest(path="tests", verbose=False, args="-x --tb=short")
        assert r["success"] is True
        assert r["passed"] == 2
        assert r["failed"] == 1
        assert "-v" not in calls[0]
        assert "-x" in calls[0]

    def test_run_pytest_timeout(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run",
                            MagicMock(side_effect=subprocess.TimeoutExpired("x", 1)))
        r = dt.run_pytest()
        assert "超时" in r["error"]

    def test_run_pytest_not_found(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run",
                            MagicMock(side_effect=FileNotFoundError()))
        r = dt.run_pytest()
        assert "pytest 未安装" in r["error"]

    def test_run_pytest_generic(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run", MagicMock(side_effect=RuntimeError("boom")))
        r = dt.run_pytest()
        assert "boom" in r["error"]

    def test_run_ruff_with_issues(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run",
                            lambda cmd, **k: _run_result(1, "x.py:1:2 E501 line too long\n", ""))
        r = dt.run_ruff(path="x.py")
        assert r["success"] is False
        assert r["issues_count"] == 1

    def test_run_ruff_not_found(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run",
                            MagicMock(side_effect=FileNotFoundError()))
        r = dt.run_ruff()
        assert "ruff 未安装" in r["error"]

    def test_run_ruff_generic(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run", MagicMock(side_effect=RuntimeError("boom")))
        r = dt.run_ruff()
        assert "boom" in r["error"]

    def test_run_black_empty_path(self):
        assert "路径不能为空" in dt.run_black("")["error"]

    def test_run_black_would_reformat(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run",
                            lambda cmd, **k: _run_result(1, "would reformat", ""))
        r = dt.run_black("x.py")
        assert r["would_reformat"] is True

    def test_run_black_not_found(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run",
                            MagicMock(side_effect=FileNotFoundError()))
        r = dt.run_black("x.py")
        assert "black 未安装" in r["error"]

    def test_run_black_generic(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run", MagicMock(side_effect=RuntimeError("boom")))
        r = dt.run_black("x.py")
        assert "boom" in r["error"]


class TestDebugCode:
    def test_empty_code(self):
        assert "不能为空" in dt.debug_code("")["error"]

    def test_success_with_steps(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run",
                            lambda cmd, **k: _run_result(0, '__DEBUG_RESULT__[{"line": 3}]', ""))
        r = dt.debug_code("x = 1")
        assert r["success"] is True
        assert r["steps"] == [{"line": 3}]

    def test_success_without_marker(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run", lambda cmd, **k: _run_result(0, "plain output", ""))
        r = dt.debug_code("x = 1")
        assert r["success"] is True
        assert r["stdout"] == "plain output"

    def test_exception(self, monkeypatch):
        monkeypatch.setattr(dt.subprocess, "run", MagicMock(side_effect=RuntimeError("boom")))
        r = dt.debug_code("x = 1")
        assert "boom" in r["error"]


class TestCodeQuality:
    def test_complexity(self, tmp_path):
        p = tmp_path / "c.py"
        p.write_text("""def simple():
    return 1

def complex_fn(a):
    if a:
        for i in range(a):
            while i:
                break
    return a
""", encoding="utf-8")
        r = dt.calculate_cyclomatic_complexity(str(p))
        assert r["success"] is True
        by_name = {x["name"]: x for x in r["results"]}
        assert by_name["simple"]["complexity"] == 1
        assert by_name["complex_fn"]["complexity"] >= 4

    def test_complexity_missing_file(self):
        assert "不存在" in dt.calculate_cyclomatic_complexity("/不存在/x.py")["error"]

    def test_complexity_relative(self):
        r = dt.calculate_cyclomatic_complexity("tests/conftest.py")
        assert r["success"] is True

    def test_complexity_syntax_error(self, tmp_path):
        p = tmp_path / "bad.py"
        p.write_text("def f(:\n", encoding="utf-8")
        assert "语法错误" in dt.calculate_cyclomatic_complexity(str(p))["error"]

    def test_smells(self, tmp_path):
        p = tmp_path / "smell.py"
        p.write_text("def long(a1, a2, a3, a4, a5, a6):\n"
                     + "".join("    x = %d\n" % i for i in range(60)), encoding="utf-8")
        r = dt.detect_code_smells(str(p))
        assert r["success"] is True
        types = {s["type"] for s in r["smells"]}
        assert "long_function" in types
        assert "too_many_params" in types
        assert "missing_docstring" in types

    def test_smells_missing_file(self):
        assert "不存在" in dt.detect_code_smells("/不存在/x.py")["error"]

    def test_generate_documentation(self, tmp_path):
        p = _write_ext(tmp_path)
        r = dt.generate_documentation(str(p), function_name="annotated")
        assert r["success"] is True
        assert r["total"] == 1
        assert "annotated" in r["documentation"][0]["generated_docstring"]

    def test_generate_documentation_all(self, tmp_path):
        p = _write_ext(tmp_path)
        r = dt.generate_documentation(str(p))
        assert r["success"] is True
        assert r["total"] >= 3

    def test_generate_documentation_missing(self):
        assert "不存在" in dt.generate_documentation("/不存在/x.py")["error"]


class TestDirectoryTree:
    def _make_tree(self, tmp_path):
        (tmp_path / "a.txt").write_text("a", encoding="utf-8")
        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "b.txt").write_text("b", encoding="utf-8")
        (tmp_path / "__pycache__").mkdir()
        (tmp_path / ".hidden").write_text("h", encoding="utf-8")

    def test_basic(self, tmp_path):
        self._make_tree(tmp_path)
        r = dt.directory_tree(str(tmp_path), max_depth=3)
        assert r["success"] is True
        assert "a.txt" in r["tree"]
        assert "sub/" in r["tree"]
        assert "__pycache__" not in r["tree"]
        assert ".hidden" not in r["tree"]

    def test_default_depth_is_one(self, tmp_path):
        # 默认只列一层：顶层文件/目录可见，第二层不显示
        self._make_tree(tmp_path)
        r = dt.directory_tree(str(tmp_path))
        assert r["success"] is True
        assert r["max_depth"] == 1
        assert "a.txt" in r["tree"]
        assert "sub/" in r["tree"]
        assert "b.txt" not in r["tree"]

    def test_include_hidden(self, tmp_path):
        self._make_tree(tmp_path)
        r = dt.directory_tree(str(tmp_path), include_hidden=True)
        assert ".hidden" in r["tree"]

    def test_exclude_patterns(self, tmp_path):
        self._make_tree(tmp_path)
        r = dt.directory_tree(str(tmp_path), exclude_patterns=["sub"])
        assert "sub" not in r["tree"]

    def test_max_depth_clamped(self, tmp_path):
        self._make_tree(tmp_path)
        r = dt.directory_tree(str(tmp_path), max_depth=99)
        assert r["max_depth"] == 6
        r2 = dt.directory_tree(str(tmp_path), max_depth=0)
        assert r2["max_depth"] == 1

    def test_relative_path(self):
        r = dt.directory_tree("tests")
        assert r["success"] is True

    def test_missing_path(self, tmp_path):
        r = dt.directory_tree(str(tmp_path / "missing"))
        assert "路径不存在" in r["error"]

    def test_not_dir(self, tmp_path):
        p = tmp_path / "f.txt"
        p.write_text("x", encoding="utf-8")
        r = dt.directory_tree(str(p))
        assert "不是目录" in r["error"]

    def test_default_excludes_noise_dirs(self, tmp_path):
        # 默认排除 node_modules/dist/build 等噪音目录，避免输出被撑爆
        (tmp_path / "node_modules").mkdir()
        (tmp_path / "node_modules" / "x.js").write_text("x", encoding="utf-8")
        (tmp_path / "dist").mkdir()
        (tmp_path / "build").mkdir()
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "main.py").write_text("x", encoding="utf-8")
        r = dt.directory_tree(str(tmp_path), max_depth=3)
        assert "node_modules" not in r["tree"]
        assert "dist" not in r["tree"]
        assert "build" not in r["tree"]
        assert "main.py" in r["tree"]

    def test_permission_error(self, tmp_path, monkeypatch):
        self._make_tree(tmp_path)
        monkeypatch.setattr(dt.Path, "iterdir", MagicMock(side_effect=PermissionError("denied")))
        r = dt.directory_tree(str(tmp_path))
        assert r["success"] is True
        assert "[权限拒绝]" in r["tree"]

    def test_os_error(self, tmp_path, monkeypatch):
        self._make_tree(tmp_path)
        monkeypatch.setattr(dt.Path, "iterdir", MagicMock(side_effect=OSError("io")))
        r = dt.directory_tree(str(tmp_path))
        assert "[读取错误]" in r["tree"]


class TestListDirectory:
    def test_success(self, tmp_path):
        (tmp_path / "a.txt").write_text("a", encoding="utf-8")
        (tmp_path / "sub").mkdir()
        r = dt.list_directory(str(tmp_path))
        assert r["success"] is True
        assert r["files"] == ["a.txt"]
        assert r["directories"] == ["sub/"]
        assert r["total"] == 2

    def test_missing(self):
        assert "路径不存在" in dt.list_directory("/不存在/x")["error"]

    def test_not_dir(self, tmp_path):
        p = tmp_path / "f.txt"
        p.write_text("x", encoding="utf-8")
        assert "不是目录" in dt.list_directory(str(p))["error"]

    def test_permission_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(dt.Path, "iterdir", MagicMock(side_effect=PermissionError("denied")))
        r = dt.list_directory(str(tmp_path))
        assert "权限拒绝" in r["error"]


class TestReadWriteTextFile:
    def test_read_success(self, tmp_path):
        p = tmp_path / "a.py"
        p.write_text("content", encoding="utf-8")
        r = dt.read_text_file(str(p))
        assert r["success"] is True
        assert r["content"] == "content"
        assert r["truncated"] is False

    def test_read_truncated(self, tmp_path):
        p = tmp_path / "a.py"
        p.write_text("x" * 100, encoding="utf-8")
        r = dt.read_text_file(str(p), max_length=10)
        assert r["truncated"] is True
        assert "[截断]" in r["content"]

    def test_read_missing(self):
        assert "文件不存在" in dt.read_text_file("/不存在/x.py")["error"]

    def test_read_not_file(self, tmp_path):
        assert "不是文件" in dt.read_text_file(str(tmp_path))["error"]

    def test_read_exception(self, tmp_path, monkeypatch):
        p = tmp_path / "a.py"
        p.write_text("x", encoding="utf-8")
        monkeypatch.setattr(dt.Path, "read_text", MagicMock(side_effect=OSError("boom")))
        r = dt.read_text_file(str(p))
        assert "读取失败" in r["error"]

    def test_write_empty_path(self):
        assert "path 不能为空" in dt.write_text_file("", "x")["error"]

    def test_write_no_overwrite(self, tmp_path):
        p = tmp_path / "a.py"
        p.write_text("old", encoding="utf-8")
        r = dt.write_text_file(str(p), "new", overwrite=False)
        assert "overwrite=False" in r["error"]
        assert p.read_text(encoding="utf-8") == "old"

    def test_write_success(self, tmp_path):
        p = tmp_path / "sub" / "a.py"
        r = dt.write_text_file(str(p), "new", overwrite=True)
        assert r["success"] is True
        assert p.read_text(encoding="utf-8") == "new"
        assert r["action"] == "created"

    def test_write_update(self, tmp_path):
        p = tmp_path / "a.py"
        p.write_text("old", encoding="utf-8")
        r = dt.write_text_file(str(p), "new")
        assert r["action"] == "updated"
        # 工具自述展示：更新时带上行级 diff（DiffCard 数据源）
        assert any(line.startswith("-") and "old" in line for line in r["diff"])
        assert any(line.startswith("+") and "new" in line for line in r["diff"])

    def test_write_diff_bounded(self, tmp_path):
        p = tmp_path / "a.py"
        p.write_text("\n".join(f"line{i}" for i in range(400)), encoding="utf-8")
        r = dt.write_text_file(str(p), "\n".join(f"new{i}" for i in range(400)))
        assert len(r["diff"]) <= dt._DIFF_MAX_LINES + 1
        assert r["diff"][-1].startswith("…")

    def test_write_exception(self, tmp_path, monkeypatch):
        p = tmp_path / "a.py"
        monkeypatch.setattr(dt.Path, "write_text", MagicMock(side_effect=OSError("boom")))
        r = dt.write_text_file(str(p), "x")
        assert "写入失败" in r["error"]


# ── 防御性分支：相对路径解析异常 / 文件级异常 / 循环边界 ─────────────────────

class TestParseAstDefensive:
    def test_relative_path_resolve_error(self, monkeypatch):
        monkeypatch.setattr(dt.Path, "resolve", MagicMock(side_effect=OSError("boom")))
        r = dt.parse_ast("some/relative.py")
        assert "路径无法解析" in r["error"]

    def test_generic_exception(self, tmp_path, monkeypatch):
        p = _write_ext(tmp_path)
        monkeypatch.setattr(dt.ast, "parse", MagicMock(side_effect=RuntimeError("boom")))
        r = dt.parse_ast(str(p))
        assert "boom" in r["error"]


class TestFindDefinitionDefensive:
    def test_skips_unparseable_file(self, tmp_path):
        _write_ext(tmp_path)
        (tmp_path / "broken.py").write_text("def f(:\n", encoding="utf-8")
        r = dt.find_definition("afunc", path=str(tmp_path))
        assert r["success"] is True


class TestFindReferencesDefensive:
    def test_many_results_returns_early(self, tmp_path):
        p = tmp_path / "refs.py"
        p.write_text("\n".join(["themarker"] * 35), encoding="utf-8")
        r = dt.find_references("themarker", path=str(tmp_path))
        assert r["count"] == 30

    def test_skips_unreadable_file(self, tmp_path):
        _write_ext(tmp_path)
        (tmp_path / "weird.py").mkdir()
        r = dt.find_references("annotated", path=str(tmp_path))
        assert r["success"] is True

    def test_outer_exception(self, tmp_path, monkeypatch):
        monkeypatch.setattr(dt.Path, "rglob", MagicMock(side_effect=RuntimeError("boom")))
        r = dt.find_references("x", path=str(tmp_path))
        assert "boom" in r["error"]


class TestGetFunctionSignatureDefensive:
    def test_empty_name(self):
        assert "不能为空" in dt.get_function_signature("/a.py", "")["error"]

    def test_relative_path_resolve_error(self, monkeypatch):
        monkeypatch.setattr(dt.Path, "resolve", MagicMock(side_effect=OSError("boom")))
        r = dt.get_function_signature("x/rel.py", "f")
        assert "路径无法解析" in r["error"]

    def test_generic_exception(self, tmp_path, monkeypatch):
        p = _write_ext(tmp_path)
        monkeypatch.setattr(dt.ast, "parse", MagicMock(side_effect=RuntimeError("boom")))
        r = dt.get_function_signature(str(p), "annotated")
        assert "boom" in r["error"]


class TestComplexityDefensive:
    def test_relative_path_resolve_error(self, monkeypatch):
        monkeypatch.setattr(dt.Path, "resolve", MagicMock(side_effect=OSError("boom")))
        r = dt.calculate_cyclomatic_complexity("x/rel.py")
        assert "路径无法解析" in r["error"]

    def test_generic_exception(self, tmp_path, monkeypatch):
        p = tmp_path / "c.py"
        p.write_text("def f():\n    return 1\n", encoding="utf-8")
        monkeypatch.setattr(dt.ast, "parse", MagicMock(side_effect=RuntimeError("boom")))
        r = dt.calculate_cyclomatic_complexity(str(p))
        assert "boom" in r["error"]


class TestSmellsDefensive:
    def test_relative_path_resolve_error(self, monkeypatch):
        monkeypatch.setattr(dt.Path, "resolve", MagicMock(side_effect=OSError("boom")))
        r = dt.detect_code_smells("x/rel.py")
        assert "路径无法解析" in r["error"]

    def test_class_without_docstring(self, tmp_path):
        p = tmp_path / "cls.py"
        p.write_text("class Foo:\n    pass\n", encoding="utf-8")
        r = dt.detect_code_smells(str(p))
        assert any(s["type"] == "missing_docstring" and s["name"] == "Foo" for s in r["smells"])

    def test_generic_exception(self, tmp_path, monkeypatch):
        p = tmp_path / "c.py"
        p.write_text("def f():\n    return 1\n", encoding="utf-8")
        monkeypatch.setattr(dt.ast, "parse", MagicMock(side_effect=RuntimeError("boom")))
        r = dt.detect_code_smells(str(p))
        assert "boom" in r["error"]


class TestGenerateDocumentationDefensive:
    def test_relative_path_resolve_error(self, monkeypatch):
        monkeypatch.setattr(dt.Path, "resolve", MagicMock(side_effect=OSError("boom")))
        r = dt.generate_documentation("x/rel.py")
        assert "路径无法解析" in r["error"]

    def test_generic_exception(self, tmp_path, monkeypatch):
        p = _write_ext(tmp_path)
        monkeypatch.setattr(dt.ast, "parse", MagicMock(side_effect=RuntimeError("boom")))
        r = dt.generate_documentation(str(p))
        assert "boom" in r["error"]


class TestDirectoryTreeDefensive:
    def test_no_path_uses_project_root(self):
        r = dt.directory_tree(max_depth=1)
        assert r["success"] is True
        assert r["max_depth"] == 1


class TestReadImageFile:
    def _png(self, path):
        from PIL import Image
        Image.new("RGB", (3, 2), (200, 30, 30)).save(path)
        return path

    def _fake_analyzer(self, monkeypatch, description="红色图片，宽 3 高 2", error=None, method="mock"):
        import infra.data_process.core.image_analyzer as ia
        fake = MagicMock()
        fake.model_type = method
        if error:
            fake.analyze = AsyncMock(return_value={"error": error})
        else:
            fake.analyze = AsyncMock(return_value={"description": description, "format": method})
        monkeypatch.setattr(ia, "get_default_analyzer", AsyncMock(return_value=fake))
        return fake

    async def test_read_image_success(self, tmp_path, monkeypatch):
        p = self._png(tmp_path / "a.png")
        fake = self._fake_analyzer(monkeypatch)
        r = await dt.read_image_file(str(p))
        assert r["success"] is True
        assert r["kind"] == "image"
        assert r["content"] == "红色图片，宽 3 高 2"
        assert r["description"] == r["content"]
        assert r["width"] == 3 and r["height"] == 2
        assert r["format"] == "png"
        assert r["method"] == "mock"
        fake.analyze.assert_awaited_once()

    async def test_read_image_custom_prompt_and_truncate(self, tmp_path, monkeypatch):
        p = self._png(tmp_path / "a.png")
        fake = self._fake_analyzer(monkeypatch, description="x" * 150)
        r = await dt.read_image_file(str(p), prompt="只转写文字", max_length=10)
        assert r["truncated"] is True
        assert "[截断]" in r["content"]
        assert fake.analyze.await_args.kwargs["prompt"] == "只转写文字"

    async def test_read_image_rejects_non_image_suffix(self, tmp_path):
        p = tmp_path / "a.txt"
        p.write_text("x", encoding="utf-8")
        r = await dt.read_image_file(str(p))
        assert "不是支持的图片格式" in r["error"]

    async def test_read_image_rejects_invalid_bytes(self, tmp_path):
        p = tmp_path / "a.png"
        p.write_bytes(b"not an image")
        r = await dt.read_image_file(str(p))
        assert "不是有效图片" in r["error"]

    async def test_read_image_missing(self, tmp_path):
        r = await dt.read_image_file(str(tmp_path / "nope.png"))
        assert "文件不存在" in r["error"]

    async def test_read_image_analyzer_error(self, tmp_path, monkeypatch):
        p = self._png(tmp_path / "a.png")
        self._fake_analyzer(monkeypatch, error="视觉后端不可用")
        r = await dt.read_image_file(str(p))
        assert r["success"] is False
        assert "视觉后端不可用" in r["error"]

    async def test_read_image_empty_description(self, tmp_path, monkeypatch):
        p = self._png(tmp_path / "a.png")
        self._fake_analyzer(monkeypatch, description="")
        r = await dt.read_image_file(str(p))
        assert r["success"] is False
        assert "没有返回可用描述" in r["error"]

    def test_read_text_file_points_to_image_tool(self, tmp_path):
        p = self._png(tmp_path / "a.png")
        r = dt.read_text_file(str(p))
        assert "read_image_file" in r["error"]
        assert r["hint"] == "read_image_file"


# ── 基础工具改进（P0/P1/P2） ──────────────────────────────────────────────

class TestToolImprovements:
    def test_run_pytest_parses_summary(self, monkeypatch):
        monkeypatch.setattr(
            dt.subprocess, "run",
            lambda cmd, **k: _run_result(0, "5 passed, 2 failed in 1.20s"),
        )
        r = dt.run_pytest(verbose=False)
        assert r["passed"] == 5
        assert r["failed"] == 2

    def test_list_dependencies_from_requirements(self, tmp_path):
        (tmp_path / "requirements.txt").write_text(
            "# comment\nflask>=2.0\nrequests==2.31\n", encoding="utf-8"
        )
        r = dt.list_dependencies(str(tmp_path))
        assert r["success"] is True
        assert len(r["dependencies"]) == 2
        assert r["dependencies"][0]["source"] == "requirements.txt"

    def test_list_dependencies_from_pyproject(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname="x"\ndependencies=["click>=8", "rich"]\n', encoding="utf-8"
        )
        r = dt.list_dependencies(str(tmp_path / "pyproject.toml"))
        assert r["success"] is True
        assert any(d["name"] == "click" for d in r["dependencies"])

    def test_read_text_file_line_range_and_numbers(self, tmp_path):
        p = tmp_path / "a.py"
        p.write_text("l1\nl2\nl3\nl4", encoding="utf-8")
        r = dt.read_text_file(str(p), start_line=2, end_line=3, with_line_numbers=True)
        assert r["content"] == "     2  l2\n     3  l3"
        assert r["total_lines"] == 4
        assert r["end_line"] == 3

    def test_read_text_file_rejects_binary(self, tmp_path):
        p = tmp_path / "a.bin"
        p.write_bytes(b"\x00\x01binary")
        r = dt.read_text_file(str(p))
        assert "二进制" in r["error"]

    def test_write_text_file_max_bytes(self, tmp_path):
        p = tmp_path / "a.txt"
        r = dt.write_text_file(str(p), "x" * 100, max_bytes=10)
        assert "内容过大" in r["error"]
        assert not p.exists()

    def test_write_text_file_backup(self, tmp_path):
        p = tmp_path / "a.txt"
        p.write_text("old", encoding="utf-8")
        r = dt.write_text_file(str(p), "new", backup=True)
        assert r["success"] is True
        assert r["backup_path"].endswith(".bak")
        assert (tmp_path / "a.txt.bak").read_text(encoding="utf-8") == "old"

    def test_list_directory_entries_metadata(self, tmp_path):
        (tmp_path / "a.txt").write_text("a", encoding="utf-8")
        r = dt.list_directory(str(tmp_path))
        assert r["entries"][0]["type"] == "file"
        assert "size" in r["entries"][0]

    def test_directory_tree_can_disable_default_excludes(self, tmp_path):
        (tmp_path / "node_modules").mkdir()
        (tmp_path / "node_modules" / "x.js").write_text("x")
        r1 = dt.directory_tree(str(tmp_path), max_depth=2)
        assert "node_modules" not in r1["tree"]
        r2 = dt.directory_tree(str(tmp_path), max_depth=2, use_default_excludes=False)
        assert "node_modules" in r2["tree"]

    def test_js_parse_ast(self, tmp_path):
        p = tmp_path / "a.ts"
        p.write_text(
            "import x from 'y'\nexport function hello(a, b) { return a }\nclass Foo {}\nconst bar = 1\n",
            encoding="utf-8",
        )
        r = dt.parse_ast(str(p))
        assert r["language"] == "js/ts"
        assert any(f["name"] == "hello" for f in r["functions"])
        assert any(c["name"] == "Foo" for c in r["classes"])

    def test_js_find_definition_and_signature(self, tmp_path):
        p = tmp_path / "a.js"
        p.write_text("export function hello(a, b) { return a }\n", encoding="utf-8")
        d = dt.find_definition("hello", path=str(tmp_path))
        assert d["count"] >= 1
        s = dt.get_function_signature(str(p), "hello")
        assert [a["name"] for a in s["args"]] == ["a", "b"]

    def test_find_references_truncated_flag(self, tmp_path):
        p = tmp_path / "a.py"
        p.write_text("\n".join(["marker"] * 40), encoding="utf-8")
        r = dt.find_references("marker", path=str(tmp_path), limit=5)
        assert r["count"] == 5
        assert r["total"] == 40
        assert r["truncated"] is True

    def test_read_multiple_files(self, tmp_path):
        (tmp_path / "a.txt").write_text("A", encoding="utf-8")
        (tmp_path / "b.txt").write_text("B", encoding="utf-8")
        r = dt.read_multiple_files(f"{tmp_path/'a.txt'},{tmp_path/'b.txt'}")
        assert r["read"] == 2
        assert [x["content"] for x in r["results"]] == ["A", "B"]

    def test_npm_run_and_install(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            dt.subprocess, "run",
            lambda cmd, **k: (calls.append(cmd), _run_result(0, "ok"))[1],
        )
        r1 = dt.npm_run("build", cwd="frontend", args="--mode x")
        assert r1["success"] is True
        assert calls[-1][:3] == ["npm", "run", "build"]
        r2 = dt.npm_install("vite@5", cwd="frontend", dev=True)
        assert r2["success"] is True
        assert "--save-dev" in calls[-1]

    def test_calc_expr_secure(self):
        from infra.tool_manager.tools import calculator
        assert calculator.calc_expr("sqrt(16) + 2 * pi").split(" = ")[-1] not in ("", None)
        assert "不支持" in calculator.calc_expr("__import__('os').system('echo hi')")

    def test_tools_search_includes_params(self):
        from infra.tool_manager.tools.tools_search import tools_search
        r = tools_search(keyword="read_text_file")
        assert r["count"] >= 1
        assert "path" in r["tools"][0]["params"]


async def test_transcribe_audio_rejects_oversize(monkeypatch, tmp_path):
    """音频大小上限必须在加载 Whisper 前就拒绝，避免大文件把内存打爆。"""
    import sys
    import types
    from unittest.mock import AsyncMock

    fake_mod = types.ModuleType("infra.data_process.core.speech_recognizer")

    class FakeRecognizer:
        def __init__(self, *a, **kw):
            self.initialize = AsyncMock()

    fake_mod.SpeechRecognizer = FakeRecognizer
    monkeypatch.setitem(sys.modules, "infra.data_process.core.speech_recognizer", fake_mod)

    from infra.tool_manager.tools import perception_tools
    p = tmp_path / "big.wav"
    p.write_bytes(b"x" * 64)
    r = await perception_tools.transcribe_audio(file_path=str(p), max_bytes=16)
    assert "过大" in r["error"]
