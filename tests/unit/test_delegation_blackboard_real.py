"""真实集成测试：委托回传链路、黑板团队协作切片、SQLite 跨轮黑板持久化与回查。

要求：
- 不使用 Mock / MagicMock / AsyncMock 伪造返回值；
- 使用真实的临时 SQLite 数据库（SQLAlchemy + BlackboardSnapshotRecord）验证读写与排除当前黑板；
- 同时覆盖正向路径与负向/失败路径，确保无永远返回 True 或假成功。
"""
from __future__ import annotations

import asyncio
import types
from pathlib import Path

import pytest

from modules.database import connection as db_conn
from modules.database.blackboard_repo import (
    load_blackboard,
    load_latest_blackboard,
    save_blackboard,
)
from modules.thinking.cognition.blackboard import CognitiveBlackboard
from modules.thinking.cognition.context_slicer import ContextSlicer
from modules.thinking.core.control_tools import ThinkingTaskContext
from modules.thinking.core.runner_context_prompt import RunnerContextPromptMixin
from modules.thinking.core.runner_control_handlers import RunnerControlHandlersMixin
from modules.thinking.core.runner_wakeup import RunnerWakeupMixin
from modules.thinking.core.workflow_thinker import WorkflowThinker


@pytest.fixture()
def isolated_sqlite_db(tmp_path: Path):
    """为每个测试创建独立的真实 SQLite 数据库文件，不污染项目 data/memory.db。"""
    db_file = tmp_path / "test_blackboard_real.db"
    mgr = db_conn.get_db_manager()
    old_path = db_conn.config.sqlite_path
    mgr.close()
    db_conn.config.sqlite_path = str(db_file)
    mgr.initialize()
    try:
        yield db_file
    finally:
        mgr.close()
        db_conn.config.sqlite_path = old_path


class _RealRunnerHarness(
    RunnerWakeupMixin,
    RunnerContextPromptMixin,
    RunnerControlHandlersMixin,
):
    """直接组合真实 Mixin，不引入任何 Mock。"""

    def __init__(
        self,
        *,
        session_id: str,
        blackboard: CognitiveBlackboard,
        pending: dict | None = None,
        task_description: str = "分析项目架构",
    ):
        self.session_id = session_id
        self.blackboard = blackboard
        self.model_id = "large_primary"
        self.tier = "large"
        self.identity = types.SimpleNamespace(name="总指挥", tier="large", role="orchestrator")
        self._task_description = task_description
        self._original_task_description = task_description
        self._thinker = types.SimpleNamespace(_pending_delegations=pending or {})
        self._return_to_session_id = session_id
        self._task_id = "task_real_001"


# ---------------------------------------------------------------------------
# 1. 真实 SQLite 黑板持久化 + 排除当前黑板读取上一轮快照（含负向校验）
# ---------------------------------------------------------------------------

def test_real_sqlite_blackboard_persist_and_previous_turn_lookup(isolated_sqlite_db: Path):
    assert isolated_sqlite_db.exists()

    # 负向：缺少 session_id / blackboard_id 必须返回 False，不能假成功
    assert save_blackboard({}) is False
    assert save_blackboard({"session_id": "s_only"}) is False
    assert load_latest_blackboard("nonexistent_session_xyz") is None

    # 第 1 轮黑板真实落库
    bb1 = CognitiveBlackboard(session_id="sess_real_1", turn_id="turn_1", blackboard_id="bb_turn_1")
    bb1.set_goal("排查 SQLite 慢查询")
    bb1.write_user_input("帮我查一下数据库慢查询")
    bb1.write_delegation("expert_db", "检查索引", delegation_id="dlg_db_1")
    bb1.update_delegation_progress("dlg_db_1", target_model_id="expert_db_001", status="completed")
    bb1.update_delegation_status("dlg_db_1", "completed", metadata={"response": "orders 表缺少 user_id 索引"})
    bb1.write_expert_finding("supervisor", "数据库主管", "建议为 orders(user_id) 建索引")
    bb1.add_observation("expert", "EXPLAIN QUERY PLAN 显示 SCAN orders")
    bb1.write_response("expert_db_001", "expert", "orders 表缺少 user_id 索引")
    bb1.persist()

    loaded_1 = load_blackboard("sess_real_1", "bb_turn_1")
    assert loaded_1 is not None
    assert loaded_1["goal"] == "排查 SQLite 慢查询"
    assert "dlg_db_1" in loaded_1["delegations"]

    # 第 2 轮新黑板落库（空团队记录，仅用户输入）
    bb2 = CognitiveBlackboard(session_id="sess_real_1", turn_id="turn_2", blackboard_id="bb_turn_2")
    bb2.set_goal("刚才查的那个表名是什么")
    bb2.write_user_input("刚才查的那个表名是什么")
    bb2.persist()

    # 不排除时返回最新（bb_turn_2），排除当前黑板时返回上一轮（bb_turn_1）
    latest = load_latest_blackboard("sess_real_1")
    assert latest is not None and latest["blackboard_id"] == "bb_turn_2"

    prev = load_latest_blackboard("sess_real_1", exclude_blackboard_id="bb_turn_2")
    assert prev is not None and prev["blackboard_id"] == "bb_turn_1"
    assert prev["delegations"]["dlg_db_1"]["metadata"]["response"] == "orders 表缺少 user_id 索引"


