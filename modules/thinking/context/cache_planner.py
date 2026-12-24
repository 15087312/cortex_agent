"""Prompt Caching 前缀稳定性规划与大体积观测掩码（Observation Masking）。

核心工程原则（对标 2026 Context Engineering / Manus & Anthropic 实践）：
1. 前缀稳定化（KV-Cache Hygiene）：
   - 严禁把分钟/秒级动态时间戳、实时屏幕/环境感知文本塞进 System Prompt（message #0），
     否则每一轮或每分钟都会击穿 OpenAI / Anthropic / DeepSeek / OpenRouter 前缀缓存。
   - 本模块将动态上下文剥离为尾部元数据块，附着到最新一轮 user 消息末尾，语义信息 100% 保留，
     同时确保 System Prompt + Tool Schema 前缀在多轮循环中字节级一致。
2. 观测掩码（Observation Masking / Filesystem as Context）：
   - 超过阈值（默认 4096 字符）的工具原始大输出（长日志、网页正文、大文件）自动落盘为会话 Artifact，
     上下文中只保留头尾预览与可恢复路径指针，避免历史大输出迅速膨胀吃光上下文与费用。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Optional, Tuple

from infra.tool_output import ARTIFACT_ROOT, is_artifact, stream_budgets, tool_result_budget, truncate_text
from utils.logger import setup_logger

logger = setup_logger("thinking.cache_planner")

_DEFAULT_ARTIFACT_ROOT = ARTIFACT_ROOT
_SAFE_SEGMENT_RE = re.compile(r"[^a-zA-Z0-9_\-.]+")


# @link:block FnModulesThinkingContextCachePlannerSplitStaticAndDynamicContext_21a101 = Structure
def split_static_and_dynamic_context(
    system_prompt: str,
    *,
    perception_text: str = "",
    time_context: str = "",
    prefix_stable: bool = True,
) -> Tuple[str, str]:
    """拆分静态系统提示词与动态易变上下文（环境感知 / 当前时间）。

    Returns:
        (final_system_prompt, dynamic_tail_for_user)
        - prefix_stable=True: 动态块归入 dynamic_tail_for_user，保持 system_prompt 前缀稳定。
        - prefix_stable=False: 保持历史兼容，直接拼回 system_prompt。
    """
    dynamic_parts = []
    if perception_text and perception_text.strip():
        dynamic_parts.append(f"【环境感知】\n{perception_text.strip()}")
    if time_context and time_context.strip():
        dynamic_parts.append(time_context.strip())

    if not dynamic_parts:
        return system_prompt, ""

    dynamic_block = "\n\n".join(dynamic_parts)
    if prefix_stable:
        return system_prompt, dynamic_block

    merged = f"{system_prompt}\n\n{dynamic_block}" if system_prompt else dynamic_block
    return merged, ""


# @link:block FnModulesThinkingContextCachePlannerAppendDynamicTail_21a102 = Structure
def append_dynamic_tail(user_prompt: str, dynamic_tail: str) -> str:
    """将动态易变元数据附着在最新 user 消息末尾（不破坏前置 KV-Cache 前缀）。"""
    if not dynamic_tail or not dynamic_tail.strip():
        return user_prompt
    if not user_prompt:
        return dynamic_tail.strip()
    return f"{user_prompt}\n\n---\n{dynamic_tail.strip()}"


class ObservationMasker:
    """大体积工具输出外置落盘与可恢复摘要指针（Observation Masking）。"""

    # @link:block FnModulesThinkingContextCachePlannerObservationMaskerInit_21a103 = Structure
    def __init__(
        self,
        *,
        artifact_root: Optional[Path] = None,
        threshold_chars: Optional[int] = None,
        head_chars: int = 1200,
        tail_chars: int = 400,
    ) -> None:
        if artifact_root is not None:
            self.artifact_root = Path(artifact_root)
        elif os.environ.get("PYTEST_CURRENT_TEST"):
            self.artifact_root = Path(tempfile.gettempdir()) / "cortex_test_tool_artifacts"
        else:
            self.artifact_root = _DEFAULT_ARTIFACT_ROOT
        self.threshold_chars = tool_result_budget() if threshold_chars is None else max(512, int(threshold_chars))
        self.head_chars = max(128, int(head_chars))
        self.tail_chars = max(64, int(tail_chars))

    # @link:block FnModulesThinkingContextCachePlannerObservationMaskerMaskIfLarge_21a104 = Structure
    def mask_if_large(
        self,
        content: object,
        *,
        tool_name: str = "tool",
        session_id: str = "default",
        enabled: bool = True,
        truncated: bool = False,
    ) -> Tuple[str, Optional[str]]:
        """先处理正文，再序列化元数据。已分页的结果永远不产生新归档。"""
        def serialize(value):
            return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)

        if isinstance(content, dict) and content.get("kind") == "image" and content.get("description") == content.get("content"):
            content = {key: value for key, value in content.items() if key != "description"}
        if truncated or (isinstance(content, dict) and content.get("truncated")):
            return serialize(content), None

        if isinstance(content, dict) and tool_name in {"read", "exec_command", "run_command", "run_script"}:
            if not enabled:
                return serialize(content), None
            out = dict(content)
            if tool_name == "read":
                if not isinstance(out.get("content"), str) or is_artifact(out.get("path"), self.artifact_root):
                    return serialize(out), None
                fields = {"content": self.threshold_chars}
            else:
                fields = dict(zip(("stdout", "stderr"), stream_budgets(
                    out.get("stdout") or "", out.get("stderr") or "", self.threshold_chars
                )))
            saved = None
            returned = 0
            for key, limit in fields.items():
                body = out.get(key) or ""
                if len(body) <= limit:
                    returned += len(body)
                    continue
                name = tool_name if key != "stderr" else tool_name + "_stderr"
                out[key], path, count = self._archive(body, name, session_id, limit)
                saved = saved or path
                returned += count
                out["truncated"] = True
                if key == "content":
                    out.pop("start_line", None)
                    out.pop("end_line", None)
            if out.get("truncated"):
                out["returned_chars"] = returned
            return serialize(out), saved

        text = serialize(content)
        if not enabled:
            return truncate_text(text, self.threshold_chars), None
        if len(text) <= self.threshold_chars:
            return text, None
        preview, path, _ = self._archive(text, tool_name, session_id, self.threshold_chars)
        return preview, path

    def _archive(self, content: str, tool_name: str, session_id: str, budget: int):
        total = len(content)
        safe_session = _SAFE_SEGMENT_RE.sub("_", (session_id or "default"))[:48].strip(".") or "default"
        safe_tool = _SAFE_SEGMENT_RE.sub("_", (tool_name or "tool"))[:40] or "tool"
        digest = hashlib.sha256(content.encode("utf-8", errors="ignore")).hexdigest()[:12]

        out_dir = self.artifact_root / safe_session
        artifact_path = out_dir / f"{safe_tool}_{digest}.txt"
        saved_path: Optional[str] = None
        try:
            if not artifact_path.resolve().is_relative_to(self.artifact_root.resolve()):
                raise ValueError("归档路径超出目录")
            out_dir.mkdir(parents=True, exist_ok=True)
            artifact_path.write_text(content, encoding="utf-8", newline="")
            saved_path = str(artifact_path)
        except (OSError, ValueError, TypeError, KeyError) as e:
            logger.debug(f"[ObservationMasker] 写入 artifact 失败，降级为纯截断: {e}")

        head_len = min(self.head_chars, budget * 3 // 4)
        tail_len = min(self.tail_chars, budget - head_len)
        head = content[:head_len]
        tail = content[-tail_len:] if tail_len else ""
        count = head_len + tail_len
        pointer = f"[Observation Masked: 原始输出共 {total} 字符，实际返回 {count} 字符，省略中间 {total - count} 字符"
        if saved_path:
            pointer += f"，完整原文已归档至 {saved_path}，可用 read 按行或从 char_offset=0 分页读取"
        else:
            pointer += "，归档失败"
        return f"{head}\n\n... {pointer}] ...\n\n{tail}", saved_path, count
