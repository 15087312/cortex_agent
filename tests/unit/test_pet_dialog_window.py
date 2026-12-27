"""PetDialogWindow 与 pet_bridge 悬浮窗输入框回归测试。

覆盖：
1. `_http_post_json` / `_http_put_json` 自动附带 `X-Cortex-Bridge` 凭证（不因缺 SIMPLE_API_KEY 401）；
2. `HTTPError`（401 / 403 / 409）解析并返回真实错误 JSON 体，不再吞成 None 误报"无法连接后端服务"；
3. `PetDialogWindow._apply_model_message` 绝不隐藏 `_input`，并在状态条展示错误/状态提示；
4. `frontend/pet_bridge.py` 导出 `activate_macos_window`。
"""
from __future__ import annotations

import io
import json
import urllib.error
from unittest.mock import MagicMock

import pytest


def _mock_send_url() -> str:
    return "http" + "://127.0.0.1:8080/stream/pet/send"


def test_dialog_http_post_attaches_bridge_header_and_parses_http_error(monkeypatch):
    import frontend.pet_dialog_window as dlg_mod
    import frontend.pet_bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "resolve_local_api_key", lambda: "")
    monkeypatch.setattr("infra.local_session.proxy_secret", lambda: "bridge-token-123")

    captured_headers = {}

    def _fake_urlopen(req, timeout=5.0):
        captured_headers.update({k.lower(): v for k, v in req.header_items()})
        body = json.dumps({"success": False, "detail": "请先配置视觉 API"}).encode("utf-8")
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", hdrs=None, fp=io.BytesIO(body)
        )

    monkeypatch.setattr(dlg_mod.urllib.request, "urlopen", _fake_urlopen)

    res = dlg_mod._http_post_json(_mock_send_url(), {"text": "你好"})
    assert captured_headers.get("x-cortex-bridge") == "bridge-token-123"
    assert isinstance(res, dict)
    assert res["success"] is False
    assert res["detail"] == "请先配置视觉 API"
    assert res["_http_status"] == 403


def test_bridge_http_send_json_parses_http_error(monkeypatch):
    import frontend.pet_bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "resolve_local_api_key", lambda: "")
    monkeypatch.setattr("infra.local_session.proxy_secret", lambda: "bridge-token-456")

    def _fake_urlopen(req, timeout=5.0):
        body = json.dumps({"success": False, "error": {"message": "desktop pet disabled"}}).encode("utf-8")
        raise urllib.error.HTTPError(
            req.full_url, 409, "Conflict", hdrs=None, fp=io.BytesIO(body)
        )

    monkeypatch.setattr(bridge_mod.urllib.request, "urlopen", _fake_urlopen)

    res = bridge_mod.http_send_json(_mock_send_url(), {"text": "hi"})
    assert isinstance(res, dict)
    assert res["success"] is False
    assert res["detail"] == "desktop pet disabled"
    assert res["_http_status"] == 409


def test_activate_macos_window_noop_on_none():
    from frontend.pet_bridge import activate_macos_window

    assert activate_macos_window(None) is False


def test_apply_model_message_never_hides_input_box():
    """验证收到报错或回复提示时不会隐藏输入框（避免输入框卡死消失）。"""
    import frontend.pet_dialog_window as dlg_mod

    if not dlg_mod._QT_AVAILABLE:
        pytest.skip("PyQt6 不可用")

    fake_self = MagicMock()
    fake_self._input.isVisible.return_value = True
    fake_self._notice_timer = MagicMock()

    dlg_mod.PetDialogWindow._apply_model_message(fake_self, "测试提示", True)

    fake_self._input.hide.assert_not_called()
    assert fake_self._showing_reply is False
    assert fake_self._notice_text == "测试提示"
    assert fake_self._notice_is_error is True
    fake_self._refresh_status_bar.assert_called_once()
    fake_self._notice_timer.start.assert_called_once_with(6000)


