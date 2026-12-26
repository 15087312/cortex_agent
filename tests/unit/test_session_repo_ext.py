"""SessionRepository 补充测试 — 真实 SQLite，覆盖元数据/任务/清理/复制等分支"""
import threading
from datetime import datetime, timedelta

import pytest

import modules.database.connection as conn
import modules.database.session_repo as sr


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(conn.config, "sqlite_path", str(tmp_path / "sess.db"))
    monkeypatch.setattr(conn, "_db_manager", None)
    monkeypatch.setattr(conn, "_db_manager_lock", threading.RLock())
    dm = conn.get_db_manager()
    dm.initialize()
    monkeypatch.setattr(sr, "get_db_manager", lambda: dm)
    return sr.SessionRepository()


@pytest.fixture
def now(monkeypatch):
    """冻结 _utcnow，便于时间相关断言"""
    fake = datetime(2026, 8, 14, 10, 0, 0)

    def _fake_utcnow():
        return fake

    monkeypatch.setattr(sr, "_utcnow", _fake_utcnow)
    return fake


# ── 会话生命周期 ──────────────────────────────────────────────────────────

def test_create_session_idempotent_updates_existing(repo, now):
    repo.create_session("s1")
    repo.create_session("s1")  # 已有 → 更新 last_active + is_active
    sessions = repo.get_all_sessions()
    assert len(sessions) == 1
    assert sessions[0]["last_active"] == now.isoformat()


def test_touch_session(repo, now):
    repo.create_session("s1")
    repo.touch_session("s1")
    repo.touch_session("missing")  # 无会话 → no-op
    sess = repo.get_session_metadata("s1")  # 仅确认不抛
    assert sess == {}


def test_close_session(repo):
    repo.create_session("s1")
    repo.close_session("s1")
    assert repo.get_active_sessions() == []
    repo.close_session("missing")  # no-op


def test_set_session_title(repo):
    repo.create_session("s1")
    repo.set_session_title("s1", "x" * 300)  # 截断到 200
    row = repo.get_all_sessions()[0]
    assert len(row["title"]) == 200
    repo.set_session_title("missing", "t")  # no-op


def test_get_session_metadata_missing(repo):
    assert repo.get_session_metadata("nope") == {}


def test_get_session_metadata_invalid_json(repo):
    repo.create_session("s1")
    with repo._session() as s:
        from modules.database.chat_models import ChatSession
        row = s.query(ChatSession).filter_by(session_id="s1").first()
        row.metadata_json = "{invalid"
    assert repo.get_session_metadata("s1") == {}


def test_set_session_metadata_merge(repo):
    repo.create_session("s1")
    assert repo.set_session_metadata("s1", {"a": 1}) is True
    assert repo.set_session_metadata("s1", {"b": 2}) is True
    meta = repo.get_session_metadata("s1")
    assert meta == {"a": 1, "b": 2}
    assert repo.set_session_metadata("missing", {}) is False


def test_set_session_metadata_bad_existing(repo):
    repo.create_session("s1")
    with repo._session() as s:
        from modules.database.chat_models import ChatSession
        row = s.query(ChatSession).filter_by(session_id="s1").first()
        row.metadata_json = "oops"
    assert repo.set_session_metadata("s1", {"a": 1}) is True
    assert repo.get_session_metadata("s1") == {"a": 1}


def test_scheduled_tasks(repo):
    repo.create_session("s1")
    # 未配置时返回 {}（实现实际行为，docstring 中的 {"tasks": []} 仅在 meta 值非 dict 时出现）
    assert repo.get_scheduled_tasks("s1") == {}
    repo.set_scheduled_tasks("s1", {"tasks": [{"id": "t1"}]})
    assert repo.get_scheduled_tasks("s1")["tasks"][0]["id"] == "t1"
    assert repo.set_scheduled_tasks("s1", "not-a-dict") is True
    assert repo.get_scheduled_tasks("s1") == {"tasks": []}


