"""动作确认与画面更新分离同步层（ActionSync）

对照《Skydive 自测记录与复刻规格》第三、六、七节提炼：
- 执行确认（ACK）不等于界面已刷新（如 Spotlight 延迟弹出、长文本 6.24s→7.17s 才显示完整）；
- 改变焦点/菜单/应用状态的动作必须分阶段等待新画面核对，避免跨状态盲发；
- 独立记录 `ack_latency_s`、`first_change_latency_s`、`settled_latency_s`、`timed_out`，
  并按动作类型统计 count / median / p95 / timeout_rate（不把网络 RTT 或应用加载混作模型推理速度）。
"""
from __future__ import annotations

import math
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional


_STATE_CHANGING_ACTIONS = frozenset(
    {
        "open_app",
        "switch_app",
        "hotkey",
        "shortcut",
        "key_combo",
        "press",
        "inspect",
        "inspect_hd",
        "high_res_inspect",
    }
)

_STATE_CHANGING_KEYS = frozenset(
    {"escape", "esc", "return", "enter", "tab", "cmd+n", "cmd+space", "cmd+tab", "command+space", "command+tab"}
)


def is_state_changing_action(action: str, params: Optional[Dict[str, Any]] = None) -> bool:
    """判断动作是否会改变焦点、菜单、弹窗或应用状态（应等待新画面后再规划下一步）。"""
    act = (action or "").strip().lower()
    p = params or {}
    if act in _STATE_CHANGING_ACTIONS:
        if act == "press":
            key = str(p.get("key") or p.get("keys") or "").strip().lower()
            return key in _STATE_CHANGING_KEYS or "+" in key
        return True
    if act in ("type", "type_text", "input"):
        txt = str(p.get("text") or "")
        # 长文本注入或含回车提交时视为状态变化动作，需等待渲染稳定
        return len(txt) >= 32 or "\n" in txt
    if act in ("click", "double_click", "right_click"):
        # 显式标记 menu/nav/submit 或目标语义含菜单词时开启屏障
        if p.get("state_changing") is True:
            return True
        hint = str(p.get("label") or p.get("reason") or "").lower()
        return any(w in hint for w in ("menu", "菜单", "文件", "设置", "settings", "spotlight", "提交", "submit", "打开", "open"))
    return False


@dataclass
class ActionTimingSample:
    """单次动作的单调时钟观测记录。"""

    action_kind: str
    started_at: float
    ack_at: Optional[float] = None
    first_change_at: Optional[float] = None
    settled_at: Optional[float] = None
    timed_out: bool = False
    interrupted: bool = False
    slow_connection: bool = False
    frame_seq_before: int = 0
    frame_seq_after: int = 0

    @property
    def ack_latency_s(self) -> Optional[float]:
        if self.ack_at is None:
            return None
        return max(0.0, self.ack_at - self.started_at)

    @property
    def first_change_latency_s(self) -> Optional[float]:
        if self.first_change_at is None:
            return None
        return max(0.0, self.first_change_at - self.started_at)

    @property
    def settled_latency_s(self) -> Optional[float]:
        if self.settled_at is None:
            return None
        return max(0.0, self.settled_at - self.started_at)


def _percentile(sorted_vals: List[float], p: float) -> Optional[float]:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (len(sorted_vals) - 1) * max(0.0, min(1.0, p))
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (rank - lo)


