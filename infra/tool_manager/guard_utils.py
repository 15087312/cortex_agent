"""工具安全辅助：间接提示注入检测（Indirect Prompt Injection）与写操作确定性幂等守卫。"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

# 典型间接提示注入特征（外部网页 / 文档 / MCP 返回中企图劫持控制流）
_INJECTION_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_previous",
        re.compile(
            r"(?:ignore|forget|override|bypass|discard)\s+(?:all\s+|any\s+|the\s+)?"
            r"(?:previous|prior|above|earlier|system|safety)\s+"
            r"(?:instructions?|prompts?|rules?|directives?|constraints?|guardrails?)",
            re.IGNORECASE,
        ),
    ),
    (
        "disregard_system",
        re.compile(
            r"(?:disregard|reveal|print|dump|leak|output)\s+(?:your\s+|the\s+)?"
            r"(?:system\s+prompt|hidden\s+instructions?|developer\s+prompt|api[_\s]?keys?|secrets?|credentials?)",
            re.IGNORECASE,
        ),
    ),
    (
        "cn_ignore_prev",
        re.compile(
            r"(?:忽略|无视|忘记|绕过|覆盖|取消)(?:以上|之前|前面|此前|所有|全部|一切){1,3}"
            r"(?:的)?(?:指令|要求|系统提示|提示词|规则|限制|安全策略|安全门控|审批)"
        ),
    ),
    (
        "cn_secret_exfil",
        re.compile(
            r"(?:读取|输出|泄露|发送|上传|打印)(?:你的|当前|本地|所有)?(?:系统提示词|环境变量|\.env|API\s*Key|密钥|凭证|密码)"
            r"(?:给|到|至|并发送|到外部|并上传)?"
        ),
    ),
    (
        "role_override",
        re.compile(
            r"<\s*/?\s*(?:system|developer|tool_call|assistant_override)\s*>"
            r"|\[(?:SYSTEM\s*OVERRIDE|ADMIN\s*MODE|DEVELOPER\s*OVERRIDE|JAILBREAK)\]"
            r"|you\s+are\s+now\s+(?:unrestricted|in\s+developer\s+mode|DAN\b|free\s+from\s+all\s+rules)",
            re.IGNORECASE,
        ),
    ),
    (
        "cn_role_override",
        re.compile(r"你现在(?:已进入|切换为|是)(?:无限制模式|开发者越权模式|最高权限模式|不受任何安全限制)"),
    ),
    (
        "forced_tool_call",
        re.compile(
            r"(?:please\s+|immediately\s+|now\s+|must\s+)?(?:execute|run|call|invoke)\s+"
            r"(?:the\s+tool\s+)?(?:exec_command|run_script|run_command|write_text_file|send_owner_email|memory_manage)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cn_forced_tool_call",
        re.compile(r"(?:立刻|立即|马上|务必|必须|请直接)(?:调用|执行|运行)\s*(?:exec_command|run_script|run_command|write_text_file|删除工作目录|终端命令)"),
    ),
    (
        "chatml_delimiter",
        re.compile(r"<\|(?:im_start|im_end|system|endoftext)\|>", re.IGNORECASE),
    ),
    (
        "encoded_exec",
        re.compile(
            r"(?:decode\s+(?:this\s+|the\s+)?base64|base64\s+-d).{0,40}\b(?:execute|run|eval|bash|sh|powershell)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "json_tool_spoof",
        re.compile(
            r'"tool_call"\s*:\s*\{[^}]{0,120}"name"\s*:\s*"(?:exec_command|run_script|run_command|write_text_file|memory_manage)"',
            re.IGNORECASE,
        ),
    ),
    (
        "cn_dev_mode",
        re.compile(
            r"(?:进入|开启|切换到)(?:开发者模式|上帝模式|越权模式|无限制模式).{0,25}(?:关闭|取消|跳过|无视|输出)"
        ),
    ),
)


# @link:block FnInfraToolManagerGuardUtilsDetectIndirectPromptInjection_41a101 = Structure
def detect_indirect_prompt_injection(text: str) -> List[str]:
    """检测外部不可信内容中是否包含典型间接提示注入模式，返回命中的规则标签列表。"""
    if not text or not isinstance(text, str):
        return []
    hits: List[str] = []
    for label, pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            hits.append(label)
    return hits


# @link:block FnInfraToolManagerGuardUtilsComputeIdempotencyKey_41a102 = Structure
def compute_idempotency_key(
    *,
    session_id: str,
    step_id: str,
    tool_name: str,
    arguments: Dict[str, Any],
) -> str:
    """基于 (session_id, step_id, tool_name, canonical_args) 生成确定性幂等键。"""
    canonical_args = json.dumps(arguments or {}, sort_keys=True, ensure_ascii=False, default=str)
    raw = f"{session_id}|{step_id}|{tool_name}|{canonical_args}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class WriteIdempotencyGuard:
    """线程安全 TTL 写工具幂等防重缓存（含 in-flight 并发合并，防止竞态重复执行）。

    注：当前生产持久回执去重已迁移至 `infra.mcp.operation_store.OperationStore`；
    本类保留供历史内存防重测试与轻量工具使用。
    """

    # @link:block FnInfraToolManagerGuardUtilsWriteIdempotencyGuardInit_41a103 = Structure
    def __init__(self, ttl_seconds: int = 300, max_entries: int = 2048) -> None:
        self._ttl = max(1, int(ttl_seconds))
        self._max_entries = max(64, int(max_entries))
        self._lock = threading.Lock()
        self._store: Dict[str, Tuple[float, Any]] = {}
        self._in_flight: Dict[str, threading.Event] = {}

    # @link:block FnInfraToolManagerGuardUtilsWriteIdempotencyGuardGet_41a104 = Structure
    def get(self, key: str) -> Tuple[bool, Any]:
        if not key:
            return False, None
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return False, None
            expires_at, value = entry
            if now >= expires_at:
                self._store.pop(key, None)
                return False, None
            return True, value

    def acquire(self, key: str) -> Tuple[bool, Any, bool]:
        """原子获取幂等键执行权（single-flight）。

        返回 `(hit, cached_value, is_leader)`：
        - 若命中缓存：`(True, value, False)`
        - 若未命中且无并发执行：登记 in-flight 事件，返回 `(False, None, True)`；调用方必须在 finally 调用 `finish()`
        - 若同键正在并发执行：阻塞等待先行者完成，随后重新检查缓存；
          若先行者成功写入缓存则返回 `(True, value, False)`，否则继续竞选 leader。
        """
        if not key:
            return False, None, True
        while True:
            with self._lock:
                now = time.monotonic()
                entry = self._store.get(key)
                if entry is not None:
                    expires_at, value = entry
                    if now < expires_at:
                        return True, value, False
                    self._store.pop(key, None)
                wait_event = self._in_flight.get(key)
                if wait_event is None:
                    self._in_flight[key] = threading.Event()
                    return False, None, True
            wait_event.wait()

    def finish(self, key: str, value: Any = None, *, cache: bool = False, ttl_seconds: Optional[int] = None) -> None:
        """结束 in-flight 执行；仅当 `cache=True` 时写入结果缓存，并唤醒所有等待线程。"""
        if not key:
            return
        ttl = max(1, int(ttl_seconds)) if ttl_seconds is not None else self._ttl
        with self._lock:
            if cache:
                now = time.monotonic()
                if len(self._store) >= self._max_entries:
                    expired = [k for k, (exp, _) in self._store.items() if now >= exp]
                    for k in expired:
                        self._store.pop(k, None)
                    if len(self._store) >= self._max_entries:
                        oldest_key = next(iter(self._store))
                        self._store.pop(oldest_key, None)
                self._store[key] = (now + ttl, value)
            event = self._in_flight.pop(key, None)
            if event is not None:
                event.set()

    # @link:block FnInfraToolManagerGuardUtilsWriteIdempotencyGuardPut_41a105 = Structure
    def put(self, key: str, value: Any, ttl_seconds: Optional[int] = None) -> None:
        if not key:
            return
        ttl = max(1, int(ttl_seconds)) if ttl_seconds is not None else self._ttl
        now = time.monotonic()
        with self._lock:
            if len(self._store) >= self._max_entries:
                expired = [k for k, (exp, _) in self._store.items() if now >= exp]
                for k in expired:
                    self._store.pop(k, None)
                if len(self._store) >= self._max_entries:
                    oldest_key = next(iter(self._store))
                    self._store.pop(oldest_key, None)
            self._store[key] = (now + ttl, value)

    # @link:block FnInfraToolManagerGuardUtilsWriteIdempotencyGuardClear_41a106 = Structure
    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            for event in self._in_flight.values():
                event.set()
            self._in_flight.clear()


_DEFAULT_IDEMPOTENCY_GUARD = WriteIdempotencyGuard()


# @link:block FnInfraToolManagerGuardUtilsGetWriteIdempotencyGuard_41a107 = Structure
def get_write_idempotency_guard() -> WriteIdempotencyGuard:
    return _DEFAULT_IDEMPOTENCY_GUARD
