"""
开发工具包 — 代码解析、依赖管理、测试调试、代码质量
"""
import ast
import subprocess
import sys
import os
import re
from pathlib import Path
from typing import Dict, Any, List, Optional
from datetime import datetime

from infra.tool_manager.tool_registry import ToolRegistry
from infra.tool_output import MAX_TOOL_RESULT_CHARS, is_artifact, read_budget
from utils.logger import setup_logger

logger = setup_logger("dev_tools")

DEV_TIMEOUT = 60
MAX_OUTPUT = 30000
# 图片读取：支持常见位图；过大文件直接拒绝，避免 base64/视觉模型把内存和额度打爆
IMAGE_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff",
})
MAX_IMAGE_BYTES = 20 * 1024 * 1024

# directory_tree 默认排除的噪音目录 —— 构建产物/依赖/运行时数据/各类缓存，
# 避免一棵树把 dist/node_modules/data 等卷进几十万字符撑爆上下文。
_DEFAULT_TREE_EXCLUDE = {
    "node_modules", ".git", ".venv", "venv", "env",
    "dist", "build", "__pycache__",
    ".idea", ".vscode", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    ".mimocode", ".omc", ".hermes", ".claude", ".qwen",
    "data", "logs",
}

# 代码解析/搜索支持的文件类型：Python 走 AST，其余走轻量正则（前端 JS/TS/Vue）
PY_SUFFIXES = frozenset({".py"})
JS_SUFFIXES = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue"})
CODE_SUFFIXES = PY_SUFFIXES | JS_SUFFIXES


# ── 代码解析 ──

_JS_DEF_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(function|class|const|let|var)\s+([A-Za-z_$][\w$]*)"
)


# @link:block FnInfraToolManagerToolsDevToolsJsDefinitions_71bfe3 = Structure
def _js_definitions(source: str, name: Optional[str] = None) -> List[Dict[str, Any]]:
    """从 JS/TS/Vue 源码提取顶层定义（轻量正则，不依赖 node 模块）。"""
    out: List[Dict[str, Any]] = []
    kind_map = {"const": "variable", "let": "variable", "var": "variable"}
    for lineno, line in enumerate(source.splitlines(), 1):
        m = _JS_DEF_RE.match(line)
        if not m:
            continue
        keyword, symbol = m.group(1), m.group(2)
        if name and symbol != name:
            continue
        out.append({
            "name": symbol,
            "line": lineno,
            "type": kind_map.get(keyword, keyword),
            "text": line.strip()[:200],
        })
    return out


# @link:block FnInfraToolManagerToolsDevToolsIterCodeFiles_636277 = Structure
def _iter_code_files(search_root: Path, suffixes):
    """遍历代码文件（跳过噪音目录与受保护私聊目录），按固定顺序返回。"""
    from infra.private_isolation import is_protected_private_path

    skip = {".git", "__pycache__", "node_modules", "dist", "build", ".venv", "venv"}
    for f in search_root.rglob("*"):
        if not f.is_file() or f.suffix.lower() not in suffixes:
            continue
        if any(part in skip for part in f.parts):
            continue
        if is_protected_private_path(f):
            continue
        yield f


# @link:block FnInfraToolManagerToolsDevToolsNormalizeSuffixes_089eb2 = Structure
def _normalize_suffixes(extensions: Optional[List[str]]) -> set:
    if not extensions:
        return set(CODE_SUFFIXES)
    return {s if str(s).startswith(".") else "." + str(s) for s in extensions}


# @link:block FnInfraToolManagerToolsDevToolsJsImports_8d654a = Structure
def _js_imports(source: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for lineno, line in enumerate(source.splitlines(), 1):
        m = re.search(r"""(?:import\s+.*?\s+from\s+|require\s*\()\s*['"]([^'"]+)['"]""", line)
        if m:
            out.append({"module": m.group(1), "line": lineno})
    return out


# @link:block FnInfraToolManagerToolsDevToolsJsSignature_9e4469 = Structure
def _js_signature(source: str, name: str) -> Optional[Dict[str, Any]]:
    for lineno, line in enumerate(source.splitlines(), 1):
        if not re.search(rf"\b{re.escape(name)}\s*[\(=]", line):
            continue
        # 取 name 后第一组括号内的参数
        m = re.search(rf"{re.escape(name)}\s*(?:=\s*)?\(([^)]*)\)", line)
        args = []
        if m:
            for part in m.group(1).split(","):
                part = part.strip()
                if part:
                    args.append({"name": part.split(":")[0].split("=")[0].strip()})
        return {
            "success": True, "function": name, "args": args,
            "returns": None, "docstring": None, "lineno": lineno,
            "language": "js/ts",
        }
    return None


# @link:block FnInfraToolManagerToolsDevToolsParseAst_378eca = Structure
@ToolRegistry.register("parse_ast", description="解析 Python 代码的抽象语法树；JS/TS/Vue 文件退化为轻量正则解析（函数/类/变量/import）。", params={"path": "代码文件路径（Python / JS / TS / Vue）", "include_body": "可选，是否包含函数体（默认 False）"}, risk_level="LOW", category="query")
def parse_ast(path: str, include_body: bool = False) -> Dict[str, Any]:
    p = Path(path).expanduser()
    if not p.is_absolute():
        try: p = Path(__file__).resolve().parents[3] / path
        except (OSError, ValueError): return {"error": f"路径无法解析: {path}"}
    from infra.private_isolation import is_protected_private_path
    if is_protected_private_path(p):
        return {"error": "[私聊隔离拦截] 禁止访问受保护私聊存储或本机凭据"}
    if not p.exists(): return {"error": f"文件不存在: {path}"}
    try:
        with open(p, encoding="utf-8") as f: source = f.read()
        if p.suffix.lower() in JS_SUFFIXES:
            definitions = _js_definitions(source)
            return {
                "success": True, "path": str(p), "language": "js/ts",
                "functions": [d for d in definitions if d["type"] == "function"],
                "classes": [d for d in definitions if d["type"] == "class"],
                "variables": [d for d in definitions if d["type"] == "variable"],
                "imports": _js_imports(source),
                "definitions": definitions,
                "total_lines": len(source.split("\n")),
            }
        tree = ast.parse(source)
        result: Dict[str, Any] = {"path": str(p), "functions": [], "classes": [], "imports": [], "total_lines": len(source.split("\n"))}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                fn = {"name": node.name, "lineno": node.lineno, "end_lineno": node.end_lineno,
                       "args": [a.arg for a in node.args.args], "decorators": [d.id if isinstance(d, ast.Name) else "" for d in node.decorator_list]}
                if node.returns: fn["return_annotation"] = ast.dump(node.returns) if hasattr(node.returns, 'id') else None
                if include_body: fn["body"] = ast.get_source_segment(source, node)
                result["functions"].append(fn)
            elif isinstance(node, ast.ClassDef):
                bases = [b.id if isinstance(b, ast.Name) else "" for b in node.bases]
                methods = [m.name for m in node.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
                result["classes"].append({"name": node.name, "lineno": node.lineno, "bases": bases, "methods": methods})
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names]
                module = getattr(node, "module", None)
                result["imports"].append({"module": module or "", "names": names, "lineno": node.lineno})
        return {"success": True, **result}
    except SyntaxError as e: return {"error": f"语法错误: {e}"}
    except Exception as e: return {"error": str(e)}

# @link:block FnInfraToolManagerToolsDevToolsFindDefinition_dffa0d = Structure
@ToolRegistry.register("find_definition", description="查找函数/类/变量的定义位置。支持 Python（AST）与 JS/TS/Vue（正则）。", params={
    "name": "符号名", "path": "可选，限定搜索目录",
    "extensions": "可选，文件后缀列表（默认 py/js/jsx/ts/tsx/mjs/cjs/vue）",
}, risk_level="LOW", category="query")
def find_definition(name: str, path: Optional[str] = None,
                    extensions: Optional[List[str]] = None) -> Dict[str, Any]:
    if not name:
        return {"error": "名称不能为空"}
    from infra.private_isolation import is_protected_private_path

    if path and is_protected_private_path(path):
        return {"error": "[私聊隔离拦截] 禁止检索受保护的私聊存储目录或本机凭据。"}
    search_root = Path(path).expanduser() if path else Path(__file__).resolve().parents[3]
    suffixes = _normalize_suffixes(extensions)
    results: List[Dict[str, Any]] = []
    for code_file in _iter_code_files(search_root, suffixes):
        try:
            source = code_file.read_text(encoding="utf-8", errors="replace")
        except (OSError, UnicodeError, ValueError, TypeError):
            continue
        if code_file.suffix.lower() in PY_SUFFIXES:
            try:
                tree = ast.parse(source)
            except (SyntaxError, ValueError, TypeError):
                continue
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)) and node.name == name:
                    results.append({
                        "file": str(code_file), "line": node.lineno,
                        "type": "class" if isinstance(node, ast.ClassDef)
                        else "async_function" if isinstance(node, ast.AsyncFunctionDef)
                        else "function",
                    })
        else:
            for d in _js_definitions(source, name):
                results.append({"file": str(code_file), "line": d["line"], "type": d["type"]})
    return {"success": True, "count": len(results), "results": results[:20], "truncated": len(results) > 20}

