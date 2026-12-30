# @link:block
"""
Provider 基类 — 定义模型 API 适配器接口
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional


# @link:block FnConfigProvidersBaseExtractReasoningText_17d8f5 = Structure
def extract_reasoning_text(message: Dict[str, Any]) -> str:
    """从 OpenAI/OpenRouter 的 message/delta 中提取推理文本。

    兼容三种返回形态：
    - DeepSeek 原生：``reasoning_content``
    - OpenRouter 归一化：``reasoning``
    - OpenRouter 结构化：``reasoning_details``（reasoning.text / reasoning.summary）

    只提取可见文本；encrypted 类型没有明文，直接跳过。
    """
    if not isinstance(message, dict):
        return ""
    for key in ("reasoning_content", "reasoning"):
        value = message.get(key)
        if isinstance(value, str) and value:
            return value
    details = message.get("reasoning_details")
    if isinstance(details, str):
        return details
    if not isinstance(details, list):
        return ""
    parts: List[str] = []
    for item in details:
        if isinstance(item, str):
            parts.append(item)
            continue
        if not isinstance(item, dict):
            continue
        # reasoning.text / reasoning.summary 的文本字段；不同 provider 可能用 text/summary
        text = item.get("text") or item.get("summary")
        if isinstance(text, str) and text:
            parts.append(text)
    return "".join(parts)


# 统一的"reasoning 对象"网关主机集合（OpenRouter / Numes / xship 等聚合/兼容网关）。
# 这些网关不支持 DeepSeek 原生 thinking / reasoning_effort 字段，统一使用
# reasoning: {enabled, effort} 传递推理强度，且响应里推理在 reasoning / reasoning_details。
REASONING_OBJECT_GATEWAY_HOSTS = frozenset({
    "openrouter.ai",
    "api.numes.ai",
    "ai.xship.top",
})


def is_reasoning_object_gateway(base_url: str) -> bool:
    """判断 base_url 是否属于使用 reasoning 对象传递推理强度的聚合/兼容网关。"""
    base = (base_url or "").lower()
    return any(host in base for host in REASONING_OBJECT_GATEWAY_HOSTS)


@dataclass
class ProviderSpec:
    """供应商目录条目（opencode 风格）

    描述一个供应商如何接入：默认端点、协议格式、默认模型、认证方式等。
    用户只需按 name 配置，即可自动获得 base_url / 格式 / 默认模型。
    """

    name: str
    base_url: str = ""
    api_format: str = "openai"
    default_model: str = ""
    env_key: str = ""
    auth_header: str = "Authorization"  # 认证头名（Provider 内可覆盖）
    auth_prefix: str = "Bearer "  # 认证值前缀
    openai_compatible: bool = True  # 是否支持 OpenAI /chat/completions 格式
    supports_tools: bool = True
    supports_streaming: bool = True
    supports_reasoning: bool = False  # 是否支持推理内容（reasoning_content）
    doc: str = ""
    aliases: List[str] = field(default_factory=list)


class ProviderBase(ABC):
    """模型 API 适配器基类

    每个子类封装一种 API 格式的差异：
    - 请求头（auth 方式）
    - 请求体组装
    - 响应解析
    """

    #: 适配器对应的协议格式名（如 openai / anthropic / gemini / azure / bedrock / cohere / ollama / dashscope）
    format_name: str = "openai"

    #: OpenRouter 上游供应商偏好（逗号分隔的 order 列表）。仅 OpenAIProvider
    #: 会读它；声明在基类是为了让客户端可以无条件注入而不用类型断言。
    openrouter_supplier: str = ""

# @link:block FnConfigProvidersBaseInit_72ab35 = Structure
    def __init__(self, api_key: str, base_url: str, model_name: str):
        self.api_key = api_key
        self.base_url = base_url
        self.model_name = model_name

    # @link:block ProviderBase_BuildHeaders = Think
    @abstractmethod
    def build_headers(self) -> Dict[str, str]:
        """构建请求头"""

    # @link:block ProviderBase_BuildRequest = Emit
    @abstractmethod
    def build_request(
        self,
        messages: List[Dict[str, Any]],
        max_tokens: int,
        temperature: float,
        tools: Optional[List[Dict]] = None,
        tool_choice: Optional[Any] = None,
        stream: bool = False,
        top_p: Optional[float] = None,
        reasoning_effort: str = "",  # 推理强度（DeepSeek 专用，其他 Provider 忽略）
    ) -> Dict[str, Any]:
        """构建请求体"""

    # @link:block ProviderBase_ParseResponse = Emit
    @abstractmethod
    def parse_response(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """解析响应，返回标准化格式 {content, tool_calls, finish_reason, usage}"""

    # @link:block ProviderBase_ChatUrl = Think
    @abstractmethod
    def chat_url(self) -> str:
        """返回 chat completions 端点 URL"""

    # @link:block ProviderBase_ParseStreamLine = Emit
    @abstractmethod
    def parse_stream_line(self, line: str) -> Optional[Dict[str, Any]]:
        """解析 SSE 流的一行，返回增量 delta 或 None"""
