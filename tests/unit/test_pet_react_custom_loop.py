"""CustomLoop 测试 — 桌宠专属 ReAct 循环（8k/512/思考间隔/独立工具管控）

覆盖：纯文本回复、思考间隔节流、工具调用（只返回工具名）、白名单拦截、
缺参引导补齐、tools_enabled 开关、max_tokens 透传、注册表挂载。
"""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.desktop_pet.pet_engine import PetEngine
from modules.desktop_pet.react_loop import CustomLoop, build_react_loop


# 轮次完成哨兵：on_message 之后由 react_loop 注入，用于让前端知道本轮结束。
# 它不属于回复正文，断言正文时须先剔除（与 test_pet_engine_ext.py 同一处理）。
ROUND_DONE = "\x00ROUND_DONE\x00"


def _strip_sentinel(tokens):
    return "".join(
        t for t in tokens
        if t != ROUND_DONE and not (isinstance(t, str) and t.startswith("\x00SLEEP\x00"))
    )


@pytest.fixture(autouse=True)
def _cleanup_singleton():
    old = PetEngine._instance
    PetEngine._instance = None
    yield
    PetEngine._instance = old


@pytest.fixture(autouse=True)
def _pet_enabled(monkeypatch):
    """把总开关钉成「开」：chat() 先看 settings.DESKTOP_PET_ENABLED，
    而真实 `~/.cortex/settings.json` 里用户可能关着 → 测试结果随本机配置漂移（§20）。
    要测关闭分支的用例自己再 monkeypatch 一次即可。
    """
    from config.settings import settings
    monkeypatch.setattr(settings, "DESKTOP_PET_ENABLED", True)


@pytest.fixture(autouse=True)
def _pet_db(tmp_path, monkeypatch):
    """隔离桌宠独立存储"""
    import modules.desktop_pet.store as store_mod
    store = store_mod.PetStore(str(tmp_path / "pet_test.db"))
    monkeypatch.setattr(store_mod.PetStore, "_instance", store)
    yield store
    store_mod.PetStore._instance = None


def _engine(monkeypatch, cfg_patch=None):
    import modules.desktop_pet.store as store_mod
    store = store_mod.PetStore.get_instance()
    # 默认关掉节流避免真实 sleep；轮数默认限 3 —— 新语义下空输出不再终止循环，
    # 不限轮数会让输出耗尽的 FakeClient 永续空转。专项测持续循环的测试显式传 0。
    patch = {"loop_type": "custom", "min_think_interval": 0, "max_loop_rounds": 3}
    if cfg_patch:
        patch.update(cfg_patch)
    store.update_config(patch)
    e = PetEngine.__new__(PetEngine)
    e._client = None
    e._client_cfg = None
    e._event_bus = None
    e._sub_id = ""
    e._running = False
    e._reply_listeners = []
    e.last_reply = None
    e._loop = None
    # 替换独立 client（只读 property 的缓存槽位；fingerprint 与默认空配置一致）
    e._client = _FakeClient()
    e._client_cfg = ("", "", "", "", "")
    # 默认关闭同 API 截屏附图（由专门测试显式验证同 API / 异 API 两条路径）
    monkeypatch.setattr(PetEngine, "is_vision_same_as_text_api", lambda self: False)
    return e


class _FakeClient:
    """返回预设内容的流式 client（on_token 同步回放收集）"""

    def __init__(self, outputs=None):
        self.outputs = list(outputs or ["你好呀"])
        self.calls = []

    async def chat_stream(self, messages=None, max_tokens=None, on_token=None, **kw):
        self.calls.append({"messages": messages, "max_tokens": max_tokens, **kw})
        content = self.outputs.pop(0) if self.outputs else ""
        collected = []
        for ch in content:
            collected.append(ch)
            if on_token:
                on_token(ch)
        return SimpleNamespace(message=SimpleNamespace(content="".join(collected)))


class _SlowClient(_FakeClient):
    """单轮耗时可控的 client：记录每轮起止时刻，用于断言轮间静默间隔"""

    def __init__(self, outputs=None, latency=0.4):
        super().__init__(outputs=outputs)
        self.latency = latency
        self.spans = []

    async def chat_stream(self, messages=None, max_tokens=None, on_token=None, **kw):
        start = time.time()
        try:
            await asyncio.sleep(self.latency)
            return await super().chat_stream(messages=messages, max_tokens=max_tokens, on_token=on_token, **kw)
        finally:
            self.spans.append((start, time.time()))


class _ToolCallsClient(_FakeClient):
    """模拟原生 tool_calls 协议的 client：首个响应返回 tool_calls，后续返回文本"""

    def __init__(self, tool_name="calc", arguments='{"expr":"1+1"}', tool_id="call_1", outputs=None):
        super().__init__(outputs=outputs)
        self.tool_name = tool_name
        self.arguments = arguments
        self.tool_id = tool_id

    async def chat_stream(self, messages=None, max_tokens=None, on_token=None, **kw):
        if not getattr(self, "_used_tool", False):
            self._used_tool = True
            self.calls.append({"messages": messages, "max_tokens": max_tokens, **kw})
            return SimpleNamespace(
                message=SimpleNamespace(
                    content=None,
                    tool_calls=[SimpleNamespace(id=self.tool_id, name=self.tool_name, arguments=self.arguments)],
                ),
                finish_reason="tool_calls",
            )
        return await super().chat_stream(messages=messages, max_tokens=max_tokens, on_token=on_token, **kw)


def _patch_tool_manager(monkeypatch, tools=None, results=None):
    """替换 ToolManager：get_tool_info / list_available_tools / call_tool"""
    import importlib
    tm_mod = importlib.import_module("infra.tool_manager.tool_manager")
    tools = tools or {
        "calc": {"name": "calc", "description": "计算器", "params": {"expr": "表达式"}},
        "noarg": {"name": "noarg", "description": "无参工具", "params": {}},
    }
    results = results or {
        "calc": {"success": True, "result": "2"},
        "noarg": {"success": True, "result": "ok"},
    }
    fake = MagicMock()
    fake.get_tool_info.side_effect = lambda n: tools.get(n)
    fake.list_available_tools.return_value = tools
    fake.call_tool = AsyncMock(side_effect=lambda n, p, caller_role="": results.get(n))
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: fake)
    return fake


# ── 注册表 / 基础 ─────────────────────────────────────────────────────────

def test_custom_loop_registered():
    loop = build_react_loop("custom")
    assert isinstance(loop, CustomLoop)
    assert loop.name == "custom"


def test_unknown_loop_falls_back_to_direct():
    loop = build_react_loop("nope")
    assert loop.name == "direct"


# ── 纯文本回复 ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_plain_text_reply(monkeypatch, _pet_db):
    e = _engine(monkeypatch)
    loop = CustomLoop()
    got_msgs = []
    reply = await loop.run(e, "今天天气怎么样", on_message=lambda m: got_msgs.append(m))
    assert reply == "你好呀"
    # 持续循环：文本产出后仍继续思考，直到连续两轮空输出停止
    assert got_msgs == ["你好呀"]