# ---------------------------------------------------------------------------
# 2. 真实 SQLite 跨轮回查：read_context 与 inspect_delegation（含负向校验）
# ---------------------------------------------------------------------------

def test_real_cross_turn_read_context_and_inspect_delegation(isolated_sqlite_db: Path):
    # 第 1 轮持久化
    bb1 = CognitiveBlackboard(session_id="sess_cross_1", turn_id="t1", blackboard_id="bb_c1")
    bb1.set_goal("检查登录接口报错")
    bb1.write_delegation("expert_auth", "查登录日志", delegation_id="dlg_auth_99")
    bb1.update_delegation_progress("dlg_auth_99", target_model_id="exp_auth_1", status="completed")
    bb1.update_delegation_status("dlg_auth_99", "completed", metadata={"response": "JWT 过期时间配置为 0"})
    bb1.add_observation("expert", "auth.py:42 token ttl=0")
    bb1.write_response("exp_auth_1", "expert", "JWT 过期时间配置为 0")
    bb1.persist()

    # 第 2 轮全新黑板，只有当前用户输入
    bb2 = CognitiveBlackboard(session_id="sess_cross_1", turn_id="t2", blackboard_id="bb_c2")
    bb2.write_user_input("刚才专家说的是哪一行代码？")
    runner = _RealRunnerHarness(session_id="sess_cross_1", blackboard=bb2)

    rc_result = asyncio.run(runner._handle_read_context({}))
    assert "【上一轮黑板记录】" in rc_result
    assert "JWT 过期时间配置为 0" in rc_result
    assert "auth.py:42 token ttl=0" in rc_result

    insp_result = asyncio.run(runner._handle_inspect_delegation({"delegation_id": "dlg_auth_99"}))
    assert "【上一轮委托 dlg_auth_99】" in insp_result
    assert "JWT 过期时间配置为 0" in insp_result

    # 负向：不存在的 delegation_id 必须明确返回未找到，不能假成功
    missing_insp = asyncio.run(runner._handle_inspect_delegation({"delegation_id": "dlg_does_not_exist"}))
    assert "【未找到委托】" in missing_insp

    # 负向：无任何历史黑板的新会话不能编造上一轮记录
    bb_empty = CognitiveBlackboard(session_id="sess_brand_new", turn_id="t0", blackboard_id="bb_new")
    runner_new = _RealRunnerHarness(session_id="sess_brand_new", blackboard=bb_empty)
    empty_rc = asyncio.run(runner_new._handle_read_context({}))
    assert "【无对话记录】" in empty_rc
    assert "【上一轮黑板记录】" not in empty_rc


# ---------------------------------------------------------------------------
# 3. 真实黑板切片 + 多轮原生 tool-chat 剥离【对话记录】后仍保留团队协作记录
# ---------------------------------------------------------------------------

def test_real_context_slicer_preserves_team_log_after_strip_dialog():
    import re

    slicer = ContextSlicer()
    empty_bb = CognitiveBlackboard(session_id="s_empty", turn_id="t_empty")
    assert slicer.slice_for_large(empty_bb) == ""

    bb = CognitiveBlackboard(session_id="s_team", turn_id="t_team")
    bb.set_goal("审计权限模块")
    bb.write_user_input("帮我审计权限模块")
    bb.write_thought("sup_sec", "supervisor", "先派安全专家检查路由鉴权", round_num=1)
    bb.write_response("sup_sec", "supervisor", "安全主管汇总：发现 1 处越权风险")
    bb.add_observation("expert", "专家发现 /api/admin 缺少角色校验")
    bb.write_response("exp_sec", "expert", "专家发现 /api/admin 缺少角色校验")

    large_slice = slicer.slice_for_large(bb)
    assert "【对话记录】" in large_slice
    assert "【团队协作记录】" in large_slice
    assert "【专家分析结果】" in large_slice

    # 使用与 ModelRunner._strip_dialog_section 完全一致的剥离逻辑
    stripped = re.sub(r"\n*【对话记录】\n.*?(?=\n\n【|\Z)", "", large_slice, flags=re.S).strip()
    assert "【对话记录】" not in stripped
    assert "【团队协作记录】" in stripped
    assert "安全主管汇总：发现 1 处越权风险" in stripped
    assert "先派安全专家检查路由鉴权" in stripped
    assert stripped.count("专家发现 /api/admin 缺少角色校验") == 1

    # 主管切片也能看到专家分析结果
    sup_slice = slicer.slice_for_supervisor(bb)
    assert "【专家分析结果】" in sup_slice
    assert "专家发现 /api/admin 缺少角色校验" in sup_slice


