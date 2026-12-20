"""Function-level call graph and reachability investigation.

This is an *investigation* layer, not an architecture gate: it answers
"which functions cannot be reached from any entry point?" rather than
"does the declared wiring match the code?" (that is L1/L2/L3 in check.py).

Static resolution in a dynamic codebase is necessarily approximate. Every
finding is therefore classified, and dynamic-dispatch candidates are reported
separately instead of being called bugs:

- ``orphan``   : unreachable and no caller at all (dead-code candidate)
- ``island``   : unreachable, but called only by other unreachable functions
- ``ambiguous``: a call resolved to several same-named definitions (likely
                 dynamic dispatch / ports / decorators — needs a human look)

Entry points are collected from framework decorators, ``if __name__ == ...``,
module-level ``main``-style names and ``export`` declarations in ``*.link``.
"""
from __future__ import annotations

import ast
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

from .collect import collect
from .config import Config

# Decorator-name fragments that mark framework-driven entry points.
_ENTRY_DECORATORS = (
    "route", "get", "post", "put", "delete", "patch", "middleware",
    "exception_handler", "command", "task", "schedule", "callback",
    "listener", "on_event", "pytest", "fixture", "click", "cell",
)
_ENTRY_NAMES = {
    "main", "run", "start", "start_all", "initialize_system", "setup",
    "on_mount", "on_ready", "bootstrap", "__main__", "lifespan", "compose",
    "render", "action", "watch",
}
# Framework-driven method families: Textual actions/events, event handlers,
# Flask/FastAPI lifecycle and tool callbacks — none are called by name in code.
_ENTRY_PREFIXES = ("action_", "on_", "_on_", "handle_", "_handle_", "render",
                   "watch_", "watch", "register_", "_check_", "run_", "_runner", "_push")
_TEST_PREFIX = "test_"


@dataclass
class FuncNode:
    key: str            # path::qualname
    name: str
    qualname: str
    path: str
    line: int
    decorators: list[str] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)   # raw dotted call names
    edges: set[str] = field(default_factory=set)     # resolved keys
    ambiguous: set[str] = field(default_factory=set) # unresolved call names
    references: int = 0  # times the name is used as a value/call elsewhere (not def)


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    return ""


def _collect_calls(node: ast.AST) -> list[str]:
    out: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            name = _dotted(sub.func)
            if name:
                out.append(name)
    return out


def build_graph(root: Path, cfg: Config) -> dict[str, FuncNode]:
    result = collect(root, cfg.scan_roots, cfg.exclude, cfg.extensions)
    nodes: dict[str, FuncNode] = {}
    by_name: dict[str, list[str]] = defaultdict(list)
    trees: list[ast.AST] = []

    for path in result.files:
        if not path.endswith(".py"):
            continue
        try:
            src = Path(path).read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(src)
        except (OSError, SyntaxError):
            continue
        trees.append(tree)

        def visit(body, prefix: str = "") -> None:
            for node in body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qual = f"{prefix}.{node.name}" if prefix else node.name
                    key = f"{path}::{qual}"
                    decs = [_dotted(d) for d in node.decorator_list]
                    nodes[key] = FuncNode(
                        key=key, name=node.name, qualname=qual, path=path,
                        line=node.lineno, decorators=decs,
                        calls=_collect_calls(node),
                    )
                    by_name[node.name].append(key)
                    visit(node.body, qual)  # nested functions
                elif isinstance(node, ast.ClassDef):
                    visit(node.body, f"{prefix}.{node.name}" if prefix else node.name)

        visit(tree.body)

    # A function passed by name (callbacks, registry lists, kwargs like
    # ``lifespan=...``) is not dead even though no Call edge reaches it.
    for mod_tree in trees:
        for sub in ast.walk(mod_tree):
            if isinstance(sub, (ast.Name, ast.Attribute)):
                name = sub.id if isinstance(sub, ast.Name) else sub.attr
                if name in by_name:
                    for key in by_name[name]:
                        nodes[key].references += 1

    # Resolve call names to definitions: prefer exact qualname, then last segment.
    for node in nodes.values():
        for call in node.calls:
            last = call.rsplit(".", 1)[-1]
            cands = by_name.get(last, [])
            if len(cands) == 1:
                node.edges.add(cands[0])
            elif len(cands) > 1:
                # prefer a definition in the same file
                local = [c for c in cands if c.startswith(node.path + "::")]
                if len(local) == 1:
                    node.edges.add(local[0])
                else:
                    node.ambiguous.add(call)
    return nodes