def test_scheduled_tasks_non_dict_in_meta(repo):
    repo.create_session("s1")
    repo.set_session_metadata("s1", {"scheduled_tasks": "bad"})
    assert repo.get_scheduled_tasks("s1") == {"tasks": []}


# ── 列表查询 ──────────────────────────────────────────────────────────────

def test_get_all_sessions_order_and_fields(repo):
    repo.create_session("older")
    repo.create_session("newer")
    with repo._session() as s:
        from modules.database.chat_models import ChatSession
        for sid in ("older", "newer"):
            row = s.query(ChatSession).filter_by(session_id=sid).first()
            row.last_active = datetime(2026, 8, 1) if sid == "older" else datetime(2026, 8, 2)
            row.title = f"标题{sid}"
            row.metadata_json = '{"k": "v"}'
    sessions = repo.get_all_sessions(limit=1)
    assert sessions[0]["session_id"] == "newer"
    assert sessions[0]["metadata"]["k"] == "v"
    assert sessions[0]["created_at"].startswith("2026")


def test_get_all_sessions_null_dates(repo):
    repo.create_session("s1")
    with repo._session() as s:
        from modules.database.chat_models import ChatSession
        row = s.query(ChatSession).filter_by(session_id="s1").first()
        row.created_at = None
        row.last_active = None
        row.metadata_json = None
    sessions = repo.get_all_sessions()
    assert sessions[0]["created_at"] == ""
    assert sessions[0]["last_active"] == ""
    assert sessions[0]["metadata"] == {}


def test_get_active_sessions(repo):
    repo.create_session("a")
    repo.create_session("b")
    repo.close_session("b")
    active = repo.get_active_sessions()
    assert [x["session_id"] for x in active] == ["a"]


# ── 消息 ──────────────────────────────────────────────────────────────────

def test_save_message_skips_empty(repo):
    repo.create_session("s1")
    assert repo.save_message("s1", "user", "   ") == ""
    assert repo.save_message("s1", "user", None) == ""


def test_save_message_preserves_dialogue_and_limits_title(repo):
    repo.create_session("s1")
    long = "长" * 60000 + "。撤销邮件权限，偏好改为中文。"
    mid = repo.save_message("s1", "user", long)
    assert mid
    msgs = repo.get_messages("s1")
    assert msgs[0]["content"] == long
    assert repo.get_messages_after("s1")[0]["content"] == long
    assert len(repo.get_all_sessions()[0]["title"]) == 200


def test_save_message_metadata_persisted(repo):
    repo.create_session("s1")
    repo.save_message("s1", "thought", "步骤", tier="expert", metadata={"identity_name": "前端专家"})
    msgs = repo.get_messages("s1")
    assert msgs[0]["tier"] == "expert"
    assert msgs[0]["metadata"].get("identity_name") == "前端专家"
    # 未传 metadata → 空对象，不抛
    repo.save_message("s1", "user", "hi")
    msgs2 = repo.get_messages("s1")
    assert msgs2[1]["metadata"] == {}


def test_save_message_updates_counts(repo):
    repo.create_session("s1")
    repo.save_message("s1", "user", "a")
    repo.save_message("s1", "assistant", "b")
    assert repo.get_all_sessions()[0]["message_count"] == 2
    # 无会话时也能保存消息（不更新计数）
    assert repo.save_message("ghost", "user", "x")


def test_get_messages_pagination_by_before_id(repo):
    """上滑分页：before_id 取严格更早的一页，到头返回空（不重复/不无限请求）"""
    import time

    repo.create_session("s1")
    ids = []
    for i in range(5):
        ids.append(repo.save_message("s1", "user", f"m{i}"))
        time.sleep(0.002)

    page = repo.get_messages("s1", limit=2)
    assert [m["content"] for m in page] == ["m3", "m4"]
    assert page[0]["id"] == ids[3]

    older = repo.get_messages("s1", limit=2, before_id=page[0]["id"])
    assert [m["content"] for m in older] == ["m1", "m2"]

    oldest = repo.get_messages("s1", limit=2, before_id=older[0]["id"])
    assert [m["content"] for m in oldest] == ["m0"]

    # 到头 / 锚点不存在（被删）→ 空，不抛
    assert repo.get_messages("s1", limit=2, before_id=oldest[0]["id"]) == []
    assert repo.get_messages("s1", limit=2, before_id="msg_missing") == []

    # limit 上限收紧（防一次拉全库）
    assert len(repo.get_messages("s1", limit=10000)) == 5


