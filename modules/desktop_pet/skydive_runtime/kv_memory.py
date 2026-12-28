"""KV-Cache 友好的多轮多模态滚动记忆 + 红色十字准星视觉校准 + 执行后反思验证器。

移植自 MiG-NJU/MiniSkydive (`src/skydive_agent/context/memory.py`, `src/skydive_agent/agent/reflector.py`,
`src/skydive_agent/agent/runtime.py::_annotate_pointer_marker`, Apache-2.0)，适配 Cortex Skydive 2.x：
1. `SharedKVCacheMemory`：
   - 永久不可变前缀（`Message 0` 系统提示词 + 开局锚定回合），供快速执行与深度反思共享 100% KV-Cache 前缀命中；
   - 90% -> 65% 滞回块级压缩：仅在上下文超 90% 预算时成对淘汰最旧的未钉住中间回合，压缩为单条带时间戳的
     `[ARCHIVED MEMORY SUMMARY]` 摘要回合，避免逐轮滑动导致每步前缀缓存失效；
   - `prune_old_images(keep_recent_frames=3)`：保留最新 N 帧图像，更旧帧自动剥离图像字节以严格控费。
2. `annotate_pointer_marker`：
   - 在动作执行后的验证截图上绘制红色十字准星标记上一步点击/滚动落点，供视觉模型一眼校准偏差。
3. `PostActionReflector` & `parse_reflection_json`：
   - `[MODE: LOW_THINK_REFLECT]` 严格核验目标是否真正在画面上达成，输出结构化 `ReflectionDecision`，
     防止快速模型误判 `done` 或陷入死循环。
"""
from __future__ import annotations

import base64
import io
import json
import math
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw

_JSON_OBJ = re.compile(r"\{.*\}", re.S)
_TIMESTAMP_PREFIX_RE = re.compile(r"^\[\d{2}:\d{2}:\d{2}(?:\.\d+)?\]")


def format_ts(ts: Optional[float] = None) -> str:
    t = time.time() if ts is None else float(ts)
    return time.strftime("%H:%M:%S", time.localtime(t)) + f".{int((t % 1.0) * 1000):03d}"


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, math.ceil(cjk * 1.2 + other / 4.0) + 4)


@dataclass
class KVScreenFrame:
    jpeg_bytes: Optional[bytes]
    width: int
    height: int
    seq: int
    ts: float = field(default_factory=time.time)
    mime_type: str = "image/jpeg"
    app: str = ""
    title: str = ""
    _cached_b64: Optional[str] = field(default=None, repr=False, compare=False)

    def estimate_image_tokens(self, default_tokens: int = 1200) -> int:
        if not self.jpeg_bytes:
            return 0
        # 粗略按 28x28 patch 估算多模态视觉 token
        patches = max(64, int((self.width * self.height) / (28 * 28)))
        return min(max(256, patches), max(256, int(default_tokens)))

    @property
    def ts_str(self) -> str:
        return format_ts(self.ts)


@dataclass
class MemoryTurn:
    role: str  # "user" | "assistant"
    text: str
    frame: Optional[KVScreenFrame] = None
    extra_frames: List[KVScreenFrame] = field(default_factory=list)
    ts: float = field(default_factory=time.time)
    tag: str = ""
    pinned: bool = False

    def all_frames(self) -> List[KVScreenFrame]:
        out: List[KVScreenFrame] = []
        if self.frame is not None:
            out.append(self.frame)
        if self.extra_frames:
            out.extend(self.extra_frames)
        return out


def _compact_turn_snippet(turn: MemoryTurn) -> str:
    ts_str = format_ts(turn.ts)
    lines = [ln.strip() for ln in turn.text.splitlines() if ln.strip()]
    body = " | ".join(lines) if lines else turn.text.strip()
    body = re.sub(r"\s+", " ", body)
    if len(body) > 160:
        body = body[:157] + "..."
    if turn.frame is not None and turn.extra_frames:
        img_tag = f" [img seq={turn.frame.seq}..{turn.extra_frames[-1].seq}]"
    elif turn.frame is not None:
        img_tag = f" [img seq={turn.frame.seq}]"
    else:
        img_tag = ""
    return f"- [{ts_str}] ({turn.role}){img_tag}: {body}"