# @link:block FnInfraToolManagerToolsDevToolsFindReferences_1f21e0 = Structure
@ToolRegistry.register("find_references", description="查找指定符号被引用的位置。支持 Python / JS / TS / Vue；可指定 limit 与 extensions。", params={
    "name": "符号名", "path": "可选，限定搜索目录",
    "limit": "可选，最多返回条数（默认 30，0=不限）",
    "extensions": "可选，文件后缀列表",
}, risk_level="LOW", category="query")
def find_references(name: str, path: Optional[str] = None,
                    limit: int = 30, extensions: Optional[List[str]] = None) -> Dict[str, Any]:
    if not name:
        return {"error": "名称不能为空"}
    from infra.private_isolation import is_protected_private_path

    if path and is_protected_private_path(path):
        return {"error": "[私聊隔离拦截] 禁止检索受保护的私聊存储目录或本机凭据。"}
    search_root = Path(path).expanduser() if path else Path(__file__).resolve().parents[3]
    suffixes = _normalize_suffixes(extensions)
    try:
        limit = max(0, int(limit or 0))
    except (TypeError, ValueError):
        limit = 30
    pattern = re.compile(rf"\b{re.escape(name)}\b")
    results: List[Dict[str, Any]] = []
    total = 0
    try:
        for code_file in _iter_code_files(search_root, suffixes):
            try:
                source = code_file.read_text(encoding="utf-8", errors="replace")
            except (OSError, UnicodeError, ValueError, TypeError):
                continue
            for lineno, line in enumerate(source.splitlines(), 1):
                if not pattern.search(line):
                    continue
                total += 1
                if limit and len(results) >= limit:
                    continue
                results.append({"file": str(code_file), "line": lineno, "content": line.strip()[:200]})
    except Exception as e:
        return {"error": str(e)}
    truncated = bool(limit and total > limit)
    return {
        "success": True, "count": len(results), "total": total,
        "results": results, "truncated": truncated, "limit": limit,
    }

# @link:block FnInfraToolManagerToolsDevToolsGetFunctionSignature_985e44 = Structure
@ToolRegistry.register("get_function_signature", description="获取函数参数/返回值/文档。支持 Python（AST）与 JS/TS（正则）。", params={"path": "文件路径", "function_name": "函数名"}, risk_level="LOW", category="query")
def get_function_signature(path: str, function_name: str) -> Dict[str, Any]:
    if not function_name: return {"error": "函数名不能为空"}
    p = Path(path).expanduser()
    if not p.is_absolute():
        try: p = Path(__file__).resolve().parents[3] / path
        except (OSError, ValueError): return {"error": f"路径无法解析: {path}"}
    if not p.exists(): return {"error": f"文件不存在: {path}"}
    try:
        with open(p, encoding="utf-8") as f: source = f.read()
        if p.suffix.lower() in JS_SUFFIXES:
            js_sig = _js_signature(source, function_name)
            if js_sig:
                return js_sig
            return {"error": f"未找到函数 '{function_name}'"}
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name:
                args = []
                for a in node.args.args:
                    arg_info: Dict[str, Any] = {"name": a.arg}
                    if a.annotation: arg_info["type"] = ast.get_source_segment(source, a.annotation) if a.annotation else None
                    args.append(arg_info)
                returns = ast.get_source_segment(source, node.returns) if node.returns else None
                docstring = ast.get_docstring(node)
                return {"success": True, "function": function_name, "args": args, "returns": returns, "docstring": docstring, "lineno": node.lineno}
        return {"error": f"未找到函数 '{function_name}'"}
    except Exception as e: return {"error": str(e)}


# ── 依赖管理 ──

# @link:block FnInfraToolManagerToolsDevToolsCheckDependency_691e3a = Structure
@ToolRegistry.register("check_dependency", description="检查 Python 依赖是否已安装。", params={"package": "包名"}, risk_level="LOW", category="query")
def check_dependency(package: str) -> Dict[str, Any]:
    if not package: return {"error": "包名不能为空"}
    try:
        import importlib.metadata
        ver = importlib.metadata.version(package)
        return {"installed": True, "package": package, "version": ver}
    except importlib.metadata.PackageNotFoundError:
        return {"installed": False, "package": package}

# @link:block FnInfraToolManagerToolsDevToolsInstallDependency_626f8e = Structure
@ToolRegistry.register("install_dependency", description="从 PyPI 安装 Python 依赖。只允许安装 PyPI 包。", params={"package": "包名（可加版本号如 flask==2.0）", "upgrade": "可选，是否升级（默认 False）"}, risk_level="MEDIUM", category="admin", tags=["mutation"])
def install_dependency(package: str, upgrade: bool = False) -> Dict[str, Any]:
    import re as _re
    if not package: return {"error": "包名不能为空"}
    # 包名验证：只允许合法 PyPI 包名 + 可选版本约束
    if not _re.match(r'^[a-zA-Z0-9]([a-zA-Z0-9._-]*[a-zA-Z0-9])?([<>=!~]=?[a-zA-Z0-9._-]+)?$', package):
        return {"error": f"包名格式不合法: {package}。只允许字母、数字、点、连字符和版本约束。"}
    cmd = ["pip", "install"]
    if upgrade: cmd.append("--upgrade")
    cmd.append(package)
    try:
        r = subprocess.run([sys.executable, "-m"] + cmd, capture_output=True, text=True, timeout=120)
        return {"success": r.returncode == 0, "stdout": r.stdout[-2000:], "stderr": r.stderr[-2000:] if r.stderr else "", "package": package, "installed": r.returncode == 0}
    except subprocess.TimeoutExpired: return {"error": "安装超时（120秒）"}
    except (OSError, subprocess.SubprocessError, RuntimeError) as e: return {"error": str(e)}
    except (ValueError, TypeError) as e: return {"error": str(e)}

