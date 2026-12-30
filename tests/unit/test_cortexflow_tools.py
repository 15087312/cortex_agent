"""CortexFlow 内置插件证伪式测试 — 真实进程内引擎 + 真实 SQLite + 真实 ToolRegistry。

核心契约：
1. 插件未启动时，ToolRegistry 中不得出现任何 cortexflow_* 工具（零 import 期残留）。
2. 插件启动后，15 个 cortexflow_* 工具全部以 source="plugin" 挂载，并走真实进程内引擎（无外部 HTTP）。
3. 卸载后全部 15 个工具立即消失、SQLite 连接关闭，且不影响其他已注册工具。
4. 工作流 CRUD / 校验 / 版本 / 回滚 / 运行 / 挂起恢复 / 路径穿越拦截 / database 节点隔离全部走真实组件。
5. /plugins/builtin API 强制鉴权、支持幂等启停，未知插件返回 404。
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from infra.tool_manager.tool_registry import ToolRegistry
from modules.plugins import (
    get_cortexflow_plugin_status,
    is_cortexflow_plugin_running,
    start_cortexflow_plugin,
    stop_cortexflow_plugin,
)
from modules.plugins.cortexflow.tools import CORTEXFLOW_TOOL_NAMES
from modules.shared.plugin_api import Ctx


@pytest.fixture(autouse=True)
async def _cleanup_plugin():
    await stop_cortexflow_plugin()
    yield
    await stop_cortexflow_plugin()


def _tool(name: str):
    fn = ToolRegistry.get_func(name)
    assert fn is not None, f"工具 {name} 未挂载"
    return fn


def _simple_code_flow_yaml(flow_id: str = "calc_flow", multiplier: int = 2) -> str:
    return textwrap.dedent(
        f"""
        id: {flow_id}
        name: 计算流程
        entry: calc
        variables:
          x: {{type: number, required: true}}
        nodes:
          calc:
            type: code
            inputs:
              x: "${{x}}"
            code: |
              output = int(x) * {multiplier}
            output: doubled
            on_success: done
          done:
            type: end
            end_mode: variable
            return_value: doubled
        """
    ).strip()


def _ask_flow_yaml(flow_id: str = "ask_flow") -> str:
    return textwrap.dedent(
        f"""
        id: {flow_id}
        name: 提问流程
        entry: ask_user
        nodes:
          ask_user:
            type: ask
            question: "请确认是否继续？"
            output: reply
            on_event: done
          done:
            type: end
            end_mode: variable
            return_value: reply
        """
    ).strip()


# ── 1. 插件生命周期与注册契约 ─────────────────────────────────


@pytest.mark.asyncio
async def test_tools_absent_before_start_and_revoked_after_stop(tmp_path):
    """证伪：不得在未启动插件时提前向模型暴露工具，卸载后也不得残留。"""
    root = Ctx("test-root")
    sentinel_undo = ToolRegistry.provide("sentinel_keep_me", lambda: "ok", plugin_name="other")
    try:
        for name in CORTEXFLOW_TOOL_NAMES:
            assert ToolRegistry.get_tool(name) is None
        assert is_cortexflow_plugin_running() is False

        status = await start_cortexflow_plugin(
            db_path=tmp_path / "cf.db",
            sync_host_model=False,
            root=root,
        )
        assert status["running"] is True
        assert status["tool_count"] == 15
        assert set(status["tools"]) == CORTEXFLOW_TOOL_NAMES
        assert status["scope"] == "test-root/cortexflow"
        assert "test-root/cortexflow" in ToolRegistry.get_plugins()

        for name in CORTEXFLOW_TOOL_NAMES:
            info = ToolRegistry.get_tool(name)
            assert info is not None
            assert info.source == "plugin"
            assert info.plugin_name == "test-root/cortexflow"

        # 幂等再次启动不会重复报错或丢失工具
        status_again = await start_cortexflow_plugin(
            db_path=tmp_path / "other.db",
            sync_host_model=False,
            root=root,
        )
        assert status_again["running"] is True
        assert status_again["db_path"] == str(tmp_path / "cf.db")

        stopped = await stop_cortexflow_plugin()
        assert stopped["running"] is False
        assert stopped["tool_count"] == 0
        for name in CORTEXFLOW_TOOL_NAMES:
            assert ToolRegistry.get_tool(name) is None
        assert ToolRegistry.get_tool("sentinel_keep_me") is not None

        # 幂等再次停止
        stopped_again = await stop_cortexflow_plugin()
        assert stopped_again["running"] is False
    finally:
        sentinel_undo()


@pytest.mark.asyncio
async def test_risk_and_mutation_classification(tmp_path):
    await start_cortexflow_plugin(db_path=tmp_path / "cf.db", sync_host_model=False)
    mut = ToolRegistry.get_mutation_tools()
    expected_mut = {
        "cortexflow_run",
        "cortexflow_resume",
        "cortexflow_cancel",
        "cortexflow_create_workflow",
        "cortexflow_update_workflow",
        "cortexflow_delete_workflow",
        "cortexflow_rollback_workflow",
    }
    expected_ro = CORTEXFLOW_TOOL_NAMES - expected_mut
    assert expected_mut.issubset(mut)
    assert expected_ro.isdisjoint(mut)
    assert ToolRegistry.get_tool("cortexflow_create_workflow").risk_level == "HIGH"
    assert ToolRegistry.get_tool("cortexflow_delete_workflow").risk_level == "HIGH"
    assert ToolRegistry.get_tool("cortexflow_run").risk_level == "MEDIUM"
    assert ToolRegistry.get_tool("cortexflow_list_workflows").risk_level == "LOW"


# ── 2. 真实工作流 CRUD / 版本 / 回滚 / 校验 / 模板 ────────────────


@pytest.mark.asyncio
async def test_full_inprocess_workflow_lifecycle(tmp_path):
    db_file = tmp_path / "cf.db"
    await start_cortexflow_plugin(db_path=db_file, sync_host_model=False)

    # 内置示例可读且防目录穿越
    ex_list = _tool("cortexflow_list_examples")()
    assert ex_list["success"] is True and ex_list["count"] > 0
    first_file = ex_list["examples"][0]["filename"]
    ex_doc = _tool("cortexflow_get_example")(first_file)
    assert ex_doc["success"] is True and "nodes" in ex_doc["content"]
    traversal = _tool("cortexflow_get_example")("../../config/settings.py")
    assert traversal["success"] is False

    # 校验：合法与非法
    assert _tool("cortexflow_validate_workflow")(_simple_code_flow_yaml())["valid"] is True
    bad = _tool("cortexflow_validate_workflow")("id: bad\nname: bad\nentry: missing\nnodes: {}\n")
    assert bad["success"] is True and bad["valid"] is False and bad["errors"]

    # 创建前拦截：id 不一致 / 校验失败 不得落盘
    mismatch = _tool("cortexflow_create_workflow")("other_id", "x", _simple_code_flow_yaml("calc_flow"))
    assert mismatch["success"] is False
    invalid_create = _tool("cortexflow_create_workflow")("bad_id", "bad", "id: bad_id\nentry: nope\nnodes: {}\n")
    assert invalid_create["success"] is False
    assert _tool("cortexflow_list_workflows")()["count"] == 0

    # 正常创建 + 拒绝重复创建
    created = _tool("cortexflow_create_workflow")("calc_flow", "计算流程", _simple_code_flow_yaml())
    assert created["success"] is True and created["action"] == "created"
    dup = _tool("cortexflow_create_workflow")("calc_flow", "重复", _simple_code_flow_yaml())
    assert dup["success"] is False

    # 查询列表与详情
    listed = _tool("cortexflow_list_workflows")()
    assert listed["count"] == 1 and listed["workflows"][0]["id"] == "calc_flow"
    detail = _tool("cortexflow_get_workflow")("calc_flow")
    assert detail["success"] is True and detail["workflow"]["entry"] == "calc"

    # 运行 + 参数校验反例 + 状态 + 轨迹
    bad_vars = _tool("cortexflow_run")("calc_flow", variables="{not-json")
    assert bad_vars["success"] is False
    missing_wf = _tool("cortexflow_run")("nope")
    assert missing_wf["success"] is False

    run_res = _tool("cortexflow_run")("calc_flow", variables=json.dumps({"x": 7}))
    assert run_res["success"] is True
    assert run_res["status"] == "completed"
    assert run_res["result"] == 14

    st = _tool("cortexflow_status")("calc_flow")
    assert st["success"] is True and st["status"] == "completed"
    trace = _tool("cortexflow_trace")("calc_flow")
    assert trace["success"] is True and trace["node_count"] >= 2

    # 更新产生 v2，运行验证，回滚产生 v3
    upd = _tool("cortexflow_update_workflow")(
        "calc_flow",
        definition=_simple_code_flow_yaml("calc_flow", multiplier=3),
        message="改为 3 倍",
    )
    assert upd["success"] is True and upd["version"] == 2
    assert _tool("cortexflow_run")("calc_flow", variables='{"x": 7}')["result"] == 21

    versions = _tool("cortexflow_list_versions")("calc_flow")
    assert versions["success"] is True and versions["count"] == 2

    rb = _tool("cortexflow_rollback_workflow")("calc_flow", 1)
    assert rb["success"] is True and rb["new_version"] == 3
    assert _tool("cortexflow_run")("calc_flow", variables='{"x": 7}')["result"] == 14

    # 删除后查不到
    deleted = _tool("cortexflow_delete_workflow")("calc_flow")
    assert deleted["success"] is True
    assert _tool("cortexflow_get_workflow")("calc_flow")["success"] is False
    assert _tool("cortexflow_delete_workflow")("calc_flow")["success"] is False
    assert db_file.exists()


@pytest.mark.asyncio
async def test_suspend_and_resume_with_ask_node(tmp_path):
    await start_cortexflow_plugin(db_path=tmp_path / "cf.db", sync_host_model=False)
    res_create = _tool("cortexflow_create_workflow")("ask_flow", "提问流程", _ask_flow_yaml())
    assert res_create["success"] is True

    first = _tool("cortexflow_run")("ask_flow")
    assert first["success"] is True
    assert first["status"] == "suspended"
    assert first["question"] == "请确认是否继续？"
    assert first["node_id"] == "ask_user"

    resumed = _tool("cortexflow_resume")(
        "ask_flow",
        event_type="user_input",
        payload=json.dumps({"answer": "继续"}),
    )
    assert resumed["success"] is True
    assert resumed["status"] == "completed"
    assert resumed["result"] == "继续"


@pytest.mark.asyncio
async def test_database_node_uses_runtime_db_path_not_host_default(tmp_path):
    """证伪：隔离 db_path 下运行 database 节点不得写入宿主默认 data/cortexflow.db。"""
    db_file = tmp_path / "isolated.db"
    default_db = Path(__file__).resolve().parents[2] / "data" / "cortexflow.db"
    existed_before = default_db.exists()
    mtime_before = default_db.stat().st_mtime if existed_before else None

    await start_cortexflow_plugin(db_path=db_file, sync_host_model=False)
    flow_yaml = textwrap.dedent(
        """
        id: db_iso_flow
        name: DB 隔离测试
        entry: create_tbl
        nodes:
          create_tbl:
            type: database
            db_action: execute
            sql: "CREATE TABLE IF NOT EXISTS probe (v TEXT)"
            on_success: ins
          ins:
            type: database
            db_action: execute
            sql: "INSERT INTO probe (v) VALUES (?)"
            db_params: ["hello"]
            on_success: qry
          qry:
            type: database
            db_action: query
            sql: "SELECT v FROM probe"
            output: rows
            on_success: done
          done:
            type: end
            end_mode: variable
            return_value: rows
        """
    ).strip()

    assert _tool("cortexflow_create_workflow")("db_iso_flow", "DB 隔离测试", flow_yaml)["success"] is True
    out = _tool("cortexflow_run")("db_iso_flow")
    assert out["success"] is True and out["status"] == "completed"
    assert out["result"] == [{"v": "hello"}]
    if not existed_before:
        assert not default_db.exists()
    else:
        assert default_db.stat().st_mtime == mtime_before


# ── 3. 内置插件 HTTP API 契约与鉴权 ──────────────────────────────


def test_builtin_plugin_api_auth_and_lifecycle(tmp_path, monkeypatch):
    import modules.plugins.api as plugins_api
    from config.settings import settings

    monkeypatch.setattr(settings, "SIMPLE_API_KEY", "test-secret-key")
    monkeypatch.setattr(settings, "CORTEXFLOW_DB_PATH", str(tmp_path / "api_cf.db"))

    app = FastAPI()
    app.include_router(plugins_api.router)
    client = TestClient(app)

    # 未携带 Key 必须 401
    assert client.get("/plugins/builtin").status_code == 401
    assert client.post("/plugins/builtin/cortexflow/start").status_code == 401

    headers = {"X-API-Key": "test-secret-key"}
    assert client.post("/plugins/builtin/unknown/start", headers=headers).status_code == 404
    assert client.post("/plugins/builtin/unknown/stop", headers=headers).status_code == 404

    listed = client.get("/plugins/builtin", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["data"]["plugins"][0]["running"] is False

    started = client.post("/plugins/builtin/cortexflow/start", headers=headers)
    assert started.status_code == 200
    assert started.json()["data"]["running"] is True
    assert started.json()["data"]["tool_count"] == 15
    assert ToolRegistry.get_tool("cortexflow_run") is not None

    stopped = client.post("/plugins/builtin/cortexflow/stop", headers=headers)
    assert stopped.status_code == 200
    assert stopped.json()["data"]["running"] is False
    assert ToolRegistry.get_tool("cortexflow_run") is None
    assert get_cortexflow_plugin_status()["running"] is False