class SharedKVCacheMemory:
    """三层 KV-Cache 友好多轮多模态记忆（不可变前缀 + 滞回块压缩 + 旧图剥离）。"""

    def __init__(
        self,
        system_prompt: str,
        *,
        max_tokens: int = 32768,
        reserve_output_tokens: int = 2048,
        pin_prefix_tokens: int = 4096,
        idle_rollover_ratio: float = 0.85,
        evict_high_ratio: float = 0.90,
        evict_target_ratio: float = 0.65,
        image_token_estimate: int = 1200,
        max_summary_chars: int = 2400,
    ):
        self.system_prompt = system_prompt
        self.max_tokens = max(4096, int(max_tokens))
        self.reserve_output_tokens = max(256, int(reserve_output_tokens))
        self.pin_prefix_tokens = max(0, int(pin_prefix_tokens))
        self.idle_rollover_ratio = float(idle_rollover_ratio)
        self.evict_high_ratio = float(evict_high_ratio)
        self.evict_target_ratio = float(evict_target_ratio)
        self.image_token_estimate = max(256, int(image_token_estimate))
        self.max_summary_chars = max(400, int(max_summary_chars))

        self._turns: List[MemoryTurn] = []
        self._archived_lines: List[str] = []
        self._evicted_turns: int = 0
        self._eviction_events: int = 0
        self._idle_rollover_events: int = 0
        self._prefix_epoch: int = 0
        self._frame_seq: int = 0
        self._last_reported_prompt_tokens: Optional[int] = None
        self._last_cached_tokens: Optional[int] = None
        self._lock = threading.RLock()

    def record_usage(self, usage: Optional[Dict[str, Any]]) -> None:
        """记录服务端返回的 prompt_tokens 与 cached_tokens，便于观测 KV-Cache 命中率。"""
        if not isinstance(usage, dict):
            return
        with self._lock:
            pt = usage.get("prompt_tokens")
            if isinstance(pt, int) and not isinstance(pt, bool) and pt > 0:
                self._last_reported_prompt_tokens = pt
            details = usage.get("prompt_tokens_details")
            if isinstance(details, dict) and isinstance(details.get("cached_tokens"), int) and not isinstance(details.get("cached_tokens"), bool):
                self._last_cached_tokens = details["cached_tokens"]
            elif isinstance(usage.get("prompt_cache_hit_tokens"), int) and not isinstance(usage.get("prompt_cache_hit_tokens"), bool):
                self._last_cached_tokens = usage["prompt_cache_hit_tokens"]

    @property
    def input_budget(self) -> int:
        return max(2048, self.max_tokens - self.reserve_output_tokens)

    @property
    def prefix_epoch(self) -> int:
        with self._lock:
            return self._prefix_epoch

    def next_seq(self) -> int:
        with self._lock:
            self._frame_seq += 1
            return self._frame_seq

    def clear(self) -> None:
        with self._lock:
            self._turns.clear()
            self._archived_lines.clear()
            self._evicted_turns = 0
            self._eviction_events = 0
            self._idle_rollover_events = 0
            self._last_reported_prompt_tokens = None
            self._last_cached_tokens = None
            self._prefix_epoch += 1

    def _turn_tokens(self, turn: MemoryTurn) -> int:
        tok = estimate_text_tokens(turn.text)
        for fr in turn.all_frames():
            tok += fr.estimate_image_tokens(self.image_token_estimate)
        return tok

    def _pinned_prefix_end_index(self) -> int:
        sys_tokens = estimate_text_tokens(self.system_prompt)
        pin_budget = max(0, min(self.pin_prefix_tokens, int(self.input_budget * 0.45)))
        acc = sys_tokens
        idx = 0
        max_pin_idx = max(0, len(self._turns) - 2)
        while idx < max_pin_idx:
            t = self._turns[idx]
            if t.tag == "compaction_summary_user":
                break
            pair_len = 2 if (t.role == "user" and idx + 1 < max_pin_idx and self._turns[idx + 1].role == "assistant") else 1
            pair_tokens = sum(self._turn_tokens(self._turns[k]) for k in range(idx, idx + pair_len))
            if t.pinned or (pin_budget > 0 and acc + pair_tokens <= pin_budget):
                acc += pair_tokens
                idx += pair_len
            else:
                break
        return idx

    def append_user(
        self,
        text: str,
        *,
        frame: Optional[KVScreenFrame] = None,
        extra_frames: Optional[List[KVScreenFrame]] = None,
        tag: str = "",
        pinned: bool = False,
        ts: Optional[float] = None,
    ) -> bool:
        with self._lock:
            if self._turns and self._turns[-1].role == "user":
                self._turns.append(MemoryTurn(role="assistant", text="(interrupted before reply)", tag="interrupted"))
            stamp = format_ts(ts)
            stamped = text if _TIMESTAMP_PREFIX_RE.match(text or "") else f"[{stamp}] {text}"
            self._turns.append(
                MemoryTurn(
                    role="user",
                    text=stamped,
                    frame=frame,
                    extra_frames=list(extra_frames or []),
                    ts=ts if ts is not None else time.time(),
                    tag=tag,
                    pinned=pinned,
                )
            )
            return self._maybe_block_evict()

    def append_assistant(self, text: str, *, tag: str = "", ts: Optional[float] = None) -> None:
        with self._lock:
            if self._turns and self._turns[-1].role == "assistant":
                self._turns[-1].text = f"{self._turns[-1].text}\n{text}"
                return
            self._turns.append(
                MemoryTurn(role="assistant", text=text, frame=None, ts=ts if ts is not None else time.time(), tag=tag)
            )

    def _build_compaction_pair(self) -> List[MemoryTurn]:
        kept_lines: List[str] = []
        used = 0
        for line in reversed(self._archived_lines):
            if used + len(line) + 1 > self.max_summary_chars and kept_lines:
                break
            kept_lines.append(line)
            used += len(line) + 1
        kept_lines.reverse()
        summary_text = (
            "[ARCHIVED MEMORY SUMMARY — older middle turns compacted to preserve KV-cache window budget]\n"
            + "\n".join(kept_lines)
        )
        now = time.time()
        return [
            MemoryTurn(role="user", text=summary_text, frame=None, ts=now, tag="compaction_summary_user"),
            MemoryTurn(
                role="assistant",
                text="Acknowledged archived summary. Continuing with full awareness of earlier context.",
                frame=None,
                ts=now,
                tag="compaction_summary_assistant",
            ),
        ]

    def clamp_max_tokens(self, server_max_model_len: int) -> int:
        """根据推理服务端实际公布的 max_model_len 自动限幅，防止超窗报错。"""
        with self._lock:
            if isinstance(server_max_model_len, bool):
                return self.max_tokens
            try:
                val = int(server_max_model_len or 0)
            except (TypeError, ValueError):
                return self.max_tokens
            if val <= 0:
                return self.max_tokens
            clamped = max(1024, min(self.max_tokens, val))
            if clamped != self.max_tokens:
                self.max_tokens = clamped
                if self.reserve_output_tokens >= self.max_tokens // 2:
                    self.reserve_output_tokens = max(256, self.max_tokens // 8)
            return self.max_tokens

    def estimated_total_tokens(self) -> int:
        with self._lock:
            sys_tokens = estimate_text_tokens(self.system_prompt)
            return sys_tokens + sum(self._turn_tokens(t) for t in self._turns)

    def usage_ratio(self) -> float:
        """当前上下文使用率（优先取估算值与服务端实报 prompt_tokens 中的较大者）。"""
        with self._lock:
            est = self.estimated_total_tokens()
            effective = max(est, self._last_reported_prompt_tokens or 0)
            return effective / float(self.input_budget)

    def needs_idle_rollover(self) -> bool:
        """上下文超过 85%（idle_rollover_ratio）且存在可压缩中间回合时，建议空闲提前滚动压缩。"""
        with self._lock:
            if self.usage_ratio() < self.idle_rollover_ratio:
                return False
            pin_end = self._pinned_prefix_end_index()
            return (len(self._turns) - pin_end) >= 3

    def _compact_middle_to_target(self, *, target_ratio: float, is_idle_rollover: bool = False) -> bool:
        old_est = max(1, self.estimated_total_tokens())
        total = old_est
        target_limit = int(self.input_budget * target_ratio)
        pin_end = self._pinned_prefix_end_index()
        existing_summary_pair: Optional[List[MemoryTurn]] = None
        if (
            pin_end + 1 < len(self._turns)
            and self._turns[pin_end].tag == "compaction_summary_user"
            and self._turns[pin_end + 1].tag == "compaction_summary_assistant"
        ):
            existing_summary_pair = self._turns[pin_end : pin_end + 2]
            total -= self._turn_tokens(existing_summary_pair[0]) + self._turn_tokens(existing_summary_pair[1])
            del self._turns[pin_end : pin_end + 2]

        evicted_objs: List[MemoryTurn] = []
        idx = pin_end
        while (total > target_limit or (is_idle_rollover and not evicted_objs)) and idx + 2 <= len(self._turns) - 1:
            t = self._turns[idx]
            if t.role == "user" and self._turns[idx + 1].role == "assistant":
                pair = self._turns[idx : idx + 2]
                total -= self._turn_tokens(pair[0]) + self._turn_tokens(pair[1])
                del self._turns[idx : idx + 2]
                evicted_objs.extend(pair)
                if is_idle_rollover and total <= target_limit:
                    break
            else:
                # 跳过孤立非成对回合，避免永久阻断后续可压缩回合淘汰
                idx += 1

        if not evicted_objs:
            if existing_summary_pair is not None:
                self._turns[pin_end:pin_end] = existing_summary_pair
            return False

        for turn in evicted_objs:
            self._archived_lines.append(_compact_turn_snippet(turn))
        if len(self._archived_lines) > 200:
            self._archived_lines = self._archived_lines[-200:]
        self._turns[pin_end:pin_end] = self._build_compaction_pair()
        self._evicted_turns += len(evicted_objs)
        self._eviction_events += 1
        if is_idle_rollover:
            self._idle_rollover_events += 1
            if self._last_reported_prompt_tokens is not None:
                new_est = self.estimated_total_tokens()
                self._last_reported_prompt_tokens = max(
                    0,
                    int(self._last_reported_prompt_tokens * (new_est / float(old_est))),
                )
        self._prefix_epoch += 1
        return True

    def rollover_for_prefill(self, *, target_ratio: Optional[float] = None, keep_recent_frames: int = 2) -> bool:
        """移植自 MiniSkydive：85% 空闲提前滚动压缩中间历史，随后由调用方触发后台 max_tokens=1 GPU Prefill 预热。"""
        with self._lock:
            if not self.needs_idle_rollover():
                return False
            self.prune_old_images(keep_recent_frames=keep_recent_frames)
            eff_target = self.evict_target_ratio if target_ratio is None else float(target_ratio)
            return self._compact_middle_to_target(target_ratio=eff_target, is_idle_rollover=True)

    def _maybe_block_evict(self) -> bool:
        total = self.estimated_total_tokens()
        high_limit = int(self.input_budget * self.evict_high_ratio)
        if total <= high_limit:
            return False
        return self._compact_middle_to_target(target_ratio=self.evict_target_ratio, is_idle_rollover=False)

    def prune_old_images(self, *, keep_recent_frames: int = 3) -> int:
        """剥离超出最近 N 帧的旧图像字节，保留完整时间线文字以严格控制视觉 API 成本。"""
        with self._lock:
            frames_seen = 0
            pruned = 0
            for turn in reversed(self._turns):
                for fr in reversed(turn.all_frames()):
                    if not fr.jpeg_bytes:
                        continue
                    frames_seen += 1
                    if frames_seen > keep_recent_frames:
                        fr.jpeg_bytes = None
                        fr._cached_b64 = None
                        pruned += 1
            return pruned

    def to_openai_messages(self) -> List[Dict[str, Any]]:
        """导出为标准 OpenAI 多模态 messages 列表（缓存 base64，严格保留不可变前缀利于 Prompt Caching）。"""
        with self._lock:
            msgs: List[Dict[str, Any]] = [{"role": "system", "content": self.system_prompt}]
            for turn in self._turns:
                frames = [f for f in turn.all_frames() if f.jpeg_bytes]
                if turn.role == "user" and frames:
                    parts: List[Dict[str, Any]] = [{"type": "text", "text": turn.text}]
                    for fr in frames:
                        b64 = fr._cached_b64
                        if b64 is None:
                            b64 = base64.b64encode(fr.jpeg_bytes or b"").decode("ascii")
                            fr._cached_b64 = b64
                        parts.append({"type": "image_url", "image_url": {"url": f"data:{fr.mime_type};base64,{b64}"}})
                    msgs.append({"role": "user", "content": parts})
                else:
                    msgs.append({"role": turn.role, "content": turn.text})
            return msgs

    def messages_with_ephemeral_user(
        self,
        text: str,
        *,
        frame: Optional[KVScreenFrame] = None,
        extra_frames: Optional[List[KVScreenFrame]] = None,
    ) -> List[Dict[str, Any]]:
        """无污染试探请求：在共享不可变前缀末尾临时拼装一条 user 消息，不写入永久记忆也不破坏 KV-Cache 前缀。"""
        msgs = self.to_openai_messages()
        frames: List[KVScreenFrame] = []
        if frame is not None and frame.jpeg_bytes:
            frames.append(frame)
        if extra_frames:
            frames.extend(f for f in extra_frames if f.jpeg_bytes)
        if frames:
            parts: List[Dict[str, Any]] = [{"type": "text", "text": text}]
            for fr in frames:
                b64 = base64.b64encode(fr.jpeg_bytes or b"").decode("ascii")
                parts.append({"type": "image_url", "image_url": {"url": f"data:{fr.mime_type};base64,{b64}"}})
            msgs.append({"role": "user", "content": parts})
        else:
            msgs.append({"role": "user", "content": text})
        return msgs

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            total = self.estimated_total_tokens()
            active_imgs = sum(1 for t in self._turns for f in t.all_frames() if f.jpeg_bytes)
            return {
                "turns": len(self._turns),
                "active_images": active_imgs,
                "estimated_tokens": total,
                "max_tokens": self.max_tokens,
                "input_budget": self.input_budget,
                "usage_ratio": round(self.usage_ratio(), 4),
                "evicted_turns": self._evicted_turns,
                "eviction_events": self._eviction_events,
                "idle_rollover_events": self._idle_rollover_events,
                "prefix_epoch": self._prefix_epoch,
                "last_prompt_tokens": self._last_reported_prompt_tokens,
                "last_cached_tokens": self._last_cached_tokens,
            }


def annotate_pointer_marker(
    image: Image.Image,
    x: float,
    y: float,
    *,
    radius: int = 14,
) -> Image.Image:
    """在操作后画面上绘制 MiniSkydive 风格红色十字准星，直观标注上一步点击/滚动落点以供模型视觉校准。"""
    im = image.convert("RGB").copy()
    w, h = im.size
    import math as _math
    xf, yf = float(x), float(y)
    if not (_math.isfinite(xf) and _math.isfinite(yf)):
        return im
    cx = max(0, min(w - 1, int(round(xf))))
    cy = max(0, min(h - 1, int(round(yf))))
    draw = ImageDraw.Draw(im)
    rad = max(6, int(radius))
    draw.ellipse((cx - rad - 1, cy - rad - 1, cx + rad + 1, cy + rad + 1), outline=(255, 255, 255), width=2)
    draw.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), outline=(255, 32, 32), width=3)
    draw.line((cx - rad - 7, cy, cx + rad + 7, cy), fill=(255, 32, 32), width=2)
    draw.line((cx, cy - rad - 7, cx, cy + rad + 7), fill=(255, 32, 32), width=2)
    draw.ellipse((cx - 3, cy - 3, cx + 3, cy + 3), fill=(255, 32, 32))
    return im


