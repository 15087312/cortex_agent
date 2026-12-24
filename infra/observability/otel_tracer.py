"""OpenTelemetry GenAI 语义规范可观测性追踪器与轻量本地 Trace 瀑布库。

设计目标（L4 基础设施层，零逆向依赖 modules/）：
1. 遵循 OpenTelemetry GenAI Semantic Conventions (`gen_ai.*`) 采集关键字段：
   - `gen_ai.system`, `gen_ai.request.model`, `gen_ai.operation.name`
   - `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`,
     `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_creation.input_tokens`
   - `gen_ai.server.time_to_first_token` (TTFT ms), `gen_ai.response.finish_reasons`
   - `cortex.cost_usd`, `error.type`
2. 零外部服务即可工作：内置线程安全 SQLite WAL Trace 库，提供 Trace 列表与 Span 瀑布树查询；
   当配置 `OTEL_EXPORTER_OTLP_ENDPOINT` 且安装 `opentelemetry-sdk` 时自动同步导出 OTLP（兼容 Langfuse/Phoenix）。
3. 落库与导出前强制执行密钥/PII 脱敏，避免 API Key / Bearer Token / 邮箱手机号泄漏到 Trace 日志。
4. 严格遵循测试隔离：pytest 环境下默认指向 `:memory:`，不触碰生产 `data/traces.db`。
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from utils.logger import setup_logger

logger = setup_logger("observability.otel")

_ACTIVE_TRACE_ID: contextvars.ContextVar[str] = contextvars.ContextVar("cortex_trace_id", default="")
_ACTIVE_SPAN_ID: contextvars.ContextVar[str] = contextvars.ContextVar("cortex_span_id", default="")

# 敏感信息脱敏正则（密钥、Bearer/Basic/JWT Token、主流云厂商 Key、手机号、邮箱）
_SECRET_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"Bearer\s+[A-Za-z0-9._\-+/=]{12,}", re.IGNORECASE), "Bearer ***REDACTED***"),
    (re.compile(r"Basic\s+[A-Za-z0-9+/=]{12,}", re.IGNORECASE), "Basic ***REDACTED***"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"), "sk-***REDACTED***"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"), "AIza***REDACTED***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA***REDACTED***"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "gh_***REDACTED***"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"), "jwt.***REDACTED***"),
    (re.compile(r"(?i)(api[_-]?key|apikey|token|secret|password|authorization|cookie|private[_-]?key|credential)['\"]?\s*[:=]\s*['\"]?[A-Za-z0-9._\-+/=]{8,}['\"]?"), r"\1=***REDACTED***"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "***@***"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "1**********"),
)

_SENSITIVE_KEY_TOKENS: Tuple[str, ...] = (
    "api_key",
    "apikey",
    "secret",
    "password",
    "authorization",
    "access_token",
    "refresh_token",
    "auth_token",
    "cookie",
    "private_key",
    "credential",
)

# 主流模型每百万 token 估算单价（USD: input_per_1m, output_per_1m, cached_read_per_1m）
_MODEL_PRICING_PER_1M: Tuple[Tuple[str, Tuple[float, float, float]], ...] = (
    ("deepseek-v4.1-flash", (0.20, 0.80, 0.02)),
    ("deepseek-v4-flash", (0.20, 0.80, 0.02)),
    ("deepseek-v4", (0.50, 2.00, 0.05)),
    ("deepseek", (0.27, 1.10, 0.07)),
    ("claude-3-5-sonnet", (3.00, 15.00, 0.30)),
    ("claude-3-7-sonnet", (3.00, 15.00, 0.30)),
    ("claude-sonnet-4", (3.00, 15.00, 0.30)),
    ("claude-opus-4", (15.00, 75.00, 1.50)),
    ("claude-haiku", (0.80, 4.00, 0.08)),
    ("gpt-4o-mini", (0.15, 0.60, 0.075)),
    ("gpt-4o", (2.50, 10.00, 1.25)),
    ("gemini-2.5-flash", (0.15, 0.60, 0.0375)),
    ("gemini-2.5-pro", (1.25, 10.00, 0.3125)),
    ("qwen", (0.30, 1.20, 0.06)),
)


# @link:block FnInfraObservabilityOtelTracerGetActiveTraceId_10a101 = Structure
def get_active_trace_id() -> str:
    return _ACTIVE_TRACE_ID.get()


# @link:block FnInfraObservabilityOtelTracerGetActiveSpanId_10a102 = Structure
def get_active_span_id() -> str:
    return _ACTIVE_SPAN_ID.get()


# @link:block FnInfraObservabilityOtelTracerScrubSensitiveText_10a103 = Structure
def scrub_sensitive_text(text: str) -> str:
    """对落库/导出的字符串做密钥与 PII 脱敏。"""
    if not text:
        return text
    out = text
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _scrub_value(v: Any, str_limit: int = 500) -> Any:
    if isinstance(v, str):
        return scrub_sensitive_text(v)[:str_limit]
    if isinstance(v, dict):
        return scrub_attributes(v)
    if isinstance(v, (int, float, bool)) or v is None:
        return v
    if isinstance(v, (list, tuple)):
        return [_scrub_value(x, str_limit=500) for x in v[:20]]
    return scrub_sensitive_text(str(v))[:str_limit]


# @link:block FnInfraObservabilityOtelTracerScrubAttributes_10a104 = Structure
def scrub_attributes(attrs: Dict[str, Any]) -> Dict[str, Any]:
    """递归脱敏 Span 属性字典（保护 API Key / Token / PII）。"""
    clean: Dict[str, Any] = {}
    for k, v in (attrs or {}).items():
        lk = re.sub(r"[\-.\s]+", "_", str(k).lower())
        if any(tok in lk for tok in _SENSITIVE_KEY_TOKENS):
            clean[str(k)] = "***REDACTED***"
        else:
            clean[str(k)] = _scrub_value(v, str_limit=2000)
    return clean


# @link:block FnInfraObservabilityOtelTracerExtractUsageMetrics_10a105 = Structure
def extract_usage_metrics(usage: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """跨 Provider（OpenAI/OpenRouter/DeepSeek/Anthropic/Gemini）统一解析 Token 与缓存命中。"""
    if not isinstance(usage, dict):
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "total_tokens": 0,
            "cache_hit_ratio": 0.0,
        }

    def _as_int(val: Any) -> int:
        try:
            return max(0, int(val or 0))
        except (TypeError, ValueError):
            return 0

    input_tokens = _as_int(
        usage.get("prompt_tokens")
        or usage.get("input_tokens")
        or usage.get("promptTokenCount")
    )
    output_tokens = _as_int(
        usage.get("completion_tokens")
        or usage.get("output_tokens")
        or usage.get("candidatesTokenCount")
    )

    prompt_details = usage.get("prompt_tokens_details")
    cached_from_details = (
        _as_int(prompt_details.get("cached_tokens"))
        if isinstance(prompt_details, dict)
        else 0
    )
    cache_write_from_details = (
        _as_int(prompt_details.get("cache_write_tokens"))
        if isinstance(prompt_details, dict)
        else 0
    )

    cached_tokens = max(
        cached_from_details,
        _as_int(usage.get("cache_read_input_tokens")),
        _as_int(usage.get("prompt_cache_hit_tokens")),
        _as_int(usage.get("cachedContentTokenCount")),
    )
    cache_write_tokens = max(
        cache_write_from_details,
        _as_int(usage.get("cache_creation_input_tokens")),
    )

    # Anthropic 规范里 input_tokens 不包含 cache_read/cache_creation，统一换算总输入口径
    if "cache_read_input_tokens" in usage or "cache_creation_input_tokens" in usage:
        effective_input = input_tokens + cached_tokens + cache_write_tokens
    else:
        effective_input = max(input_tokens, cached_tokens)

    total_tokens = _as_int(usage.get("total_tokens")) or (effective_input + output_tokens)
    hit_ratio = round(cached_tokens / effective_input, 4) if effective_input > 0 else 0.0

    return {
        "input_tokens": effective_input,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
        "cache_write_tokens": cache_write_tokens,
        "total_tokens": total_tokens,
        "cache_hit_ratio": hit_ratio,
    }


# @link:block FnInfraObservabilityOtelTracerEstimateCostUsd_10a106 = Structure
def estimate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
    explicit_cost: Optional[float] = None,
) -> float:
    """估算单次 LLM 调用费用（USD）；若 Provider 返回精确 cost（如 OpenRouter）则优先采用。"""
    if explicit_cost is not None:
        try:
            c = float(explicit_cost)
            if c >= 0:
                return round(c, 8)
        except (TypeError, ValueError) as _exc:
            logger.debug("[estimate_cost_usd] 忽略 (TypeError, ValueError): %s", _exc)

    m = (model or "").lower()
    in_price, out_price, cache_price = (0.50, 1.50, 0.05)  # 默认中性估算
    for prefix, prices in _MODEL_PRICING_PER_1M:
        if prefix in m:
            in_price, out_price, cache_price = prices
            break

    uncached_in = max(0, input_tokens - cached_tokens)
    cost = (
        uncached_in * in_price
        + cached_tokens * cache_price
        + max(0, output_tokens) * out_price
    ) / 1_000_000.0
    return round(cost, 8)


@dataclass
class SpanRecord:
    """落库的一条 OTel 兼容 Span 记录。"""

    trace_id: str
    span_id: str
    parent_span_id: str
    name: str
    kind: str
    start_time: float
    end_time: float
    duration_ms: float
    ttft_ms: Optional[float] = None
    status: str = "ok"
    attributes: Dict[str, Any] = field(default_factory=dict)


class TraceStore:
    """线程安全 SQLite WAL Trace 存储（支持 :memory: 测试隔离）。"""

    # @link:block FnInfraObservabilityOtelTracerTraceStoreInit_10a107 = Structure
    def __init__(self, db_path: str = ":memory:", max_rows: int = 50000) -> None:
        self._db_path = db_path
        self._max_rows = max(1000, int(max_rows))
        self._lock = threading.Lock()
        self._mem_conn: Optional[sqlite3.Connection] = None
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    # @link:block FnInfraObservabilityOtelTracerTraceStoreConnect_10a108 = Structure
    def _connect(self) -> sqlite3.Connection:
        if self._db_path == ":memory:":
            if self._mem_conn is None:
                self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
                self._mem_conn.row_factory = sqlite3.Row
            return self._mem_conn
        conn = sqlite3.connect(self._db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    # @link:block FnInfraObservabilityOtelTracerTraceStoreInitSchema_10a109 = Structure
    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS spans (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        trace_id TEXT NOT NULL,
                        span_id TEXT NOT NULL,
                        parent_span_id TEXT NOT NULL DEFAULT '',
                        name TEXT NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'internal',
                        start_time REAL NOT NULL,
                        end_time REAL NOT NULL,
                        duration_ms REAL NOT NULL,
                        ttft_ms REAL,
                        status TEXT NOT NULL DEFAULT 'ok',
                        attributes_json TEXT NOT NULL DEFAULT '{}'
                    );
                    CREATE INDEX IF NOT EXISTS idx_spans_trace_id ON spans(trace_id);
                    CREATE INDEX IF NOT EXISTS idx_spans_start_time ON spans(start_time DESC);
                    """
                )
                conn.commit()
            finally:
                if self._db_path != ":memory:":
                    conn.close()

    # @link:block FnInfraObservabilityOtelTracerTraceStoreRecord_10a110 = Structure
    def record(self, span: SpanRecord) -> None:
        attrs_json = json.dumps(scrub_attributes(span.attributes), ensure_ascii=False, default=str)
        safe_name = scrub_sensitive_text(span.name)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO spans (
                        trace_id, span_id, parent_span_id, name, kind,
                        start_time, end_time, duration_ms, ttft_ms, status, attributes_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        span.trace_id,
                        span.span_id,
                        span.parent_span_id,
                        safe_name,
                        span.kind,
                        span.start_time,
                        span.end_time,
                        max(0.0, float(span.duration_ms)),
                        span.ttft_ms,
                        span.status,
                        attrs_json,
                    ),
                )
                # 轻量按上限滚动清理，防长时间运行把磁盘撑满
                cur = conn.execute("SELECT COUNT(*) FROM spans")
                count = int(cur.fetchone()[0])
                if count > self._max_rows:
                    overflow = count - int(self._max_rows * 0.9)
                    conn.execute(
                        "DELETE FROM spans WHERE id IN (SELECT id FROM spans ORDER BY id ASC LIMIT ?)",
                        (overflow,),
                    )
                conn.commit()
            finally:
                if self._db_path != ":memory:":
                    conn.close()

    # @link:block FnInfraObservabilityOtelTracerTraceStoreListTraces_10a111 = Structure
    def list_traces(self, limit: int = 50) -> List[Dict[str, Any]]:
        """按最近时间聚合返回 Trace 摘要（含总延迟、TTFT、Token/缓存命中率、估算费用、错误数）。"""
        limit = max(1, min(int(limit), 200))
        with self._lock:
            conn = self._connect()
            try:
                trace_rows = conn.execute(
                    """
                    SELECT trace_id, MIN(start_time) AS t_start, MAX(end_time) AS t_end, COUNT(*) AS span_count
                    FROM spans
                    GROUP BY trace_id
                    ORDER BY t_start DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                if not trace_rows:
                    return []
                trace_ids = [r["trace_id"] for r in trace_rows]
                placeholders = ",".join("?" for _ in trace_ids)
                span_rows = conn.execute(
                    f"SELECT * FROM spans WHERE trace_id IN ({placeholders}) ORDER BY start_time ASC, id ASC",
                    trace_ids,
                ).fetchall()
            finally:
                if self._db_path != ":memory:":
                    conn.close()

        grouped: Dict[str, List[sqlite3.Row]] = {tid: [] for tid in trace_ids}
        for row in span_rows:
            grouped.setdefault(row["trace_id"], []).append(row)

        summaries: List[Dict[str, Any]] = []
        for tr in trace_rows:
            tid = tr["trace_id"]
            spans = grouped.get(tid, [])
            input_tokens = 0
            output_tokens = 0
            cached_tokens = 0
            cost_usd = 0.0
            error_count = 0
            ttft_ms: Optional[float] = None
            root_name = spans[0]["name"] if spans else ""
            models: List[str] = []

            for sp in spans:
                if not sp["parent_span_id"]:
                    root_name = sp["name"]
                if sp["status"] == "error":
                    error_count += 1
                if ttft_ms is None and sp["ttft_ms"] is not None:
                    ttft_ms = round(float(sp["ttft_ms"]), 2)
                try:
                    attrs = json.loads(sp["attributes_json"] or "{}")
                except (json.JSONDecodeError, TypeError, ValueError):
                    attrs = {}
                input_tokens += int(attrs.get("gen_ai.usage.input_tokens") or 0)
                output_tokens += int(attrs.get("gen_ai.usage.output_tokens") or 0)
                cached_tokens += int(attrs.get("gen_ai.usage.cache_read.input_tokens") or 0)
                cost_usd += float(attrs.get("cortex.cost_usd") or 0.0)
                model = attrs.get("gen_ai.request.model")
                if model and model not in models:
                    models.append(str(model))

            total_ms = round(max(0.0, (float(tr["t_end"]) - float(tr["t_start"])) * 1000.0), 2)
            cache_hit_ratio = round(cached_tokens / input_tokens, 4) if input_tokens > 0 else 0.0
            summaries.append(
                {
                    "trace_id": tid,
                    "root_name": root_name,
                    "start_time": float(tr["t_start"]),
                    "duration_ms": total_ms,
                    "ttft_ms": ttft_ms,
                    "span_count": int(tr["span_count"]),
                    "models": models,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cached_tokens": cached_tokens,
                    "cache_hit_ratio": cache_hit_ratio,
                    "cost_usd": round(cost_usd, 6),
                    "error_count": error_count,
                    "status": "error" if error_count > 0 else "ok",
                }
            )
        return summaries

    # @link:block FnInfraObservabilityOtelTracerTraceStoreGetTrace_10a112 = Structure
    def get_trace(self, trace_id: str) -> Optional[Dict[str, Any]]:
        """获取单条 Trace 的完整有序 Span 列表（含相对起止偏移，供前端瀑布图直接渲染）。"""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM spans WHERE trace_id = ? ORDER BY start_time ASC, id ASC",
                    (trace_id,),
                ).fetchall()
            finally:
                if self._db_path != ":memory:":
                    conn.close()

        if not rows:
            return None

        t0 = min(float(r["start_time"]) for r in rows)
        t_end = max(float(r["end_time"]) for r in rows)
        spans: List[Dict[str, Any]] = []
        total_in = 0
        total_out = 0
        total_cached = 0
        total_cost = 0.0

        for r in rows:
            try:
                attrs = json.loads(r["attributes_json"] or "{}")
            except (json.JSONDecodeError, TypeError, ValueError):
                attrs = {}
            total_in += int(attrs.get("gen_ai.usage.input_tokens") or 0)
            total_out += int(attrs.get("gen_ai.usage.output_tokens") or 0)
            total_cached += int(attrs.get("gen_ai.usage.cache_read.input_tokens") or 0)
            total_cost += float(attrs.get("cortex.cost_usd") or 0.0)
            spans.append(
                {
                    "span_id": r["span_id"],
                    "parent_span_id": r["parent_span_id"],
                    "name": r["name"],
                    "kind": r["kind"],
                    "start_time": float(r["start_time"]),
                    "end_time": float(r["end_time"]),
                    "offset_ms": round(max(0.0, (float(r["start_time"]) - t0) * 1000.0), 2),
                    "duration_ms": round(float(r["duration_ms"]), 2),
                    "ttft_ms": round(float(r["ttft_ms"]), 2) if r["ttft_ms"] is not None else None,
                    "status": r["status"],
                    "attributes": attrs,
                }
            )

        return {
            "trace_id": trace_id,
            "start_time": t0,
            "duration_ms": round(max(0.0, (t_end - t0) * 1000.0), 2),
            "span_count": len(spans),
            "input_tokens": total_in,
            "output_tokens": total_out,
            "cached_tokens": total_cached,
            "cache_hit_ratio": round(total_cached / total_in, 4) if total_in > 0 else 0.0,
            "cost_usd": round(total_cost, 6),
            "spans": spans,
        }


class SpanHandle:
    """运行期 Span 句柄，支持动态追加 OTel 属性、TTFT、Token 用量与错误标记。"""

    # @link:block FnInfraObservabilityOtelTracerSpanHandleInit_10a113 = Structure
    def __init__(
        self,
        trace_id: str,
        span_id: str,
        parent_span_id: str,
        name: str,
        kind: str,
        attributes: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.trace_id = trace_id
        self.span_id = span_id
        self.parent_span_id = parent_span_id
        self.name = name
        self.kind = kind
        self.start_wall = time.time()
        self.start_mono = time.monotonic()
        self.ttft_ms: Optional[float] = None
        self.status = "ok"
        self.attributes: Dict[str, Any] = dict(attributes or {})

    # @link:block FnInfraObservabilityOtelTracerSpanHandleSetAttribute_10a114 = Structure
    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    # @link:block FnInfraObservabilityOtelTracerSpanHandleRecordTtft_10a115 = Structure
    def record_ttft(self, ttft_ms: Optional[float] = None) -> None:
        if self.ttft_ms is not None:
            return
        val = ttft_ms if ttft_ms is not None else (time.monotonic() - self.start_mono) * 1000.0
        self.ttft_ms = round(max(0.0, float(val)), 2)
        self.attributes["gen_ai.server.time_to_first_token"] = self.ttft_ms

    # @link:block FnInfraObservabilityOtelTracerSpanHandleRecordUsage_10a116 = Structure
    def record_usage(
        self,
        usage: Optional[Dict[str, Any]],
        *,
        model: str = "",
        finish_reason: str = "",
    ) -> Dict[str, Any]:
        metrics = extract_usage_metrics(usage)
        self.attributes["gen_ai.usage.input_tokens"] = metrics["input_tokens"]
        self.attributes["gen_ai.usage.output_tokens"] = metrics["output_tokens"]
        self.attributes["gen_ai.usage.cache_read.input_tokens"] = metrics["cached_tokens"]
        if metrics["cache_write_tokens"]:
            self.attributes["gen_ai.usage.cache_creation.input_tokens"] = metrics["cache_write_tokens"]
        self.attributes["cortex.cache_hit_ratio"] = metrics["cache_hit_ratio"]
        if finish_reason:
            self.attributes["gen_ai.response.finish_reasons"] = [finish_reason]
        explicit_cost = usage.get("cost") if isinstance(usage, dict) else None
        cost = estimate_cost_usd(
            model or str(self.attributes.get("gen_ai.request.model") or ""),
            metrics["input_tokens"],
            metrics["output_tokens"],
            metrics["cached_tokens"],
            explicit_cost=explicit_cost,
        )
        self.attributes["cortex.cost_usd"] = cost
        metrics["cost_usd"] = cost
        return metrics

    # @link:block FnInfraObservabilityOtelTracerSpanHandleSetError_10a117 = Structure
    def set_error(self, exc: BaseException | str) -> None:
        self.status = "error"
        if isinstance(exc, BaseException):
            self.attributes["error.type"] = type(exc).__name__
            self.attributes["error.message"] = scrub_sensitive_text(str(exc))[:500]
        else:
            self.attributes["error.type"] = "Error"
            self.attributes["error.message"] = scrub_sensitive_text(str(exc))[:500]


class AgentTracer:
    """统一 Agent 可观测性追踪门面（SQLite 本地瀑布库 + 可选 OTel OTLP 导出）。"""

    # @link:block FnInfraObservabilityOtelTracerAgentTracerInit_10a118 = Structure
    def __init__(
        self,
        store: Optional[TraceStore] = None,
        *,
        enabled: bool = True,
        otlp_endpoint: str = "",
    ) -> None:
        self.enabled = enabled
        self.store = store
        self._otel_tracer: Any = None
        if enabled and otlp_endpoint:
            self._init_otlp_exporter(otlp_endpoint)

    # @link:block FnInfraObservabilityOtelTracerAgentTracerInitOtlp_10a119 = Structure
    def _init_otlp_exporter(self, endpoint: str) -> None:
        """可选初始化 OpenTelemetry OTLP Exporter（未安装 SDK 时静默降级为本地 SQLite Store）。"""
        try:
            from opentelemetry import trace as otel_trace
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            provider = TracerProvider(resource=Resource.create({"service.name": "cortex-agent"}))
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
            otel_trace.set_tracer_provider(provider)
            self._otel_tracer = otel_trace.get_tracer("cortex.agent")
            logger.info(f"[OTel] OTLP Exporter 已启用: {endpoint}")
        except Exception as e:
            logger.debug(f"[OTel] OTLP Exporter 未启用（降级本地 SQLite TraceStore）: {e}")
            self._otel_tracer = None

    # @link:block FnInfraObservabilityOtelTracerAgentTracerTraceScope_10a120 = Structure
    @contextmanager
    def trace_scope(self, trace_id: Optional[str] = None) -> Iterator[str]:
        tid = trace_id or uuid.uuid4().hex
        tok = _ACTIVE_TRACE_ID.set(tid)
        parent_tok = _ACTIVE_SPAN_ID.set("")
        try:
            yield tid
        finally:
            _ACTIVE_SPAN_ID.reset(parent_tok)
            _ACTIVE_TRACE_ID.reset(tok)

    # @link:block FnInfraObservabilityOtelTracerAgentTracerSpan_10a121 = Structure
    @contextmanager
    def span(
        self,
        name: str,
        *,
        kind: str = "internal",
        attributes: Optional[Dict[str, Any]] = None,
        trace_id: Optional[str] = None,
    ) -> Iterator[SpanHandle]:
        tid = trace_id or _ACTIVE_TRACE_ID.get() or uuid.uuid4().hex
        parent_sid = _ACTIVE_SPAN_ID.get()
        sid = uuid.uuid4().hex[:16]
        handle = SpanHandle(
            trace_id=tid,
            span_id=sid,
            parent_span_id=parent_sid,
            name=name,
            kind=kind,
            attributes=attributes,
        )
        if not self.enabled:
            yield handle
            return

        t_tok = _ACTIVE_TRACE_ID.set(tid)
        s_tok = _ACTIVE_SPAN_ID.set(sid)
        safe_name = scrub_sensitive_text(handle.name)
        otel_cm = (
            self._otel_tracer.start_as_current_span(safe_name)
            if self._otel_tracer is not None
            else nullcontext(None)
        )
        try:
            with otel_cm as otel_span:
                try:
                    yield handle
                except BaseException as exc:
                    handle.set_error(exc)
                    raise
                finally:
                    if otel_span is not None:
                        try:
                            for k, v in scrub_attributes(handle.attributes).items():
                                if isinstance(v, (str, int, float, bool)):
                                    otel_span.set_attribute(k, v)
                        except Exception as e:
                            logger.debug(f"[OTel] OTLP Span 属性写入失败: {e}")
        finally:
            _ACTIVE_SPAN_ID.reset(s_tok)
            _ACTIVE_TRACE_ID.reset(t_tok)
            end_wall = time.time()
            duration_ms = round(max(0.0, (time.monotonic() - handle.start_mono) * 1000.0), 2)
            record = SpanRecord(
                trace_id=handle.trace_id,
                span_id=handle.span_id,
                parent_span_id=handle.parent_span_id,
                name=safe_name,
                kind=handle.kind,
                start_time=handle.start_wall,
                end_time=end_wall,
                duration_ms=duration_ms,
                ttft_ms=handle.ttft_ms,
                status=handle.status,
                attributes=handle.attributes,
            )
            if self.store is not None:
                try:
                    self.store.record(record)
                except Exception as e:
                    logger.debug(f"[OTel] TraceStore 写入失败（忽略不影响主链路）: {e}")


_TRACER_LOCK = threading.Lock()
_TRACER_INSTANCE: Optional[AgentTracer] = None


# @link:block FnInfraObservabilityOtelTracerGetTracer_10a122 = Structure
def get_tracer() -> AgentTracer:
    """获取进程级 AgentTracer 单例（测试环境默认使用 :memory: 防止污染生产库）。"""
    global _TRACER_INSTANCE
    if _TRACER_INSTANCE is not None:
        return _TRACER_INSTANCE
    with _TRACER_LOCK:
        if _TRACER_INSTANCE is not None:
            return _TRACER_INSTANCE
        from config.settings import settings

        enabled = bool(getattr(settings, "OBSERVABILITY_TRACE_ENABLED", True))
        db_path = str(getattr(settings, "OBSERVABILITY_TRACE_DB_PATH", ":memory:"))
        if os.environ.get("PYTEST_CURRENT_TEST") and db_path.endswith("traces.db"):
            db_path = ":memory:"
        otlp_ep = str(
            os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
            or getattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "")
            or ""
        ).strip()
        store = TraceStore(db_path=db_path) if enabled else None
        _TRACER_INSTANCE = AgentTracer(store=store, enabled=enabled, otlp_endpoint=otlp_ep)
        return _TRACER_INSTANCE


# @link:block FnInfraObservabilityOtelTracerResetTracerForTest_10a123 = Structure
def reset_tracer_for_test(tracer: Optional[AgentTracer] = None) -> None:
    """测试专用：替换或清空全局 Tracer 单例。"""
    global _TRACER_INSTANCE
    with _TRACER_LOCK:
        _TRACER_INSTANCE = tracer
