"""委托工作区解析：显式 > runner > 全局 WORKSPACE_DIR > 空。"""
from __future__ import annotations

from pathlib import Path

from config.settings import settings
from modules.thinking.core.delegation_port import resolve_workdir


def test_explicit_wins(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "WORKSPACE_DIR", str(tmp_path / "global"))
    assert resolve_workdir(str(tmp_path / "project"), str(tmp_path / "runner")) == str(tmp_path / "project")


def test_runner_wins_over_global(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "WORKSPACE_DIR", str(tmp_path / "global"))
    assert resolve_workdir("", str(tmp_path / "runner")) == str(tmp_path / "runner")


def test_global_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "WORKSPACE_DIR", str(tmp_path / "global"))
    assert resolve_workdir("", "") == str(Path(tmp_path / "global").resolve())


def test_empty_when_nothing_set(monkeypatch):
    monkeypatch.setattr(settings, "WORKSPACE_DIR", "")
    assert resolve_workdir("", "") == ""


def test_strips_whitespace():
    assert resolve_workdir("  /tmp/project  ", "") == "/tmp/project"
