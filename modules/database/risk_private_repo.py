"""Risk 双人私聊独立受保护存储仓库。

安全边界（docs/RISK_MODE_ARCHITECTURE.md §5.1 / §5.3 / §5.5 / §8.1）：
- 独立 SQLite 文件（默认 ~/.cortex/private/risk_private.db，目录 0700、文件 0600）。
- 与主聊天库、黑板、agent_messages、session_events、记忆库完全物理隔离。
- 日志仅记录匿名计数与错误码，严禁输出私聊正文。
- 严格执行双人配对 (member_lo < member_hi) 与成员身份校验；第三人（含总指挥）拒绝枚举与读取。
"""
from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from utils.logger import setup_logger

logger = setup_logger("risk_private_repo")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _default_private_db_path() -> Path:
    return Path.home() / ".cortex" / "private" / "risk_private.db"


class RiskPrivateAccessError(PermissionError):
    """私聊访问越权（第三人/非本会话/已关闭线程）。"""


class RiskPrivateRepository:
    def __init__(self, db_path: Optional[Path | str] = None) -> None:
        self._db_path = Path(db_path) if db_path else _default_private_db_path()
        self._lock = threading.RLock()
        self._initialized = False

    def _ensure_init(self) -> None:
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self._db_path.parent, 0o700)
            except OSError:
                pass
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS risk_private_threads (
                        thread_id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        member_lo TEXT NOT NULL,
                        member_hi TEXT NOT NULL,
                        last_seq INTEGER NOT NULL DEFAULT 0,
                        state TEXT NOT NULL DEFAULT 'open',
                        expires_at TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        CHECK (member_lo < member_hi),
                        UNIQUE (run_id, member_lo, member_hi)
                    );
                    CREATE TABLE IF NOT EXISTS risk_private_messages (
                        message_id TEXT PRIMARY KEY,
                        thread_id TEXT NOT NULL,
                        seq INTEGER NOT NULL,
                        sender_id TEXT NOT NULL,
                        round_no INTEGER NOT NULL DEFAULT 0,
                        body TEXT NOT NULL,
                        request_id TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        UNIQUE (thread_id, seq),
                        UNIQUE (thread_id, sender_id, request_id)
                    );
                    CREATE TABLE IF NOT EXISTS risk_private_decisions (
                        decision_id TEXT PRIMARY KEY,
                        thread_id TEXT NOT NULL,
                        message_id TEXT NOT NULL,
                        recipient_id TEXT NOT NULL,
                        decision TEXT NOT NULL,
                        opaque_request_id TEXT NOT NULL,
                        state TEXT NOT NULL DEFAULT 'recorded',
                        expires_at TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        UNIQUE (message_id, recipient_id)
                    );
                    CREATE INDEX IF NOT EXISTS ix_rpt_session_run
                        ON risk_private_threads(session_id, run_id);
                    CREATE INDEX IF NOT EXISTS ix_rpm_thread_seq
                        ON risk_private_messages(thread_id, seq);
                    CREATE INDEX IF NOT EXISTS ix_rpd_thread
                        ON risk_private_decisions(thread_id);
                    """
                )
                conn.commit()
            finally:
                conn.close()
            try:
                os.chmod(self._db_path, 0o600)
            except OSError:
                pass
            self._initialized = True

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _is_expired(expires_at_iso: Optional[str]) -> bool:
        if not expires_at_iso:
            return False
        try:
            return datetime.fromisoformat(expires_at_iso) <= _utcnow()
        except (ValueError, TypeError, OverflowError, OSError):
            return False

    def get_or_create_thread(
        self,
        *,
        session_id: str,
        run_id: str,
        member_a: str,
        member_b: str,
        retention_days: int = 7,
    ) -> Dict[str, Any]:
        if not member_a or not member_b or member_a == member_b:
            raise ValueError("私聊线程必须由两个不同的有效成员组成")
        self._ensure_init()
        lo, hi = (member_a, member_b) if member_a < member_b else (member_b, member_a)
        now = _utcnow()
        # retention_days == 0 表示“运行结束时清理”；retention_days < 0（-1）表示“永久保存”（永不过期）
        expires_at = None if int(retention_days) <= 0 else now + timedelta(days=int(retention_days))
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM risk_private_threads WHERE run_id=? AND member_lo=? AND member_hi=?",
                    (run_id, lo, hi),
                ).fetchone()
                if row is not None:
                    return dict(row)
                thread_id = f"rth_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """INSERT INTO risk_private_threads
                       (thread_id, session_id, run_id, member_lo, member_hi, last_seq, state, expires_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, 0, 'open', ?, ?, ?)""",
                    (thread_id, session_id, run_id, lo, hi, _iso(expires_at), _iso(now), _iso(now)),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM risk_private_threads WHERE thread_id=?", (thread_id,)
                ).fetchone()
                return dict(row)
            finally:
                conn.close()

    def post_message(
        self,
        *,
        thread_id: str,
        sender_id: str,
        body: str,
        round_no: int = 0,
        request_id: str = "",
    ) -> Tuple[Dict[str, Any], bool]:
        """写入一条私聊消息（验证发送者属于线程配对，幂等按 sender+request_id）。"""
        self._ensure_init()
        req_id = request_id or f"pm_{uuid.uuid4().hex[:12]}"
        with self._lock:
            conn = self._connect()
            try:
                th = conn.execute(
                    "SELECT * FROM risk_private_threads WHERE thread_id=?", (thread_id,)
                ).fetchone()
                if th is None or th["state"] != "open" or self._is_expired(th["expires_at"]):
                    raise RiskPrivateAccessError("thread_not_available")
                if sender_id not in (th["member_lo"], th["member_hi"]):
                    raise RiskPrivateAccessError("sender_not_participant")
                dup = conn.execute(
                    "SELECT * FROM risk_private_messages WHERE thread_id=? AND sender_id=? AND request_id=?",
                    (thread_id, sender_id, req_id),
                ).fetchone()
                if dup is not None:
                    return dict(dup), False
                next_seq = int(th["last_seq"]) + 1
                msg_id = f"pmsg_{uuid.uuid4().hex[:12]}"
                now_iso = _iso(_utcnow())
                conn.execute(
                    """INSERT INTO risk_private_messages
                       (message_id, thread_id, seq, sender_id, round_no, body, request_id, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (msg_id, thread_id, next_seq, sender_id, round_no, body, req_id, now_iso),
                )
                conn.execute(
                    "UPDATE risk_private_threads SET last_seq=?, updated_at=? WHERE thread_id=?",
                    (next_seq, now_iso, thread_id),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM risk_private_messages WHERE message_id=?", (msg_id,)
                ).fetchone()
                return dict(row), True
            finally:
                conn.close()

    def list_threads_for_member(self, run_id: str, member_id: str) -> List[Dict[str, Any]]:
        """成员仅能枚举自己参与的线程（第三者与非参与总指挥拿不到其他配对）。"""
        self._ensure_init()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """SELECT thread_id, session_id, run_id, member_lo, member_hi, last_seq, state, expires_at, updated_at
                       FROM risk_private_threads
                       WHERE run_id=? AND state='open' AND (member_lo=? OR member_hi=?)
                       ORDER BY updated_at DESC""",
                    (run_id, member_id, member_id),
                ).fetchall()
                return [dict(r) for r in rows if not self._is_expired(r["expires_at"])]
            finally:
                conn.close()

    def read_messages_for_member(
        self,
        *,
        thread_id: str,
        member_id: str,
        after_seq: int = 0,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """成员读取自己所在线程的消息；非参与者抛 RiskPrivateAccessError。"""
        self._ensure_init()
        capped = max(1, min(limit, 200))
        with self._lock:
            conn = self._connect()
            try:
                th = conn.execute(
                    "SELECT * FROM risk_private_threads WHERE thread_id=?", (thread_id,)
                ).fetchone()
                if th is None or th["state"] != "open" or self._is_expired(th["expires_at"]):
                    raise RiskPrivateAccessError("thread_not_available")
                if member_id not in (th["member_lo"], th["member_hi"]):
                    raise RiskPrivateAccessError("member_not_participant")
                rows = conn.execute(
                    """SELECT message_id, thread_id, seq, sender_id, round_no, body, created_at
                       FROM risk_private_messages
                       WHERE thread_id=? AND seq>?
                       ORDER BY seq ASC LIMIT ?""",
                    (thread_id, after_seq, capped),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    # ── 用户只读旁观接口（必须经上层授权凭证校验后调用） ──────────────────

    def list_threads_for_user(self, session_id: str, run_id: str) -> List[Dict[str, Any]]:
        self._ensure_init()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """SELECT thread_id, session_id, run_id, member_lo, member_hi, last_seq, state, expires_at, updated_at
                       FROM risk_private_threads
                       WHERE session_id=? AND run_id=? AND state='open'
                       ORDER BY updated_at DESC""",
                    (session_id, run_id),
                ).fetchall()
                return [dict(r) for r in rows if not self._is_expired(r["expires_at"])]
            finally:
                conn.close()

    def read_thread_for_user(
        self,
        *,
        session_id: str,
        run_id: str,
        thread_id: str,
        after_seq: int = 0,
        limit: int = 100,
    ) -> Optional[Dict[str, Any]]:
        self._ensure_init()
        capped = max(1, min(limit, 200))
        with self._lock:
            conn = self._connect()
            try:
                th = conn.execute(
                    """SELECT thread_id, session_id, run_id, member_lo, member_hi, last_seq, state, expires_at, updated_at
                       FROM risk_private_threads
                       WHERE thread_id=? AND session_id=? AND run_id=? AND state='open'""",
                    (thread_id, session_id, run_id),
                ).fetchone()
                if th is None or self._is_expired(th["expires_at"]):
                    return None
                msgs = conn.execute(
                    """SELECT message_id, thread_id, seq, sender_id, round_no, body, created_at
                       FROM risk_private_messages
                       WHERE thread_id=? AND seq>?
                       ORDER BY seq ASC LIMIT ?""",
                    (thread_id, after_seq, capped),
                ).fetchall()
                decs = conn.execute(
                    """SELECT message_id, recipient_id, decision, state, updated_at
                       FROM risk_private_decisions
                       WHERE thread_id=?""",
                    (thread_id,),
                ).fetchall()
                return {
                    "thread": dict(th),
                    "messages": [dict(m) for m in msgs],
                    "decisions": [dict(d) for d in decs],
                }
            finally:
                conn.close()

    def record_decision(
        self,
        *,
        thread_id: str,
        message_id: str,
        recipient_id: str,
        decision: str,
        opaque_request_id: Optional[str] = None,
        state: str = "recorded",
    ) -> Tuple[Dict[str, Any], bool]:
        """为 (message_id, recipient_id) 记录唯一主管决策（仅收信主管可决定一次）。"""
        self._ensure_init()
        with self._lock:
            conn = self._connect()
            try:
                th = conn.execute(
                    "SELECT member_lo, member_hi, expires_at, state FROM risk_private_threads WHERE thread_id=?",
                    (thread_id,),
                ).fetchone()
                if th is None or th["state"] != "open" or self._is_expired(th["expires_at"]):
                    raise RiskPrivateAccessError("thread_not_available")
                if recipient_id not in (th["member_lo"], th["member_hi"]):
                    raise RiskPrivateAccessError("recipient_not_participant")
                existing = conn.execute(
                    "SELECT * FROM risk_private_decisions WHERE message_id=? AND recipient_id=?",
                    (message_id, recipient_id),
                ).fetchone()
                if existing is not None:
                    return dict(existing), False
                dec_id = f"pdec_{uuid.uuid4().hex[:12]}"
                opaque = opaque_request_id or f"rreq_{uuid.uuid4().hex[:16]}"
                now_iso = _iso(_utcnow())
                conn.execute(
                    """INSERT INTO risk_private_decisions
                       (decision_id, thread_id, message_id, recipient_id, decision, opaque_request_id, state, expires_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (dec_id, thread_id, message_id, recipient_id, decision, opaque, state, th["expires_at"], now_iso, now_iso),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM risk_private_decisions WHERE decision_id=?", (dec_id,)
                ).fetchone()
                return dict(row), True
            finally:
                conn.close()

    def update_decision_state(self, decision_id: str, state: str) -> bool:
        self._ensure_init()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE risk_private_decisions SET state=?, updated_at=? WHERE decision_id=?",
                    (state, _iso(_utcnow()), decision_id),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def delete_thread(self, session_id: str, run_id: str, thread_id: str) -> bool:
        """物理删除指定线程及其消息与决策。"""
        self._ensure_init()
        with self._lock:
            conn = self._connect()
            try:
                th = conn.execute(
                    "SELECT thread_id FROM risk_private_threads WHERE thread_id=? AND session_id=? AND run_id=?",
                    (thread_id, session_id, run_id),
                ).fetchone()
                if th is None:
                    return False
                conn.execute("DELETE FROM risk_private_decisions WHERE thread_id=?", (thread_id,))
                conn.execute("DELETE FROM risk_private_messages WHERE thread_id=?", (thread_id,))
                conn.execute("DELETE FROM risk_private_threads WHERE thread_id=?", (thread_id,))
                conn.commit()
                return True
            finally:
                conn.close()

    def delete_session_private_data(self, session_id: str) -> int:
        self._ensure_init()
        with self._lock:
            conn = self._connect()
            try:
                tids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT thread_id FROM risk_private_threads WHERE session_id=?",
                        (session_id,),
                    ).fetchall()
                ]
                for tid in tids:
                    conn.execute("DELETE FROM risk_private_decisions WHERE thread_id=?", (tid,))
                    conn.execute("DELETE FROM risk_private_messages WHERE thread_id=?", (tid,))
                conn.execute("DELETE FROM risk_private_threads WHERE session_id=?", (session_id,))
                conn.commit()
                return len(tids)
            finally:
                conn.close()

    def purge_run(self, session_id: str, run_id: str) -> int:
        """清理指定 run 的全部私聊线程（用于 retention_days=0 运行结束即清理）。"""
        self._ensure_init()
        with self._lock:
            conn = self._connect()
            try:
                tids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT thread_id FROM risk_private_threads WHERE session_id=? AND run_id=?",
                        (session_id, run_id),
                    ).fetchall()
                ]
                for tid in tids:
                    conn.execute("DELETE FROM risk_private_decisions WHERE thread_id=?", (tid,))
                    conn.execute("DELETE FROM risk_private_messages WHERE thread_id=?", (tid,))
                    conn.execute("DELETE FROM risk_private_threads WHERE thread_id=?", (tid,))
                conn.commit()
                return len(tids)
            finally:
                conn.close()

    def purge_expired(self, now: Optional[datetime] = None) -> int:
        """清理到期私聊（线程、消息、决策一并清除）。"""
        self._ensure_init()
        cutoff = _iso(now or _utcnow())
        with self._lock:
            conn = self._connect()
            try:
                tids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT thread_id FROM risk_private_threads WHERE expires_at IS NOT NULL AND expires_at <= ?",
                        (cutoff,),
                    ).fetchall()
                ]
                for tid in tids:
                    conn.execute("DELETE FROM risk_private_decisions WHERE thread_id=?", (tid,))
                    conn.execute("DELETE FROM risk_private_messages WHERE thread_id=?", (tid,))
                    conn.execute("DELETE FROM risk_private_threads WHERE thread_id=?", (tid,))
                conn.commit()
                return len(tids)
            finally:
                conn.close()


_private_repo: Optional[RiskPrivateRepository] = None
_private_repo_lock = threading.Lock()


def get_risk_private_repo() -> RiskPrivateRepository:
    global _private_repo
    if _private_repo is None:
        with _private_repo_lock:
            if _private_repo is None:
                _private_repo = RiskPrivateRepository()
    return _private_repo
