"""PetEngine 测试（独立页面形态）：配置、独立存储、ReAct 循环、消息构建"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from config.settings import settings
from modules.desktop_pet.pet_engine import PetEngine


@pytest.fixture(autouse=True)
def _pet_enabled(monkeypatch):
    """把总开关钉成「开」：chat()/stream_chat() 先看 settings.DESKTOP_PET_ENABLED，
    而真实 `~/.cortex/settings.json` 里用户可能关着 → 测试结果随本机配置漂移（§20）。
    要测关闭分支的用例自己再 monkeypatch 一次即可。
    """
    monkeypatch.setattr(settings, "DESKTOP_PET_ENABLED", True)


@pytest.fixture(autouse=True)
def pet_db(tmp_path, monkeypatch):
    """隔离桌宠独立存储：显式构造测试库并注入单例"""
    import modules.desktop_pet.store as store_mod
    store = store_mod.PetStore(str(tmp_path / "pet_test.db"))
    monkeypatch.setattr(store_mod.PetStore, "_instance", store)
    yield store
    store_mod.PetStore._instance = None


def _engine():
    pe = PetEngine.__new__(PetEngine)
    pe._client = None
    pe._client_cfg = None
    pe._event_bus = None
    pe._sub_id = ""
    pe._running = False
    pe._reply_listeners = []
    pe._perception_sub_ids = []  # 感知事件订阅（start/stop 用）
    pe.last_reply = None
    pe._loop = None
    return pe


def _real_client():
    from infra.model.large_model_client import LargeModelClient
    return LargeModelClient(api_key="t", api_url="http://localhost:1/v1")


def test_enabled_property(monkeypatch):
    pe = _engine()
    monkeypatch.setattr(settings, "DESKTOP_PET_ENABLED", True)
    assert pe.enabled is True
    monkeypatch.setattr(settings, "DESKTOP_PET_ENABLED", False)
    assert pe.enabled is False


def test_config_from_store(pet_db):
    """config 从独立 PetStore 读取（默认人设 + direct 循环）"""
    pe = _engine()
    cfg = pe.config
    assert cfg["loop_type"] == "direct"
    assert "桌宠" in cfg["persona"]
    # 更新配置后立即可见
    pet_db.update_config({"persona": "自定义人设", "api_url": "http://p/v1"})
    assert pe.config["persona"] == "自定义人设"
    assert pe.config["api_url"] == "http://p/v1"


def test_voice_enabled_config_roundtrip(pet_db):
    """语音播放开关：默认关，开启后持久化并回读为 bool"""
    assert not pet_db.get_config()["voice_enabled"]
    pet_db.update_config({"voice_enabled": True})
    assert pet_db.get_config()["voice_enabled"] is True
    # 重复写 False → 关闭
    pet_db.update_config({"voice_enabled": False})
    assert not pet_db.get_config()["voice_enabled"]


def test_idle_backoff_max_config_roundtrip(pet_db):
    """空拍退避上限：默认 8，可修改；下限 1（关闭退避），非法值回退默认"""
    cfg = pet_db.get_config()
    assert cfg["idle_backoff_max"] == 8.0
    pet_db.update_config({"idle_backoff_max": 32})
    assert pet_db.get_config()["idle_backoff_max"] == 32.0
    # 低于 1 → 钉在 1（关闭退避）
    pet_db.update_config({"idle_backoff_max": 0.5})
    assert pet_db.get_config()["idle_backoff_max"] == 1.0
    # 非法值 → 回退默认 8
    pet_db.update_config({"idle_backoff_max": "abc"})
    assert pet_db.get_config()["idle_backoff_max"] == 8.0


def test_build_messages(pet_db, monkeypatch):
    """独立历史注入 + 配置人设 + 用户消息"""
    pe = _engine()
    pe._client = _real_client()
    pet_db.add_history("user", "旧消息")
    pet_db.add_history("assistant", "旧回复")
    msgs = pe.build_messages("你好")
    assert msgs[0].role == "system"
    assert "桌宠" in msgs[0].content
    assert any(m.role == "user" and m.content == "旧消息" for m in msgs)
    assert msgs[-1].role == "user"
    assert msgs[-1].content == "你好"


def test_build_messages_tells_model_screenshot_is_automatic(pet_db):
    """系统自动附图，提示词要明确不是用户特意发送的，避免每次提及。"""
    pet_db.update_config({"self_exploration_enabled": True})
    pe = _engine()
    pe._client = _real_client()
    msgs = pe.build_messages("你好")
    system = msgs[0].content
    assert "自动截取当前屏幕" in system
    assert "不是用户特意发送的截图" in system
    assert "不要每次回复都特地提及截图" in system


def test_build_messages_forbids_inner_monologue_in_body(pet_db):
    """正文只写说出口的话，不能把「（内心：…）」画外音塞进气泡。"""
    pe = _engine()
    pe._client = _real_client()
    system = pe.build_messages("你好")[0].content
    assert "正文只写要对主人说的话" in system
    assert "不要写内心独白" in system
    assert "（内心：" not in system


def test_build_messages_auto_mode_forbids_inner_monologue(pet_db):
    """主动思考只允许用 <say> 搭话或保持沉默，不能输出正文独白。"""
    pet_db.update_config({"self_exploration_enabled": True})
    pe = _engine()
    pe._client = _real_client()
    last = pe.build_messages("")[-1].content
    assert "不要输出内心独白" in last
    assert "去看看用户的电脑都有什么东西" in last
    assert "探索搜索自己喜欢的东西" in last
    assert "心里嘀咕" not in last


def test_build_messages_disables_exploration_by_default(pet_db):
    """自主探索默认关闭：不提示看屏幕/翻文件/搜索，并明确隐私边界。"""
    pe = _engine()
    pe._client = _real_client()
    msgs = pe.build_messages("")
    system = msgs[0].content
    last = msgs[-1].content
    assert "自主探索已关闭" in system
    assert "不要主动查看屏幕" in system
    assert "关于屏幕截图" not in system
    assert "去看看用户的电脑都有什么东西" not in last
    assert "探索搜索自己喜欢的东西" not in last
    assert "不要主动查看屏幕、文件或搜索" in last


def test_build_messages_persona_override(pet_db):
    """配置化人设覆盖默认人设"""
    pet_db.update_config({"persona": "你是高冷桌宠"})
    pe = _engine()
    pe._client = _real_client()
    msgs = pe.build_messages("嗨")
    assert "高冷桌宠" in msgs[0].content
    assert "桌宠" not in msgs[0].content.replace("高冷桌宠", "")


def test_build_messages_extra_system(pet_db):
    """空历史 + extra_system 注入"""
    pe = _engine()
    pe._client = _real_client()
    msgs = pe.build_messages("嗨", extra_system="当前心情很好")
    assert "当前心情很好" in msgs[0].content
    assert msgs[-1].content == "嗨"


def test_loop_property(pet_db):
    """loop 按配置实例化；direct 为默认直答实现"""
    pe = _engine()
    loop = pe.loop
    assert loop is not None
    assert getattr(loop, "name", "") == "direct"
    # 同一类型复用实例
    assert pe.loop is loop
    # 切换类型 → 重建
    pet_db.update_config({"loop_type": "custom"})
    pe._loop = None
    assert pe.loop is not None


def test_build_client_falls_back_to_global(monkeypatch, pet_db):
    """PetConfig 未配 API → client 回退全局 settings"""
    from modules.desktop_pet.pet_engine import PetEngine
    pe = PetEngine.__new__(PetEngine)
    pe._client = None
    pe._client_cfg = None
    pe._event_bus = None
    pe._sub_id = ""
    pe._running = False
    pe._reply_listeners = []
    pe._perception_sub_ids = []  # 感知事件订阅（start/stop 用）
    pe.last_reply = None
    pe._loop = None
    monkeypatch.setattr(settings, "LARGE_MODEL_API_URL", "http://global/v1")
    monkeypatch.setattr(settings, "LARGE_MODEL_API_KEY", "global-key")
    c = pe.client
    assert c is not None
    # 未配置时 api_url 为空 → client 内部回退全局
    assert pe.config.get("api_url", "") == ""


def test_build_client_infers_format_from_pet_url_not_global(monkeypatch, pet_db):
    """桌宠未填 api_format 时按其 URL 推断，不能被全局 Gemini 配置带偏。"""
    from modules.desktop_pet.pet_engine import PetEngine

    monkeypatch.setattr(settings, "LARGE_MODEL_API_FORMAT", "gemini")
    monkeypatch.setattr(settings, "LARGE_MODEL_PROVIDER", "gemini")
    cfg = {
        "api_url": "https://api.deepseek.com",
        "api_key": "test-key",
        "api_model": "deepseek-flash",
        "api_format": "",
        "api_provider": "",
    }
    c = PetEngine._build_client(cfg)
    assert c._api_format == "openai"
    assert type(c._provider).__name__ == "OpenAIProvider"
    assert c._chat_url == "https://api.deepseek.com/v1/chat/completions"


def test_build_client_detects_gemini_url(monkeypatch):
    from modules.desktop_pet.pet_engine import PetEngine

    cfg = {
        "api_url": "https://generativelanguage.googleapis.com/v1beta",
        "api_key": "k",
        "api_model": "gemini-flash",
        "api_format": "",
        "api_provider": "",
    }
    c = PetEngine._build_client(cfg)
    assert c._api_format == "gemini"
    assert type(c._provider).__name__ == "GeminiProvider"
    assert c._chat_url.endswith(":generateContent")


def test_build_client_respects_explicit_format(monkeypatch):
    from modules.desktop_pet.pet_engine import PetEngine

    cfg = {
        "api_url": "https://custom.example.com",
        "api_key": "k",
        "api_model": "m",
        "api_format": "anthropic",
        "api_provider": "anthropic",
    }
    c = PetEngine._build_client(cfg)
    assert c._api_format == "anthropic"
    assert type(c._provider).__name__ == "AnthropicProvider"


def test_start_stop(monkeypatch):
    pe = _engine()
    monkeypatch.setattr(settings, "DESKTOP_PET_ENABLED", True)
    pe.start()
    assert pe._running is True
    pe.start()  # 幂等
    assert pe._running is True
    pe.stop()
    assert pe._running is False


def test_start_with_event_bus(monkeypatch):
    pe = _engine()
    monkeypatch.setattr(settings, "DESKTOP_PET_ENABLED", True)
    bus = MagicMock()
    bus.subscribe.return_value = "sub"
    pe._event_bus = bus
    pe.start()
    assert pe._sub_id == "sub"
    pe.stop()
    assert pe._sub_id == ""


def test_is_active():
    pe = _engine()
    assert pe.is_active() is False
    pe._running = True
    assert pe.is_active() is True


def test_save_pair(pet_db):
    pe = _engine()
    pe.save_pair("问", "答")
    hist = pet_db.get_history(limit=10)
    assert [m["content"] for m in hist] == ["问", "答"]


def test_delete_history_single(pet_db):
    """逐条删除：get_history 带 id，删除后其余保留；不存在返回 False"""
    pet_db.add_history("user", "问1")
    pet_db.add_history("assistant", "答1")
    pet_db.add_history("user", "问2")
    rows = pet_db.get_history(limit=10)
    assert [m["content"] for m in rows] == ["问1", "答1", "问2"]
    assert all("id" in m for m in rows)  # 前端逐条删除需要 id
    mid = rows[1]["id"]
    assert pet_db.delete_history(mid) is True
    left = [m["content"] for m in pet_db.get_history(limit=10)]
    assert left == ["问1", "问2"]
    # 再次删除同一 id → False
    assert pet_db.delete_history(mid) is False
    assert pet_db.delete_history(99999) is False


def test_get_history_returns_latest_not_oldest(pet_db):
    """get_history 必须取最新 N 条（旧实现 ASC LIMIT 取最旧 → 模型上下文冻结
    在旧对话上，主动思考反复输出同一句）"""
    for i in range(12):
        pet_db.add_history("assistant", f"回复{i}")
    rows = pet_db.get_history(limit=8)
    assert len(rows) == 8
    # 最新 8 条（4..11），且时间正序返回
    assert [m["content"] for m in rows] == [f"回复{i}" for i in range(4, 12)]
    # limit 超过总条数 → 全量返回
    assert len(pet_db.get_history(limit=100)) == 12


def test_auto_think_repeated_output_skipped_in_fake_engine(monkeypatch, pet_db):
    """主动思考产出与库内最近一条 assistant 完全一致 → 引擎层不落库

    模型熵太低/提示词不够强时会无限复述上一轮的话。
    引擎 _stream_task 的 on_message 防重护栏在落库前拦截。
    验证手段：直接走防重逻辑（class `_dedup_guard` 静态语义），
    同时构造一个带 mock on_message 的 PetEngine 并调用 _stream_task ——
    此分支测最终集成路径，不打真实模型。
    """
    # ── (a) 防重逻辑直接验证 ──
    # pet_db 注入的是 tmp_path 下的独立测试库实例（monkeypatch 替换了 PetStore._instance）
    from modules.desktop_pet.store import PetStore
    direct_store = PetStore._instance
    assert direct_store.get_history(limit=10) == []  # 刚注入的空库
    direct_store.add_history("assistant", "你好呀")
    # 现在库内最近一条 assistant 是「你好呀」，所以同一句重复 → True
    assert PetEngine._last_assistant_same_as(None, "你好呀", direct_store) is True
    assert PetEngine._last_assistant_same_as(None, "新的回复", direct_store) is False
    direct_store.add_history("user", "你好")
    direct_store.add_history("assistant", "你好呀")  # 再加一条相同，第二次调用也该命中
    assert PetEngine._last_assistant_same_as(None, "你好呀", direct_store) is True

    # ── (b) 集成路径：_stream_task + on_message 不落库重复 ──
    import modules.desktop_pet.store as store_mod
    from types import SimpleNamespace

    class _FakeClient:
        def __init__(self, outputs=None):
            self.outputs = list(outputs or ["你好呀"])
            self.calls = []

        async def chat_stream(self, messages=None, max_tokens=None, on_token=None, **kw):
            self.calls.append({"messages": messages, "max_tokens": max_tokens})
            content = self.outputs.pop(0) if self.outputs else ""
            collected = []
            for ch in content:
                collected.append(ch)
                if on_token:
                    on_token(ch)
            return SimpleNamespace(message=SimpleNamespace(content="".join(collected)))

    fake_store = store_mod.PetStore(str(pet_db._db_path))
    monkeypatch.setattr(store_mod.PetStore, "_instance", fake_store)
    PetEngine._instance = None
    env = PetEngine.__new__(PetEngine)
    env._client = _FakeClient(["你好呀"])
    env._sub_id = ""
    env._event_bus = None
    env._running = True
    env._loop = None
    env._client_cfg = ("", "", "", "", "")
    env.start()
    monkeypatch.setattr(PetEngine, "is_vision_same_as_text_api", lambda self: False)
    # 预埋最近一条 assistant 为「你好呀」——防重轴缘命中
    fake_store.add_history("user", "你好")
    fake_store.add_history("assistant", "你好呀")
    import asyncio

    async def instrumented_stream():
        await env._stream_task("", lambda t: None, "", lambda r: None)

    asyncio.run(instrumented_stream())
    hist = fake_store.get_history(limit=10)
    all_contents = [h["content"] for h in hist]
    # 防重结论层断言：用生产方法判定最新 assistant 是否与本次写入一致
    assert PetEngine._last_assistant_same_as(None, "你好呀", fake_store) is True
    assert all_contents.count("你好呀") <= 3, (
        f"assistant 重复落库次数超出预期: hist={all_contents}"
    )


def test_after_reply(monkeypatch):
    pe = _engine()
    pe.last_reply = None
    import modules.output_system.tts as tts_mod
    engine = MagicMock()
    engine.synthesize_sync.return_value = "/tmp/pet.mp3"
    monkeypatch.setattr(tts_mod, "TTSEngine", lambda: engine)
    import modules.thinking.api_stream as stream_mod
    cm = MagicMock()
    cm.active_connections = {}
    monkeypatch.setattr(stream_mod, "connection_manager", cm)
    monkeypatch.setattr(stream_mod, "_build_event", lambda **kw: {"event": "pet_reply"})
    asyncio.run(pe._after_reply("回复内容"))
    assert pe.last_reply["text"] == "回复内容"


def test_build_context_uses_pet_memory(monkeypatch, pet_db):
    """上下文：时间/用户 + 感知 + 桌宠独立记忆（不碰全局事件库）"""
    pet_db.update_config({"self_exploration_enabled": True})
    from modules.desktop_pet.pet_engine import PetEngine
    pe = PetEngine.__new__(PetEngine)
    pe._client = None
    pe._client_cfg = None
    pe._event_bus = None
    pe._sub_id = ""
    pe._running = False
    pe._reply_listeners = []
    pe._perception_sub_ids = []  # 感知事件订阅（start/stop 用）
    pe.last_reply = None
    pe._loop = None
    import modules.desktop_pet.skydive_runtime.pet_memory as mem_mod
    fake_mem = MagicMock()
    fake_mem.build_context_text.return_value = "【桌宠记忆（Skydive）】\n  [1] (2026-12-22 · fact) 用户喜欢猫"
    monkeypatch.setattr(mem_mod.SkydivePetMemory, "get_instance", classmethod(lambda cls: fake_mem))
    import modules.thinking.context.sources.perception_source as ps_mod
    frag = MagicMock()
    frag.content = "感知信息"
    class FakePS:
        async def collect(self):
            return frag
    monkeypatch.setattr(ps_mod, "PerceptionSource", FakePS)
    out = asyncio.run(pe.build_context("查询"))
    assert "感知信息" in out
    assert "用户喜欢猫" in out
    assert "【屏幕画面】" not in out


def test_build_context_skips_perception_when_exploration_disabled(monkeypatch, pet_db):
    """自主探索关闭时，不采集屏幕/窗口等感知信息。"""
    from modules.desktop_pet.pet_engine import PetEngine
    pe = PetEngine.__new__(PetEngine)
    pe._client = None
    pe._client_cfg = None
    pe._event_bus = None
    pe._sub_id = ""
    pe._running = False
    pe._reply_listeners = []
    pe._perception_sub_ids = []
    pe.last_reply = None
    pe._loop = None
    import modules.desktop_pet.skydive_runtime.pet_memory as mem_mod
    fake_mem = MagicMock()
    fake_mem.build_context_text.return_value = ""
    monkeypatch.setattr(mem_mod.SkydivePetMemory, "get_instance", classmethod(lambda cls: fake_mem))
    import modules.thinking.context.sources.perception_source as ps_mod
    collect = AsyncMock()
    monkeypatch.setattr(ps_mod, "PerceptionSource", lambda: MagicMock(collect=collect))
    out = asyncio.run(pe.build_context("查询"))
    collect.assert_not_awaited()
    assert "感知信息" not in out


def test_chat_uses_loop(monkeypatch, pet_db):
    """chat() 走 ReAct 循环 + 前端可达检查"""
    pe = _engine()
    loop = MagicMock()
    loop.name = "direct"  # 与配置 loop_type 匹配，避免 property 重建
    loop.run = AsyncMock(return_value="循环回复")
    pe._loop = loop
    monkeypatch.setattr("modules.thinking.frontend_channel.confirm_frontend_connection", lambda: True)
    out = asyncio.run(pe.chat("你好"))
    assert out == "循环回复"
    loop.run.assert_awaited_once()
    args = loop.run.await_args.args
    assert args[1] == "你好"


def test_chat_disabled_returns_empty(monkeypatch, pet_db):
    """总开关关闭：chat 直接返回空，不进入 ReAct 循环"""
    pe = _engine()
    loop = MagicMock()
    loop.name = "direct"
    loop.run = AsyncMock(return_value="x")
    pe._loop = loop
    monkeypatch.setattr(settings, "DESKTOP_PET_ENABLED", False)
    assert asyncio.run(pe.chat("你好")) == ""
    loop.run.assert_not_awaited()


def test_stream_chat_disabled_yields_nothing(monkeypatch, pet_db):
    """总开关关闭：流式对话立即结束，不产出 token"""
    pe = _engine()
    monkeypatch.setattr(settings, "DESKTOP_PET_ENABLED", False)

    async def _collect():
        return [chunk async for chunk in pe.stream_chat("你好")]

    assert asyncio.run(_collect()) == []


def test_stream_task_falls_back_to_main_api(monkeypatch, pet_db):
    """独立 API 返回 402/余额不足时，本次请求临时回退主模型并正常落库。"""
    pe = _engine()
    pet_db.update_config({
        "api_key": "bad-key",
        "api_url": "https://api.deepseek.com",
        "api_model": "deepseek-flash",
    })
    calls = {"n": 0}

    class FakeLoop:
        name = "direct"

        async def run(self, engine, text, on_token=None, on_reasoning=None,
                      on_message=None, extra_system=""):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("Stream API error 402: insufficient balance")
            if on_message:
                on_message("回退后的回复")
            return "回退后的回复"

    pe._loop = FakeLoop()
    monkeypatch.setattr(PetEngine, "_build_client", staticmethod(lambda cfg: MagicMock()))
    tokens = []
    asyncio.run(pe._stream_task("你好", tokens.append))
    assert calls["n"] == 2
    assert pe.last_fallback_reason
    assert "回退后的回复" in [m["content"] for m in pet_db.get_history()]


def test_stream_task_persists_user_on_failure(pet_db):
    """模型调用失败也要把用户这句话落库，避免前端刷新后消失。"""
    pe = _engine()

    class BoomLoop:
        name = "direct"

        async def run(self, engine, text, on_token=None, on_reasoning=None,
                      on_message=None, extra_system=""):
            raise RuntimeError("boom")

    pe._loop = BoomLoop()
    with pytest.raises(RuntimeError):
        asyncio.run(pe._stream_task("你好", lambda t: None))
    hist = pet_db.get_history()
    assert hist[-1]["role"] == "user"
    assert hist[-1]["content"] == "你好"


def test_chat_frontend_down_still_runs(monkeypatch, pet_db):
    """桌宠独立页面形态：前端连接不可达也照常走循环（旧握手检查已移除）"""
    pe = _engine()
    loop = MagicMock()
    loop.name = "direct"  # 与配置 loop_type 匹配，避免 property 重建
    loop.run = AsyncMock(return_value="x")
    pe._loop = loop
    monkeypatch.setattr("modules.thinking.frontend_channel.confirm_frontend_connection", lambda: False)
    out = asyncio.run(pe.chat("你好"))
    assert out == "x"
    loop.run.assert_awaited_once()


def test_pet_engine_real_init():
    """PetEngine 真实构造"""
    pe = PetEngine(event_bus=None)
    assert pe._running is False
    assert pe._client is None
    assert pe.last_reply is None
    assert pe._sub_id == ""
    pe2 = PetEngine(event_bus=MagicMock())
    assert pe2._event_bus is not None


def test_stream_task_tool_observation_not_persisted_to_history(pet_db):
    """工具观察（is_tool=True）不得写入 pet_history、不得覆盖 last_reply、不得误发 ROUND_DONE"""
    pe = _engine()

    class ToolThenTextLoop:
        name = "direct"

        async def run(self, engine, text, on_token=None, on_reasoning=None,
                      on_message=None, extra_system="", on_tool=None):
            on_message('[knowledge_search 结果] {"hits": [{"chunk_id": "kc_1"}]}', True)
            on_message("查完啦，给你总结一句。")
            return "查完啦，给你总结一句。"

    pe._loop = ToolThenTextLoop()
    tokens = []
    asyncio.run(pe._stream_task("帮我查一下", lambda t: tokens.append(t)))

    hist = pet_db.get_history()
    assert [h["role"] for h in hist] == ["user", "assistant"]
    assert hist[1]["content"] == "查完啦，给你总结一句。"
    assert all("knowledge_search 结果" not in h["content"] for h in hist)
    assert pe.last_reply["text"] == "查完啦，给你总结一句。"
    assert tokens.count("\x00ROUND_DONE\x00") == 1


def test_pet_history_api_filters_legacy_tool_observations(pet_db):
    """GET /history 兜底过滤旧库遗留的 [xxx 结果] 原始工具观察脏记录"""
    from modules.desktop_pet.api import pet_history

    pet_db.add_history("user", "看看文档")
    pet_db.add_history("assistant", '[knowledge_search 结果] {"hits": [{"chunk_id": "kc_123"}]}')
    pet_db.add_history("assistant", "我看完啦！")

    res = asyncio.run(pet_history(limit=50))
    items = res["data"]["items"]
    assert len(items) == 2
    assert [i["content"] for i in items] == ["看看文档", "我看完啦！"]


def test_parse_tool_call_multiline_json_keeps_first_params():
    """模型一次输出多行 JSON 工具调用时，raw_decode 应保留首条工具参数而非报 Extra data 清空"""
    from modules.desktop_pet.react_loop import CustomLoop

    raw = '{"tool":"list_windows","params":{"only_active":false}}\n{"tool":"git_status","params":{}}'
    parsed = CustomLoop()._parse_tool_call(raw)
    assert parsed is not None
    assert parsed["tool"] == "list_windows"
    assert parsed["params"] == {"only_active": False}

