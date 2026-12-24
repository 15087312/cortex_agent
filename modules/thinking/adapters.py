"""思考编排端口的默认适配器。"""
from __future__ import annotations

from typing import Any, Dict, Tuple

from utils.logger import setup_logger

logger = setup_logger("thinking_adapters")


class DifferenceDetectorActivityNotifier:
    """由感知系统支持的活动通知器 — 通知 idle timer 用户正在活动"""

# @link:block FnModulesThinkingAdaptersNotifyActivity_4823ba = Structure
    def notify_activity(self) -> None:
        try:
            # 经端口取用：避免 thinking → perception 模块边（notify 是旁路通知，
            # 缺失时静默降级即可，不影响主流程）
            from infra.ports import resolve

            detector = resolve("perception.activity_notifier")
            if detector is not None:
                detector.notify_activity()
        except (ImportError, RuntimeError, AttributeError, TypeError, ValueError) as e:
            logger.debug(f"[活动通知] 差异检测器通知失败 (非致命): {e}")


class SecurityApiAdapter:
    """由 SecurityAPI 支持的安全端口。"""

# @link:block FnModulesThinkingAdaptersValidateInput_31d1fc = Structure
    def validate_input(self, user_input: str) -> Tuple[bool, str]:
        try:
            from infra.security_gate import get_security_api

            api = get_security_api()
            return api.validate_input(user_input)
        except (ImportError, RuntimeError, AttributeError, KeyError, TypeError, ValueError) as e:
            logger.warning(f"[安全] 验证异常，拒绝输入: {e}")
            return False, f"[安全系统异常] 输入验证失败: {e}"


# @link:block Adapter_GuidanceThink = Think
class PreGenExpertGuidanceAdapter:
    """由良知系统支持的指导端口。"""

# @link:block FnModulesThinkingAdaptersRun_dca5d8 = Structure
    async def run(self, user_input: str, owner_id: str = "large_primary") -> Dict[str, Any]:
        try:
            from modules.thinking.conscience import get_conscience, get_mental_model_client

            client = get_mental_model_client()
            conscience = get_conscience()
            conscience._model_client = client
            thoughts = await conscience.think(user_input, owner_id=owner_id)
            return {"inner_thoughts": thoughts} if thoughts else {}
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.warning(f"良知系统失败: {e}")
            return {}


class OutputSystemReviewAdapter:
    """由 OutputSystem 支持的输出审查端口。"""

# @link:block FnModulesThinkingAdaptersReview_d52635 = Structure
    async def review(self, raw_response: str, user_input: str = "") -> str:
        """只做输出清洗（格式化），不做安全拦截。

        安全拦截由 SecurityMonitor 在 Blackboard 层面处理，
        OutputSystem 只负责统一输出格式。
        """
        if not raw_response:
            return ""

        try:
            # 清洗是纯函数，实现放在 infra：think 无需 import output_system，
            # 两侧共用同一份规则，不会漂移。
            from infra.text_cleanup import clean_response
            return clean_response(raw_response)
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.debug(f"[输出清洗] clean_response 失败，使用原始响应: {e}")
            return raw_response
