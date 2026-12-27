"""api/auth.py — API Key 认证防御分支补测"""
from unittest.mock import patch

import pytest
from fastapi import HTTPException

import infra.auth as auth_mod


def test_require_api_key_header_valid():
    with patch.object(auth_mod.settings, "SIMPLE_API_KEY", "secret-key"):
        assert auth_mod.require_api_key(x_api_key="secret-key") == "secret-key"


def test_require_api_key_query_valid():
    with patch.object(auth_mod.settings, "SIMPLE_API_KEY", "secret-key"):
        assert auth_mod.require_api_key(x_api_key=None, api_key="secret-key") == "secret-key"


def test_require_api_key_missing_key_rejected():
    with patch.object(auth_mod.settings, "SIMPLE_API_KEY", "secret-key"):
        with pytest.raises(HTTPException) as ei:
            auth_mod.require_api_key(x_api_key=None, api_key=None)
        assert ei.value.status_code == 401


def test_require_api_key_wrong_key_rejected():
    with patch.object(auth_mod.settings, "SIMPLE_API_KEY", "secret-key"):
        with pytest.raises(HTTPException) as ei:
            auth_mod.require_api_key(x_api_key="wrong")
        assert ei.value.status_code == 401


def test_require_api_key_not_configured_500():
    """SIMPLE_API_KEY 为空 → 服务器认证未配置（23-24）"""
    with patch.object(auth_mod.settings, "SIMPLE_API_KEY", ""):
        with pytest.raises(HTTPException) as ei:
            auth_mod.require_api_key()
        assert ei.value.status_code == 500
        assert "认证未配置" in ei.value.detail


def test_require_api_key_accepts_ephemeral_ui_token_and_rejects_wrong_kind():
    """证伪：启用 SIMPLE_API_KEY 后，官方 UI 短期令牌必须可用，但非 ui 类别令牌必须拒绝。"""
    from infra.local_session import issue

    with patch.object(auth_mod.settings, "SIMPLE_API_KEY", "secret-key"):
        ui_tok = issue("ui", "secret-key", 60)
        other_tok = issue("other", "secret-key", 60)
        assert auth_mod.require_api_key(x_api_key=ui_tok) == ui_tok
        with pytest.raises(HTTPException) as ei:
            auth_mod.require_api_key(x_api_key=other_tok)
        assert ei.value.status_code == 401