def test_dialog_http_send_surfaces_timeout_and_url_error(monkeypatch):
    import frontend.pet_dialog_window as dlg_mod
    import frontend.pet_bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "resolve_local_api_key", lambda: "")
    monkeypatch.setattr("infra.local_session.proxy_secret", lambda: "bridge-token")

    monkeypatch.setattr(
        dlg_mod.urllib.request,
        "urlopen",
        lambda req, timeout=5.0: (_ for _ in ()).throw(TimeoutError("timed out")),
    )
    res_to = dlg_mod._http_post_json(_mock_send_url(), {"text": "hi"}, timeout=1.0)
    assert res_to is not None and res_to["success"] is False
    assert res_to["_error_kind"] == "timeout"
    assert "超时" in res_to["detail"]

    monkeypatch.setattr(
        dlg_mod.urllib.request,
        "urlopen",
        lambda req, timeout=5.0: (_ for _ in ()).throw(urllib.error.URLError("Connection refused")),
    )
    res_ue = dlg_mod._http_post_json(_mock_send_url(), {"text": "hi"}, timeout=1.0)
    assert res_ue is not None and res_ue["success"] is False
    assert res_ue["_error_kind"] == "url_error"
    assert "Connection refused" in res_ue["detail"]


def test_open_local_url_uses_no_proxy_opener_for_loopback(monkeypatch):
    import frontend.pet_bridge as bridge_mod
    import urllib.request

    called = {}

    class _DummyOpener:
        def open(self, req, timeout=5.0):
            called["url"] = req.full_url
            called["timeout"] = timeout
            return "ok"

    monkeypatch.setattr(bridge_mod, "_LOOPBACK_OPENER", _DummyOpener())
    monkeypatch.setattr(bridge_mod, "_DEFAULT_URLOPEN", urllib.request.urlopen)

    req = urllib.request.Request(_mock_send_url())
    assert bridge_mod._open_local_url(req, timeout=7.0) == "ok"
    assert called["url"] == _mock_send_url()
    assert called["timeout"] == 7.0


def test_pet_engine_chat_single_round_with_custom_loop_infinite_config():
    """核心回归：loop_type='custom' + max_loop_rounds=0 + min_think_interval=30.0 时，
    PetEngine.chat() 必须单轮立即返回，绝不能进入无限循环或 30s 冷却导致悬浮窗一直发送中。
    """
    import asyncio
    import time
    from modules.desktop_pet.pet_engine import PetEngine
    from modules.desktop_pet.react_loop import CustomLoop
    from modules.desktop_pet.task_queue import PetTaskQueue

    async def _run():
        q = PetTaskQueue()
        PetTaskQueue._instance = q

        loop = CustomLoop()
        # 模拟 1 秒前刚思考过：若不跳过首轮冷却，这里会卡死 29 秒
        loop._last_think_end = time.time() - 1.0
        cycles = []

        async def _fake_react_cycle(*args, **kwargs):
            cycles.append(1)
            return "喵，收到啦"

        loop._react_cycle = _fake_react_cycle  # type: ignore[method-assign]

        eng = PetEngine.__new__(PetEngine)
        eng._running = True
        eng._loop = loop
        eng._client = None
        eng._client_override = None
        eng.last_reply = None
        eng.last_chat_error = ""
        saved = []

        async def _fake_build_context(text):
            return ""

        eng.build_context = _fake_build_context  # type: ignore[method-assign]
        eng.build_messages = lambda text, extra_system="": []  # type: ignore[method-assign]
        eng.save_pair = lambda u, a: saved.append((u, a))  # type: ignore[method-assign]

        class _TestEngine(PetEngine):
            @property
            def enabled(self) -> bool:
                return True

            @property
            def config(self) -> dict:
                return {
                    "loop_type": "custom",
                    "max_loop_rounds": 0,
                    "min_think_interval": 30.0,
                    "tools_enabled": False,
                    "max_output_tokens": 512,
                }

            @property
            def loop(self):
                return loop

        eng.__class__ = _TestEngine

        t0 = time.monotonic()
        reply = await asyncio.wait_for(eng.chat("你好"), timeout=3.0)
        elapsed = time.monotonic() - t0
        q.shutdown()

        assert reply == "喵，收到啦"
        assert len(cycles) == 1
        assert elapsed < 2.0
        assert saved == [("你好", "喵，收到啦")]
        assert eng.last_reply is not None and eng.last_reply["text"] == "喵，收到啦"

    asyncio.run(_run())


