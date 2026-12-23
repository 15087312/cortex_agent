"""WS 握手鉴权 _ws_auth_ok 单元测试（HIGH-1 / CSWSH / fail-closed 安全修复回归）。

HTTP 中间件不覆盖 WebSocket，必须在握手处显式校验。规则与 HTTP 中间件一致：
- 强制拦截跨站浏览器来源（Origin 非本机或 Sec-Fetch-Site: cross-site）
- SIMPLE_API_KEY 未配置时：仅本机回环且未开启 AUTH_FAIL_CLOSED 放行，远程来源 fail-closed 拒绝
- 已配置：校验 X-API-Key header 或 ?api_key= 查询参数（仅 ASCII 走 hmac 常量时间比较）
"""
from types import SimpleNamespace

import pytest

from modules.thinking.api_stream import _ws_auth_ok
from config.settings import settings

_REMOTE_ORIGIN = "://".join(("https", "remote-peer.invalid"))
_LOCAL_ORIGIN = "://".join(("http", "127.0.0.1:8000"))


class _FakeWS:
    """实现 _ws_auth_ok 用到的 WebSocket 接口子集"""

    def __init__(self, headers=None, query_params=None, client_host="127.0.0.1"):
        self.headers = headers or {}
        self.query_params = query_params or {}
        self.client = SimpleNamespace(host=client_host) if client_host is not None else None


def _set_attr(name: str, value):
    old = getattr(settings, name, None)
    object.__setattr__(settings, name, value)
    return old


def _set_key(value: str) -> str:
    return _set_attr("SIMPLE_API_KEY", value)


def test_auth_disabled_when_no_key_on_loopback():
    """开发模式（未配置 SIMPLE_API_KEY 且来自本机回环）→ 放行"""
    old_key = _set_key("")
    old_fc = _set_attr("AUTH_FAIL_CLOSED", False)
    try:
        assert _ws_auth_ok(_FakeWS(client_host="127.0.0.1")) is True
    finally:
        _set_key(old_key)
        _set_attr("AUTH_FAIL_CLOSED", old_fc)


def test_reject_remote_or_missing_client_when_no_key():
    """未配置 SIMPLE_API_KEY 时，远程来源或缺失 client 必须 fail-closed 拒绝"""
    old_key = _set_key("")
    old_fc = _set_attr("AUTH_FAIL_CLOSED", False)
    try:
        assert _ws_auth_ok(_FakeWS(client_host="203.0.113.5")) is False
        assert _ws_auth_ok(_FakeWS(client_host=None)) is False
    finally:
        _set_key(old_key)
        _set_attr("AUTH_FAIL_CLOSED", old_fc)


def test_reject_loopback_when_auth_fail_closed_and_no_key():
    """开启 AUTH_FAIL_CLOSED 且未配置 Key 时，本机回环也必须拒绝"""
    old_key = _set_key("")
    old_fc = _set_attr("AUTH_FAIL_CLOSED", True)
    try:
        assert _ws_auth_ok(_FakeWS(client_host="127.0.0.1")) is False
    finally:
        _set_key(old_key)
        _set_attr("AUTH_FAIL_CLOSED", old_fc)


def test_reject_xff_non_loopback_hop_when_no_key():
    """X-Forwarded-For 包含任意非回环跳时不得视为本机回环"""
    old_key = _set_key("")
    old_fc = _set_attr("AUTH_FAIL_CLOSED", False)
    try:
        ws = _FakeWS(
            headers={"X-Forwarded-For": "127.0.0.1, 203.0.113.5"},
            client_host="127.0.0.1",
        )
        assert _ws_auth_ok(ws) is False
    finally:
        _set_key(old_key)
        _set_attr("AUTH_FAIL_CLOSED", old_fc)


def test_reject_cross_site_origin_and_sec_fetch_site():
    """CSWSH 防护：拦截非本机 Origin 与 Sec-Fetch-Site: cross-site，放行本机 Origin 与空 Origin"""
    old_key = _set_key("")
    old_fc = _set_attr("AUTH_FAIL_CLOSED", False)
    try:
        assert _ws_auth_ok(_FakeWS(headers={"Origin": _REMOTE_ORIGIN})) is False
        assert _ws_auth_ok(_FakeWS(headers={"Sec-Fetch-Site": "cross-site"})) is False
        assert _ws_auth_ok(_FakeWS(headers={"Origin": _LOCAL_ORIGIN})) is True
        assert _ws_auth_ok(_FakeWS(headers={})) is True
    finally:
        _set_key(old_key)
        _set_attr("AUTH_FAIL_CLOSED", old_fc)


def test_reject_cross_site_even_with_valid_key():
    old = _set_key("secret")
    try:
        ws = _FakeWS(
            headers={"Origin": _REMOTE_ORIGIN},
            query_params={"api_key": "secret"},
        )
        assert _ws_auth_ok(ws) is False
    finally:
        _set_key(old)


def test_reject_when_key_configured_but_missing():
    old = _set_key("secret")
    try:
        assert _ws_auth_ok(_FakeWS()) is False
    finally:
        _set_key(old)


def test_reject_wrong_header_key():
    old = _set_key("secret")
    try:
        assert _ws_auth_ok(_FakeWS(headers={"x-api-key": "wrong"})) is False
    finally:
        _set_key(old)


def test_non_ascii_key_returns_false_without_crash():
    """非 ASCII Key 必须返回 False，不得触发 hmac.compare_digest TypeError"""
    old = _set_key("secret")
    try:
        assert _ws_auth_ok(_FakeWS(query_params={"api_key": "测试"})) is False
        assert _ws_auth_ok(_FakeWS(headers={"X-API-Key": "测试"})) is False
    finally:
        _set_key(old)


def test_accept_header_key():
    old = _set_key("secret")
    try:
        assert _ws_auth_ok(_FakeWS(headers={"x-api-key": "secret"})) is True
    finally:
        _set_key(old)


def test_accept_query_key():
    """浏览器 WebSocket 无法设 header，走 ?api_key= 查询参数"""
    old = _set_key("secret")
    try:
        assert _ws_auth_ok(_FakeWS(query_params={"api_key": "secret"})) is True
    finally:
        _set_key(old)


def test_query_key_works_with_bad_header():
    """header 与 query 任一匹配即放行（兼容 CLI header + 前端 query 混用）"""
    old = _set_key("secret")
    try:
        ws = _FakeWS(headers={"x-api-key": "wrong"}, query_params={"api_key": "secret"})
        assert _ws_auth_ok(ws) is True
    finally:
        _set_key(old)
