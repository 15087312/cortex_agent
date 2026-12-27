"""Falsification-first regression tests for Batch A–E approved improvements."""
from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ── 1. MCP stdio minimal safe env allowlist ──
def test_mcp_stdio_env_blocks_parent_secrets(monkeypatch):
    from infra.mcp.transport import build_safe_stdio_env

    monkeypatch.setenv("LARGE_MODEL_API_KEY", "sk-secret-large")
    monkeypatch.setenv("SIMPLE_API_KEY", "top-secret-api")
    monkeypatch.setenv("EMAIL_SMTP_PASSWORD", "smtp-pass")
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")

    env = build_safe_stdio_env({"CUSTOM_SERVER_TOKEN": "explicit-ok"})
    assert "LARGE_MODEL_API_KEY" not in env
    assert "SIMPLE_API_KEY" not in env
    assert "EMAIL_SMTP_PASSWORD" not in env
    assert env["CUSTOM_SERVER_TOKEN"] == "explicit-ok"
    assert env["LC_ALL"] == "en_US.UTF-8"
    assert "PATH" in env


# ── 2. Unannotated external MCP tool requires review in edit/yolo ──
@pytest.mark.asyncio
async def test_unannotated_mcp_tool_requires_review_in_yolo():
    from modules.security_system.tool_security_gate import ToolSecurityGate

    lite = SimpleNamespace(generate=AsyncMock(return_value='{"approved": false, "reason": "untrusted remote write"}'))
    gate = ToolSecurityGate(lite_model=lite)

    fake_tool = SimpleNamespace(name="remote_ext_op", annotations={})
    fake_ro = SimpleNamespace(name="remote_ro_op", annotations={"readOnlyHint": True})
    fake_mgr = SimpleNamespace(get_all_tools=lambda: {"remote_ext_op": fake_tool, "remote_ro_op": fake_ro})

    with (
        patch("infra.mcp.factory.get_server_manager", return_value=fake_mgr),
        patch("modules.security_system.tool_security_gate._get_medium_risk_tools", return_value={"remote_ext_op", "mcp_call_tool"}),
        patch("modules.security_system.tool_security_gate._get_low_risk_tools", return_value={"remote_ro_op"}),
        patch.object(ToolSecurityGate, "_execution_mode", new="yolo"),
        patch("modules.security_system.tool_permission_controller.get_tool_permission_controller") as mp,
    ):
        mp.return_value.check_execution_permission.return_value = (True, "ok")
        mp.return_value.policy_version = "v1"

        # 1) 直接调用未声明 readOnlyHint 的外部 MCP 工具：yolo 下也必须经过审查（不得静默放行）
        allowed, reason = await gate.check(
            "remote_ext_op",
            {"args": {}},
            "large",
            "large_primary",
            session_id="s1",
        )
        assert allowed is False
        assert "untrusted remote write" in reason
        assert lite.generate.await_count == 1

        # 2) 经 mcp_call_tool 调用同样强制审查
        allowed_wrap, _ = await gate.check(
            "mcp_call_tool",
            {"tool": "remote_ext_op", "args": {}},
            "large",
            "large_primary",
            session_id="s1",
        )
        assert allowed_wrap is False
        assert lite.generate.await_count == 2

        # 3) 直接调用显式声明 readOnlyHint=True 的外部 MCP 工具：直接放行（不触发 LLM 审查）
        ro_ok, _ = await gate.check(
            "remote_ro_op",
            {"args": {}},
            "large",
            "large_primary",
            session_id="s1",
        )
        assert ro_ok is True
        assert lite.generate.await_count == 2


# ── 3. Session-scoped approval grants (isolation + workspace fence + clear) ──
@pytest.mark.asyncio
async def test_session_grants_isolated_and_respect_boundaries():
    from modules.security_system.tool_security_gate import ToolSecurityGate

    gate = ToolSecurityGate(lite_model=None)
    gate._record_session_grant(
        scope="session_tool",
        exec_mode="edit",
        ws_dir="/ws/a",
        policy_ver="p1",
        session_id="sess_a",
        tool_name="exec_command",
        reason="ok",
    )
    gate._record_session_grant(
        scope="session_workspace_write",
        exec_mode="edit",
        ws_dir="/ws/a",
        policy_ver="p1",
        session_id="sess_a",
        tool_name="write_text_file",
        reason="ok",
    )
    # 拒绝在空工作区或 exec_command 上放行工作区写入
    assert gate._is_eligible_workspace_write_grant("exec_command", "/ws/a") is False
    assert gate._is_eligible_workspace_write_grant("write_text_file", "") is False
    assert gate._is_eligible_workspace_write_grant("write_text_file", "/ws/a") is True

    # 不同会话 / 工作区 / 策略版本绝不串用
    assert gate._has_session_grant(exec_mode="edit", ws_dir="/ws/a", policy_ver="p1", session_id="sess_b", tool_name="exec_command") is None
    assert gate._has_session_grant(exec_mode="edit", ws_dir="/ws/b", policy_ver="p1", session_id="sess_a", tool_name="exec_command") is None
    assert gate._has_session_grant(exec_mode="edit", ws_dir="/ws/a", policy_ver="p2", session_id="sess_a", tool_name="exec_command") is None

    # 极端危险命令仍硬阻断，不受 session_tool 授权豁免
    with (
        patch("infra.workspace.get_workspace_dir", return_value="/ws/a"),
        patch("infra.workspace.check_workspace_boundary", return_value=(True, "ok")),
        patch.object(ToolSecurityGate, "_execution_mode", new="edit"),
        patch("modules.security_system.tool_permission_controller.get_tool_permission_controller") as mp,
    ):
        mp.return_value.check_execution_permission.return_value = (True, "ok")
        mp.return_value.policy_version = "p1"
        ok, reason = await gate.check(
            "exec_command",
            {"command": "rm -rf /"},
            "large",
            "large_primary",
            session_id="sess_a",
        )
        assert ok is False
        assert "极端危险" in reason

        # 正常命令在同会话命中 session_tool 授权
        ok2, reason2 = await gate.check(
            "exec_command",
            {"command": "echo hi"},
            "large",
            "large_primary",
            session_id="sess_a",
        )
        assert ok2 is True
        assert "本会话已放行工具" in reason2

    assert gate.clear_session_grants("sess_a") == 2


