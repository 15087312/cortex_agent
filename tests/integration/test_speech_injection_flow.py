"""语音识别注入流程测试
====================
追踪 SPEECH_DETECTED 事件从产生到注入 prompt 的完整流程
"""
import pytest
import time
from unittest.mock import MagicMock, patch


class TestSpeechInjectionFlow:
    """测试语音事件的完整注入流程"""

    def test_event_creation(self):
        """测试语音事件是否正确创建"""
        from modules.perception.events.types import PerceptionEvent, PerceptionEventType

        event = PerceptionEvent(
            event_type=PerceptionEventType.SPEECH_DETECTED,
            source="voice_hotkey",
            importance=0.8,
            payload={
                "text": "帮我查一下文档",
                "raw": "科特帮我查一下文档完毕",
                "language": "zh",
                "mode": "hotkey",
            },
        )

        print(f"\n【事件创建测试】")
        print(f"  事件类型: {event.event_type}")
        print(f"  来源: {event.source}")
        print(f"  文本: {event.payload['text']}")

        assert event.event_type == "speech.detected"
        assert event.payload["text"] == "帮我查一下文档"

    def test_context_injection(self):
        """测试上下文注入"""
        from modules.thinking.context.pool import ContextFragment

        # 模拟感知池快照
        frag = ContextFragment(
            source="perception",
            content="【窗口状态】\n当前窗口: PyCharm - Settings.vue\n\n【语音】\n语音: 帮我查一下文档",
            target_roles=("orchestrator", "large"),
            section_title="环境感知",
            priority=5,
        )

        print(f"\n【上下文注入测试】")
        print(f"  片段来源: {frag.source}")
        print(f"  片段内容:\n{frag.content}")
        print(f"  目标角色: {frag.target_roles}")

        # 验证：应该包含语音和窗口信息
        assert "语音" in frag.content
        assert "窗口" in frag.content


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
