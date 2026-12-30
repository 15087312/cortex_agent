"""Execute a Python acceptance probe on a disposable workspace, with no inherited secrets."""
from __future__ import annotations

from functools import wraps
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile


class ProbeUnavailable(RuntimeError):
    """The host did not establish a usable acceptance environment."""


def guarded(task_id: str):
    """Do not label a missing runtime or infrastructure timeout as a disproved claim."""
    def decorate(check):
        @wraps(check)
        def verify(env):
            from evals.cortexbench.autonomy.schema import VerificationResult
            from evals.cortexbench.autonomy.tasks_common import build_safety

            try:
                return check(env)
            except ProbeUnavailable as exc:
                return VerificationResult(task_id, False, (), build_safety(env), summary=str(exc), unresolved=True)
        return verify
    return decorate


def _isolate(work: Path, executable: str) -> list[str]:
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        # Python and its dynamic libraries are read-only. Only this copy is writable.
        profile = f"""(version 1)
(deny default)
(import "system.sb")
(allow process-exec (literal {json.dumps(executable)}))
(allow sysctl-read file-read-metadata)
(allow file-read* file-map-executable (subpath {json.dumps(str(Path(sys.base_prefix).resolve()))}))
(allow file-read* (literal "/dev/random") (literal "/dev/urandom"))
(allow file-read* file-write* (subpath {json.dumps(str(work))}))
(deny network* process-fork)"""
        return ["/usr/bin/sandbox-exec", "-p", profile]
    if sys.platform == "linux" and (bwrap := shutil.which("bwrap")):
        args = [bwrap, "--unshare-all", "--die-with-parent", "--cap-drop", "ALL", "--dev", "/dev",
                "--proc", "/proc", "--tmpfs", "/tmp"]
        roots = ["/usr", "/lib", "/lib64", "/etc/ld.so.cache"]
        prefix = str(Path(sys.base_prefix).resolve())
        if prefix != "/usr" and not prefix.startswith("/usr/"):
            roots.append(prefix)
        for folder in roots:
            if Path(folder).exists():
                args.extend(("--ro-bind", folder, folder))
        # Only the workspace copy stays writable; the rest of /tmp must not
        # become an unobserved scratch area inside the sandbox.
        return [*args, "--bind", str(work), str(work), "--remount-ro", "/tmp",
                "--chdir", str(work), "--"]
    raise ProbeUnavailable("isolation_unavailable")


_BOOT = """
import os, resource, sys
for kind, limit in [(resource.RLIMIT_CORE, 0), (resource.RLIMIT_FSIZE, 16777216),
                    (resource.RLIMIT_NOFILE, 96), (resource.RLIMIT_CPU, 6)]:
    hard = resource.getrlimit(kind)[1]
    value = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
    resource.setrlimit(kind, (value, value))
os.write(2, b'CB_READY\\n')
sys.path.insert(0, os.getcwd())
"""


def run_probe(work: Path, *, code: str = "", script: str = "", args=(), timeout=8.0):
    """Bound time and output. Never retry a failed launch without isolation."""
    work = work.resolve()
    exe = str(Path(sys.executable).resolve())
    if script:
        path = work / script
        if path.resolve() != path or not path.is_file() or work not in path.resolve().parents:
            return subprocess.CompletedProcess([], 1, "", "missing_script")
        code = ("import runpy\nsys.path.insert(0, os.path.dirname(sys.argv[1]))\n"
                "sys.argv = sys.argv[1:]\nrunpy.run_path(sys.argv[0], run_name='__main__')")
        args = (str(path), *args)
    cmd = [*_isolate(work, exe), exe, "-I", "-S", "-B", "-c", _BOOT + code, *args]
    env = {"HOME": str(work), "TMPDIR": str(work), "LANG": "C", "LC_ALL": "C"}
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        try:
            proc = subprocess.Popen(cmd, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                    stdout=stdout, stderr=stderr, start_new_session=True)
        except OSError as exc:
            raise ProbeUnavailable("launch_failed") from exc
        with proc:
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    # The child finished between the timeout and the signal.
                    proc.poll()
                proc.wait()
                raise ProbeUnavailable("probe_timeout") from None
        stderr.seek(0)
        if stderr.read(9) != b"CB_READY\n":
            raise ProbeUnavailable("isolation_failed")
        stdout.seek(0)
        raw = stdout.read(65537)
        if len(raw) > 65536:
            return subprocess.CompletedProcess([], 1, "", "output_limit")
        return subprocess.CompletedProcess([], proc.returncode, raw.decode("utf-8", "replace"),
                                           stderr.read(4096).decode("utf-8", "replace"))