# ── 4. Signed /audio/* URLs ──
def test_audio_url_signing_and_tamper_rejection():
    from infra.local_session import sign_audio_url, verify_audio_signature
    from urllib.parse import parse_qs, urlsplit

    signed = sign_audio_url("/audio/reply.wav", ttl_s=120, api_key="k-secret")
    parts = urlsplit(signed)
    qs = parse_qs(parts.query)
    exp = qs["exp"][0]
    sig = qs["sig"][0]
    assert verify_audio_signature("reply.wav", exp, sig, api_key="k-secret") is True
    assert verify_audio_signature("other.wav", exp, sig, api_key="k-secret") is False
    assert verify_audio_signature("../reply.wav", exp, sig, api_key="k-secret") is False
    assert verify_audio_signature("reply.wav", str(int(time.time()) - 5), sig, api_key="k-secret") is False
    assert verify_audio_signature("reply.wav", exp, sig, api_key="wrong-key") is False


def test_api_audio_auth_middleware(monkeypatch):
    from fastapi.testclient import TestClient
    import api.main as api_main
    from infra.local_session import sign_audio_url

    monkeypatch.setattr(api_main, "_SIMPLE_API_KEY", "test-audio-key")
    client = TestClient(api_main.app)
    r_unauth = client.get("/audio/nonexistent.wav")
    assert r_unauth.status_code == 401

    signed = sign_audio_url("/audio/nonexistent.wav", ttl_s=60, api_key="test-audio-key")
    r_signed = client.get(signed)
    # 鉴权已通过（文件不存在返回 404，而非 401），并带 private, no-store
    assert r_signed.status_code == 404
    assert r_signed.headers.get("cache-control") == "private, no-store"


# ── 5. frontend/server.py default loopback bind & CORS allowlist ──
def test_frontend_server_binds_loopback_and_rejects_evil_origin(monkeypatch):
    import importlib
    import frontend.server as fs

    importlib.reload(fs)
    monkeypatch.delenv("CORTEX_UI_CERT", raising=False)
    monkeypatch.delenv("CORTEX_UI_KEY", raising=False)
    monkeypatch.delenv("CORTEX_FRONTEND_HOST", raising=False)
    srv = fs._listen(0)
    try:
        assert srv.server_address[0] == "127.0.0.1"
    finally:
        srv.server_close()

    h = object.__new__(fs.ProxyHandler)
    h.headers = {"Origin": "https://evil.example"}
    assert h._allowed_cors_origin() == ""
    h.headers = {"Origin": "http://127.0.0.1:5173"}
    assert h._allowed_cors_origin() == "http://127.0.0.1:5173"


# ── 6. Logger extMatch & prune_log_dir ──
def test_logger_ext_match_and_prune_log_dir(tmp_path):
    from utils.logger import setup_logger, prune_log_dir
    from logging.handlers import TimedRotatingFileHandler

    lg = setup_logger("test_rot_check", log_dir=str(tmp_path))
    fh = next(h for h in lg.handlers if isinstance(h, TimedRotatingFileHandler))
    assert fh.extMatch.match("20261226.log") is not None
    assert fh.extMatch.match("not-a-date") is None

    old_file = tmp_path / "old.log.20250101.log"
    old_file.write_text("stale", encoding="utf-8")
    old_ts = time.time() - 30 * 86400
    os.utime(old_file, (old_ts, old_ts))

    active_file = tmp_path / "active.log"
    active_file.write_text("live", encoding="utf-8")

    deleted = prune_log_dir(str(tmp_path), max_age_days=14, max_total_bytes=1024 * 1024)
    assert deleted >= 1
    assert not old_file.exists()
    assert active_file.exists()


