"""真实 SQLite 与 MCP 入口的跨会话、换模型交接回归。"""

import json
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from infra.mcp.combined_provider import CombinedToolExecutor
from infra.mcp.types import ToolCallRequest
from infra.tool_manager.service_registry import get_capability
from modules.memory.collab_store import CollabStore
from modules.memory.event_store import EventStore
from modules.thinking.context.structured_memory import runner_memory_context
from modules.thinking.core.model_runner import ModelRunner


@pytest.fixture
def collab(tmp_path, take_over):
    events = EventStore(str(tmp_path / "db"), str(tmp_path / "idx"), str(tmp_path / "ids"))
    take_over("event_store", lambda: events)
    store = get_capability("collab_store")()
    assert isinstance(store, CollabStore) and store.events is events
    yield store
    events.close()


def _runner(workspace, session_id="one", project_id="project", instance_id="writer"):
    r = ModelRunner.__new__(ModelRunner)
    r.workdir, r.session_id, r.project_id = str(workspace), session_id, project_id
    r._instance_id, r.model_id, r.tier = instance_id, f"backend-{session_id}", "expert"
    r.identity = SimpleNamespace(role="author", name="写作伙伴", model_name=r.model_id)
    r.instance = SimpleNamespace(identity=r.identity)
    r._thinker = SimpleNamespace(_context_window_size=32000)
    r._task_id = f"task-{session_id}"
    r.blackboard = r._active_skill = None
    r._visible_tool_whitelist = list
    r._build_knowledge_prompt_section = lambda: ""
    return r


def _manage(runner, data, action="update_collab"):
    executor = CombinedToolExecutor(MagicMock(get_tool=lambda name: None))
    ctx = runner_memory_context(runner)
    result = executor.execute(
        ToolCallRequest(
            tool_name="memory_manage",
            caller_role=runner.tier,
            caller_model_id=runner.model_id,
            params={"action": action, "data": data},
            metadata={"_caller_context": asdict(ctx)},
        )
    )
    assert result.success, result.error
    return json.loads(result.result)


def test_handoff_uses_trusted_scope_survives_reopen_and_closes(tmp_path, collab):
    first = _runner(tmp_path)
    scope = {"workspace": str(tmp_path), "project_id": "project", "partner_id": "expert::writer"}
    assert _manage(
        first, {"namespace": "constraint", "state_key": "locale", "value": "使用简体中文"}, action="set_state"
    )["success"]
    sections = {
        "partner_profile": {"name": "写作伙伴", "workflow": "先审提纲"},
        "shared_goals": {"goal": "写设计", "acceptance": "可重放迁移"},
        "delivered_artifacts": {"path": "docs/design.md", "commit": "abc"},
        "pending_handoffs": {"summary": "待验证迁移", "blocker": "缺样本", "next_action": "生成旧库样本"},
    }
    for section, value in sections.items():
        result = _manage(
            first,
            {
                "section": section,
                "item_id": "item",
                "value": value,
                "status": "blocked" if section == "pending_handoffs" else "open",
                "workspace": "/other",
                "partner_id": "expert::other",
                "project_id": "other",
            },
        )
        assert result["success"], result
    collab.events.close()
    rows = collab.list_items(**scope)
    assert {r["section"]: r["value"] for r in rows} == sections
    assert all(r["session_id"] == "one" and r["model_name"] == "backend-one" for r in rows)
    second = _runner(tmp_path, session_id="two")
    prompt = second._build_system_prompt_for_mode()
    assert "使用简体中文" in prompt and "未完成交接" in prompt
    assert "缺样本" in prompt and "生成旧库样本" in prompt and "task-one" in prompt
    assert "先审提纲" not in prompt
    assert "生成旧库样本" not in _runner(tmp_path, project_id="other")._build_memory_prompt_section()
    assert "生成旧库样本" not in _runner(tmp_path / "other")._build_memory_prompt_section()
    assert not _runner(tmp_path, instance_id="other")._build_memory_prompt_section()
    assert _manage(second, {"section": "pending_handoffs", "item_id": "item", "status": "done"})["success"]
    assert "生成旧库样本" not in first._build_memory_prompt_section()
    assert len(collab.list_items(**scope)) == 3
    closed = collab.list_items(**scope, include_closed=True, section="pending_handoffs")[0]
    assert closed["status"] == "done" and closed["value"] == sections["pending_handoffs"]


