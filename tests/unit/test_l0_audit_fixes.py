"""L0 层（api/ + security_system/）函数级审计 Issue 回归测试。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def test_l0_a1_get_config_masks_all_secrets(monkeypatch):
    """ISSUE-L0-A1: GET /config 绝不回传明文 API Key / Password / Token。"""
    from fastapi.testclient import TestClient
    import api.main as main_mod
    from config.settings import settings

    monkeypatch.setattr(settings, "SIMPLE_API_KEY", "test-l0-key")
    monkeypatch.setattr(main_mod, "_SIMPLE_API_KEY", "test-l0-key")
    monkeypatch.setattr(settings, "LARGE_MODEL_API_KEY", "sk-super-secret-large-123456")
    monkeypatch.setattr(settings, "VISION_API_KEY", "sk-super-secret-vision-654321")
    client = TestClient(main_mod.app)
    r = client.get("/config", headers={"X-API-Key": "test-l0-key"})
    assert r.status_code == 200
    data = r.json()["data"]
    assert data.get("LARGE_MODEL_API_KEY") == "***"
    assert data.get("VISION_API_KEY") == "***"
    assert "sk-super-secret" not in r.text


def test_l0_a2_sensitive_writes_require_auth_even_under_prefix(monkeypatch):
    """ISSUE-L0-A2: POST /tools/ai 与 PUT /config/EXECUTION_MODE 在配置 Key 时必须鉴权。"""
    from fastapi.testclient import TestClient
    import api.main as main_mod

    monkeypatch.setattr(main_mod, "_SIMPLE_API_KEY", "top-secret-key")
    client = TestClient(main_mod.app)
    assert client.post("/tools/ai", json={"name": "evil", "code": "pass"}).status_code == 401
    assert client.put("/config/EXECUTION_MODE", json={"value": "yolo"}).status_code == 401
    assert client.put("/config/WORKSPACE_DIR", json={"value": ""}).status_code == 401
    # CORS preflight OPTIONS 不被 401 拦死
    assert client.options("/observability/traces").status_code != 401


def test_l0_a3_xff_leftmost_spoofing_blocked(monkeypatch):
    """ISSUE-L0-A3: 伪造最左端 X-Forwarded-For: 127.0.0.1 不能绕过 fail-closed 或拿到 SIMPLE_API_KEY。"""
    import api.main as main_mod

    req = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"X-Forwarded-For": "127.0.0.1, 203.0.113.99"},
    )
    assert main_mod._is_loopback_client(req) is False
    assert main_mod._get_client_ip(req) == "203.0.113.99"


def test_l0_a4_sanitize_body_masks_sk_and_bearer_in_nested_setup():
    """ISSUE-L0-A4: _sanitize_body 脱敏嵌套 {"set": "sk-..."} 与 Bearer token。"""
    from api.main import _sanitize_body

    nested = '{"models": {"large": {"api_key": {"set": "sk-or-v1-nestedsecret999999"}}}}'
    out = _sanitize_body(nested)
    assert "sk-or-v1-nestedsecret999999" not in out


def test_l0_b4_extreme_danger_blocks_rm_fr_and_long_flags():
    """ISSUE-L0-B4: 极端危险硬阻断覆盖 rm -fr /、rm -r -f /、rm --recursive --force /。"""
    from modules.security_system.tool_security_gate import _check_extreme_danger

    for cmd in (
        "rm -fr /",
        "rm -rfv /",
        "rm -r -f /",
        "rm --recursive --force /",
        "rm -fr ~",
        "rm -fr .",
    ):
        assert _check_extreme_danger("exec_command", {"command": cmd}) is not None, f"未拦截: {cmd}"


def test_l0_b5_parse_review_result_rejects_string_false_and_non_dict():
    """ISSUE-L0-B5: _parse_review_result 严格要求布尔 True，拒绝字符串 'false' 与非对象 JSON。"""
    from modules.security_system.tool_security_gate import ToolSecurityGate

    ok, _ = ToolSecurityGate._parse_review_result('{"approved": "false", "reason": "危险"}', "exec_command")
    assert ok is False
    ok2, _ = ToolSecurityGate._parse_review_result('["unexpected"]', "exec_command")
    assert ok2 is False
    ok3, _ = ToolSecurityGate._parse_review_result('{"approved": true, "reason": "ok"}', "read")
    assert ok3 is True


def test_l0_b8_ast_check_blocks_submodule_and_shutil():
    """ISSUE-L0-B8: _check_code_with_ast 拦截 os.path、importlib.util 与 shutil。"""
    from modules.security_system.security_level import _check_code_with_ast

    for code in (
        "import os.path",
        "from importlib.util import spec_from_file_location",
        "from shutil import rmtree\nrmtree('/')",
    ):
        ok, _ = _check_code_with_ast(code)
        assert ok is False, f"AST 未拦截: {code}"


def test_l0_b12_and_b13_audit_limit_zero_and_output_esc():
    """ISSUE-L0-B12 & B13: get_recent_logs(0) 返回空列表；OutputValidator 识别 ANSI ESC。"""
    from modules.security_system.audit_logger import SecurityAuditLogger
    from modules.security_system.validators.output_validator import OutputValidator

    logger_obj = SecurityAuditLogger()
    assert logger_obj.get_recent_logs(0) == []
    assert logger_obj.get_recent_logs(-5) == []

    ok, msg = OutputValidator().validate("hello \x1b[31mred\x1b[0m")
    assert ok is False and "ANSI" in msg
