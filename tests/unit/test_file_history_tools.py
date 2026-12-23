"""file_history_tools 安全边界单元测试"""
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from infra.tool_manager.tools import file_history_tools as fh


@pytest.fixture
def fake_history(monkeypatch):
    hist = MagicMock()
    hist.record_initial.return_value = "v0"
    hist.record_version.return_value = "v1"
    hist.get_initial.return_value = {"content": "old"}
    hist.list_versions.return_value = []
    monkeypatch.setattr(fh, "_get_history", lambda: hist)
    return hist


def test_rejects_outside_workspace(fake_history, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    res_before = fh.record_file_change("before", str(outside))
    assert res_before["success"] is False
    assert "工作区外" in res_before["error"]

    res_rollback = fh.rollback_file(str(outside))
    assert res_rollback["success"] is False
    assert "工作区外" in res_rollback["error"]

    res_list = fh.list_file_versions(str(outside))
    assert res_list["success"] is False
    assert "工作区外" in res_list["error"]


def test_cwd_broad_root_and_frozen_excluded(monkeypatch, tmp_path):
    """打包态或 cwd 退化为 / 或 $HOME 时，不得把 cwd 纳入工作区白名单。"""
    home = Path.home().resolve()
    root = Path(home.anchor).resolve()

    monkeypatch.setattr(fh.Path, "cwd", staticmethod(lambda: root))
    assert root not in fh._allowed_workspace_roots()

    monkeypatch.setattr(fh.Path, "cwd", staticmethod(lambda: home))
    assert home not in fh._allowed_workspace_roots()

    monkeypatch.setattr(fh.Path, "cwd", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert tmp_path.resolve() not in fh._allowed_workspace_roots()


def test_rejects_sensitive_files_and_dirs_inside_workspace(fake_history, tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "_allowed_workspace_roots", lambda: (tmp_path.resolve(),))
    sensitive_rel_paths = (
        ".env",
        ".env.local",
        ".webui_secret_key",
        "server.pem",
        "private.key",
        "id_rsa",
        "settings.json",
        "data/memory.db",
        ".ssh/config",
        ".aws/credentials",
        ".git/config",
    )
    for rel in sensitive_rel_paths:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("secret", encoding="utf-8")
        res = fh.record_file_change("before", str(p))
        assert res["success"] is False, f"{rel} should be blocked"
        assert "敏感" in res["error"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO not supported on this platform")
def test_rejects_non_regular_fifo_file(fake_history, tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "_allowed_workspace_roots", lambda: (tmp_path.resolve(),))
    fifo_path = tmp_path / "pipe.fifo"
    os.mkfifo(fifo_path)

    res = fh.record_file_change("before", str(fifo_path))
    assert res["success"] is False
    assert "普通文件" in res["error"]


def test_rejects_oversized_before_snapshot(fake_history, tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "_allowed_workspace_roots", lambda: (tmp_path.resolve(),))
    monkeypatch.setattr(fh, "_MAX_SNAPSHOT_BYTES", 100)
    big = tmp_path / "big.txt"
    big.write_text("x" * 200, encoding="utf-8")

    res = fh.record_file_change("before", str(big))
    assert res["success"] is False
    assert "过大" in res["error"]


def test_allows_normal_workspace_file(fake_history, tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "_allowed_workspace_roots", lambda: (tmp_path.resolve(),))
    ok_file = tmp_path / "note.txt"
    ok_file.write_text("hello", encoding="utf-8")

    res_before = fh.record_file_change("before", str(ok_file))
    assert res_before["success"] is True
    assert res_before["content_length"] == 5

    res_rollback = fh.rollback_file(str(ok_file))
    assert res_rollback["success"] is True
    assert ok_file.read_text(encoding="utf-8") == "old"