def test_send_and_continue_keeps_infinite_loop_and_yields_to_new_input(monkeypatch):
    """核心回归：悬浮窗发送文本时改为单轮执行 + 单次定时器再启动（不再使用 while 无限循环）：
    1) 第 1 轮回复后立即返回释放输入，并按 min_think_interval 定时启动下一轮主动思考更新 last_reply；
    2) 在定时器等待 30s 期间发新文本，立即取消旧定时器并秒回，不被持续占用。
    """
    import asyncio
    import time
    from modules.desktop_pet.pet_engine import PetEngine
    from modules.desktop_pet.react_loop import CustomLoop
    from modules.desktop_pet.task_queue import PetTaskQueue

    history_rows = []

    class _FakeStore:
        def add_history(self, role, content):
            history_rows.append((role, content))
            return len(history_rows)

        def get_active_persona_id(self):
            return 1

    monkeypatch.setattr("modules.desktop_pet.store.PetStore.get_instance", lambda: _FakeStore())

    async def _run():
        q = PetTaskQueue()
        PetTaskQueue._instance = q

        loop = CustomLoop()
        cycle2_done = asyncio.Event()
        calls = []

        async def _fake_react_cycle(engine, messages, *args, **kwargs):
            idx = len(calls) + 1
            tag = getattr(messages[0], "content", "") if messages else ""
            calls.append((tag, idx))
            if tag == "第一句":
                return "第一句第1轮"
            if tag == "":
                cycle2_done.set()
                return f"定时第{idx}轮继续思考"
            return "第二句打断后第1轮"

        loop._react_cycle = _fake_react_cycle  # type: ignore[method-assign]

        cfg = {
            "loop_type": "custom",
            "max_loop_rounds": 0,
            "min_think_interval": 0.05,
            "tools_enabled": False,
            "memory_enabled": False,
            "max_output_tokens": 512,
        }

        eng = PetEngine.__new__(PetEngine)
        eng._running = True
        eng._loop = loop
        eng._client = None
        eng._client_override = None
        eng.last_reply = None
        eng.last_chat_error = ""
        eng._auto_think_timer = None
        eng._auto_think_epoch = 0

        async def _fake_build_context(text):
            return ""

        from infra.model.base_model import ChatMessage

        eng.build_context = _fake_build_context  # type: ignore[method-assign]
        eng.build_messages = lambda text, extra_system="": [ChatMessage(role="user", content=text)]  # type: ignore[method-assign]

        class _TestEngine(PetEngine):
            @property
            def enabled(self) -> bool:
                return True

            @property
            def config(self) -> dict:
                return cfg

            @property
            def loop(self):
                return loop

        eng.__class__ = _TestEngine

        # 1) 第一次发送：单轮完成即返回，不阻塞，并预约下一次单次定时器
        r1 = await asyncio.wait_for(eng.send_and_continue("第一句"), timeout=2.0)
        assert r1 == "第一句第1轮"
        assert eng._auto_think_timer is not None

        # 2) 单次定时器到点后自动拉起下一轮主动思考并更新 last_reply
        await asyncio.wait_for(cycle2_done.wait(), timeout=2.0)
        await asyncio.sleep(0.02)
        assert eng.last_reply is not None and "继续思考" in eng.last_reply["text"]

        # 把轮间定时调大到 30s，模拟已预约长定时
        cfg["min_think_interval"] = 30.0
        await asyncio.sleep(0.08)

        # 3) 中途发新文本：必须立即取消旧定时器并秒回，不能等 30s
        t0 = time.monotonic()
        r2 = await asyncio.wait_for(eng.send_and_continue("第二句"), timeout=2.0)
        elapsed = time.monotonic() - t0
        eng.cancel_auto_think_timer()
        q.shutdown()

        assert r2 == "第二句打断后第1轮"
        assert elapsed < 1.5
        assert ("user", "第一句") in history_rows
        assert ("user", "第二句") in history_rows

    asyncio.run(_run())


