# @link:block Email_SendOwner_Emit = Guard · Emit
"""send_owner_email 工具 — 向主人预设邮箱发送邮件通知。

安全边界：
- 收件人严格锁定为配置项 `EMAIL_OWNER_TO`（主人本人在 .env 或 ~/.cortex/settings.json 中配置），
  不接受 AI 传入任意第三方收件地址，防止提示词注入导致的信息外泄或垃圾邮件。
- 内置发送冷却时间（`EMAIL_MIN_INTERVAL_SECONDS`，默认 60 秒）与主题/正文长度上限，
  防止桌宠或自主循环高频刷屏。
- 仅使用 Python 标准库（smtplib / ssl / email.message），零额外第三方依赖。
"""
from __future__ import annotations

import os
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, Dict, List

from infra.tool_manager.tool_registry import ToolRegistry
from utils.logger import setup_logger

logger = setup_logger("email_tools")

_SEND_LOCK = threading.Lock()
_LAST_SENT_AT: float = 0.0

_MAX_SUBJECT_CHARS = 200
_MAX_BODY_CHARS = 20000
_SMTP_TIMEOUT_SECONDS = 20


# @link:block FnInfraToolManagerToolsEmailToolsGetSettings_a1c401 = Structure
def _settings():
    from config.settings import settings
    return settings


# @link:block FnInfraToolManagerToolsEmailToolsReadStr_a1c402 = Structure
def _read_str(key: str, default: str = "") -> str:
    env_val = os.environ.get(key)
    if env_val is not None and env_val.strip():
        return env_val.strip()
    val = getattr(_settings(), key, default)
    return str(val).strip() if val is not None else default


# @link:block FnInfraToolManagerToolsEmailToolsReadBool_a1c403 = Structure
def _read_bool(key: str, default: bool) -> bool:
    env_val = os.environ.get(key)
    if env_val is not None and env_val.strip():
        return env_val.strip().lower() in ("1", "true", "yes", "on")
    val = getattr(_settings(), key, default)
    return bool(val)


# @link:block FnInfraToolManagerToolsEmailToolsReadInt_a1c404 = Structure
def _read_int(key: str, default: int) -> int:
    env_val = os.environ.get(key)
    if env_val is not None and env_val.strip():
        raw: Any = env_val.strip()
    else:
        val = getattr(_settings(), key, None)
        raw = default if val is None else val
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


# @link:block FnInfraToolManagerToolsEmailToolsParseRecipients_a1c405 = Structure
def _parse_recipients(raw: str) -> List[str]:
    if not raw:
        return []
    parts = [p.strip() for p in raw.replace(";", ",").split(",")]
    recipients: List[str] = []
    for addr in parts:
        if not addr or "\r" in addr or "\n" in addr:
            continue
        if "@" in addr and "." in addr.split("@", 1)[-1]:
            if addr not in recipients:
                recipients.append(addr)
    return recipients


# @link:block FnInfraToolManagerToolsEmailToolsResetCooldown_a1c406 = Structure
def _reset_cooldown_for_test() -> None:
    """仅供单元测试重置冷却状态。"""
    global _LAST_SENT_AT
    with _SEND_LOCK:
        _LAST_SENT_AT = 0.0


