"""真实 SQLite 端到端测试：连续角色实例（模板多开 / 树状归属隔离 / 专属对话框记忆 / 休眠唤醒 / 断点续跑）。"""
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import modules.database.agent_instance_repo as inst_repo
import modules.database.blackboard_repo as brepo
import modules.database.connection as conn
import modules.thinking.core.delegation_port as dp_mod
from infra.model.base_model import ToolCall
from modules.thinking.cognition.blackboard import CognitiveBlackboard
from modules.thinking.core.control_tools import ThinkingControlDecision
from modules.thinking.core.model_runner import ModelRunner
from modules.thinking.core.workflow_thinker import WorkflowThinker


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    monkeypatch.setattr(conn.config, "sqlite_path", str(tmp_path / "agent_instances_e2e.db"))
    monkeypatch.setattr(conn, "_db_manager", None)
    monkeypatch.setattr(conn, "_db_manager_lock", threading.RLock())
    dm = conn.get_db_manager()
    dm.initialize()
    monkeypatch.setattr(inst_repo, "get_db_manager", lambda: dm)
    monkeypatch.setattr(brepo, "get_db_manager", lambda: dm)
    return dm


def _make_runner(
    *,
    model_id: str,
    tier: str,
    role: str,
    name: str,
    bb: CognitiveBlackboard,
    session_id: str = "sess_inst_e2e",
    instance_id: str = "",
    delegation_id: str = "",
    return_to_model_id: str = "",
) -> ModelRunner:
    ident = SimpleNamespace(
        model_id=model_id,
        tier=tier,
        role=role,
        name=name,
        personality=f"你是{name}",
        expertise=[],
        weaknesses=[],
        default_skill="",
        context_length=128000,
        metadata={},
    )
    inst = SimpleNamespace(identity=ident, client=None)
    runner = ModelRunner(model_instance=inst, blackboard=bb, session_id=session_id)
    runner._instance_id = instance_id
    runner._delegation_id = delegation_id
    runner._return_to_model_id = return_to_model_id
    runner._task_id = "task_root_inst"
    runner._task_description = "测试任务"
    runner._thinker = WorkflowThinker(
        session_id=session_id,
        model_id=model_id,
        tier=tier,
        blackboard=bb,
        runner_ref=runner,
    )
    return runner


async def test_spawn_multiple_instances_with_cn_names_and_persistent_numbering(sqlite_db, monkeypatch):
    """一次从模板启动 3 个专家（一号/二号/三号），落库 SQLite；再次创建自动顺延为四号不撞车。"""
    bb = CognitiveBlackboard(session_id="sess_spawn", turn_id="t1")
    sup = _make_runner(
        model_id="supervisor_code_001",
        tier="supervisor",
        role="code_supervisor",
        name="代码主管",
        bb=bb,
        session_id="sess_spawn",
    )
    res_text = await sup._handle_spawn_agent({"template_key": "tester", "count": 3})
    assert "已创建 3 个连续实例" in res_text
    assert "一号" in res_text and "二号" in res_text and "三号" in res_text

    # list_agents 返回这 3 个实例
    listing = await sup._handle_list_agents({})
    assert "一号" in listing and "二号" in listing and "三号" in listing

    # 模拟继续创建 1 个：必须从 SQLite max+1 得到四号，而不是复用编号
    res_4 = await sup._handle_spawn_agent({"template_key": "tester", "count": 1})
    assert "四号" in res_4

    all_inst = inst_repo.list_instances("sess_spawn", created_by="supervisor_code_001")
    assert len(all_inst) == 4
    nums = [i["instance_num"] for i in all_inst]
    assert nums == [1, 2, 3, 4]
    assert len({i["instance_id"] for i in all_inst}) == 4
    assert len({i["owner_id"] for i in all_inst}) == 4