@dataclass(frozen=True)
class ReflectionDecision:
    task_completed: bool
    should_continue: bool
    next_action_plan: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_completed": self.task_completed,
            "should_continue": self.should_continue,
            "next_action_plan": self.next_action_plan,
        }


def parse_reflection_json(raw: str) -> ReflectionDecision:
    """解析 `[MODE: LOW_THINK_REFLECT]` 返回的严格 JSON 决策（兼容 need_continue / next_step 别名）。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        m = _JSON_OBJ.search(text)
        if not m:
            raise ValueError(f"reflection did not return JSON: {raw[:160]!r}") from None
        obj = json.loads(m.group(0))
    if not isinstance(obj, dict):
        raise ValueError("reflection JSON must be an object")
    if "need_continue" in obj and "should_continue" not in obj:
        obj["should_continue"] = obj.pop("need_continue")
    if "next_step" in obj and "next_action_plan" not in obj:
        obj["next_action_plan"] = obj.pop("next_step")
    def _strict_bool(val: Any, default: bool = False) -> bool:
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            if isinstance(val, float) and not math.isfinite(val):
                return default
            return bool(val)
        if isinstance(val, str):
            low = val.strip().lower()
            if low in ("true", "1", "yes"):
                return True
            if low in ("false", "0", "no", ""):
                return False
        return default

    task_done = _strict_bool(obj.get("task_completed", False), False)
    should_cont = _strict_bool(obj.get("should_continue", not task_done), not task_done)
    if task_done:
        should_cont = False
    return ReflectionDecision(
        task_completed=task_done,
        should_continue=should_cont,
        next_action_plan=str(obj.get("next_action_plan") or "").strip(),
    )


class PostActionReflector:
    """执行后低思考反思器：共享同一条 KV-Cache 多轮前缀，支持 `recall_history` 历史图文回溯。"""

    def __init__(
        self,
        reflect_fn: Optional[Callable[[bytes, Tuple[int, int], str], Awaitable[str]]] = None,
        *,
        dual_llm: Optional[Any] = None,
    ):
        self._reflect_fn = reflect_fn
        self._dual_llm = dual_llm

    async def _invoke_reflect(
        self,
        *,
        jpeg: bytes,
        size: Tuple[int, int],
        prompt: str,
        memory: Optional[SharedKVCacheMemory],
        messages_override: Optional[List[Dict[str, Any]]] = None,
        record_usage: bool = True,
    ) -> Tuple[str, str, float]:
        t0 = time.perf_counter()
        if self._dual_llm is not None and (messages_override is not None or memory is not None):
            if messages_override is not None:
                msgs = messages_override
            else:
                assert memory is not None
                msgs = memory.to_openai_messages()
            res = await self._dual_llm.call_slow_reflect(msgs)
            if record_usage and memory is not None:
                memory.record_usage(res.usage)
            return res.content, res.reasoning_content, res.elapsed_ms
        if self._reflect_fn is not None:
            raw = await self._reflect_fn(jpeg, size, prompt)
            return raw, "", round((time.perf_counter() - t0) * 1000.0, 1)
        raise RuntimeError("PostActionReflector 未配置 dual_llm 或 reflect_fn")

    async def evaluate(
        self,
        *,
        goal: str,
        step_count: int,
        executed_summary: str,
        post_action_image: Image.Image,
        memory: Optional[SharedKVCacheMemory] = None,
        loop_note: str = "",
        session_index: str = "",
        read_only: bool = False,
        jpeg_bytes: Optional[bytes] = None,
    ) -> ReflectionDecision:
        w, h = post_action_image.size
        if jpeg_bytes is not None:
            jpeg = jpeg_bytes
        else:
            buf = io.BytesIO()
            post_action_image.convert("RGB").save(buf, format="JPEG", quality=75)
            jpeg = buf.getvalue()
        idx_block = (
            f"\n{session_index}\n"
            "(If you need earlier archived screenshots or logs, set next_action_plan to "
            "`recall_history last 5m` | `recall_history HH:MM:SS HH:MM:SS` | `recall_history turns 1-5` | `recall_history seq 2-6`.)\n"
            if session_index
            else "\n"
        )
        prompt = (
            "[MODE: LOW_THINK_REFLECT]\n"
            f"Timestamp: {format_ts()}\n"
            f"Goal: {goal}\n"
            f"Completed steps: {step_count}\n"
            f"Executed actions:\n{executed_summary or '- (none)'}\n"
            f"Post-action screenshot: {w}x{h} px (red crosshair marks last pointer landing if present)."
            f"{idx_block}"
            + (f"WARNING: {loop_note}\n" if loop_note else "")
            + "Critically verify from the screenshot whether EVERY part of the goal is genuinely achieved. "
            "Never rubber-stamp task_completed=true if the requested desktop change has not visually occurred. "
            "Return strict JSON ONLY with exact keys: task_completed, should_continue, next_action_plan."
        )
        if read_only:
            ephemeral_msgs = None
            if memory is not None:
                fr = KVScreenFrame(jpeg_bytes=jpeg, width=w, height=h, seq=0)
                ephemeral_msgs = memory.messages_with_ephemeral_user(prompt, frame=fr)
                if len(ephemeral_msgs) >= 3 and ephemeral_msgs[-2].get("role") == "user":
                    ephemeral_msgs.insert(-1, {"role": "assistant", "content": "(interrupted before reply)"})
            raw, _reasoning, _ms = await self._invoke_reflect(
                jpeg=jpeg,
                size=(w, h),
                prompt=prompt,
                memory=memory,
                messages_override=ephemeral_msgs,
                record_usage=False,
            )
            return parse_reflection_json(raw)

        prev_len = 0
        if memory is not None:
            with memory._lock:
                prev_len = len(memory._turns)
            fr = KVScreenFrame(jpeg_bytes=jpeg, width=w, height=h, seq=memory.next_seq())
            memory.append_user(prompt, frame=fr, tag=f"reflect_step_{step_count}")
        try:
            raw, _reasoning, _ms = await self._invoke_reflect(jpeg=jpeg, size=(w, h), prompt=prompt, memory=memory)
            decision = parse_reflection_json(raw)
        except Exception:
            if memory is not None:
                with memory._lock:
                    if len(memory._turns) > prev_len and memory._turns[-1].tag == f"reflect_step_{step_count}":
                        del memory._turns[prev_len:]
            raise
        if memory is not None:
            memory.append_assistant(json.dumps(decision.to_dict(), ensure_ascii=False), tag=f"reflect_reply_{step_count}")
            memory.prune_old_images(keep_recent_frames=3)
        return decision

    async def evaluate_with_recall(
        self,
        *,
        goal: str,
        step_count: int,
        recalled_text: str,
        recalled_frames: List[KVScreenFrame],
        memory: Optional[SharedKVCacheMemory] = None,
        recall_index: int = 1,
    ) -> ReflectionDecision:
        """将回溯到的历史日志 + 历史截图喂回 Slow 反思器，做出最终判断与下一步计划。"""
        prompt = (
            "[MODE: LOW_THINK_REFLECT]\n"
            f"Timestamp: {format_ts()}\n"
            f"Goal: {goal}\n"
            f"[RECALLED PERSISTENT MEMORY]\n{recalled_text}\n"
            "Use the recalled operations and attached historical screenshots above to decide task status "
            "or emit a concrete next_action_plan. Return strict JSON ONLY with exact keys: "
            "task_completed, should_continue, next_action_plan."
        )
        primary = recalled_frames[0] if recalled_frames else None
        extras = recalled_frames[1:] if len(recalled_frames) > 1 else []
        prev_len = 0
        if memory is not None:
            with memory._lock:
                prev_len = len(memory._turns)
            memory.append_user(prompt, frame=primary, extra_frames=extras, tag=f"reflect_recall_{recall_index}")
        jpeg = (primary.jpeg_bytes if primary and primary.jpeg_bytes else b"")
        size = (primary.width, primary.height) if primary else (1280, 720)
        try:
            raw, _reasoning, _ms = await self._invoke_reflect(jpeg=jpeg, size=size, prompt=prompt, memory=memory)
            decision = parse_reflection_json(raw)
        except Exception:
            if memory is not None:
                with memory._lock:
                    if len(memory._turns) > prev_len and memory._turns[-1].tag == f"reflect_recall_{recall_index}":
                        del memory._turns[prev_len:]
            raise
        if memory is not None:
            memory.append_assistant(json.dumps(decision.to_dict(), ensure_ascii=False), tag=f"reflect_recall_reply_{recall_index}")
            memory.prune_old_images(keep_recent_frames=3)
        return decision
