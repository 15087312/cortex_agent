"""UX upgrade falsification & regression tests (CLI launcher, TUI, frontend proxy)."""

import asyncio
import io
import json
import sys
import time
import urllib.error
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest


def test_wait_for_server_exits_fast_when_backend_crashes():
    """Falsifies the 120s dead-wait bug when uvicorn exits immediately."""
    from cortex import main as cortex_main

    dead_proc = MagicMock()
    dead_proc.poll.return_value = 1
    dead_proc.returncode = 1

    start = time.monotonic()
    ok = cortex_main._wait_for_server("http://127.0.0.1:59999", timeout=120, proc=dead_proc)
    elapsed = time.monotonic() - start

    assert ok is False
    assert elapsed < 1.0, f"Expected immediate exit on crashed backend, waited {elapsed:.2f}s"


def test_unknown_slash_command_does_not_exit_tui():
    """Falsifies the bug where typos like /staus or paths like /Users/foo quit the TUI."""
    import ast
    from cli_tui.commands import find_command

    repl_path = Path(__file__).resolve().parents[2] / "cli_tui" / "screens" / "repl.py"
    tree = ast.parse(repl_path.read_text(encoding="utf-8"))
    method_node = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_handle_command"
    )
    mod = ast.Module(body=[method_node], type_ignores=[])
    ns = {"find_command": find_command}
    exec(compile(mod, str(repl_path), "exec"), ns)
    handle_command = ns["_handle_command"]

    fake_repl = MagicMock()
    fake_repl._do_exit = MagicMock()
    fake_repl.notify = MagicMock()

    for raw in ["/staus", "/Users/abc/file.txt", "!unknown"]:
        handle_command(fake_repl, raw)

    fake_repl._do_exit.assert_not_called()
    assert fake_repl.notify.call_count == 3

    # Real exit command still calls _do_exit
    handle_command(fake_repl, "/exit")
    fake_repl._do_exit.assert_called_once()


def test_approval_select_arrow_enter_custom_and_escape():
    """Falsifies dead arrow/enter/tab/esc keys and empty custom-reason submission."""
    pytest.importorskip("textual", reason="需要安装 textual 才能运行 TUI 交互测试")
    from cli_tui.widgets.approval_select import ApprovalSelect

    confirmed = []
    cancelled = []
    widget = ApprovalSelect(
        tool_name="exec_command",
        tool_detail="echo hi",
        options=[
            {"label": "Approve", "value": "yes"},
            {"label": "Reject", "value": "no"},
            {"label": "Custom", "value": "custom"},
        ],
        on_confirm=lambda v, r: confirmed.append((v, r)),
        on_cancel=lambda: cancelled.append(True),
    )
    widget._show_input = MagicMock()
    widget._hide_input = MagicMock()
    widget.focus = MagicMock()

    def make_event(key):
        ev = MagicMock()
        ev.key = key
        return ev

    # Down moves focus 0 -> 1 -> 2
    ev = make_event("down")
    widget.on_key(ev)
    assert widget.focus_index == 1
    ev.stop.assert_called_once()

    widget.on_key(make_event("down"))
    assert widget.focus_index == 2

    # Pressing enter on 'custom' MUST open input mode, not submit empty string
    widget.on_key(make_event("enter"))
    assert widget.input_mode is True
    assert confirmed == []
    widget._show_input.assert_called_once()

    # Pressing escape in input mode leaves input mode and cleans up input widget
    widget.on_key(make_event("escape"))
    assert widget.input_mode is False
    widget._hide_input.assert_called_once()
    assert cancelled == []

    # Pressing escape outside input mode cancels approval
    widget.on_key(make_event("escape"))
    assert cancelled == [True]

    # Moving back up and pressing enter confirms 'no'
    widget.on_key(make_event("up"))
    assert widget.focus_index == 1
    widget.on_key(make_event("enter"))
    assert confirmed == [("no", "")]