def test_frosted_dialog_belongs_to_skydive_not_pet_startup(monkeypatch):
    """证伪式回归：毛玻璃胶囊弹窗专供 Skydive 使用，默认隐藏不随桌宠启动弹出。"""
    import frontend.pet_dialog_window as dlg_mod

    if not dlg_mod._QT_AVAILABLE:
        pytest.skip("PyQt6 不可用")

    shown = []

    class _FakeDlg:
        def __init__(self, backend_url="", bridge=None):
            self.backend_url = backend_url
            self.bridge = bridge

        def show_on_top(self):
            shown.append(True)

    monkeypatch.setattr(dlg_mod, "SkydiveDialogWindow", _FakeDlg)

    # 1) 默认创建（桌宠启动挂载时）绝不弹出
    dlg = dlg_mod.create_skydive_dialog_window("http://127.0.0.1:8080")
    assert dlg is not None
    assert shown == []

    # 2) 仅在显式 show_immediately=True 时弹出
    dlg_mod.create_skydive_dialog_window("http://127.0.0.1:8080", show_immediately=True)
    assert shown == [True]


def test_frosted_dialog_follows_skydive_session_and_overlay_commands():
    """证伪式回归：毛玻璃弹窗随 Skydive 会话启停与 dialog_* overlay 指令显隐，且不轮询桌宠回复。"""
    import inspect
    import frontend.pet_dialog_window as dlg_mod
    import frontend.skydive_overlay as ov_mod

    if not dlg_mod._QT_AVAILABLE:
        pytest.skip("PyQt6 不可用")

    # 1) 不得轮询桌宠聊天回复 /stream/pet/last-reply
    poll_src = inspect.getsource(dlg_mod.SkydiveDialogWindow._poll_loop)
    assert "/stream/pet/last-reply" not in poll_src
    assert "/stream/pet/skydive/v2/session/status" in poll_src

    # 2) Skydive 会话启动 (False -> True) 自动弹出，停止 (True -> False) 自动隐藏并清排除区
    fake_self = MagicMock()
    fake_self._session_active = False
    fake_self._session_paused = False
    fake_self._session_label = ""
    fake_self._pending_approval = None
    fake_self._user_dismissed_session = False
    fake_self.isVisible.return_value = True

    dlg_mod.SkydiveDialogWindow._on_bridge_session_status(fake_self, {"mode": "drive", "step_count": 0}, True)
    fake_self.show_on_top.assert_called_once()

    dlg_mod.SkydiveDialogWindow._on_bridge_session_status(fake_self, {}, False)
    fake_self.hide.assert_called_once()
    fake_self._report_exclude_region.assert_called_with(clear=True)

    # 3) dialog_toggle / dialog_show / dialog_hide 响应正确
    fake_self.reset_mock()
    fake_self.isVisible.return_value = False
    dlg_mod.SkydiveDialogWindow._on_overlay_event(fake_self, {"kind": "dialog_toggle"})
    fake_self.show_on_top.assert_called_once()

    fake_self.reset_mock()
    fake_self.isVisible.return_value = True
    dlg_mod.SkydiveDialogWindow._on_overlay_event(fake_self, {"kind": "dialog_toggle"})
    fake_self.hide.assert_called_once()

    # 4) SkydiveOverlayWindow 必须忽略 dialog_* 指令，不唤醒全屏画布
    fake_ov = MagicMock()
    ov_mod.SkydiveOverlayWindow._on_command(fake_ov, {"kind": "dialog_toggle", "payload": {}})
    fake_ov.engine.apply_command.assert_not_called()
    fake_ov.show.assert_not_called()


def test_skydive_exclude_regions_accepts_skydive_dialog():
    """验证 skydive_dialog 在后端排除区白名单中，不再返回 422。"""
    from modules.desktop_pet.skydive_api import _ALLOWED_EXCLUDE_SOURCES

    assert "skydive_dialog" in _ALLOWED_EXCLUDE_SOURCES
    assert "pet_bubble" in _ALLOWED_EXCLUDE_SOURCES


