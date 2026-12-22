"""轻量事件总线包（旧感知管线已由 Skydive 2.0 取代并移除）。

仅保留 `events/` 供桌宠语音管线与能力总线订阅/发布内部事件使用。
"""
from modules.perception.events.bus import PerceptionEventBus, get_event_bus
from modules.perception.events.types import PerceptionEvent, PerceptionEventType

__all__ = [
    "PerceptionEventBus",
    "get_event_bus",
    "PerceptionEvent",
    "PerceptionEventType",
]
