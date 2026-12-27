"""按工作区、伙伴与项目维护协作事项，不依赖对话窗口或底层模型。"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from modules.memory.event_store import EventStore

ROLE_TTL = timedelta(hours=24)
SECTIONS = ("partner_profile", "shared_goals", "delivered_artifacts", "pending_handoffs")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_collab (
    workspace TEXT NOT NULL,
    partner_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    section TEXT NOT NULL,
    item_id TEXT NOT NULL,
    value TEXT NOT NULL,
    status TEXT NOT NULL,
    session_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    model_name TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    source_message_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (workspace, partner_id, project_id, section, item_id)
)
"""


def _scope(workspace: str, partner_id: str, project_id: str) -> tuple[str, str, str]:
    if not workspace.strip() or not partner_id.strip() or not project_id.strip():
        raise ValueError("协作记录需要明确的工作区、伙伴与项目")
    return str(Path(workspace).expanduser().resolve()), partner_id, project_id


class CollabStore:
    def __init__(self, events: EventStore):
        self.events = events
        with events.connection(write=True) as conn:
            conn.execute(_SCHEMA)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_collab)")}
            if "revision" not in columns:
                conn.execute("ALTER TABLE memory_collab ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
            if "source_message_id" not in columns:
                conn.execute("ALTER TABLE memory_collab ADD COLUMN source_message_id TEXT NOT NULL DEFAULT ''")
            conn.execute("""CREATE INDEX IF NOT EXISTS idx_collab_task
                            ON memory_collab(workspace,partner_id,project_id,task_id,section,status)""")

    @staticmethod
    def _put(
        conn: sqlite3.Connection, scope: tuple[str, str, str], section: str, item_id: str,
        value: dict[str, Any] | None, status: str, session_id: str, task_id: str, model_name: str,
        source_message_id: str, expected_revision: int | None = None,
    ) -> int:
        if section not in SECTIONS or not item_id.strip():
            raise ValueError("协作记录需要有效的 section 和 item_id")
        if status not in ("open", "blocked", "done", "cancelled"):
            raise ValueError("未知的协作状态")
        key = (*scope, section, item_id)
        existing = conn.execute(
            """SELECT value,revision,task_id FROM memory_collab WHERE workspace=? AND partner_id=?
               AND project_id=? AND section=? AND item_id=?""", key,
        ).fetchone()
        revision = existing["revision"] if existing else 0
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision != revision):
            raise ValueError("协作事项版本已变更，请重新查询")
        if existing and existing["task_id"]:
            # 新会话的当前轮次 ID 不得改写交接所属的原任务。
            task_id = existing["task_id"]
        if value is None:
            if not existing:
                raise ValueError("新增协作事项需要提供 value")
            value = json.loads(existing["value"])
        if not isinstance(value, dict) or not value:
            raise ValueError("协作内容需要非空 JSON 对象")
        if section == "pending_handoffs" and status in ("open", "blocked"):
            required = ("summary", "next_action", "blocker") if status == "blocked" else ("summary", "next_action")
            if any(not isinstance(value.get(field), str) or not value[field].strip() for field in required):
                raise ValueError("交接需要 summary 和 next_action，阻塞时还需要 blocker")
        conn.execute(
            """INSERT INTO memory_collab
               (workspace, partner_id, project_id, section, item_id, value, status, session_id, task_id,
                model_name, updated_at, revision, source_message_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(workspace, partner_id, project_id, section, item_id) DO UPDATE SET
                 value=excluded.value, status=excluded.status, session_id=excluded.session_id,
                 task_id=excluded.task_id, model_name=excluded.model_name, updated_at=excluded.updated_at,
                 revision=excluded.revision, source_message_id=excluded.source_message_id""",
            (*key, json.dumps(value, ensure_ascii=False, allow_nan=False), status, session_id, task_id,
             model_name, datetime.now(UTC).isoformat(), revision + 1, source_message_id),
        )
        return revision + 1

    def upsert(
        self, *, workspace: str, partner_id: str, project_id: str, section: str, item_id: str,
        value: dict[str, Any] | None = None, status: str = "open", session_id: str = "", task_id: str = "",
        model_name: str = "", source_message_id: str = "", expected_revision: int | None = None,
    ) -> int:
        """仅更新当前伙伴的手工事项，关闭时可以省略正文。"""
        scope = _scope(workspace, partner_id, project_id)
        if item_id.startswith("@agent/"):
            raise ValueError("此标识保留给委托记录")
        with self.events.connection(write=True) as conn:
            return self._put(conn, scope, section, item_id, value, status, session_id, task_id, model_name,
                             source_message_id, expected_revision)

    @classmethod
    def _verify_role(cls, conn, scope, responsibility: str, model_name: str, session_id: str) -> dict:
        prior = conn.execute(
            """SELECT value FROM memory_collab WHERE workspace=? AND partner_id=? AND project_id=?
               AND section='partner_profile' AND item_id='@agent/role'""", scope,
        ).fetchone()
        old = json.loads(prior["value"]) if prior else {}
        revision = int(old.get("role_revision", 0))
        if not revision or responsibility != old.get("responsibility"):
            revision += 1
        profile = {"responsibility": responsibility, "role_revision": revision,
                   "last_verified_at": datetime.now(UTC).isoformat()}
        cls._put(conn, scope, "partner_profile", "@agent/role", profile, "open", session_id, "", model_name, "")
        return profile

    def verify_role(self, *, workspace: str, partner_id: str, project_id: str, responsibility: str,
                    model_name: str, session_id: str) -> dict:
        """供服务端用已核实的实例信息刷新职责。手写 profile 无权覆盖此项。"""
        if not responsibility.strip():
            raise ValueError("缺少当前职责")
        with self.events.connection(write=True) as conn:
            return self._verify_role(conn, _scope(workspace, partner_id, project_id),
                                     responsibility, model_name, session_id)

    @staticmethod
    def _current(profile: dict, now: datetime) -> bool:
        try:
            age = now - datetime.fromisoformat(profile["last_verified_at"])
            return bool(profile["responsibility"] and profile["role_revision"] and timedelta() <= age < ROLE_TTL)
        except (KeyError, TypeError, ValueError, OverflowError):
            return False

    @classmethod
    def _matches(cls, profile: dict, required: dict, now: datetime) -> bool:
        return bool(
            cls._current(profile, now)
            and required.get("required_role") == profile["responsibility"]
            and required.get("role_revision") == profile["role_revision"]
        )

    def handoff_task(self, *, workspace: str, partner_id: str, project_id: str,
                     delegation_id: str, responsibility: str) -> str:
        """在同一快照核对指定交接与当前职责，返回原任务，不受历史分页限制。"""
        scope = _scope(workspace, partner_id, project_id)
        with self.events.connection() as conn:
            row = conn.execute(
                """SELECT h.task_id, h.value AS required, p.value AS profile
                   FROM memory_collab h JOIN memory_collab p USING (workspace,partner_id,project_id)
                   WHERE h.workspace=? AND h.partner_id=? AND h.project_id=?
                     AND h.section='pending_handoffs' AND h.item_id=? AND h.status IN ('open','blocked')
                     AND p.section='partner_profile' AND p.item_id='@agent/role' AND p.status='open'""",
                (*scope, f"@agent/{delegation_id}"),
            ).fetchone()
        if row:
            profile = json.loads(row["profile"])
            if profile.get("responsibility") == responsibility and self._matches(
                profile, json.loads(row["required"]), datetime.now(UTC)
            ):
                return row["task_id"]
        return ""

    def track_delegation(
        self, *, workspace: str, partner_id: str, project_id: str, task_id: str, delegation_id: str,
        responsibility: str, delegator_id: str, session_id: str, model_name: str, goal: str = "",
        resume_from: str = "", outcome: str = "started", message_id: str = "",
    ) -> None:
        """可信调度路径生成关系和交接。成果只引用实例消息，模型手写的交接保持独立。"""
        scope = _scope(workspace, partner_id, project_id)
        if not task_id or not delegation_id or outcome not in ("started", "failed", "done"):
            raise ValueError("缺少任务、委托或执行状态")
        item_id = f"@agent/{delegation_id}"
        with self.events.connection(write=True) as conn:
            def put(section: str, value: dict | None, status: str, key: str = item_id) -> None:
                self._put(conn, scope, section, key, value, status, session_id, task_id, model_name, message_id)

            def handoff(key: str):
                return conn.execute(
                    """SELECT status,task_id,value FROM memory_collab WHERE workspace=? AND partner_id=? AND project_id=?
                       AND section='pending_handoffs' AND item_id=?""", (*scope, key),
                ).fetchone()

            old = handoff(item_id)
            if old and (old["task_id"] != task_id or old["status"] in ("done", "cancelled")):
                return
            if outcome == "started":
                if old:
                    return
                if resume_from:
                    previous = handoff(f"@agent/{resume_from}")
                    if previous and previous["task_id"] == task_id and previous["status"] in ("open", "blocked"):
                        put("pending_handoffs", None, "cancelled", f"@agent/{resume_from}")
                        put("shared_goals", None, "cancelled", f"@agent/{resume_from}")
                profile = self._verify_role(conn, scope, responsibility, model_name, session_id)
                put("shared_goals", {"goal": goal, "delegator_id": delegator_id,
                                     "delegation_id": delegation_id, "resumed_from": resume_from}, "open")
                put("pending_handoffs", {"summary": "已领取委托，尚未回传结果",
                                         "required_role": responsibility, "role_revision": profile["role_revision"],
                                         "next_action": "核对已完成步骤后继续共同任务"}, "open")
            elif outcome == "failed":
                if not old:
                    return
                put("pending_handoffs", {**json.loads(old["value"]), "summary": "委托中断", "blocker": f"参见实例消息 {message_id}",
                                         "next_action": "核对断点和操作回执后续跑未完成步骤"}, "blocked")
            elif outcome == "done" and message_id:
                put("delivered_artifacts", {"reference": f"agent_messages:{message_id}"}, "done")
                if old:
                    put("pending_handoffs", None, "done")
                    put("shared_goals", None, "done")

    def collaboration(
        self, *, workspace: str, partner_id: str, project_id: str, task_id: str = "",
        include_closed: bool = False, limit: int = 20, now: datetime | None = None,
    ) -> dict[str, Any]:
        """按稳定 ID 获取职责和任务视图。未完成交接在前，成果按所属任务精确关联。"""
        scope = _scope(workspace, partner_id, project_id)
        limit = max(1, min(100, int(limit)))
        with self.events.connection() as conn:
            rows = conn.execute(
                """WITH targets AS (
                     SELECT task_id,MAX(section='pending_handoffs' AND status IN ('open','blocked')) AS pending,
                            MAX(updated_at) AS recent FROM memory_collab
                     WHERE workspace=? AND partner_id=? AND project_id=? AND section!='partner_profile'
                       AND (?='' OR task_id=?) AND (? OR status IN ('open','blocked') OR
                            (section IN ('delivered_artifacts','shared_goals') AND status='done'))
                     GROUP BY task_id ORDER BY pending DESC,recent DESC,task_id LIMIT ?
                   ) SELECT c.* FROM memory_collab c LEFT JOIN targets t ON t.task_id=c.task_id
                     WHERE c.workspace=? AND c.partner_id=? AND c.project_id=?
                       AND (c.section='partner_profile' OR t.task_id IS NOT NULL)
                       AND (? OR c.status IN ('open','blocked') OR
                            (c.section IN ('delivered_artifacts','shared_goals') AND c.status='done'))
                     ORDER BY t.pending DESC,t.recent DESC,c.task_id,c.updated_at DESC,c.section,c.item_id""",
                (*scope, task_id, task_id, include_closed, limit, *scope, include_closed),
            ).fetchall()
        tasks: dict[str, dict[str, Any]] = {}
        profile = []
        for row in rows:
            item = {k: row[k] for k in ("item_id", "status", "session_id", "revision", "model_name",
                                         "source_message_id", "updated_at")}
            item["value"] = json.loads(row["value"])
            if row["section"] == "partner_profile":
                profile.append(item)
                continue
            group = tasks.setdefault(row["task_id"], {
                "task_id": row["task_id"], "shared_goals": [], "delivered_artifacts": [],
                "pending_handoffs": [], "next_actions": [], "closed_handoffs": [],
            })
            section = row["section"]
            if section == "pending_handoffs":
                if row["status"] in ("open", "blocked"):
                    group["next_actions"].append(item["value"]["next_action"])
                else:
                    section = "closed_handoffs"
            group[section].append(item)
        trusted: dict[str, Any] = next((p["value"] for p in profile if p["item_id"] == "@agent/role" and p["status"] == "open"), {})
        now = now or datetime.now(UTC)
        verified = self._current(trusted, now)
        for task in tasks.values():
            for item in task["pending_handoffs"]:
                required = item["value"]
                item["can_handoff"] = bool(
                    item["item_id"].startswith("@agent/") and self._matches(trusted, required, now)
                )
        return {"partner_id": partner_id, "project_id": project_id,
                "remembered": bool(rows), "role_verified": verified,
                "role_revision": trusted.get("role_revision", 0),
                "last_verified_at": trusted.get("last_verified_at", ""),
                "current_responsibility": trusted.get("responsibility", "") if verified else "",
                "partner_profile": profile, "tasks": list(tasks.values())}

    def list_items(
        self,
        *,
        workspace: str,
        partner_id: str,
        project_id: str,
        section: str = "",
        include_closed: bool = False,
    ) -> list[dict[str, Any]]:
        """按最近更新排序，同一时间按分区和稳定 ID 排序。"""
        scope = _scope(workspace, partner_id, project_id)
        sql = "SELECT * FROM memory_collab WHERE workspace=? AND partner_id=? AND project_id=?"
        args = list(scope)
        if section:
            sql += " AND section=?"
            args.append(section)
        if not include_closed:
            sql += " AND status IN ('open','blocked')"
        sql += " ORDER BY updated_at DESC, section, item_id"
        with self.events.connection() as conn:
            rows = conn.execute(sql, args)
            return [{**dict(row), "value": json.loads(row["value"])} for row in rows]


def default_collab_store() -> CollabStore:
    return CollabStore(EventStore.get_instance())