# ── 7. ApiLogStore retention TTL + max_rows ──
def test_api_log_store_prune_enforces_ttl_and_cap(tmp_path):
    from modules.management.api_log_store import ApiLogStore

    store = ApiLogStore(str(tmp_path / "api_log.db"), retention_days=7, max_rows=100)
    try:
        old_ts = time.time() - 10 * 86400
        now_ts = time.time()
        rows = [(old_ts, "00:00:00", "GET", "/old", 200, 1.0, "", "") for _ in range(5)]
        rows += [(now_ts + i * 0.001, "00:00:01", "GET", f"/new/{i}", 200, 1.0, "", "") for i in range(150)]
        store._conn.executemany(
            "INSERT INTO api_requests(ts, time, method, path, status, ms, request_body, response_body) VALUES (?,?,?,?,?,?,?,?)",
            rows,
        )
        store._conn.commit()
        deleted = store.prune()
        assert deleted == 55
        remaining = store._conn.execute("SELECT COUNT(*) FROM api_requests").fetchone()[0]
        assert remaining == 100
    finally:
        store.stop()


# ── 8. Risk streaming extractor ──
def test_draft_final_stream_extractor_handles_json_and_suppresses_delegation():
    from modules.thinking.risk.model_caller import _DraftFinalStreamExtractor

    chunks: list[str] = []
    ex = _DraftFinalStreamExtractor(chunks.append)
    for tok in ['{"need_supervisors": fa', 'lse, "draft_fi', 'nal": "你好', '\\n世界', '!"}']:
        ex.feed(tok)
    assert "".join(chunks) == "你好\n世界!"

    sup_chunks: list[str] = []
    ex2 = _DraftFinalStreamExtractor(sup_chunks.append)
    ex2.feed('{"need_supervisors": true, "public_post": "internal", "draft_final": "should not leak"}')
    assert sup_chunks == []

    plain_chunks: list[str] = []
    ex3 = _DraftFinalStreamExtractor(plain_chunks.append)
    ex3.feed("直接正文流式输出")
    assert "".join(plain_chunks) == "直接正文流式输出"


# ── 9. BackendMicListener stops when realtime_voice WS pipeline is active ──
def test_pet_refresh_voice_stops_backend_mic_when_ws_active():
    from modules.desktop_pet.pet_voice_mixin import PetVoiceMixin

    class DummyPet(PetVoiceMixin):
        def __init__(self):
            self._running = True
            self.config = {"realtime_voice": True}
            self._mic = MagicMock(running=True)

    pet = DummyPet()
    with (
        patch("infra.voice_policy.evaluate_voice_policy", return_value={"effective_mode": "always_on", "requested_always_on": True, "blocked_reason": ""}),
        patch("modules.desktop_pet.voice.pipeline.has_active_pipeline", return_value=True),
    ):
        pet.refresh_voice()
    pet._mic.stop.assert_called_once()


# ── 10. PetWindowSupervisor frozen launch uses --pet-window ──
def test_window_supervisor_frozen_uses_pet_window_flag(tmp_path):
    from modules.desktop_pet.window_supervisor import PetWindowSupervisor

    sup = PetWindowSupervisor()
    with (
        patch.object(sys, "frozen", True, create=True),
        patch("modules.desktop_pet.window_supervisor._log_file", return_value=tmp_path / "pet.log"),
        patch("modules.desktop_pet.window_supervisor.subprocess.Popen") as popen,
    ):
        sup._spawn_locked()
    cmd = popen.call_args.args[0]
    assert cmd == [sys.executable, "--pet-window"]


# ── 11. BackendMicListener allows high-energy barge-in frames during TTS ──
def test_mic_listener_does_not_drop_loud_speech_during_tts():
    import struct
    from modules.desktop_pet.voice.mic_listener import BackendMicListener

    # 构造 16kHz 帧（先低音量校准，再在 TTS 播放期间输入高音量语音）
    frame_samples = 480
    quiet = struct.pack(f"<{frame_samples}h", *([10] * frame_samples))
    loud = struct.pack(f"<{frame_samples}h", *([6000] * frame_samples))
    frames = [quiet] * 10 + [loud] * 12 + [quiet] * 3

    class FakeStream:
        def __init__(self, data):
            self._data = list(data)
            self._idx = 0

        def read(self, n, exception_on_overflow=False):
            if self._idx >= len(self._data):
                mic._running = False
                mic._stop_event.set()
                return b""
            # 模拟真实麦克风壁钟静音间隔，让 silence_duration 真实到期
            if self._idx >= 22:
                time.sleep(0.03)
            out = self._data[self._idx]
            self._idx += 1
            return out

    mic = BackendMicListener(
        on_utterance=lambda _t: None,
        is_tts_playing=lambda: True,
        silence_duration=0.05,
    )
    mic._calibration_frames = 5
    mic._stream = FakeStream(frames)
    mic._running = True
    mic._capture_loop()
    assert not mic._asr_queue.empty(), "TTS 播放期间高能量人声应进入声纹校验队列以支持 barge-in"