# ---------------------------------------------------------------------------
# 4. 真实 WorkflowThinker 委托响应、失败标记、续跑归档与任务契约
# ---------------------------------------------------------------------------

def test_real_workflow_thinker_delegation_success_and_failure_states():
    wt = WorkflowThinker(session_id="s_wt", model_id="large_1", tier="large")

    wt.record_delegation("sup_a", "分析前端打包体积", {"probe_id": "d_ok", "success": True})
    wt._process_delegation_response("主包 2.4MB，echarts 占 60%", delegation_id="d_ok", failed=False)
    assert wt._pending_delegations["d_ok"]["status"] == "completed"
    assert wt._pending_delegations["d_ok"]["result_received"] is True

    # 负向：failed=True 必须把 result_received 置 False，绝不能假成功
    wt.record_delegation("sup_b", "连接内网服务", {"probe_id": "d_fail", "success": True})
    wt._process_delegation_response("连接超时", delegation_id="d_fail", failed=True)
    assert wt._pending_delegations["d_fail"]["status"] == "failed"
    assert wt._pending_delegations["d_fail"]["result_received"] is False

    # 模拟续跑：reset_for_continuation 后 continuous_think 清空 _pending_delegations
    wt.reset_for_continuation()
    wt._pending_delegations.clear()

    status_section = wt._build_delegation_status_section()
    assert "主包 2.4MB，echarts 占 60%" in status_section
    assert "状态=completed" in status_section
    assert "状态=failed" in status_section
    assert "连接超时" in status_section

    assert wt._has_successful_external_result(status_section) is True
    assert wt._has_successful_external_result("纯闲聊内容，没有任何工具结果") is False

    contract = wt._build_task_contract_section(
        ThinkingTaskContext(task_id="t_c", loop_goal="总结", origin_model_id="large_1")
    )
    assert "read_context" in contract and "inspect_delegation" in contract


# ---------------------------------------------------------------------------
# 5. 真实唤醒提示词判定（正向 + 负向）与黑板提示词去重
# ---------------------------------------------------------------------------

def test_real_awakening_prompt_and_prompt_dedup():
    bb = CognitiveBlackboard(session_id="s_wake", turn_id="t_wake")

    # 正向：status=completed 即便无 result_received 也能识别为已有结果
    r_ok = _RealRunnerHarness(
        session_id="s_wake",
        blackboard=bb,
        pending={"d1": {"status": "completed", "role": "sup_a"}},
    )
    p_ok = r_ok._build_awakening_prompt("任务结果 from sup_a:\n已完成分析")
    assert "任务已有结果" in p_ok

    # 负向：pending 状态 + 进行中汇报绝不能误判为“任务已有结果”
    r_pending = _RealRunnerHarness(
        session_id="s_wake",
        blackboard=bb,
        pending={"d1": {"status": "pending", "result_received": False}},
    )
    p_pending = r_pending._build_awakening_prompt("还在执行中")
    assert "任务已有结果" not in p_pending
    assert "任务状态" in p_pending

    # 负向：超时汇报绝不能误判为“任务已有结果”
    r_timeout = _RealRunnerHarness(session_id="s_wake", blackboard=bb, pending={})
    p_timeout = r_timeout._build_awakening_prompt("【等待超时】下级未响应")
    assert "任务已有结果" not in p_timeout

    # 去重：_task_description 拼入唤醒反馈后，_build_prompt 只展示原始任务
    r_ok._original_task_description = "原始用户问题XYZ"
    r_ok._task_description = f"【原始任务】\n原始用户问题XYZ\n\n{p_ok}"
    built = r_ok._build_prompt("", "", "")
    assert "原始用户问题XYZ" in built
    assert "任务结果 from sup_a" not in built