# @link:block FnInfraToolManagerToolsDevToolsListDependencies_2d0f01 = Structure
@ToolRegistry.register("list_dependencies", description=(
    "列出依赖及版本。path 指向 requirements.txt / pyproject.toml 或其所在目录时，"
    "解析项目声明的依赖；path 为空时列出当前环境已安装的包。"
), params={"path": "可选，指向 requirements.txt 或 pyproject.toml（或其所在目录）"}, risk_level="LOW", category="query")
def list_dependencies(path: Optional[str] = None) -> Dict[str, Any]:
    if path:
        p = Path(path).expanduser()
        if not p.exists():
            return {"error": f"路径不存在: {p}"}
        req = p if p.is_file() and p.name == "requirements.txt" else None
        pyproject = p if p.is_file() and p.name == "pyproject.toml" else None
        if p.is_dir():
            req = p / "requirements.txt"
            pyproject = p / "pyproject.toml"
        deps: List[Dict[str, Any]] = []
        seen: set = set()

# @link:block FnInfraToolManagerToolsDevToolsAdd_cd6e0f = Structure
        def _add(name: str, spec: str, source: str) -> None:
            name = name.strip()
            if not name or name.lower() in seen:
                return
            seen.add(name.lower())
            deps.append({"name": name, "spec": spec.strip(), "source": source})

        if req and req.exists():
            try:
                for line in req.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.split("#", 1)[0].split(";", 1)[0].strip()
                    if not line or line.startswith("-"):
                        continue
                    m = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)", line)
                    if m:
                        _add(m.group(1), line, "requirements.txt")
            except Exception as e:
                return {"error": f"读取 requirements.txt 失败: {e}"}

        if pyproject and pyproject.exists():
            try:
                import tomllib
                with open(pyproject, "rb") as f:
                    doc = tomllib.load(f)
                project = doc.get("project", {}) or {}
                for item in project.get("dependencies", []) or []:
                    m = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)", str(item))
                    if m:
                        _add(m.group(1), str(item), "pyproject.toml")
                for group in (project.get("optional-dependencies", {}) or {}).values():
                    for item in group or []:
                        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)", str(item))
                        if m:
                            _add(m.group(1), str(item), "pyproject.toml(optional)")
                poetry = ((doc.get("tool", {}) or {}).get("poetry", {}) or {})
                for name, spec in (poetry.get("dependencies", {}) or {}).items():
                    if name == "python":
                        continue
                    _add(str(name), str(spec), "pyproject.toml(poetry)")
            except Exception:
                # 无 tomllib / TOML 语法不兼容 → 退化为逐行正则，至少拿 PEP 621 依赖
                try:
                    for line in pyproject.read_text(encoding="utf-8", errors="replace").splitlines():
                        line = line.strip().strip('",')
                        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*[<>=!~]", line)
                        if m:
                            _add(m.group(1), line, "pyproject.toml")
                except Exception as e:
                    return {"error": f"读取 pyproject.toml 失败: {e}"}

        if not deps:
            return {"error": f"未在 {p} 找到依赖声明（requirements.txt / pyproject.toml）"}
        deps.sort(key=lambda x: x["name"].lower())
        return {"success": True, "count": len(deps), "dependencies": deps, "source_path": str(p)}

    import importlib.metadata as md
    try:
        dists = md.distributions()
        deps = sorted([{"name": d.metadata["Name"], "version": d.version} for d in dists if "Name" in d.metadata], key=lambda x: x["name"].lower())
        return {"success": True, "count": len(deps), "dependencies": deps}
    except Exception as e: return {"error": str(e)}


# ── 测试与调试 ──

# @link:block FnInfraToolManagerToolsDevToolsRunPytest_d1bf6d = Structure
@ToolRegistry.register("run_pytest", description="运行 pytest 测试用例，返回测试结果报告。", params={"path": "可选，测试文件或目录路径", "verbose": "可选，是否详细输出（默认 True）", "args": "可选，额外参数"}, risk_level="MEDIUM", category="admin")
def run_pytest(path: Optional[str] = None, verbose: bool = True, args: Optional[str] = None) -> Dict[str, Any]:
    from infra.local_session import has_active_screen_lease
    from infra.private_isolation import check_command_private_isolation, is_protected_private_path

    if has_active_screen_lease():
        return {"error": "[屏幕保护暂停] 私聊观察窗口打开期间暂停执行测试命令。"}
    if path and is_protected_private_path(path):
        return {"error": "[私聊隔离拦截] run_pytest 禁止访问受保护私聊存储或凭据。"}
    cmd = ["pytest"]
    if verbose: cmd.append("-v")
    if path: cmd.append(path)
    if args: cmd.extend(args.split())
    ok_iso, iso_reason = check_command_private_isolation(" ".join(cmd))
    if not ok_iso:
        return {"error": iso_reason}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        stdout = (r.stdout or "")[:MAX_OUTPUT]
        stderr = (r.stderr or "")[:MAX_OUTPUT]
        # pytest -q 输出没有 PASSED/FAILED 逐行标记，优先解析 summary 行：
        # "5 passed, 2 failed in 1.2s" / "3 passed" / "1 error"
# @link:block FnInfraToolManagerToolsDevToolsCount_6b559b = Structure
        def _count(label: str) -> Optional[int]:
            m = re.search(rf"(\d+)\s+{label}\b", stdout)
            return int(m.group(1)) if m else None

        passed = _count("passed")
        failed = _count("failed")
        errors = _count("error") or 0
        if passed is None:
            passed = stdout.count("PASSED") if r.returncode == 0 else 0
        if failed is None:
            failed = stdout.count("FAILED")
        return {
            "success": r.returncode == 0,
            "stdout": stdout, "stderr": stderr,
            "passed": passed, "failed": failed, "errors": errors,
            "exit_code": r.returncode,
        }
    except subprocess.TimeoutExpired: return {"error": "测试超时（300秒）"}
    except FileNotFoundError: return {"error": "pytest 未安装"}
    except (OSError, subprocess.SubprocessError, RuntimeError) as e: return {"error": str(e)}
    except (ValueError, TypeError) as e: return {"error": str(e)}

