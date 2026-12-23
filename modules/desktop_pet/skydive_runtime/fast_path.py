"""本地零模型即时命令直达层（Fast Path，响应 < 5ms，远优于 ≤150ms 目标）。

处理：
- 紧急停止 / 暂停 / 继续 / 清除标注；
- 立即切换为引导模式（“别点，告诉我在哪里就行”）；
- 简单授权滚动与基础按键（跳过大模型）；
- 主动盯屏与屏幕历史回溯意图识别。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass
class FastCommand:
    kind: str        # stop / pause / resume / clear_overlay / switch_guide / scroll / press / watch / recall
    params: Dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    latency_ms: float = 0.0
    requires_physical: bool = False


_STOP_RE = re.compile(
    r"^(?:(?:别点了[，,！!\s]*)?(?:停|停下|停止|别动|算了|取消|结束|stop|abort))[！!。，,？?\s]*$",
    re.IGNORECASE,
)
_PAUSE_RE = re.compile(r"^(?:暂停|停一下|等一下|等会|先别动|pause)[！!。，,？?\s]*$", re.IGNORECASE)
_RESUME_RE = re.compile(r"^(?:继续|接着来|恢复|resume|continue)[！!。，,？?\s]*$", re.IGNORECASE)
_CLEAR_RE = re.compile(r"(?:清除|清掉|隐藏|关掉)(?:标注|画圈|指针|鼠标|引导)", re.IGNORECASE)
_GUIDE_RE = re.compile(r"(?:别点|不要点|只指|指给我看|引导模式)", re.IGNORECASE)
_NEGATION_RE = re.compile(r"(?:不要|别|不用|禁止|先别|停止|取消|别再|没让你|不是|暂不|勿)", re.IGNORECASE)
_SCROLL_DOWN_RE = re.compile(r"(?:往下|向下|页面下|往下面)(?:滚|滑|翻)(?:动|一下|一点)?", re.IGNORECASE)
_SCROLL_UP_RE = re.compile(r"(?:往上|向上|页面上|往上面)(?:滚|滑|翻)(?:动|一下|一点)?", re.IGNORECASE)
_WATCH_RE = re.compile(r"(?:帮我)?(?:盯着|看着|监控|留意).*(?:告诉我|提醒我|通知我|结束|报错|弹窗)", re.IGNORECASE)
_RECALL_RE = re.compile(r"(?:回到刚才|刚才(?:那个|闪过的|的报错)|上一步点错了|退回来)", re.IGNORECASE)


def parse_fast_command(text: str) -> Optional[FastCommand]:
    """尝试用纯本地规则解析即时指令；未命中返回 None 交由视觉/规划模型处理。"""
    t0 = time.monotonic()
    clean = (text or "").strip()
    if not clean:
        return None

    def _ms() -> float:
        return round((time.monotonic() - t0) * 1000.0, 3)

    if _STOP_RE.match(clean):
        return FastCommand(kind="stop", reason="用户即时停止指令", latency_ms=_ms())

    if _PAUSE_RE.match(clean):
        return FastCommand(kind="pause", reason="用户即时暂停指令", latency_ms=_ms())

    if _RESUME_RE.match(clean):
        return FastCommand(kind="resume", reason="用户恢复执行指令", latency_ms=_ms())

    has_neg = bool(_NEGATION_RE.search(clean))
    if _CLEAR_RE.search(clean) and not has_neg:
        return FastCommand(kind="clear_overlay", reason="清除桌面标注与虚拟指针", latency_ms=_ms())

    if _GUIDE_RE.search(clean) and len(clean) <= 24:
        return FastCommand(kind="switch_guide", params={"goal": clean}, reason="立即切换引导模式（仅标注不点击）", latency_ms=_ms())

    if _SCROLL_DOWN_RE.search(clean) and len(clean) <= 18 and not has_neg:
        clicks = -5 if ("多" in clean or "大幅" in clean or "到底" in clean) else -3
        return FastCommand(
            kind="scroll",
            params={"clicks": clicks},
            reason="本地快速向下滚动",
            latency_ms=_ms(),
            requires_physical=True,
        )

    if _SCROLL_UP_RE.search(clean) and len(clean) <= 18 and not has_neg:
        clicks = 5 if ("多" in clean or "大幅" in clean or "到顶" in clean) else 3
        return FastCommand(
            kind="scroll",
            params={"clicks": clicks},
            reason="本地快速向上滚动",
            latency_ms=_ms(),
            requires_physical=True,
        )

    if clean.lower() in ("回车", "按回车", "确认回车", "enter"):
        return FastCommand(
            kind="press",
            params={"key": "enter"},
            reason="本地快速按下回车",
            latency_ms=_ms(),
            requires_physical=True,
        )

    if _WATCH_RE.search(clean) and not has_neg:
        return FastCommand(
            kind="watch",
            params={"goal": clean},
            reason="进入主动视觉盯屏模式",
            latency_ms=_ms(),
        )

    if _RECALL_RE.search(clean) and not has_neg:
        return FastCommand(
            kind="recall",
            params={"query": clean},
            reason="触发屏幕短期记忆回溯",
            latency_ms=_ms(),
        )

    return None