@pytest.mark.asyncio
async def test_repeated_output_stops_loop(monkeypatch, _pet_db):
    """重复护栏：单轮定时主动思考与库内最近一条助手回复完全相同 → 跳过上报，返回空串。"""
    e = _engine(monkeypatch)
    _pet_db.add_history("assistant", "固定的话")
    e._client = _FakeClient(["固定的话", "新的话"])
    got_msgs = []
    loop = CustomLoop()
    reply = await loop.run(e, "", on_message=lambda m: got_msgs.append(m))
    assert got_msgs == []
    assert reply == ""
    assert len(e.client.calls) == 1
    # 下一轮产出新内容时恢复正常上报
    reply2 = await loop.run(e, "", on_message=lambda m: got_msgs.append(m), skip_initial_wait=True)
    assert got_msgs == ["新的话"]
    assert reply2 == "新的话"


# ── 思考间隔（从上次思考结束时刻起算） ────────────────────────────────────

@pytest.mark.asyncio
async def test_think_interval_throttles_second_round(monkeypatch, _pet_db):
    e = _engine(monkeypatch, {"min_think_interval": 0.3})
    loop = CustomLoop()
    t0 = time.time()
    await loop.run(e, "hi")
    await loop.run(e, "hi again")
    elapsed = time.time() - t0
    # 第二次 run 因距上次思考开始 < 0.3s 而等待
    assert elapsed >= 0.25


@pytest.mark.asyncio
async def test_think_interval_zero_skips_wait(monkeypatch, _pet_db):
    # 限 1 轮：避免输出耗尽后的空拍地板间隔（1s×2^n）混入计时
    e = _engine(monkeypatch, {"min_think_interval": 0, "max_loop_rounds": 1})
    loop = CustomLoop()
    t0 = time.time()
    await loop.run(e, "hi")
    await loop.run(e, "hi again")
    assert time.time() - t0 < 0.2


# ── 工具调用（只返回工具名） ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_tool_call_then_text(monkeypatch, _pet_db):
    fake = _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch)
    e._client = _FakeClient([
        '{"tool":"calc","params":{"expr":"1+1"}}',
        "结果是 2",
    ])
    loop = CustomLoop()
    reply = await loop.run(e, "1+1 等于几")
    assert reply == "结果是 2"
    # 工具真的被执行（caller_role=pet）
    assert fake.call_tool.called
    assert fake.call_tool.call_args.args[0] == "calc"


@pytest.mark.asyncio
async def test_tool_whitelist_rejects_dangerous(monkeypatch, _pet_db):
    fake = _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch)
    e._client = _FakeClient([
        '{"tool":"exec_command","params":{"cmd":"rm -rf /"}}',
        "我不能执行这个",
    ])
    loop = CustomLoop()
    reply = await loop.run(e, "帮我执行命令")
    assert reply == "我不能执行这个"
    # exec_command 不在白名单 → 不触达 ToolManager
    assert not fake.call_tool.called


@pytest.mark.asyncio
async def test_tool_missing_params_guides_next_round(monkeypatch, _pet_db):
    fake = _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch)
    e._client = _FakeClient([
        '{"tool":"calc"}',                          # 只给工具名，无 params
        '{"tool":"calc","params":{"expr":"2*3"}}',  # 观察引导后补齐
        "等于 6",
    ])
    loop = CustomLoop()
    reply = await loop.run(e, "2*3 等于几")
    assert reply == "等于 6"
    assert fake.call_tool.call_args.args[0] == "calc"


@pytest.mark.asyncio
async def test_tool_no_params_runs_directly(monkeypatch, _pet_db):
    monkeypatch.setattr(CustomLoop, "PET_TOOL_WHITELIST", CustomLoop.PET_TOOL_WHITELIST | {"noarg"})
    fake = _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch)
    e._client = _FakeClient([
        '{"tool":"noarg"}',
        "完成",
    ])
    loop = CustomLoop()
    reply = await loop.run(e, "执行 noarg")
    assert reply == "完成"
    assert fake.call_tool.called


# ── tools_enabled 开关 / max_tokens ───────────────────────────────────────

@pytest.mark.asyncio
async def test_tools_disabled_rejects_tool_output(monkeypatch, _pet_db):
    _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch, {"tools_enabled": False})
    e._client = _FakeClient([
        '{"tool":"calc","params":{"expr":"1+1"}}',
        "工具已关闭，我直接回答",
    ])
    loop = CustomLoop()
    reply = await loop.run(e, "1+1")
    assert reply == "工具已关闭，我直接回答"


@pytest.mark.asyncio
async def test_max_tokens_passed_to_client(monkeypatch, _pet_db):
    e = _engine(monkeypatch, {"max_output_tokens": 512})
    loop = CustomLoop()
    await loop.run(e, "hi")
    assert e.client.calls[0]["max_tokens"] == 512


@pytest.mark.asyncio
async def test_bracket_tool_syntax(monkeypatch, _pet_db):
    monkeypatch.setattr(CustomLoop, "PET_TOOL_WHITELIST", CustomLoop.PET_TOOL_WHITELIST | {"noarg"})
    fake = _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch)
    e._client = _FakeClient([
        "[tool: noarg]",
        "算完了",
    ])
    loop = CustomLoop()
    reply = await loop.run(e, "算一下")
    assert reply == "算完了"
    assert fake.call_tool.called


# ── 边界：解析 / 观察截断 / 工具清单降级 ──────────────────────────────────

def test_parse_tool_call_json():
    loop = CustomLoop()
    assert loop._parse_tool_call('{"tool":"calc","params":{"expr":"1"}}')["tool"] == "calc"
    assert loop._parse_tool_call('{"tool":"calc","params":{"expr":"1"}}')["params"] == {"expr": "1"}
    assert loop._parse_tool_call('{"tool":"noarg"}')["params"] == {}
    assert loop._parse_tool_call("[tool: web_search]")["tool"] == "web_search"
    assert loop._parse_tool_call("直接回答") is None
    assert loop._parse_tool_call('{"foo":1}') is None
    assert loop._parse_tool_call("not json at all") is None


def test_observe_truncates_800():
    long = "x" * 2000
    out = CustomLoop._observe(long)
    assert len(out) == 801 and out.endswith("…")
    assert CustomLoop._observe("  short  ") == "short"
    assert CustomLoop._observe("") == ""


def test_fmt_result_truncates():
    big = {"success": True, "result": "y" * 1500}
    out = CustomLoop._fmt_result("t", big)
    assert len(out) <= 810
    assert out.startswith("[t 结果]")


def test_tool_listing_falls_back_empty(monkeypatch):
    import importlib
    tm_mod = importlib.import_module("infra.tool_manager.tool_manager")
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: (_ for _ in ()).throw(RuntimeError("no tools")))
    assert CustomLoop._tool_listing() == ""


# ── 原生 tools 协议（完整 OpenAI tools 数组 + role=tool 观察） ─────────