def test_delete_message(repo):
    repo.create_session("s1")
    mid = repo.save_message("s1", "user", "a")
    repo.save_message("s1", "assistant", "b")
    assert repo.delete_message("s1", mid) is True
    assert repo.get_all_sessions()[0]["message_count"] == 1
    assert repo.delete_message("s1", "nope") is False


def test_delete_message_without_session_row(repo):
    repo.create_session("s1")
    mid = repo.save_message("s1", "user", "a")
    with repo._session() as s:
        from modules.database.chat_models import ChatSession
        row = s.query(ChatSession).filter_by(session_id="s1").first()
        s.delete(row)
    assert repo.delete_message("s1", mid) is True  # 无 session_row → 跳过计数更新


def test_delete_ai_message_removes_associated_thoughts(repo):
    """删除 AI 消息联动清理同轮思考（thought/process/mental），防止思考步骤累积"""
    repo.create_session("s1")
    u1 = repo.save_message("s1", "user", "问1")
    repo.save_message("s1", "thought", "思考1", tier="large")       # 同轮思考
    repo.save_message("s1", "thought", "调度语言", tier="supervisor") # 同轮思考
    repo.save_message("s1", "process", "过程流快照", tier="process")  # 同轮过程面板
    a1 = repo.save_message("s1", "assistant", "答1")
    u2 = repo.save_message("s1", "user", "问2")
    a2 = repo.save_message("s1", "assistant", "答2")

    assert repo.delete_message("s1", a1, include_thoughts=True) is True
    msgs = repo.get_messages("s1")
    contents = [m["content"] for m in msgs]
    # 同轮 thought/process/mental 全部删除
    assert "思考1" not in contents
    assert "调度语言" not in contents
    assert "过程流快照" not in contents
    # 其他轮次消息不受影响
    assert contents == ["问1", "问2", "答2"]
    sess = next(x for x in repo.get_all_sessions() if x["session_id"] == "s1")
    assert sess["message_count"] == 3

    # 删除 user 消息 → 不触发窗口清理
    repo.save_message("s1", "thought", "轮2思考", tier="large")
    assert repo.delete_message("s1", u2, include_thoughts=True) is True
    assert any(m["content"] == "轮2思考" for m in repo.get_messages("s1"))


def test_delete_message_include_thoughts_false_keeps_thoughts(repo, now):
    """默认行为不变：不传 include_thoughts 时只删消息本身"""
    repo.create_session("s1")
    mid = repo.save_message("s1", "assistant", "a")
    repo.save_message("s1", "thought", "保留的思考", tier="large")
    assert repo.delete_message("s1", mid) is True
    assert [m["content"] for m in repo.get_messages("s1")] == ["保留的思考"]


def test_clear_messages(repo, now):
    repo.create_session("s1")
    repo.save_message("s1", "user", "a")
    repo.save_message("s1", "assistant", "b")
    deleted = repo.clear_messages("s1")
    assert deleted == 2
    assert repo.get_messages("s1") == []
    assert repo.get_all_sessions()[0]["message_count"] == 0
    assert repo.get_all_sessions()[0]["last_active"] == now.isoformat()


def test_clear_messages_unknown_session(repo):
    assert repo.clear_messages("nope") == 0


