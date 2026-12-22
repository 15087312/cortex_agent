"""L6 审计修复回归测试"""
import asyncio
import json
from unittest.mock import MagicMock

import pytest



def test_clear_memory_scope_guard(monkeypatch):
    from fastapi import HTTPException
    from modules.management import api as mgmt_api

    called = {"clear_all": 0}

    class FakeStore:
        def clear_all(self):
            called["clear_all"] += 1

    import modules.memory as mem_mod
    monkeypatch.setattr(mem_mod.EventStore, "get_instance", staticmethod(lambda: FakeStore()))

    # 默认 short_term 不应误删全量 EventStore
    res_st = asyncio.run(mgmt_api.clear_memory(scope="short_term"))
    assert res_st["success"] is True
    assert res_st["data"]["cleared"] is False
    assert called["clear_all"] == 0

    # scope=all 才清空
    res_all = asyncio.run(mgmt_api.clear_memory(scope="all"))
    assert res_all["success"] is True
    assert res_all["data"]["cleared"] is True
    assert called["clear_all"] == 1

    # 非法 scope 报 400
    with pytest.raises(HTTPException) as exc:
        asyncio.run(mgmt_api.clear_memory(scope="invalid"))
    assert exc.value.status_code == 400


def test_ui_interactor_hover_element_returns_bool():
    from modules.output_system.ui_interactor import UIElement, UIInteractor

    ctrl = MagicMock()
    ctrl.move_to = MagicMock(return_value=MagicMock(success=True))
    ui = UIInteractor(controller=ctrl, image_analyzer=MagicMock())
    el = UIElement(element_type="button", text="OK", x=10, y=20, width=40, height=20)
    assert ui.hover_element(el) is True

    ctrl.move_to = MagicMock(return_value=MagicMock(success=False))
    assert ui.hover_element(el) is False


def test_authored_plugin_store_corrupt_json_raises_on_write(tmp_path):
    from modules.shared.plugin_authoring import AuthoredPluginStore

    bad_file = tmp_path / "plugins.json"
    bad_file.write_text("{corrupt", encoding="utf-8")
    store = AuthoredPluginStore(path=bad_file)

    # 只读返回空列表
    assert store.list() == []
    # 写入路径应拒绝覆盖损坏文件
    with pytest.raises(ValueError):
        store.upsert({"id": "p1", "name": "test"}, "print(1)")