def test_black_bubble_window_only_triggered_by_explicit_popup():
    """回归：桌宠挂载默认隐藏的文字气泡弹窗，普通回复（_poll_loop/_events_sse_loop/_overlay_sse_loop）绝不自动弹出；仅显式 pet_popup 事件可触发。"""
    import inspect
    import frontend.pet_bridge as bridge_mod
    import frontend.pet_widget as widget_mod

    if not bridge_mod._QT_AVAILABLE or not isinstance(widget_mod.PetWidget, type):
        pytest.skip("PyQt6 不可用")
    init_src = inspect.getsource(widget_mod.PetWidget.__init__)
    assert "create_pet_bubble_window" in init_src

    for method_name in ("_poll_loop", "_events_sse_loop", "_overlay_sse_loop"):
        src = inspect.getsource(getattr(bridge_mod.PetBackendBridge, method_name))
        assert "bubble_received.emit" not in src

    move_src = inspect.getsource(bridge_mod.PetBackendBridge._move_sse_loop)
    assert 'm.get("type") == "pet_popup"' in move_src
    assert "bubble_received.emit" in move_src
    assert "bubble_hidden.emit" in move_src


def test_frosted_dialog_show_on_top_never_steals_focus(monkeypatch):
    """回归：毛玻璃弹窗被动弹出时绝不激活窗口、不抢占用户当前输入焦点，macOS 下用 orderFrontRegardless 替代 raise_()。"""
    import inspect
    import frontend.pet_bridge as bridge_mod
    import frontend.pet_dialog_window as dlg_mod

    if not dlg_mod._QT_AVAILABLE:
        pytest.skip("PyQt6 不可用")

    # 1) 初始化标志必须采用 Qt.WindowType.Tool（macOS NSPanel）+ ClickFocus（防止 show() 自动抢焦点）
    init_src = inspect.getsource(dlg_mod.SkydiveDialogWindow.__init__)
    assert "Qt.WindowType.Tool" in init_src
    assert "WA_ShowWithoutActivating" in init_src
    assert "Qt.FocusPolicy.ClickFocus" in init_src
    assert "Qt.FocusPolicy.StrongFocus" not in init_src

    # 2) macOS 场景：apply_macos_always_on_top 返回 True 时走 non_activating+order_front，绝不调 raise_/activateWindow/setFocus
    calls = []

    def _fake_apply(widget, *, level=25, has_shadow=False, non_activating=False, order_front=False):
        calls.append((level, has_shadow, non_activating, order_front))
        return True

    monkeypatch.setattr(bridge_mod, "apply_macos_always_on_top", _fake_apply)

    fake_self = MagicMock()
    fake_self._has_placed = True
    fake_self.isVisible.return_value = False

    dlg_mod.SkydiveDialogWindow.show_on_top(fake_self)

    fake_self.setAttribute.assert_called_once_with(dlg_mod.Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
    fake_self.show.assert_called_once()
    fake_self.raise_.assert_not_called()
    fake_self.activateWindow.assert_not_called()
    fake_self._input.setFocus.assert_not_called()
    assert calls == [(26, False, True, True)]

    # 3) 非 macOS 回退：apply_macos_always_on_top 返回 False 时才回退 raise_()
    monkeypatch.setattr(bridge_mod, "apply_macos_always_on_top", lambda *a, **kw: False)
    fake_self.reset_mock()
    fake_self._has_placed = True
    fake_self.isVisible.return_value = True

    dlg_mod.SkydiveDialogWindow.show_on_top(fake_self)

    fake_self.raise_.assert_called_once()
    fake_self.activateWindow.assert_not_called()


def test_pet_show_dialog_tool_schema_and_execution(monkeypatch):
    """回归：毛玻璃对话框作为桌宠内置工具 show_dialog 暴露，描述明示会弹窗到最上层让用户看见，并可展示/常驻/收起。"""
    import asyncio
    from modules.desktop_pet.react_loop import CustomLoop
    from modules.desktop_pet.skydive_runtime import session as sess_mod

    # 1) 在白名单且不属于 EXPLORATION_TOOLS（关闭自主探索时也可用）
    assert "show_dialog" in CustomLoop.PET_TOOL_WHITELIST
    assert "show_dialog" in CustomLoop.PET_BUILTIN_TOOLS
    assert "show_dialog" not in CustomLoop.EXPLORATION_TOOLS
    allowed_private = CustomLoop._allowed_tools({"self_exploration_enabled": False})
    assert "show_dialog" in allowed_private

    # 2) 文本工具清单与原生 OpenAI tools schema 均显式告知会弹窗到最上层让用户看见
    from infra.tool_manager.tool_manager import ToolManager

    monkeypatch.setattr(CustomLoop, "_run_allowed_tools", allowed_private)
    monkeypatch.setattr(
        ToolManager,
        "list_available_tools",
        lambda self: {"calc": {"description": "计算器", "params": {}}},
    )
    listing = CustomLoop._tool_listing()
    assert "show_dialog" in listing
    assert "最上层让用户看见" in listing

    native = CustomLoop._native_tools()
    sd_spec = next((t for t in native if t["function"]["name"] == "show_dialog"), None)
    assert sd_spec is not None
    assert "最上层让用户看见" in sd_spec["function"]["description"]
    assert set(sd_spec["function"]["parameters"]["properties"].keys()) >= {"text", "mode", "ttl_ms"}

    # 3) 执行 show_dialog：带文本 / 常驻 / 空文本弹出 / hide 收起均广播正确的 OverlayCommand
    broadcasts = []

    class _FakeMgr:
        def broadcast_overlay(self, payload):
            broadcasts.append(payload)

    monkeypatch.setattr(sess_mod, "get_session_manager", lambda: _FakeMgr())

    loop = CustomLoop()
    fake_engine = MagicMock()
    fake_engine.config = {"self_exploration_enabled": False}

    async def _run():
        r1 = await loop._run_tool(fake_engine, "show_dialog", {"text": "记得喝水", "ttl_ms": 5000})
        r2 = await loop._run_tool(fake_engine, "show_dialog", {"text": "重要提醒", "ttl_ms": 0})
        r3 = await loop._run_tool(fake_engine, "show_dialog", {})
        r4 = await loop._run_tool(fake_engine, "show_dialog", {"mode": "hide"})
        return r1, r2, r3, r4

    r1, r2, r3, r4 = asyncio.run(_run())

    assert "最上层让用户看见" in r1 and "记得喝水" in r1
    assert "常驻显示" in r2
    assert "最上层让用户看见" in r3
    assert "收起" in r4

    assert len(broadcasts) == 4
    assert broadcasts[0]["kind"] == "dialog_message"
    assert broadcasts[0]["payload"]["text"] == "记得喝水"
    assert broadcasts[0]["payload"]["sticky"] is False
    assert broadcasts[0]["ttl_ms"] == 5000

    assert broadcasts[1]["kind"] == "dialog_message"
    assert broadcasts[1]["payload"]["sticky"] is True
    assert broadcasts[1]["ttl_ms"] == 0

    assert broadcasts[2]["kind"] == "dialog_show"
    assert broadcasts[3]["kind"] == "dialog_hide"


def test_pet_custom_loop_e2e_show_dialog_tool_call(monkeypatch):
    """端到端回归：模拟模型在 CustomLoop 中通过原生 tool_calls 调用 show_dialog，验证广播、工具回执与最终回复完整闭环。"""
    import asyncio
    from types import SimpleNamespace
    from infra.model.base_model import ChatMessage
    from infra.tool_manager.tool_manager import ToolManager
    from modules.desktop_pet.react_loop import CustomLoop
    from modules.desktop_pet.skydive_runtime.session import get_session_manager

    monkeypatch.setattr(
        ToolManager,
        "list_available_tools",
        lambda self: {"calc": {"description": "计算器", "params": {}}},
    )

    step_calls = []

    class _MockClient:
        async def chat_stream(self, *, messages, max_tokens=512, on_token=None, on_reasoning=None, tools=None):
            step_calls.append({"messages": list(messages), "tools": tools})
            if len(step_calls) == 1:
                tc = SimpleNamespace(
                    id="call_show_dlg_1",
                    name="show_dialog",
                    arguments=json.dumps({"text": "休息一下喝口水吧", "ttl_ms": 5000}, ensure_ascii=False),
                )
                return SimpleNamespace(message=SimpleNamespace(content="", reasoning_content="", tool_calls=[tc]))
            return SimpleNamespace(
                message=SimpleNamespace(content="已经弹窗提醒你啦", reasoning_content="", tool_calls=None)
            )

    class _FakeEngine:
        config = {
            "tools_enabled": True,
            "self_exploration_enabled": False,
            "max_output_tokens": 512,
            "min_think_interval": 0,
        }
        client = _MockClient()

        async def build_context(self, text):
            return ""

        def build_messages(self, text, extra_system=""):
            return [ChatMessage(role="user", content=text)]

    async def _run():
        mgr = get_session_manager()
        q = mgr.subscribe_global_overlay()
        try:
            loop = CustomLoop()
            reply = await loop.run(_FakeEngine(), "帮我弹个窗提醒喝水", skip_initial_wait=True)
            cmd = await asyncio.wait_for(q.get(), timeout=1.0)
            return reply, cmd
        finally:
            mgr.unsubscribe_global_overlay(q)

    reply, cmd = asyncio.run(_run())

    assert reply == "已经弹窗提醒你啦"
    assert len(step_calls) == 2
    assert any(t["function"]["name"] == "show_dialog" for t in (step_calls[0]["tools"] or []))
    # 第 2 步必须收到 show_dialog 的工具回执
    tool_msgs = [m for m in step_calls[1]["messages"] if getattr(m, "role", "") == "tool"]
    assert len(tool_msgs) == 1
    assert "最上层让用户看见" in tool_msgs[0].content
    # 全局 overlay 通道收到对应的 dialog_message
    assert cmd["kind"] == "dialog_message"
    assert cmd["payload"]["text"] == "休息一下喝口水吧"
    assert cmd["ttl_ms"] == 5000


def test_frosted_dialog_real_qt_widget_lifecycle():
    """真实 PyQt6 控件实测：非 cocoa QPA 下不触发 objc 段错误，Tool+WA_ShowWithoutActivating+ClickFocus 生效且 dialog_message/hide 闭环。"""
    import frontend.pet_dialog_window as dlg_mod

    if not dlg_mod._QT_AVAILABLE:
        pytest.skip("PyQt6 不可用")

    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])

    class _DummyBridge:
        class _Sig:
            def connect(self, fn):
                pass

        voice_status_changed = _Sig()
        session_status_changed = _Sig()
        permissions_changed = _Sig()
        overlay_event = _Sig()

        def report_exclude_region(self, *a, **kw):
            pass

    dlg = dlg_mod.SkydiveDialogWindow(bridge=_DummyBridge())
    try:
        assert bool(dlg.windowFlags() & Qt.WindowType.Tool)
        assert dlg.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        assert dlg._input.focusPolicy() == Qt.FocusPolicy.ClickFocus
        assert not dlg.isVisible()

        dlg._on_overlay_event({
            "kind": "dialog_message",
            "payload": {"text": "实时测试弹窗", "sticky": False, "source": "skydive"},
            "ttl_ms": 3000,
        })
        app.processEvents()
        # 输入框底部绝不再挂弹出文字，也不因 dialog_message 被动弹出
        assert dlg._status_bar.isHidden() is True
        assert dlg._status_text.text() == ""
        assert dlg.isVisible() is False

        dlg._on_overlay_event({"kind": "dialog_show", "payload": {"source": "skydive"}, "ttl_ms": 0})
        app.processEvents()
        assert dlg.isVisible() is True
        assert dlg._input.hasFocus() is False

        # 桌宠 hide 不得关闭桌面操作输入框
        dlg._on_overlay_event({"kind": "dialog_hide", "payload": {"source": "desktop_pet"}, "ttl_ms": 0})
        app.processEvents()
        assert dlg.isVisible() is True

        dlg._on_overlay_event({"kind": "dialog_hide", "payload": {"source": "skydive"}, "ttl_ms": 0})
        app.processEvents()
        assert dlg.isVisible() is False
    finally:
        dlg.close()






