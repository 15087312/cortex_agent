"""事件原文和可重建的检索索引。旧库迁移不从事实正文推断权限。"""

from __future__ import annotations

import sqlite3

STATE_TYPES = {
    "preference.pending", "permission.pending", "constraint.pending",
    "preference.changed", "permission.granted", "constraint.changed", "task.changed",
    "preference.revoked", "permission.revoked", "constraint.revoked", "task.revoked",
}


def state_event_type(namespace: str, revoked: bool) -> str:
    action = "revoked" if revoked else "granted" if namespace == "permission" else "changed"
    return f"{namespace}.{action}"


def migrate_journal(conn: sqlite3.Connection) -> None:
    """调用方持有 BEGIN IMMEDIATE。只在升级时回填时间、来源和历史结构化版本。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
    for name, spec in {
        "source_message_id": "TEXT NOT NULL DEFAULT ''",
        "event_time": "TEXT NOT NULL DEFAULT ''",
        "scope": "TEXT NOT NULL DEFAULT 'owner'",
        "event_type": "TEXT NOT NULL DEFAULT 'fact.recorded'",
        "state_key": "TEXT NOT NULL DEFAULT ''",
        "version": "INTEGER NOT NULL DEFAULT 0",
        "state_value": "TEXT NOT NULL DEFAULT 'null'",
    }.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE events ADD COLUMN {name} {spec}")
    if "event_time" not in columns:
        conn.execute("UPDATE events SET event_time=COALESCE(time,'')")
        conn.execute("""
            UPDATE events SET source_message_id=(
                SELECT CASE WHEN count(DISTINCT message_id)=1 THEN min(message_id) ELSE '' END
                FROM (
                    SELECT CASE WHEN j.type='object' THEN NULLIF(json_extract(j.value,'$.message_id'),'') END AS message_id
                    FROM json_each(CASE WHEN json_valid(source_refs) THEN source_refs ELSE '[]' END) j
                )
            )
            WHERE source_refs!='[]'
        """)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_states'").fetchone():
            for row in conn.execute("SELECT * FROM memory_states"):
                # 老版本将已撤销的前一条记录也标为 revoked，只有空值版本是撤销事件。
                revoked = row["status"] == "revoked" and row["value"] == "null"
                conn.execute("""
                    UPDATE events SET event_type=?, state_key=?, version=?, state_value=?,
                        scope=?, source_message_id=?, status=?, superseded_by=''
                    WHERE id=? AND owner_id=?
                """, (state_event_type(row["namespace"], revoked), row["state_key"], row["version"],
                      row["value"], "session" if row["session_id"] else "owner", row["source_message_id"],
                      "revoked" if revoked else "active", row["source_event_id"], row["owner_id"]))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS event_retirements (
            event_id TEXT PRIMARY KEY, status TEXT NOT NULL, successor_id TEXT NOT NULL DEFAULT ''
        )
    """)
    if "event_time" not in columns and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_states'"
    ).fetchone():
        conn.execute("""
            INSERT INTO event_retirements(event_id,status,successor_id)
            SELECT a.source_event_id, a.status, b.source_event_id FROM memory_states a
              JOIN memory_states b ON a.owner_id=b.owner_id AND a.session_id=b.session_id
              AND a.namespace=b.namespace AND a.state_key=b.state_key AND b.version=a.version+1
        """)
    conn.execute("CREATE TABLE IF NOT EXISTS event_removals(event_id TEXT PRIMARY KEY)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS event_conflicts (
            event_id TEXT NOT NULL, other_id TEXT NOT NULL, PRIMARY KEY(event_id, other_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_conflicts_other ON event_conflicts(other_id)")
    if "event_time" not in columns:
        conn.execute("""
            INSERT OR IGNORE INTO event_conflicts
            SELECT e.id, j.value FROM events e, json_each(
                CASE WHEN json_valid(e.conflict_with) THEN e.conflict_with ELSE '[]' END
            ) j WHERE j.type='text'
        """)
    has_mentions = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_mentions'"
    ).fetchone() is not None
    if not has_mentions and "event_time" in columns:
        # 兼容从 f0c836a9（已含 event_time 列、尚未建 event_mentions 表）升级的存量库：
        # 修正旧逻辑将多来源事件的 source_message_id 误设为首条消息 ID 的问题。
        conn.execute("DROP TRIGGER IF EXISTS immutable_event")
        conn.execute("""
            UPDATE events SET source_message_id=''
            WHERE version=0 AND source_message_id!='' AND source_refs!='[]'
              AND (
                  SELECT count(DISTINCT message_id)
                  FROM (
                      SELECT CASE WHEN j.type='object' THEN NULLIF(json_extract(j.value,'$.message_id'),'') END AS message_id
                      FROM json_each(CASE WHEN json_valid(source_refs) THEN source_refs ELSE '[]' END) j
                  )
              ) != 1
        """)
    # 首次来源随原始事件冻结。后续提及独立追加，视图保留最近 50 份额外引用并按时间正序输出。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS event_mentions (
            seq INTEGER PRIMARY KEY, event_id TEXT NOT NULL, source_key TEXT NOT NULL,
            source_ref TEXT NOT NULL, UNIQUE(event_id,source_key)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mention_recent ON event_mentions(event_id,seq)")
    view = {row[1] for row in conn.execute("PRAGMA table_info(memory_events)")}
    view_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='view' AND name='memory_events'"
    ).fetchone()
    view_sql = (view_sql_row[0] or "") if view_sql_row else ""
    if view and ("mention_refs" not in view or "ORDER BY seq ASC" not in view_sql):
        conn.execute("DROP VIEW memory_events")
    conn.execute("""
        CREATE VIEW IF NOT EXISTS memory_events AS
          SELECT e.*, COALESCE(r.status,e.status) AS live_status,
                 COALESCE(r.successor_id,e.superseded_by) AS successor_id,
                 (SELECT json_group_array(json(source_ref)) FROM (
                     SELECT source_ref FROM (
                         SELECT seq, source_ref FROM event_mentions m WHERE m.event_id=e.id ORDER BY seq DESC LIMIT 50
                     ) ORDER BY seq ASC
                 )) AS mention_refs
          FROM events e LEFT JOIN event_retirements r ON e.id=r.event_id
          WHERE NOT EXISTS (SELECT 1 FROM event_removals d WHERE d.event_id=e.id)
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_scope ON events(owner_id,scope,session_id,task_id)")
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_state_event_version ON events(
            owner_id,scope,CASE WHEN scope='session' THEN session_id ELSE '' END,
            substr(event_type,1,instr(event_type,'.')-1),state_key,version
        ) WHERE version>0
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS immutable_sources BEFORE UPDATE OF source_refs ON events
        BEGIN SELECT RAISE(ABORT, 'immutable event sources'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS immutable_event BEFORE UPDATE OF
            id, fact, type, importance, time, session_id, owner_id, role_id, instance_id, model_name,
            task_id, event_time, event_type, state_key, version, state_value, source_message_id, scope,
            conflict_with, valid_until, status, superseded_by, thought, lesson, keywords ON events
        BEGIN SELECT RAISE(ABORT, 'immutable event'); END
    """)


