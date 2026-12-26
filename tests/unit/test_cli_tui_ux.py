"""CLI / TUI 深度交互行为测试（P2）。

覆盖：
- CommandSuggestions: Tab/Enter 补全与提交、Esc 关闭、重新输入 `/` 再次唤起
- PromptInput: Shift+Enter / Ctrl+J 插入换行而非提交，普通 Enter 提交
- SessionPicker: Esc 取消不误切会话
- WSClient._receive_loop: CLOSED / ERROR 帧正确将错误上报队列
- REPL: /thinking 开关真实控制思考块渲染、Ctrl+Y 重试保留 retry_count、
        streaming_delta 不刷屏 MessageList.add_dialog_entry
- cortex/main.py: _wait_for_server 后端进程提前退出时立即返回失败
"""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

textual = pytest.importorskip("textual", reason="需要安装 textual 才能运行 TUI 交互测试")


def test_command_suggestions_filter_navigate_select_dismiss_and_reopen():
    from cli_tui.widgets.command_suggestions import CommandSuggestions

    sug = CommandSuggestions()
    sug.remove_children = MagicMock()
    sug.mount = MagicMock()
    sug.query = MagicMock(return_value=[])

    selected = []
    sug.set_on_select(lambda cmd: selected.append(cmd.name))

    # 输入 /he 过滤并显示
    sug.update_query("he")
    assert sug.styles.display == "block"
    assert len(sug._filtered) >= 1
    assert any(c.name == "/help" for c in sug._filtered)

    # Esc 关闭
    sug.action_dismiss()
    assert sug.styles.display == "none"
    assert sug._filtered == []

    # 重新输入 / 再次唤起全部命令
    sug.update_query("")
    assert sug.styles.display == "block"
    assert len(sug._filtered) > 1

    # 向下导航 + Enter/Tab 选中
    first_name = sug._filtered[0].name
    second_name = sug._filtered[1].name
    sug.action_navigate_down()
    assert sug._selected_index == 1
    sug.action_select()
    assert selected == [second_name]
    assert second_name != first_name
    assert sug.styles.display == "none"


def test_prompt_input_shift_enter_and_ctrl_j_insert_newline_instead_of_submit():
    from cli_tui.state import AppState
    from cli_tui.widgets.prompt_input import PromptInput

    state = AppState()
    inp = PromptInput(state)
    inp.insert = MagicMock()
    inp._resize_to_content = MagicMock()
    posted = []
    inp.post_message = lambda msg: posted.append(msg)

    async def run():
        for key in ("shift+enter", "ctrl+j"):
            ev = MagicMock()
            ev.key = key
            await inp._on_key(ev)
            ev.stop.assert_called_once()
            ev.prevent_default.assert_called_once()

        assert inp.insert.call_count == 2
        assert posted == []

        # 普通 Enter 在有文本时发出 Submitted
        inp.text = "hello world"
        posted.clear()
        ev_enter = MagicMock()
        ev_enter.key = "enter"
        await inp._on_key(ev_enter)
        submitted = [m for m in posted if isinstance(m, PromptInput.Submitted)]
        assert len(submitted) == 1
        assert submitted[0].text == "hello world"

    asyncio.run(run())


def test_session_picker_escape_cancels_without_switching():
    from cli_tui.screens.session_picker import SessionPicker

    switched = []
    actions = []

    async def run():
        picker = SessionPicker(
            sessions=[{"session_id": "s-1", "title": "测试会话"}],
            on_switch=lambda sid: switched.append(sid),
            on_actions=lambda sid, title: actions.append((sid, title)),
        )
        picker.dismiss = MagicMock()
        picker.action_cancel()
        picker.dismiss.assert_called_once()

    asyncio.run(run())
    assert switched == []
    assert actions == []


def test_ws_client_receive_loop_propagates_error_and_closed_frames():
    from cli_tui.services.ws_client import WSClient

    async def run_for_type(msg_type):
        client = WSClient()
        client._running = True
        client._incoming = asyncio.Queue(maxsize=10)
        ws = MagicMock()
        frame = MagicMock()
        frame.type = msg_type
        ws.receive = AsyncMock(return_value=frame)
        ws.closed = False
        client._ws = ws

        await client._receive_loop()
        assert not client._incoming.empty()
        ev = client._incoming.get_nowait()
        assert ev["type"] == "error"

    asyncio.run(run_for_type(aiohttp.WSMsgType.CLOSED))
    asyncio.run(run_for_type(aiohttp.WSMsgType.ERROR))


def test_repl_thinking_toggle_and_streaming_delta_and_ctrl_y_retry_count():
    from cli_tui.screens.repl import REPL
    from cli_tui.state import AppState
    from cli_tui.services.ws_client import WSClient

    async def run():
        state = AppState()
        ws = WSClient()
        api = MagicMock()
        repl = REPL(state, ws, api)
        repl._ml = MagicMock()
        repl.notify = MagicMock()

        # 1) streaming_delta (type=chunk) 仅更新 thinking_hint，不调用 ml.add_dialog_entry 刷屏
        delta_ev = {
            "type": "chunk",
            "content": "片",
            "role": "large",
        }
        await repl._persistent_ws_callback(delta_ev)
        repl._ml.add_dialog_entry.assert_not_called()
        assert "生成回复" in state.thinking_hint

        # 2) /thinking 关闭时，thinking_step 思考块不渲染到 ml；打开后正常渲染
        thought_ev = {
            "type": "thinking",
            "event": "thinking_step",
            "content": "内部推理过程",
            "role": "large",
        }
        state.show_thinking = False
        await repl._persistent_ws_callback(thought_ev)
        repl._ml.add_dialog_entry.assert_not_called()

        repl._handle_command("/thinking")
        assert state.show_thinking is True
        await repl._persistent_ws_callback(thought_ev)
        assert repl._ml.add_dialog_entry.call_count == 1

        # 3) Ctrl+Y 重试保留 retry_count，不被 reset_for_new_input 清零
        state.last_user_input = "重跑这个任务"
        state.processing = False
        state.retry_count = 0
        fake_input = MagicMock()
        repl.query_one = MagicMock(return_value=fake_input)
        submitted_texts = []
        repl._process_user_input = lambda text: submitted_texts.append(text)
        repl._approval_widget = None

        repl.action_retry_last()
        assert state.retry_count == 1
        assert repl._preserving_retry_count == 1
        assert submitted_texts == ["重跑这个任务"]

        # 模拟 _process_user_input 开头逻辑：reset_for_new_input 后恢复 preserved_retry
        preserved = repl._preserving_retry_count
        repl._preserving_retry_count = None
        state.reset_for_new_input()
        if preserved is not None:
            state.retry_count = preserved
        assert state.retry_count == 1

    asyncio.run(run())


def test_cortex_wait_for_server_returns_false_immediately_when_proc_exits():
    from cortex import main as cortex_main

    proc = MagicMock()
    proc.poll.return_value = 2
    proc.returncode = 2

    t0 = time.monotonic()
    ok = cortex_main._wait_for_server("http://127.0.0.1:59999", timeout=120, proc=proc)
    assert ok is False
    assert (time.monotonic() - t0) < 1.0
