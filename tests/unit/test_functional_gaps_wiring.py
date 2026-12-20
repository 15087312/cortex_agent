"""功能缺口补齐全链路单元测试：
1. 消息级断点续思考（resume_checkpoint 合并/工具对净化/超时自动续接/黑板跨重启恢复）
2. 统一感知层主动视觉情境感知（ProactiveVisionSource / PerceptionIntegrator / ProactiveTrigger 兼容壳）
3. 声纹识别门控与语音管线接线（voiceprint_gate / RealtimeVoicePipeline / HotkeyVoiceDetector）
4. 中/小模型多模态图片开关与跨层图片委派（MediumModelClient / SmallModelClient / ModelRunner）
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from infra.model.base_model import (
    ChatMessage,
    ToolCall,
    attach_turn_images_to_api_messages,
)


# ═════════════════════════════════════════════════════════════════════════════
# 1. 消息级断点续思考
# ═════════════════════════════════════════════════════════════════════════════

class TestResumeCheckpoint:
    def test_chat_message_preserves_db_watermark_fields(self):
        m = ChatMessage(
            role="user",
            content="hi",
            db_id="msg_42",
            db_created_at="2026-11-26T10:00:00",
            is_context_summary=False,
        )
        d = m.to_dict()
        assert d["db_id"] == "msg_42"
        assert d["db_created_at"] == "2026-11-26T10:00:00"
        restored = ChatMessage.from_dict(d)
        assert restored.db_id == "msg_42"
        assert restored.db_created_at == "2026-11-26T10:00:00"

    def test_sanitize_tool_pairs_drops_incomplete_and_orphans(self):
        from modules.thinking.core.resume_checkpoint import sanitize_tool_pairs

        msgs = [
            ChatMessage(role="tool", content="orphan", tool_call_id="c0"),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[ToolCall(id="c1", name="read_file", arguments="{}")],
            ),
            ChatMessage(role="tool", content="file_body", tool_call_id="c1"),
            # 未闭环（缺 c2 的 tool 结果）
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[ToolCall(id="c2", name="write_file", arguments="{}")],
            ),
        ]
        cleaned = sanitize_tool_pairs(msgs)
        assert len(cleaned) == 2
        assert cleaned[0].role == "assistant" and cleaned[0].tool_calls[0].id == "c1"
        assert cleaned[1].role == "tool" and cleaned[1].tool_call_id == "c1"

    def test_merge_keeps_fresh_system_and_dedups_marker_across_retries(self):
        from modules.thinking.core.resume_checkpoint import (
            RESUME_MARKER,
            build_checkpoint,
            merge_resume_messages,
        )

        old_base = [
            ChatMessage(role="system", content="OLD_SYSTEM"),
            ChatMessage(role="user", content="查文件"),
        ]
        cp_msgs = list(old_base) + [
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[ToolCall(id="c1", name="read_file", arguments='{"p":"a.py"}')],
            ),
            ChatMessage(role="tool", content="文件内容", tool_call_id="c1"),
        ]
        cp = build_checkpoint(
            cp_msgs,
            session_id="s1",
            task_id="t1",
            model_id="large_01",
            round_num=1,
            turn=1,
            base_len=len(old_base),
        )

        fresh = [
            ChatMessage(role="system", content="NEW_SYSTEM_WITH_WORKSPACE"),
            ChatMessage(role="user", content="查文件"),
        ]
        merged1 = merge_resume_messages(fresh, cp, session_id="s1", task_id="t1", model_id="large_01")
        assert merged1 is not None
        assert merged1[0].content == "NEW_SYSTEM_WITH_WORKSPACE"
        assert any(m.role == "tool" and m.content == "文件内容" for m in merged1)
        assert sum(1 for m in merged1 if RESUME_MARKER in str(m.content or "")) == 1

        # 第二次超时保存并再次合并：RESUME_MARKER 仍只出现 1 次
        cp2 = build_checkpoint(
            merged1,
            session_id="s1",
            task_id="t1",
            model_id="large_01",
            round_num=1,
            turn=2,
            base_len=len(fresh),
        )
        merged2 = merge_resume_messages(fresh, cp2, session_id="s1", task_id="t1", model_id="large_01")
        assert merged2 is not None
        assert sum(1 for m in merged2 if RESUME_MARKER in str(m.content or "")) == 1

    def test_merge_rejects_mismatched_session_or_task(self):
        from modules.thinking.core.resume_checkpoint import build_checkpoint, merge_resume_messages

        cp = build_checkpoint(
            [ChatMessage(role="user", content="q")],
            session_id="sess_A",
            task_id="task_A",
            model_id="large_01",
            base_len=1,
        )
        fresh = [ChatMessage(role="system", content="sys"), ChatMessage(role="user", content="q")]
        assert merge_resume_messages(fresh, cp, session_id="sess_B", task_id="task_A", model_id="large_01") is None
        assert merge_resume_messages(fresh, cp, session_id="sess_A", task_id="task_B", model_id="large_01") is None

    @pytest.mark.asyncio
    async def test_workflow_thinker_timeout_triggers_request_resume(self, monkeypatch):
        from modules.thinking.core.workflow_thinker import WorkflowThinker
        import modules.thinking.core.workflow_thinker as wt_mod

        runner = SimpleNamespace(_resume_requested=False, _resume_context=[{"role": "user", "content": "q"}])
        calls = {"n": 0}

        async def flaky_think(prompt):
            calls["n"] += 1
            if calls["n"] == 1:
                raise asyncio.TimeoutError()
            return "恢复后完成"

        monkeypatch.setattr(wt_mod, "pausable_wait_for", lambda coro, timeout, **kw: coro)
        wt = WorkflowThinker(think_fn=flaky_think, runner_ref=runner, session_id="s_res", model_id="m1")
        wt.MAX_THINK_RETRIES = 2

        out = await wt.think_once("prompt", "q")
        assert out["thought"] == "恢复后完成"
        assert calls["n"] == 2
        assert runner._resume_requested is True


# ═════════════════════════════════════════════════════════════════════════════
# 2. 云端视觉同 API 多模态直传 vs 异 API 按需工具（已移除自动视觉文本注入）
# ═════════════════════════════════════════════════════════════════════════════

class TestCloudVisionSameApiRouting:
    def test_vision_matches_text_api_normalization_and_tiers(self, monkeypatch):
        from config.settings import settings

        monkeypatch.setattr(settings, "VISION_API_URL", "https://openrouter.ai/api/v1/chat/completions")
        monkeypatch.setattr(settings, "VISION_API_KEY", "Bearer sk-same-key")
        monkeypatch.setattr(settings, "VISION_API_MODEL", "deepseek/deepseek-v4.1-flash")
        monkeypatch.setattr(settings, "LARGE_MODEL_API_URL", "https://openrouter.ai/api/v1/")
        monkeypatch.setattr(settings, "LARGE_MODEL_API_KEY", "sk-same-key")
        monkeypatch.setattr(settings, "LARGE_MODEL_NAME", "deepseek/deepseek-v4.1-flash")
        monkeypatch.setattr(settings, "SMALL_MODEL_API_URL", "https://openrouter.ai/api/v1")
        monkeypatch.setattr(settings, "SMALL_MODEL_API_KEY", "sk-same-key")
        monkeypatch.setattr(settings, "SMALL_MODEL_NAME", "openai/gpt-4o-mini")

        assert settings.vision_matches_text_api("large") is True
        assert settings.vision_matches_text_api("orchestrator") is True
        assert settings.vision_matches_text_api("small") is False
        assert settings.vision_matches_text_api("expert") is False
        # 显式传入桌宠独立配置覆盖
        assert settings.vision_matches_text_api(
            "large",
            api_url="https://openrouter.ai/api/v1",
            api_key="sk-same-key",
            model_name="deepseek/deepseek-v4.1-flash",
        ) is True
        assert settings.vision_matches_text_api(
            "large",
            api_url="https://api.openai.com/v1",
            api_key="sk-other",
            model_name="gpt-4o",
        ) is False

    @pytest.mark.asyncio
    async def test_pet_same_api_sends_standard_multimodal_and_different_api_skips(self, monkeypatch):
        """视觉 API 与文本 API 一致 → 首步随 user 消息按标准 image_url 发送；不一致 → 不截屏、不调视觉。"""
        from infra.model.base_model import ChatMessage
        from infra.model.large_model_client import LargeModelClient
        from modules.desktop_pet.react_loop import CustomLoop

        sent_payloads = []

        class _FakeClient:
            async def chat_stream(self, messages=None, **kw):
                sent_payloads.append(messages)
                return SimpleNamespace(message=SimpleNamespace(content="收到啦", tool_calls=None))

        loop = CustomLoop()
        captured_calls = []

        # 场景 A：同 API → 截屏并附到 user 消息 images，再经 LargeModelClient 序列化为标准 image_url
        engine_same = SimpleNamespace(
            client=_FakeClient(),
            config={"self_exploration_enabled": True},
            is_vision_same_as_text_api=lambda: True,
            capture_screen_image_dataurl=lambda: captured_calls.append(1) or "data:image/jpeg;base64,AAAA",
        )
        base_msgs = [ChatMessage(role="system", content="sys"), ChatMessage(role="user", content="看看屏幕")]
        out = await loop._think(engine_same, base_msgs, max_tokens=64, round_idx=1, obs="")
        assert out["text"] == "收到啦"
        assert len(captured_calls) == 1
        assert sent_payloads[0][-1].images == ["data:image/jpeg;base64,AAAA"]
        # 历史 messages 未被原地污染
        assert base_msgs[-1].images is None

        # 验证 LargeModelClient 序列化成标准 OpenAI image_url 与 Gemini inlineData 格式
        lm = LargeModelClient.__new__(LargeModelClient)
        lm._api_format = "openai"
        api_msgs = lm._messages_to_api(sent_payloads[0])
        assert api_msgs[-1]["content"] == [
            {"type": "text", "text": "看看屏幕"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
        ]
        from config.providers.gemini import GeminiProvider
        gp = GeminiProvider(api_key="k", base_url="https://generativelanguage.googleapis.com", model_name="gemini-2.5-flash")
        g_contents, _ = gp._messages_to_contents(api_msgs)
        assert any("inlineData" in p for p in g_contents[-1]["parts"])

        # 场景 B：异 API → 绝不自动截屏、不附图
        sent_payloads.clear()
        captured_calls.clear()
        engine_diff = SimpleNamespace(
            client=_FakeClient(),
            config={"self_exploration_enabled": True},
            is_vision_same_as_text_api=lambda: False,
            capture_screen_image_dataurl=lambda: captured_calls.append(1) or "data:image/jpeg;base64,BBBB",
        )
        await loop._think(engine_diff, base_msgs, max_tokens=64, round_idx=1, obs="")
        assert len(captured_calls) == 0
        assert sent_payloads[0][-1].images is None

        # 场景 C：自主探索关闭 → 即使同 API 也绝不自动截屏
        sent_payloads.clear()
        captured_calls.clear()
        engine_private = SimpleNamespace(
            client=_FakeClient(),
            config={"self_exploration_enabled": False},
            is_vision_same_as_text_api=lambda: True,
            capture_screen_image_dataurl=lambda: captured_calls.append(1) or "data:image/jpeg;base64,CCCC",
        )
        await loop._think(engine_private, base_msgs, max_tokens=64, round_idx=1, obs="")
        assert len(captured_calls) == 0
        assert sent_payloads[0][-1].images is None

    def test_perception_integrator_formats_vision_and_speaker(self):
        from modules.perception.integration import PerceptionIntegrator

        assert "屏幕画面" in PerceptionIntegrator._format_description("screen.vision", {"description": "代码编辑器"})
        assert PerceptionIntegrator._format_description("speech.detected", {"text": "你好", "speaker": "主人"}) == "语音 [主人]: 你好"
        assert PerceptionIntegrator._format_description("speech.detected", {"text": "你好"}) == "语音: 你好"


# ═════════════════════════════════════════════════════════════════════════════
# 3. 声纹识别门控与语音管线接线
# ═════════════════════════════════════════════════════════════════════════════

class TestVoiceprintWiring:
    @pytest.mark.asyncio
    async def test_voiceprint_gate_all_branches(self, monkeypatch):
        from config.settings import settings
        from modules.perception.voiceprint_gate import evaluate_voiceprint_async

        clf = MagicMock()
        clf.has_owner = MagicMock(return_value=True)
        clf.list_speakers = AsyncMock(return_value=[{"name": "主人", "role": "owner", "is_owner": True}])
        clf.verify_owner = AsyncMock(return_value={
            "matched": True, "is_owner": True, "speaker": "主人", "role": "owner",
            "similarity": 0.91, "reason": "owner_matched",
        })
        clf.identify_speaker = AsyncMock(return_value={
            "identified": True, "speaker": "主人", "role": "owner", "is_owner": True, "similarity": 0.91,
        })
        clf.register_speaker_from_embedding = AsyncMock()

        # 1) 常开模式 + 声纹关闭 → fail-closed 拒绝（禁止无验证常开）
        monkeypatch.setattr(settings, "VOICEPRINT_ENABLED", False)
        r = await evaluate_voiceprint_async(b"\x00\x01" * 100, mode="always_on", owner_required=True, classifier=clf)
        assert r["allowed"] is False and r["reason"] == "voiceprint_disabled"
        clf.verify_owner.assert_not_called()

        # 2) 常开模式 + 声纹开启 + 命中主人 → 放行
        monkeypatch.setattr(settings, "VOICEPRINT_ENABLED", True)
        monkeypatch.setattr(settings, "VOICEPRINT_THRESHOLD", 0.75)
        monkeypatch.setattr(settings, "VOICEPRINT_AUTO_REGISTER", True)
        r = await evaluate_voiceprint_async(b"\x00\x01" * 100, mode="always_on", owner_required=True, classifier=clf)
        assert r["allowed"] is True and r["is_owner"] is True and r["speaker"] == "主人" and r["reason"] == "owner_matched"

        # 3) 常开模式 + 非主人（即使 AUTO_REGISTER=True 也绝不自动注册）→ fail-closed 拦截
        clf.verify_owner = AsyncMock(return_value={
            "matched": False, "is_owner": False, "speaker": None, "role": None,
            "similarity": 0.32, "reason": "not_owner",
        })
        r = await evaluate_voiceprint_async(b"\x00\x01" * 100, mode="always_on", owner_required=True, classifier=clf)
        assert r["allowed"] is False and r["reason"] == "not_owner"
        clf.register_speaker_from_embedding.assert_not_awaited()

        # 4) 常开模式 + 无主人 → fail-closed 拒绝
        clf.has_owner = MagicMock(return_value=False)
        clf.list_speakers = AsyncMock(return_value=[])
        r = await evaluate_voiceprint_async(b"\x00\x01" * 100, mode="always_on", owner_required=True, classifier=clf)
        assert r["allowed"] is False and r["reason"] == "owner_not_configured"

        # 5) 手动模式 + 无主人 → 放行（走普通 ASR）
        r = await evaluate_voiceprint_async(b"\x00\x01" * 100, mode="manual", owner_required=True, classifier=clf)
        assert r["allowed"] is True and r["reason"] == "no_owner_configured"

        # 6) 普通说话人模式（owner_required=False）+ auto_register=True → 可注册 member
        clf.identify_speaker = AsyncMock(return_value={
            "identified": False, "speaker": None, "similarity": 0.32, "embedding": [0.1, 0.2],
        })
        r = await evaluate_voiceprint_async(b"\x00\x01" * 100, owner_required=False, classifier=clf)
        assert r["allowed"] is True and r["auto_registered"] is True and r["role"] == "member"
        clf.register_speaker_from_embedding.assert_awaited_once()

    def test_realtime_voice_pipeline_rejects_bystander_and_tags_owner(self, monkeypatch):
        from modules.desktop_pet.voice.pipeline import RealtimeVoicePipeline
        from modules.desktop_pet.voice.turn_manager import VoiceState
        import modules.perception.voiceprint_gate as vp_mod

        pipe = RealtimeVoicePipeline()
        sent = []
        bus = MagicMock()
        pipe._ws_send = sent.append
        pipe._event_bus = bus
        pipe._asr._last_final_pcm = b"\x00\x01" * 200

        # 旁人被拦截：不发 SPEECH_DETECTED，发 speaker_rejected，状态回 IDLE
        monkeypatch.setattr(
            vp_mod,
            "evaluate_voiceprint",
            lambda *a, **k: {"allowed": False, "speaker": None, "similarity": 0.25},
        )
        pipe._on_final("背景电视声")
        bus.publish.assert_not_called()
        assert any(m.get("speaker_rejected") is True for m in sent)
        assert pipe._turn_manager.state == VoiceState.IDLE

        # 主人命中：发布 SPEECH_DETECTED 并携带 speaker
        sent.clear()
        monkeypatch.setattr(
            vp_mod,
            "evaluate_voiceprint",
            lambda *a, **k: {"allowed": True, "speaker": "主人", "similarity": 0.88},
        )
        pipe._on_final("打开终端")
        bus.publish.assert_called_once()
        ev = bus.publish.call_args.args[0]
        assert ev.payload["speaker"] == "主人"
        assert ev.payload["speaker_similarity"] == pytest.approx(0.88)
        assert any(m.get("speaker") == "主人" for m in sent)

    def test_hotkey_voice_detector_respects_voiceprint_gate(self, monkeypatch):
        from modules.perception.detectors.hotkey_voice_detector import HotkeyVoiceDetector
        import modules.perception.voiceprint_gate as vp_mod

        det = HotkeyVoiceDetector.__new__(HotkeyVoiceDetector)
        det._frames_lock = __import__("threading").Lock()
        det._frames = [b"\x00\x01" * 100]
        det._events_lock = __import__("threading").Lock()
        det._events = []
        det._wake_word = ""
        det._end_word = ""
        det._language = "zh"
        det._event_bus = MagicMock()
        det._transcribe_raw = lambda b: "检查天气"

        monkeypatch.setattr(
            vp_mod,
            "evaluate_voiceprint",
            lambda *a, **k: {"allowed": False, "speaker": None, "similarity": 0.2},
        )
        det._process_frames()
        det._event_bus.publish.assert_not_called()

        monkeypatch.setattr(
            vp_mod,
            "evaluate_voiceprint",
            lambda *a, **k: {"allowed": True, "speaker": "主人", "similarity": 0.9},
        )
        det._process_frames()
        det._event_bus.publish.assert_called_once()
        assert det._event_bus.publish.call_args.args[0].payload["speaker"] == "主人"


# ═════════════════════════════════════════════════════════════════════════════
# 4. 中/小模型多模态图片开关与跨层委派
# ═════════════════════════════════════════════════════════════════════════════

class TestPerTierMultimodalImages:
    def test_is_image_enabled_for_tier_and_attachment_helper(self, monkeypatch):
        from config.settings import settings
        from modules.thinking.attachment_handler import is_image_attachment, is_image_enabled_for_tier

        assert is_image_attachment({"type": "image/png", "data": "x"}) is True
        assert is_image_attachment({"type": "text/plain", "data": "x"}) is False

        monkeypatch.setattr(settings, "LARGE_MODEL_ENABLE_IMAGE", True)
        monkeypatch.setattr(settings, "MEDIUM_MODEL_ENABLE_IMAGE", False)
        monkeypatch.setattr(settings, "SMALL_MODEL_ENABLE_IMAGE", True)
        assert is_image_enabled_for_tier("large") is True
        assert is_image_enabled_for_tier("supervisor") is False
        assert is_image_enabled_for_tier("medium") is False
        assert is_image_enabled_for_tier("expert") is True
        assert is_image_enabled_for_tier("small") is True

    def test_attach_turn_images_openai_and_anthropic(self):
        img = "data:image/png;base64,QUJD"

        msgs_oa = [{"role": "system", "content": "sys"}, {"role": "user", "content": "看图"}]
        attach_turn_images_to_api_messages(msgs_oa, "openai", [img])
        assert isinstance(msgs_oa[-1]["content"], list)
        assert msgs_oa[-1]["content"][1]["type"] == "image_url"

        msgs_an = [{"role": "user", "content": "看图"}]
        attach_turn_images_to_api_messages(msgs_an, "anthropic", [img])
        assert isinstance(msgs_an[-1]["content"], list)
        assert msgs_an[-1]["content"][1]["type"] == "image"
        assert msgs_an[-1]["content"][1]["source"]["media_type"] == "image/png"
        assert msgs_an[-1]["content"][1]["source"]["data"] == "QUJD"

    @pytest.mark.asyncio
    async def test_medium_and_small_clients_respect_tier_image_flags(self, monkeypatch):
        from config.settings import settings
        from infra.model.medium_model_client import MediumModelClient
        from infra.model.small_model_client import SmallModelClient
        from infra.tool_manager.service_registry import get_capability, register_capability
        from modules.thinking.turn_images import clear_turn_images, get_turn_images, set_turn_images

        orig_cap = get_capability("turn_images")
        register_capability("turn_images", lambda: (get_turn_images, clear_turn_images))
        img = "data:image/png;base64,QUJD"

        captured_payloads = []

        class _FakeResp:
            status = 200
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def json(self):
                return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}

        class _FakeSession:
            def post(self, url, headers=None, json=None, timeout=None):
                captured_payloads.append(json)
                return _FakeResp()

        try:
            # MediumModelClient: MEDIUM_MODEL_ENABLE_IMAGE=True → 附图
            monkeypatch.setattr(settings, "MEDIUM_MODEL_ENABLE_IMAGE", True)
            mc = MediumModelClient(api_key="k", api_url="https://api.openai.com/v1/chat/completions")
            mc._get_session = AsyncMock(return_value=_FakeSession())
            set_turn_images([img])
            await mc.chat([ChatMessage(role="user", content="分析截图")])
            assert isinstance(captured_payloads[-1]["messages"][-1]["content"], list)
            assert captured_payloads[-1]["messages"][-1]["content"][1]["type"] == "image_url"

            # MediumModelClient: MEDIUM_MODEL_ENABLE_IMAGE=False → 不附图
            monkeypatch.setattr(settings, "MEDIUM_MODEL_ENABLE_IMAGE", False)
            set_turn_images([img])
            await mc.chat([ChatMessage(role="user", content="分析截图")])
            assert isinstance(captured_payloads[-1]["messages"][-1]["content"], str)

            # SmallModelClient: SMALL_MODEL_ENABLE_IMAGE=True → 附图
            monkeypatch.setattr(settings, "SMALL_MODEL_ENABLE_IMAGE", True)
            sc = SmallModelClient(api_key="k", api_url="https://api.openai.com/v1/chat/completions")
            sc._get_session = AsyncMock(return_value=_FakeSession())
            set_turn_images([img])
            await sc.chat([ChatMessage(role="user", content="识别图标")])
            assert isinstance(captured_payloads[-1]["messages"][-1]["content"], list)
            assert captured_payloads[-1]["messages"][-1]["content"][1]["type"] == "image_url"

            # SmallModelClient: SMALL_MODEL_ENABLE_IMAGE=False → 不附图
            monkeypatch.setattr(settings, "SMALL_MODEL_ENABLE_IMAGE", False)
            set_turn_images([img])
            await sc.chat([ChatMessage(role="user", content="识别图标")])
            assert isinstance(captured_payloads[-1]["messages"][-1]["content"], str)
        finally:
            clear_turn_images()
            if orig_cap is not None:
                register_capability("turn_images", orig_cap)

    @pytest.mark.asyncio
    async def test_delegated_expert_inherits_or_falls_back_session_images(self, monkeypatch):
        from config.settings import settings
        from modules.thinking.core.model_runner import ModelRunner
        from modules.thinking.turn_images import (
            clear_session_turn_images,
            clear_turn_images,
            get_turn_images,
            set_session_turn_images,
        )

        img = "data:image/png;base64,QUJD"
        sid = "sess_img_delegate"

        def _make_expert():
            r = ModelRunner.__new__(ModelRunner)
            r.model_id = "expert_ui_001"
            r.tier = "expert"
            r.session_id = sid
            r.identity = SimpleNamespace(role="ui_expert", name="UI专家", tier="expert", tool_whitelist=["*"])
            r.identity_key = "ui_expert"
            r._thinker = None
            r.blackboard = None
            r._task_id = "t1"
            r._task_description = "检查图上按钮"
            r._return_to_model_id = "large_primary"
            r._return_to_session_id = sid
            r._active_skill = None
            r._active_skill_tool_rules = None
            r._last_known_mode = "edit"
            r._current_streaming_content = ""
            r._react_loop = None
            r._status = "idle"
            r._status_detail = ""
            r._activity = MagicMock()
            r._resume_context = None
            r._resume_requested = False
            r._session_images_applied = False
            r._narrowed_tools = None
            r.MAX_CHAT_TOOL_TURNS = 5
            r.GENERATE_RETRIES = 1
            r.GENERATE_RETRY_DELAY = 0.0
            r._visible_tool_whitelist = lambda: ["*"]
            return r

        fake_mcp = MagicMock()
        fake_mcp.get_tools_for_api.return_value = [{"function": {"name": "read_file"}}]
        monkeypatch.setattr("infra.mcp.factory.get_mcp_tool_service", lambda: fake_mcp)

        try:
            # 场景 A: direct 模式 + SMALL_MODEL_ENABLE_IMAGE=True → 专家通过 contextvar 拿到原图
            set_session_turn_images(sid, [img], description="")
            monkeypatch.setattr(settings, "CHAT_IMAGE_MODE", "direct")
            monkeypatch.setattr(settings, "SMALL_MODEL_ENABLE_IMAGE", True)

            seen_turn_imgs = {}

            class _ClientA:
                max_tokens = 1024
                async def chat(self, messages=None, **kw):
                    seen_turn_imgs["direct"] = get_turn_images()
                    clear_turn_images()
                    return SimpleNamespace(message=SimpleNamespace(content="看到图了", tool_calls=[], reasoning_content=None))

            r1 = _make_expert()
            out1 = await r1._generate_with_tools("sys", "检查图上按钮", _ClientA())
            assert out1 == "看到图了"
            assert seen_turn_imgs["direct"] == [img]

            # 场景 B: SMALL_MODEL_ENABLE_IMAGE=False → 自动降级为缓存视觉文本描述（不直传原图）
            set_session_turn_images(sid, [img], description="图上有一个蓝色提交按钮")
            monkeypatch.setattr(settings, "SMALL_MODEL_ENABLE_IMAGE", False)
            seen_msgs = {}

            class _ClientB:
                max_tokens = 1024
                async def chat(self, messages=None, **kw):
                    seen_msgs["turn_imgs"] = get_turn_images()
                    user_msgs = [m for m in (messages or []) if m.role == "user"]
                    seen_msgs["user_content"] = user_msgs[-1].content if user_msgs else ""
                    return SimpleNamespace(message=SimpleNamespace(content="按描述完成", tool_calls=[], reasoning_content=None))

            r2 = _make_expert()
            out2 = await r2._generate_with_tools("sys", "检查图上按钮", _ClientB())
            assert out2 == "按描述完成"
            assert seen_msgs["turn_imgs"] is None
            assert "蓝色提交按钮" in seen_msgs["user_content"]
        finally:
            clear_turn_images()
            clear_session_turn_images(sid)
