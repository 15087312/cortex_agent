"""验证状态链和审计事件原子提交，以及提示词和工具的身份一致性。"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from infra.memory_scope import MemoryAccessContext, memory_access_context
from infra.tool_manager.tools.memory_manage import memory_manage
from modules.memory.event_store import EventStore
from modules.memory.state_store import StateStore, default_state_store
from modules.thinking.context.structured_memory import runner_memory_context
from modules.thinking.core.model_runner import ModelRunner

OWNER = "large::primary"
KEY = {"owner_id": OWNER, "namespace": "permission", "state_key": "email"}


def _events(tmp_path):
    return EventStore(str(tmp_path / "memory.db"), str(tmp_path / "index"), str(tmp_path / "ids"))


@pytest.fixture
def states(tmp_path, take_over):
    events = _events(tmp_path)
    take_over("event_store", lambda: events)
    take_over("state_store", default_state_store)
    # 所有状态测试均不依赖向量服务。
    take_over("embedding_engine", lambda: SimpleNamespace(_loaded=False, _attempted=True))
    yield StateStore(events)
    events.close()


def _runner(session="s1", model="first", ident="primary"):
    r = ModelRunner.__new__(ModelRunner)
    r.tier, r.model_id, r.session_id = "large", ident, session
    r.identity = SimpleNamespace(role="commander", name="主模型", model_name=model)
    r.instance = SimpleNamespace(identity=r.identity)
    r._task_id = "t1"
    r._thinker = SimpleNamespace(_context_window_size=32000)
    r.blackboard = r._active_skill = None
    r._visible_tool_whitelist = list
    r._build_knowledge_prompt_section = lambda: ""
    return r


def test_state_transitions_trace_audit_and_never_restore_old_value(states):
    first = states.set_state(**KEY, value="读写", source_session_id="s1", source_message_id="m1")
    second = states.set_state(**KEY, value="只读")
    assert states.snapshot(OWNER, "s2") == [second]
    third = states.set_state(**KEY, revoke=True)
    assert states.snapshot(OWNER, "s2") == []
    assert states.snapshot(OWNER, "s2", include_revocations=True) == [third]
    chain = states.history(**KEY)
    assert [(s.version, s.supersedes_version, s.status) for s in chain] == [
        (1, None, "superseded"),
        (2, 1, "revoked"),
        (3, 2, "revoked"),
    ]
    assert chain[0].value == "读写" and chain[-1].value is None
    events = [states.events.get_event(s.source_event_id) for s in chain]
    assert [e.status for e in events] == [s.status for s in chain]
    assert [e.superseded_by for e in events] == [second.source_event_id, third.source_event_id, ""]
    assert events[0].source_refs[0]["message_id"] == first.source_message_id == "m1"
    assert events[0].source_refs[0]["session_id"] == "s1"
    states.set_state(**KEY, value="有效")
    states.set_state(**KEY, value="过期", valid_until="2020-01-01")
    assert states.snapshot(OWNER) == []


def test_session_priority_and_tombstone_scope_survive_restart(states, tmp_path):
    global_state = states.set_state(**KEY, value=True)
    local = states.set_state(**KEY, session_id="s1", value=False)
    assert states.snapshot(OWNER, "s1") == [local]
    assert states.snapshot(OWNER, "s2") == [global_state]
    assert states.snapshot("large::other", "s1") == []
    states.set_state(**KEY, session_id="s1", revoke=True)
    states.events.close()
    reopened = _events(tmp_path)
    assert StateStore(reopened).snapshot(OWNER, "s1") == []
    assert StateStore(reopened).snapshot(OWNER, "s2") == [global_state]
    reopened.close()


def test_audit_failure_rolls_back_every_change(states):
    old = states.set_state(**KEY, value=True)
    with states.events.connection() as conn:
        conn.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT, 'audit failed'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit failed"):
        states.set_state(**KEY, revoke=True)
    assert states.history(**KEY) == [old]
    assert states.events.count_events() == 1
    assert states.events.get_event(old.source_event_id).status == "active"


def test_concurrent_stores_serialize_versions(states, tmp_path):
    other = _events(tmp_path)
    stores = [states, StateStore(other)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: stores[i % 2].set_state(**KEY, value=i), range(12)))
    chain = states.history(**KEY)
    assert [s.version for s in chain] == list(range(1, 13))
    assert states.snapshot(OWNER) == [chain[-1]]
    assert states.events.count_events() == 12
    other.close()


def test_runner_and_tool_share_owner_but_ignore_forged_scope(states):
    r = _runner()
    with memory_access_context(runner_memory_context(r)):
        denied = json.loads(memory_manage(action="set_state", owner_id="large::other", data=KEY))
        assert denied["denied"]
        written = json.loads(
            memory_manage(
                action="set_state",
                data=json.dumps(
                    {
                        "namespace": "preference",
                        "state_key": "language",
                        "value": "简体中文",
                        "owner_id": "large::other",
                        "source_message_id": "m42",
                    }
                ),
            )
        )
        assert written["success"]
        assert json.loads(
            memory_manage(
                action="set_state",
                data={
                    "namespace": "task",
                    "state_key": "local",
                    "session_only": True,
                    "value": "仅本轮",
                },
            )
        )["success"]
        assert json.loads(memory_manage(action="revoke_state", data=KEY))["success"]
    ev = states.events.get_event(written["event_id"])
    assert (ev.session_id, ev.owner_id, ev.task_id, ev.model_name) == ("s1", OWNER, "t1", "first")
    assert ev.source_refs[0]["message_id"] == "m42"
    assert "仅本轮" in r._build_memory_prompt_section()
    new_prompt = _runner("s2", "other-model")._build_system_prompt_for_mode()
    assert "简体中文" in new_prompt and "仅本轮" not in new_prompt
    assert "已撤销权限" in new_prompt and "email" in new_prompt
    assert not _runner(ident="other")._build_memory_prompt_section()
    with memory_access_context(MemoryAccessContext("pet", "7", caller_owner_id="pet:7", scope="pet")):
        assert json.loads(memory_manage(action="set_state", data=KEY))["denied"]


def test_state_validation_and_budget(states):
    with pytest.raises(ValueError):
        states.set_state(**KEY, value=True, valid_until="never")
    with pytest.raises(ValueError):
        states.set_state(**KEY)
    states.set_state(owner_id=OWNER, namespace="preference", state_key="huge", value="很长" * 5000)
    states.set_state(**KEY, revoke=True)
    prompt = _runner()._build_memory_prompt_section()
    assert "已撤销权限" in prompt and "超出预算" in prompt and "很长" not in prompt


async def test_audit_events_use_the_same_lifecycle_for_vector_recall(states, take_over):
    from modules.memory.event_retrieval import EventRetrieval

    def embed(text):
        return [0.8, 0.6] if "只读" in text else [1.0, 0.0]

    engine = SimpleNamespace(_loaded=True, _attempted=True, embed=embed)
    take_over("embedding_engine", lambda: engine)
    states.events._embedding_dim = 2
    retrieval = EventRetrieval(states.events, engine, SimpleNamespace(find_anchor_nodes=lambda *a, **kw: []))
    old = states.set_state(**KEY, value="读写")
    new = states.set_state(**KEY, value="只读")
    states.set_state(**KEY, session_id="private", value="其他会话私有值")
    latest = await retrieval.retrieve("邮件", owner_id=OWNER, max_results=1)
    assert [ev.id for ev in latest] == [new.source_event_id]
    states.set_state(**KEY, revoke=True)
    assert not await retrieval.retrieve("邮件", owner_id=OWNER)
    history = await retrieval.retrieve("邮件", owner_id=OWNER, include_inactive=True)
    assert {ev.status for ev in history} == {"superseded", "revoked"}
    assert old.source_event_id in {ev.id for ev in history}
    assert not any("私有值" in ev.fact for ev in history)
