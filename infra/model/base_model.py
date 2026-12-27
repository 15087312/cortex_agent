"""
模型调用基类 - 统一接口定义
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, Optional, List, Callable
import aiohttp
import json
import re
import ssl
from datetime import datetime

from utils.logger import setup_logger
logger = setup_logger("model_client")


# @link:block FnInfraModelBaseModelNormalizeApiKey_273184 = Structure
def _normalize_api_key(key: str) -> str:
    """规范化 API key — 去掉手工配置时多写的 "Bearer " 前缀。

    客户端在构建请求头时统一补 `Bearer {api_key}`；若配置里已经写了
    `Bearer nvapi-...`/`Bearer sk-...`，会得到 `Bearer Bearer ...` 导致 401。
    这里在入口处做一次归一，防止此类配置错误（对 Anthropic 的 x-api-key 同样无害）。
    """
    if not key:
        return key
    k = (key or "").strip()
    if k.lower().startswith("bearer "):
        return k[len("bearer "):].strip()
    return k


# ---------------------------------------------------------------------------
# 数据类 — 原生工具调用
# ---------------------------------------------------------------------------

@dataclass
class ToolCall:
    """模型返回的工具调用指令"""
    id: str = ""
    name: str = ""
    arguments: str = "{}"
    type: str = "function"

# @link:block FnInfraModelBaseModelToDict_bba214 = Structure
    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "arguments": self.arguments,
            "type": self.type,
        }

# @link:block FnInfraModelBaseModelFromDict_a59662 = Structure
    @classmethod
    def from_dict(cls, d: dict) -> "ToolCall":
        return cls(
            id=d.get("id", ""),
            name=d.get("name", ""),
            arguments=d.get("arguments", "{}"),
            type=d.get("type", "function"),
        )


@dataclass
class ChatMessage:
    """聊天消息 (含工具调用与多模态图片支持)"""
    role: str  # system / user / assistant / tool
    content: Optional[str] = None
    tool_calls: Optional[List[ToolCall]] = None
    name: Optional[str] = None        # DashScope: tool role 时标识函数名
    tool_call_id: Optional[str] = None  # OpenAI: tool role 时关联 tool_call
    reasoning_content: Optional[str] = None  # thinking模式下的推理内容
    images: Optional[List[str]] = None  # 标准多模态图片 dataURL 列表（仅随当前请求发送，不落库）
    is_context_summary: bool = False  # 内部标记：该 system 消息是滚动摘要（不参与再总结/不回传 API）
    db_id: str = ""  # 内部标记：对应的持久化消息 ID（滚动摘要水位线用，不回传 API）
    db_created_at: str = ""  # 内部标记：对应的持久化消息时间戳（不回传 API）

# @link:block FnInfraModelBaseModelToDict_281374 = Structure
    def to_dict(self) -> dict:
        d: dict = {
            "role": self.role,
            "content": self.content,
            "name": self.name,
            "tool_call_id": self.tool_call_id,
            "reasoning_content": self.reasoning_content,
        }
        if self.images:
            d["images"] = list(self.images)
        if self.tool_calls:
            d["tool_calls"] = [tc.to_dict() for tc in self.tool_calls]
        if self.is_context_summary:
            d["is_context_summary"] = True
        if self.db_id:
            d["db_id"] = self.db_id
        if self.db_created_at:
            d["db_created_at"] = self.db_created_at
        return d

# @link:block FnInfraModelBaseModelFromDict_a5d767 = Structure
    @classmethod
    def from_dict(cls, d: dict) -> "ChatMessage":
        tool_calls = None
        if d.get("tool_calls"):
            tool_calls = [ToolCall.from_dict(tc) for tc in d["tool_calls"]]
        return cls(
            role=d.get("role", ""),
            content=d.get("content"),
            name=d.get("name"),
            tool_call_id=d.get("tool_call_id"),
            reasoning_content=d.get("reasoning_content"),
            images=list(d["images"]) if d.get("images") else None,
            is_context_summary=bool(d.get("is_context_summary", False)),
            db_id=str(d.get("db_id", "") or ""),
            db_created_at=str(d.get("db_created_at", "") or ""),
            tool_calls=tool_calls,
        )


@dataclass
class ChatResponse:
    """聊天响应 — 可能包含文本和/或工具调用"""
    message: ChatMessage
    finish_reason: str = "stop"
    usage: Optional[Dict[str, int]] = None


def parse_image_dataurl(dataurl: str) -> tuple:
    """把 dataURL 拆成 (media_type, base64)；非 dataURL 视为裸 base64。"""
    if isinstance(dataurl, str) and dataurl.startswith("data:"):
        try:
            head, b64 = dataurl.split(",", 1)
            media_type = head[5:].split(";", 1)[0] or "image/jpeg"
            return media_type, b64
        except (TypeError, ValueError, KeyError, AttributeError, IndexError):
            return "image/jpeg", dataurl
    return "image/jpeg", dataurl


def consume_turn_images_for_tier(tier: str = "large") -> Optional[List[str]]:
    """按模型层级读取并一次性消费当前回合图片。

    当对应层级的 `*_MODEL_ENABLE_IMAGE` 关闭时返回 None（仍清空 contextvar 防残留）。
    """
    from config.settings import settings
    from infra.tool_manager.service_registry import get_capability

    tier_l = str(tier or "large").lower()
    if tier_l in ("supervisor", "medium"):
        enabled = bool(getattr(settings, "MEDIUM_MODEL_ENABLE_IMAGE", True))
    elif tier_l in ("expert", "small"):
        enabled = bool(getattr(settings, "SMALL_MODEL_ENABLE_IMAGE", True))
    else:
        enabled = bool(getattr(settings, "LARGE_MODEL_ENABLE_IMAGE", True))

    try:
        factory = get_capability("turn_images")
        if factory is None:
            return None
        get_turn_images, clear_turn_images = factory()
        turn_images = get_turn_images()
        if turn_images:
            clear_turn_images()
        return turn_images if (enabled and turn_images) else None
    except Exception:
        return None


def attach_turn_images_to_api_messages(
    api_messages: List[Dict[str, Any]],
    api_format: str,
    turn_images: Optional[List[str]],
) -> None:
    """将当前回合图片挂载到最后一个纯文本 user 消息上（原地修改，兼容 OpenAI & Anthropic）。"""
    if not turn_images:
        return
    for msg in reversed(api_messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if content is not None and not isinstance(content, str):
            continue
        if api_format == "anthropic":
            blocks: List[Dict[str, Any]] = []
            if content:
                blocks.append({"type": "text", "text": content})
            for img in turn_images:
                media, b64 = parse_image_dataurl(img)
                blocks.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": media, "data": b64},
                })
            msg["content"] = blocks
        else:
            blocks = []
            if content:
                blocks.append({"type": "text", "text": content})
            for img in turn_images:
                blocks.append({"type": "image_url", "image_url": {"url": img}})
            msg["content"] = blocks
        break


class BaseModelClient(ABC):
    """模型调用基类"""
    
# @link:block FnInfraModelBaseModelInit_7f4be5 = Structure
    def __init__(self, api_key: str, api_url: str, timeout: int = 30, allow_empty: bool = False):
        if not allow_empty and not api_key:
            raise ValueError("API key 不能为空")
        if not allow_empty and not api_url:
            raise ValueError("API URL 不能为空")

        self.api_key = _normalize_api_key(api_key)
        self.api_url = api_url
        self.timeout = timeout
        self._session: Optional[aiohttp.ClientSession] = None
        self._request_count = 0
        self._last_request_time: Optional[datetime] = None
        self._total_tokens_used = 0
        self.supports_native_tools: bool = False
    
# @link:block FnInfraModelBaseModelGenerate_135852 = Structure
    @abstractmethod
    async def generate(self, prompt: str, **kwargs) -> str:
        """生成响应（纯文本，无工具支持）

        Args:
            prompt: 输入提示词
            **kwargs: 额外参数（如 max_tokens, temperature 等）

        Returns:
            生成的响应文本

        Raises:
            Exception: API 请求失败或超时时抛出异常
        """
        pass

# @link:block FnInfraModelBaseModelChat_04e88f = Structure
    async def chat(
        self,
        messages: List[ChatMessage],
        tools: Optional[List[Dict]] = None,
        **kwargs,
    ) -> ChatResponse:
        """带原生工具调用的对话生成（可选覆盖）

        默认实现回退到 generate()，仅保留文本响应。
        子类（如 LargeModelClient）应覆盖此方法以支持原生工具调用。

        Args:
            messages: 消息列表（system / user / assistant / tool）
            tools: API 工具描述列表（JSON Schema 格式）
            **kwargs: 额外参数

        Returns:
            ChatResponse 包含文本和/或 tool_calls
        """
        # 默认回退：仅取最后一条 user 消息调用 generate()
        last_content = next(
            (m.content for m in reversed(messages) if m.content),
            "",
        )
        # generate() 的 system_prompt 为必填参数（不做人设兜底）：
        # 优先取调用方显式传入的，否则从 messages 的 system 消息提取；都没有则报错。
        system_prompt = kwargs.pop("system_prompt", None)
        if system_prompt is None:
            system_parts = [
                m.content for m in messages
                if m.role == "system" and m.content
            ]
            system_prompt = "\n\n".join(system_parts) if system_parts else None
        if system_prompt is None:
            raise TypeError(
                "chat() 兜底调用 generate() 需要 system_prompt："
                "请显式传入，或为 messages 提供 system 消息"
            )
        text = await self.generate(last_content, system_prompt=system_prompt, **kwargs)
        return ChatResponse(
            message=ChatMessage(role="assistant", content=text),
        )

# @link:block FnInfraModelBaseModelChatStream_dd980b = Structure
    async def chat_stream(
        self,
        messages: List[ChatMessage],
        tools: Optional[List[Dict]] = None,
        on_token: Optional[Callable[[str], None]] = None,
        **kwargs,
    ) -> ChatResponse:
        """流式对话生成 — 每收到一个 token 调用 on_token 回调

        默认实现回退到非流式 chat()，收到完整结果后一次性调用 on_token。
        子类应覆盖此方法以支持真正的 token 级流式输出。

        Args:
            messages: 消息列表
            tools: API 工具描述列表
            on_token: 每个文本 token 到达时的回调 (chunk: str) -> None
            **kwargs: 额外参数

        Returns:
            ChatResponse — 完整响应（含 tool_calls）
        """
        response = await self.chat(messages, tools=tools, **kwargs)
        if on_token and response.message.content:
            on_token(response.message.content)
        return response

# @link:block FnInfraModelBaseModelHealthCheck_dce4bd = Structure
    @abstractmethod
    async def health_check(self) -> bool:
        """健康检查
        
        Returns:
            服务是否可用
        """
        pass
    
# @link:block FnInfraModelBaseModelCreateSslContext_92bf4e = Structure
    @staticmethod
    def _create_ssl_context() -> ssl.SSLContext:
        """创建兼容的 SSL 上下文。

        针对 Python 3.13 + OpenSSL 3.6 环境做兼容处理。

        根因分析："SSL record layer failure (_ssl.c:2658)" 是 OpenSSL 3.6 的协议层
        错误，在以下场景触发：
        - ssl.create_default_context() 继承了系统 CACertBundle + 平台默认选项，
          OpenSSL 3.6 在某些 TLS 1.3 会话票据/0-RTT 场景下会产生无法解析的记录
        - 部分 API 网关（如阿里云/Cloudflare）返回的 TLS 记录格式与 OpenSSL 3.6
          的严格解析逻辑不完全兼容

        修复：不依赖 create_default_context() 的平台默认行为，而是显式构造
        SSLContext，只设置必要的证书验证和密码套件，避免 OpenSSL 3.6 的
        实验性特性（0-RTT、early data、session ticket eager processing）干扰。
        """
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.maximum_version = ssl.TLSVersion.TLSv1_3
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED

        # 使用 certifi 加载系统 CA 证书（跨平台可靠，覆盖 anaconda/homebrew 等非标准路径）
        try:
            import certifi as _certifi
            ctx.load_verify_locations(cafile=_certifi.where())
        except Exception as e:
            # CA 信任集被静默换掉会影响所有HTTPS请求的安全性/连通性
            logger.warning(f"certifi CA 加载失败，改用系统默认证书: {e}")
            ctx.load_default_certs(ssl.Purpose.SERVER_AUTH)

        # 安全的密码套件子集（移除 PSK/SRP 等非对称认证套件，避免干扰）
        # 使用 DEFAULT + @SECLEVEL=1 放宽 OpenSSL 3.6 对部分密码套件的限制
        try:
            ctx.set_ciphers('DEFAULT:@SECLEVEL=1')
        except ssl.SSLError as _swallowed_err:
            logger.debug(f"[_create_ssl_context] ignored ssl.SSLError: {_swallowed_err}")

        return ctx

# @link:block FnInfraModelBaseModelGetSession_1588c7 = Structure
    async def _get_session(self) -> aiohttp.ClientSession:
        """获取或创建 HTTP session"""
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.timeout)
            ssl_ctx = self._create_ssl_context()
            # force_close=False（默认）：复用 keep-alive 连接提升性能。
            # 若服务端关闭连接后客户端仍尝试复用，可能引发 SSL 记录层报错。
            # 如果此类错误高频出现，可改为 force_close=True 禁用连接复用，
            # 但需注意这会增加 TCP 握手开销（约 1-RTT）。
            connector = aiohttp.TCPConnector(
                ssl=ssl_ctx,
                enable_cleanup_closed=True,
            )
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                connector=connector,
                trust_env=True,
            )
        return self._session

# @link:block FnInfraModelBaseModelResetSession_fd0f49 = Structure
    def _reset_session(self):
        """关闭并重置 session，用于 SSL 等连接错误后重建"""
        if self._session and not self._session.closed:
            try:
                # 不 await close：保留 task 强引用，避免被 GC 中途回收导致 Unclosed client session
                import asyncio
                task = asyncio.create_task(self._session.close())
                _closing_session_tasks = getattr(type(self), "_closing_session_tasks", None)
                if _closing_session_tasks is None:
                    _closing_session_tasks = set()
                    type(self)._closing_session_tasks = _closing_session_tasks
                _closing_session_tasks.add(task)
                task.add_done_callback(_closing_session_tasks.discard)
            except Exception as _swallowed_err:
                logger.debug(f"[_reset_session] ignored Exception: {_swallowed_err}")
        self._session = None
    
# @link:block FnInfraModelBaseModelClose_5c36e1 = Structure
    async def close(self):
        """关闭连接"""
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    # ------------------------------------------------------------------
    # API 格式检测 + Anthropic 共享辅助方法
    # ------------------------------------------------------------------

# @link:block FnInfraModelBaseModelDetectApiFormat_817a09 = Structure
    @staticmethod
    def detect_api_format(url: str) -> str:
        """从 URL 自动检测 API 格式: dashscope / openai / anthropic"""
        if not url:
            return "openai"
        url_lower = url.lower()
        if "dashscope" in url_lower:
            return "dashscope"
        if "anthropic" in url_lower or "claude" in url_lower:
            return "anthropic"
        if any(k in url_lower for k in ("openai", "v1/chat", "v1/completions")):
            return "openai"
        return "openai"

# @link:block FnInfraModelBaseModelToolsToAnthropic_91c335 = Structure
    def _tools_to_anthropic(self, tools: List[Dict]) -> List[Dict]:
        """将 OpenAI 格式工具列表转为 Anthropic 格式"""
        result = []
        for t in tools:
            func = t.get("function", t)
            result.append({
                "name": func.get("name", ""),
                "description": func.get("description", ""),
                "input_schema": func.get("parameters", func.get("input_schema", {})),
            })
        return result
    
# @link:block FnInfraModelBaseModelLogRequest_94eac3 = Structure
    def _log_request(self, method: str, url: str, payload_size: int = 0):
        """记录每次模型 API 请求（POST 日志）"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        logger.info(
            f"[API REQUEST #{self._request_count + 1}] {now} | "
            f"{method} {url} | payload={payload_size}B"
        )

