"""桌宠 + Skydive 悬浮控制框一体自适应窗口测试。

覆盖：
- `POST/GET /stream/pet/window/layout` 三模式（both / pet_only / bar_only）与自适应尺寸广播；
- `api/main.py` 真实鉴权中间件对 `/stream/pet/window/layout` 的本机回环放行与远程拦截；
- `clamp_adaptive_geometry` 底边中点锚定、三模式缩放及多屏负坐标边界钳制；
- `frontend/pet/index.html` 结构完整性检查。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_pet_window_layout_api_and_sse_broadcast():
    from modules.desktop_pet import api as pet_api

    app = FastAPI()
    app.include_router(pet_api.router)
    client = TestClient(app)

    q: asyncio.Queue = asyncio.Queue(maxsize=16)
    pet_api._pet_move_queues.add(q)
    try:
        # 1) 切换为仅悬浮框（bar_only）紧凑尺寸
        r1 = client.post(
            "/stream/pet/window/layout",
            json={"width": 420, "height": 108, "display_mode": "bar_only", "anchor": "bottom_center"},
        )
        assert r1.status_code == 200
        d1 = r1.json()["data"]
        assert d1["display_mode"] == "bar_only" and d1["width"] == 420 and d1["height"] == 108

        ev1 = q.get_nowait()
        assert ev1["type"] == "layout" and ev1["display_mode"] == "bar_only" and ev1["height"] == 108

        # 2) 切换为仅桌宠（pet_only）
        r2 = client.post(
            "/stream/pet/window/layout",
            json={"width": 272, "height": 370, "display_mode": "pet_only"},
        )
        assert r2.status_code == 200
        assert client.get("/stream/pet/window/layout").json()["data"]["display_mode"] == "pet_only"

        # 3) 切换为双开（both）
        r3 = client.post(
            "/stream/pet/window/layout",
            json={"width": 426, "height": 468, "display_mode": "both"},
        )
        assert r3.status_code == 200

        # 4) 非法模式与超界尺寸必须返回 422
        assert client.post("/stream/pet/window/layout", json={"display_mode": "invalid"}).status_code == 422
        assert client.post("/stream/pet/window/layout", json={"width": 50}).status_code == 422
    finally:
        pet_api._pet_move_queues.discard(q)


def test_pet_window_layout_loopback_auth_in_main_app(monkeypatch):
    import api.main as api_main_mod
    from api.main import app as main_app
    from config.settings import settings

    monkeypatch.setattr(settings, "SIMPLE_API_KEY", "dock-secret-key")
    monkeypatch.setattr(api_main_mod, "_SIMPLE_API_KEY", "dock-secret-key")

    client = TestClient(main_app)
    auth = {"X-API-Key": "dock-secret-key"}
    # 统一 fail-closed 策略：已配置 SIMPLE_API_KEY 时，未带凭据的本机回环请求也必须 401
    r_local_noauth = client.post(
        "/stream/pet/window/layout",
        json={"width": 420, "height": 116, "display_mode": "bar_only"},
    )
    assert r_local_noauth.status_code == 401

    r_local = client.post(
        "/stream/pet/window/layout",
        headers=auth,
        json={"width": 420, "height": 116, "display_mode": "bar_only"},
    )
    assert r_local.status_code == 200

    r_remote = client.post(
        "/stream/pet/window/layout",
        headers={"X-Forwarded-For": "8.8.8.8"},
        json={"width": 420, "height": 116, "display_mode": "bar_only"},
    )
    assert r_remote.status_code == 401

    from unittest.mock import MagicMock
    fake_sup = MagicMock()
    fake_sup.start.return_value = {"ok": True, "pid": 4321, "already_running": False}
    monkeypatch.setattr("modules.desktop_pet.window_supervisor.get_pet_window_supervisor", lambda: fake_sup)
    r_win_local = client.post("/stream/pet/window/start", headers=auth, json={})
    assert r_win_local.status_code == 200
    assert r_win_local.json()["data"]["pid"] == 4321
    r_win_remote = client.post("/stream/pet/window/start", headers={"X-Forwarded-For": "8.8.8.8"}, json={})
    assert r_win_remote.status_code == 401


def test_toggle_desktop_pet_enabled_auto_starts_and_stops_window(monkeypatch):
    """PUT /config/DESKTOP_PET_ENABLED 开启/关闭时同步自动拉起与关闭桌宠窗口进程。"""
    from unittest.mock import MagicMock
    import api.main as api_main_mod
    from api.main import app as main_app
    from config.settings import settings

    monkeypatch.setattr(settings, "SIMPLE_API_KEY", "dock-toggle-key")
    monkeypatch.setattr(api_main_mod, "_SIMPLE_API_KEY", "dock-toggle-key")

    fake_sup = MagicMock()
    fake_sup.start.return_value = {"ok": True, "pid": 5555, "already_running": False}
    fake_sup.stop.return_value = {"ok": True, "pid": 5555}
    fake_engine = MagicMock()

    monkeypatch.setattr(api_main_mod, "_should_auto_launch_pet_window", lambda: True)
    monkeypatch.setattr("modules.desktop_pet.window_supervisor.get_pet_window_supervisor", lambda: fake_sup)
    monkeypatch.setattr("modules.desktop_pet.pet_engine.PetEngine.get_instance", lambda bus=None: fake_engine)
    monkeypatch.setattr(type(settings), "save_user_config", lambda self, *a, **kw: None)

    client = TestClient(main_app)
    auth = {"X-API-Key": "dock-toggle-key"}
    r_on = client.put("/config/DESKTOP_PET_ENABLED", headers=auth, json={"value": True})
    assert r_on.status_code == 200
    assert fake_engine.start.called
    assert fake_sup.start.called

    r_off = client.put("/config/DESKTOP_PET_ENABLED", headers=auth, json={"value": False})
    assert r_off.status_code == 200
    assert fake_sup.stop.called
    assert fake_engine.stop.called


def test_clamp_adaptive_geometry_anchors_bottom_center_and_clamps_multiscreen():
    from frontend.pet_widget import clamp_adaptive_geometry

    # 双开 (420x440) -> 仅悬浮框 (420x110)：底边与水平中心保持锚定不跳动
    nx, ny, nw, nh = clamp_adaptive_geometry(
        old_x=750, old_y=560, old_w=420, old_h=440,
        new_w=420, new_h=110,
        avail_x=0, avail_y=25, avail_w=1920, avail_h=1055,
        anchor="bottom_center",
    )
    assert (nw, nh) == (420, 110)
    assert nx == 750
    assert ny + nh == 560 + 440  # 底边严丝合缝保持在 y=1000

    # 仅悬浮框 (420x110) -> 仅桌宠 (270x360)：底边仍保持在 y=1000，向上平滑展开，水平居中
    nx2, ny2, nw2, nh2 = clamp_adaptive_geometry(
        old_x=nx, old_y=ny, old_w=nw, old_h=nh,
        new_w=270, new_h=360,
        avail_x=0, avail_y=25, avail_w=1920, avail_h=1055,
        anchor="bottom_center",
    )
    assert (nw2, nh2) == (270, 360)
    assert ny2 + nh2 == 1000
    assert nx2 + nw2 // 2 == 750 + 420 // 2

    # 左侧负坐标副屏边界钳制
    nx3, ny3, nw3, nh3 = clamp_adaptive_geometry(
        old_x=-1900, old_y=10, old_w=300, old_h=120,
        new_w=440, new_h=500,
        avail_x=-1920, avail_y=0, avail_w=1920, avail_h=1080,
        anchor="bottom_center",
    )
    assert nx3 >= -1920 and ny3 >= 0 and (nw3, nh3) == (440, 500)


def test_pet_html_contains_three_modes_adaptive_observer_and_skydive_controls():
    html = Path("frontend/pet/index.html").read_text(encoding="utf-8")
    for token in (
        'data-mode-btn="pet_only"',
        'data-mode-btn="bar_only"',
        'data-mode-btn="both"',
        "ResizeObserver",
        "/stream/pet/window/layout",
        "window.__setPetDisplayMode",
        'id="skydive-dock"',
        'id="stage-wrap"',
        'id="mic-btn"',
        'id="cmd-input"',
        'id="approval-card"',
        "/stream/pet/skydive/v2/session/start",
        "/stream/pet/skydive/v2/session/mode",
        "/stream/pet/skydive/v2/session/instruction",
        "/stream/pet/skydive/v2/session/approve",
        "/setup/sensitive/status",
        "/setup/sensitive/open-settings",
        'value="drive"',
        'value="guide"',
        'value="chat"',
        'id="auto-exec-btn"',
        'id="perm-banner"',
        "allowed_apps: []",
        "allowed_region: null",
        "allowed_region_ratio: null",
        "'?api_key=' + encodeURIComponent(apiKey)",
        "body: JSON.stringify({ token: pendingApproval.token, continue_loop: skydiveAutoExec })",
        "body: JSON.stringify({ reason: 'floating_dock_stop' })",
    ):
        assert token in html, f"missing expected token: {token}"
    # 已完全移除无障碍操作选项，只保留真实鼠标/引导/对话
    assert 'value="background"' not in html
    # 回归防护：严禁在自适应窗口内部使用 vw 单位导致 ResizeObserver <-> Qt 尺寸振荡抖动
    assert "92vw" not in html

    # 回归防护：PyQt6 中 permissionRequested / featurePermissionRequested 必须作为信号 connect 而非覆写方法
    main_py = Path("frontend/main.py").read_text(encoding="utf-8")
    assert "self.permissionRequested.connect(" in main_py
    assert "self.featurePermissionRequested.connect(" in main_py
    assert "def featurePermissionRequested(" not in main_py
