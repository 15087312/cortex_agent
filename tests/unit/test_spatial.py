"""空间增强 + 心理活动推送测试"""
import asyncio

import pytest


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def fake_causal(monkeypatch):
    """mock 因果知识提取（避免 LLM/数据库慢）"""
    from modules.thinking.conscience import Conscience

    def _fake(self, user_input, owner_id=""):
        return "（因果知识）"
    monkeypatch.setattr(Conscience, "_get_causal_knowledge", _fake)


def _make_client(captured):
    class FakeClient:
        async def generate(self, prompt, **kw):
            captured["prompt"] = prompt
            return "（内心独白测试内容）"
    return FakeClient()


def test_spatial_prompt_injected_when_enabled(monkeypatch, fake_causal):
    from config.settings import settings
    from modules.thinking.conscience import Conscience
    monkeypatch.setattr(settings, "SPATIAL_ENHANCEMENT_ENABLED", True)
    captured = {}
    cons = Conscience(model_client=_make_client(captured))
    result = _run(cons.think("测试输入", owner_id="spatial_test"))
    assert result == "（内心独白测试内容）"
    prompt = captured["prompt"]
    assert "空间增强" in prompt
    assert "三维环境" in prompt
    assert "身体朝向" in prompt
    assert "移动距离" in prompt
    assert "障碍物" in prompt


def test_spatial_prompt_not_injected_when_disabled(monkeypatch, fake_causal):
    from config.settings import settings
    from modules.thinking.conscience import Conscience
    monkeypatch.setattr(settings, "SPATIAL_ENHANCEMENT_ENABLED", False)
    captured = {}
    cons = Conscience(model_client=_make_client(captured))
    result = _run(cons.think("测试输入", owner_id="spatial_test"))
    # 关闭时心理活动仍正常生成（普通内心独白），只是不附加空间增强
    assert result == "（内心独白测试内容）"
    prompt = captured["prompt"]
    assert "空间增强" not in prompt
    assert "三维环境" not in prompt


def test_conscience_prompt_format():
    """CONSCIENCE_PROMPT 必须能 format（含 role_intro/persona/role_name/spatial 占位）"""
    from modules.thinking.conscience import CONSCIENCE_PROMPT
    s = CONSCIENCE_PROMPT.format(
        role_intro="你是总指挥", persona="", role_name="总指挥",
        causal_knowledge="c", values="v", recent_dialog="r",
        spatial_enhancement="", user_input="u",
        thought_activity="回忆过去的经验", causal_instruction="不要编造，仅推测",
    )
    assert "c" in s and "u" in s


def test_mental_event_pushed_to_frontend(monkeypatch):
    """内心独白经生产入口 _push_mental_activity → 真实 push_content 推送 mental 帧。

    旧版本在测试里自己拼事件、自己调 FakeCM，等于测一个本地闭包：删除生产实现
    仍全绿。现在只替换落库与外部传输，事件组装/出口路由走真实生产代码。
    """
    from modules.thinking import frontend_channel
    from modules.thinking.multi_model_orchestrator import _push_mental_activity

    sent = []

    class FakeCM:
        active_connections = {"ses1": object()}

        async def send_json(self, sid, event):
            sent.append((sid, event))

    persisted = []

    async def fake_persist(sid, role, content, identity_name=""):
        persisted.append((sid, role, content))
        return "msg-mental-1"

    monkeypatch.setattr(frontend_channel, "_connections", lambda: FakeCM())
    monkeypatch.setattr(frontend_channel, "_persist_message", fake_persist)

    _run(_push_mental_activity("ses1", "我记得之前这样规划过动作…"))

    assert persisted == [("ses1", "mental", "我记得之前这样规划过动作…")]
    assert len(sent) == 1
    sid, event = sent[0]
    assert sid == "ses1"
    assert event["session_id"] == "ses1"
    assert event["type"] == "mental"  # envelope 用 type 表示 msg_type
    assert event["event"] == "mental"
    assert event["role"] == "mental"
    assert event["content"] == "我记得之前这样规划过动作…"
    assert event["data"]["label"] == "心理活动"
    assert event["data"]["message_id"] == "msg-mental-1"
