"""思考编排边界的协议端口。"""
from __future__ import annotations

from typing import Any, Dict, Protocol, Tuple


class ActivityNotifierPort(Protocol):
    """通知可选观察者发生了用户可见的活动。"""

# @link:block FnModulesThinkingPortsNotifyActivity_aa7971 = Structure
    def notify_activity(self) -> None:
        """如果运行时支持，则发出活动通知。"""


class SecurityPort(Protocol):
    """编排器使用的输入安全验证。"""

# @link:block FnModulesThinkingPortsValidateInput_5f0038 = Structure
    def validate_input(self, user_input: str) -> Tuple[bool, str]:
        """返回是否允许输入以及可选的错误消息。"""


class GuidancePort(Protocol):
    """生成前专家指导提供者。"""

# @link:block FnModulesThinkingPortsRun_be8b60 = Structure
    async def run(self, user_input: str, owner_id: str = "large_primary", session_id: str = "") -> Dict[str, Any]:
        """为当前用户输入返回专家指导。"""


class OutputReviewPort(Protocol):
    """最终响应清理、专家审查和输出验证。"""

# @link:block FnModulesThinkingPortsReview_6f6f99 = Structure
    async def review(self, raw_response: str, user_input: str = "") -> str:
        """返回经过审查和验证后的用户可见响应。"""
