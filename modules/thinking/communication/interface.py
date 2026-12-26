"""Communication module interface facade."""
from __future__ import annotations

from typing import Any, Callable, Protocol, runtime_checkable

from modules.thinking.communication.message_bus import Message, MessageType


@runtime_checkable
class MessageBusPort(Protocol):
# @link:block FnModulesThinkingCommunicationInterfaceSend_f4e6f7 = Structure
    async def send(self, message: Message) -> str: ...
# @link:block FnModulesThinkingCommunicationInterfaceReceive_acc6b8 = Structure
    async def receive(self, recipient: str, limit: int = 10, *, include_durable: bool = True,
                      delegation_ids: tuple[str, ...] | None = None) -> Any: ...
    async def ack(self, message: Message) -> bool: ...
    async def nack(self, message: Message, *, delay: float | None = None) -> bool: ...
    async def renew(self, message: Message) -> bool: ...
# @link:block FnModulesThinkingCommunicationInterfaceSubscribe_7f5792 = Structure
    async def subscribe(self, recipient: str, callback: Callable) -> None: ...
# @link:block FnModulesThinkingCommunicationInterfaceUnsubscribe_a8b745 = Structure
    async def unsubscribe(self, recipient: str, callback: Callable) -> None: ...


# @link:block FnModulesThinkingCommunicationInterfaceGetMessageBusPort_43c48d = Structure
def get_message_bus_port() -> MessageBusPort:
    """Return the default message bus through the module facade."""
    from modules.thinking.communication.message_bus import get_message_bus

    return get_message_bus()


__all__ = ["Message", "MessageType", "MessageBusPort", "get_message_bus_port"]