def test_update_message(repo):
    repo.create_session("s1")
    assert repo.update_message("s1", "x", "") is False  # 空内容
    mid = repo.save_message("s1", "user", "旧")
    updated = "新内容" * 20000 + "。撤销旧授权。"
    assert repo.update_message("s1", mid, updated) is True
    msgs = repo.get_messages("s1")
    assert msgs[0]["content"] == updated
    assert repo.update_message("s1", "missing", "x") is False


def test_update_message_without_session_row(repo):
    repo.create_session("s1")
    mid = repo.save_message("s1", "user", "旧")
    with repo._session() as s:
        from modules.database.chat_models import ChatSession
        row = s.query(ChatSession).filter_by(session_id="s1").first()
        s.delete(row)
    assert repo.update_message("s1", mid, "新") is True  # 无 session_row → 跳过 touch


def test_get_recent_messages_order(repo):
    repo.create_session("s1")
    for i in range(5):
        repo.save_message("s1", "user", f"m{i}")
    recent = repo.get_recent_messages("s1", limit=3)
    assert [m["content"] for m in recent] == ["m2", "m3", "m4"]
    assert repo.get_recent_messages("nope") == []


# ── 摘要 / 删除 ───────────────────────────────────────────────────────────

def test_get_session_summary(repo):
    assert repo.get_session_summary("nope") is None
    repo.create_session("s1", execution_mode="view")
    repo.save_message("s1", "user", "hi")
    summary = repo.get_session_summary("s1")
    assert summary["session_id"] == "s1"
    assert summary["execution_mode"] == "view"
    assert summary["message_count"] == 1


def test_delete_session(repo):
    repo.create_session("s1")
    repo.save_message("s1", "user", "a")
    assert repo.delete_session("s1") is True
    assert repo.get_session_summary("s1") is None
    assert repo.delete_session("ghost") is False


def test_delete_empty_sessions(repo, now):
    repo.create_session("old_empty")
    repo.create_session("voice_legacy")
    repo.create_session("recent_empty")
    repo.create_session("has_messages")
    repo.save_message("has_messages", "user", "x")
    with repo._session() as s:
        from modules.database.chat_models import ChatSession
        row = s.query(ChatSession).filter_by(session_id="old_empty").first()
        row.last_active = now - timedelta(minutes=60)
        row2 = s.query(ChatSession).filter_by(session_id="voice_legacy").first()
        row2.last_active = now - timedelta(minutes=5)  # voice 新也清
    deleted = repo.delete_empty_sessions(exclude_ids=["recent_empty"])
    remaining = {x["session_id"] for x in repo.get_all_sessions()}
    assert deleted == 2  # old_empty + voice_legacy
    assert remaining == {"recent_empty", "has_messages"}


def test_delete_empty_sessions_noop(repo, now):
    # 默认 10 分钟闲置阈值：last_active 晚于 cutoff → 保留
    repo.create_session("only")
    with repo._session() as s:
        from modules.database.chat_models import ChatSession
        row = s.query(ChatSession).filter_by(session_id="only").first()
        row.last_active = now  # 与冻结 _utcnow 同源，> cutoff
    assert repo.delete_empty_sessions() == 0


# ── 复制消息 ──────────────────────────────────────────────────────────────

def test_copy_messages_to_session(repo):
    repo.create_session("src")
    repo.create_session("dst")
    repo.save_message("src", "user", "a", round_num=1, tier="large")
    repo.save_message("src", "assistant", "b")
    n = repo.copy_messages_to_session("src", "dst")
    assert n == 2
    dst_msgs = repo.get_messages("dst")
    assert [m["content"] for m in dst_msgs] == ["a", "b"]
    assert dst_msgs[0]["round_num"] == 1 and dst_msgs[0]["tier"] == "large"
    assert repo.get_all_sessions()[0]["message_count"] == 2


def test_copy_messages_no_source(repo):
    repo.create_session("dst")
    assert repo.copy_messages_to_session("src", "dst") == 0


def test_copy_messages_missing_target(repo):
    repo.create_session("src")
    repo.save_message("src", "user", "a")
    assert repo.copy_messages_to_session("src", "dst") == 1  # 无目标会话也能复制


