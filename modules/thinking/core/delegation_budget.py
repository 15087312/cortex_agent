"""根任务与会话双重委托预算。进程内只缓存连接配置，所有决策从 SQLite 读取。"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any

from infra.runtime_sqlite import RuntimeStore, runtime_path

MAX_TRACKED_SESSIONS = 256


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    if not raw or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
        return max(1, val)
    except (TypeError, ValueError):
        return default


def max_session_delegations() -> int:
    """单会话总委托上限（默认 32，支持环境变量 CORTEX_MAX_SESSION_DELEGATIONS 覆写）。"""
    return _env_positive_int("CORTEX_MAX_SESSION_DELEGATIONS", 32)


def max_task_rework_depth() -> int:
    """单任务返工/续跑深度上限（默认 8，支持环境变量 CORTEX_MAX_TASK_REWORK_DEPTH 覆写）。"""
    return _env_positive_int("CORTEX_MAX_TASK_REWORK_DEPTH", 8)


def max_pipeline_role_repeats() -> int:
    """单条接力流水线中同一角色最大重复次数（默认 2，支持 CORTEX_MAX_PIPELINE_ROLE_REPEATS 覆写）。"""
    return _env_positive_int("CORTEX_MAX_PIPELINE_ROLE_REPEATS", 2)


def max_task_tokens() -> int:
    """单根任务累计 Token 上限（默认 0 表示不限制，支持 CORTEX_MAX_TASK_TOKENS 覆写）。"""
    raw = os.environ.get("CORTEX_MAX_TASK_TOKENS", "").strip()
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def max_task_cost_usd() -> float:
    """单根任务累计 USD 成本上限（默认 0.0 表示不限制，支持 CORTEX_MAX_TASK_COST_USD 覆写）。"""
    raw = os.environ.get("CORTEX_MAX_TASK_COST_USD", "").strip()
    if not raw:
        return 0.0
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


_SCHEMA = """
CREATE TABLE IF NOT EXISTS delegation_limits (
    root_task_id TEXT PRIMARY KEY,
    quota INTEGER NOT NULL, max_rework INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS delegation_charges (
    reservation_id TEXT PRIMARY KEY,
    root_task_id TEXT NOT NULL, session_id TEXT NOT NULL,
    units INTEGER NOT NULL CHECK(units>=0), rework INTEGER NOT NULL,
    probe_id TEXT UNIQUE, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS task_resource_usage (
    root_task_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS charges_by_root ON delegation_charges(root_task_id);
CREATE INDEX IF NOT EXISTS charges_by_session ON delegation_charges(session_id);
CREATE INDEX IF NOT EXISTS resource_by_session ON task_resource_usage(session_id);
"""


class SessionDelegationBudget(RuntimeStore):
    """同一事务内校验会话总量、根任务总量、返工深度与累计 Token/成本。清缓存不清账。"""

    def __init__(
        self,
        session_id: str = "",
        *,
        db_path: str | Path | None = None,
        quota: int | None = None,
        max_tokens: int | None = None,
        max_cost_usd: float | None = None,
    ) -> None:
        self.session_id = str(session_id or "").strip()
        self._quota = quota
        self._max_tokens = max(0, int(max_tokens)) if max_tokens is not None else None
        self._max_cost_usd = max(0.0, float(max_cost_usd)) if max_cost_usd is not None else None
        super().__init__(db_path, _SCHEMA)

    def _root(self, origin_task_id: str) -> str:
        return str(origin_task_id or "").strip() or f"session:{self.session_id}"

    def _limits(self) -> tuple[int, int, int]:
        total = max_session_delegations()
        root = _env_positive_int("CORTEX_MAX_ROOT_DELEGATIONS", total)
        if self._quota is not None:  # 隔离评测使用场景自身的固定预算
            total = root = self._quota
        return total, root, max_task_rework_depth()

    def _usage(self, conn: sqlite3.Connection, root: str) -> dict[str, int]:
        _, quota, max_rework = self._limits()
        limits = conn.execute("SELECT quota,max_rework FROM delegation_limits WHERE root_task_id=?", (root,)).fetchone()
        if limits:
            quota, max_rework = min(quota, limits[0]), min(max_rework, limits[1])
        used, depth = conn.execute(
            """SELECT COALESCE(SUM(units),0),COALESCE(SUM(units*rework),0)
               FROM delegation_charges WHERE root_task_id=?""", (root,),
        ).fetchone()
        return {"quota": quota, "consumed": used, "rework_count": depth, "max_rework": max_rework}

    def _session_total(self, conn: sqlite3.Connection) -> int:
        return int(conn.execute(
            "SELECT COALESCE(SUM(units),0) FROM delegation_charges WHERE session_id=?", (self.session_id,),
        ).fetchone()[0])

    def _resource_limits(self) -> tuple[int, float]:
        tok_limit = self._max_tokens if self._max_tokens is not None else max_task_tokens()
        cost_limit = self._max_cost_usd if self._max_cost_usd is not None else max_task_cost_usd()
        return tok_limit, cost_limit

    def _resource_usage(self, conn: sqlite3.Connection, root: str) -> dict[str, Any]:
        row = conn.execute(
            """SELECT prompt_tokens, completion_tokens, cached_tokens, total_tokens, cost_usd
               FROM task_resource_usage WHERE root_task_id=?""",
            (root,),
        ).fetchone()
        if not row:
            return {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cached_tokens": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
            }
        return {
            "prompt_tokens": int(row[0]),
            "completion_tokens": int(row[1]),
            "cached_tokens": int(row[2]),
            "total_tokens": int(row[3]),
            "cost_usd": float(row[4]),
        }

    def record_usage(
        self,
        origin_task_id: str = "",
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cached_tokens: int = 0,
        total_tokens: int | None = None,
        cost_usd: float = 0.0,
    ) -> dict[str, Any]:
        """原子累加任务级 Token 与 USD 成本，跨进程与重启持久生效。"""
        root = self._root(origin_task_id)
        p_tok = max(0, int(prompt_tokens))
        c_tok = max(0, int(completion_tokens))
        cached_tok = max(0, int(cached_tokens))
        t_tok = max(0, int(total_tokens)) if total_tokens is not None else (p_tok + c_tok)
        cost = max(0.0, float(cost_usd))
        now = time.time()
        with self.connect(write=True) as conn:
            conn.execute(
                """INSERT INTO task_resource_usage (
                       root_task_id, session_id, prompt_tokens, completion_tokens,
                       cached_tokens, total_tokens, cost_usd, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(root_task_id) DO UPDATE SET
                       prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                       completion_tokens = completion_tokens + excluded.completion_tokens,
                       cached_tokens = cached_tokens + excluded.cached_tokens,
                       total_tokens = total_tokens + excluded.total_tokens,
                       cost_usd = cost_usd + excluded.cost_usd,
                       updated_at = excluded.updated_at""",
                (root, self.session_id, p_tok, c_tok, cached_tok, t_tok, cost, now),
            )
            return self._resource_usage(conn, root)

    def resource_snapshot(self, origin_task_id: str = "") -> dict[str, Any]:
        tok_limit, cost_limit = self._resource_limits()
        with self.connect() as conn:
            res = self._resource_usage(conn, self._root(origin_task_id))
        return {**res, "max_tokens": tok_limit, "max_cost_usd": cost_limit}

    def _check(self, conn: sqlite3.Connection, root: str, rework: bool, n: int) -> str:
        total, _, _ = self._limits()
        current = self._session_total(conn)
        if current + n > total:
            return f"会话总委托次数已达上限（当前 {current}/{total}，本次请求 {n} 次）"
        usage = self._usage(conn, root)
        if usage["consumed"] + n > usage["quota"]:
            return f"根任务 {root} 委托次数已达上限（当前 {usage['consumed']}/{usage['quota']}）"
        if rework and usage["rework_count"] + n > usage["max_rework"]:
            return f"任务 {root} 返工/续跑深度已达上限（当前 {usage['rework_count']}/{usage['max_rework']}）"
        tok_limit, cost_limit = self._resource_limits()
        if tok_limit > 0 or cost_limit > 0.0:
            res = self._resource_usage(conn, root)
            if tok_limit > 0 and res["total_tokens"] >= tok_limit:
                return f"根任务 {root} Token 预算已耗尽（当前 {res['total_tokens']}/{tok_limit}）"
            if cost_limit > 0.0 and res["cost_usd"] >= cost_limit:
                return f"根任务 {root} 成本预算已耗尽（当前 ${res['cost_usd']:.4f}/${cost_limit:.4f}）"
        return ""

    def can_consume(
        self, origin_task_id: str = "", *, is_rework_or_resume: bool = False, count: int = 1,
    ) -> tuple[bool, str]:
        with self.connect() as conn:
            reason = self._check(conn, self._root(origin_task_id), is_rework_or_resume, max(1, int(count)))
            return not reason, reason

    def reserve(
        self, origin_task_id: str = "", *, is_rework_or_resume: bool = False, count: int = 1,
    ) -> tuple[str, str]:
        """原子预扣，返回仅限本次调用的预扣 ID 和失败原因。"""
        root, n = self._root(origin_task_id), max(1, int(count))
        with self.connect(write=True) as conn:
            reason = self._check(conn, root, is_rework_or_resume, n)
            if reason:
                return "", reason
            _, quota, max_rework = self._limits()
            conn.execute("INSERT OR IGNORE INTO delegation_limits VALUES (?,?,?)", (root, quota, max_rework))
            token = uuid.uuid4().hex
            conn.execute(
                """INSERT INTO delegation_charges(reservation_id,root_task_id,session_id,units,rework,created_at)
                   VALUES (?,?,?,?,?,?)""", (token, root, self.session_id, n, int(is_rework_or_resume), time.time()),
            )
            return token, ""

    def try_consume_delegation(
        self, origin_task_id: str = "", *, is_rework_or_resume: bool = False, count: int = 1,
    ) -> tuple[bool, str, bool]:
        """兼容旧端口。真实派发使用 reserve，将预扣凭证绑定到唯一委托。"""
        token, reason = self.reserve(origin_task_id, is_rework_or_resume=is_rework_or_resume, count=count)
        return bool(token), reason, bool(token and is_rework_or_resume)

    def bind_probe(self, reservation_id: str, origin_task_id: str, probe_id: str, *,
                   rework: bool = False, resume_same: bool = False) -> bool:
        """一次性绑定后，即使进程崩溃或 ACK 丢失，已派发额度也不能被普通退款回收。"""
        if not reservation_id or not probe_id:
            return False
        with self.connect(write=True) as conn:
            return conn.execute(
                """UPDATE delegation_charges SET probe_id=? WHERE reservation_id=? AND session_id=?
                   AND root_task_id=? AND units=1 AND (probe_id IS NULL OR (? AND probe_id=?)) AND rework>=?""",
                (probe_id, reservation_id, self.session_id, self._root(origin_task_id), resume_same, probe_id, int(rework)),
            ).rowcount == 1

    def root_for_delegation(self, probe_id: str) -> str:
        if not probe_id:
            return ""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT root_task_id FROM delegation_charges WHERE probe_id=? AND units>0", (probe_id,),
            ).fetchone()
            return row[0] if row else ""

    def cancel_unsent(self, reservation_id: str, probe_id: str | None = None) -> None:
        """仅派发器确认发送失败时携带原凭证与原 probe_id 撤销绑定。重复退款无效。"""
        with self.connect(write=True) as conn:
            conn.execute(
                """UPDATE delegation_charges SET units=0 WHERE reservation_id=? AND session_id=? AND probe_id IS ?""",
                (reservation_id, self.session_id, probe_id),
            )

    def refund(self, origin_task_id: str = "", *, counted_as_rework: bool = False, count: int = 1) -> None:
        """兼容未绑定的旧预扣。不能跨会话、跨任务或退还已经交给派发器的额度。"""
        remaining = max(0, int(count))
        with self.connect(write=True) as conn:
            rows = conn.execute(
                """SELECT reservation_id,units FROM delegation_charges WHERE session_id=? AND root_task_id=?
                   AND rework=? AND units>0 AND probe_id IS NULL ORDER BY rowid DESC""",
                (self.session_id, self._root(origin_task_id), int(counted_as_rework)),
            ).fetchall()
            for token, units in rows:
                if not remaining:
                    break
                amount = min(remaining, units)
                conn.execute("UPDATE delegation_charges SET units=units-? WHERE reservation_id=?", (amount, token))
                remaining -= amount

    def is_exhausted(self, origin_task_id: str = "") -> bool:
        return not self.can_consume(origin_task_id, is_rework_or_resume=bool(origin_task_id))[0]

    def root_snapshot(self, origin_task_id: str) -> dict[str, int]:
        with self.connect() as conn:
            state = self._usage(conn, self._root(origin_task_id))
            return {k: state[k] for k in ("quota", "consumed", "rework_count")}

    def snapshot(self) -> dict[str, Any]:
        total, _, max_rework = self._limits()
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT root_task_id, SUM(units*rework) FROM delegation_charges
                   WHERE root_task_id IN (SELECT root_task_id FROM delegation_charges WHERE session_id=?)
                   GROUP BY root_task_id HAVING SUM(units*rework)>0""", (self.session_id,),
            ).fetchall()
            return {"session_id": self.session_id, "total_delegations": self._session_total(conn),
                    "max_session_delegations": total, "rework_depth": dict(rows), "max_task_rework_depth": max_rework}


_session_budgets: "OrderedDict[str, SessionDelegationBudget]" = OrderedDict()
_budgets_lock = threading.Lock()


def get_session_budget(session_id: str) -> SessionDelegationBudget:
    """按 session_id 获取共享预算入口。丢弃实例、进程重启都不影响账本。"""
    sid = str(session_id or "").strip()
    if not sid:
        return SessionDelegationBudget("")
    with _budgets_lock:
        budget = _session_budgets.get(sid)
        if budget is not None and budget.path == runtime_path():
            _session_budgets.move_to_end(sid)
            return budget
        budget = SessionDelegationBudget(sid)
        _session_budgets[sid] = budget
        while len(_session_budgets) > MAX_TRACKED_SESSIONS:
            _session_budgets.popitem(last=False)
        return budget


def drop_session_budget(session_id: str) -> None:
    sid = str(session_id or "").strip()
    if not sid:
        return
    with _budgets_lock:
        _session_budgets.pop(sid, None)


def clear_all_session_budgets() -> None:
    with _budgets_lock:
        _session_budgets.clear()
