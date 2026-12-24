"""应用级隐私过滤、区域共享边界与高风险操作二次确认守卫（PrivacyGuard）。"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


# 官方常见桌面应用的严格身份映射表（杜绝词边界/子串匹配导致 Fake Chrome / Chrome Helper 绕过）
_KNOWN_APP_GROUPS = (
    {
        "aliases": frozenset({"chrome", "google chrome", "com.google.chrome"}),
        "names": frozenset({"google chrome", "chrome"}),
        "identities": frozenset({"com.google.chrome", "chrome", "google chrome"}),
    },
    {
        "aliases": frozenset({"chrome canary", "google chrome canary", "com.google.chrome.canary"}),
        "names": frozenset({"google chrome canary"}),
        "identities": frozenset({"com.google.chrome.canary"}),
    },
    {
        "aliases": frozenset({"edge", "microsoft edge", "msedge", "com.microsoft.edgemac"}),
        "names": frozenset({"microsoft edge", "msedge"}),
        "identities": frozenset({"com.microsoft.edgemac", "msedge"}),
    },
    {
        "aliases": frozenset({"brave", "brave browser", "com.brave.browser"}),
        "names": frozenset({"brave browser", "brave"}),
        "identities": frozenset({"com.brave.browser", "brave"}),
    },
    {
        "aliases": frozenset({"safari", "com.apple.safari"}),
        "names": frozenset({"safari"}),
        "identities": frozenset({"com.apple.safari"}),
    },
    {
        "aliases": frozenset({"firefox", "org.mozilla.firefox"}),
        "names": frozenset({"firefox"}),
        "identities": frozenset({"org.mozilla.firefox", "firefox"}),
    },
    {
        "aliases": frozenset({"arc", "company.thebrowser.browser"}),
        "names": frozenset({"arc"}),
        "identities": frozenset({"company.thebrowser.browser", "arc"}),
    },
    {
        "aliases": frozenset({"vscode", "vs code", "visual studio code", "code", "com.microsoft.vscode"}),
        "names": frozenset({"visual studio code", "code"}),
        "identities": frozenset({"com.microsoft.vscode", "code"}),
    },
    {
        "aliases": frozenset(
            {"pycharm", "pycharm ce", "pycharm professional", "com.jetbrains.pycharm", "com.jetbrains.pycharm.ce"}
        ),
        "names": frozenset({"pycharm", "pycharm ce", "pycharm professional", "pycharm64"}),
        "identities": frozenset({"com.jetbrains.pycharm", "com.jetbrains.pycharm.ce", "pycharm", "pycharm64"}),
    },
    {
        "aliases": frozenset({"finder", "访达", "com.apple.finder"}),
        "names": frozenset({"finder", "访达"}),
        "identities": frozenset({"com.apple.finder"}),
    },
    {
        "aliases": frozenset({"wechat", "微信", "com.tencent.xinwechat"}),
        "names": frozenset({"wechat", "微信"}),
        "identities": frozenset({"com.tencent.xinwechat", "wechat"}),
    },
)
_BUNDLE_ID_RE = re.compile(r"^[a-z0-9_-]+(?:\.[a-z0-9_-]+)+$")


DEFAULT_SENSITIVE_APPS = (
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "dashlane",
    "proton pass",
    "keychain",
    "钥匙串",
    "com.apple.passwords",
    "alipay",
    "支付宝",
    "wechatpay",
    "微信支付",
    "bank",
    "网银",
    "系统设置",
    "system settings",
    "private browsing",
    "incognito",
    "无痕",
    "metamask",
    "coinbase",
    "binance",
    "authenticator",
)

_HIGH_RISK_PATTERNS = (
    # 资金与交易
    r"(?:支付|付款|转账|汇款|下单|购买|结账|充值|提现|扣款|\b(?:pay|payment|checkout|purchase|transfer|withdraw)\b)",
    # 明确不可逆的破坏性删除、格式化、卸载或高危命令行
    r"(?:格式化|卸载|清空回收站|清空废纸篓|彻底删除|永久删除|批量删除|删除全部|删除所有|删库|删表|移到废纸篓|移至回收站|rm\s+-[a-zA-Z]*r[a-zA-Z]*f|rm\s+-[a-zA-Z]*f[a-zA-Z]*r|\b(?:mkfs|wipefs|uninstall|drop\s+table|drop\s+database|truncate\s+table)\b)",
    # 凭据、密码与系统提权
    r"(?:输入密码|填写密码|修改密码|重置密码|密码|密钥|私钥|凭据|管理员授权|提权|\b(?:password|passwd|api[_-]?key|private[_-]?key|secret[_-]?key|sudo|chmod\s+777|chown\s+-R)\b)",
    # 不可逆的对外群发/公开发布/发送邮件
    r"(?:群发|公开发布|发送邮件|发邮件|\b(?:broadcast|mass\s+send)\b)",
)

# 仅在非文本编辑场景下才视为高风险的删除/清空词
_CONTEXTUAL_DELETE_PATTERN = r"(?:删除|清空|\b(?:delete|remove)\b)"
_BENIGN_TEXT_EDIT_PATTERNS = (
    r"(?:清空|删除|清除)(?:旧)?(?:输入|搜索|地址|文本|编辑|聊天|评论|消息)?(?:框|栏|内容|文字|文本|字符|草稿)",
    r"(?:退格|回退|删掉多|删除多|删除错|删错|改错|重新输入)",
    r"\b(?:clear|delete|remove)\s+(?:input|search|text|query|field|box|chars?|characters?|typo)\b",
)

# 非变更类 / 纯观察 / 提示类动作，绝不触发高风险确认
_NON_RISKY_ACTIONS = frozenset(
    {"wait", "move", "scroll", "show_dialog", "done", "ask", "replan_todo", "escalate", "guide_point"}
)


@dataclass
class GuardVerdict:
    allowed: bool
    requires_confirmation: bool = False
    code: str = "OK"
    message: str = ""


class PrivacyAndRiskGuard:
    """保护用户应用隐私、限制共享观察范围、拦截高风险自动执行。"""

    def __init__(
        self,
        *,
        allowed_apps: Optional[List[str]] = None,
        blocked_apps: Optional[List[str]] = None,
        allowed_region: Optional[Tuple[int, int, int, int]] = None,
        allowed_region_ratio: Optional[Tuple[float, float, float, float]] = None,
    ):
        self.allowed_apps = [a.strip().lower() for a in (allowed_apps or []) if a.strip()]
        raw_blocked = DEFAULT_SENSITIVE_APPS if blocked_apps is None else blocked_apps
        self.blocked_apps = [a.strip().lower() for a in raw_blocked if a.strip()]
        self.allowed_region = allowed_region
        self.allowed_region_ratio = allowed_region_ratio

    def update_scope(
        self,
        *,
        allowed_apps: Optional[List[str]] = None,
        allowed_region: Optional[Tuple[int, int, int, int]] = None,
        allowed_region_ratio: Optional[Tuple[float, float, float, float]] = None,
    ) -> None:
        """运行中动态更新应用白名单与授权区域，立即对后续观察与动作生效。"""
        if allowed_apps is not None:
            self.allowed_apps = [a.strip().lower() for a in allowed_apps if a.strip()]
        self.allowed_region = allowed_region
        self.allowed_region_ratio = allowed_region_ratio

    def resolve_allowed_region(
        self,
        image_size: Optional[Tuple[int, int]] = None,
    ) -> Optional[Tuple[int, int, int, int]]:
        """将按比例授权的区域动态换算为当前画面的真实像素矩形（支持任意屏幕分辨率）。"""
        import math as _math

        if self.allowed_region_ratio is not None and image_size is not None:
            w, h = max(1, int(image_size[0])), max(1, int(image_size[1]))
            rx1, ry1, rx2, ry2 = self.allowed_region_ratio
            vals = (rx1, ry1, rx2, ry2)
            if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and _math.isfinite(float(v)) for v in vals):
                raise ValueError("allowed_region_ratio contains non-finite value")
            return (
                int(round(rx1 * w)),
                int(round(ry1 * h)),
                int(round(rx2 * w)),
                int(round(ry2 * h)),
            )
        return self.allowed_region

    @staticmethod
    def _strip_app_suffix(name: str) -> str:
        s = " ".join((name or "").strip().lower().split())
        for suf in (".app", ".exe"):
            if s.endswith(suf):
                s = s[:-len(suf)].strip()
        return s

    @staticmethod
    def _is_bundle_id(val: str) -> bool:
        s = (val or "").strip().lower()
        if not s or s.endswith((".app", ".exe")):
            return False
        return bool(_BUNDLE_ID_RE.match(s))

    @classmethod
    def _extract_proc_basename(cls, val: str) -> str:
        s = (val or "").strip().lower()
        if not s:
            return ""
        if "/" in s or "\\" in s:
            s = os.path.basename(s.replace("\\", "/"))
        return cls._strip_app_suffix(s)

    @staticmethod
    def _find_known_group(token: str) -> Optional[Dict[str, frozenset]]:
        for grp in _KNOWN_APP_GROUPS:
            if token in grp["aliases"]:
                return grp
        return None

    @classmethod
    def _matches_allowed_app(cls, allowed: str, app_name: str, bundle_or_proc: str) -> bool:
        """按 Bundle ID / 进程身份 / 精确应用名匹配白名单，绝不放行 Fake Chrome / Chrome Helper 等伪造或辅助进程。"""
        raw_want = " ".join((allowed or "").strip().lower().split())
        want = cls._strip_app_suffix(raw_want)
        if not want:
            return False

        app_clean = cls._strip_app_suffix(app_name)
        bundle_raw = (bundle_or_proc or "").strip().lower()
        bundle_clean = cls._strip_app_suffix(bundle_raw)
        proc_base = cls._extract_proc_basename(bundle_raw)

        # 1) 用户显式授权 Bundle ID（如 com.google.Chrome）：仅允许与真实 Bundle ID 精确相等（fail-closed）
        if cls._is_bundle_id(raw_want):
            return bool(bundle_raw) and (bundle_raw == raw_want or bundle_clean == raw_want)

        group = cls._find_known_group(want)

        # 2) 窗口携带真实 Bundle ID / 进程身份时：优先按精确身份校验，防止恶意程序伪造显示名为 "Google Chrome"
        if bundle_raw:
            if group is not None:
                ids = group["identities"]
                return bundle_raw in ids or bundle_clean in ids or proc_base in ids
            if bundle_raw == raw_want or bundle_clean == want or proc_base == want:
                return True
            # 未在内置映射表中的自定义应用（如 TextEdit + com.apple.TextEdit）：要求应用名完全精确相等
            return bool(app_clean) and app_clean == want

        # 3) 未提供 Bundle ID（仅 2 元组）时：仅允许已知官方精确别名集或完整应用名精确相等，彻底禁用子串/词边界匹配
        if group is not None:
            return app_clean in group["names"]
        return bool(app_clean) and app_clean == want

    def check_window(self, window: Tuple[Optional[str], ...]) -> GuardVerdict:
        app_name = str(window[0] or "").strip() if len(window) >= 1 else ""
        title = str(window[1] or "").strip() if len(window) >= 2 else ""
        bundle_or_proc = str(window[2] or "").strip() if len(window) >= 3 else ""
        # 隐私黑名单采取 fail-closed：应用名、进程/Bundle ID、窗口标题任一命中敏感词均拦截
        haystack = f"{app_name} {title} {bundle_or_proc}".lower()

        for blocked in self.blocked_apps:
            if not blocked:
                continue
            matched = (
                bool(re.search(rf"\b{re.escape(blocked)}\b", haystack))
                if blocked == "bank"
                else (blocked in haystack)
            )
            if matched:
                return GuardVerdict(
                    allowed=False,
                    code="PRIVACY_BLOCKED_APP",
                    message=f"当前前台窗口属于隐私保护应用（{app_name or title}），已禁止自动观察与操作",
                )

        if self.allowed_apps:
            # P0：若窗口已带第 3 槽位但身份为空/未验证（如截图与身份查询不一致），严禁降级按显示名放行
            if len(window) >= 3 and not bundle_or_proc:
                return GuardVerdict(
                    allowed=False,
                    code="APP_IDENTITY_UNVERIFIED",
                    message=f"无法确认应用（{app_name or title or '未知'}）的进程/Bundle ID 身份，已拒绝降级放行",
                )
            # 应用白名单只按精确名或 Bundle ID/进程身份匹配，禁止 Fake Chrome / Chrome Helper 伪造绕过
            if not any(self._matches_allowed_app(ok, app_name, bundle_or_proc) for ok in self.allowed_apps):
                return GuardVerdict(
                    allowed=False,
                    code="APP_OUT_OF_SCOPE",
                    message=f"当前应用（{app_name or title or '未知'}）不在授权观察/操作范围内",
                )

        return GuardVerdict(allowed=True)

    def check_region(
        self,
        params: Dict[str, Any],
        *,
        image_size: Optional[Tuple[int, int]] = None,
    ) -> GuardVerdict:
        import math as _math

        points = []
        try:
            for kx, ky in (("x", "y"), ("end_x", "end_y")):
                vx, vy = params.get(kx), params.get(ky)
                if (vx is None) != (vy is None):
                    raise ValueError("incomplete coordinate pair")
                if vx is not None and vy is not None:
                    if (
                        isinstance(vx, bool)
                        or isinstance(vy, bool)
                        or not isinstance(vx, (int, float))
                        or not isinstance(vy, (int, float))
                    ):
                        raise TypeError("coordinate must be a real int or float")
                    fvx, fvy = float(vx), float(vy)
                    if not (_math.isfinite(fvx) and _math.isfinite(fvy)):
                        raise ValueError("non-finite coordinate")
                    points.append((fvx, fvy))
        except (TypeError, ValueError, OverflowError):
            return GuardVerdict(
                allowed=False,
                code="INVALID_COORDS",
                message="目标坐标参数非法，无法校验授权区域边界",
            )
        if self.allowed_region_ratio is not None and image_size is None:
            return GuardVerdict(
                allowed=False,
                code="REGION_UNVERIFIED",
                message="已配置按比例授权区域但缺少画面尺寸，已 fail-closed 拒绝操作",
            )
        try:
            region = self.resolve_allowed_region(image_size)
        except (TypeError, ValueError, OverflowError):
            return GuardVerdict(
                allowed=False,
                code="INVALID_REGION",
                message="授权区域比例参数非法，已 fail-closed 拒绝操作",
            )
        if not region:
            return GuardVerdict(allowed=True)
        x1, y1, x2, y2 = region
        for px, py in points:
            if not (x1 <= px <= x2 and y1 <= py <= y2):
                return GuardVerdict(
                    allowed=False,
                    code="REGION_OUT_OF_SCOPE",
                    message=f"目标坐标 ({px}, {py}) 超出已授权的共享区域范围",
                )
        return GuardVerdict(allowed=True)

    def assess_action_risk(self, action: str, params: Dict[str, Any], reason: str = "") -> GuardVerdict:
        """判定是否属于高风险操作，仅在真正有风险时要求用户二次确认。"""
        act_norm = str(action or "").strip().lower()
        if act_norm in _NON_RISKY_ACTIONS:
            return GuardVerdict(allowed=True, requires_confirmation=False)

        raw_tool_params = params.get("params")
        tool_params_text = str(raw_tool_params) if raw_tool_params else ""
        # 不把单纯按键名（如 key="delete"/"backspace"）拼入高风险文本，避免退格/删字误触发确认
        text = " ".join([
            str(reason or ""),
            str(params.get("text") or ""),
            str(params.get("target_label") or ""),
            str(params.get("tool") or ""),
            tool_params_text,
        ]).strip()
        if not text:
            return GuardVerdict(allowed=True, requires_confirmation=False)

        for pat in _HIGH_RISK_PATTERNS:
            if re.search(pat, text, re.IGNORECASE):
                return GuardVerdict(
                    allowed=True,
                    requires_confirmation=True,
                    code="HIGH_RISK_CONFIRM",
                    message=f"检测到高风险操作（{reason or action}），需要用户二次确认后才能执行",
                )

        # 上下文删除判定：放行输入框清空/删字等日常编辑，仅对文件/数据/账号等删除触发确认
        if re.search(_CONTEXTUAL_DELETE_PATTERN, text, re.IGNORECASE):
            if not any(re.search(bp, text, re.IGNORECASE) for bp in _BENIGN_TEXT_EDIT_PATTERNS):
                return GuardVerdict(
                    allowed=True,
                    requires_confirmation=True,
                    code="HIGH_RISK_CONFIRM",
                    message=f"检测到高风险删除操作（{reason or action}），需要用户二次确认后才能执行",
                )
        return GuardVerdict(allowed=True, requires_confirmation=False)

    def check_all(
        self,
        *,
        window: Tuple[Optional[str], ...],
        action: str,
        params: Dict[str, Any],
        reason: str = "",
        image_size: Optional[Tuple[int, int]] = None,
    ) -> GuardVerdict:
        wv = self.check_window(window)
        if not wv.allowed:
            return wv
        rv = self.check_region(params, image_size=image_size)
        if not rv.allowed:
            return rv
        return self.assess_action_risk(action, params, reason)