def test_native_tools_builds_full_openai_schema(monkeypatch):
    """_native_tools 生成完整 OpenAI tools 数组：name/description/JSON Schema 参数"""
    import importlib
    tm_mod = importlib.import_module("infra.tool_manager.tool_manager")
    fake = MagicMock()
    fake.list_available_tools.return_value = {
        "calc": {
            "description": "计算器，支持四则运算\n支持函数",
            "params": {"expr": {"type": "string", "description": "表达式"}},
        },
    }
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: fake)
    tools = CustomLoop._native_tools()
    by_name = {item["function"]["name"]: item for item in tools}
    assert "calc" in by_name
    assert "sleep" in by_name
    t = by_name["calc"]
    assert t["type"] == "function"
    assert t["function"]["name"] == "calc"
    assert t["function"]["description"].startswith("计算器")
    props = t["function"]["parameters"]["properties"]
    assert props["expr"]["type"] == "string"
    assert props["expr"]["description"] == "表达式"


def test_native_tools_empty_when_no_tools(monkeypatch):
    """工具库不可用 / 白名单内无已注册工具 → 返回 []，调用方降级文本协议"""
    import importlib
    tm_mod = importlib.import_module("infra.tool_manager.tool_manager")
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: (_ for _ in ()).throw(RuntimeError("no tools")))
    assert CustomLoop._native_tools() == []
    fake = MagicMock()
    fake.list_available_tools.return_value = {"unrelated_tool": {"description": "x", "params": {}}}
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: fake)
    assert CustomLoop._native_tools() == []


@pytest.mark.asyncio
async def test_native_tools_passed_to_chat_stream(monkeypatch, _pet_db):
    """工具启用时完整 tools 数组透传给 chat_stream（不再是文本工具名清单）"""
    fake = _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch)
    loop = CustomLoop()
    await loop.run(e, "你好")
    tools_arg = e.client.calls[0].get("tools")
    assert tools_arg, "tools 数组应透传给 chat_stream"
    names = [t["function"]["name"] for t in tools_arg]
    assert "calc" in names
    # 完整 schema：function.parameters.properties 存在
    calc_tool = next(t for t in tools_arg if t["function"]["name"] == "calc")
    assert "expr" in calc_tool["function"]["parameters"]["properties"]
    # 文本清单始终注入（spark 等不支持原生 tool_calls 的模型靠它；支持原生的两边都能用）
    text_dump = "\n".join(m.content or "" for m in e.client.calls[0]["messages"])
    assert "【可用工具】" in text_dump
    assert fake.list_available_tools.called


@pytest.mark.asyncio
async def test_native_tool_call_roundtrip(monkeypatch, _pet_db):
    """原生 tool_calls 响应：执行工具 + role=tool 观察回填（带 tool_call_id）+ 继续思考"""
    _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch)
    e._client = _ToolCallsClient(outputs=["算好了，1加1等于2"])
    loop = CustomLoop()
    reply = await loop.run(e, "1+1等于几")
    assert reply == "算好了，1加1等于2"
    # 第二次调用（工具执行后的思考）应包含 role=tool 观察消息，且关联 tool_call_id
    second = e.client.calls[1]
    tool_msgs = [m for m in second["messages"] if getattr(m, "role", "") == "tool"]
    assert tool_msgs, "工具观察应以 role=tool 消息回填"
    assert tool_msgs[0].tool_call_id == "call_1"
    assert "calc" in tool_msgs[0].content and "2" in tool_msgs[0].content  # 观察内容包含工具结果
    # 回归：OpenAI 协议要求 role=tool 前必须有带 tool_calls 的 assistant 消息，
    # 否则下一次请求 400「Messages with role 'tool' must be a response to a
    # preceding message with 'tool_calls'」→ 桌宠页面收不到任何回复。
    roles = [getattr(m, "role", "") for m in second["messages"]]
    tool_idx = roles.index("tool")
    assert tool_idx > 0
    prev = second["messages"][tool_idx - 1]
    assert prev.role == "assistant" and prev.tool_calls
    assert prev.tool_calls[0].id == "call_1"


@pytest.mark.asyncio
async def test_native_tools_fallback_to_text_listing(monkeypatch, _pet_db):
    """无 schema 可用时降级文本协议：注入文本清单，模型仍可用 JSON 工具名格式"""
    monkeypatch.setattr(CustomLoop, "PET_TOOL_WHITELIST", CustomLoop.PET_TOOL_WHITELIST | {"noarg"})
    _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch)
    # 让 _native_tools 失败 → 降级
    # _tool_listing 内部也用 ToolManager；mock list_available_tools 抛错前的行为不可行，
    # 直接把 _native_tools 打桩为空
    monkeypatch.setattr(CustomLoop, "_native_tools", classmethod(lambda cls: []))
    e._client = _FakeClient(["你好呀"])
    loop = CustomLoop()
    await loop.run(e, "你好")
    text_dump = "\n".join(m.content or "" for m in e.client.calls[0]["messages"])
    assert "【可用工具】" in text_dump  # 降级后走文本清单


# ── 循环边界：轮数耗尽 / 空回复 / on_token ────────────────────────────────

@pytest.mark.asyncio
async def test_loop_rounds_exhausted_uses_last_text(monkeypatch, _pet_db):
    _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch, {"max_loop_rounds": 2})
    e._client = _FakeClient([
        '{"tool":"calc","params":{"expr":"1"}}',  # 第 1 轮：工具
        '{"tool":"calc","params":{"expr":"2"}}',  # 第 2 轮：工具（轮数耗尽）
    ])
    loop = CustomLoop()
    reply = await loop.run(e, "hi")
    assert reply == ""  # 无文本可兜底


@pytest.mark.asyncio
async def test_loop_rounds_exhausted_last_text_fallback(monkeypatch, _pet_db):
    monkeypatch.setattr(CustomLoop, "PET_TOOL_WHITELIST", CustomLoop.PET_TOOL_WHITELIST | {"noarg"})
    _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch, {"max_loop_rounds": 2})
    e._client = _FakeClient([
        '{"tool":"noarg"}',  # 工具（有观察）
        "最后一轮直接回答",  # 第 2 轮文本
    ])
    loop = CustomLoop()
    reply = await loop.run(e, "hi")
    assert reply == "最后一轮直接回答"


@pytest.mark.asyncio
async def test_empty_output_returns_empty(monkeypatch, _pet_db):
    """单轮空输出 → 本轮 reply 为空串（用 max_loop_rounds 限定，否则持续循环不终止）"""
    e = _engine(monkeypatch, {"min_think_interval": 0, "max_loop_rounds": 1})
    e._client = _FakeClient([""])
    loop = CustomLoop()
    assert await loop.run(e, "hi") == ""


# ── 空拍退避（参考 Cortico Heartbeat：连续空输出 → 间隔 2^n 指数增长，封顶 8） ──


def test_idle_backoff_mult_caps_at_8():
    """倍率映射（默认上限 8）：0→1, 1→2, 2→4, 3→8, 更大仍封顶 8"""
    assert [CustomLoop._idle_backoff_mult(n) for n in range(0, 6)] == [1, 2, 4, 8, 8, 8]


