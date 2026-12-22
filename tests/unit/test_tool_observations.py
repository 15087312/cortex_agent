"""工具输出预算、原文归档与分页的回归测试。"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from config.settings import settings
from infra.mcp.combined_provider import CombinedToolExecutor, _limit_tool_result
from infra.mcp.types import ToolCallRequest
from infra.tool_manager.tool_registry import ToolRegistry
from infra.tool_manager.tools.dev_tools import read
from infra.tool_output import MAX_TOOL_RESULT_CHARS
from modules.thinking.context.cache_planner import ObservationMasker


@pytest.mark.parametrize("length", [4000, 4001, 4096, 4097])
async def test_read_counts_text_not_serialized_wrapper(tmp_path, length):
    path = tmp_path / "file.txt"
    original = ('"\\中\n' * 1025)[:length]
    path.write_text(original)
    page = await read(path=str(path), max_length=10000)
    assert page["returned_chars"] == len(page["content"]) == min(length, MAX_TOOL_RESULT_CHARS)
    assert page["truncated"] is (length > MAX_TOOL_RESULT_CHARS)
    assert page["end_line"] == len(page["content"].splitlines())
    msg, saved = ObservationMasker(artifact_root=tmp_path / "archive").mask_if_large(page, tool_name="read")
    assert saved is None
    assert json.loads(msg)["content"] == original[:4096]


async def test_single_line_custom_budget_and_empty_file(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "OBSERVATION_MASKING_THRESHOLD_CHARS", 600)
    path = tmp_path / "line.txt"
    path.write_text("")
    assert (await read(path=str(path)))["total_lines"] == 0
    assert (await read(path=str(path), start_line=1))["success"] is False
    original = "行" * 1199 + "\r\n尾"
    path.write_bytes(original.encode())
    page = await read(path=str(path))
    assert page["next_char_offset"] == ObservationMasker().threshold_chars == 600
    second = await read(path=str(path), char_offset=page["next_char_offset"])
    assert second["start_line"] == second["end_line"] == 1
    last = await read(path=str(path), char_offset=second["next_char_offset"])
    assert last["start_line"] == 1 and last["end_line"] == 2
    assert page["content"] + second["content"] + last["content"] == original


def test_provider_clipping_prevents_second_archive(tmp_path, monkeypatch):
    original = "行\n" * 3000
    limited = _limit_tool_result({"content": original, "start_line": 2, "end_line": 3001, "truncated": False})
    assert limited["truncated"] and limited["returned_chars"] == 4096
    assert limited["end_line"] == 2049
    masker = ObservationMasker(artifact_root=tmp_path)
    msg, saved = masker.mask_if_large(limited, tool_name="read")
    assert saved is None and json.loads(msg)["content"] == original[:4096]

    monkeypatch.setattr(ToolRegistry, "get_func", lambda name: lambda: original)
    response = CombinedToolExecutor(MagicMock()).execute(ToolCallRequest(tool_name="read", params={}))
    assert response.metadata["returned_chars"] == 4096
    msg, saved = masker.mask_if_large(response.result, truncated=response.metadata["truncated"])
    assert saved is None and msg == response.result and "4096/6000" in msg
    assert not list(tmp_path.iterdir())


def test_command_preserves_both_streams(tmp_path):
    streams = {"stdout": "output\n" * 600, "stderr": "error\n" * 700, "exit_code": 1}
    msg, saved = ObservationMasker(artifact_root=tmp_path).mask_if_large(streams, tool_name="exec_command")
    assert Path(saved).read_text() == streams["stdout"]
    assert {path.read_text() for path in tmp_path.rglob("*.txt")} == {streams["stdout"], streams["stderr"]}
    result = json.loads(msg)
    assert result["exit_code"] == 1 and result["truncated"]
    assert result["returned_chars"] == 3200
    limited = _limit_tool_result(streams)
    assert len(limited["stdout"]) + len(limited["stderr"]) == limited["returned_chars"] == 4096
