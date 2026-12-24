"""Skydive 可插拔语义判停器（Turn-End Detector）。

解决固定静默阈值（如 `silence_duration_s=0.30`）在用户口述长指令、中途思考停顿时
容易误切句/抢话的问题：
- `HeuristicSemanticTurnDetector`：零外部依赖，识别句尾填充词（“呃/那个/然后/如果/打开...”）、
  未闭合括号/引号、连词/介词悬挂等思考停顿特征，自动延长等待窗口 `recommended_wait_s`；
  同时对完整急停词（“停/暂停/取消”）与终结标点（`。！？`）立刻放行。
- 预留 `OnnxSmartTurnAdapter` 协议入口：后续接入本地 `smart-turn-v3.2` ONNX 模型时无需改调用方。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

# 急停 / 极短完整控制词：出现即刻收句，避免增加打断延迟
_IMMEDIATE_CMD_RE = re.compile(
    r"^(?:停|停下|停止|别动|暂停|继续|取消|算了|别点|好了|完成|清除|撤回|撤销)[！!。.,，]?$"
)

# 句尾明确终结标点
_TERMINAL_PUNCT_RE = re.compile(r"[。！？.!?]$")

# 思考停顿 / 未完结句尾词（中英）
_INCOMPLETE_TAIL_RE = re.compile(
    r"(?:(?:^|[,，、；;：:\s])(?:呃+|额+|嗯+|啊+)|那个|这个|就是|然后|接着|而且|但是|不过|如果|因为|所以|或者|以及|并且|"
    r"把|将|给|向|从|在|到|帮我|请帮我|麻烦|先|再|打开|点击|输入|搜索|找到|"
    r"[,，、；;：:\-—(（\"'“‘]|"
    r"\b(?:uh+|um+|er+|and|but|or|then|if|when|because|to|for|with|from|the|a|an|open|click|type)\s*)$",
    re.IGNORECASE,
)

# 需要成对闭合的符号
_OPEN_CLOSE_PAIRS = (("（", "）"), ("(", ")"), ("“", "”"), ('"', '"'), ("《", "》"), ("「", "」"))


@dataclass(frozen=True)
class TurnDecision:
    """单次语义判停评估结果。"""

    is_complete: bool
    confidence: float
    recommended_wait_s: float
    reason: str


class TurnEndDetector(Protocol):
    def evaluate(self, text: str, *, silence_s: float = 0.0) -> TurnDecision:
        ...


class HeuristicSemanticTurnDetector:
    """轻量级中文/英文语义判停器（默认零模型延迟）。"""

    def __init__(
        self,
        *,
        base_silence_s: float = 0.30,
        pause_grace_s: float = 0.85,
        max_wait_s: float = 1.60,
    ):
        self.base_silence_s = max(0.10, float(base_silence_s))
        self.pause_grace_s = max(self.base_silence_s, float(pause_grace_s))
        self.max_wait_s = max(self.pause_grace_s, float(max_wait_s))

    @staticmethod
    def _has_unclosed_delimiter(text: str) -> bool:
        for op, cl in _OPEN_CLOSE_PAIRS:
            if op == cl:
                if text.count(op) % 2 == 1:
                    return True
            else:
                if text.count(op) > text.count(cl):
                    return True
        return False

    def evaluate(self, text: str, *, silence_s: float = 0.0) -> TurnDecision:
        clean = (text or "").strip()
        sil = max(0.0, float(silence_s))
        if not clean:
            return TurnDecision(
                is_complete=False,
                confidence=0.0,
                recommended_wait_s=self.base_silence_s,
                reason="empty",
            )

        if _IMMEDIATE_CMD_RE.match(clean):
            return TurnDecision(
                is_complete=True,
                confidence=0.98,
                recommended_wait_s=0.12,
                reason="immediate_command",
            )

        if _TERMINAL_PUNCT_RE.search(clean) and not self._has_unclosed_delimiter(clean):
            return TurnDecision(
                is_complete=True,
                confidence=0.92,
                recommended_wait_s=self.base_silence_s,
                reason="terminal_punctuation",
            )

        if self._has_unclosed_delimiter(clean):
            wait = self.max_wait_s
            return TurnDecision(
                is_complete=(sil >= wait),
                confidence=0.25 if sil < wait else 0.72,
                recommended_wait_s=wait,
                reason="unclosed_delimiter" if sil < wait else "max_wait_reached",
            )

        if _INCOMPLETE_TAIL_RE.search(clean):
            wait = self.pause_grace_s
            return TurnDecision(
                is_complete=(sil >= wait),
                confidence=0.30 if sil < wait else 0.75,
                recommended_wait_s=wait,
                reason="incomplete_tail" if sil < wait else "grace_elapsed",
            )

        # 默认语句：达到基础静默阈值即可判定完结
        done = sil >= self.base_silence_s
        return TurnDecision(
            is_complete=done,
            confidence=0.80 if done else 0.45,
            recommended_wait_s=self.base_silence_s,
            reason="base_silence_met" if done else "waiting_base_silence",
        )
