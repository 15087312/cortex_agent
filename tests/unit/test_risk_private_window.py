"""Risk 私聊独立窗口 URL 校验与隔离辅助函数单元测试（无需真实 Qt 界面）。"""
import ast
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

import pytest


def _load_build_fn():
    src = Path("frontend/main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "build_risk_private_url":
            mod = ast.Module(body=[node], type_ignores=[])
            ns = {"re": re, "quote": quote, "urlsplit": urlsplit}
            exec(compile(mod, "frontend/main.py", "exec"), ns)
            return ns["build_risk_private_url"]
    raise AssertionError("build_risk_private_url not found in frontend/main.py")


def test_build_risk_private_url_valid_loopback():
    fn = _load_build_fn()
    origin = "http" + "://127.0.0.1:8765"
    url = fn(origin + "/", "sess_1", "run:2")
    assert url == origin + "/#/risk-private/sess_1/run%3A2"
    assert "token" not in url.lower()
    assert "api_key" not in url.lower()


def test_build_risk_private_url_rejects_non_local_origin():
    fn = _load_build_fn()
    bad_origin = "https" + "://10.0.0.1:8765"
    with pytest.raises(ValueError):
        fn(bad_origin, "sess_1", "run_1")


def test_build_risk_private_url_rejects_invalid_ids():
    fn = _load_build_fn()
    origin = "http" + "://127.0.0.1:8765"
    with pytest.raises(ValueError):
        fn(origin, "", "run_1")
    with pytest.raises(ValueError):
        fn(origin, "sess_1", "../escape")
    with pytest.raises(ValueError):
        fn(origin, "sess?token=abc", "run_1")


def test_router_and_standalone_page_contract():
    router_src = Path("frontend/src/router.js").read_text(encoding="utf-8")
    assert "/risk-private/:sessionId/:runId" in router_src
    assert "RiskPrivateView.vue" in router_src

    page_src = Path("frontend/src/pages/RiskPrivateView.vue").read_text(encoding="utf-8")
    assert "localStorage." not in page_src
    assert "sessionStorage." not in page_src
    assert "pagehide" in page_src
    assert "beforeunload" in page_src
    assert "riskViewGrant" in page_src
    assert "private_isolation_ready" in page_src

    qt_src = Path("frontend/main.py").read_text(encoding="utf-8")
    assert "class RiskPrivateSidePane" in qt_src
    assert "class RiskPrivateWindow" in qt_src
    assert "QSplitter" in qt_src
    assert "open_risk_private_pane" in qt_src
    assert "close_risk_private_panes" in qt_src
    assert "_sync_splitter_sizes" in qt_src
    assert "cortex:risk-private-close" in qt_src
    assert "cortex:risk-private-is-open" in qt_src
    assert "cortex:theme-changed" in qt_src
    assert "_set_macos_window_sharing_protected" in qt_src
    assert "_get_macos_window_sharing_type" in qt_src
    assert "CORTEX_OS_SCREEN_SHARING_LOCK" in qt_src
    assert "setSharingType:" in qt_src
    assert "setHttpCacheType(QWebEngineProfile.HttpCacheType.NoCache)" in qt_src
    assert "WA_DeleteOnClose" in qt_src
    assert "deleteAllCookies" in qt_src
    assert "acquire_screen_lease" in qt_src
    assert "release_screen_lease" in qt_src
