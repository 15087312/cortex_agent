"""plan_tools 单元测试：基础 CRUD 与 plan_id 路径遍历防护回归。"""
import json

import pytest

from infra.tool_manager.tools import plan_tools


def test_plan_crud_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr(plan_tools, "PLANS_DIR", tmp_path / "plans")

    created = plan_tools.plan("create", title="架构重构", content="# 方案")
    assert created["success"] is True
    pid = created["plan_id"]

    listed = plan_tools.plan("list")
    assert listed["success"] is True
    assert any(p["id"] == pid for p in listed["plans"])

    got = plan_tools.plan("get", plan_id=pid)
    assert got["success"] is True
    assert got["title"] == "架构重构"

    updated = plan_tools.plan("update", plan_id=pid, status="active", content="# v2")
    assert updated["success"] is True
    assert plan_tools.plan("get", plan_id=pid)["status"] == "active"

    deleted = plan_tools.plan("delete", plan_id=pid)
    assert deleted["success"] is True
    assert plan_tools.plan("get", plan_id=pid)["success"] is False


@pytest.mark.parametrize(
    "bad_id",
    [
        "../outside",
        "../../etc/passwd",
        "/tmp/outside",
        "sub/dir",
        "sub\\dir",
        "..",
        ".",
        "plan\x00evil",
        "a" * 65,
    ],
)
def test_plan_rejects_path_traversal(tmp_path, monkeypatch, bad_id):
    plans_dir = tmp_path / "plans"
    monkeypatch.setattr(plan_tools, "PLANS_DIR", plans_dir)

    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"secret": "keep"}), encoding="utf-8")

    for action in ("get", "update", "delete"):
        res = plan_tools.plan(action, plan_id=bad_id, title="pwn", content="pwn")
        assert res["success"] is False
        assert "非法 plan_id" in res["error"]

    # 外部文件绝不能被读取、篡改或删除
    assert outside.exists()
    assert json.loads(outside.read_text(encoding="utf-8")) == {"secret": "keep"}