def test_idle_backoff_mult_cap_configurable():
    """退避上限可配置：cap=4 时 3 次空拍即封顶；cap=1 = 关闭退避"""
    assert [CustomLoop._idle_backoff_mult(n, cap=4) for n in range(0, 5)] == [1, 2, 4, 4, 4]
    assert CustomLoop._idle_backoff_mult(5, cap=1) == 1
    assert CustomLoop._idle_backoff_mult(5, cap=0.5) == 1


@pytest.mark.asyncio
async def test_consecutive_empty_output_keeps_loop_alive(monkeypatch, _pet_db):
    """连续单轮定时调用遇到空输出时累积空拍退避，有产出后立即复位。"""
    e = _engine(monkeypatch, {"min_think_interval": 0, "idle_backoff_max": 8})
    e._client = _FakeClient(["", "", "你好呀"])
    loop = CustomLoop()
    assert await loop.run(e, "", skip_initial_wait=True) == ""
    assert loop._empty_cycle_streak == 1
    assert loop._last_next_delay == 2.0
    assert await loop.run(e, "", skip_initial_wait=True) == ""
    assert loop._empty_cycle_streak == 2
    assert loop._last_next_delay == 4.0
    assert await loop.run(e, "", skip_initial_wait=True) == "你好呀"
    assert loop._empty_cycle_streak == 0
    assert loop._last_next_delay == 0.0
    assert len(e._client.calls) == 3


@pytest.mark.asyncio
async def test_empty_output_backs_off_exponentially(monkeypatch, _pet_db):
    """空轮次 → 下次定时延迟按 ×2/×4 指数增长；有产出轮次复位回基础间隔。"""
    e = _engine(monkeypatch, {"min_think_interval": 10, "idle_backoff_max": 8})
    e._client = _FakeClient(["", "", "文本A"])
    loop = CustomLoop()
    assert await loop.run(e, "", skip_initial_wait=True) == ""
    assert loop._last_next_delay == 20.0
    assert await loop.run(e, "", skip_initial_wait=True) == ""
    assert loop._last_next_delay == 40.0
    got = []
    assert await loop.run(e, "", on_message=got.append, skip_initial_wait=True) == "文本A"
    assert got == ["文本A"]
    assert loop._last_next_delay == 10.0


async def loop_run_reply(e, got):
    loop = CustomLoop()
    return await loop.run(e, "hi", on_message=lambda m: got.append(m))


@pytest.mark.asyncio
async def test_on_token_receives_full_reply(monkeypatch, _pet_db):
    e = _engine(monkeypatch)
    e._client = _FakeClient(["你好呀"])
    tokens = []
    loop = CustomLoop()
    reply = await loop.run(e, "hi", on_token=lambda t: tokens.append(t))
    assert reply == "你好呀"
    assert _strip_sentinel(tokens) == "你好呀"


# ── 流式粒度：文本逐片段转发 / 工具轮不转发 ──────────────────────────────

@pytest.mark.asyncio
async def test_on_token_streams_by_chunk(monkeypatch, _pet_db):
    """文本轮：on_token 收到与模型回调一致的多个片段，而非一次性整段"""
    e = _engine(monkeypatch)
    e._client = _FakeClient(["你好呀"])
    tokens = []
    loop = CustomLoop()
    reply = await loop.run(e, "hi", on_token=lambda t: tokens.append(t))
    assert reply == "你好呀"
    # 逐片段（FakeClient 逐字符回调 → 重放同粒度），非一次性
    assert len([t for t in tokens if t != ROUND_DONE]) >= 2
    assert _strip_sentinel(tokens) == "你好呀"


@pytest.mark.asyncio
async def test_on_token_streams_tool_round_json(monkeypatch, _pet_db):
    """工具轮：token 实时转发（JSON 片段可见），轮次以 ROUND_DONE 划界

    契约变更说明：原实现先在本地收集、判定为工具轮后**丢弃**片段，纯文本轮
    再逐片段重放；现改为与 DirectLoop 一致的实时转发 —— 边生成边显示，工具
    轮的 JSON 片段会短暂可见，下一轮续接同一气泡。前端凭 ROUND_DONE 判断
    轮次边界，而非凭「是否收到过 JSON」。
    """
    _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch)
    e._client = _FakeClient([
        '{"tool":"calc","params":{"expr":"1+1"}}',  # 工具轮
        "最终答案 2",
    ])
    tokens = []
    loop = CustomLoop()
    reply = await loop.run(e, "hi", on_token=lambda t: tokens.append(t))
    assert reply == "最终答案 2"
    # 最终回复本身正确（工具 JSON 不进 reply）
    assert _strip_sentinel(tokens).endswith("最终答案 2")
    # 工具轮的 JSON 片段确实透传给了前端（新契约）
    assert '{"tool"' in "".join(tokens)
    # 轮次边界以哨兵标记
    assert ROUND_DONE in tokens


# ── 思考过程透传 ──────────────────────────────────────────────────────────

class _ReasoningClient:
    """输出 reasoning 片段 + 正文文本的 client（仅第一轮有输出，后续空）"""

    def __init__(self, reasoning: str, text: str):
        self.reasoning, self.text = reasoning, text
        self._done = False

    async def chat_stream(self, messages=None, max_tokens=None, on_token=None, on_reasoning=None, **kw):
        if on_reasoning and not self._done:
            on_reasoning(self.reasoning)
        if self._done:
            return SimpleNamespace(message=SimpleNamespace(content=""))
        self._done = True
        for ch in self.text:
            if on_token:
                on_token(ch)
        return SimpleNamespace(message=SimpleNamespace(content=self.text))


@pytest.mark.asyncio
async def test_on_reasoning_forwarded(monkeypatch, _pet_db):
    """思考过程逐段回调给 on_reasoning，正文仍逐段给 on_token"""
    e = _engine(monkeypatch)
    e._client = _ReasoningClient("先判断一下再回答", "答案")
    got_reason = []
    got_tokens = []
    loop = CustomLoop()
    reply = await loop.run(e, "hi", on_token=lambda t: got_tokens.append(t), on_reasoning=lambda r: got_reason.append(r))
    assert reply == "答案"
    assert "".join(got_reason) == "先判断一下再回答"
    assert _strip_sentinel(got_tokens) == "答案"


# ── 持续思考循环（用户设计：每次思考之后再次思考） ──────────────────────

@pytest.mark.asyncio
async def test_continuous_loop_keeps_thinking_after_text(monkeypatch, _pet_db):
    """单轮执行设计：每次 run() 只跑一轮并立即返回，由外层定时依次触发后续轮次。"""
    e = _engine(monkeypatch)
    e._client = _FakeClient(["第一轮", "第二轮", "第三轮"])
    got_msgs = []
    loop = CustomLoop()
    r1 = await loop.run(e, "hi", on_message=got_msgs.append, skip_initial_wait=True)
    r2 = await loop.run(e, "", on_message=got_msgs.append, skip_initial_wait=True)
    r3 = await loop.run(e, "", on_message=got_msgs.append, skip_initial_wait=True)
    assert [r1, r2, r3] == ["第一轮", "第二轮", "第三轮"]
    assert got_msgs == ["第一轮", "第二轮", "第三轮"]