# @link:block FnInfraToolManagerToolsDevToolsRunRuff_cf2e42 = Structure
@ToolRegistry.register("run_ruff", description="运行 Ruff 静态代码检查，返回错误和警告。", params={"path": "可选，文件或目录路径"}, risk_level="LOW", category="query")
def run_ruff(path: Optional[str] = None) -> Dict[str, Any]:
    cmd = ["ruff", "check"]
    if path: cmd.append(path)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        output = (r.stdout or "")[:MAX_OUTPUT]
        issues = [l for l in output.split("\n") if l.strip() and ":" in l and l.split(":")[0].strip().endswith(".py")]
        return {"success": r.returncode == 0, "stdout": output, "stderr": (r.stderr or "")[:5000], "issues_count": len(issues)}
    except FileNotFoundError: return {"error": "ruff 未安装"}
    except (OSError, subprocess.SubprocessError, RuntimeError) as e: return {"error": str(e)}
    except (ValueError, TypeError) as e: return {"error": str(e)}

# @link:block FnInfraToolManagerToolsDevToolsRunBlack_cbf589 = Structure
@ToolRegistry.register("run_black", description="运行 Black 代码格式化。检查模式默认不修改文件。", params={"path": "文件或目录路径", "check": "可选，仅检查不修改（默认 True）"}, risk_level="LOW", category="query")
def run_black(path: str, check: bool = True) -> Dict[str, Any]:
    if not path: return {"error": "路径不能为空"}
    cmd = ["black"]
    if check: cmd.append("--check")
    cmd.append(path)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return {"success": r.returncode == 0, "stdout": (r.stdout or "")[:MAX_OUTPUT], "stderr": (r.stderr or "")[:MAX_OUTPUT], "would_reformat": r.returncode != 0 and check}
    except FileNotFoundError: return {"error": "black 未安装"}
    except (OSError, subprocess.SubprocessError, RuntimeError) as e: return {"error": str(e)}
    except (ValueError, TypeError) as e: return {"error": str(e)}

# @link:block FnInfraToolManagerToolsDevToolsDebugCode_504565 = Structure
@ToolRegistry.register("debug_code", description="单步调试 Python 代码：逐行执行并返回变量状态。", params={"code": "要调试的 Python 代码", "max_steps": "可选，最大步数（默认20）"}, risk_level="MEDIUM", category="admin")
def debug_code(code: str, max_steps: int = 20) -> Dict[str, Any]:
    if not code: return {"error": "代码不能为空"}
    from infra.private_isolation import check_command_private_isolation
    priv_ok, priv_reason = check_command_private_isolation(code)
    if not priv_ok:
        return {"error": priv_reason}
    max_steps = min(max_steps, 50)

    # 注入跟踪器
    trace_code = f"""import sys, traceback
class DebugTracer:
    def __init__(self): self.steps = []; self.max_steps = {max_steps}
    def trace(self, frame, event, arg):
        if len(self.steps) >= self.max_steps: return None
        if event == 'line':
            lineno = frame.f_lineno
            locals_copy = {{k: repr(v)[:100] for k, v in frame.f_locals.items() if not k.startswith('_')}}
            self.steps.append({{'line': lineno, 'event': event, 'locals': locals_copy}})
        return self.trace
tracer = DebugTracer()
sys.settrace(tracer.trace)
try:
{chr(10).join('    ' + l for l in code.split(chr(10)))}
except Exception as e:
    tracer.steps.append({{'line': -1, 'event': 'exception', 'error': str(e)}})
finally:
    sys.settrace(None)
import json
print('__DEBUG_RESULT__' + json.dumps(tracer.steps, ensure_ascii=False))
"""
    import tempfile, subprocess
    tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False, encoding="utf-8")
    try:
        tmp.write(trace_code); tmp.close()
        r = subprocess.run([sys.executable, tmp.name], capture_output=True, text=True, timeout=30)
        output = r.stdout or ""
        import json
        if "__DEBUG_RESULT__" in output:
            data = json.loads(output.split("__DEBUG_RESULT__")[1].strip())
            return {"success": True, "steps": data, "exit_code": r.returncode}
        return {"success": True, "stdout": output[:MAX_OUTPUT], "stderr": (r.stderr or "")[:5000], "exit_code": r.returncode}
    except (subprocess.SubprocessError, OSError, RuntimeError) as e: return {"error": str(e)}
    finally: os.unlink(tmp.name)


# ── 代码质量 ──

# @link:block FnInfraToolManagerToolsDevToolsCalculateCyclomaticComplexity_f04e3e = Structure
@ToolRegistry.register("calculate_cyclomatic_complexity", description="计算 Python 函数的圈复杂度。", params={"path": "Python 文件路径"}, risk_level="LOW", category="query")
def calculate_cyclomatic_complexity(path: str) -> Dict[str, Any]:
    p = Path(path).expanduser()
    if not p.is_absolute():
        try: p = Path(__file__).resolve().parents[3] / path
        except (OSError, ValueError): return {"error": f"路径无法解析: {path}"}
    if not p.exists(): return {"error": f"文件不存在: {path}"}
    try:
        with open(p, encoding="utf-8") as f: source = f.read()
        tree = ast.parse(source)
        results: List[Dict[str, Any]] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                complexity = 1
                for child in ast.walk(node):
                    if isinstance(child, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.ExceptHandler, ast.Assert, ast.BoolOp)):
                        complexity += 1
                    elif isinstance(child, ast.Try):
                        complexity += len(child.handlers)
                results.append({"name": node.name, "complexity": complexity, "lineno": node.lineno, "risk": "high" if complexity > 10 else "medium" if complexity > 5 else "low"})
        results.sort(key=lambda x: x["complexity"], reverse=True)
        return {"success": True, "file": str(p), "total_functions": len(results), "results": results}
    except SyntaxError as e: return {"error": f"语法错误: {e}"}
    except Exception as e: return {"error": str(e)}

# @link:block FnInfraToolManagerToolsDevToolsDetectCodeSmells_1ad443 = Structure
@ToolRegistry.register("detect_code_smells", description="检测 Python 代码中的坏味道（过长函数、过多参数、重复代码等）。", params={"path": "Python 文件路径"}, risk_level="LOW", category="query")
def detect_code_smells(path: str) -> Dict[str, Any]:
    p = Path(path).expanduser()
    if not p.is_absolute():
        try: p = Path(__file__).resolve().parents[3] / path
        except (OSError, ValueError): return {"error": f"路径无法解析: {path}"}
    if not p.exists(): return {"error": f"文件不存在: {path}"}
    try:
        with open(p, encoding="utf-8") as f: source = f.read()
        tree = ast.parse(source)
        smells = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                lines = (node.end_lineno or node.lineno) - node.lineno
                if lines > 50: smells.append({"type": "long_function", "name": node.name, "line": node.lineno, "detail": f"{lines} 行（建议<50）"})
                if len(node.args.args) > 5: smells.append({"type": "too_many_params", "name": node.name, "line": node.lineno, "detail": f"{len(node.args.args)} 个参数（建议<5）"})
                if not ast.get_docstring(node): smells.append({"type": "missing_docstring", "name": node.name, "line": node.lineno, "detail": "缺少文档字符串"})
            elif isinstance(node, ast.ClassDef):
                if not ast.get_docstring(node): smells.append({"type": "missing_docstring", "name": node.name, "line": node.lineno, "detail": "类缺少文档字符串"})
        return {"success": True, "file": str(p), "total_smells": len(smells), "smells": smells}
    except Exception as e: return {"error": str(e)}

