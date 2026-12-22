"""Skydive 桌面操控权限校验、来源隔离、鉴权与日志脱敏测试（skydive_runtime 唯一主干）。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config.settings import settings
from infra.tool_manager.tool_registry import ToolRegistry
from modules.desktop_pet.api import router
from modules.desktop_pet.pet_engine import PetEngine
from modules.desktop_pet.skydive_runtime.access import DiveError, check_access
from modules.desktop_pet.skydive_runtime.session import get_session_manager

BASE = "/stream/pet/skydive/v2/"


@pytest.fixture
def desktop(monkeypatch):
    engine = SimpleNamespace(
        enabled=True, config={"tools_enabled": True, "self_exploration_enabled": False}
    )
    monkeypatch.setattr(PetEngine, "get_instance", lambda: engine)
    monkeypatch.setattr(settings, "VISION_API_KEY", "test-only")
    monkeypatch.setattr(ToolRegistry, "is_tool_enabled", lambda name: True)
    yield engine
    get_session_manager().stop_current("test_cleanup")


@pytest.fixture
def client(desktop):
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        yield client


def test_check_access_guards(desktop, monkeypatch):
    check_access(desktop)

    desktop.enabled = False
    with pytest.raises(DiveError):
        check_access(desktop)
    desktop.enabled = True

    desktop.config["tools_enabled"] = False
    with pytest.raises(DiveError):
        check_access(desktop)
    desktop.config["tools_enabled"] = True

    desktop.config["tools_whitelist"] = ["sleep"]
    with pytest.raises(DiveError):
        check_access(desktop)
    desktop.config.pop("tools_whitelist", None)

    monkeypatch.setattr(ToolRegistry, "is_tool_enabled", lambda name: False)
    with pytest.raises(DiveError):
        check_access(desktop)


def test_v2_origin_and_scope(client, desktop):
    for headers in [
        {"Origin": "https://example.com"},
        {"Sec-Fetch-Site": "cross-site"},
    ]:
        assert (
            client.post(
                BASE + "session/start",
                json={"goal": "test", "auto_run_goal": False},
                headers=headers,
            ).status_code
            == 403
        )
    desktop.config["tools_enabled"] = False
    assert (
        client.post(
            BASE + "session/start", json={"goal": "test", "auto_run_goal": False}
        ).status_code
        == 409
    )


def test_v1_legacy_routes_removed(client):
    assert client.post("/stream/pet/skydive/start", json={"goal": "demo"}).status_code == 404
    assert client.post("/stream/pet/skydive/step", json={"session": "x" * 32}).status_code == 404
    assert client.post("/stream/pet/skydive/stop", json={"session": "x" * 32}).status_code == 404


def test_main_auth_and_request_log_redaction(desktop, monkeypatch):
    from api import main
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
    from modules.management.api_log_store import ApiLogStore

    store = Mock()
    monkeypatch.setattr(ApiLogStore, "get_instance", lambda: store)
    monkeypatch.setattr(main, "_SIMPLE_API_KEY", "test-key")
    monkeypatch.setattr(SkydiveOrchestrator, "start", lambda self, **kw: None)
    monkeypatch.setattr(SkydiveOrchestrator, "stop", lambda self, reason="": self.session.stop(reason))

    client = TestClient(main.app)
    body = {"goal": "demo", "auto_run_goal": False}
    assert client.post(BASE + "session/start", json=body).status_code == 401
    client.headers["X-API-Key"] = "test-key"
    remote = client.post(
        BASE + "session/start", json=body, headers={"X-Forwarded-For": "10.0.0.4"}
    )
    assert remote.status_code == 403

    res = client.post(BASE + "session/start", json=body)
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"
    for call in store.add.call_args_list:
        assert call.kwargs["request_body"] == "[REDACTED_SENSITIVE_BODY]"
        assert call.kwargs["response_body"] == "[REDACTED_SENSITIVE_BODY]"
    assert store.add.called
    assert client.post(BASE + "session/stop", json={"reason": "done"}).status_code == 200
