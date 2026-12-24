"""Skydive 桌面技能自动沉淀与健康度熔断器（Skill Learner）。

借鉴 DSH Go「从做过的事里学技能」的闭环设计（仅借鉴架构思想，独立实现）：
1. 触发门槛：任务正常完成且被接受步骤 `>= 3`；用户中途停止、暂停、取消或拒绝确认时不生成草稿；
2. 强脱敏：仅接收抽象动作清单，**绝不包含截图、屏幕原文或像素坐标**；输入值/引号内容/卡号/邮箱/
   手机号/金额/密钥等在落盘前统一替换为占位符；
3. 标准 `SKILL.md` 五节草稿：入口 / 步骤 / 容易出错的地方 / 怎样算办成 / 什么时候停下交给你；
4. 生命周期与健康度熔断：`draft` → `trial`（用户采纳）→ `active`（试用成功一次）→ `disabled`
   （最近 5 次可评价使用中失败 `>= 3` 次自动停用；用户中断/取消/网络/额度错记为 `neutral` 不计入失败）。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, Sequence

SkillStatus = Literal["draft", "trial", "active", "disabled"]
UseOutcome = Literal["success", "failure", "neutral"]

_SECRET_KV_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9])(?:password|passwd|access[_-]?token|auth[_-]?token|refresh[_-]?token|token|api[_-]?key|secret|bearer|code|otp)|验证码|密码|密钥)\s*(?:[:=：]|是|为)?\s*[^\s,;\"']+"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_QUOTED_RE = re.compile(r"([\"'“‘])([^\"'”’]{1,80})([\"'”’])")
_AMOUNT_RE = re.compile(r"(?:[¥$€£]\s*\d+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?\s*(?:元|块|美元|USD|CNY|RMB))", re.IGNORECASE)
_ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?![\dA-Za-z])")
_CARD_RE = re.compile(r"(?<!\d)\d{4}[\s\-]\d{4}[\s\-]\d{4}[\s\-]\d{3,4}(?!\d)")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?\d{1,3}[\s\-]?)?(?:1[3-9]\d[\s\-]?\d{4}[\s\-]?\d{4}|\d{2,4}[\s\-]\d{3,4}[\s\-]\d{3,4})(?!\d)"
)
_LONG_DIGITS_RE = re.compile(r"\b\d{6,}\b")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def sanitize_text(text: str) -> str:
    """移除凭据、邮箱、身份证、银行卡、手机号、金额、长数字串与引号内具体值，保证技能草稿零敏感信息。"""
    s = str(text or "").strip()
    if not s:
        return ""
    s = _SECRET_KV_RE.sub("<SECRET>", s)
    s = _EMAIL_RE.sub("<EMAIL>", s)
    s = _AMOUNT_RE.sub("<AMOUNT>", s)
    s = _QUOTED_RE.sub(lambda m: f"{m.group(1)}<VALUE>{m.group(3)}", s)
    s = _ID_CARD_RE.sub("<ID_CARD>", s)
    s = _CARD_RE.sub("<CARD>", s)
    s = _PHONE_RE.sub("<PHONE>", s)
    s = _LONG_DIGITS_RE.sub("<NUMBER>", s)
    return s


def _make_slug(goal: str, apps: Sequence[str]) -> str:
    seed = f"{'-'.join(apps[:1])} {goal}".lower()
    ascii_part = _SLUG_RE.sub("-", seed).strip("-")
    if not ascii_part:
        ascii_part = f"task-{int(time.time()) % 100000}"
    return f"desk-{ascii_part[:36].strip('-')}"


@dataclass
class SkillDraft:
    name: str
    title: str
    description: str
    apps: List[str]
    steps: List[str]
    markdown: str
    status: SkillStatus = "draft"
    created_at: float = field(default_factory=time.time)
    recent_outcomes: List[UseOutcome] = field(default_factory=list)

    def evaluable_outcomes(self) -> List[UseOutcome]:
        return [o for o in self.recent_outcomes if o in ("success", "failure")]


class SkydiveSkillLearner:
    """管理桌面指引/任务技能草稿沉淀、采纳、试用与失败熔断。"""

    MIN_STEPS_TO_DRAFT = 3
    MAX_DRAFTS = 20
    DRAFT_TTL_S = 30 * 24 * 3600.0
    EVAL_WINDOW = 5
    DISABLE_FAIL_THRESHOLD = 3

    def __init__(self, *, enabled: bool = True, max_drafts: int = MAX_DRAFTS):
        self.enabled = bool(enabled)
        self.max_drafts = max(1, int(max_drafts))
        self.skills: Dict[str, SkillDraft] = {}

    def prune_expired_drafts(self, *, now: Optional[float] = None) -> int:
        t = time.time() if now is None else now
        expired = [
            name
            for name, sk in self.skills.items()
            if sk.status == "draft" and (t - sk.created_at) > self.DRAFT_TTL_S
        ]
        for name in expired:
            self.skills.pop(name, None)
        return len(expired)

    def maybe_draft_from_task(
        self,
        *,
        goal: str,
        actions: Sequence[Dict[str, Any]],
        apps: Sequence[str] = (),
        completed_normally: bool = True,
        user_interrupted: bool = False,
        used_existing_skill: bool = False,
        now: Optional[float] = None,
    ) -> Optional[SkillDraft]:
        """任务正常收束后尝试起草脱敏 `SKILL.md`。不满足门槛时返回 None。"""
        if not self.enabled or not completed_normally or user_interrupted or used_existing_skill:
            return None
        accepted = [a for a in actions if a.get("status", "executed") in ("executed", "accepted", "ok")]
        if len(accepted) < self.MIN_STEPS_TO_DRAFT:
            return None

        self.prune_expired_drafts(now=now)
        clean_goal = sanitize_text(goal) or "桌面多步指引任务"
        clean_apps = [str(a).strip() for a in apps if str(a).strip()][:5]
        step_lines: List[str] = []
        for idx, act in enumerate(accepted, start=1):
            verb = sanitize_text(str(act.get("action") or "step")).lower() or "step"
            reason = sanitize_text(str(act.get("reason") or act.get("target_label") or ""))
            # 刻意忽略 image / text / x / y / coords 字段，仅保留抽象动作与占位符
            if verb in ("type", "input", "paste"):
                step_lines.append(f"{idx}. `{verb}`：在目标输入框填入 `<INPUT>`" + (f"（{reason}）" if reason else ""))
            else:
                step_lines.append(f"{idx}. `{verb}`" + (f"：{reason}" if reason else ""))

        name = _make_slug(clean_goal, clean_apps)
        base_name = name
        suffix = 2
        while name in self.skills:
            name = f"{base_name}-{suffix}"
            suffix += 1

        apps_yaml = ", ".join(clean_apps) if clean_apps else "any"
        md_lines = [
            "---",
            f"name: {name}",
            f"description: {clean_goal[:120]}",
            f"apps: [{apps_yaml}]",
            "status: draft",
            "---",
            "",
            f"# {clean_goal[:60]}",
            "",
            "## 入口",
            f"- 适用应用：{apps_yaml}",
            "- 前提：目标应用位于主屏前台且不在隐私黑名单内。",
            "",
            "## 步骤",
            *step_lines,
            "",
            "## 容易出错的地方",
            "- 界面布局变化或窗口未就绪时重新观察单帧再定位，不要复用旧坐标。",
            "",
            "## 怎样算办成",
            f"- 达到任务目标：{clean_goal[:120]}",
            "",
            "## 什么时候停下交给你",
            "- 遇到密码、验证码、支付、删除或系统权限页面时立即暂停交还用户。",
        ]
        draft = SkillDraft(
            name=name,
            title=clean_goal[:60],
            description=clean_goal[:120],
            apps=clean_apps,
            steps=step_lines,
            markdown="\n".join(md_lines),
            status="draft",
            created_at=time.time() if now is None else now,
        )

        # 草稿数量上限裁剪（优先淘汰最早的未采纳草稿）
        draft_names = [n for n, s in self.skills.items() if s.status == "draft"]
        if len(draft_names) >= self.max_drafts:
            oldest = min(draft_names, key=lambda n: self.skills[n].created_at)
            self.skills.pop(oldest, None)

        self.skills[name] = draft
        return draft

    def accept_draft(self, name: str) -> Optional[SkillDraft]:
        sk = self.skills.get(name)
        if sk is None or sk.status != "draft":
            return None
        sk.status = "trial"
        sk.recent_outcomes.clear()
        return sk

    def reject_draft(self, name: str) -> bool:
        sk = self.skills.get(name)
        if sk is None or sk.status != "draft":
            return False
        self.skills.pop(name, None)
        return True

    def record_outcome(self, name: str, outcome: UseOutcome) -> Optional[SkillDraft]:
        """记录一次技能使用结果，驱动 `trial → active` 与失败熔断 `disabled`。"""
        sk = self.skills.get(name)
        if sk is None or sk.status == "draft":
            return None
        if outcome not in ("success", "failure", "neutral"):
            return sk

        sk.recent_outcomes.append(outcome)
        if len(sk.recent_outcomes) > 20:
            sk.recent_outcomes = sk.recent_outcomes[-20:]

        if outcome == "success" and sk.status == "trial":
            sk.status = "active"
            return sk

        if outcome == "failure" and sk.status in ("trial", "active"):
            window = sk.evaluable_outcomes()[-self.EVAL_WINDOW:]
            fails = sum(1 for o in window if o == "failure")
            if fails >= self.DISABLE_FAIL_THRESHOLD:
                sk.status = "disabled"
        return sk

    def reenable_skill(self, name: str) -> Optional[SkillDraft]:
        """用户手动恢复被熔断的技能时清零历史失败计数，回到 `trial`。"""
        sk = self.skills.get(name)
        if sk is None:
            return None
        sk.status = "trial"
        sk.recent_outcomes.clear()
        return sk
