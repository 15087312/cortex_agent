"""SQLite-backed custom node library.

A custom node is a published workflow plus an interface: name, icon, colour,
input parameters and output variables. The engine expands it into a
``subflow`` node at compile time, so custom nodes never execute new code.

Database path: ``$CORTEXFLOW_DB_PATH`` or ``<project_root>/data/cortexflow.db``.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from modules.plugins.cortexflow.engine.store.common import default_db_path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS custom_nodes (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  icon TEXT NOT NULL DEFAULT 'box',
  color TEXT NOT NULL DEFAULT '#64748b',
  source_workflow_id TEXT NOT NULL,
  source_version INTEGER,
  inputs TEXT NOT NULL DEFAULT '[]',
  outputs TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat()


class CustomNodeStore:
    """Thread-safe store for user-published nodes."""

    def __init__(self, path: Path | str | None = None):
        self._path = Path(path) if path else default_db_path()
        self._lock = threading.Lock()
        if str(self._path) != ":memory:":
            self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    def clear(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM custom_nodes")

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM custom_nodes ORDER BY updated_at DESC"
            ).fetchall()
        return [self._row(r) for r in rows]

    def get(self, node_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM custom_nodes WHERE id = ?", (node_id,)
            ).fetchone()
        return self._row(row) if row else None

    def exists(self, node_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM custom_nodes WHERE id = ?", (node_id,)
            ).fetchone()
        return row is not None

    def save(self, record: dict[str, Any]) -> dict[str, Any]:
        """Insert or update a custom node record."""
        node_id = str(record["id"]).strip()
        if not node_id:
            raise ValueError("custom node id is required")
        now = _now()
        payload = {
            "id": node_id,
            "name": record.get("name") or node_id,
            "description": record.get("description") or "",
            "icon": record.get("icon") or "box",
            "color": record.get("color") or "#64748b",
            "source_workflow_id": record["source_workflow_id"],
            "source_version": record.get("source_version"),
            "inputs": json.dumps(record.get("inputs") or [], ensure_ascii=False),
            "outputs": json.dumps(record.get("outputs") or [], ensure_ascii=False),
        }
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT id FROM custom_nodes WHERE id = ?", (node_id,)
            ).fetchone()
            if existing:
                self._conn.execute(
                    "UPDATE custom_nodes SET name = ?, description = ?, icon = ?, "
                    "color = ?, source_workflow_id = ?, source_version = ?, "
                    "inputs = ?, outputs = ?, updated_at = ? WHERE id = ?",
                    (
                        payload["name"],
                        payload["description"],
                        payload["icon"],
                        payload["color"],
                        payload["source_workflow_id"],
                        payload["source_version"],
                        payload["inputs"],
                        payload["outputs"],
                        now,
                        node_id,
                    ),
                )
            else:
                self._conn.execute(
                    "INSERT INTO custom_nodes (id, name, description, icon, color, "
                    "source_workflow_id, source_version, inputs, outputs, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        node_id,
                        payload["name"],
                        payload["description"],
                        payload["icon"],
                        payload["color"],
                        payload["source_workflow_id"],
                        payload["source_version"],
                        payload["inputs"],
                        payload["outputs"],
                        now,
                        now,
                    ),
                )
        return self.get(node_id) or {}

    def delete(self, node_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM custom_nodes WHERE id = ?", (node_id,)
            )
            return cur.rowcount > 0

    @staticmethod
    def _row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "description": row["description"],
            "icon": row["icon"],
            "color": row["color"],
            "source_workflow_id": row["source_workflow_id"],
            "source_version": row["source_version"],
            "inputs": json.loads(row["inputs"] or "[]"),
            "outputs": json.loads(row["outputs"] or "[]"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()