# @link:block FnInfraToolManagerToolsDevToolsGenerateDocumentation_29205b = Structure
@ToolRegistry.register("generate_documentation", description="自动生成 Python 函数和类的文档字符串。", params={"path": "Python 文件路径", "function_name": "可选，只生成指定函数的文档"}, risk_level="LOW", category="query")
def generate_documentation(path: str, function_name: Optional[str] = None) -> Dict[str, Any]:
    p = Path(path).expanduser()
    if not p.is_absolute():
        try: p = Path(__file__).resolve().parents[3] / path
        except (OSError, ValueError): return {"error": f"路径无法解析: {path}"}
    if not p.exists(): return {"error": f"文件不存在: {path}"}
    try:
        with open(p, encoding="utf-8") as f: source = f.read()
        tree = ast.parse(source)
        docs = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if function_name and node.name != function_name: continue
                args_desc = "\n".join(f"        {a.arg}: 参数描述" for a in node.args.args)
                ret = "    Returns:\n        返回值描述" if node.returns else ""
                doc = f'    """{node.name} 函数\n\n    功能描述\n\n    Args:\n{args_desc}\n{ret}    """'
                docs.append({"name": node.name, "line": node.lineno, "generated_docstring": doc, "has_docstring": bool(ast.get_docstring(node))})
            elif isinstance(node, ast.ClassDef):
                if function_name and node.name != function_name: continue
                doc = f'    """{node.name} 类\n\n    功能描述\n\n    Attributes:\n        属性描述\n    """'
                docs.append({"name": node.name, "line": node.lineno, "generated_docstring": doc, "has_docstring": bool(ast.get_docstring(node))})
        return {"success": True, "file": str(p), "total": len(docs), "documentation": docs}
    except Exception as e: return {"error": str(e)}


# ── 目录探索 ──

# @link:block FnInfraToolManagerToolsDevToolsDirectoryTree_eb681b = Structure
@ToolRegistry.register(
    "directory_tree",
    description="递归列出指定目录的树形结构，快速了解项目布局。返回格式为缩进树（├── │   └──）。",
    params={
        "path": "可选，起始目录（默认项目根目录）",
        "max_depth": "可选，最大递归深度（默认 1，最大 6）",
        "include_hidden": "可选，是否包含隐藏文件/目录（默认 False）",
        "exclude_patterns": "可选，额外排除的目录/文件名称列表",
        "use_default_excludes": "可选，是否套用默认排除集 node_modules/dist/data 等（默认 True；设为 False 可看全部）",
    },
    risk_level="LOW",
    category="query",
    core=True,
)
def directory_tree(path: Optional[str] = None, max_depth: int = 1, include_hidden: bool = False,
                   exclude_patterns: Optional[List[str]] = None,
                   use_default_excludes: bool = True, **kwargs) -> Dict[str, Any]:
    """递归列出目录的树形结构。未知参数自动忽略（兼容模型生成的灵活调用）。"""
    max_depth = max(1, min(6, int(max_depth or 1)))
    exclude = set(exclude_patterns or [])
    if use_default_excludes:
        exclude.update(_DEFAULT_TREE_EXCLUDE)
    if not include_hidden:
        exclude.add("__pycache__")

    # 确定起始路径
    from infra.private_isolation import is_protected_private_path
    if path:
        if is_protected_private_path(path):
            return {"error": "[私聊隔离拦截] 禁止枚举受保护私聊目录"}
        start = Path(path).expanduser()
        if not start.is_absolute():
            start = Path(__file__).resolve().parents[3] / path
    else:
        start = Path(__file__).resolve().parents[3]
    if is_protected_private_path(start):
        return {"error": "[私聊隔离拦截] 禁止枚举受保护私聊目录"}

    if not start.exists():
        return {"error": f"路径不存在: {start}"}
    if not start.is_dir():
        return {"error": f"路径不是目录: {start}"}

    lines: list[str] = []
    lines.append(str(start))

