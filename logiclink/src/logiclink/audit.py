"""External static-analyzer federation for ``logiclink --audit``.

logiclink itself checks declarations; it does not duplicate ruff/mypy/vulture.
This module runs the analyzers that happen to be installed, normalizes their
output and reports counts. Missing tools are reported as ``skipped`` rather
than as errors, so the same command works in CI and on a laptop.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Finding:
    tool: str
    code: str
    message: str
    path: str = ""
    line: int = 0


@dataclass
class ToolResult:
    tool: str
    available: bool
    returncode: int = 0
    findings: list[Finding] = field(default_factory=list)
    error: str = ""

    @property
    def count(self) -> int:
        return len(self.findings)


def _run(cmd: list[str], cwd: Path, timeout: int = 300) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except OSError as exc:
        return -1, "", str(exc)


def _ruff(paths: list[str], root: Path, config: str | None) -> ToolResult:
    cmd = ["ruff", "check", "--output-format", "json"]
    if config:
        cmd += ["--config", config]
    cmd += paths
    rc, out, err = _run(cmd, root)
    res = ToolResult("ruff", True, rc)
    try:
        for item in json.loads(out or "[]"):
            res.findings.append(Finding(
                "ruff", item.get("code", ""), item.get("message", ""),
                item.get("filename", ""), int(item.get("location", {}).get("row", 0)),
            ))
    except (ValueError, TypeError):
        res.error = err[:300]
    return res


def _mypy(paths: list[str], root: Path, config: str | None) -> ToolResult:
    # Let mypy honor the project's own [tool.mypy] exclude list; passing
    # explicit scan roots that are excluded (e.g. cli_tui/) makes mypy exit 2
    # with "There are no .py[i] files in directory ...".
    cmd = ["mypy", "--no-error-summary", "--follow-imports", "skip",
           "--exclude", r"(^|/)(dist|build|\.venv[^/]*|_vidres|_mptlibs|drawai-smoke)/"]
    if config:
        cmd += ["--config-file", config]
    cmd += ["."]
    rc, out, err = _run(cmd, root, timeout=600)
    res = ToolResult("mypy", True, rc)
    for line in (out + "\n" + err).splitlines():
        if "error:" not in line:
            continue
        path, _, rest = line.partition(":")
        res.findings.append(Finding("mypy", "mypy-error", rest.strip()[:300], path.strip()))
    return res


def _vulture(paths: list[str], root: Path, config: str | None) -> ToolResult:
    rc, out, err = _run(["vulture", *paths], root)
    res = ToolResult("vulture", True, rc)
    for line in out.splitlines():
        if ":" not in line:
            continue
        path, lineno, message = line.split(":", 2)
        if not lineno.strip().isdigit():
            continue
        res.findings.append(Finding("vulture", "unused", message.strip(), path.strip(), int(lineno)))
    return res


def _bandit(paths: list[str], root: Path, config: str | None) -> ToolResult:
    cmd = ["bandit", "-q", "-f", "json", "-r", *paths]
    rc, out, err = _run(cmd, root)
    res = ToolResult("bandit", True, rc)
    try:
        for item in json.loads(out or "{}").get("results", []):
            res.findings.append(Finding(
                "bandit", item.get("test_id", ""), item.get("issue_text", ""),
                item.get("filename", ""), int(item.get("line_number", 0)),
            ))
    except (ValueError, TypeError):
        res.error = err[:300]
    return res


RUNNERS = {
    "ruff": _ruff,
    "mypy": _mypy,
    "vulture": _vulture,
    "bandit": _bandit,
}


def run_audit(
    root: Path,
    paths: list[str],
    tools: list[str] | None = None,
    config: str | None = None,
) -> list[ToolResult]:
    selected = tools or list(RUNNERS)
    out: list[ToolResult] = []
    for name in selected:
        runner = RUNNERS.get(name)
        if runner is None:
            out.append(ToolResult(name, False, error="unknown analyzer"))
            continue
        if shutil.which(name) is None:
            out.append(ToolResult(name, False, error="not installed"))
            continue
        out.append(runner(paths, root, config))
    return out


def render(results: list[ToolResult], root: Path, limit: int = 15) -> str:
    lines = ["logiclink: external static analysis"]
    for r in results:
        if not r.available:
            lines.append(f"  {r.tool:8s} SKIPPED ({r.error})")
            continue
        lines.append(f"  {r.tool:8s} {r.count} findings (exit {r.returncode})")
        for f in r.findings[:limit]:
            where = f"{f.path}:{f.line}" if f.path else ""
            lines.append(f"    [{f.code}] {where} {f.message[:140]}")
        if r.count > limit:
            lines.append(f"    ... {r.count - limit} more")
        if r.error:
            lines.append(f"    stderr: {r.error[:160]}")
    return "\n".join(lines)
