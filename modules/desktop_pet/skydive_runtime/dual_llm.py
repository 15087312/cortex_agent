"""统一 Fast（关思考流式）+ Slow（低思考反思）双模多模态视觉客户端。

移植自 MiG-NJU/MiniSkydive (`src/skydive_agent/llm/client.py`, Apache-2.0)，适配 Cortex 视觉配置：
1. `call_fast_action(messages)`：
   - 复用同一条 `SharedKVCacheMemory` 不可变前缀多轮 `messages`；
   - 显式关闭思考（`chat_template_kwargs: {"enable_thinking": False}`），流式接收增量并记录 TTFT 与缓存命中 token；
2. `call_slow_reflect(messages)`：
   - 共享 100% 同一条不可变前缀多轮 `messages`，确保 Fast <-> Slow 切换吃满 KV-Cache / Prompt Cache；
   - 开启低思考（`enable_thinking=True`, `reasoning_effort="low"`, `response_format={"type": "json_object"}`），
     若推理耗尽 token 未闭合 JSON，自动触发无思考救援补全严格 JSON；
3. 仅对回环地址（`127.0.0.1`/`localhost`/`::1`）在独立 httpx 客户端启用 `trust_env=False`，
   绝不修改全局 `NO_PROXY`（避免在 macOS 上屏蔽 `urllib.request.getproxies_macosx_sysconf()` 系统代理）。
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, AsyncIterator, Dict, List, Optional, Tuple
from urllib.parse import urlparse, urlsplit, urlunsplit

import httpx

from utils.logger import setup_logger

logger = setup_logger("skydive_dual_llm")


def _is_loopback_url(url: str) -> bool:
    """判断目标 URL 是否本机回环地址，仅对回环地址绕过系统代理。"""
    try:
        host = (urlparse(url or "").hostname or "").strip().lower()
    except Exception:
        return False
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


_SECRET_SCRUB_RE = re.compile(
    r"(Bearer\s+)[A-Za-z0-9._\-]{8,}"
    r"|\b(sk-[A-Za-z0-9_\-]{12,})\b"
    r"|\b(AIza[A-Za-z0-9_\-]{20,})\b"
    r"|(Basic\s+)[A-Za-z0-9+/=]{8,}"
    r"|((?:api[_-]?key|access_token|token)=)[^&\s'\"]{6,}"
    r"|(X-API-Key\s*:\s*)[^\s,;'\"]{6,}",
    re.I,
)


def _redact_error_text(text: str, max_len: int = 260) -> str:
    def _sub(m: re.Match) -> str:
        prefix = m.group(1) or m.group(4) or m.group(5) or m.group(6)
        if prefix:
            return f"{prefix}***"
        if m.group(2):
            return "sk-***"
        return "AIza***"
    cleaned = _SECRET_SCRUB_RE.sub(_sub, str(text or ""))
    return cleaned[:max_len]


def _sanitize_ascii(val: str, *, field_name: str = "") -> str:
    raw = (val or "").strip()
    cleaned = "".join(ch for ch in raw if 32 <= ord(ch) <= 126)
    if field_name and len(cleaned) != len(raw):
        logger.warning("[DualLLM] 字段 %s 含有非 ASCII 字符（已剔除 %d 个字符）", field_name, len(raw) - len(cleaned))
    return cleaned


@dataclass
class DualLLMResult:
    content: str
    reasoning_content: str = ""
    elapsed_ms: float = 0.0
    ttft_ms: Optional[float] = None
    usage: Dict[str, Any] = field(default_factory=dict)
    model: str = ""
    mode: str = "fast"  # "fast" | "slow"


class DualModeVisionLLM:
    """Fast（无思考低延迟）与 Slow（低思考反思）共享同一 KV-Cache 前缀的统一视觉客户端。"""

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        fast_model: Optional[str] = None,
        slow_model: Optional[str] = None,
        dialect: Optional[str] = None,
        timeout_s: float = 5.0,
        action_max_tokens: int = 1024,
        reflect_max_tokens: int = 1536,
        reflect_reasoning_effort: str = "low",
        session_id: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ):
        self._explicit_base_url = base_url
        self._explicit_api_key = api_key
        self._explicit_fast_model = fast_model
        self._explicit_slow_model = slow_model
        self._explicit_dialect = dialect
        self.timeout_s = max(1.0, min(60.0, float(timeout_s)))
        self.action_max_tokens = max(64, int(action_max_tokens))
        self.reflect_max_tokens = max(256, int(reflect_max_tokens))
        self.reflect_reasoning_effort = (reflect_reasoning_effort or "low").strip().lower()
        self.session_id = session_id or f"skydive_{uuid.uuid4().hex[:12]}"
        self._owns_client = http_client is None
        self._client = http_client
        self._client_direct: Optional[httpx.AsyncClient] = None
        self.last_usage: Dict[str, Any] = {}
        self.last_ttft_ms: Optional[float] = None
        self.server_max_model_len: Optional[int] = None
        self._probed_max_model_len: bool = False

    def _resolve_config(self) -> Dict[str, str]:
        from config.settings import settings

        # 优先使用 PetStore 中已配置的 OpenRouter（如 deepseek/deepseek-v4.1-flash），避免依赖可能离线/超时的本地推理服务。
        pet_url = ""
        pet_key = ""
        pet_model = ""
        pet_provider = ""
        if not (self._explicit_base_url or self._explicit_api_key or self._explicit_fast_model):
            try:
                from modules.desktop_pet.store import PetStore

                pcfg = PetStore.get_instance().get_config()
                cand_url = str(pcfg.get("api_url") or "").strip()
                cand_key = str(pcfg.get("api_key") or "").strip()
                cand_model = str(pcfg.get("api_model") or "").strip()
                cand_provider = str(pcfg.get("api_provider") or "").strip().lower()
                if cand_key and cand_model and ("openrouter" in cand_url.lower() or "openrouter" in cand_provider):
                    pet_url = cand_url
                    pet_key = cand_key
                    pet_model = cand_model
                    pet_provider = "openrouter"
            except Exception as _exc:
                logger.debug("[_resolve_config] 读取 PetStore OpenRouter 配置跳过: %s", _exc)

        raw_url = (
            self._explicit_base_url
            or pet_url
            or getattr(settings, "effective_vision_api_url", "")
            or getattr(settings, "VISION_API_URL", "")
            or getattr(settings, "OPENAI_API_BASE_URL", "")
            or ""
        ).strip()
        raw_key = (
            self._explicit_api_key
            or pet_key
            or getattr(settings, "effective_vision_api_key", "")
            or getattr(settings, "VISION_API_KEY", "")
            or ""
        ).strip()
        fast_m = (
            self._explicit_fast_model
            or os.environ.get("SKYDIVE_FAST_VISION_MODEL")
            or pet_model
            or getattr(settings, "effective_vision_api_model", "")
            or getattr(settings, "VISION_API_MODEL", "")
            or ""
        ).strip()
        # Slow 默认与 Fast 用同一个模型，以最大化服务端 KV-Cache 前缀命中；也可通过 SKYDIVE_DEEP_VISION_MODEL 单独指定
        slow_m = (
            self._explicit_slow_model
            or os.environ.get("SKYDIVE_DEEP_VISION_MODEL")
            or getattr(settings, "SKYDIVE_DEEP_VISION_MODEL", "")
            or fast_m
        ).strip()
        fmt = (
            self._explicit_dialect
            or pet_provider
            or getattr(settings, "VISION_API_FORMAT", "")
            or "openai"
        ).strip().lower()
        return {
            "base_url": _sanitize_ascii(raw_url, field_name="base_url").rstrip("/"),
            "api_key": _sanitize_ascii(raw_key, field_name="api_key"),
            "fast_model": fast_m,
            "slow_model": slow_m or fast_m,
            "dialect": fmt,
        }

    def is_openai_compatible(self) -> bool:
        cfg = self._resolve_config()
        if not cfg["base_url"] or not cfg["api_key"] or not cfg["fast_model"]:
            return False
        return cfg["dialect"] in ("openai", "deepseek", "dashscope", "openrouter", "vllm", "qwen", "")

    def _endpoint(self, base_url: str) -> str:
        parts = urlsplit(base_url)
        path = parts.path.rstrip("/")
        if not path.endswith("/chat/completions"):
            path = f"{path}/chat/completions"
        return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))

    def _headers(self, api_key: str) -> Dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "X-SkyDive-Session-Id": _sanitize_ascii(self.session_id) or "default",
        }
        if api_key:
            h["Authorization"] = f"Bearer {api_key}"
        return h

    def _get_client(self, base_url: str = "") -> httpx.AsyncClient:
        # 外部注入的测试 client 直接复用；真实运行按是否回环分开缓存，不污染全局 os.environ["NO_PROXY"]
        if not self._owns_client and self._client is not None:
            return self._client
        if _is_loopback_url(base_url):
            if self._client_direct is None:
                self._client_direct = httpx.AsyncClient(
                    timeout=httpx.Timeout(self.timeout_s, connect=min(5.0, self.timeout_s)),
                    trust_env=False,
                )
            return self._client_direct
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_s, connect=min(5.0, self.timeout_s)),
                trust_env=True,
            )
        return self._client

    @staticmethod
    def _is_openrouter(cfg: Dict[str, str]) -> bool:
        return "openrouter" in cfg.get("base_url", "").lower() or "openrouter" in cfg.get("dialect", "").lower()

    def build_fast_action_payload(self, messages: List[Dict[str, Any]], *, stream: bool = True) -> Dict[str, Any]:
        """构造 Fast 无思考载荷（OpenRouter 用 reasoning.enabled=false；本地 vLLM/MLX 用 chat_template_kwargs）。"""
        cfg = self._resolve_config()
        payload: Dict[str, Any] = {
            "model": cfg["fast_model"],
            "messages": messages,
            "stream": stream,
            "max_tokens": self.action_max_tokens,
            "temperature": 0.1,
        }
        if self._is_openrouter(cfg):
            # 实测 OpenRouter deepseek-v4.1-flash-1214 忽略 chat_template_kwargs，必须用 reasoning.enabled=false；
            # 按延迟优先路由（非 OpenRouter 后端不附带该扩展字段，保持通用兼容）
            payload["reasoning"] = {"enabled": False}
            payload["provider"] = {"sort": "latency"}
        else:
            template_kwargs: Dict[str, Any] = {"enable_thinking": False}
            if "deepseek" in cfg["dialect"] or "deepseek" in cfg["fast_model"].lower():
                template_kwargs["thinking_mode"] = "chat"
            payload["chat_template_kwargs"] = template_kwargs
        if stream:
            payload["stream_options"] = {"include_usage": True}
        return payload

    def build_slow_reflect_payload(self, messages: List[Dict[str, Any]]) -> Dict[str, Any]:
        """构造 Slow 低思考反思载荷（共享同一前缀，开启 low reasoning + JSON 输出）。"""
        cfg = self._resolve_config()
        payload: Dict[str, Any] = {
            "model": cfg["slow_model"],
            "messages": messages,
            "stream": False,
            "temperature": 0.2,
            "max_tokens": self.reflect_max_tokens,
            "response_format": {"type": "json_object"},
        }
        if self._is_openrouter(cfg):
            payload["reasoning"] = {"effort": self.reflect_reasoning_effort}
        else:
            template_kwargs: Dict[str, Any] = {
                "enable_thinking": True,
                "reasoning_effort": self.reflect_reasoning_effort,
            }
            if "deepseek" in cfg["dialect"] or "deepseek" in cfg["slow_model"].lower():
                template_kwargs["thinking_mode"] = "thinking"
            else:
                payload["reasoning_effort"] = self.reflect_reasoning_effort
            payload["chat_template_kwargs"] = template_kwargs
        return payload

    async def stream_fast_action(self, messages: List[Dict[str, Any]]) -> AsyncGenerator[str, None]:
        """Fast 模式流式输出内容增量（记录 TTFT 与 usage）。"""
        cfg = self._resolve_config()
        client = self._get_client(cfg["base_url"])
        endpoint = self._endpoint(cfg["base_url"])
        headers = self._headers(cfg["api_key"])
        payload = self.build_fast_action_payload(messages, stream=True)
        self.last_usage = {}
        self.last_ttft_ms = None
        t0 = time.perf_counter()

        from contextlib import aclosing
        import asyncio

        async def _read_error_prefix(response: httpx.Response, limit: int = 4096) -> str:
            chunks: List[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                if not chunk:
                    continue
                rem = limit - total
                if rem <= 0:
                    break
                chunks.append(chunk[:rem])
                total += len(chunk[:rem])
                if total >= limit:
                    break
            return b"".join(chunks).decode("utf-8", errors="replace")

        total_deadline_s = max(30.0, float(getattr(self, "timeout_s", 30.0) or 30.0) * 3.0)
        async with asyncio.timeout(total_deadline_s):
            async with client.stream("POST", endpoint, headers=headers, json=payload) as resp:
                if resp.status_code >= 400:
                    body = (await _read_error_prefix(resp, 4096))[:1024]
                    # 部分 OpenAI 兼容网关拒绝未知扩展字段 chat_template_kwargs / reasoning / provider 时自动去掉重发一次
                    if resp.status_code == 400 and ("chat_template_kwargs" in body or "reasoning" in body or "provider" in body):
                        fallback_payload = {k: v for k, v in payload.items() if k not in ("chat_template_kwargs", "reasoning", "provider")}
                        async with client.stream("POST", endpoint, headers=headers, json=fallback_payload) as resp2:
                            if resp2.status_code >= 400:
                                body2 = await _read_error_prefix(resp2, 4096)
                                raise RuntimeError(f"Fast LLM HTTP {resp2.status_code}: {_redact_error_text(body2, 200)}")
                            async with aclosing(self._iter_sse_deltas(resp2, t0)) as deltas:
                                async for tok in deltas:
                                    yield tok
                        return
                    raise RuntimeError(f"Fast LLM HTTP {resp.status_code}: {_redact_error_text(body, 260)}")
                async with aclosing(self._iter_sse_deltas(resp, t0)) as deltas:
                    async for tok in deltas:
                        yield tok

    async def _iter_sse_deltas(self, resp: httpx.Response, t0: float) -> AsyncGenerator[str, None]:
        from contextlib import aclosing

        data_buf: List[str] = []
        data_buf_bytes = 0
        max_sse_event_bytes = 1_048_576

        def _process_payload(data_str: str) -> Tuple[bool, Optional[str]]:
            if data_str == "[DONE]":
                return True, None
            try:
                ev = json.loads(data_str)
            except json.JSONDecodeError:
                logger.debug("[DualLLM] 跳过非 JSON SSE 行: %r", data_str[:120])
                return False, None
            if not isinstance(ev, dict):
                return False, None
            if ev.get("error") is not None:
                err_obj = ev.get("error")
                err_code = err_obj.get("code") if isinstance(err_obj, dict) else type(err_obj).__name__
                raise RuntimeError(f"Fast LLM stream error ({err_code})")
            if isinstance(ev.get("usage"), dict):
                self.last_usage = ev["usage"]
            choices = ev.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                return False, None
            delta = choices[0].get("delta")
            if not isinstance(delta, dict):
                return False, None
            content = delta.get("content")
            if isinstance(content, str) and content:
                if self.last_ttft_ms is None:
                    self.last_ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                return False, content
            return False, None

        async with aclosing(resp.aiter_lines()) as lines:
            async for line in lines:
                if not line:
                    if data_buf:
                        done, tok = _process_payload("\n".join(data_buf).strip())
                        data_buf.clear()
                        data_buf_bytes = 0
                        if tok:
                            yield tok
                        if done:
                            break
                    continue
                if not line.startswith("data:"):
                    continue
                piece = line[5:].removeprefix(" ")
                data_buf_bytes += len(piece.encode("utf-8", errors="replace")) + 1
                if data_buf_bytes > max_sse_event_bytes:
                    raise RuntimeError("Fast LLM SSE event exceeded maximum size")
                data_buf.append(piece)
            else:
                if data_buf:
                    _done, tok = _process_payload("\n".join(data_buf).strip())
                    data_buf.clear()
                    data_buf_bytes = 0
                    if tok:
                        yield tok

    async def call_fast_action(self, messages: List[Dict[str, Any]]) -> DualLLMResult:
        """执行一次 Fast（关思考）多轮视觉调用，汇总完整响应与性能/缓存指标。"""
        from contextlib import aclosing

        cfg = self._resolve_config()
        t0 = time.perf_counter()
        chunks: List[str] = []
        async with aclosing(self.stream_fast_action(messages)) as stream:
            async for delta in stream:
                chunks.append(delta)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return DualLLMResult(
            content="".join(chunks).strip(),
            elapsed_ms=elapsed_ms,
            ttft_ms=self.last_ttft_ms,
            usage=dict(self.last_usage),
            model=cfg["fast_model"],
            mode="fast",
        )

    async def call_slow_reflect(
        self,
        messages: List[Dict[str, Any]],
        *,
        rescue_schema_hint: str = "task_completed, should_continue, next_action_plan",
    ) -> DualLLMResult:
        """执行一次 Slow（低思考）反思/规划调用；若 <think> 截断导致空 content，立即无思考救援提取 JSON。"""
        cfg = self._resolve_config()
        client = self._get_client(cfg["base_url"])
        endpoint = self._endpoint(cfg["base_url"])
        headers = self._headers(cfg["api_key"])
        payload = self.build_slow_reflect_payload(messages)
        t0 = time.perf_counter()

        resp = await client.post(endpoint, headers=headers, json=payload)
        if resp.status_code == 400 and (
            "chat_template_kwargs" in resp.text or "reasoning_effort" in resp.text or "reasoning" in resp.text or "provider" in resp.text
        ):
            clean_payload = {
                k: v for k, v in payload.items() if k not in ("chat_template_kwargs", "reasoning_effort", "reasoning", "provider")
            }
            resp = await client.post(endpoint, headers=headers, json=clean_payload)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if resp.status_code >= 400:
            raise RuntimeError(f"Slow Reflect LLM HTTP {resp.status_code}: {_redact_error_text(resp.text, 260)}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"Slow Reflect LLM invalid JSON response: {_redact_error_text(str(exc), 180)}") from None
        if not isinstance(data, dict):
            raise RuntimeError("Slow Reflect LLM response JSON must be an object")
        raw_usage = data.get("usage")
        usage: Dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        self.last_usage = usage
        raw_choices = data.get("choices")
        choices = raw_choices if isinstance(raw_choices, list) else []
        msg = choices[0].get("message") if (choices and isinstance(choices[0], dict)) else {}
        content = (msg.get("content") or "").strip() if (isinstance(msg, dict) and isinstance(msg.get("content"), str)) else ""
        r_raw = (msg.get("reasoning_content") or msg.get("reasoning") or "") if isinstance(msg, dict) else ""
        reasoning = r_raw.strip() if isinstance(r_raw, str) else ""

        if not content and reasoning:
            # 移植自 MiniSkydive：低思考在 <think> 阶段耗尽 token 时，立即用无思考模式按目标 schema 补全严格 JSON
            rescue_msgs = list(messages) + [
                {
                    "role": "user",
                    "content": (
                        f"[Completed reasoning excerpt]\n{reasoning[-1800:]}\n\n"
                        f"Output ONLY the final valid JSON object with exact keys: {rescue_schema_hint}."
                    ),
                }
            ]
            rescue_payload = self.build_fast_action_payload(rescue_msgs, stream=False)
            rescue_payload["model"] = cfg["slow_model"]
            rescue_payload["response_format"] = {"type": "json_object"}
            try:
                r2 = await client.post(endpoint, headers=headers, json=rescue_payload)
                if r2.status_code == 400 and (
                    "chat_template_kwargs" in r2.text or "reasoning" in r2.text or "provider" in r2.text or "response_format" in r2.text
                ):
                    clean_r2 = {
                        k: v for k, v in rescue_payload.items()
                        if k not in ("chat_template_kwargs", "reasoning", "provider", "response_format")
                    }
                    r2 = await client.post(endpoint, headers=headers, json=clean_r2)
                if r2.status_code < 400:
                    d2 = r2.json()
                    u2 = d2.get("usage") if isinstance(d2.get("usage"), dict) else None
                    if u2:
                        usage = u2
                        self.last_usage = u2
                    ch2 = d2.get("choices") or []
                    msg2 = ch2[0].get("message") if (isinstance(ch2, list) and ch2 and isinstance(ch2[0], dict)) else {}
                    c2 = (msg2.get("content") or "") if isinstance(msg2, dict) else ""
                    content = c2.strip()
            except Exception as exc:
                logger.debug(f"[DualLLM] Slow JSON 救援失败: {exc}")

        return DualLLMResult(
            content=content,
            reasoning_content=reasoning,
            elapsed_ms=elapsed_ms,
            usage=usage,
            model=cfg["slow_model"],
            mode="slow",
        )

    def _models_endpoint(self, base_url: str) -> str:
        parts = urlsplit(base_url)
        path = parts.path.rstrip("/")
        if path.endswith("/chat/completions"):
            path = path[: -len("/chat/completions")]
        return urlunsplit((parts.scheme, parts.netloc, f"{path}/models", parts.query, ""))

    async def probe_max_model_len(self, *, force: bool = False) -> Optional[int]:
        """自动探测推理服务端（vLLM / SGLang / Ollama / OpenRouter 等）的 max_model_len 以便限幅 KV 窗口。"""
        if self._probed_max_model_len and not force:
            return self.server_max_model_len
        cfg = self._resolve_config()
        if not cfg["base_url"]:
            return None
        client = self._get_client(cfg["base_url"])
        url = self._models_endpoint(cfg["base_url"])
        headers = self._headers(cfg["api_key"])
        try:
            resp = await client.get(url, headers=headers, timeout=5.0)
            if resp.status_code >= 400:
                return None
            data = resp.json()
        except (httpx.HTTPError, TimeoutError, OSError) as exc:
            logger.debug(f"[DualLLM] 探测 /models max_model_len 失败: {exc}")
            return None

        self._probed_max_model_len = True
        items = data.get("data") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        if not isinstance(items, list):
            return None
        target_id = cfg["fast_model"]
        matched = None
        for item in items:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "")
            if mid == target_id:
                matched = item
                break
        if not isinstance(matched, dict):
            return None
        for key in ("max_model_len", "context_length", "max_context_length", "input_token_limit"):
            raw = matched.get(key)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and int(raw) >= 1024:
                self.server_max_model_len = int(raw)
                return self.server_max_model_len
        return None

    async def prefill_kv_cache(self, messages: List[Dict[str, Any]]) -> Dict[str, Any]:
        """移植自 MiniSkydive：空闲滚动压缩后发送一次 max_tokens=1 的轻量预热请求，把新前缀提前刷进 GPU KV-Cache。"""
        cfg = self._resolve_config()
        if not cfg["base_url"] or not cfg["fast_model"]:
            return {"ok": False, "reason": "not_configured"}
        if not cfg["api_key"] and not _is_loopback_url(cfg["base_url"]):
            return {"ok": False, "reason": "missing_api_key"}
        client = self._get_client(cfg["base_url"])
        endpoint = self._endpoint(cfg["base_url"])
        headers = self._headers(cfg["api_key"])
        payload = self.build_fast_action_payload(messages, stream=False)
        payload["max_tokens"] = 1
        payload["temperature"] = 0.0
        t0 = time.perf_counter()
        try:
            resp = await client.post(endpoint, headers=headers, json=payload)
            if resp.status_code == 400 and (
                "chat_template_kwargs" in resp.text or "reasoning" in resp.text or "provider" in resp.text
            ):
                clean = {
                    k: v for k, v in payload.items() if k not in ("chat_template_kwargs", "reasoning", "provider")
                }
                resp = await client.post(endpoint, headers=headers, json=clean)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if resp.status_code >= 400:
                return {"ok": False, "status_code": resp.status_code, "elapsed_ms": elapsed_ms}
            data = resp.json()
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            self.last_usage = usage
            return {"ok": True, "elapsed_ms": elapsed_ms, "usage": usage, "model": cfg["fast_model"]}
        except Exception as exc:
            return {"ok": False, "error": type(exc).__name__}

    async def aclose(self) -> None:
        if self._owns_client:
            for attr in ("_client", "_client_direct"):
                c = getattr(self, attr, None)
                if c is not None:
                    try:
                        await c.aclose()
                    except (OSError, RuntimeError) as _exc:
                        logger.debug("[aclose] 关闭双模型异步客户端失败: %s", _exc)
                    setattr(self, attr, None)