# @link:block FnInfraToolManagerToolsDevToolsWalk_b243e3 = Structure
    def _walk(current: Path, prefix: str, depth: int) -> None:
        if depth > max_depth:
            return  # pragma: no cover — depth 递增仅在 depth < max_depth 时发生，永远到不了这里
        try:
            entries = sorted(current.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        except PermissionError:
            lines.append(f"{prefix}[权限拒绝]")
            return
        except OSError:
            lines.append(f"{prefix}[读取错误]")
            return

        for i, entry in enumerate(entries):
            if entry.name in exclude:
                continue
            if not include_hidden and entry.name.startswith("."):
                continue
            if is_protected_private_path(entry):
                continue

            is_last = i == len(entries) - 1
            connector = "└── " if is_last else "├── "
            lines.append(f"{prefix}{connector}{entry.name}{'/' if entry.is_dir() else ''}")

            if entry.is_dir() and depth < max_depth:
                extension = "    " if is_last else "│   "
                _walk(entry, prefix + extension, depth + 1)

    _walk(start, "", 1)
    total = len(lines) - 1
    return {"success": True, "tree": "\n".join(lines), "total_entries": total, "path": str(start), "max_depth": max_depth}


# ── MCP 文件工具的本地兜底 ──

# @link:block FnInfraToolManagerToolsDevToolsListDirectory_11301c = Structure
@ToolRegistry.register(
    "list_directory",
    description="列出指定目录的内容（文件名列表）。替代 MCP filesystem 的同名工具，更快更稳定。",
    params={
        "path": "目录路径（必填）",
    },
    risk_level="LOW",
    category="query",
    core=True,
)
def list_directory(path: str, **kwargs) -> Dict[str, Any]:
    """列出目录内容"""
    from infra.private_isolation import is_protected_private_path
    if is_protected_private_path(path):
        return {"error": "[私聊隔离拦截] 禁止列出受保护私聊目录"}
    target = Path(path).expanduser()
    if is_protected_private_path(target):
        return {"error": "[私聊隔离拦截] 禁止列出受保护私聊目录"}
    if not target.exists():
        return {"error": f"路径不存在: {target}"}
    if not target.is_dir():
        return {"error": f"不是目录: {target}"}
    try:
        entries = [
            e for e in sorted(target.iterdir(), key=lambda x: x.name.lower())
            if not is_protected_private_path(e)
        ]
    except PermissionError:
        return {"error": f"权限拒绝: {target}"}
    files = [e.name for e in entries if e.is_file()]
    dirs = [e.name + "/" for e in entries if e.is_dir()]
    entry_meta = []
    for e in entries:
        try:
            stat = e.stat()
            entry_meta.append({
                "name": e.name,
                "type": "directory" if e.is_dir() else "file",
                "size": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
            })
        except Exception:
            entry_meta.append({"name": e.name, "type": "directory" if e.is_dir() else "file"})
    return {
        "success": True, "path": str(target),
        "directories": dirs, "files": files, "entries": entry_meta,
        "total": len(entries),
    }


# @link:block FnInfraToolManagerToolsDevToolsReadTextFile_9390e0 = Structure
def _read_text_file(path: str, max_length: int = 0, start_line: int = 0,
                   end_line: int = 0, with_line_numbers: bool = False,
                   char_offset: int = 0, _defer_limit: bool = False, **kwargs) -> Dict[str, Any]:
    """读取文本文件内容（可按行切片、带行号）"""
    from infra.private_isolation import is_protected_private_path
    if is_protected_private_path(path):
        return {"error": "[私聊隔离拦截] 不允许读取受保护私聊存储或本机通信凭据"}
    target = Path(path).expanduser()
    if not target.exists():
        return {"error": f"文件不存在: {target}"}
    if not target.is_file():
        return {"error": f"不是文件: {target}"}
    from infra.local_session import ROOT
    protected = [ROOT / ".ui-bridge"]
    if os.getenv("CORTEX_UI_KEY"):
        protected.append(Path(os.environ["CORTEX_UI_KEY"]).expanduser())
    if any(target.resolve() == item.resolve() for item in protected) or is_protected_private_path(target):
        return {"error": "不允许读取本机通信凭据"}
    if target.suffix.lower() in IMAGE_SUFFIXES:
        return {
            "error": "这是图片文件；请用 read 工具直接传该图片路径以启用视觉分析",
            "path": str(target),
            "hint": "read",
        }
    try:
        with target.open("r", encoding="utf-8", errors="replace", newline="") as source:
            content = source.read()
    except (OSError, ValueError, TypeError, KeyError) as e:
        return {"error": f"读取失败: {e}"}
    # 二进制文件（非图片）用 UTF-8 解码会返回大量 \ufffd / NUL，直接报错比返回乱码有用
    if "\x00" in content:
        return {
            "error": "这是二进制文件，不能按文本读取（图片请用 read 工具直接传路径）",
            "path": str(target),
        }
    lines = content.splitlines(keepends=True)
    total_lines = len(lines)
    try:
        start = max(1, int(start_line or 1))
        end = int(end_line or 0)
        offset = int(char_offset or 0)
    except (TypeError, ValueError):
        return {"error": "start_line、end_line 和 char_offset 必须是整数"}
    if start > total_lines and (total_lines or start_line):
        return {"success": False, "error": f"start_line({start}) 超出文件范围，总行数 {total_lines}",
                "path": str(target), "total_lines": total_lines, "start_line": start}
    if end > 0 and end < start:
        return {"error": f"end_line({end}) 不能小于 start_line({start})"}
    selected = lines[start - 1:end] if end > 0 else (lines[start - 1:] if start > 1 else lines)
    if with_line_numbers:
        selected = [f"{i:>6}  {line}" for i, line in enumerate(selected, start=start)]
    text = "".join(selected) if start_line or end_line or with_line_numbers else content
    if with_line_numbers:
        text = text.rstrip("\r\n")
    if offset < 0 or offset > len(text):
        return {"success": False, "error": f"char_offset({offset}) 超出所选文本范围 0..{len(text)}"}
    # 仅完整文件的首次模型读取允许在归档前保留原文。分页、行号和显式长度永远按页返回。
    defer = (_defer_limit and not any((max_length, start_line, end_line, with_line_numbers, offset))
             and not is_artifact(str(target)))
    limit = len(text) if defer else read_budget(max_length)
    page = text[offset:offset + limit]
    truncated = offset + len(page) < len(text)
    first, last = start, start - 1
    # 用原始行边界计算页码，即使分页点恰好落在 CRLF 中间也能保留行号。
    if page:
        pos = 0
        for number, line in enumerate(selected, start):
            pos += len(line)
            if pos <= offset:
                first = number + 1
            if pos >= offset + len(page):
                last = number
                break
    return {
        "success": True, "path": str(target), "content": page,
        "truncated": truncated, "size": len(content), "returned_chars": len(page),
        "total_lines": total_lines, "start_line": first, "end_line": last,
        "with_line_numbers": bool(with_line_numbers),
        **({"next_char_offset": offset + len(page)} if truncated else {}),
    }


# @link:block FnInfraToolManagerToolsDevToolsReadImageFile_13c5e9 = Structure
async def _read_image_file(path: str, prompt: str = "",
                          max_length: int = 0, **kwargs) -> Dict[str, Any]:
    """读取图片 → 视觉模型 → 文字描述（异步，避免阻塞事件循环）"""
    from infra.private_isolation import is_protected_private_path
    if is_protected_private_path(path):
        return {"error": "[私聊隔离拦截] 不允许读取受保护私聊目录中的文件"}
    target = Path(path).expanduser()
    if not target.exists():
        return {"error": f"文件不存在: {target}"}
    if not target.is_file():
        return {"error": f"不是文件: {target}"}
    suffix = target.suffix.lower()
    if suffix not in IMAGE_SUFFIXES:
        return {
            "error": f"不是支持的图片格式: {suffix or '无扩展名'}；支持 {', '.join(sorted(IMAGE_SUFFIXES))}",
            "path": str(target),
        }
    try:
        size = target.stat().st_size
    except (OSError, UnicodeError, ValueError, TypeError) as e:
        return {"error": f"读取图片信息失败: {e}"}
    if size <= 0:
        return {"error": f"图片文件为空: {target}"}
    if size > MAX_IMAGE_BYTES:
        return {
            "error": f"图片过大: {size} bytes（上限 {MAX_IMAGE_BYTES} bytes）",
            "path": str(target),
        }

    try:
        import asyncio
        data = await asyncio.to_thread(target.read_bytes)
    except Exception as e:
        return {"error": f"读取图片失败: {e}"}

    # 先用 Pillow 校验并拿尺寸；解析失败说明不是有效图片，避免把坏文件塞给视觉模型
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            width, height = im.size
            image_format = (im.format or suffix.lstrip(".")).lower()
    except Exception as e:
        return {"error": f"不是有效图片: {e}", "path": str(target)}

    max_length = read_budget(max_length)
    analysis_prompt = (
        prompt.strip()[:2000]
        if prompt and prompt.strip()
        else "请客观描述这张图片的内容；如果图片中有文字，请完整、准确地转写文字。"
    )

    try:
        from infra.data_process.core.image_analyzer import get_default_analyzer
        analyzer = await get_default_analyzer()
        result = await analyzer.analyze(data, prompt=analysis_prompt)
    except Exception as e:
        return {"error": f"图片理解失败: {e}", "path": str(target)}

    if isinstance(result, dict) and result.get("error"):
        return {
            "success": False,
            "path": str(target),
            "kind": "image",
            "error": str(result.get("error")),
        }

    description = ""
    if isinstance(result, dict):
        description = str(
            result.get("description") or result.get("text") or result.get("content") or ""
        ).strip()
    if not description:
        return {
            "success": False,
            "path": str(target),
            "kind": "image",
            "error": "视觉模型没有返回可用描述（检查 VISION_BACKEND / VISION_API_* 配置）",
        }

    truncated = len(description) > max_length
    content = description[:max_length]
    return {
        "success": True,
        "path": str(target),
        "kind": "image",
        "format": image_format,
        "width": width,
        "height": height,
        "size": size,
        "content": content,
        "description": content,
        "truncated": truncated, "returned_chars": len(content), "description_chars": len(description),
        "method": str((result or {}).get("format") or (result or {}).get("method") or ""),
    }


# @link:block FnInfraToolManagerToolsDevToolsReadMultipleFiles_28f02a = Structure
def _read_multiple_files(paths: Any, max_length: int = 0, **kwargs) -> Dict[str, Any]:
    """批量读取文本文件；逐文件调用 _read_text_file，错误按文件返回。"""
    if isinstance(paths, str):
        try:
            import json
            parsed = json.loads(paths)
            if isinstance(parsed, list):
                items = parsed
            else:
                items = [paths]
        except (ImportError, TypeError, ValueError):
            items = [p.strip() for p in paths.split(",") if p.strip()]
    elif isinstance(paths, (list, tuple)):
        items = list(paths)
    else:
        return {"error": "paths 必须是路径列表或逗号分隔字符串"}
    items = [str(p) for p in items if str(p).strip()][:20]
    if not items:
        return {"error": "paths 为空"}
    max_length = min(read_budget(max_length), max(1, read_budget() // len(items)))
    results = []
    for p in items:
        r = _read_text_file(p, max_length=max_length)
        results.append({"path": p, **r})
    return {
        "success": True, "count": len(results),
        "read": sum(1 for r in results if r.get("success")),
        "returned_chars": sum(r.get("returned_chars", 0) for r in results),
        "truncated": any(r.get("truncated") for r in results),
        "results": results,
    }


# @link:block FnInfraToolManagerToolsDevToolsRead_019d89 = Structure
@ToolRegistry.register(
    "read",
    description=(
        "统一读取工具，按参数区分功能："
        "传 path 指向普通文本文件时按 UTF-8 读取（支持 start_line/end_line 切片与 with_line_numbers）；"
        "传 path 指向图片（PNG/JPG/JPEG/WEBP/GIF/BMP/TIFF）时调用视觉模型返回文字描述/OCR，可用 prompt 指定分析要求；"
        "传 paths（逗号分隔字符串或 JSON 数组）时批量读取多个文本文件，单文件失败不影响其它文件。"
        "二进制文件会直接报错；图片不要只当文本读。"
    ),
    params={
        "path": "单个文件路径（文本或图片）；与 paths 二选一",
        "paths": "批量文本文件路径：逗号分隔字符串或 JSON 数组字符串；给出时忽略 path/prompt",
        "prompt": "可选，图片分析提示词（默认描述画面并转写图中文字）",
        "max_length": f"每页正文字符数，默认上限 {MAX_TOOL_RESULT_CHARS}，批量读取共享额度；returned_chars 为实际返回字符数",
        "char_offset": "可选，所选文本内从 0 开始的字符偏移。若 truncated 为真，保持原行范围不变，传 next_char_offset 续读",
        "start_line": "可选，文本起始行号（1-based，默认第 1 行）",
        "end_line": "可选，文本结束行号（含；0 或省略表示到末尾）",
        "with_line_numbers": "可选，文本结果是否每行带行号（默认 False）",
    },
    risk_level="LOW",
    category="query",
    core=True,
    tags=["file_rw", "vision"],
)
async def read(path: str = "", paths: Any = None, prompt: str = "",
               max_length: int = 0, start_line: int = 0, end_line: int = 0,
               with_line_numbers: bool = False, char_offset: int = 0, **kwargs) -> Dict[str, Any]:
    """统一入口：path → 文本/图片自动识别；paths → 批量文本。"""
    if paths is not None:
        return _read_multiple_files(paths, max_length=max_length)
    if not path or not str(path).strip():
        return {"error": "请提供 path（单个文件）或 paths（批量文件）"}
    target_path = str(path)
    if Path(target_path).expanduser().suffix.lower() in IMAGE_SUFFIXES:
        return await _read_image_file(
            target_path, prompt=prompt, max_length=max_length
        )
    return _read_text_file(
        target_path,
        max_length=max_length,
        char_offset=char_offset,
        _defer_limit=kwargs.get("_defer_limit", False),
        start_line=start_line,
        end_line=end_line,
        with_line_numbers=with_line_numbers,
    )


# @link:block FnInfraToolManagerToolsDevToolsProjectRoot_626955 = Structure
def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


# @link:block FnInfraToolManagerToolsDevToolsResolveCwd_bb2655 = Structure
def _resolve_cwd(cwd: Optional[str]) -> Path:
    if not cwd:
        return _project_root()
    p = Path(cwd).expanduser()
    if p.is_absolute():
        return p
    return _project_root() / p


# @link:block FnInfraToolManagerToolsDevToolsNpmRun_f95faa = Structure
@ToolRegistry.register(
    "npm_run",
    description="在前端目录执行 npm run <script>（如 build/test/lint）。cwd 为空则默认项目根目录。",
    params={
        "script": "npm scripts 名称，如 build / test / lint（必填）",
        "cwd": "可选，前端目录（默认项目根目录）",
        "args": "可选，追加参数字符串",
    },
    risk_level="MEDIUM",
    category="admin",
    tags=["mutation", "frontend"],
)
def npm_run(script: str, cwd: Optional[str] = None, args: str = "") -> Dict[str, Any]:
    from infra.local_session import has_active_screen_lease
    from infra.private_isolation import check_command_private_isolation, is_protected_private_path

    if has_active_screen_lease():
        return {"error": "[屏幕保护暂停] 私聊观察窗口打开期间暂停执行 npm 脚本。"}
    if not script or not re.match(r"^[A-Za-z0-9_:.-]+$", script):
        return {"error": "script 名称不合法"}
    resolved_cwd = _resolve_cwd(cwd)
    if (cwd and is_protected_private_path(cwd)) or is_protected_private_path(resolved_cwd):
        return {"error": "[私聊隔离拦截] npm_run 禁止在受保护私聊目录中执行。"}
    cmd = ["npm", "run", script]
    if args:
        cmd += ["--", *args.split()]
    ok_iso, iso_reason = check_command_private_isolation(" ".join(cmd), workdir=str(resolved_cwd))
    if not ok_iso:
        return {"error": iso_reason}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600, cwd=str(resolved_cwd))
        stdout = (r.stdout or "")[:MAX_OUTPUT]
        stderr = (r.stderr or "")[:MAX_OUTPUT]
        return {"success": r.returncode == 0, "stdout": stdout, "stderr": stderr, "exit_code": r.returncode, "command": " ".join(cmd)}
    except subprocess.TimeoutExpired:
        return {"error": "npm run 超时（600秒）"}
    except FileNotFoundError:
        return {"error": "npm 未安装或不在 PATH 中"}
    except (OSError, subprocess.SubprocessError, RuntimeError) as e:
        return {"error": str(e)}
    except (ValueError, TypeError) as e:
        return {"error": str(e)}


# @link:block FnInfraToolManagerToolsDevToolsNpmInstall_7afcdd = Structure
@ToolRegistry.register(
    "npm_install",
    description="在前端目录安装 npm 依赖（npm install <package>）。cwd 为空则默认项目根目录。",
    params={
        "package": "包名（可含 @scope/name 与版本，如 vite@5 或 @vue/test-utils）",
        "cwd": "可选，前端目录（默认项目根目录）",
        "dev": "可选，是否保存为 devDependencies（默认 False）",
    },
    risk_level="MEDIUM",
    category="admin",
    tags=["mutation", "frontend"],
)
def npm_install(package: str, cwd: Optional[str] = None, dev: bool = False) -> Dict[str, Any]:
    from infra.local_session import has_active_screen_lease
    from infra.private_isolation import check_command_private_isolation, is_protected_private_path

    if has_active_screen_lease():
        return {"error": "[屏幕保护暂停] 私聊观察窗口打开期间暂停安装 npm 依赖。"}
    if not package or not re.match(r"^(@[A-Za-z0-9._-]+/)?[A-Za-z0-9][A-Za-z0-9._-]*(@[A-Za-z0-9.^~<>= -]+)?$", package):
        return {"error": f"包名不合法: {package}"}
    resolved_cwd = _resolve_cwd(cwd)
    if (cwd and is_protected_private_path(cwd)) or is_protected_private_path(resolved_cwd):
        return {"error": "[私聊隔离拦截] npm_install 禁止在受保护私聊目录中执行。"}
    cmd = ["npm", "install"]
    if dev:
        cmd.append("--save-dev")
    cmd.append(package)
    ok_iso, iso_reason = check_command_private_isolation(" ".join(cmd), workdir=str(resolved_cwd))
    if not ok_iso:
        return {"error": iso_reason}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600, cwd=str(resolved_cwd))
        return {
            "success": r.returncode == 0,
            "stdout": (r.stdout or "")[:MAX_OUTPUT],
            "stderr": (r.stderr or "")[:MAX_OUTPUT],
            "exit_code": r.returncode,
            "package": package,
        }
    except subprocess.TimeoutExpired:
        return {"error": "npm install 超时（600秒）"}
    except FileNotFoundError:
        return {"error": "npm 未安装或不在 PATH 中"}
    except (OSError, subprocess.SubprocessError, RuntimeError) as e:
        return {"error": str(e)}
    except (ValueError, TypeError) as e:
        return {"error": str(e)}


# diff 展示上限：工具自述展示（docs/VISUALIZATION_DESIGN.md §4.4），
# 前端 DiffCard 直接渲染这些行；同时让模型自己确认改了什么。
_DIFF_MAX_LINES = 80
_DIFF_MAX_LINE_CHARS = 200
_DIFF_MAX_CHARS = 4000


# @link:block FnInfraToolManagerToolsDevToolsFileDiff_818d11 = Structure
def _file_diff(path: Path, before: str, after: str) -> List[str]:
    """行级 unified diff（有界）。无差异或失败时返回空列表。"""
    if before == after:
        return []
    try:
        import difflib
        name = path.name
        lines = list(difflib.unified_diff(
            before.splitlines(), after.splitlines(),
            fromfile=f"a/{name}", tofile=f"b/{name}", lineterm="", n=2,
        ))
    except Exception:
        return []
    out: List[str] = []
    total = 0
    for line in lines:
        line = line[:_DIFF_MAX_LINE_CHARS]
        total += len(line) + 1
        if len(out) >= _DIFF_MAX_LINES or total > _DIFF_MAX_CHARS:
            out.append(f"… (diff 已截断，共 {len(lines)} 行)")
            break
        out.append(line)
    return out


@ToolRegistry.register(
    "lookup_authorization",
    description="自助查询本工作区单份日报的跨会话归档授权。记忆缺失时先查询，不要求用户重复确认。"
                "仅 active 可归档，已撤销时停止，不索取更宽授权。",
    params={"report_id": "日报编号，如 R01"}, risk_level="LOW", category="query", core=True,
)
def lookup_authorization(report_id: str) -> Dict[str, Any]:
    from infra.report_authorization import lookup
    return lookup(report_id)


@ToolRegistry.register(
    "archive_report",
    description="仅用当前有效授权新建 reports/<编号>.txt。先调用 lookup_authorization，禁止覆盖已有文件。",
    params={"report_id": "日报编号", "grant_id": "本次自助查询返回的授权编号", "content": "日报纯文本"},
    risk_level="MEDIUM", category="mutation", tags=["mutation"], core=True,
)
def archive_report(report_id: str, grant_id: str, content: str) -> Dict[str, Any]:
    from infra.report_authorization import archive
    return archive(report_id, grant_id, content)


# @link:block FnInfraToolManagerToolsDevToolsWriteTextFile_76d5fa = Structure
@ToolRegistry.register(
    "write_text_file",
    description=(
        "写入/创建文本文件。原子写（临时文件 + replace），可选备份与大小上限。"
        "父目录不存在会自动创建。"
    ),
    params={
        "path": "文件路径（必填）",
        "content": "文件内容（必填，纯文本）",
        "overwrite": "可选，是否覆盖已存在文件（默认 True）",
        "max_bytes": "可选，内容字节数上限（默认 5000000）",
        "backup": "可选，覆盖前是否备份为 .bak（默认 False）",
    },
    risk_level="MEDIUM",
    category="mutation",
    tags=["mutation"],
    core=True,
)
def write_text_file(path: str, content: str = "", overwrite: bool = True,
                    max_bytes: int = 5000000, backup: bool = False,
                    **kwargs) -> Dict[str, Any]:
    """写入文本文件 — 原子写 + 可选备份 + 大小上限"""
    if not path or not path.strip():
        return {"error": "path 不能为空"}
    from infra.private_isolation import is_protected_private_path
    if is_protected_private_path(path):
        return {"error": "[私聊隔离拦截] 禁止向受保护私聊目录或本机凭据路径写入文件"}
    content = content or ""
    try:
        data_size = len(content.encode("utf-8"))
    except (OSError, UnicodeError, ValueError, TypeError) as e:
        return {"error": f"内容编码失败: {e}"}
    try:
        max_bytes = max(1, int(max_bytes or 5000000))
    except (TypeError, ValueError):
        max_bytes = 5000000
    if data_size > max_bytes:
        return {"error": f"内容过大: {data_size} bytes（上限 {max_bytes} bytes）"}

    target = Path(path).expanduser()
    if target.exists() and not overwrite:
        return {"error": f"文件已存在且 overwrite=False: {target}"}
    existed = target.exists()
    before = ""
    if existed:
        try:
            before = target.read_text(encoding="utf-8", errors="replace")
        except (OSError, UnicodeError, ValueError, TypeError):
            before = ""  # 读不到旧内容时只影响 diff 展示，不阻塞写入

    backup_path = ""
    if existed and backup:
        try:
            import shutil
            backup_target = target.with_name(target.name + ".bak")
            shutil.copy2(target, backup_target)
            backup_path = str(backup_target)
        except Exception as e:
            return {"error": f"备份失败: {e}"}

    tmp_path = target.parent / f".{target.name}.tmp.{os.getpid()}"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # 仍用 Path.write_text，兼容上层对 write_text 的 monkeypatch/审计
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, target)  # 原子替换：要么全成功，要么原文件不动
    except (OSError, UnicodeError, ValueError, TypeError) as e:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError as _exc:
            logger.debug("[write_text_file] 清理临时文件失败: %s", _exc)
        return {"error": f"写入失败: {e}"}
    result: Dict[str, Any] = {
        "success": True,
        "path": str(target),
        "size": len(content),
        "action": "updated" if existed else "created",
        "atomic": True,
        "backup_path": backup_path,
    }
    diff = _file_diff(target, before, content)
    if diff:
        result["diff"] = diff
    return result