@pytest.mark.asyncio
async def test_continuous_loop_rounds_cap(monkeypatch, _pet_db):
    """单次 run() 始终只执行一轮（不再用 while 循环多轮连续消费）。"""
    e = _engine(monkeypatch, {"max_loop_rounds": 0})
    e._client = _FakeClient(["a", "b", "c", "d"])
    got = []
    loop = CustomLoop()
    reply = await loop.run(e, "hi", on_message=got.append)
    assert got == ["a"]
    assert reply == "a"
    assert len(e._client.calls) == 1


@pytest.mark.asyncio
async def test_interval_applies_between_rounds(monkeypatch, _pet_db):
    """间隔从前一次思考结束时刻起算：连续两次 run() 之间至少间隔 min_think_interval"""
    e = _engine(monkeypatch, {"min_think_interval": 0.3})
    e._client = _FakeClient(["r1", "r2"])
    loop = CustomLoop()
    t0 = time.time()
    await loop.run(e, "hi")
    await loop.run(e, "")
    assert time.time() - t0 >= 0.25


@pytest.mark.asyncio
async def test_interval_measured_from_round_end(monkeypatch, _pet_db):
    """单轮耗时超过间隔时仍须留出完整静默间隔

    回归：旧实现从「上轮开始」起算，单轮耗时 > 间隔时等待恒为 0，
    桌宠表现为不停思考，min_think_interval 形同失效。
    """
    e = _engine(monkeypatch, {"min_think_interval": 0.3})
    slow = _SlowClient(["r1", "r2"], latency=0.4)
    e._client = slow
    loop = CustomLoop()
    await loop.run(e, "hi")
    await loop.run(e, "")
    assert len(slow.spans) == 2
    quiet_gap = slow.spans[1][0] - slow.spans[0][1]
    assert quiet_gap >= 0.25, f"两轮之间只静默了 {quiet_gap:.2f}s，未按间隔等待"


@pytest.mark.asyncio
async def test_continuous_loop_tool_then_text_keeps_going(monkeypatch, _pet_db):
    """单轮内完成 tool→observe→text 后结束本次 run()，由下一次定时调用继续下一轮。"""
    e = _engine(monkeypatch)
    _patch_tool_manager(monkeypatch, results={"calc": "42"})
    e._client = _FakeClient(['{"tool": "calc", "params": {"expr": "1+1"}}', "结果是 42", "还需要别的吗"])
    got = []
    flags = []

    def on_message(m, is_tool=False):
        got.append(m)
        flags.append(is_tool)

    loop = CustomLoop()
    reply = await loop.run(e, "算一下", on_message=on_message)
    assert got == ["[calc 结果] 42", "结果是 42"]
    assert flags == [True, False]
    assert reply == "结果是 42"
    # 下一次定时启动再产出下一轮
    reply2 = await loop.run(e, "", on_message=on_message, skip_initial_wait=True)
    assert reply2 == "还需要别的吗"
    assert got == ["[calc 结果] 42", "结果是 42", "还需要别的吗"]


# ── DirectLoop（默认直答循环：流式 kwargs / 思考过程 / 持久化） ──────────

class _FakeBothClient(_FakeClient):
    """同时支持 chat（非流式）与 chat_stream（流式）"""

    async def chat(self, messages=None, **kw):
        content = self.outputs.pop(0) if self.outputs else ""
        return SimpleNamespace(message=SimpleNamespace(content=content))


@pytest.mark.asyncio
async def test_direct_loop_streaming_accepts_engine_kwargs(monkeypatch, _pet_db):
    """流式对话：engine._stream_task 会传 on_token/on_reasoning/on_message，
    DirectLoop 必须接受这些 kwargs（回归：签名缺失 → TypeError → 流式必失败）"""
    from modules.desktop_pet.react_loop import DirectLoop
    e = _engine(monkeypatch)
    e._client = _FakeClient(["你好呀"])
    got_tokens, got_msgs = [], []
    loop = DirectLoop()
    reply = await loop.run(
        e, "hi",
        on_token=lambda t: got_tokens.append(t),
        on_reasoning=lambda r: None,
        on_message=lambda m: got_msgs.append(m),
    )
    assert reply == "你好呀"
    assert "".join(got_tokens) == "你好呀"
    assert got_msgs == ["你好呀"]


@pytest.mark.asyncio
async def test_direct_loop_streaming_forwards_reasoning(monkeypatch, _pet_db):
    """思考过程逐段回调给 on_reasoning（与 CustomLoop 一致，前端 thinking 帧来源）"""
    from modules.desktop_pet.react_loop import DirectLoop
    e = _engine(monkeypatch)
    e._client = _ReasoningClient("先想一想", "答案")
    got_reason, got_msgs = [], []
    loop = DirectLoop()
    reply = await loop.run(
        e, "hi",
        on_token=lambda t: None,
        on_reasoning=lambda r: got_reason.append(r),
        on_message=lambda m: got_msgs.append(m),
    )
    assert reply == "答案"
    assert "".join(got_reason) == "先想一想"
    assert got_msgs == ["答案"]


@pytest.mark.asyncio
async def test_direct_loop_engine_chat_saves_once(monkeypatch, _pet_db):
    """非流式 engine.chat 路径：历史只落一次 user+assistant
    （DirectLoop.run 不再自己 save_pair，避免与 engine.chat 双重落库）"""
    import modules.desktop_pet.store as store_mod
    store_mod.PetStore.get_instance().update_config({"loop_type": "direct"})
    from modules.desktop_pet.react_loop import DirectLoop
    e = _engine(monkeypatch)
    e._loop = DirectLoop()
    e._client = _FakeBothClient(["回复"])
    reply = await e.chat("问")
    assert reply == "回复"
    hist = _pet_db.get_history(limit=10)
    assert [m["content"] for m in hist] == ["问", "回复"]


# ── DirectLoop 持续思考（连续对话模式：rounds>0 时每轮直接流式产出） ──

@pytest.mark.asyncio
async def test_direct_loop_rounds_positive_streams_and_reports_each_round(monkeypatch, _pet_db):
    """direct + max_loop_rounds>0（连续对话模式）：不预生成完整文本再回放，
    token 逐个实时回调，每轮文本产出即经 on_message 上报（落库 + 前端轮次推进）"""
    from modules.desktop_pet.react_loop import DirectLoop
    import modules.desktop_pet.store as store_mod
    store_mod.PetStore.get_instance().update_config({"loop_type": "direct", "max_loop_rounds": 1})
    e = _engine(monkeypatch)
    e._client = _FakeClient(["你好呀"])
    got_tokens, got_msgs = [], []
    loop = DirectLoop()
    reply = await loop.run(
        e, "hi",
        on_token=lambda t: got_tokens.append(t),
        on_reasoning=lambda r: None,
        on_message=lambda m: got_msgs.append(m),
    )
    assert reply == "你好呀"
    assert "".join(got_tokens) == "你好呀"
    assert got_msgs == ["你好呀"]



