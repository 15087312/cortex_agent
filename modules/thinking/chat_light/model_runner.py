"""
ModelRunner — single-model execution engine.
Wraps LargeModelClient for single execution with streaming.
"""
from typing import Any, Callable, List, Optional

from infra.model.large_model_client import LargeModelClient
from infra.model.base_model import ChatMessage, ChatResponse
from config.settings import settings
from utils.logger import setup_logger

logger = setup_logger("model_runner")


class ModelRunner:
    """Wraps a LargeModelClient for single execution."""

# @link:block FnModulesThinkingChatLightModelRunnerInit_a7321c = Structure
    def __init__(self, client: LargeModelClient = None):
        self._client = client
        self._client_cfg: Optional[Any] = None  # 配置指纹（元组）或 None（懒建）
        if client is not None:
            # 显式注入的 client：调用方显式控制，记录当前配置指纹，不自动重建
            from infra.model.config_fingerprint import model_config_fingerprint
            self._client_cfg = model_config_fingerprint("large")
        else:
            # 懒建：None 表示首次访问需按当前配置构建
            self._client_cfg = None

# @link:block FnModulesThinkingChatLightModelRunnerClient_e947c5 = Structure
    @property
    def client(self) -> LargeModelClient:
        """懒建并缓存 LargeModelClient；模型配置（URL/Key/名称/格式）变更时自动重建，
        使设置页修改实时生效而无需重启。"""
        # 函数内 import：测试可 monkeypatch 源模块属性（模块级 from-import 绑定不可 mock）
        from infra.model.large_model_client import LargeModelClient
        from infra.model.config_fingerprint import (
            model_config_fingerprint, close_client_session,
        )
        cfg = model_config_fingerprint("large")
        if self._client is None:
            # 懒建：按当前配置构建
            self._client = LargeModelClient(enable_thinking=settings.LARGE_MODEL_ENABLE_THINKING)
            self._client_cfg = cfg
        elif self._client_cfg is None:
            # 显式注入的 client（未记录指纹）：尊重注入，仅记录当前指纹，不重建
            self._client_cfg = cfg
        elif self._client_cfg != cfg:
            # 配置变更：重建
            old = self._client
            self._client = LargeModelClient(enable_thinking=settings.LARGE_MODEL_ENABLE_THINKING)
            self._client_cfg = cfg
            close_client_session(old)
        return self._client

    # @link:block LightRun_Think = Think · Emit
    async def run(
        self,
        messages: List[dict],
        system_prompt: str,
        on_token: Optional[Callable[[str], None]] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        session_id: str = "",
    ) -> ChatResponse:
        """Execute a single model call with optional streaming.

        Args:
            messages: Conversation messages [{"role": ..., "content": ...}]
            system_prompt: System prompt text
            on_token: Optional callback for streaming tokens
            max_tokens: 覆盖全局 MODEL_MAX_TOKENS（调用方可传入激活角色的 model_params）
            temperature: 覆盖全局 MODEL_TEMPERATURE（同上）
            session_id: 会话 ID，用于捕获纯对话模式真实发送给 API 的上下文快照

        Returns:
            ChatResponse with assistant message
        """
        full_messages = [ChatMessage(role="system", content=system_prompt)]

        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role in ("user", "assistant", "system") and content:
                full_messages.append(ChatMessage(role=role, content=content))

        # 捕获纯对话模式真实发给模型 API 的完整 messages 与 system_prompt
        if session_id:
            try:
                from modules.thinking.context.preview import capture_context_snapshot
                capture_context_snapshot(
                    session_id,
                    system_prompt,
                    [],
                    messages=full_messages,
                    mode="chatonly",
                    turn=0,
                )
            except (ImportError, RuntimeError, AttributeError, KeyError, TypeError, ValueError) as _snap_err:
                logger.debug(f"[ChatLight] 捕获上下文快照跳过: {_snap_err}")

        # DEBUG: log what we're sending to the model
        for i, m in enumerate(full_messages):
            logger.debug(f"[MSG {i}] role={m.role} len={len(m.content or '')}")

        return await self.client.chat_stream(
            messages=full_messages,
            on_token=on_token,
            max_tokens=max_tokens if max_tokens is not None else settings.MODEL_MAX_TOKENS,
            temperature=temperature if temperature is not None else settings.MODEL_TEMPERATURE,
        )
