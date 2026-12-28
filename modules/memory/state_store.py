"""按身份和会话读取最新状态，使用同库事务记录每次变更。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from infra.memory_lifecycle import effective_status, parse_valid_until
from modules.memory.dedup import build_source_ref
from modules.memory.event_journal import STATE_TYPES, state_event_type
from modules.memory.event_store import EventStore, MemoryEvent

NAMESPACES = ("permission", "constraint", "preference", "task")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_states (
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    namespace TEXT NOT NULL,
    state_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    supersedes_version INTEGER,
    status TEXT NOT NULL,
    value TEXT NOT NULL,
    source_event_id TEXT NOT NULL UNIQUE,
    source_message_id TEXT NOT NULL DEFAULT '',
    valid_until TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, session_id, namespace, state_key, version)
)
"""


@dataclass(frozen=True)
class MemoryState:
    owner_id: str
    session_id: str
    namespace: str
    state_key: str
    version: int
    supersedes_version: int | None
    status: str
    value: Any
    source_event_id: str
    source_message_id: str
    valid_until: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> MemoryState:
        fields = {key: row[key] for key in cls.__annotations__}
        fields["value"] = json.loads(fields["value"])
        return cls(**fields)


class StateStore:
    def __init__(self, events: EventStore):
        self.events = events
        with events.connection() as conn:
            conn.execute(_SCHEMA)
            missing = not conn.execute("SELECT 1 FROM memory_states LIMIT 1").fetchone() and conn.execute(
                "SELECT 1 FROM events WHERE version>0 LIMIT 1"
            ).fetchone()
        if missing:
            self.rebuild()

    def set_state(
        self,
        *,
        owner_id: str,
        namespace: str,
        state_key: str,
        value: Any = None,
        session_id: str = "",
        source_session_id: str = "",
        source_message_id: str = "",
        valid_until: str = "",
        revoke: bool = False,
        pending: bool = False,
        task_id: str = "",
        role_id: str = "",
        instance_id: str = "",
        model_name: str = "",
        event_time: str = "",
        expected_version: int | None = None,
    ) -> MemoryState:
        """session_id 为空时跨会话生效。撤销追加无值版本，保留旧值仅供审计。"""
        if not owner_id.strip() or namespace not in NAMESPACES or not state_key.strip():
            raise ValueError("状态需要有效的 owner_id、namespace 和 state_key")
        if pending and (revoke or namespace == "task"):
            raise ValueError("待确认状态不支持撤销或任务")
        if not revoke and value is None:
            raise ValueError("set_state 需要提供 value")
        if revoke:
            value, valid_until = None, ""
        if valid_until:
            parse_valid_until(valid_until)
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if session_id and source_session_id and session_id != source_session_id:
            raise ValueError("会话状态来源与作用域不一致")
        if expected_version is not None and (type(expected_version) is not int or expected_version < 0):
            raise ValueError("expected_version 必须为非负整数")
        operation = "待确认" if pending else "撤销" if revoke else "设置"
        event = MemoryEvent(
            id=uuid.uuid4().hex,
            owner_id=owner_id,
            session_id=session_id or source_session_id,
            scope="session" if session_id else "owner",
            source_message_id=source_message_id,
            role_id=role_id,
            instance_id=instance_id,
            model_name=model_name,
            task_id=task_id,
            fact=f"{operation} {namespace}.{state_key}" + ("" if revoke else f" = {encoded}"),
            status="pending" if pending else "revoked" if revoke else "active",
            valid_until=valid_until,
            event_type=f"{namespace}.pending" if pending else state_event_type(namespace, revoke),
            state_key=state_key,
            state_value=json.loads(encoded),
        )
        key = (owner_id, session_id, namespace, state_key)
        with self.events.audit_change(event) as conn:
            event.time = datetime.now(UTC).isoformat()
            event.event_time = event_time or event.time
            previous = self._latest(conn, key)
            current_version = previous["version"] if previous else 0
            if expected_version is not None and current_version != expected_version:
                raise ValueError("状态版本冲突，请重新读取当前状态")
            if source_message_id and conn.execute(
                "SELECT 1 FROM memory_states WHERE owner_id=? AND session_id=? AND namespace=? "
                "AND state_key=? AND source_message_id=? LIMIT 1", (*key, source_message_id),
            ).fetchone():
                raise ValueError("来源消息已记录该状态变更，拒绝重复应用")
            event.version = current_version + 1
            event.source_refs = [{
                **build_source_ref(event), "namespace": namespace, "state_key": state_key,
                "version": str(event.version), "message_id": source_message_id,
            }]
            state = self._project(conn, event, previous)
        return state

    @staticmethod
    def _latest(conn: sqlite3.Connection, key: tuple[str, str, str, str]) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT version, source_event_id FROM memory_states "
            "WHERE owner_id=? AND session_id=? AND namespace=? AND state_key=? "
            "ORDER BY version DESC LIMIT 1", key,
        ).fetchone()

    @classmethod
    def _project(
        cls, conn: sqlite3.Connection, event: MemoryEvent, previous: sqlite3.Row | None,
    ) -> MemoryState:
        """实时投影和离线重放共享同一版本规则，排序与模型、时间戳和访问次数无关。"""
        namespace, _, action = event.event_type.partition(".")
        key = (event.owner_id, event.session_id if event.scope == "session" else "", namespace, event.state_key)
        prior = previous["version"] if previous else None
        revoked = action == "revoked"
        if (event.event_type not in STATE_TYPES or event.version != (prior or 0) + 1
                or (event.state_value is None) != revoked or not event.state_key):
            raise ValueError("状态事件无效或版本链不连续")
        if previous:
            retired = "revoked" if revoked else "superseded"
            conn.execute("UPDATE memory_states SET status=? WHERE source_event_id=? AND status IN ('active','pending')",
                         (retired, previous["source_event_id"]))
            conn.execute(
                "INSERT INTO event_retirements SELECT source_event_id,status,? FROM memory_states "
                "WHERE source_event_id=?", (event.id, previous["source_event_id"]),
            )
        status = "pending" if action == "pending" else "revoked" if revoked else "active"
        conn.execute(
            "INSERT INTO memory_states "
            "(owner_id, session_id, namespace, state_key, version, supersedes_version, "
            "status, value, source_event_id, source_message_id, valid_until, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*key, event.version, prior, status, json.dumps(event.state_value, ensure_ascii=False, allow_nan=False),
             event.id, event.source_message_id, event.valid_until, event.time),
        )
        return MemoryState(*key, event.version, prior, status, event.state_value,
                           event.id, event.source_message_id, event.valid_until, event.time)

    def rebuild(self) -> int:
        """由仅追加的事件重建状态与失效索引。缺版或损坏会回滚整个重建。"""
        count = 0
        with self.events.connection(write=True) as conn:
            if conn.execute(
                "SELECT 1 FROM memory_states s LEFT JOIN events e ON s.source_event_id=e.id "
                "WHERE e.id IS NULL OR e.version=0 LIMIT 1"
            ).fetchone():
                raise ValueError("状态缺少来源事件，拒绝覆盖原投影")
            conn.execute("DELETE FROM memory_states")
            conn.execute("DELETE FROM event_retirements WHERE event_id IN (SELECT id FROM events WHERE version>0)")
            for row in conn.execute("SELECT * FROM events WHERE version>0 ORDER BY version,id"):
                event = MemoryEvent.from_dict(dict(row))
                key = (event.owner_id, event.session_id if event.scope == "session" else "",
                       event.event_type.partition(".")[0], event.state_key)
                self._project(conn, event, self._latest(conn, key))
                count += 1
        return count

    def version(self, owner_id: str, namespace: str, state_key: str, session_id: str = "") -> int:
        """包括已过期和撤销版本。CAS 必须针对精确作用域，不能用可见快照。"""
        with self.events.connection() as conn:
            row = self._latest(conn, (owner_id, session_id, namespace, state_key))
            return row["version"] if row else 0

    def owner_versions(self, owner_id: str, session_id: str):
        """单次读取各作用域最新版本，用于异步候选的 compare-and-set。"""
        from collections import defaultdict

        with self.events.connection() as conn:
            rows = conn.execute(
                """SELECT namespace, state_key, session_id, MAX(version) AS version FROM memory_states
                   WHERE owner_id=? AND session_id IN ('', ?) GROUP BY namespace, state_key, session_id""",
                (owner_id, session_id),
            ).fetchall()
        return defaultdict(int, {
            (r["namespace"], r["state_key"], "session" if r["session_id"] else "owner"): r["version"]
            for r in rows
        })

    def history(
        self, owner_id: str, namespace: str, state_key: str, session_id: str = ""
    ) -> list[MemoryState]:
        with self.events.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM memory_states WHERE owner_id=? AND session_id=? AND namespace=? "
                "AND state_key=? ORDER BY version",
                (owner_id, session_id, namespace, state_key),
            )
            return [MemoryState.from_row(row) for row in rows]

    def snapshot(
        self,
        owner_id: str,
        session_id: str = "",
        *,
        include_revocations: bool = False,
        include_pending: bool = False,
    ) -> list[MemoryState]:
        """先选会话覆盖及最新版本，再判定有效性。撤销和到期绝不回退至旧授权。"""
        with self.events.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT *, ROW_NUMBER() OVER (
                        PARTITION BY namespace, state_key ORDER BY session_id DESC, version DESC
                    ) AS rank
                    FROM memory_states WHERE owner_id=? AND session_id IN ('', ?)
                ) WHERE rank=1
            """,
                (owner_id, session_id),
            )
            latest = [MemoryState.from_row(row) for row in rows]
        now = datetime.now(UTC)
        visible = [
            state
            for state in latest
            if effective_status(state, now) == "active"
            or (include_pending and state.status == "pending")
            or (include_revocations and state.namespace == "permission" and state.status == "revoked")
        ]
        return sorted(visible, key=lambda s: (NAMESPACES.index(s.namespace), s.state_key))


def default_state_store() -> StateStore:
    return StateStore(EventStore.get_instance())
