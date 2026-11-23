"""Dead-code candidate scanner (AST-based, no imports of target code).

Reports for production Python sources:
  - functions/methods whose name is never referenced anywhere (prod/tests/strings)
  - unused imports
  - module-level constants never referenced
Run: python deadcode_scan.py <root>
"""
import ast
import os
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
PROD_DIRS = ("api", "config", "cortex", "infra", "modules", "utils", "cli_tui")
PROD_FILES_EXTRA = ("bootstrap.py", "main.py")


def iter_files():
    prod, tests = [], []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        def _keep(d):
            rel_dir = (Path(dirpath) / d).relative_to(ROOT).as_posix()
            if d in {".git", ".venv", ".venv311", "__pycache__", "node_modules",
                     "dist", "build", ".idea", "logs"}:
                return False
            # 顶层被排除目录（data/logs/docs 等）；嵌套同名目录（如
            # infra/tool_manager/tools）必须保留，否则会误报工具调用为死代码。
            if "/" not in rel_dir and rel_dir in {
                "data", "frontend", "docs", "qa", "skills", "_mptlibs",
                "scripts", "tools", "logiclink", "tests_out",
            }:
                return False
            return True
        dirnames[:] = [d for d in dirnames if _keep(d)]
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            p = Path(dirpath) / fn
            rel = p.relative_to(ROOT).as_posix()
            if rel.startswith("tests/"):
                tests.append(p)
                continue
            if rel.startswith(PROD_DIRS) or rel in PROD_FILES_EXTRA:
                prod.append(p)
    return sorted(prod), sorted(tests)


class Visitor(ast.NodeVisitor):
    def __init__(self):
        self.names = defaultdict(int)      # bare Name loads
        self.attrs = defaultdict(int)      # attribute loads
        self.strings = defaultdict(int)    # string literals (dynamic refs)
        self.defs = []                     # (name, qualname, line, decorators, is_async)
        self.imports = []                  # (bound_name, module, line)
        self.constants = []                # (name, line) module-level assignments

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load):
            self.names[node.id] += 1
        self.generic_visit(node)

    def visit_Attribute(self, node):
        if isinstance(node.ctx, ast.Load):
            self.attrs[node.attr] += 1
        self.generic_visit(node)

    def visit_Constant(self, node):
        if isinstance(node.value, str) and node.value.isidentifier():
            self.strings[node.value] += 1
        self.generic_visit(node)

    def _decorator_name(self, d):
        if isinstance(d, ast.Name):
            return d.id
        if isinstance(d, ast.Attribute):
            return d.attr
        if isinstance(d, ast.Call):
            return self._decorator_name(d.func)
        return ""

    def visit_FunctionDef(self, node):
        self.defs.append((node.name, getattr(node, "_qual", node.name), node.lineno,
                          [self._decorator_name(d) for d in node.decorator_list], False))
        self._record_qual(node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node):
        self.defs.append((node.name, getattr(node, "_qual", node.name), node.lineno,
                          [self._decorator_name(d) for d in node.decorator_list], True))
        self._record_qual(node)
        self.generic_visit(node)

    def _record_qual(self, node):
        for child in ast.walk(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child is not node:
                child._qual = f"{getattr(node, '_qual', node.name)}.{child.name}"

    def visit_Import(self, node):
        for a in node.names:
            self.imports.append((a.asname or a.name.split(".")[0], a.name, node.lineno))
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        for a in node.names:
            if a.name != "*":
                self.imports.append((a.asname or a.name, f"{node.module}.{a.name}", node.lineno))
        self.generic_visit(node)


def main():
    prod_files, test_files = iter_files()
    v = Visitor()
    per_file = {}
    for p in prod_files:
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except Exception as e:
            print(f"PARSE-ERR {p}: {e}", file=sys.stderr)
            continue
        # assign qualnames via class/function nesting
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        child._qual = f"{node.name}.{child.name}"
        fv = Visitor()
        fv.visit(tree)
        # module-level constants
        for stmt in tree.body:
            targets = []
            if isinstance(stmt, ast.Assign):
                targets = stmt.targets
            elif isinstance(stmt, ast.AnnAssign):
                targets = [stmt.target]
            for t in targets:
                if isinstance(t, ast.Name) and t.id.isupper():
                    fv.constants.append((t.id, stmt.lineno))
        per_file[p] = fv
        for k, n in fv.names.items(): v.names[k] += n
        for k, n in fv.attrs.items(): v.attrs[k] += n
        for k, n in fv.strings.items(): v.strings[k] += n
        v.defs.extend([(n, q, ln, dec, a) for n, q, ln, dec, a in fv.defs])

    # test references (separate, to distinguish prod-dead vs totally-dead)
    test_names = defaultdict(int)
    test_attrs = defaultdict(int)
    test_strings = defaultdict(int)
    for p in test_files:
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        tv = Visitor()
        tv.visit(tree)
        for k, n in tv.names.items(): test_names[k] += n
        for k, n in tv.attrs.items(): test_attrs[k] += n
        for k, n in tv.strings.items(): test_strings[k] += n

    magic = {"__init__", "__new__", "__call__", "__str__", "__repr__", "__del__", "__enter__",
             "__exit__", "__aenter__", "__aexit__", "__getattr__", "__setattr__", "__iter__",
             "__next__", "__len__", "__getitem__", "__setitem__", "__eq__", "__hash__",
             "__post_init__", "__init_subclass__", "__subclasshook__", "__class_getitem__"}
    route_decs = {"get", "post", "put", "delete", "patch", "websocket", "router", "app", "api_route"}
    reg_decs = {"register", "tool", "register_capability", "rule", "validator"}

    out = []
    for p, fv in per_file.items():
        rel = p.relative_to(ROOT).as_posix()
        for name, qual, line, decs, is_async in fv.defs:
            if name in magic or name.startswith("__"):
                continue
            prod_ref = v.names[name] + v.attrs[name] + v.strings[name]
            test_ref = test_names[name] + test_attrs[name] + test_strings[name]
            # subtract definition itself? Name loads don't include def name, so no need
            dec_hit = [d for d in decs if d in route_decs | reg_decs]
            if prod_ref == 0 and test_ref == 0 and not dec_hit:
                out.append((rel, line, qual, "TOTALLY_UNREFERENCED", ",".join(decs)))
            elif prod_ref == 0 and not dec_hit:
                out.append((rel, line, qual, f"TEST_ONLY(ref={test_ref})", ",".join(decs)))

    print(f"# prod files={len(prod_files)} test files={len(test_files)} defs={sum(len(f.defs) for f in per_file.values())}")
    print(f"# candidates={len(out)}")
    for rel, line, qual, kind, decs in sorted(out):
        print(f"{kind:24} {rel}:{line} {qual} [dec={decs}]")

    print("\n# UNUSED-MODULE-CONSTANT CANDIDATES")
    for p, fv in per_file.items():
        rel = p.relative_to(ROOT).as_posix()
        for name, line in fv.constants:
            if v.names[name] + v.attrs[name] + v.strings[name] == 0:
                print(f"{rel}:{line} CONST {name}")

    # unused imports (rough: bound name never loaded in same file nor exported via __all__)
    print("\n# UNUSED-IMPORT CANDIDATES")
    for p, fv in per_file.items():
        rel = p.relative_to(ROOT).as_posix()
        for bound, src, line in fv.imports:
            if bound == "*":
                continue
            if fv.names[bound] == 0 and fv.attrs[bound] == 0:
                print(f"{rel}:{line} import {src} as {bound}")


if __name__ == "__main__":
    main()