class ActionTimingRecorder:
    """按动作类型滚动记录单调时钟延迟，并汇总全链路采屏/推理/推测复用/异步规划指标（中位数 P50 / P95）。"""

    def __init__(self, max_per_kind: int = 200):
        self._max_per_kind = max(10, int(max_per_kind))
        self._samples: Dict[str, Deque[ActionTimingSample]] = defaultdict(
            lambda: deque(maxlen=self._max_per_kind)
        )
        self._capture_encode_ms: Deque[float] = deque(maxlen=self._max_per_kind)
        self._llm_ttft_ms: Deque[float] = deque(maxlen=self._max_per_kind)
        self._llm_total_ms: Deque[float] = deque(maxlen=self._max_per_kind)
        self._speculative_attempts: int = 0
        self._speculative_hits: int = 0
        self._speculative_discards: int = 0
        self._speculative_saved_ms: float = 0.0
        self._async_plan_overlapped_count: int = 0
        self._async_plan_cancelled_early_count: int = 0

    def record(self, sample: ActionTimingSample) -> None:
        key = (sample.action_kind or "unknown").strip().lower()
        self._samples[key].append(sample)

    def record_capture_encode_ms(self, ms: float) -> None:
        val = float(ms)
        if math.isfinite(val) and val >= 0.0:
            self._capture_encode_ms.append(val)

    def record_llm_timing(
        self,
        *,
        ttft_ms: Optional[float] = None,
        total_ms: Optional[float] = None,
    ) -> None:
        if ttft_ms is not None:
            v = float(ttft_ms)
            if math.isfinite(v) and v >= 0.0:
                self._llm_ttft_ms.append(v)
        if total_ms is not None:
            v = float(total_ms)
            if math.isfinite(v) and v >= 0.0:
                self._llm_total_ms.append(v)

    def record_speculative_attempt(self) -> None:
        self._speculative_attempts += 1

    def record_speculative_hit(self, saved_ms: float = 0.0) -> None:
        self._speculative_hits += 1
        val = float(saved_ms)
        if math.isfinite(val) and val > 0.0:
            self._speculative_saved_ms += val

    def record_speculative_discard(self) -> None:
        self._speculative_discards += 1

    def record_async_plan_overlapped(self) -> None:
        self._async_plan_overlapped_count += 1

    def record_async_plan_cancelled_early(self) -> None:
        self._async_plan_cancelled_early_count += 1

    @staticmethod
    def _summarize_series(vals: Deque[float]) -> Dict[str, Any]:
        s = sorted(vals)
        return {
            "count": len(s),
            "p50": round(float(_percentile(s, 0.5) or 0.0), 2) if s else None,
            "p95": round(float(_percentile(s, 0.95) or 0.0), 2) if s else None,
        }

    def summarize_pipeline(self) -> Dict[str, Any]:
        return {
            "capture_encode_ms": self._summarize_series(self._capture_encode_ms),
            "llm_ttft_ms": self._summarize_series(self._llm_ttft_ms),
            "llm_total_ms": self._summarize_series(self._llm_total_ms),
            "speculative_attempts": self._speculative_attempts,
            "speculative_hits": self._speculative_hits,
            "speculative_discards": self._speculative_discards,
            "speculative_saved_ms": round(self._speculative_saved_ms, 1),
            "async_plan_overlapped_count": self._async_plan_overlapped_count,
            "async_plan_cancelled_early_count": self._async_plan_cancelled_early_count,
        }

    def summarize(self, action_kind: Optional[str] = None) -> Dict[str, Any]:
        keys = [(action_kind or "").strip().lower()] if action_kind else sorted(self._samples.keys())
        out: Dict[str, Any] = {}
        for k in keys:
            items = list(self._samples.get(k) or ())
            if not items:
                continue
            changes = sorted(v for s in items if (v := s.first_change_latency_s) is not None)
            acks = sorted(v for s in items if (v := s.ack_latency_s) is not None)
            settled = sorted(v for s in items if (v := s.settled_latency_s) is not None)
            timeouts = sum(1 for s in items if s.timed_out)
            interrupts = sum(1 for s in items if s.interrupted)
            out[k] = {
                "count": len(items),
                "timeout_rate": round(timeouts / len(items), 4),
                "interrupt_rate": round(interrupts / len(items), 4),
                "ack_median_s": round(float(_percentile(acks, 0.5) or 0.0), 4) if acks else None,
                "first_change_median_s": round(float(_percentile(changes, 0.5) or 0.0), 4) if changes else None,
                "first_change_p95_s": round(float(_percentile(changes, 0.95) or 0.0), 4) if changes else None,
                "settled_median_s": round(float(_percentile(settled, 0.5) or 0.0), 4) if settled else None,
            }
        if action_kind is None:
            out["pipeline"] = self.summarize_pipeline()
        return out