def test_tool_panel_and_debug_panel_render_rich_tables_without_crashing():
    """Falsifies ToolPanel TypeError and DebugPanel '<rich.table.Table object>' output."""
    pytest.importorskip("textual", reason="需要安装 textual 才能运行 TUI 交互测试")
    from rich.console import Console
    from cli_tui.state import AppState
    from cli_tui.widgets.debug_panel import DebugPanel
    from cli_tui.widgets.tool_panel import ToolPanel

    state = AppState()
    state.show_tools = True
    state.debug_enabled = True
    state.tool_calls.append(
        {
            "tool": "read_file",
            "success": True,
            "latency_ms": 12.5,
            "params": {"path": "a.py"},
            "result": "ok",
            "timestamp": 1700000000,
        }
    )
    state.tool_stats["total"] = 1
    state.tool_stats["success"] = 1
    state.tool_stats["total_latency_ms"] = 12.5

    state.debug_events.append(
        {"timestamp": 1700000000, "phase": "think", "content": "planning step"}
    )

    tp = ToolPanel(state)
    dp = DebugPanel(state)

    buf = io.StringIO()
    console = Console(file=buf, width=100, force_terminal=False)
    console.print(tp.render())
    console.print(dp.render())
    out = buf.getvalue()

    assert "read_file" in out
    assert "planning step" in out
    assert "rich.table.Table object" not in out


def test_ws_client_receive_loop_emits_error_on_closed():
    """Falsifies dropped error event when aiohttp WebSocket receives CLOSED."""
    from cli_tui.services.ws_client import WSClient

    async def run():
        client = WSClient()
        client._running = True
        client._incoming = asyncio.Queue(maxsize=10)
        ws = MagicMock()
        closed_msg = MagicMock()
        closed_msg.type = aiohttp.WSMsgType.CLOSED
        ws.receive = AsyncMock(return_value=closed_msg)
        ws.closed = False
        client._ws = ws

        await client._receive_loop()
        assert not client._incoming.empty(), "CLOSED frame must enqueue error event"
        ev = client._incoming.get_nowait()
        assert ev["type"] == "error"

    asyncio.run(run())


def test_frontend_server_proxy_uses_longer_timeout_and_502_content_length():
    """Falsifies 3s timeout killing slow calls and missing Content-Length on 502."""
    import frontend.server as srv

    handler = object.__new__(srv.ProxyHandler)
    handler.path = "/api/management/skills"
    handler.headers = {}
    handler.rfile = io.BytesIO(b"")
    handler.wfile = io.BytesIO()
    captured_headers = {}
    captured_status = {}

    handler.send_response = lambda code, *a: captured_status.update(code=code)
    handler.send_header = lambda k, v: captured_headers.update({k: v})
    handler.end_headers = lambda: None

    captured_timeout = {}

    class _FakeOpener:
        def open(self, req, timeout=None):
            captured_timeout["value"] = timeout
            raise urllib.error.URLError("connection refused")

    with patch("urllib.request.build_opener", lambda *_a, **_k: _FakeOpener()):
        handler._proxy_request("GET")

    assert captured_timeout["value"] >= 30
    assert captured_status["code"] == 502
    body = handler.wfile.getvalue()
    assert json.loads(body)["error"]["code"] == "BACKEND_UNREACHABLE"
    assert int(captured_headers["Content-Length"]) == len(body)


def test_mode_command_documents_control_mode():
    """Falsifies stale /mode help text omitting 'control'."""
    from cli_tui.commands import find_command

    cmd = find_command("/mode")
    assert cmd is not None
    assert "control" in cmd.description


def test_help_screen_uses_vertical_scroll_and_documents_memory():
    """Falsifies HelpScreen clipping on small terminals and missing /memory docs."""
    src = (Path(__file__).resolve().parents[2] / "cli_tui" / "screens" / "help_screen.py").read_text(encoding="utf-8")
    assert "VerticalScroll" in src
    assert "/memory" in src
    assert "Shift+Enter" in src


def test_repl_streaming_delta_does_not_spam_richlog_and_respects_show_thinking():
    """Falsifies per-token newline spam and no-op /thinking toggle in REPL."""
    src = (Path(__file__).resolve().parents[2] / "cli_tui" / "screens" / "repl.py").read_text(encoding="utf-8")
    assert 'if entry_type == "streaming_delta":' in src
    assert "if not is_thought or self.state.show_thinking:" in src
    assert "_preserving_retry_count" in src