# ── 覆盖补全：分支 / 兜底路径 ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_direct_loop_tools_enabled_without_listing(monkeypatch, _pet_db):
    """tools_enabled 但工具清单为空（工具库不可用）→ 不注入清单，仍能直答"""
    import modules.desktop_pet.store as store_mod
    store_mod.PetStore.get_instance().update_config({"loop_type": "direct", "tools_enabled": True})
    import importlib
    tm_mod = importlib.import_module("infra.tool_manager.tool_manager")
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: (_ for _ in ()).throw(RuntimeError("no tools")))
    from modules.desktop_pet.react_loop import DirectLoop
    e = _engine(monkeypatch)
    e._client = _FakeClient(["直答"])
    reply = await DirectLoop().run(e, "hi")
    assert reply == "直答"
    dump = "\n".join(m.content or "" for m in e.client.calls[0]["messages"])
    assert "【可用工具】" not in dump


@pytest.mark.asyncio
async def test_custom_loop_tools_enabled_without_listing(monkeypatch, _pet_db):
    """CustomLoop 同样：清单为空时跳过注入（原生 tools 数组此时也为空）"""
    import importlib
    tm_mod = importlib.import_module("infra.tool_manager.tool_manager")
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: (_ for _ in ()).throw(RuntimeError("no tools")))
    e = _engine(monkeypatch)
    e._client = _FakeClient(["静"])
    assert await CustomLoop().run(e, "hi") == "静"
    dump = "\n".join(m.content or "" for m in e.client.calls[0]["messages"])
    assert "【可用工具】" not in dump
    assert e.client.calls[0].get("tools") in (None, [])


@pytest.mark.asyncio
async def test_react_cycle_stops_when_context_overflows(monkeypatch, _pet_db):
    """ReAct 内（第 2 步起）上下文超 8k → 结束本轮，不再发起下一次模型调用"""
    _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch)
    e._client = _ToolCallsClient(outputs=[])
    loop = CustomLoop()
    from infra.model.base_model import ChatMessage
    big = [ChatMessage(role="user", content="x" * 25000)]
    reply = await loop._react_cycle(e, big, 512, [], True, None, None, None)
    assert reply == ""
    assert len(e.client.calls) == 1  # 第一次工具轮后即因超预算退出


@pytest.mark.asyncio
async def test_run_breaks_when_initial_context_overflows(monkeypatch, _pet_db):
    """首轮上下文已超预算 → run 直接返回空串（不调用模型）"""
    from infra.model.base_model import ChatMessage
    e = _engine(monkeypatch)
    e._client = _FakeClient(["不该被调用"])
    monkeypatch.setattr(PetEngine, "build_messages",
                        lambda self, *a, **k: [ChatMessage(role="user", content="x" * 21000)])
    assert await CustomLoop().run(e, "hi") == ""
    assert e.client.calls == []


@pytest.mark.asyncio
async def test_run_tolerates_garbage_backoff_config(monkeypatch, _pet_db):
    """idle_backoff_max 配置成非数字 → 回退默认上限，循环不崩"""
    e = _engine(monkeypatch, {"idle_backoff_max": "lots", "max_loop_rounds": 1})
    e._client = _FakeClient(["好"])
    assert await CustomLoop().run(e, "hi") == "好"


@pytest.mark.asyncio
async def test_think_injects_observation_when_missing(monkeypatch, _pet_db):
    """obs 存在但最近消息里既无 role=tool 也无【工具观察】→ 补一条文本观察"""
    e = _engine(monkeypatch)
    e._client = _FakeClient(["好的"])
    from infra.model.base_model import ChatMessage
    msgs = [ChatMessage(role="user", content="hi")]
    out = await CustomLoop()._think(e, msgs, 512, 1, "工具结果 42")
    assert out["text"] == "好的"
    sent = "\n".join(m.content or "" for m in e.client.calls[0]["messages"])
    assert "【工具观察】工具结果 42" in sent


@pytest.mark.asyncio
async def test_native_tool_call_with_invalid_arguments_defaults_empty_params(monkeypatch, _pet_db):
    """参数不是合法 JSON → params 记空 dict，assistant(tool_calls) 仍回填（协议要求）"""
    _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch)
    e._client = _ToolCallsClient(arguments="{not json", outputs=["算完了"])
    reply = await CustomLoop().run(e, "算一下")
    assert reply == "算完了"
    roles = [getattr(m, "role", "") for m in e.client.calls[1]["messages"]]
    assert "tool" in roles
    prev = e.client.calls[1]["messages"][roles.index("tool") - 1]
    assert prev.role == "assistant" and prev.tool_calls[0].id == "call_1"


@pytest.mark.asyncio
async def test_native_tool_call_without_arguments_key(monkeypatch, _pet_db):
    """arguments 为空（无参工具）→ params {}，仍按原生协议执行"""
    _patch_tool_manager(monkeypatch)
    e = _engine(monkeypatch)
    e._client = _ToolCallsClient(tool_name="noarg", arguments="", outputs=["好了"])
    assert await CustomLoop().run(e, "跑一下") == "好了"


@pytest.mark.asyncio
async def test_run_tool_uses_listed_info_when_template_missing(monkeypatch, _pet_db):
    """get_tool_info 返回 None 但 list_available_tools 里有该工具 → 用清单里的 schema"""
    import importlib
    tm_mod = importlib.import_module("infra.tool_manager.tool_manager")
    fake = MagicMock()
    fake.get_tool_info.return_value = None
    fake.list_available_tools.return_value = {"calc": {"name": "calc", "description": "d", "params": {}}}
    fake.call_tool = AsyncMock(return_value={"success": True, "result": "2"})
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: fake)
    out = await CustomLoop()._run_tool(_engine(monkeypatch), "calc", {})
    assert "2" in out and "失败" not in out


@pytest.mark.asyncio
async def test_run_tool_reports_unknown_tool(monkeypatch, _pet_db):
    """工具既无模板也不在可用清单 → 明确告知模型工具不存在"""
    import importlib
    tm_mod = importlib.import_module("infra.tool_manager.tool_manager")
    fake = MagicMock()
    fake.get_tool_info.return_value = None
    fake.list_available_tools.return_value = {}
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: fake)
    out = await CustomLoop()._run_tool(_engine(monkeypatch), "ghost", {})
    assert "不存在" in out


@pytest.mark.asyncio
async def test_run_tool_swallows_execution_errors(monkeypatch, _pet_db):
    """工具执行抛异常 → 变成观察文本，不让循环崩掉"""
    import importlib
    tm_mod = importlib.import_module("infra.tool_manager.tool_manager")
    fake = MagicMock()
    fake.get_tool_info.return_value = {"params": {}}
    fake.call_tool = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: fake)
    out = await CustomLoop()._run_tool(_engine(monkeypatch), "calc", {})
    assert "执行失败" in out and "boom" in out


