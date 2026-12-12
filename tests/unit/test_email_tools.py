"""单元测试：infra/tool_manager/tools/email_tools.py (send_owner_email)"""
from types import SimpleNamespace
from unittest.mock import MagicMock
import smtplib
import pytest

from infra.tool_manager.tools import email_tools


def _patch_cfg(monkeypatch, **overrides):
    defaults = dict(
        EMAIL_ENABLED=True,
        EMAIL_SMTP_HOST="smtp.example.com",
        EMAIL_SMTP_PORT=465,
        EMAIL_SMTP_USE_SSL=True,
        EMAIL_SMTP_USER="bot@example.com",
        EMAIL_SMTP_PASSWORD="secret-auth-code",
        EMAIL_FROM_NAME="小猫桌宠",
        EMAIL_OWNER_TO="owner@example.com",
        EMAIL_MIN_INTERVAL_SECONDS=60,
    )
    defaults.update(overrides)
    for k in defaults:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(email_tools, "_settings", lambda: SimpleNamespace(**defaults))
    email_tools._reset_cooldown_for_test()


def test_send_owner_email_missing_config(monkeypatch):
    _patch_cfg(monkeypatch, EMAIL_SMTP_HOST="", EMAIL_SMTP_PASSWORD="", EMAIL_OWNER_TO="")
    res = email_tools.send_owner_email("测试", "正文")
    assert res["success"] is False
    assert "EMAIL_SMTP_HOST" in res["error"]
    assert "EMAIL_SMTP_PASSWORD" in res["error"]
    assert "EMAIL_OWNER_TO" in res["error"]


def test_send_owner_email_disabled(monkeypatch):
    _patch_cfg(monkeypatch, EMAIL_ENABLED=False)
    res = email_tools.send_owner_email("测试", "正文")
    assert res["success"] is False
    assert "关闭" in res["error"]


def test_send_owner_email_validates_subject_and_body(monkeypatch):
    _patch_cfg(monkeypatch)
    assert email_tools.send_owner_email("   ", "正文")["success"] is False
    assert email_tools.send_owner_email("标题", "   ")["success"] is False


def test_send_owner_email_ssl_success_and_cooldown(monkeypatch):
    _patch_cfg(monkeypatch, EMAIL_OWNER_TO="owner1@example.com, owner2@example.com")
    fake_server = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = fake_server
    cm.__exit__.return_value = False
    mock_ssl_cls = MagicMock(return_value=cm)
    monkeypatch.setattr(smtplib, "SMTP_SSL", mock_ssl_cls)

    res = email_tools.send_owner_email("晚安\r\n注入测试", "主人早点休息～")
    assert res["success"] is True
    assert res["to"] == ["owner1@example.com", "owner2@example.com"]
    assert "\n" not in res["subject"] and "\r" not in res["subject"]
    fake_server.login.assert_called_once_with("bot@example.com", "secret-auth-code")
    fake_server.send_message.assert_called_once()

    # 冷却期内第二次发送应被限流拦截
    res2 = email_tools.send_owner_email("第二封", "不要刷屏")
    assert res2["success"] is False
    assert "频繁" in res2["error"]


def test_send_owner_email_starttls_html(monkeypatch):
    _patch_cfg(monkeypatch, EMAIL_SMTP_PORT=587, EMAIL_SMTP_USE_SSL=False, EMAIL_MIN_INTERVAL_SECONDS=0)
    fake_server = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = fake_server
    cm.__exit__.return_value = False
    mock_smtp_cls = MagicMock(return_value=cm)
    monkeypatch.setattr(smtplib, "SMTP", mock_smtp_cls)

    res = email_tools.send_owner_email("日报", "<h1>今日总结</h1><p>一切正常</p>", is_html=True)
    assert res["success"] is True
    fake_server.starttls.assert_called_once()
    fake_server.login.assert_called_once_with("bot@example.com", "secret-auth-code")
    sent_msg = fake_server.send_message.call_args[0][0]
    assert sent_msg.is_multipart()


def test_send_owner_email_auth_failure_does_not_leak_password(monkeypatch):
    _patch_cfg(monkeypatch)
    fake_server = MagicMock()
    fake_server.login.side_effect = smtplib.SMTPAuthenticationError(535, b"bad auth")
    cm = MagicMock()
    cm.__enter__.return_value = fake_server
    cm.__exit__.return_value = False
    monkeypatch.setattr(smtplib, "SMTP_SSL", MagicMock(return_value=cm))

    res = email_tools.send_owner_email("测试", "正文")
    assert res["success"] is False
    assert "认证失败" in res["error"]
    assert "secret-auth-code" not in res["error"]