def scope_filter(session_id: str, task_id: str, prefix: str = "") -> tuple[str, list[str]]:
    """缺失调用上下文时只读已授权 owner 的普通事件。会话覆盖即使已撤销也遮蔽全局值。"""
    parts = [f"{prefix}scope='owner'"]
    values: list[str] = []
    if session_id:
        parts.append(f"({prefix}scope='session' AND {prefix}session_id=?)")
        values.append(session_id)
    if task_id:
        parts.append(f"({prefix}scope='task' AND {prefix}task_id=?)")
        values.append(task_id)
    return "(" + " OR ".join(parts) + ")", values


def related_events(
    conn: sqlite3.Connection, event_id: str, owner_id: str, session_id: str, task_id: str,
) -> list[sqlite3.Row]:
    """只沿同一 owner 下有权查看的边扩散，双向查冲突和正向查替代。UNION 消除环。"""
    clause, values = scope_filter(session_id, task_id, "v.")
    return conn.execute(f"""
        WITH RECURSIVE links(id) AS (
            VALUES (?)
            UNION
            SELECT v.id FROM links l JOIN memory_events src ON src.id=l.id
              JOIN memory_events v ON v.id=src.successor_id
              WHERE v.owner_id=? AND {clause}
            UNION
            SELECT v.id FROM links l JOIN event_conflicts c ON c.event_id=l.id OR c.other_id=l.id
              JOIN memory_events v ON v.id=CASE WHEN c.event_id=l.id THEN c.other_id ELSE c.event_id END
              WHERE v.owner_id=? AND {clause}
        )
        SELECT v.* FROM links JOIN memory_events v ON v.id=links.id
        WHERE v.owner_id=? AND {clause}
    """, (event_id, *([owner_id, *values] * 3))).fetchall()