@pytest.mark.asyncio
async def test_run_tool_memory_manage_injects_pet_scope(monkeypatch, _pet_db):
    """桌宠调 memory_manage：自动注入 scope=pet，可选参数补空值避免被误判为缺失"""
    import importlib
    tm_mod = importlib.import_module("infra.tool_manager.tool_manager")
    fake = MagicMock()
    fake.get_tool_info.return_value = {
        "params": {"action": "必填", "scope": "可选", "fact": "可选", "node_label": "可选"}
    }
    fake.call_tool = AsyncMock(return_value={"success": True, "result": "ok"})
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: fake)
    await CustomLoop()._run_tool(
        _engine(monkeypatch), "memory_manage", {"action": "remember", "fact": "记住这件事"}
    )
    sent = fake.call_tool.await_args.args[1]
    assert sent["action"] == "remember" and sent["fact"] == "记住这件事"
    assert sent["scope"] == "pet"
    assert sent["node_label"] == ""


def test_fmt_result_handles_plain_and_failed_results():
    assert CustomLoop._fmt_result("calc", "纯文本") == "[calc 结果] 纯文本"
    assert "失败：boom" in CustomLoop._fmt_result("calc", {"success": False, "error": "boom"})

    class _Exploding(dict):
        def get(self, *a, **k):
            raise RuntimeError("bad dict")

        def __str__(self):
            return "exploded"

    # 取值本身炸了 → 退回 str(result)，不能让观察构造把循环带崩
    assert CustomLoop._fmt_result("calc", _Exploding()) == "[calc 结果] exploded"


def test_tool_listing_failure_returns_empty(monkeypatch):
    import importlib
    tm_mod = importlib.import_module("infra.tool_manager.tool_manager")
    monkeypatch.setattr(tm_mod, "ToolManager", lambda: (_ for _ in ()).throw(RuntimeError("no tools")))
    assert CustomLoop._tool_listing() == ""


def test_parse_tool_call_with_invalid_json_body():
    """命中工具 JSON 但正文不是合法 JSON → params 留空，仍识别为工具调用"""
    out = CustomLoop()._parse_tool_call('{"tool":"calc","params":{invalid}}')
    assert out["tool"] == "calc"
    assert out["params"] == {}


def test_register_loop_adds_to_registry():
    from modules.desktop_pet.react_loop import PetReactLoop, register_loop

    class _Custom(PetReactLoop):
        name = "test_custom_loop_xyz"

        async def run(self, engine, text, on_token=None, extra_system=""):
            return "x"

    assert register_loop(_Custom) is _Custom
    assert isinstance(build_react_loop("test_custom_loop_xyz"), _Custom)


def test_build_react_loop_falls_back_when_init_raises():
    from modules.desktop_pet.react_loop import DirectLoop, PetReactLoop, register_loop

    class _Broken(PetReactLoop):
        name = "test_broken_loop_xyz"

        def __init__(self):
            raise RuntimeError("init boom")

        async def run(self, engine, text, on_token=None, extra_system=""):
            return ""

    register_loop(_Broken)
    assert isinstance(build_react_loop("test_broken_loop_xyz"), DirectLoop)


