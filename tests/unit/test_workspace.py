"""工作区目录围栏、路径锚定、配置校验与文件夹选择 API 单元测试。"""

from pathlib import Path
from unittest.mock import patch

import pytest

from config.settings import Settings, settings
from infra.workspace import (
    apply_workspace_defaults,
    check_workspace_boundary,
    get_workspace_dir,
)


class TestWorkspaceBoundary:
    def test_unlimited_allows_any_path(self, tmp_path):
        ok, reason = check_workspace_boundary(
            "read_file", {"path": str(tmp_path / "outside.txt")}, workspace_dir=""
        )
        assert ok is True
        assert reason == ""

    def test_inside_workspace_allowed(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        sub = ws / "src" / "main.py"
        assert check_workspace_boundary("read_file", {"path": str(sub)}, workspace_dir=str(ws)) == (True, "")
        assert check_workspace_boundary("read_file", {"path": "src/main.py"}, workspace_dir=str(ws)) == (True, "")
        assert check_workspace_boundary("list_dir", {"directory": str(ws)}, workspace_dir=str(ws)) == (True, "")

    def test_outside_workspace_blocked(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        outside = tmp_path / "secret.txt"

        ok_abs, reason_abs = check_workspace_boundary(
            "read_file", {"path": str(outside)}, workspace_dir=str(ws)
        )
        assert ok_abs is False
        assert "工作区拦截" in reason_abs

        ok_rel, reason_rel = check_workspace_boundary(
            "write_file", {"file_path": "../secret.txt"}, workspace_dir=str(ws)
        )
        assert ok_rel is False
        assert "工作区拦截" in reason_rel

    def test_paths_list_and_urls_and_non_fs_tools(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        outside = tmp_path / "other" / "a.txt"

        ok_list, _ = check_workspace_boundary(
            "batch_read", {"paths": ["ok.txt", str(outside)]}, workspace_dir=str(ws)
        )
        assert ok_list is False

        assert check_workspace_boundary(
            "fetch_url", {"path": "https://example.com/a/b"}, workspace_dir=str(ws)
        ) == (True, "")

        assert check_workspace_boundary(
            "web_search", {"path": str(outside)}, workspace_dir=str(ws)
        ) == (True, "")


class TestApplyWorkspaceDefaults:
    def test_unlimited_keeps_params_unchanged(self):
        params = {"path": "rel.txt"}
        out = apply_workspace_defaults("read_file", params, workspace_dir="")
        assert out == {"path": "rel.txt"}

    def test_anchors_relative_paths_and_fills_workdir(self, tmp_path):
        ws = tmp_path / "proj"
        ws.mkdir()

        def fake_cmd(command: str, workdir: str = ""):
            return command, workdir

        out = apply_workspace_defaults(
            "run_shell",
            {"command": "ls", "path": "a/b.txt", "paths": ["x.py", str(ws / "y.py")]},
            func=fake_cmd,
            workspace_dir=str(ws),
        )
        assert out["workdir"] == str(ws.resolve())
        assert out["path"] == str((ws / "a/b.txt").resolve())
        assert out["paths"] == [str((ws / "x.py").resolve()), str(ws / "y.py")]

    def test_preserves_explicit_workdir(self, tmp_path):
        ws = tmp_path / "proj"
        sub = ws / "sub"
        sub.mkdir(parents=True)

        def fake_cmd(command: str, cwd: str = ""):
            return command, cwd

        out = apply_workspace_defaults(
            "run_shell",
            {"command": "pwd", "cwd": "sub"},
            func=fake_cmd,
            workspace_dir=str(ws),
        )
        assert out["cwd"] == str(sub.resolve())


class TestSettingsWorkspaceValidation:
    def test_modifiable_and_validator(self, tmp_path):
        assert "WORKSPACE_DIR" in settings._MODIFIABLE_FIELDS
        assert Settings.validate_workspace_dir("") == ""
        assert Settings.validate_workspace_dir("   ") == ""

        ws = tmp_path / "valid_ws"
        ws.mkdir()
        assert Settings.validate_workspace_dir(str(ws)) == str(ws.resolve())

        with pytest.raises(ValueError, match="不存在"):
            Settings.validate_workspace_dir(str(tmp_path / "missing_dir"))

        f = tmp_path / "not_a_dir.txt"
        f.write_text("hi", encoding="utf-8")
        with pytest.raises(ValueError, match="文件夹"):
            Settings.validate_workspace_dir(str(f))

    def test_get_workspace_dir_reads_settings(self, tmp_path, monkeypatch):
        ws = tmp_path / "active"
        ws.mkdir()
        monkeypatch.setattr(settings, "WORKSPACE_DIR", str(ws))
        assert get_workspace_dir() == str(ws.resolve())
        monkeypatch.setattr(settings, "WORKSPACE_DIR", "")
        assert get_workspace_dir() == ""


class TestToolSecurityGateWorkspaceIntegration:
    @pytest.mark.asyncio
    async def test_workspace_enforced_even_in_nocheck_and_cache_isolated(self, tmp_path, monkeypatch):
        from modules.security_system.tool_security_gate import ToolSecurityGate

        ws = tmp_path / "ws"
        ws.mkdir()
        outside = tmp_path / "outside.txt"
        inside = ws / "inside.txt"

        gate = ToolSecurityGate()
        monkeypatch.setattr(settings, "EXECUTION_MODE", "nocheck")
        monkeypatch.setattr(settings, "WORKSPACE_DIR", str(ws))

        # 越界：即便 nocheck 也拦截
        allowed_out, reason_out = await gate.check("read_file", {"path": str(outside)}, "large", "commander")
        assert allowed_out is False
        assert "工作区拦截" in reason_out

        # 工作区内：放行
        allowed_in, _ = await gate.check("read_file", {"path": str(inside)}, "large", "commander")
        assert allowed_in is True

        # 切为不限制后：同一个路径立刻放行（不命中旧缓存）
        monkeypatch.setattr(settings, "WORKSPACE_DIR", "")
        allowed_unlimited, _ = await gate.check("read_file", {"path": str(outside)}, "large", "commander")
        assert allowed_unlimited is True


class TestCombinedToolExecutorWorkspace:
    def test_executor_blocks_outside_and_anchors_inside(self, tmp_path, monkeypatch):
        from unittest.mock import MagicMock
        from infra.mcp.combined_provider import CombinedToolExecutor
        from infra.mcp.types import ToolCallRequest
        from infra.tool_manager.tool_registry import ToolRegistry

        ws = tmp_path / "work"
        ws.mkdir()
        outside = tmp_path / "escape.txt"
        captured = {}

        def mock_tool(path: str, workdir: str = ""):
            captured["path"] = path
            captured["workdir"] = workdir
            return "ok"

        fake_mgr = MagicMock()
        fake_mgr.get_tool.return_value = None
        executor = CombinedToolExecutor(fake_mgr)

        monkeypatch.setattr(ToolRegistry, "get_func", lambda name: mock_tool if name == "demo_fs_tool" else None)
        monkeypatch.setattr(settings, "WORKSPACE_DIR", str(ws))

        # 越界被兜底拦截
        blocked = executor.execute(ToolCallRequest(tool_name="demo_fs_tool", params={"path": str(outside)}))
        assert blocked.success is False
        assert "工作区拦截" in (blocked.error or "")

        # 工作区内自动锚定相对路径并注入 workdir
        allowed = executor.execute(ToolCallRequest(tool_name="demo_fs_tool", params={"path": "notes.md"}))
        assert allowed.success is True
        assert captured["path"] == str((ws / "notes.md").resolve())
        assert captured["workdir"] == str(ws.resolve())


class TestManagementPickFolderAndConfigApi:
    @pytest.mark.asyncio
    async def test_pick_folder_endpoint(self, tmp_path):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from modules.management.api import router

        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)

        ws = tmp_path / "picked"
        ws.mkdir()

        with patch("modules.management.api._pick_folder_native", return_value=(str(ws), False)):
            r = client.post("/management/pick-folder", json={"initial_dir": "", "prompt": "选目录"})
            assert r.status_code == 200
            body = r.json()
            assert body["success"] is True
            assert body["data"] == {"path": str(ws), "cancelled": False}

        with patch("modules.management.api._pick_folder_native", return_value=("", True)):
            r = client.post("/management/pick-folder", json={})
            assert r.status_code == 200
            assert r.json()["data"] == {"path": "", "cancelled": True}

    def test_put_config_runs_field_validators(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        from api.main import app

        ws = tmp_path / "api_ws"
        ws.mkdir()
        monkeypatch.setattr(Settings, "save_user_config", lambda *a, **kw: None)
        orig_ws = settings.WORKSPACE_DIR
        orig_mode = settings.EXECUTION_MODE
        try:
            import api.main as api_main
            monkeypatch.setattr(api_main, "_SIMPLE_API_KEY", "")
            client = TestClient(app)
            # 无效目录 → 422
            r_bad = client.put("/config/WORKSPACE_DIR", json={"value": str(tmp_path / "nonexistent")})
            assert r_bad.status_code == 422

            # 有效目录 → 200 且规范化路径
            r_ok = client.put("/config/WORKSPACE_DIR", json={"value": str(ws)})
            assert r_ok.status_code == 200
            assert r_ok.json()["data"]["new_value"] == str(ws.resolve())

            # 清空（不限制） → 200
            r_clear = client.put("/config/WORKSPACE_DIR", json={"value": ""})
            assert r_clear.status_code == 200
            assert r_clear.json()["data"]["new_value"] == ""

            # 无效 EXECUTION_MODE → 422
            r_bad_mode = client.put("/config/EXECUTION_MODE", json={"value": "invalid_mode"})
            assert r_bad_mode.status_code == 422

            # 有效 EXECUTION_MODE → 200
            r_mode = client.put("/config/EXECUTION_MODE", json={"value": "plan"})
            assert r_mode.status_code == 200
            assert r_mode.json()["data"]["new_value"] == "plan"
        finally:
            object.__setattr__(settings, "WORKSPACE_DIR", orig_ws)
            object.__setattr__(settings, "EXECUTION_MODE", orig_mode)