# ── _parse_metadata / 单例 ────────────────────────────────────────────────

def test_parse_metadata(repo):
    assert sr.SessionRepository._parse_metadata('{"a": 1}') == {"a": 1}
    assert sr.SessionRepository._parse_metadata(None) == {}
    assert sr.SessionRepository._parse_metadata("not-json") == {}


def test_get_session_repo_singleton(monkeypatch):
    monkeypatch.setattr(sr, "_session_repo", None)
    r1 = sr.get_session_repo()
    r2 = sr.get_session_repo()
    assert r1 is r2
    monkeypatch.setattr(sr, "_session_repo", None)


# ── 上下文滚动摘要（跨轮复用） ──────────────────────────────────────────

def _set_created(repo, message_id, dt):
    from modules.database.chat_models import ChatMessage
    with repo._session() as s:
        row = s.query(ChatMessage).filter_by(id=message_id).first()
        row.created_at = dt


def test_get_messages_after_watermark(repo):
    from datetime import datetime
    repo.create_session("s1")
    id1 = repo.save_message("s1", "user", "u1")
    id2 = repo.save_message("s1", "assistant", "a1")
    id3 = repo.save_message("s1", "user", "u2")
    t1 = datetime(2026, 1, 1, 0, 0, 0)
    t2 = datetime(2026, 1, 1, 0, 0, 1)
    t3 = datetime(2026, 1, 1, 0, 0, 2)
    _set_created(repo, id1, t1)
    _set_created(repo, id2, t2)
    _set_created(repo, id3, t3)

    rows = repo.get_messages_after(
        "s1", after_created_at=t1.isoformat(), after_id=id1,
    )
    assert [r["content"] for r in rows] == ["a1", "u2"]

    # 水位线必须用该消息自己的 created_at；越过 a1 后只剩 u2
    rows3 = repo.get_messages_after(
        "s1", after_created_at=t2.isoformat(), after_id=id2,
    )
    assert [r["content"] for r in rows3] == ["u2"]

    # 同一时刻：按 id 二级键推进（id 是随机 UUID，需按实际排序取锚点）
    id4 = repo.save_message("s1", "user", "u3")
    id5 = repo.save_message("s1", "assistant", "a2")
    t4 = datetime(2026, 1, 1, 0, 0, 3)
    _set_created(repo, id4, t4)
    _set_created(repo, id5, t4)
    first, second = sorted([id4, id5])
    contents = {id4: "u3", id5: "a2"}
    rows4 = repo.get_messages_after(
        "s1", after_created_at=t4.isoformat(), after_id=first,
    )
    assert [r["content"] for r in rows4] == [contents[second]]


def test_context_summary_roundtrip_and_invalidate(repo):
    from datetime import datetime
    repo.create_session("s1")
    mid = repo.save_message("s1", "user", "原始问题")

    assert repo.get_context_summary("s1") is None
    assert repo.save_context_summary(
        "s1", "摘要内容", summarized_until_id=mid,
        summarized_until_created_at=datetime(2026, 1, 1),
        mode="ratio", context_window=1000, compress_ratio="0.8",
        model_id="large_primary",
    ) is True
    state = repo.get_context_summary("s1")
    assert state["summary"] == "摘要内容"
    assert state["summarized_until_id"] == mid
    assert state["mode"] == "ratio"

    # 编辑对话 → 摘要失效
    assert repo.update_message("s1", mid, "改过的问题") is True
    assert repo.get_context_summary("s1") is None


def test_context_summary_cleared_on_delete_and_clear(repo):
    repo.create_session("s1")
    mid = repo.save_message("s1", "user", "问题")
    repo.save_context_summary("s1", "摘要", summarized_until_id=mid, mode="ratio")
    assert repo.get_context_summary("s1") is not None
    repo.delete_message("s1", mid)
    assert repo.get_context_summary("s1") is None

    mid2 = repo.save_message("s1", "user", "问题2")
    repo.save_context_summary("s1", "摘要2", summarized_until_id=mid2, mode="ratio")
    repo.clear_messages("s1")
    assert repo.get_context_summary("s1") is None


