"""management/core/collector 测试（此前 44% 覆盖）：模块注册表与状态收集"""
import asyncio
from unittest.mock import MagicMock, patch

from modules.management.core.collector import ModuleInfo, ModuleRegistry, StatusCollector


def test_module_info_defaults():
    m = ModuleInfo(name="x", module_path="/tmp/x")
    assert m.has_api is False
    assert m.status == "discovered"
    assert m.capabilities == []


def test_registry_discover():
    r = ModuleRegistry()
    assert "thinking" in r.modules
    assert "database" in r.modules
    assert all(hasattr(m, "name") for m in r.modules.values())


def test_registry_get_and_update():
    r = ModuleRegistry()
    info = r.get_module("thinking")
    assert info is not None
    assert len(r.get_all_modules()) == len(r.modules)


def test_status_collector_collect_all(monkeypatch):
    import modules.thinking.model_factory as mf_mod

    fake_factory = MagicMock()
    fake_factory.get_client.return_value = MagicMock()
    monkeypatch.setattr(mf_mod, "get_model_factory", lambda: fake_factory)

    r = ModuleRegistry()
    sc = StatusCollector(r)
    results = sc.collect_all()
    assert "memory" in results
    assert results["memory"]["status"] == "healthy"
    assert results["thinking"]["status"] == "healthy"
    assert "security_system" in results


def test_status_collector_generic():
    r = ModuleRegistry()
    sc = StatusCollector(r)
    out = sc._collect_generic("thinking")
    assert out["status"] == "available"
    assert "has_api" in out
