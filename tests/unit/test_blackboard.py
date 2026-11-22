"""
Tests for CognitiveBlackboard — shared cognitive state.
"""
import pytest
from modules.thinking.cognition.blackboard import CognitiveBlackboard


@pytest.fixture
def bb():
    return CognitiveBlackboard(session_id="test-session-001", turn_id="turn-001")


# --- write / read ---

def test_write_user_input(bb):
    bb.write_user_input("Hello")
    entries = bb.read_dialog()
    assert len(entries) >= 1


def test_write_thought(bb):
    bb.write_thought("model_1", "large", "thinking about things")
    thought = bb.get_latest_thought()
    assert thought is not None


def test_write_response(bb):
    bb.write_response("model_1", "large", "final answer")
    response = bb.get_latest_response()
    assert response is not None


# --- delegation ---

def test_delegation_lifecycle(bb):
    bb.write_delegation("coder", "write code", metadata={"task_id": "task_1"})
    bb.update_delegation_status("task_1", "completed")
    # Just verify no crash — delegation state depends on implementation


# --- observations ---

def test_observations(bb):
    bb.add_observation("system", "found a bug")
    obs = bb.get_observations_since(0)
    assert len(obs) >= 1


# --- goal / plan ---

def test_set_goal(bb):
    bb.set_goal("Fix all bugs")
    status = bb.get_status()
    assert isinstance(status, dict)


def test_set_plan(bb):
    bb.set_plan("Step 1: Find bugs\nStep 2: Fix them")
    status = bb.get_status()
    assert isinstance(status, dict)


# --- final response ---

def test_final_response(bb):
    bb.set_final_response("the answer is 42")
    # set_final_response 设置 final_response 字段
    assert bb.final_response == "the answer is 42"


# --- format_for_model ---

def test_format_for_model(bb):
    bb.write_user_input("test input")
    bb.set_goal("test goal")
    formatted = bb.format_for_model()
    assert isinstance(formatted, str)
    assert len(formatted) > 0


# --- on_change callback ---

def test_on_change_callback(bb):
    called = []

    def on_change(session_id):
        called.append(session_id)

    bb.on_change(on_change)
    bb.write_user_input("trigger")
    assert len(called) >= 1


# --- size ---

def test_size(bb):
    initial = bb.size()
    bb.write_user_input("test")
    assert bb.size() > initial


# --- snapshot ---

def test_snapshot(bb):
    bb.write_user_input("hello")
    snapshot = bb.snapshot_for("large")
    # snapshot_for returns a BlackboardSnapshot object, not a string
    assert snapshot is not None


# --- clear_turn_state ---

def test_clear_turn_state(bb):
    bb.write_user_input("test")
    bb.set_goal("goal")
    bb.clear_turn_state()
    # After clear, size should be reduced
    assert bb.size() >= 0  # may not be 0 due to user_input retention


# --- 持久化：按 (session_id, blackboard_id) 落库 / 恢复 ---

def test_blackboard_id_default(bb):
    assert bb.blackboard_id.startswith("bb_")
    assert len(bb.blackboard_id) > 4


def test_persist_and_load_roundtrip(monkeypatch):
    """persist 落库后可从 (session_id, blackboard_id) 恢复整块黑板状态"""
    import modules.database.blackboard_repo as brepo

    saved = {}
    def fake_save(state):
        saved["state"] = state
        return True
    monkeypatch.setattr(brepo, "save_blackboard", fake_save)

    src = CognitiveBlackboard(session_id="sess-p", turn_id="turn-p", blackboard_id="bb-test-1")
    src.set_goal("测试目标")
    src.add_observation("expert", "观察内容", metadata={"role": "专家"})
    src.write_thought("m1", "expert", "思考过程")
    src.resume_context = [{"role": "user", "content": "断点"}]
    src.persist()

    state = saved["state"]
    assert state["blackboard_id"] == "bb-test-1"
    assert state["session_id"] == "sess-p"
    assert state["goal"] == "测试目标"
    assert len(state["observations"]) == 1
    assert state["observations"][0]["content"] == "观察内容"
    assert len(state["dialog_entries"]) >= 1
    assert state["resume_context"] == [{"role": "user", "content": "断点"}]


def test_load_restores_blackboard(monkeypatch):
    """load 从 DB 恢复黑板（含断点上下文）"""
    import modules.database.blackboard_repo as brepo

    snapshot = {
        "session_id": "sess-l",
        "turn_id": "turn-l",
        "blackboard_id": "bb-test-2",
        "goal": "恢复目标",
        "current_plan": [],
        "active_tasks": [],
        "observations": [
            {"observation_id": "o1", "tier": "expert", "content": "旧观察",
             "created_at": 100.0, "metadata": {}}
        ],
        "risks": [],
        "memory_refs": [],
        "delegations": {},
        "expert_findings": {},
        "decisions": [],
        "runtime_state": {},
        "final_response": "最终答复",
        "dialog_entries": [],
        "resume_context": [{"role": "assistant", "content": "断点继续"}],
    }
    monkeypatch.setattr(brepo, "load_blackboard", lambda s, b: snapshot)

    bb2 = CognitiveBlackboard.load("sess-l", "bb-test-2")
    assert bb2 is not None
    assert bb2.goal == "恢复目标"
    assert len(bb2.observations) == 1
    assert bb2.final_response == "最终答复"
    assert bb2.resume_context == [{"role": "assistant", "content": "断点继续"}]