def test_summary_commit_requires_complete_unchanged_prefix_and_matching_base(repo):
    repo.create_session("s")
    user_id = repo.save_message("s", "user", "旧偏好")
    repo.save_message("s", "thought", "内部")
    answer_id = repo.save_message("s", "assistant", "收到")
    until = repo.get_messages_after("s")[-1]["created_at"]
    covered = [(user_id, "user", "旧偏好"), (answer_id, "assistant", "收到")]
    params = dict(summarized_until_id=answer_id, summarized_until_created_at=until, expected_base=("", ""))
    assert not repo.save_context_summary("s", "跳过首条", covered=covered[1:], **params)
    assert repo.get_context_summary("s") is None
    repo.update_message("s", user_id, "撤销权限")
    assert not repo.save_context_summary("s", "并发编辑前的旧摘要", covered=covered, **params)
    covered[0] = (user_id, "user", "撤销权限")
    assert repo.save_context_summary("s", "撤销权限", covered=covered, **params)
    assert not repo.save_context_summary("s", "并发写入", covered=covered, **params)
    later = repo.save_message("s", "user", "改用中文")
    timestamp = repo.get_messages_after("s")[-1]["created_at"]
    more = dict(summarized_until_id=later, summarized_until_created_at=timestamp, covered=[(later, "user", "改用中文")])
    assert not repo.save_context_summary("s", "漏掉旧摘要", expected_base=(answer_id, ""), **more)
    assert repo.save_context_summary("s", "撤销权限，改用中文", expected_base=(answer_id, "撤销权限"), **more)
    assert repo.get_context_summary("s")["summarized_until_id"] == later
    assert not repo.save_context_summary("s", "旧窗口迟到", covered=covered, **params)


async def test_rolling_summary_real_db_preserves_60k_tail_and_resumes_after_anchor(repo, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from infra.model.base_model import ChatMessage, ChatResponse
    from modules.thinking.context import dialog_memory
    from modules.thinking.core.model_runner import ModelRunner

    repo.create_session("s1")
    text = "一段无关资料。" * 9000 + "撤销发布权限。偏好改为中文。"
    first = repo.save_message("s1", "user", text)
    recent = repo.save_message("s1", "user", "新的问题")
    monkeypatch.setattr(sr, "get_session_repo", lambda: repo)
    monkeypatch.setattr(dialog_memory, "context_config", lambda: {"mode": "ratio", "ratio": 0.5})
    monkeypatch.setattr(ModelRunner, "context_window_size", property(lambda self: 2048))
    runner = ModelRunner.__new__(ModelRunner)
    runner.tier, runner.model_id, runner.session_id = "large", "primary", "s1"
    runner._thinker = runner.blackboard = None
    runner._activity_clock = MagicMock()
    # 模型每轮都漏掉关键条款，确定性核验需在最终落库前补齐。
    client = SimpleNamespace(max_tokens=128, chat=AsyncMock(return_value=ChatResponse(
        ChatMessage("assistant", "资料已整理"), finish_reason="stop",
    )))
    runner.instance = SimpleNamespace(client=client)
    messages = [ChatMessage("system", "系统"), *runner._load_structured_history()]
    assert await runner._maybe_summarize_context(messages, "新的问题")
    assert client.chat.await_count > 1
    assert any("偏好改为中文" in call.kwargs["messages"][0].content for call in client.chat.await_args_list)
    saved = repo.get_context_summary("s1")
    assert saved["summarized_until_id"] == first
    assert "撤销发布权限" in saved["summary"] and "偏好改为中文" in saved["summary"]
    assert [msg.db_id for msg in runner._load_structured_history()] == [recent]
    assert runner._loaded_context_summary == saved["summary"]