def test_invalid_handoffs_and_missing_endpoints_do_not_break_other_layer(tmp_path, collab, take_over):
    runner = _runner(tmp_path)
    base = {"section": "pending_handoffs", "item_id": "migrate"}
    assert "error" in _manage(runner, {**base, "value": {"summary": "缺下一步"}})
    assert "error" in _manage(runner, {**base, "status": "done"})
    value = {"summary": "迁移", "next_action": "校验版本"}
    assert "error" in _manage(runner, {**base, "status": "blocked", "value": value})
    assert _manage(runner, {**base, "value": value})["success"]
    assert _manage(runner, {"namespace": "task", "state_key": "task", "value": "已备份"}, action="set_state")[
        "success"
    ]
    take_over("state_store", MagicMock(side_effect=RuntimeError("unavailable")))
    assert "校验版本" in runner._build_memory_prompt_section()
    take_over("state_store", lambda: SimpleNamespace(snapshot=lambda *a, **k: []))
    take_over("collab_store", MagicMock(side_effect=RuntimeError("unavailable")))
    assert runner._build_memory_prompt_section() == ""


def test_tool_schemas_are_serializable_for_both_tool_transports():
    from infra.tool_manager.tool_registry import ToolRegistry

    manage = ToolRegistry.get_tool("memory_manage")
    query = ToolRegistry.get_tool("event_query")
    assert manage.to_json_schema()["properties"]["data"]["type"] == "object"
    assert query.to_json_schema()["properties"]["include_inactive"]["type"] == "boolean"
    json.dumps([manage.params, query.params])


def _query(runner, **params):
    from infra.memory_scope import memory_access_context
    from infra.tool_manager.tools.collab_query import collab_query

    with memory_access_context(runner_memory_context(runner)):
        return json.loads(collab_query(**params))


def test_query_follows_root_across_models_without_reopening_a_completed_handoff(tmp_path, collab):
    from modules.thinking.context.structured_memory import track_instance_work

    first = _runner(tmp_path)
    first._delegation_id, first._return_to_model_id = "job-1", "reviewer"
    first._origin_task_id, first._task_description = "root-1", "核对版本迁移"
    track_instance_work(first, outcome="started")
    track_instance_work(first, outcome="failed", message_id="msg-1")
    collab.events.close()

    resumed = _runner(tmp_path, session_id="two")
    resumed._origin_task_id = first._origin_task_id
    resumed._delegation_id, resumed._resume_from_delegation_id = "job-2", "job-1"
    resumed._task_description = "从断点核对版本迁移"
    data = _query(resumed, task_id="root-1", partner_id="writer")
    assert data["partner_id"] == "expert::writer" and data["current_responsibility"] == "author"
    task, = data["tasks"]
    assert task["task_id"] == "root-1"
    assert task["shared_goals"][0]["value"]["delegator_id"] == "reviewer"
    assert task["pending_handoffs"][0]["source_message_id"] == "msg-1"
    assert task["next_actions"][0] in resumed._build_memory_prompt_section()
    assert "核对版本迁移" in resumed._build_memory_prompt_section()
    assert _query(resumed, task_id="other")["tasks"] == []
    assert _query(_runner(tmp_path, project_id="other"))["tasks"] == []
    assert _query(_runner(tmp_path / "other"))["tasks"] == []
    assert _query(resumed, partner_id="*")["denied"]
    assert _query(resumed, partner_id="expert::other")["denied"]

    track_instance_work(resumed, outcome="started")
    track_instance_work(first, outcome="done", message_id="stale")
    track_instance_work(resumed, outcome="done", message_id="msg-2")
    track_instance_work(resumed, outcome="failed", message_id="late-failure")
    task, = _query(first)["tasks"]
    assert task["next_actions"] == task["pending_handoffs"] == []
    assert len(task["shared_goals"]) == 1
    assert task["shared_goals"][0]["value"]["resumed_from"] == "job-1"
    assert task["shared_goals"][0]["status"] == "done"
    artifact, = task["delivered_artifacts"]
    assert artifact["value"] == {"reference": "agent_messages:msg-2"}
    assert artifact["model_name"] == "backend-two"
    history, = _query(first, include_closed=True)["tasks"]
    assert {i["status"] for i in history["closed_handoffs"]} == {"done", "cancelled"}
    assert "未完成交接" not in resumed._build_memory_prompt_section()


def test_update_collab_rejects_stale_revision_and_preserves_task_id(tmp_path, collab):
    first, second = _runner(tmp_path), _runner(tmp_path, session_id="two")
    base = {"section": "pending_handoffs", "item_id": "verify"}
    value = {"summary": "已备份", "next_action": "校验摘要"}
    created = _manage(first, {**base, "value": value, "expected_revision": 0})
    assert created["revision"] == 1
    assert _manage(second, {**base, "status": "done", "expected_revision": 1})["revision"] == 2
    assert "error" in _manage(first, {**base, "value": value, "expected_revision": 1})
    assert "error" in _manage(first, {**base, "item_id": "@agent/role", "value": value})
    task, = _query(second, include_closed=True)["tasks"]
    assert task["task_id"] == "task-one" and task["closed_handoffs"][0]["revision"] == 2
    assert task["closed_handoffs"][0]["value"] == value and not task["next_actions"]