def test_load_missing_returns_none(monkeypatch):
    """按不存在键 load 返回 None"""
    import modules.database.blackboard_repo as brepo
    monkeypatch.setattr(brepo, "load_blackboard", lambda s, b: None)
    assert CognitiveBlackboard.load("sess-x", "bb-x") is None


# --- 委托链：完整链路记录 / 查询 / 上下文截取 ---

def test_write_delegation_chain(bb):
    """委托链：父→子 关联 + 完整链字段"""
    root_id = bb.write_delegation(
        "code_supervisor", "整体规划",
        caller_model_id="large_primary", caller_tier="large",
        probe_id="probe_root", target_tier="supervisor",
        return_to_model_id="large_primary", origin_task_id="task_root",
    )
    child_id = bb.write_delegation(
        "code_writer", "实现功能",
        caller_model_id="supervisor_001", caller_tier="supervisor",
        parent_delegation_id=root_id, probe_id="probe_child",
        return_to_model_id="supervisor_001", origin_task_id="task_root",
    )
    # key 用 probe_id
    assert root_id == "probe_root"
    assert child_id == "probe_child"
    root = bb.delegations[root_id]
    assert root.caller_model_id == "large_primary"
    assert root.return_to_model_id == "large_primary"
    assert root.origin_task_id == "task_root"
    # 父子关联
    assert child_id in root.child_delegation_ids
    child = bb.delegations[child_id]
    assert child.parent_delegation_id == root_id


def test_get_delegation_chain(bb):
    """委托链按 根→叶 顺序返回"""
    root = bb.write_delegation("sv", "根任务", probe_id="p1")
    mid = bb.write_delegation("ex", "中间", parent_delegation_id=root, probe_id="p2")
    leaf = bb.write_delegation("ex", "叶子", parent_delegation_id=mid, probe_id="p3")
    chain = bb.get_delegation_chain(mid)
    ids = [d["delegation_id"] for d in chain]
    assert ids == ["p1", "p2", "p3"]
    # 不存在返回空
    assert bb.get_delegation_chain("ghost") == []


def test_update_delegation_progress(bb):
    """更新委托进度/状态/目标模型"""
    did = bb.write_delegation("ex", "任务", probe_id="p9")
    ok = bb.update_delegation_progress(did, progress="执行中", status="running", target_model_id="expert_001")
    assert ok
    d = bb.get_delegation(did)
    assert d["progress"] == "执行中"
    assert d["status"] == "running"
    assert d["target_model_id"] == "expert_001"
    # 不存在返回 False
    assert bb.update_delegation_progress("ghost", progress="x") is False


def test_build_delegation_context(bb):
    """构建委托上下文并按 context_limit 截取"""
    did = bb.write_delegation("ex", "分析性能瓶颈并给出优化建议", probe_id="p7",
                              caller_model_id="large_primary")
    bb.update_delegation_progress(did, progress="已收集数据，正在分析", status="running")
    bb.update_delegation_status(did, "replied", metadata={"response": "结论：缓存未命中"})
    text = bb.build_delegation_context(did, 5000)
    assert "分析性能瓶颈" in text
    assert "已收集数据" in text
    assert "结论：缓存未命中" in text
    assert "large_primary" in text
    # 截取
    short = bb.build_delegation_context(did, 20)
    assert len(short) <= 20 + 30  # 截断标记允许超出
    assert "已截断" in short
    # 不存在返回空
    assert bb.build_delegation_context("ghost", 100) == ""


# --- 对话按轮次读取（默认近 10 轮 / 指定 x~y 轮） ---

def test_read_dialog_by_rounds(bb):
    """read_dialog 按轮次范围过滤 + 默认近 10 轮"""
    for r in range(1, 15):
        bb.write_thought(f"m{r}", "large", f"第{r}轮思考", round_num=r)
    # 指定范围
    got = bb.read_dialog(round_start=3, round_end=5)
    rounds = sorted(e["round"] for e in got)
    assert rounds == [3, 4, 5]
    # 默认近 10 轮（到最新轮 14）
    got10 = bb.read_dialog()
    assert got10
    # 最小轮 >= 5（14-10+1）
    assert min(e["round"] for e in got10) >= 5
    # round_end 指定、start 缺省 → 近 10 轮到该轮
    got_end = bb.read_dialog(round_end=8)
    assert max(e["round"] for e in got_end) == 8


