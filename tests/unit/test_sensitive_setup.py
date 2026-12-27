"""Phase 3 单元测试：统一敏感配置出口 (/setup/sensitive/*)、脱敏、鉴权、回滚、幂等与系统权限封装。"""
from __future__ import annotations

import io
import json
import sys
import wave
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from fastapi.testclient import TestClient


def _make_wav(freq: float = 200.0, duration: float = 1.5, sr: int = 16000) -> bytes:
    t = np.linspace(0.0, duration, int(sr * duration), endpoint=False, dtype=np.float32)
    sig = (0.6 * np.sin(2 * np.pi * freq * t) + 0.3 * np.sin(2 * np.pi * freq * 2 * t)) * 0.4
    pcm = (np.clip(sig, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return buf.getvalue()


def _make_silent_wav(duration: float = 1.5, sr: int = 16000) -> bytes:
    pcm = np.zeros(int(sr * duration), dtype=np.int16).tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return buf.getvalue()


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """隔离 settings.json、pet.db、speaker_profiles、state/audit 文件。"""
    from config.settings import settings
    from infra.data_process.core import speaker_classifier as sc_mod
    from modules.desktop_pet.store import PetStore
    from modules.management import sensitive_setup as ss_mod

    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(type(settings), "_USER_CONFIG_PATH", settings_path)
    monkeypatch.setattr(settings, "LARGE_MODEL_API_KEY", "")
    monkeypatch.setattr(settings, "LARGE_MODEL_API_URL", "")
    monkeypatch.setattr(settings, "LARGE_MODEL_NAME", "")
    monkeypatch.setattr(settings, "VOICEPRINT_ENABLED", False)
    monkeypatch.setattr(settings, "VOICEPRINT_THRESHOLD", 0.75)

    store = PetStore(db_path=str(tmp_path / "pet.db"))
    monkeypatch.setattr(PetStore, "_instance", store)
    monkeypatch.setattr(PetStore, "get_instance", classmethod(lambda cls: store))

    class _TestHarmonicEncoder:
        accepts_raw_wav = True

        def embed_utterance(self, wav: np.ndarray, sr: int = 16000):
            arr = np.asarray(wav, dtype=np.float32)
            if len(arr) < int(sr * 0.3) or float(np.max(np.abs(arr))) <= 1e-6:
                return None
            spec = np.abs(np.fft.rfft(arr))
            freqs = np.fft.rfftfreq(len(arr), d=1.0 / sr)
            peak_hz = float(freqs[int(np.argmax(spec))])
            angle = np.clip((peak_hz - 100.0) / 400.0, 0.0, 1.0) * (np.pi / 2.0)
            return np.array([np.cos(angle), np.sin(angle)], dtype=np.float32)

    clf = sc_mod.SpeakerClassifier(data_dir=str(tmp_path / "speakers"))
    clf.encoder = _TestHarmonicEncoder()
    clf.backend = "campplus_onnx"
    clf._initialized = True
    monkeypatch.setattr(sc_mod, "_default_classifier", clf)
    monkeypatch.setattr(sc_mod, "get_default_classifier", AsyncMock(return_value=clf))

    state_file = tmp_path / "sensitive_setup_state.json"
    audit_file = tmp_path / "sensitive_setup_audit.jsonl"
    monkeypatch.setattr(ss_mod, "_state_file_path", lambda: state_file)
    monkeypatch.setattr(ss_mod, "_audit_file_path", lambda: audit_file)
    ss_mod._idempotency_cache.clear()

    return {
        "tmp_path": tmp_path,
        "settings": settings,
        "settings_path": settings_path,
        "store": store,
        "clf": clf,
        "state_file": state_file,
        "audit_file": audit_file,
    }


def test_sensitive_setup_status_masks_keys_and_never_leaks_plaintext(isolated_env, monkeypatch):
    from modules.management import sensitive_setup as ss_mod

    monkeypatch.setattr(isolated_env["settings"], "LARGE_MODEL_API_KEY", "sk-super-secret-9988")
    isolated_env["store"].update_config({"api_key": "sk-pet-secret-4321"})

    st = ss_mod.get_sensitive_setup_status()
    raw_dump = json.dumps(st, ensure_ascii=False)
    assert "sk-super-secret-9988" not in raw_dump
    assert "sk-pet-secret-4321" not in raw_dump
    assert st["models"]["large"]["configured"] is True
    assert st["models"]["large"]["key_last4"] == "9988"
    assert st["pet"]["configured"] is True
    assert st["pet"]["key_last4"] == "4321"
    assert st["voice"]["owner_configured"] is False
    assert st["voice"]["always_on_allowed"] is True
    assert st["voice"]["owner_only"] is False
    assert st["voice"]["listen_scope"] == "all"


@pytest.mark.asyncio
async def test_apply_full_batch_idempotency_and_clear_semantics(isolated_env):
    from modules.management import sensitive_setup as ss_mod

    samples = [_make_wav(190.0), _make_wav(191.0), _make_wav(189.0)]
    payload = {
        "models": {
            "large": {
                "api_key": {"set": "sk-large-secret-abcd"},
                "api_url": "https://api.example.com/v1",
                "model": "gpt-4o",
            }
        },
        "pet": {
            "api_key": {"set": "sk-pet-secret-efgh"},
            "api_url": "https://api.deepseek.com",
            "model": "deepseek-chat",
        },
        "voice": {
            "owner_name": "主人",
            "voiceprint_enabled": True,
            "requested_mode": "always_on",
            "auto_speak": True,
        },
    }

    code, body = await ss_mod.apply_sensitive_setup(payload, owner_samples=samples, idempotency_key="idem-1")
    assert code == 200
    assert body["success"] is True
    assert "models.large" in body["applied"]
    assert "pet" in body["applied"]
    assert "voice.owner" in body["applied"]
    assert body["owner"]["configured"] is True
    assert body["voice"]["effective_mode"] == "always_on"

    # 幂等键重复提交直接返回缓存结果
    code2, body2 = await ss_mod.apply_sensitive_setup(payload, owner_samples=samples, idempotency_key="idem-1")
    assert code2 == 200 and body2 == body

    # 审计日志存在且绝不含明文密钥
    audit_text = isolated_env["audit_file"].read_text(encoding="utf-8")
    assert "sk-large-secret-abcd" not in audit_text
    assert "sk-pet-secret-efgh" not in audit_text
    assert "models.large" in audit_text

    # 显式 clear 语义清除 Key
    code3, body3 = await ss_mod.apply_sensitive_setup({"models": {"large": {"api_key": {"clear": True}}}})
    assert code3 == 200 and body3["success"] is True
    assert isolated_env["settings"].LARGE_MODEL_API_KEY == ""

    # 禁止 null 隐式清空
    code4, body4 = await ss_mod.apply_sensitive_setup({"models": {"large": {"api_key": None}}})
    assert code4 == 422 and body4["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_apply_quality_failure_writes_nothing_and_rollback_on_persist_error(isolated_env, monkeypatch):
    from modules.management import sensitive_setup as ss_mod

    # 样本质量失败 → settings 和 pet.db 都不应被修改
    bad_samples = [_make_wav(190.0), _make_silent_wav(), _make_wav(190.0)]
    code, body = await ss_mod.apply_sensitive_setup(
        {"models": {"large": {"api_key": {"set": "sk-should-not-save"}}}},
        owner_samples=bad_samples,
    )
    assert code == 422 and body["code"] == "SAMPLE_QUALITY_FAILED"
    assert isolated_env["settings"].LARGE_MODEL_API_KEY == ""
    assert isolated_env["clf"].has_owner() is False

    # 写 pet.db 失败时，settings 回滚
    monkeypatch.setattr(isolated_env["store"], "update_config", MagicMock(side_effect=RuntimeError("db locked")))
    code_rb, body_rb = await ss_mod.apply_sensitive_setup({
        "models": {"large": {"api_key": {"set": "sk-will-rollback"}}},
        "pet": {"api_key": {"set": "sk-pet-fail"}},
    })
    assert code_rb == 500 and body_rb["code"] == "PERSIST_FAILED"
    assert isolated_env["settings"].LARGE_MODEL_API_KEY == ""


def test_api_auth_loopback_and_legacy_config_409(isolated_env, monkeypatch):
    import api.main as api_main

    monkeypatch.setattr(api_main, "_SIMPLE_API_KEY", "top-secret-key")
    client = TestClient(api_main.app)

    # 1) 无 X-API-Key 访问 /setup/sensitive/status → 401
    r_unauth = client.get("/setup/sensitive/status")
    assert r_unauth.status_code == 401

    # 2) 带正确 X-API-Key 访问 → 200
    r_ok = client.get("/setup/sensitive/status", headers={"X-API-Key": "top-secret-key"})
    assert r_ok.status_code == 200
    assert r_ok.json()["success"] is True

    # 3) 伪造公网 X-Forwarded-For → 403 LOOPBACK_ONLY
    r_remote = client.get(
        "/setup/sensitive/status",
        headers={"X-API-Key": "top-secret-key", "X-Forwarded-For": "8.8.8.8"},
    )
    assert r_remote.status_code == 403
    assert r_remote.json()["code"] == "LOOPBACK_ONLY"

    # 4) 旧 PUT /config/LARGE_MODEL_API_KEY → 409 USE_SENSITIVE_SETUP
    r_legacy = client.put(
        "/config/LARGE_MODEL_API_KEY",
        json={"value": "sk-old-path"},
        headers={"X-API-Key": "top-secret-key"},
    )
    assert r_legacy.status_code == 409
    assert r_legacy.json()["code"] == "USE_SENSITIVE_SETUP"


def test_system_permissions_mapping_and_pyobjc_fallback(monkeypatch):
    from modules.management import system_permissions as sp

    monkeypatch.setattr(sp.sys, "platform", "darwin")
    # PyObjC 缺失时诚实返回 unknown（绝不假装 granted）
    monkeypatch.setitem(sys.modules, "AVFoundation", None)
    monkeypatch.setitem(sys.modules, "Quartz", None)
    monkeypatch.setitem(sys.modules, "ApplicationServices", None)

    st = sp.get_all_permissions_status()
    assert st["microphone"]["state"] == "unknown"
    assert st["screen_recording"]["state"] == "unknown"
    assert st["screen_recording"]["restart_required"] is True
    assert st["accessibility"]["state"] == "unknown"
    assert st["accessibility"]["restart_required"] is True


def test_vault_no_plaintext_reload_rotate_and_clear(isolated_env, isolated_credential_vault):
    from infra.secret_store import PREFIX

    cfg, store = isolated_env["settings"], isolated_env["store"]
    name = "LARGE_MODEL_API_KEY"
    cfg.save_user_config([name], values={name: "secret-for-test"})
    store.update_config({"api_key": "pet-secret-for-test"})
    disk = isolated_env["settings_path"].read_text()
    assert PREFIX in disk and "secret-for-test" not in disk
    with store._connect() as conn:
        assert conn.execute("select api_key from pet_config").fetchone()[0].startswith(PREFIX)
    cfg._load_user_config()
    assert cfg.LARGE_MODEL_API_KEY == "secret-for-test"
    assert store.get_config()["api_key"] == "pet-secret-for-test"
    cfg.save_user_config([name], values={name: "updated-key"})
    assert "secret-for-test" not in isolated_credential_vault.entries.values()
    cfg.save_user_config([name], values={name: ""})
    store.update_config({"api_key": ""})
    assert not isolated_credential_vault.entries


def test_vault_failure_preserves_config(isolated_env, monkeypatch, isolated_credential_vault):
    from infra.secret_store import VaultError
    from unittest.mock import Mock

    cfg = isolated_env["settings"]
    path = isolated_env["settings_path"]
    before = path.read_bytes()
    monkeypatch.setattr(isolated_credential_vault, "set_password", Mock(side_effect=OSError("fake-key")))
    with pytest.raises(VaultError) as exc:
        cfg.save_user_config(["LARGE_MODEL_API_KEY"], values={"LARGE_MODEL_API_KEY": "fake-key"})
    assert "fake-key" not in str(exc.value)
    assert path.read_bytes() == before


def test_client_session_and_single_use_write(isolated_env, monkeypatch):
    import api.main as main
    from infra.local_session import proxy_secret, entering_credentials
    from modules.management import sensitive_setup as setup

    monkeypatch.setattr(main, "_SIMPLE_API_KEY", "local-test-auth")
    client = TestClient(main.app)
    assert "local-test-auth" not in client.get("/config/api-key").text
    assert client.post("/config/client-session").status_code == 403
    headers = {"Origin": "https://localhost:8765", "X-Cortex-Bridge": proxy_secret()}
    assert client.post("/config/client-session", headers=dict(headers, Origin="https://untrusted.invalid")).status_code == 403
    r = client.post("/config/client-session", headers=headers)
    assert r.status_code == 200 and "local-test-auth" not in r.text
    headers["X-API-Key"] = r.json()["data"]["session_token"]
    assert client.post("/setup/sensitive/ticket", headers=headers).status_code == 200
    assert not entering_credentials()
    ticket = client.post("/setup/sensitive/ticket?entry=1", headers=headers)
    assert ticket.status_code == 200 and entering_credentials()
    headers["X-Cortex-Ticket"] = ticket.json()["ticket"]
    payload = {"payload": '{"models":{"large":{"api_key":{"set":"dummy-12345"}}}}'}
    apply = "/setup/sensitive/apply"
    monkeypatch.setattr(setup, "apply_sensitive_setup", AsyncMock(return_value=(200, {"success": True})))
    assert client.post(apply, headers=dict(headers, Origin="https://localhost:8766"), data=payload).status_code == 403
    assert client.post(apply, headers=headers, data=payload).status_code == 200
    assert client.post(apply, headers=headers, data=payload).status_code == 403
    setup.apply_sensitive_setup.assert_awaited_once()


async def test_rebind_needs_fresh_secret(isolated_env, monkeypatch):
    from modules.management.sensitive_setup import apply_sensitive_setup

    monkeypatch.setattr(isolated_env["settings"], "LARGE_MODEL_API_KEY", "fake-key")
    code, body = await apply_sensitive_setup({"models": {"large": {"api_url": "https://new.invalid"}}})
    assert code == 422 and "large" in body["errors"]


def test_plain_http_cannot_submit_secrets_but_can_clear(isolated_env, monkeypatch):
    import api.main as main
    from infra.local_session import proxy_secret
    from modules.management import sensitive_setup as setup

    monkeypatch.setattr(main, "_SIMPLE_API_KEY", "test-only")
    monkeypatch.setattr(setup, "apply_sensitive_setup", AsyncMock(return_value=(200, {"success": True})))
    client = TestClient(main.app)
    h = {"Origin": "http://127.0.0.1:8765", "X-Cortex-Bridge": proxy_secret(), "X-API-Key": "test-only"}

    def submit(op):
        ticket = client.post("/setup/sensitive/ticket", headers=h).json()["ticket"]
        return client.post("/setup/sensitive/apply", headers={**h, "X-Cortex-Ticket": ticket},
                           data={"payload": json.dumps({"models": {"vision": {"api_key": op}}})})

    assert submit({"set": "test-placeholder"}).status_code == 403
    assert submit({"clear": True}).status_code == 200
    h["X-Cortex-Native"] = "1"
    assert submit({"set": "test-placeholder"}).status_code == 200


def test_session_expiry_and_capture_interlock(monkeypatch):
    from infra import local_session
    from infra.tool_manager.tools.dev_tools import _read_text_file
    from infra.mcp.tool_service import MCPToolService

    now = local_session.time.monotonic()
    grant = local_session.issue("ui", "test", 900)
    assert local_session.valid(grant, "ui", "test")
    assert not local_session.valid(grant, "ui", "other")
    with monkeypatch.context() as m:
        m.setattr(local_session.time, "monotonic", lambda: now + 901)
        assert not local_session.valid(grant, "ui", "test")
    local_session.proxy_secret()
    link = local_session.ROOT / "alias"
    link.symlink_to(local_session.ROOT / ".ui-bridge")
    assert "error" in _read_text_file(str(link))
    local_session.protect_screen()
    service = MCPToolService.__new__(MCPToolService)
    result = service.execute(MagicMock(tool_name="read", source="test"))
    assert not result.success and "密钥" in result.error


def test_separate_destinations_do_not_inherit_keys(isolated_env, monkeypatch):
    from modules.desktop_pet.pet_engine import PetEngine

    cfg = isolated_env["settings"]
    monkeypatch.setattr(cfg, "LARGE_MODEL_API_URL", "https://original.invalid/v1")
    monkeypatch.setattr(cfg, "LARGE_MODEL_API_KEY", "test-only")
    monkeypatch.setattr(cfg, "VISION_API_URL", "https://other.invalid/v1")
    monkeypatch.setattr(cfg, "VISION_API_KEY", "")
    monkeypatch.setattr(cfg, "OPENAI_API_KEY", "test-only")
    assert cfg.effective_vision_api_key == ""
    with pytest.raises(ValueError, match="单独配置"):
        PetEngine._build_client({"api_url": "https://other.invalid/v1"})


def test_https_proxy_to_backend_roundtrip(isolated_env, monkeypatch, tmp_path):
    """Real loopback TLS/HTTP, no provider traffic or access to the user's vault."""
    import http.client
    import shutil
    import socket
    import ssl
    import subprocess
    import threading
    import time
    from urllib.parse import urlencode

    import uvicorn
    import api.main as main
    from frontend import server, native_credentials
    from utils import port_discovery

    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("需要 openssl 生成临时测试证书")
    key, cert = tmp_path / "test.key", tmp_path / "test.crt"
    conf = tmp_path / "test.cnf"
    conf.write_text("[req]\ndistinguished_name=dn\nx509_extensions=ext\n[dn]\n[ext]\nsubjectAltName=IP:127.0.0.1\n")
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-config", str(conf), "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True)
    monkeypatch.setenv("CORTEX_UI_CERT", str(cert))
    monkeypatch.setenv("CORTEX_UI_KEY", str(key))
    monkeypatch.setattr(main, "_SIMPLE_API_KEY", "local-test-auth")
    cfg = isolated_env["settings"]
    for field in ("PERCEPTION_VOICE_API_KEY", "PERCEPTION_VOICE_API_URL"):
        monkeypatch.setattr(cfg, field, "")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    backend_port = listener.getsockname()[1]
    monkeypatch.setattr(port_discovery, "read_backend_port", lambda: backend_port)
    monkeypatch.setattr(native_credentials, "read_backend_port", lambda: backend_port)
    backend = uvicorn.Server(uvicorn.Config(main.app, lifespan="off", log_config=None, access_log=False, ws="none"))
    thread = threading.Thread(target=backend.run, kwargs={"sockets": [listener]}, daemon=True)
    ui = server.create_server(0)
    ui_thread = threading.Thread(target=ui.serve_forever, daemon=True)
    thread.start()
    ui_thread.start()
    try:
        for _ in range(100):
            if backend.started:
                break
            time.sleep(.03)
        assert backend.started
        port = ui.server_address[1]
        origin = f"https://127.0.0.1:{port}"
        ctx = ssl.create_default_context(cafile=str(cert))
        headers = {"Origin": origin, "Sec-Fetch-Site": "same-origin",
                   "Content-Type": "application/x-www-form-urlencoded"}

        def post(route, body=""):
            conn = http.client.HTTPSConnection("127.0.0.1", port, context=ctx, timeout=5)
            try:
                conn.request("POST", "/api" + route, body, headers)
                response = conn.getresponse()
                data = response.read()
                assert response.status == 200, response.status
                assert b"dummy-credential" not in data and b"local-test-auth" not in data
                return json.loads(data)
            finally:
                conn.close()

        headers["X-API-Key"] = post("/config/client-session")["data"]["session_token"]
        headers["X-Cortex-Ticket"] = post("/setup/sensitive/ticket?entry=1")["ticket"]
        payload = {"models": {"asr": {"api_url": "https://test.invalid/v1", "api_key": {"set": "dummy-credential"}}}}
        assert post("/setup/sensitive/apply", urlencode({"payload": json.dumps(payload)}))["success"]
        assert cfg.PERCEPTION_VOICE_API_KEY == "dummy-credential"
        assert "dummy-credential" not in isolated_env["settings_path"].read_text()

        # Native client talks only to loopback and passes its own proof.
        native_origin = "http://127.0.0.1:8765"
        native = native_credentials._post
        token = native("/config/client-session", native_origin)["data"]["session_token"]
        ticket = native("/setup/sensitive/ticket", native_origin, token)["ticket"]
        payload["models"]["asr"]["api_key"]["set"] = "dummy-credential-2"
        assert native("/setup/sensitive/apply", native_origin, token, ticket, payload)["success"]
        assert cfg.PERCEPTION_VOICE_API_KEY == "dummy-credential-2"
    finally:
        ui.shutdown()
        ui.server_close()
        backend.should_exit = True
        thread.join(timeout=3)
        listener.close()


def test_microphone_and_notification_detection_and_request_endpoint(isolated_env, monkeypatch):
    """验证麦克风与系统通知的真实检测、申请逻辑、向导即时申请接口及 Qt 通知放行。"""
    from types import SimpleNamespace
    import api.main as api_main
    from modules.management import system_permissions as sp

    monkeypatch.setattr(sp.sys, "platform", "darwin")
    monkeypatch.setattr(sp, "_notification_probe_ok", False)

    # 1) 麦克风状态映射 (0=not_determined, 1=restricted, 2=denied, 3=granted) + 引导文案
    mic_code = {"v": 0}

    class _FakeAVDevice:
        @staticmethod
        def authorizationStatusForMediaType_(media_type):
            return mic_code["v"]

        @staticmethod
        def requestAccessForMediaType_completionHandler_(media_type, cb):
            mic_code["v"] = 3
            cb(True)

    monkeypatch.setattr(sp, "_load_avcapture_device", lambda: (_FakeAVDevice, "soun"))
    assert sp.microphone_status()["state"] == "not_determined"
    assert "系统设置" in sp.microphone_status()["guide"]
    assert sp.request_microphone()["state"] == "granted"
    mic_code["v"] = 2
    assert sp.microphone_status()["state"] == "denied"
    mic_code["v"] = 1
    assert sp.microphone_status()["state"] == "restricted"

    # 2) 系统通知：.app Bundle 走 UNUserNotificationCenter；CLI 非打包进程走 osascript 实测
    un_status = {"v": 0}

    class _FakeUNCenter:
        def getNotificationSettingsWithCompletionHandler_(self, cb):
            cb(SimpleNamespace(authorizationStatus=lambda: un_status["v"]))

        def requestAuthorizationWithOptions_completionHandler_(self, opts, cb):
            un_status["v"] = 2
            cb(True, None)

    monkeypatch.setattr(sp, "_get_main_bundle_id", lambda: "com.cortex.desktop")
    monkeypatch.setattr(sp, "_load_un_center", lambda: _FakeUNCenter())
    assert sp.notification_status()["state"] == "not_determined"
    assert sp.request_notification()["state"] == "granted"
    un_status["v"] = 1
    assert sp.notification_status()["state"] == "denied"

    # 非 .app 进程回退 osascript 检测与测试横幅
    monkeypatch.setattr(sp, "_get_main_bundle_id", lambda: None)
    monkeypatch.setattr(sp.shutil, "which", lambda cmd: "/usr/bin/osascript" if cmd == "osascript" else None)
    assert sp.notification_status()["state"] == "not_determined"
    monkeypatch.setattr(sp.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stderr=""))
    assert sp.request_notification()["state"] == "granted"
    assert sp.notification_status()["state"] == "granted"

    # 3) POST /setup/sensitive/request-permission 鉴权、校验与即时申请
    monkeypatch.setattr(api_main, "_SIMPLE_API_KEY", "perm-secret")
    client = TestClient(api_main.app)
    assert client.post("/setup/sensitive/request-permission", json={"permissions": ["notifications"]}).status_code == 401
    r_bad = client.post(
        "/setup/sensitive/request-permission",
        json={"permissions": ["nonexistent"]},
        headers={"X-API-Key": "perm-secret"},
    )
    assert r_bad.status_code == 422

    mic_code["v"] = 0
    r_ok = client.post(
        "/setup/sensitive/request-permission",
        json={"permissions": ["microphone", "notifications"]},
        headers={"X-API-Key": "perm-secret"},
    )
    assert r_ok.status_code == 200
    body = r_ok.json()["data"]
    assert body["results"]["microphone"]["state"] == "granted"
    assert body["results"]["notifications"]["state"] == "granted"
    assert set(body["permissions"].keys()) == {"microphone", "screen_recording", "accessibility", "notifications"}

    # 4) Qt 桌面壳本机回环页同时放行麦克风与系统通知
    from pathlib import Path

    main_py = Path("frontend/main.py").read_text(encoding="utf-8")
    assert '"Notifications"' in main_py


def test_accessibility_request_and_guide_open_settings_with_throttle(monkeypatch):
    """未授予辅助功能权限时，request_accessibility 与 guide_accessibility_permission 自动引导打开系统设置且带节流保护。"""
    import modules.management.system_permissions as sp

    opened = []
    prompts = []
    trusted = {"ok": False}

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sp, "_check_ax_trusted", lambda prompt=False: (prompts.append(prompt) or trusted["ok"]))
    monkeypatch.setattr(sp, "open_system_settings", lambda perm: (opened.append(perm) or True))
    monkeypatch.setattr(sp, "_last_ax_guide_ts", 0.0)

    # 1) request_accessibility 未授权时触发系统提示并直达系统设置「辅助功能」
    r1 = sp.request_accessibility()
    assert r1["state"] == "denied"
    assert r1["settings_opened"] is True
    assert "辅助功能" in r1["message"]
    assert prompts == [False, True]
    assert opened == ["accessibility"]

    # 2) guide_accessibility_permission 首次引导打开，节流窗内不重复弹窗
    g1 = sp.guide_accessibility_permission(open_settings=True, prompt_system=True, cooldown_s=60.0)
    assert g1["granted"] is False and g1["settings_opened"] is True and g1["throttled"] is False
    assert len(opened) == 2

    g2 = sp.guide_accessibility_permission(open_settings=True, prompt_system=True, cooldown_s=60.0)
    assert g2["granted"] is False and g2["settings_opened"] is False and g2["throttled"] is True
    assert len(opened) == 2

    # 3) 已授权时绝不再打开系统设置
    trusted["ok"] = True
    monkeypatch.setattr(sp, "_last_ax_guide_ts", 0.0)
    g3 = sp.guide_accessibility_permission(open_settings=True, prompt_system=True, cooldown_s=60.0)
    assert g3["granted"] is True and g3["settings_opened"] is False
    assert len(opened) == 2


