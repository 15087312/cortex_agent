"""本机耐久队列、操作回执与委托预算共用的 SQLite 连接边界。"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_DEFAULT = Path(__file__).resolve().parents[1] / "data" / "cortex_runtime.db"


def runtime_path(path: str | Path | None = None) -> Path:
    return Path(path or os.environ.get("CORTEX_RUNTIME_DB_PATH") or _DEFAULT).expanduser().resolve()


class RuntimeStore:
    """连接不跨线程或 fork 复用。写入使用独占的短事务，网络调用在事务外进行。"""

    def __init__(self, path: str | Path | None, schema: str):
        self.path = runtime_path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("BEGIN IMMEDIATE;\n" + schema + "\nCOMMIT;")

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA synchronous=FULL")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.execute("COMMIT")
        finally:
            conn.close()


def owner_alive(pid: int) -> bool:
    """同一主机上仍在运行的旧请求不能与恢复者并发发送。PID 无法核实时保守等待。"""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name != "posix":
        import psutil
        return psutil.pid_exists(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