async def test_tree_ownership_isolation_blocks_cross_supervisor_and_expert_spawn(sqlite_db):
    """树状归属硬校验：主管 B 不能操作/查看主管 A 创建的专家；专家不能创建下级实例。"""
    bb = CognitiveBlackboard(session_id="sess_iso", turn_id="t1")
    sup_a = _make_runner(
        model_id="supervisor_code_001", tier="supervisor", role="code_supervisor", name="代码主管A", bb=bb, session_id="sess_iso"
    )
    sup_b = _make_runner(
        model_id="supervisor_query_001", tier="supervisor", role="query_supervisor", name="查询主管B", bb=bb, session_id="sess_iso"
    )
    exp = _make_runner(
        model_id="tester_001", tier="expert", role="tester", name="测试专家", bb=bb, session_id="sess_iso"
    )

    await sup_a._handle_spawn_agent({"template_key": "tester", "count": 1})
    inst_a = inst_repo.list_instances("sess_iso", created_by="supervisor_code_001")[0]
    iid = inst_a["instance_id"]

    # 主管 B 列表中看不到主管 A 的实例
    assert "名下暂无实例" in await sup_b._handle_list_agents({})
    # 主管 B 越权对话/查看/续跑全部拒绝
    assert "拒绝访问" in await sup_b._handle_talk_to_agent({"instance_id": iid, "message": "越权指令"})
    assert "拒绝访问" in await sup_b._handle_inspect_agent({"instance_id": iid})
    assert "拒绝访问" in await sup_b._handle_resume_agent({"instance_id": iid})
    # 专家无权创建实例
    assert "创建实例被拒绝" in await exp._handle_spawn_agent({"template_key": "tester", "count": 1})


async def test_continuous_instance_dialog_memory_isolated_and_persisted(sqlite_db, monkeypatch):
    """一号收到任务 → 结束写回专属对话框并回 idle → 再唤醒带入专属对话记忆，二号不受污染。"""
    bb = CognitiveBlackboard(session_id="sess_mem", turn_id="t1", blackboard_id="bb_mem")
    sup = _make_runner(
        model_id="supervisor_code_001", tier="supervisor", role="code_supervisor", name="代码主管", bb=bb, session_id="sess_mem"
    )
    await sup._handle_spawn_agent({"template_key": "tester", "count": 2})
    insts = inst_repo.list_instances("sess_mem", created_by="supervisor_code_001")
    inst1, inst2 = insts[0], insts[1]

    captured = []

    async def fake_delegate(self, request):
        captured.append(request)
        return dp_mod.DelegationResult(
            success=True,
            probe_id=f"probe_exp_{len(captured)}",
            metadata={"probe_id": f"probe_exp_{len(captured)}", "task_id": request.task_id, "target_tier": "expert"},
        )

    monkeypatch.setattr(dp_mod.ProbeDelegationAdapter, "delegate", fake_delegate)

    # 主管通过 talk_to_agent 给一号派第一轮任务
    reply1 = await sup._handle_talk_to_agent({
        "instance_id": inst1["instance_id"],
        "message": "请排查 login.py 第 42 行空指针",
        "mode": "task",
    })
    assert "已唤醒" in reply1
    assert captured[-1].metadata.get("instance_id") == inst1["instance_id"]
    assert sup._status == "waiting_delegation"

    # 模拟一号完成并调用 _write_final_result 回写状态为 idle + 回复进专属对话框
    exp1 = _make_runner(
        model_id=inst1["instance_id"],
        tier="expert",
        role="tester",
        name=inst1["display_name"],
        bb=bb,
        session_id="sess_mem",
        instance_id=inst1["instance_id"],
        delegation_id="probe_exp_1",
        return_to_model_id="supervisor_code_001",
    )
    exp1._thinker.get_process_snapshot = lambda: SimpleNamespace(
        final_result="已定位：login.py 第 42 行 user 可能为 None",
        control_decision=ThinkingControlDecision(should_continue=False, result_summary="已定位：login.py 第 42 行 user 可能为 None"),
    )
    await exp1._write_final_result()

    # 校验 SQLite 状态与专属对话框
    reloaded1 = inst_repo.get_instance(inst1["instance_id"], session_id="sess_mem")
    assert reloaded1["status"] == "idle"
    assert "user 可能为 None" in reloaded1["last_summary"]
    assert len(inst_repo.get_messages(inst1["instance_id"], session_id="sess_mem")) == 2
    assert len(inst_repo.get_messages(inst2["instance_id"], session_id="sess_mem")) == 0

    # inspect_agent 可见完整专属对话
    insp = await sup._handle_inspect_agent({"instance_id": inst1["instance_id"]})
    assert "login.py 第 42 行" in insp
    assert "user 可能为 None" in insp

    # 第二次唤醒一号：_build_runner_prompt 必须自动注入专属对话记忆
    exp1_wake = _make_runner(
        model_id=inst1["instance_id"],
        tier="expert",
        role="tester",
        name=inst1["display_name"],
        bb=bb,
        session_id="sess_mem",
        instance_id=inst1["instance_id"],
        delegation_id="probe_exp_2",
    )
    exp1_wake._instance_dialog_history = inst_repo.get_messages(inst1["instance_id"], session_id="sess_mem")
    exp1_wake._check_messages = AsyncMock(return_value=[])
    exp1_wake._build_prompt = lambda dialog_context="", guidance="", expert_context="": expert_context
    prompt_ctx = await exp1_wake._build_runner_prompt(0)
    assert "【你的专属对话记忆（与上级往来记录）】" in prompt_ctx
    assert "login.py 第 42 行" in prompt_ctx
    assert "user 可能为 None" in prompt_ctx

    # 二号的专属对话框仍为空，完全隔离
    exp2 = _make_runner(
        model_id=inst2["instance_id"],
        tier="expert",
        role="tester",
        name=inst2["display_name"],
        bb=bb,
        session_id="sess_mem",
        instance_id=inst2["instance_id"],
    )
    exp2._instance_dialog_history = inst_repo.get_messages(inst2["instance_id"], session_id="sess_mem")
    exp2._check_messages = AsyncMock(return_value=[])
    exp2._build_prompt = lambda dialog_context="", guidance="", expert_context="": expert_context
    prompt_ctx2 = await exp2._build_runner_prompt(0)
    assert "login.py" not in prompt_ctx2