def entry_keys(nodes: dict[str, FuncNode], exported: set[str]) -> set[str]:
    out: set[str] = set()
    for key, node in nodes.items():
        if node.name in exported or node.name == "__main__":
            out.add(key)
        if node.name in _ENTRY_NAMES or node.name.startswith(_TEST_PREFIX):
            out.add(key)
        if any(node.name.startswith(p) for p in _ENTRY_PREFIXES):
            out.add(key)
        for dec in node.decorators:
            if any(frag in dec.lower() for frag in _ENTRY_DECORATORS):
                out.add(key)
                break
    return out


@dataclass
class FunctionReport:
    total: int
    reachable: int
    entry_points: int
    orphans: list[FuncNode]
    islands: list[FuncNode]
    referenced_but_unreachable: list[FuncNode]
    ambiguous: list[tuple[FuncNode, list[str]]]


def investigate(root: Path, cfg: Config) -> FunctionReport:
    nodes = build_graph(root, cfg)
    result = collect(root, cfg.scan_roots, cfg.exclude, cfg.extensions)
    exported = {d.name.split(".", 1)[0] for d in result.decls if d.kind == "export"}
    roots = entry_keys(nodes, exported)

    seen: set[str] = set()
    q = deque(roots)
    while q:
        key = q.popleft()
        if key in seen or key not in nodes:
            continue
        seen.add(key)
        q.extend(nodes[key].edges - seen)

    incoming: dict[str, int] = defaultdict(int)
    for node in nodes.values():
        for edge in node.edges:
            incoming[edge] += 1

    unreachable = [n for k, n in nodes.items() if k not in seen]
    # "Orphan" must mean truly unreferenced: framework callbacks are often
    # passed as values (decorators, kwargs, registry lists) and have no Call edge.
    unreferenced = [n for n in unreachable if n.references == 0]
    orphans = [n for n in unreferenced if incoming[n.key] == 0]
    islands = [n for n in unreferenced if incoming[n.key] > 0]
    referenced_but_unreachable = [n for n in unreachable if n.references > 0]
    amb = [(n, sorted(n.ambiguous)) for n in nodes.values() if n.ambiguous]
    return FunctionReport(
        total=len(nodes), reachable=len(seen), entry_points=len(roots),
        orphans=sorted(orphans, key=lambda n: (n.path, n.line)),
        islands=sorted(islands, key=lambda n: (n.path, n.line)),
        referenced_but_unreachable=sorted(referenced_but_unreachable, key=lambda n: (n.path, n.line)),
        ambiguous=sorted(amb, key=lambda x: (x[0].path, x[0].line)),
    )


def render(report: FunctionReport, root: Path, limit: int = 40) -> str:
    pct = (report.reachable / report.total * 100) if report.total else 0.0
    lines = [
        f"logiclink: function graph — {report.total} functions, "
        f"{report.entry_points} entry points, {report.reachable} reachable ({pct:.1f}%)",
        f"orphans: {len(report.orphans)} | islands: {len(report.islands)} | "
        f"referenced-but-unreachable (likely dynamic): {len(report.referenced_but_unreachable)} | "
        f"ambiguous calls: {len(report.ambiguous)}",
        "",
    ]
    for title, items in (("ORPHAN (no caller)", report.orphans), ("ISLAND (unreachable subgraph)", report.islands)):
        lines.append(f"# {title}")
        for n in items[:limit]:
            try:
                rel = str(Path(n.path).relative_to(root))
            except ValueError:
                rel = n.path
            lines.append(f"  {rel}:{n.line}  {n.qualname}")
        if len(items) > limit:
            lines.append(f"  ... {len(items) - limit} more")
        lines.append("")
    if report.ambiguous:
        lines.append("# AMBIGUOUS (dynamic dispatch candidates)")
        for n, calls in report.ambiguous[:limit]:
            lines.append(f"  {n.path}:{n.line} {n.qualname}: {', '.join(calls[:4])}")
        if len(report.ambiguous) > limit:
            lines.append(f"  ... {len(report.ambiguous) - limit} more")
    return "\n".join(lines)
