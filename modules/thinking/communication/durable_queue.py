"""关键委托的 SQLite 收件箱。按投递令牌确认，租约过期后可被另一进程领取。"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from infra.runtime_sqlite import RuntimeStore

_SCHEMA = """
CREATE TABLE IF NOT EXISTS durable_messages(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_id TEXT NOT NULL UNIQUE,
    recipient TEXT NOT NULL,
    dedup_key TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ready',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL,
    available_at REAL NOT NULL,
    expires_at REAL,
    token TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    UNIQUE(recipient,dedup_key)
);
CREATE INDEX IF NOT EXISTS durable_ready ON durable_messages(recipient,status,available_at);
"""
_READY = """status IN ('ready','inflight') AND available_at<=?
    AND attempts<max_attempts AND (expires_at IS NULL OR expires_at>?)"""
_LEASE = """msg_id=? AND token=? AND status='inflight' AND available_at>?
    AND (expires_at IS NULL OR expires_at>?)"""


class BusBackpressureError(RuntimeError):
    """可靠队列积压达到高水位上限，拒绝新消息以避免静默丢弃。"""


class DurableQueue(RuntimeStore):
    def __init__(self, path: str | Path, lease_seconds: float, max_attempts: int, *, max_pending: int = 0):
        super().__init__(path, _SCHEMA)
        self.lease_seconds = max(0.01, float(lease_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self.max_pending = max(0, int(max_pending))

    def enqueue(self, body: dict[str, Any], key: str, expires_at: float | None,
                acknowledges: tuple[str, str] | None = None) -> tuple[str, bool]:
        encoded = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        with self.connect(write=True) as conn:
            now = time.time()
            existing = conn.execute(
                "SELECT msg_id FROM durable_messages WHERE recipient=? AND dedup_key=?",
                (body["recipient"], key),
            ).fetchone()
            if existing is not None:
                if acknowledges:
                    updated = conn.execute(
                        "UPDATE durable_messages SET status='acked',body='',token='',updated_at=? "
                        f"WHERE {_LEASE}",
                        (now, *acknowledges, now, now),
                    )
                    if updated.rowcount != 1:
                        raise ValueError("委托领取已失效")
                return existing["msg_id"], False
            if self.max_pending > 0:
                pending = int(conn.execute(
                    "SELECT count(*) FROM durable_messages WHERE recipient=? AND status IN ('ready','inflight') "
                    "AND (expires_at IS NULL OR expires_at>?)",
                    (body["recipient"], now),
                ).fetchone()[0])
                if pending >= self.max_pending:
                    raise BusBackpressureError(
                        f"接收者 {body['recipient']} 可靠队列积压已达上限 ({pending}/{self.max_pending})"
                    )
            if acknowledges:
                # 写出最终结果与确认原委托必须同成同败。丢失租约的旧执行者不能回传。
                updated = conn.execute(
                    "UPDATE durable_messages SET status='acked',body='',token='',updated_at=? "
                    f"WHERE {_LEASE}",
                    (now, *acknowledges, now, now),
                )
                if updated.rowcount != 1:
                    raise ValueError("委托领取已失效")
            inserted = conn.execute(
                """INSERT INTO durable_messages
                   (msg_id, recipient, dedup_key, body, max_attempts, available_at, expires_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (body["msg_id"], body["recipient"], key, encoded, self.max_attempts, now, expires_at, now),
            )
            if inserted.rowcount == 1:
                return body["msg_id"], True
            row = conn.execute("SELECT msg_id FROM durable_messages WHERE recipient=? AND dedup_key=?",
                               (body["recipient"], key)).fetchone()
            if not row:
                raise ValueError("消息 ID 已被另一投递占用")
            return row["msg_id"], False

    def receive(self, recipient: str, limit: int, *, peek: bool = False,
                delegation_ids: tuple[str, ...] | None = None) -> list[dict]:
        if limit <= 0:
            return []
        with self.connect(write=not peek) as conn:
            now = time.time()
            if not peek:
                conn.execute(
                    """UPDATE durable_messages SET status='dead',token='',updated_at=?
                       WHERE recipient=? AND status IN ('ready','inflight')
                         AND ((available_at<=? AND attempts>=max_attempts) OR expires_at<=?)""",
                    (now, recipient, now, now),
                )
            # 过滤发生在领取和增加尝试次数之前，避免旧任务的结果耗尽当前任务的重投次数。
            match = ""
            params: list[Any] = [recipient, now, now]
            if delegation_ids is not None:
                match = """ AND json_extract(NULLIF(body,''),'$.content.delegation_id')
                            IN (SELECT value FROM json_each(?))"""
                params.append(json.dumps(delegation_ids))
            rows = conn.execute(
                f"SELECT * FROM durable_messages WHERE recipient=? AND {_READY}{match} ORDER BY seq LIMIT ?",
                (*params, limit),
            ).fetchall()
            deliveries = []
            for row in rows:
                payload = json.loads(row["body"])
                if not peek:
                    token = uuid.uuid4().hex
                    conn.execute(
                        """UPDATE durable_messages SET status='inflight', attempts=attempts+1,token=?,
                           available_at=?,updated_at=? WHERE seq=?""", (token, now + self.lease_seconds, now, row["seq"]),
                    )
                    payload.update(delivery_token=token, delivery_attempt=row["attempts"] + 1)
                deliveries.append(payload)
            return deliveries

    def complete(self, msg_id: str, token: str, *, retry_after: float | None = None) -> bool:
        """ACK 后只保留去重凭证，清除消息正文。失败重试到上限后进死信队列。"""
        if not token:
            return False
        with self.connect(write=True) as conn:
            now = time.time()
            cur = conn.execute(
                f"""UPDATE durable_messages SET status=CASE WHEN ? THEN 'acked'
                     WHEN attempts>=max_attempts THEN 'dead' ELSE 'ready' END,
                     body=CASE WHEN ? THEN '' ELSE body END, token='', available_at=?, updated_at=?
                   WHERE {_LEASE}""",
                (retry_after is None, retry_after is None, now + max(0.0, retry_after or 0.0), now,
                 msg_id, token, now, now),
            )
            return cur.rowcount == 1

    def renew(self, msg_id: str, token: str) -> bool:
        with self.connect(write=True) as conn:
            now = time.time()
            return conn.execute(
                f"UPDATE durable_messages SET available_at=?,updated_at=? WHERE {_LEASE}",
                (now + self.lease_seconds, now, msg_id, token, now, now),
            ).rowcount == 1

    def ready_counts(self, recipient: str | None = None) -> dict[str, int]:
        with self.connect() as conn:
            now = time.time()
            clause = " AND recipient=?" if recipient else ""
            args = (now, now, recipient) if recipient else (now, now)
            return dict(conn.execute(f"SELECT recipient,count(*) FROM durable_messages WHERE {_READY}"
                                     f"{clause} GROUP BY recipient", args).fetchall())

    def status(self, msg_id: str) -> dict:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT msg_id,recipient,status,attempts,available_at,updated_at FROM durable_messages
                   WHERE msg_id=?""", (msg_id,),
            ).fetchone()
            return dict(row) if row else {}