async def test_note_mode_and_resume_agent_with_checkpoint(sqlite_db, monkeypatch):
    """mode=note 只写专属对话框不挂起；失败标记 has_resume_checkpoint 后可 resume_agent 续跑。"""
    bb = CognitiveBlackboard(session_id="sess_note_res", turn_id="t1")
    sup = _make_runner(
        model_id="supervisor_code_001", tier="supervisor", role="code_supervisor", name="代码主管", bb=bb, session_id="sess_note_res"
    )
    await sup._handle_spawn_agent({"template_key": "tester", "count": 1})
    inst = inst_repo.list_instances("sess_note_res", created_by="supervisor_code_001")[0]
    iid = inst["instance_id"]

    # 1) note 模式留言不改变主管 status
    note_ret = await sup._handle_talk_to_agent({
        "instance_id": iid,
        "message": "心得提示：这个模块注意并发锁顺序",
        "mode": "note",
    })
    assert "已留言" in note_ret
    assert sup._status == "idle"
    assert any("并发锁顺序" in m["content"] for m in inst_repo.get_messages(iid, session_id="sess_note_res"))

    # 2) 模拟该实例上次运行失败并保留了断点
    bb.set_resume_checkpoint("probe_prev_fail", {"version": 2, "messages": [{"role": "tool", "tool_call_id": "t1", "content": "OK"}]})
    inst_repo.update_instance(iid, status="failed", last_delegation_id="probe_prev_fail", last_task="跑集成测试", has_resume_checkpoint=True)

    captured = {}

    async def fake_delegate(self, request):
        captured["req"] = request
        return dp_mod.DelegationResult(
            success=True,
            probe_id="probe_resumed_1",
            metadata={"probe_id": "probe_resumed_1", "task_id": request.task_id, "target_tier": "expert"},
        )

    monkeypatch.setattr(dp_mod.ProbeDelegationAdapter, "delegate", fake_delegate)

    # 通过工具分发执行 resume_agent，验证挂起早返回
    early = await sup._execute_react_turn_tools(
        messages=[],
        content="",
        turn=0,
        mcp=MagicMock(),
        query_calls=[],
        control_calls=[ToolCall(id="tc_ra", name="resume_agent", arguments=f'{{"instance_id": "{iid}", "instruction": "接着跑完剩余用例"}}')],
        delegate_calls=[],
        role_calls=[],
        normal_calls=[],
        expert_errors=[],
    )
    assert early is not None and "等待结果返回" in early
    assert captured["req"].metadata.get("instance_id") == iid
    assert captured["req"].metadata.get("resume_from_delegation_id") == "probe_prev_fail"
    assert sup._status == "waiting_delegation"