# @link:block FnInfraToolManagerToolsEmailToolsSendOwnerEmail_a1c407 = Structure
@ToolRegistry.register(
    "send_owner_email",
    description=(
        "给主人预设邮箱发送一封邮件（用于重要提醒、长任务结果汇报、每日总结或想给主人留一封信）。"
        "收件人固定为主人在配置中设定的 EMAIL_OWNER_TO，不可发给陌生人；内置冷却防刷屏。"
    ),
    params={
        "subject": "邮件标题（必填，简洁明确，最多 200 字）",
        "body": "邮件正文内容（必填，支持纯文本或 HTML）",
        "is_html": {
            "type": "boolean",
            "description": "可选，正文是否为 HTML 格式（默认 false，按纯文本发送）",
        },
    },
    risk_level="MEDIUM",
    category="mutation",
    tags=["communication", "email", "pet"],
    core=True,
)
def send_owner_email(subject: str, body: str, is_html: bool = False) -> Dict[str, Any]:
    """向主人预设邮箱发送邮件（仅支持发给 EMAIL_OWNER_TO）。"""
    global _LAST_SENT_AT

    if not _read_bool("EMAIL_ENABLED", True):
        return {"success": False, "error": "邮件功能已在配置中关闭（EMAIL_ENABLED=false）"}

    clean_subject = (subject or "").replace("\r", " ").replace("\n", " ").strip()
    clean_body = (body or "").strip()
    if not clean_subject:
        return {"success": False, "error": "邮件标题 subject 不能为空"}
    if not clean_body:
        return {"success": False, "error": "邮件正文 body 不能为空"}
    if len(clean_subject) > _MAX_SUBJECT_CHARS:
        clean_subject = clean_subject[:_MAX_SUBJECT_CHARS]
    if len(clean_body) > _MAX_BODY_CHARS:
        clean_body = clean_body[:_MAX_BODY_CHARS] + "\n\n...(内容过长已截断)"

    smtp_host = _read_str("EMAIL_SMTP_HOST")
    smtp_port = _read_int("EMAIL_SMTP_PORT", 465)
    use_ssl = _read_bool("EMAIL_SMTP_USE_SSL", True)
    smtp_user = _read_str("EMAIL_SMTP_USER")
    smtp_password = _read_str("EMAIL_SMTP_PASSWORD")
    from_name = _read_str("EMAIL_FROM_NAME", "Cortex AI").replace("\r", " ").replace("\n", " ")
    recipients = _parse_recipients(_read_str("EMAIL_OWNER_TO"))

    missing = []
    if not smtp_host:
        missing.append("EMAIL_SMTP_HOST")
    if not smtp_user:
        missing.append("EMAIL_SMTP_USER")
    if not smtp_password:
        missing.append("EMAIL_SMTP_PASSWORD")
    if not recipients:
        missing.append("EMAIL_OWNER_TO")
    if missing:
        return {
            "success": False,
            "error": (
                f"邮件未配置完成，缺少：{', '.join(missing)}。"
                "请在 .env 或 ~/.cortex/settings.json 中填写 SMTP 服务器、发件账号、授权码与主人收件邮箱 EMAIL_OWNER_TO。"
            ),
        }

    min_interval = max(0, _read_int("EMAIL_MIN_INTERVAL_SECONDS", 60))
    now = time.monotonic()
    with _SEND_LOCK:
        if min_interval > 0 and _LAST_SENT_AT > 0:
            elapsed = now - _LAST_SENT_AT
            if elapsed < min_interval:
                wait_sec = int(min_interval - elapsed) + 1
                return {
                    "success": False,
                    "error": f"发送过于频繁，请 {wait_sec} 秒后再给主人发邮件（冷却时间 {min_interval}s）",
                }

    msg = EmailMessage()
    msg["From"] = formataddr((from_name, smtp_user)) if from_name else smtp_user
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = clean_subject
    if is_html:
        msg.set_content("请使用支持 HTML 的邮件客户端查看本邮件。", subtype="plain", charset="utf-8")
        msg.add_alternative(clean_body, subtype="html", charset="utf-8")
    else:
        msg.set_content(clean_body, subtype="plain", charset="utf-8")

    try:
        ctx = ssl.create_default_context()
        if use_ssl:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=_SMTP_TIMEOUT_SECONDS, context=ctx) as server:
                server.login(smtp_user, smtp_password)
                server.send_message(msg, from_addr=smtp_user, to_addrs=recipients)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=_SMTP_TIMEOUT_SECONDS) as server:
                server.ehlo()
                server.starttls(context=ctx)
                server.ehlo()
                server.login(smtp_user, smtp_password)
                server.send_message(msg, from_addr=smtp_user, to_addrs=recipients)
    except smtplib.SMTPAuthenticationError:
        logger.warning("[email_tools] SMTP 认证失败 (host=%s user=%s)", smtp_host, smtp_user)
        return {"success": False, "error": "SMTP 登录认证失败，请检查 EMAIL_SMTP_USER 与邮箱授权码 EMAIL_SMTP_PASSWORD"}
    except Exception as e:
        logger.warning("[email_tools] 发送邮件失败 (host=%s:%s): %s", smtp_host, smtp_port, e)
        return {"success": False, "error": f"发送邮件失败：{e}"}

    with _SEND_LOCK:
        _LAST_SENT_AT = time.monotonic()

    logger.info("[email_tools] 已向主人发送邮件: to=%s subject=%s", recipients, clean_subject[:60])
    return {
        "success": True,
        "to": recipients,
        "subject": clean_subject,
        "message": f"已成功向主人邮箱（{', '.join(recipients)}）发送邮件：《{clean_subject}》",
    }
