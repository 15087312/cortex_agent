"""桌宠与 Skydive 共用单一 ScreenCaptureKit 截图实例 + 持续多帧注入回归测试。"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from PIL import Image


def _solid(rgb: tuple[int, int, int], size: tuple[int, int] = (320, 180)) -> Image.Image:
    return Image.new("RGB", size, rgb)


def test_shared_sck_single_instance_between_skydive_and_pet(monkeypatch):
    """Skydive DualPathVisionStream 与桌宠同时启用时必须共用唯一 ScreenCaptureKitStream 实例，且引用计数正确释放。"""
    import modules.desktop_pet.skydive_runtime.native_capture as nc
    from modules.desktop_pet.skydive_runtime.frame_buffer import SessionFrameBuffer
    from modules.desktop_pet.skydive_runtime.vision_stream import DualPathVisionStream

    # 隔离全局共享状态
    monkeypatch.setattr(nc, "_SHARED_SCK_STREAM", None)
    monkeypatch.setattr(nc, "_SHARED_SCK_OWNERS", set())

    created = []

    class _FakeSCK:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.running = False
            self.stop_calls = 0
            created.append(self)

        def start(self) -> bool:
            self.running = True
            return True

        def stop(self) -> None:
            self.running = False
            self.stop_calls += 1

        def stats(self):
            return {"running": self.running}

    monkeypatch.setattr(nc, "ScreenCaptureKitStream", _FakeSCK)

    # 1) Skydive VisionStream 先启动
    vs = DualPathVisionStream(SessionFrameBuffer(), enable_native_sck=True)
    vs.start()
    assert len(created) == 1
    assert vs._sck is created[0]
    assert nc.get_shared_sck_stream() is created[0]

    # 2) 桌宠再接入：必须拿到同一个实例，绝不创建第二个
    pet_sck = nc.acquire_shared_sck_stream("pet_engine", max_edge=1024, fps=5.0)
    assert pet_sck is created[0]
    assert len(created) == 1
    assert set(nc.shared_sck_status()["owners"]) == {vs._sck_owner, "pet_engine"}

    # 3) Skydive 停止时，因桌宠仍在引用，不得停掉共享实例
    vs.stop()
    assert created[0].running is True
    assert created[0].stop_calls == 0
    assert nc.get_shared_sck_stream() is created[0]

    # 4) 桌宠释放后，最后一个使用者退出，共享实例干净停止
    nc.release_shared_sck_stream("pet_engine")
    assert created[0].running is False
    assert created[0].stop_calls == 1
    assert nc.get_shared_sck_stream() is None


def test_pet_continuous_visual_injection_rolling_and_mid_think(monkeypatch):
    """验证桌宠支持 Skydive 同款滚动多帧注入、思考期变化帧采样与静止帧跳过。"""
    from modules.desktop_pet.pet_context_mixin import PetContextMixin

    class _DummyPet(PetContextMixin):
        _running = True

        @property
        def config(self):
            return {"self_exploration_enabled": True}

    pet = _DummyPet()
    frames = [
        (_solid((20, 20, 20)), ("PyCharm", "main.py", "com.jetbrains.pycharm"), 1000.0),
        (_solid((220, 40, 40)), ("Safari", "Docs", "com.apple.Safari"), 1002.0),
        (_solid((40, 220, 80)), ("Terminal", "pytest", "com.apple.Terminal"), 1004.0),
        (_solid((40, 220, 80)), ("Terminal", "pytest", "com.apple.Terminal"), 1005.0),
        (_solid((40, 80, 230)), ("Finder", "Desktop", "com.apple.finder"), 1006.0),
    ]
    idx = {"i": 0}

    def _fake_capture(max_width=1024):
        i = min(idx["i"], len(frames) - 1)
        idx["i"] += 1
        return frames[i]

    monkeypatch.setattr(pet, "capture_screen_frame_with_window", _fake_capture)

    # 第 1 轮：首帧注入 1 张图
    p1 = pet.collect_continuous_visual_injection(round_idx=1, max_images=3)
    assert len(p1["images"]) == 1
    assert "PyCharm" in p1["timeline_note"]

    # 思考期间屏幕变为红色 Safari：sample_mid_think_frame 应捕获变化帧
    assert pet.sample_mid_think_frame() is True

    # 第 2 轮：应附带历史对比帧 + 思考期变化帧 + 当前最新帧（封顶 3 张）
    p2 = pet.collect_continuous_visual_injection(round_idx=1, max_images=3)
    assert len(p2["images"]) == 3
    assert "思考期间捕获的画面变化帧" in p2["timeline_note"]
    assert "Terminal" in p2["timeline_note"]

    # round_idx=2 且画面完全静止：不应重复注入多余图片
    p3 = pet.collect_continuous_visual_injection(round_idx=2, max_images=3)
    assert p3["images"] == []

    # round_idx=2 且画面变化为蓝色 Finder：应增量注入新帧
    p4 = pet.collect_continuous_visual_injection(round_idx=2, max_images=3)
    assert len(p4["images"]) >= 1
    assert "Finder" in p4["timeline_note"]


def test_custom_loop_think_uses_continuous_injection_and_mid_think_sampling():
    """验证 CustomLoop._think 在自主探索开启时注入多帧+时间线，并在思考期间采样变化帧。"""
    from infra.model.base_model import ChatMessage
    from modules.desktop_pet.react_loop import CustomLoop

    sampled = []
    sent_messages = []

    class _FakeClient:
        async def chat_stream(self, messages, **kwargs):
            sent_messages.extend(messages)
            await asyncio.sleep(0.14)
            return SimpleNamespace(
                message=SimpleNamespace(content="看到你在写代码啦", reasoning_content="", tool_calls=None)
            )

    class _FakeEngine:
        config = {"self_exploration_enabled": True}
        client = _FakeClient()
        _enable_mid_think_sampling = True
        _mid_think_sample_interval_s = 0.05

        def is_vision_same_as_text_api(self):
            return True

        def collect_continuous_visual_injection(self, *, round_idx=1):
            return {
                "images": ["data:image/jpeg;base64,PREV", "data:image/jpeg;base64,CURR"],
                "timeline_note": "【持续视觉画面】共附 2 张按时间顺序排列的屏幕画面",
            }

        def sample_mid_think_frame(self):
            sampled.append(1)
            return True

    async def _run():
        loop = CustomLoop()
        msgs = [ChatMessage(role="system", content="sys"), ChatMessage(role="user", content="在干嘛")]
        out = await loop._think(_FakeEngine(), msgs, max_tokens=128, round_idx=1, obs="")
        assert out["text"] == "看到你在写代码啦"

    asyncio.run(_run())

    user_msg = next(m for m in reversed(sent_messages) if m.role == "user")
    assert user_msg.images == ["data:image/jpeg;base64,PREV", "data:image/jpeg;base64,CURR"]
    assert "【持续视觉画面】" in (user_msg.content or "")
    assert len(sampled) >= 1


def test_custom_loop_think_releases_visual_context_when_exploration_disabled():
    """自主探索关闭时，绝不注入图片并主动清理/释放桌宠共享视觉上下文。"""
    from infra.model.base_model import ChatMessage
    from modules.desktop_pet.react_loop import CustomLoop

    reset_called = []
    sent_messages = []

    class _FakeClient:
        async def chat_stream(self, messages, **kwargs):
            sent_messages.extend(messages)
            return SimpleNamespace(
                message=SimpleNamespace(content="好的，不看屏幕", reasoning_content="", tool_calls=None)
            )

    class _FakeEngine:
        config = {"self_exploration_enabled": False}
        client = _FakeClient()
        _sck_stream = object()

        def is_vision_same_as_text_api(self):
            return True

        def reset_continuous_visual_context(self):
            reset_called.append(1)
            self._sck_stream = None

        def collect_continuous_visual_injection(self, *, round_idx=1):
            raise AssertionError("自主探索关闭时不得调用 collect_continuous_visual_injection")

    async def _run():
        loop = CustomLoop()
        msgs = [ChatMessage(role="system", content="sys"), ChatMessage(role="user", content="你好")]
        out = await loop._think(_FakeEngine(), msgs, max_tokens=128, round_idx=1, obs="")
        assert out["text"] == "好的，不看屏幕"

    asyncio.run(_run())

    assert reset_called == [1]
    user_msg = next(m for m in reversed(sent_messages) if m.role == "user")
    assert not getattr(user_msg, "images", None)