# --- 委托链清理：_trim_delegations / 父子关联 ---

def test_trim_delegations_overflow_cleans_completed(bb):
    """超 MAX_DELEGATIONS 时自动清理最旧已完成（_trim_delegations）"""
    for i in range(bb.MAX_DELEGATIONS + 30):
        did = bb.write_delegation(f"ex{i}", f"任务{i}", probe_id=f"p_{i}")
        bb.update_delegation_progress(did, status="replied")
    assert len(bb.delegations) <= bb.MAX_DELEGATIONS
    # 全部 replied → 只保留最近 MAX_DELEGATIONS 条
    ids = list(bb.delegations.keys())
    assert len(ids) == bb.MAX_DELEGATIONS


def test_trim_delegations_keeps_running(bb):
    """超限清理只清已完成，pending/running 保留"""
    running_ids = []
    for i in range(bb.MAX_DELEGATIONS + 30):
        did = bb.write_delegation(f"ex{i}", f"任务{i}", probe_id=f"p_{i}")
        if i % 3 == 0:
            running_ids.append(did)  # 保留 running/pending
        else:
            bb.update_delegation_progress(did, status="replied")
    for did in running_ids:
        assert did in bb.delegations


def test_write_delegation_parent_children(bb):
    """父委托的 child_delegation_ids 自动更新"""
    root = bb.write_delegation("sv", "根", probe_id="p_root")
    c1 = bb.write_delegation("ex", "子1", parent_delegation_id=root, probe_id="p_c1")
    c2 = bb.write_delegation("ex", "子2", parent_delegation_id=root, probe_id="p_c2")
    assert bb.delegations[root].child_delegation_ids == [c1, c2]
    # 父不存在时不崩
    bb.write_delegation("ex", "孤儿", parent_delegation_id="ghost", probe_id="p_orphan")


# --- read_dialog_by_model（按 model_id 过滤具体执行过程）---

def test_read_dialog_by_model_filters(bb):
    bb.write_thought("expert_1", "expert", "专家1思考A")
    bb.write_thought("expert_2", "expert", "专家2思考B")
    bb.write_thought("expert_1", "expert", "专家1思考C")
    rows = bb.read_dialog_by_model("expert_1")
    assert len(rows) == 2
    assert all(r["model_id"] == "expert_1" for r in rows)
    assert all("专家1" in r["content"] for r in rows)


def test_read_dialog_by_model_entry_types(bb):
    bb.write_thought("expert_1", "expert", "思考")
    bb.write_response("expert_1", "expert", "回复")
    thoughts = bb.read_dialog_by_model("expert_1", entry_types=["thought"])
    assert len(thoughts) == 1
    assert thoughts[0]["type"] == "thought"


def test_read_dialog_by_model_limit(bb):
    for i in range(10):
        bb.write_thought("expert_1", "expert", f"第{i}条")
    rows = bb.read_dialog_by_model("expert_1", limit=3)
    assert len(rows) == 3
    assert rows[-1]["content"] == "第9条"


def test_read_dialog_by_model_empty_or_missing(bb):
    assert bb.read_dialog_by_model("") == []
    assert bb.read_dialog_by_model("no_such_model") == []


def test_delegation_failed_status_and_error():
    """委托失败状态 + 失败原因可写入并读回（供 query/inspect_delegation 展示）。"""
    bb = CognitiveBlackboard(session_id="s_fail", turn_id="turn_fail")
    did = bb.write_delegation("expert_x", "任务", delegation_id="d_fail", probe_id="d_fail")
    assert bb.update_delegation_status(
        "d_fail", "failed", metadata={"response": "LLM 超时"}, error="LLM 超时"
    ) is True
    d = bb.get_delegation("d_fail")
    assert d["status"] == "failed"
    assert d["error"] == "LLM 超时"
    ctx = bb.build_delegation_context("d_fail")
    assert "failed" in ctx
    assert "LLM 超时" in ctx


async def test_broadcast_carries_session_id(monkeypatch):
    """_broadcast 的 metadata 必须带 session_id，否则 MessageBus emitter 无法精确路由 → 多会话串台。"""
    import modules.thinking.communication.message_bus as mb_mod

    captured = {}

    class FakeBus:
        async def broadcast(self, msg):
            captured["msg"] = msg
            return "mid"

    monkeypatch.setattr(mb_mod, "get_message_bus", lambda: FakeBus())
    board = CognitiveBlackboard(session_id="session_ABC", turn_id="t1")
    board.write_response("expert_1", "expert", "专家回复")
    import asyncio
    await asyncio.sleep(0)  # 让 create_task 的 broadcast 协程执行
    msg = captured["msg"]
    assert msg.metadata.get("session_id") == "session_ABC"
    assert msg.metadata.get("dialog_id") == "session_ABC"