async def test_pet_sleep_tool_adds_extra_sleep_on_top_of_base_interval(monkeypatch):
    """桌宠调用 sleep 工具可在用户设定的基础 min_think_interval 之上叠加额外睡眠秒数，并在下一轮消费后清零"""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    loop = CustomLoop()
    obs = await loop._run_tool(MagicMock(), "sleep", {"seconds": 25, "reason": "用户正在写代码"})
    assert "额外休眠 25 秒" in obs
    assert loop._extra_sleep == 25.0

    # 边界保护：超上限封顶，负数归零，缺参提示
    missing_obs = await loop._run_tool(MagicMock(), "sleep", {})
    assert "需要参数：seconds" in missing_obs
    bad_obs = await loop._run_tool(MagicMock(), "sleep", {"seconds": "abc"})
    assert "必须是数字" in bad_obs

    # 验证 run() 中等待时长 = min_think_interval + extra_sleep，且消费一次后复位
    loop2 = CustomLoop()
    slept = []

    async def fake_sleep(sec):
        slept.append(sec)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(CustomLoop, "_native_tools", classmethod(lambda cls: []))
    monkeypatch.setattr(CustomLoop, "_tool_listing", classmethod(lambda cls: ""))

    engine = MagicMock()
    engine.config = {
        "min_think_interval": 10.0,
        "idle_backoff_max": 1,
        "tools_enabled": True,
        "max_loop_rounds": 3,
        "max_output_tokens": 128,
    }
    engine.build_context = AsyncMock(return_value="")
    engine.build_messages = MagicMock(return_value=[])

    # 第1轮调用 sleep(15) 并回复；_last_next_delay 应为 10 + 15 = 25s，且消费后清零；
    # 第2轮立即调用时冷却等待 ~25s，结束后 _last_next_delay 恢复为 10s；第3轮冷却等待 ~10s
    calls = {"n": 0}
    async def fake_react_cycle(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            await loop2._run_tool(engine, "sleep", {"seconds": 15})
            return "我去歇一会儿"
        if calls["n"] == 2:
            return "回来看看你"
        return "继续陪着你"

    monkeypatch.setattr(loop2, "_react_cycle", fake_react_cycle)
    await loop2.run(engine, "")
    assert loop2._last_next_delay == 25.0
    assert loop2._extra_sleep == 0.0
    await loop2.run(engine, "")
    assert loop2._last_next_delay == 10.0
    await loop2.run(engine, "")
    assert len(slept) == 2
    assert 24.0 <= slept[0] <= 25.5   # 基础 10s + 自主额外 15s
    assert 9.0 <= slept[1] <= 10.5    # 额外休眠已清零，仅基础 10s


@pytest.mark.asyncio
async def test_optional_params_not_rejected_and_evolve_self_persists(monkeypatch, _pet_db, tmp_path):
    """可选参数不再误判为必填；evolve_self 安全追加人设与写入前端可见记忆本。"""
    import infra.tool_manager.tools  # noqa: F401
    from modules.desktop_pet.store import PetStore

    # 1) 真实工具签名：git_status / list_windows 全部参数均有默认值，空参数不得被误拒
    assert CustomLoop._required_params("git_status", {"workdir": "可选，目录"}) == []
    assert CustomLoop._required_params("list_windows", {"only_active": {"type": "boolean", "description": "可选"}}) == []
    # 真正必填参数（如 web_fetch.url）仍被识别
    assert "url" in CustomLoop._required_params("web_fetch", {"url": "网页链接", "max_chars": "可选"})

    # 2) evolve_self: add_habit / add_fact 写入 SkydivePetMemory 且自动去重
    from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory
    isolated_mem = SkydivePetMemory(runs_dir=tmp_path / "skydive_runs")
    monkeypatch.setattr(SkydivePetMemory, "get_instance", classmethod(lambda cls: isolated_mem))
    loop = CustomLoop()
    e = _engine(monkeypatch)
    r1 = await loop._run_tool(e, "evolve_self", {"action": "add_habit", "content": "深夜写代码时先安静观察"})
    assert "已记入桌宠 Skydive 记忆本" in r1
    r1_dup = await loop._run_tool(e, "evolve_self", {"action": "add_habit", "content": "深夜写代码时先安静观察"})
    assert "已存在" in r1_dup

    pid_cur = PetStore.get_instance().get_active_persona_id()
    mems = isolated_mem.list_facts(persona_id=pid_cur, limit=20)
    assert len(mems) == 1
    assert "【习惯】深夜写代码时先安静观察" in mems[0]["text"]

    # 3) evolve_self: append_persona 安全追加到当前人设，不覆盖主人原始人设
    pid = PetStore.get_instance().get_active_persona_id()
    orig_prompt = PetStore.get_instance().get_persona(pid)["prompt"]
    r2 = await loop._run_tool(e, "evolve_self", {"action": "append_persona", "content": "喜欢在查完文档后汇报要点"})
    assert "已安全追加到当前人设" in r2
    updated_prompt = PetStore.get_instance().get_persona(pid)["prompt"]
    assert updated_prompt.startswith(orig_prompt.rstrip())
    assert "【自主成长与习惯】" in updated_prompt
    assert "喜欢在查完文档后汇报要点" in updated_prompt
    # 同步到 pet_config.persona（下一轮 build_messages 立即生效）
    assert "喜欢在查完文档后汇报要点" in PetStore.get_instance().get_config()["persona"]


@pytest.mark.asyncio
async def test_react_cycle_executes_multiple_parallel_tool_calls(monkeypatch, _pet_db):
    """模型单轮返回多个原生 tool_calls 时，应全部顺序执行并回填对应 tool_call_id。"""
    from infra.model.base_model import ChatMessage, ChatResponse, ToolCall

    executed = []

    class _MultiToolClient:
        def __init__(self):
            self.calls = []
            self._turn = 0

        async def chat_stream(self, messages, max_tokens=512, on_token=None, on_reasoning=None, tools=None, **kw):
            self.calls.append(list(messages))
            self._turn += 1
            if self._turn == 1:
                return ChatResponse(
                    message=ChatMessage(
                        role="assistant",
                        content="",
                        tool_calls=[
                            ToolCall(id="tc_1", name="list_directory", arguments='{"path": "/a"}'),
                            ToolCall(id="tc_2", name="list_directory", arguments='{"path": "/b"}'),
                        ],
                    )
                )
            return ChatResponse(message=ChatMessage(role="assistant", content="两个目录都看完了"))

    e = _engine(monkeypatch)
    e._client = _MultiToolClient()
    loop = CustomLoop()

    async def _fake_run_tool(engine, name, params, max_chars=800):
        executed.append((name, params))
        return f"ok:{params.get('path')}"

    monkeypatch.setattr(loop, "_run_tool", _fake_run_tool)
    msgs = [ChatMessage(role="user", content="看两个目录")]
    reply = await loop._react_cycle(
        e, msgs, 512, [], True, None, None, None, allowed_tools={"list_directory"}
    )
    assert reply == "两个目录都看完了"
    assert executed == [("list_directory", {"path": "/a"}), ("list_directory", {"path": "/b"})]
    tool_msgs = [m for m in msgs if m.role == "tool"]
    assert [m.tool_call_id for m in tool_msgs] == ["tc_1", "tc_2"]


@pytest.mark.asyncio
async def test_sleep_emits_sleep_sentinel_before_and_after_wait(monkeypatch, _pet_db):
    """轮间等待/休眠前后应通过 on_token 发出 \\x00SLEEP\\x00 状态标记，供前端隐藏思考中提示。"""
    import json
    from infra.model.base_model import ChatMessage, ChatResponse

    e = _engine(monkeypatch, {"max_loop_rounds": 2, "min_think_interval": 10})
    calls = {"n": 0}

    class _TwoRoundClient:
        async def chat_stream(self, messages, max_tokens=512, on_token=None, on_reasoning=None, tools=None, **kw):
            calls["n"] += 1
            text = f"第{calls['n']}轮"
            if on_token:
                on_token(text)
            return ChatResponse(message=ChatMessage(role="assistant", content=text))

    e._client = _TwoRoundClient()
    monkeypatch.setattr(
        "modules.desktop_pet.react_loop.asyncio.sleep",
        lambda *_a, **_kw: _noop_coro(),
    )

    tokens = []
    loop = CustomLoop()
    loop._last_think_end = 9e18  # 强制触发 wait > 0
    await loop.run(
        e, "",
        on_token=tokens.append,
    )
    sleep_frames = [
        json.loads(t[len("\x00SLEEP\x00"):])
        for t in tokens
        if isinstance(t, str) and t.startswith("\x00SLEEP\x00")
    ]
    assert len(sleep_frames) == 2
    assert [f["sleeping"] for f in sleep_frames] == [True, False]
    assert sleep_frames[1] == {"sleeping": False, "seconds": 0}


@pytest.mark.asyncio
async def test_exploration_tool_runtime_blocked_when_switch_off(monkeypatch, _pet_db):
    """自主探索关闭时，探索工具在运行期被拦截。"""
    e = _engine(monkeypatch, {"self_exploration_enabled": False})
    out = await CustomLoop()._run_tool(e, "web_search", {"query": "隐私"})
    assert "自主探索已关闭" in out


@pytest.mark.asyncio
async def test_self_exploration_toggle_takes_effect_on_next_timed_cycle(monkeypatch, _pet_db):
    """单轮 + 定时再启动后，切换 self_exploration_enabled 在下一轮立即生效，不再残留旧配置。"""
    e = _engine(monkeypatch, {"self_exploration_enabled": False})
    e._client = _FakeClient(["第一轮", "第二轮"])
    loop = CustomLoop()

    await loop.run(e, "", skip_initial_wait=True)
    assert "web_search" not in CustomLoop._run_allowed_tools

    _pet_db.update_config({"self_exploration_enabled": True})
    await loop.run(e, "", skip_initial_wait=True)
    assert "web_search" in CustomLoop._run_allowed_tools


@pytest.mark.asyncio
async def test_user_message_interrupts_pet_sleep_immediately(monkeypatch, _pet_db):
    """桌宠调用 sleep(300) 进入长休眠后，用户发消息必须立刻打断，不能被 300s 延迟阻塞。"""
    e = _engine(monkeypatch, {"min_think_interval": 0, "max_loop_rounds": 0})
    loop = CustomLoop()
    await loop._run_tool(e, "sleep", {"seconds": 300, "reason": "主人专注工作中"})
    loop.compute_next_delay(e.config, consume_extra_sleep=True)
    loop._last_think_end = time.time()
    assert loop._last_next_delay == 300.0

    e._client = _FakeClient(["醒来啦！"])
    t0 = time.monotonic()
    reply = await loop.run(e, "在吗")
    elapsed = time.monotonic() - t0
    assert reply == "醒来啦！"
    assert elapsed < 1.0
    assert loop._extra_sleep == 0.0
    assert loop._last_next_delay == 0.0


async def _noop_coro():
    return None