@dataclass
class FreshFrameResult:
    frame: Any
    changed: bool
    timed_out: bool
    first_change_latency_s: Optional[float]
    polls: int


def wait_for_fresh_frame_after_action(
    capture_fn: Callable[[], Any],
    diff_fn: Callable[[Any, Any], float],
    before_frame: Any,
    *,
    started_at: Optional[float] = None,
    change_threshold: float = 1.5,
    timeout_s: float = 0.85,
    poll_interval_s: float = 0.06,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> FreshFrameResult:
    """动作确认后等待真正变化的新画面（避免按固定短延时盲点）。"""
    t0 = clock() if started_at is None else started_at
    try:
        eff_timeout = float(timeout_s)
        if not math.isfinite(eff_timeout):
            eff_timeout = 0.85
    except (TypeError, ValueError):
        eff_timeout = 0.85
    try:
        eff_poll = float(poll_interval_s)
        if not math.isfinite(eff_poll):
            eff_poll = 0.06
    except (TypeError, ValueError):
        eff_poll = 0.06
    deadline = clock() + max(0.0, eff_timeout)
    last_frame = before_frame
    polls = 0
    while True:
        polls += 1
        cand = capture_fn()
        if cand is not None:
            last_frame = cand
            diff_val = None
            if before_frame is not None:
                try:
                    raw = float(diff_fn(before_frame, cand))
                    if math.isfinite(raw):
                        diff_val = raw
                except Exception:
                    diff_val = None
            if before_frame is None or (diff_val is not None and diff_val >= change_threshold):
                return FreshFrameResult(
                    frame=cand,
                    changed=True,
                    timed_out=False,
                    first_change_latency_s=max(0.0, clock() - t0),
                    polls=polls,
                )
        if clock() >= deadline:
            return FreshFrameResult(
                frame=last_frame,
                changed=False,
                timed_out=True,
                first_change_latency_s=None,
                polls=polls,
            )
        sleep_fn(max(0.0, eff_poll))


def wait_for_text_settled(
    capture_fn: Callable[[], Any],
    diff_fn: Callable[[Any, Any], float],
    initial_frame: Any,
    *,
    settle_threshold: float = 0.4,
    stable_polls_required: int = 2,
    timeout_s: float = 2.0,
    poll_interval_s: float = 0.12,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """长文本输入后等待连续多帧稳定（避免未渲染完整就提前提交或读末尾）。"""
    t0 = clock()
    try:
        eff_timeout = float(timeout_s)
        if not math.isfinite(eff_timeout):
            eff_timeout = 2.0
    except (TypeError, ValueError):
        eff_timeout = 2.0
    try:
        eff_poll = float(poll_interval_s)
        if not math.isfinite(eff_poll):
            eff_poll = 0.12
    except (TypeError, ValueError):
        eff_poll = 0.12
    deadline = t0 + max(0.0, eff_timeout)
    prev = initial_frame
    stable_count = 0
    polls = 0
    while True:
        polls += 1
        sleep_fn(max(0.0, eff_poll))
        cur = capture_fn()
        if cur is None:
            if clock() >= deadline:
                break
            continue
        diff_val = None
        if prev is not None:
            try:
                raw = float(diff_fn(prev, cur))
                if math.isfinite(raw):
                    diff_val = raw
            except Exception:
                diff_val = None
        if prev is not None and diff_val is not None and diff_val <= settle_threshold:
            stable_count += 1
            if stable_count >= max(1, int(stable_polls_required)):
                return {
                    "frame": cur,
                    "settled": True,
                    "timed_out": False,
                    "settled_latency_s": max(0.0, clock() - t0),
                    "polls": polls,
                }
        else:
            stable_count = 0
        prev = cur
        if clock() >= deadline:
            break
    return {
        "frame": prev,
        "settled": False,
        "timed_out": True,
        "settled_latency_s": None,
        "polls": polls,
    }