# @link:block FnInfraModelBaseModelLogPayload_21613a = Structure
    @staticmethod
    def _redact_for_log(obj: Any) -> Any:
        """日志脱敏：按 key 名屏蔽凭据，并对常见密钥串做模式替换。"""
        sensitive = ("api_key", "apikey", "authorization", "token", "secret", "password", "credential")
        if isinstance(obj, dict):
            return {
                k: ("***REDACTED***" if any(p in str(k).lower() for p in sensitive)
                    else BaseModelClient._redact_for_log(v))
                for k, v in obj.items()
            }
        if isinstance(obj, list):
            return [BaseModelClient._redact_for_log(v) for v in obj]
        if isinstance(obj, str):
            obj = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "sk-***REDACTED***", obj)
            obj = re.sub(r"(Bearer\s+)[A-Za-z0-9._-]{8,}", r"\1***REDACTED***", obj)
            return obj
        return obj

    def _log_payload(self, payload: dict):
        """记录请求体（INFO 级别），凭据字段与密钥串自动脱敏。

        tools 字段压缩为单行，避免超大工具定义刷屏；
        system 提示词保留以便排查 prompt 相关问题。
        """
        # 复制 + 脱敏一份，不影响原始 payload
        log_data = BaseModelClient._redact_for_log(
            {k: v for k, v in payload.items() if k != "tools"}
        )
        tools = payload.get("tools")

        main_part = json.dumps(log_data, ensure_ascii=False, indent=2)

        model_name = log_data.get("model", "") if isinstance(log_data, dict) else ""
        msg_count = len(payload.get("messages") or []) if isinstance(payload, dict) else 0
        tool_count = len(tools) if tools else 0
        logger.info(
            f"[API PAYLOAD #{self._request_count + 1}] model={model_name} messages={msg_count} tools={tool_count}"
        )
        if tools:
            tools_line = json.dumps(tools, ensure_ascii=False, separators=(',', ':'))
            if len(tools_line) > 200:
                tools_line = tools_line[:200] + f"...] ({len(tools)} tools, {len(json.dumps(tools))}B)"
            logger.debug(
                f"[API PAYLOAD #{self._request_count + 1}]\n{main_part}\n"
                f"\"tools\": {tools_line}"
            )
        else:
            logger.debug(f"[API PAYLOAD #{self._request_count + 1}]\n{main_part}")

# @link:block FnInfraModelBaseModelLogResponseBody_b51a31 = Structure
    def _log_response_body(self, status: int, elapsed_ms: float, text: str, tokens: int = 0):
        """记录响应元数据（INFO）与完整响应体（DEBUG）"""
        logger.info(
            f"[API RESPONSE #{self._request_count + 1}] status={status} elapsed={elapsed_ms:.0f}ms tokens={tokens} len={len(text or '')}"
        )
        logger.debug(f"[API RESPONSE BODY #{self._request_count + 1}]\n{text}")

# @link:block FnInfraModelBaseModelAenter_cf31a4 = Structure
    async def __aenter__(self):
        return self
    
# @link:block FnInfraModelBaseModelAexit_1b6731 = Structure
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()