def test_instance_aliases_do_not_expand_to_a_shared_backend_or_display_name(tmp_path, collab):
    from infra.memory_scope import resolve_memory_access

    ctx = runner_memory_context(_runner(tmp_path))
    assert set(resolve_memory_access("read", ctx=ctx).allowed_owner_ids) == {"writer", "expert::writer"}
    for target in ("backend-one", "expert::backend-one", "写作伙伴"):
        assert not resolve_memory_access("read", ctx=ctx, requested_owner_id=target).allowed


@pytest.mark.parametrize("change,expected", [
    ("backend", (True, True, True)),
    ("namesake", (False, False, False)),
    ("role", (True, True, False)),
    ("expired", (True, False, False)),
])
def test_partner_evidence(tmp_path, collab, change, expected):
    from datetime import UTC, datetime, timedelta
    scope = dict(workspace=str(tmp_path), project_id="p", partner_id="expert::writer")
    collab.track_delegation(**scope, task_id="root", session_id="s1", delegation_id="job",
                            responsibility="author", delegator_id="sup", model_name="first", goal="draft")
    collab.upsert(**scope, section="partner_profile", item_id="display", value={"name": "甲", "role": "admin"})
    if change == "namesake":
        scope["partner_id"] = "expert::other"
    elif change != "expired":
        collab.verify_role(**scope, responsibility="reader" if change == "role" else "author",
                           model_name="second", session_id="s2")
    collab.events.close()
    now = datetime.now(UTC) + timedelta(days=2 if change == "expired" else 0)
    view = collab.collaboration(**scope, now=now)
    can = any(i["can_handoff"] for t in view["tasks"] for i in t["pending_handoffs"])
    assert (view["remembered"], view["role_verified"], can) == expected
    if change != "namesake":
        assert view["tasks"][0]["shared_goals"][0]["value"]["goal"] == "draft"
        assert view["role_revision"] == (2 if change == "role" else 1)
        assert view["last_verified_at"]
    if change == "expired":
        assert not view["current_responsibility"]
        collab.verify_role(**scope, responsibility="author", model_name="first", session_id="s2")
        assert collab.collaboration(**scope)["tasks"][0]["pending_handoffs"][0]["can_handoff"]


async def test_runner_checks_queued_handoff_before_start(tmp_path, collab, monkeypatch):
    from unittest.mock import AsyncMock

    from modules.thinking.core.runner_manager import ModelRunnerManager
    from modules.thinking.identity import ModelIdentity

    role = ModelIdentity.from_template("code_writer").role
    scope = dict(workspace=str(tmp_path), project_id="p", partner_id="expert::writer")
    collab.track_delegation(**scope, task_id="original", session_id="one", delegation_id="job",
                            responsibility=role, delegator_id="sup", model_name="first", goal="draft")
    start = AsyncMock()
    monkeypatch.setattr(ModelRunner, "start", start)
    factory = SimpleNamespace(create_expert=lambda identity: SimpleNamespace(identity=identity, client=MagicMock()))
    monkeypatch.setattr("modules.thinking.model_factory.get_model_factory", lambda: factory)
    manager = ModelRunnerManager(session_id="two")

    async def resume(root="original", partner="writer"):
        return await manager.start_runner(
            "code_writer", "继续", instance_id=partner, task_id="new", project_id="p",
            workdir=str(tmp_path), resume_from_delegation_id="job", origin_task_id=root,
        )

    assert not await resume(partner="other")
    assert not await resume(root="unrelated")
    collab.verify_role(**scope, responsibility="reviewer", model_name="other", session_id="two")
    assert not await resume()
    collab.verify_role(**scope, responsibility=role, model_name="new", session_id="two")
    assert not await resume()  # 职责已变更两次，原交接仍需重签。
    start.assert_not_awaited()
    collab.track_delegation(**scope, task_id="original", session_id="two", delegation_id="fresh",
                            responsibility=role, delegator_id="sup", model_name="new", goal="draft")
    assert await manager.start_runner(
        "code_writer", "继续", instance_id="writer", task_id="new", project_id="p",
        workdir=str(tmp_path), resume_from_delegation_id="fresh",
    ) == "writer"
    assert manager._runners["writer"]._origin_task_id == "original"
    start.assert_awaited_once()
