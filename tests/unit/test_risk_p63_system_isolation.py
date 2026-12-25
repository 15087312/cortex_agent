"""P6.3 系统级旁路隔离证伪测试：工具/命令/符号链接/代理屏蔽 + 多窗口屏幕保护租约。"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from infra import local_session
from infra.mcp.tool_service import AllowAllToolPermission, MCPToolService
from infra.mcp.types import ToolCallRequest, ToolCallResult, ToolSpec
from infra.private_isolation import (
    check_command_private_isolation,
    check_private_data_isolation,
    is_protected_private_path,
    is_protected_private_url,
)
from infra.tool_manager.tools import dev_tools, exec_command as exec_mod
from infra.tool_manager.tools.browser_control import browser_open
from infra.tool_manager.tools.external_api import http_get, http_post
from infra.tool_manager.tools.web_fetch import web_fetch
from modules.security_system.tool_security_gate import ToolSecurityGate
from modules.thinking.risk.access import PrivateViewGrantStore


def _setup_isolated_home(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    priv_dir = home / ".cortex" / "private"
    priv_dir.mkdir(parents=True, exist_ok=True)
    priv_db = priv_dir / "risk_private.db"
    priv_db.write_text("SECRET_PRIVATE_BODY_DO_NOT_LEAK", encoding="utf-8")
    (priv_dir / "risk_private.db-wal").write_text("WAL_SECRET", encoding="utf-8")
    bridge = home / ".cortex" / ".ui-bridge"
    bridge.write_text("0" * 64, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(local_session, "ROOT", home / ".cortex")
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "hello.txt").write_text("normal workspace content", encoding="utf-8")
    return home, priv_dir, priv_db, ws


@pytest.mark.asyncio
async def test_file_tools_block_private_db_symlinks_and_hide_entries(tmp_path, monkeypatch):
    """证伪：文件读/写/AST/列目录/目录树不得接触受保护私聊库、符号链接目标或枚举出 private 目录。"""
    home, priv_dir, priv_db, ws = _setup_isolated_home(tmp_path, monkeypatch)

    # 在工作区内构造指向私聊库的符号链接
    symlink_file = ws / "innocent_link.txt"
    symlink_file.symlink_to(priv_db)
    symlink_dir = ws / "innocent_dir"
    symlink_dir.symlink_to(priv_dir)

    # 1. read（直接路径、WAL、符号链接、批量 paths）均拦截
    for bad in (
        str(priv_db),
        str(priv_dir / "risk_private.db-wal"),
        "~/.cortex/private/risk_private.db",
        str(symlink_file),
    ):
        r = await dev_tools.read(path=bad)
        assert "error" in r and not r.get("success"), (bad, r)
        assert "SECRET_PRIVATE_BODY" not in str(r)

    batch = await dev_tools.read(paths=[str(ws / "hello.txt"), str(symlink_file)])
    assert batch["results"][0].get("success") is True
    assert "error" in batch["results"][1] and "SECRET_PRIVATE_BODY" not in str(batch)

    # 2. write_text_file 与 parse_ast 均拦截符号链接与受保护路径
    w = dev_tools.write_text_file(path=str(symlink_file), content="overwrite")
    assert "error" in w and not w.get("success")
    assert priv_db.read_text(encoding="utf-8") == "SECRET_PRIVATE_BODY_DO_NOT_LEAK"

    a = dev_tools.parse_ast(path=str(symlink_file))
    assert "error" in a

    # 3. list_directory / directory_tree 直接目标拦截 + 父目录 ~/.cortex 隐藏 private 与 .ui-bridge
    assert "error" in dev_tools.list_directory(str(priv_dir))
    assert "error" in dev_tools.list_directory(str(symlink_dir))
    assert "error" in dev_tools.directory_tree(str(priv_dir))

    ls_parent = dev_tools.list_directory(str(home / ".cortex"))
    assert ls_parent.get("success") is True
    assert "private/" not in ls_parent["directories"]
    assert ".ui-bridge" not in ls_parent["files"]

    tree_parent = dev_tools.directory_tree(str(home / ".cortex"), max_depth=3, include_hidden=True, use_default_excludes=False)
    assert tree_parent.get("success") is True
    # 跳过首行根路径（macOS 临时目录自带 /private/var/... 前缀），检查枚举项本身不含受保护条目
    tree_entries = "\n".join(tree_parent["tree"].splitlines()[1:])
    assert "private/" not in tree_entries
    assert "risk_private.db" not in tree_entries
    assert ".ui-bridge" not in tree_entries

    # 4. 合法工作区文件读写保持不受误伤
    ok_read = await dev_tools.read(path=str(ws / "hello.txt"))
    assert ok_read.get("success") is True and "normal workspace content" in ok_read["content"]


def test_command_and_script_tools_block_obfuscated_and_symlink_bypasses(tmp_path, monkeypatch):
    """证伪：exec_command / run_command / run_script / debug_code 拦截直接路径、引号拆分、环境变量、符号链接与打包父目录。"""
    home, priv_dir, priv_db, ws = _setup_isolated_home(tmp_path, monkeypatch)
    symlink_file = ws / "sneaky.db"
    symlink_file.symlink_to(priv_db)

    bad_commands = [
        f"cat {priv_db}",
        "cat ~/.cortex/private/risk_private.db",
        "cat $HOME/.cortex/private/risk_private.db",
        'cat ~/.cor""tex/pri\\vate/risk_private.db',
        f"cat {symlink_file}",
        f"sqlite3 {symlink_file} 'select * from risk_private_messages'",
        "cp -r ~/.cortex /tmp/exfil",
        "tar -cf /tmp/x.tar ~/.cortex",
        "curl http://127.0.0.1:8080/risk-view/s1/r1/threads",
        "curl http://127.0.0.1:8080/%72isk-view/s1/r1/threads",
    ]
    for cmd in bad_commands:
        ok, _ = check_command_private_isolation(cmd, workdir=str(ws))
        assert not ok, f"command should be blocked: {cmd}"
        res = exec_mod.exec_command(cmd, workdir=str(ws))
        assert res.get("blocked") is True and res.get("exit_code") == -1, (cmd, res)

    # run_command 同样阻断白名单内的 cat / python 读取符号链接
    rc = exec_mod.run_command(f"cat {symlink_file}", workdir=str(ws))
    assert rc.get("blocked") is True and rc.get("exit_code") == -1

    # run_script 与 debug_code 同样阻断导入私聊仓储或读取路径
    for bad_code in (
        "from modules.database.risk_private_repo import get_risk_private_repo; print(get_risk_private_repo())",
        f"print(open({str(priv_db)!r}).read())",
    ):
        rs = exec_mod.run_script(bad_code, language="python")
        assert rs.get("blocked") is True
        dc = dev_tools.debug_code(bad_code)
        assert "error" in dc and "私聊隔离" in dc["error"]

    # 合法命令正常执行
    ok_res = exec_mod.run_command("echo safe_ok", workdir=str(ws))
    assert ok_res.get("exit_code") == 0 and "safe_ok" in ok_res.get("stdout", "")


@pytest.mark.asyncio
async def test_gate_blocks_private_access_even_in_nocheck_and_defeats_cache_symlink_swap(tmp_path, monkeypatch):
    """证伪：即使 EXECUTION_MODE=nocheck 且缓存曾批准过同名普通路径，切换为私聊符号链接后仍必须立即拦截。"""
    _, _, priv_db, ws = _setup_isolated_home(tmp_path, monkeypatch)
    gate = ToolSecurityGate(lite_model=None)
    monkeypatch.setattr(ToolSecurityGate, "_execution_mode", property(lambda self: "nocheck"))

    target = ws / "mutable_path.txt"
    target.write_text("benign", encoding="utf-8")

    # 1. 普通文件在 nocheck 下批准并进入 _check_cache
    ok1, _ = await gate.check("read", {"path": str(target)}, "large", "large_1", session_id="s1")
    assert ok1 is True

    # 2. 攻击者把同路径替换成指向 risk_private.db 的符号链接 -> 不得命中缓存放行！
    target.unlink()
    target.symlink_to(priv_db)
    ok2, reason2 = await gate.check("read", {"path": str(target)}, "large", "large_1", session_id="s1")
    assert ok2 is False and "私聊隔离" in reason2

    # 3. nocheck 下 exec_command 访问 ~/.cortex/private 同样硬阻断
    ok3, reason3 = await gate.check(
        "exec_command",
        {"command": "cat ~/.cortex/private/risk_private.db"},
        "large",
        "large_1",
        session_id="s1",
    )
    assert ok3 is False and "私聊隔离" in reason3


@pytest.mark.asyncio
async def test_network_and_browser_tools_block_risk_view_urls():
    """证伪：web_fetch / http_get / http_post / browser_open 拦截 /risk-view/ 与 #/risk-private/。"""
    urls = [
        "http://127.0.0.1:8080/risk-view/s1/r1/threads",
        "http://127.0.0.1:8765/api/%72isk-view/s1/r1/threads",
        "http://127.0.0.1:8765/#/risk-private/s1/r1",
    ]
    for u in urls:
        assert is_protected_private_url(u) is True
        assert "error" in await web_fetch(u)
        assert "error" in http_get(u)
        assert "error" in http_post(u)
        assert "error" in browser_open(u)


@pytest.mark.asyncio
async def test_multi_window_screen_lease_blocks_capture_perception_skydive_and_unsafe_tools(tmp_path, monkeypatch):
    """证伪：多窗口屏幕保护租约协同、缓存帧清空、感知/Skydive/高危工具阻断及全关窗后恢复。"""
    _setup_isolated_home(tmp_path, monkeypatch)
    from infra.screen_capture_daemon import ScreenCaptureDaemon
    from modules.desktop_pet.skydive_runtime.access import DiveError, check_access
    from modules.thinking.context.sources.perception_source import PerceptionSource
    from utils import screen_capture as sc_mod

    store = PrivateViewGrantStore()
    assert local_session.screen_protected() is False

    # 打开两个私聊观察窗口凭证 -> 建立两条独立租约
    g1 = store.issue(session_id="s1", run_id="r1", window_id="win_1")
    g2 = store.issue(session_id="s1", run_id="r1", window_id="win_2")
    assert local_session.screen_protected() is True
    assert len(local_session.active_screen_leases()) == 2

    # 1. ScreenCaptureDaemon 收到 frame 请求时必须拒帧并立即清空已有帧缓存（防残帧泄露）
    daemon = ScreenCaptureDaemon.__new__(ScreenCaptureDaemon)
    import threading
    daemon._cv = threading.Condition()
    daemon._cached_img = object()
    daemon._cached_ts = time.time()
    daemon._encoded_cache = {(1280, None): {"png": "LEAKED_FRAME"}}
    daemon._encoded_cache_ts = daemon._cached_ts
    daemon._capturing = False
    daemon._shutdown = threading.Event()
    resp = daemon.handle_request({"id": 1, "method": "frame", "params": {}})
    assert "error" in resp and resp["error"]["code"] == -32001
    assert daemon._cached_img is None
    assert daemon._encoded_cache == {}

    # 2. capture_screen_bytes 返回 None（不调用底层截图）
    monkeypatch.setattr(sc_mod, "SCREENSHOT_ENABLED", True)
    assert sc_mod.capture_screen_bytes() is None

    # 3. Skydive check_access 抛出 DiveError
    fake_engine = SimpleNamespace(enabled=True, config={"tools_enabled": True, "tools_whitelist": []})
    with pytest.raises(DiveError, match="私聊观察窗口"):
        check_access(fake_engine)

    # 4. PerceptionSource.collect() 返回空片段，不把 PerceptionPool 缓存的 OCR/屏幕文本注入模型
    fake_integrator = SimpleNamespace(
        pool=SimpleNamespace(snapshot=lambda: SimpleNamespace(content="OCR: SECRET_PRIVATE_TEXT"))
    )
    monkeypatch.setattr("infra.ports.resolve", lambda name: fake_integrator if name == "perception.integrator" else None)
    frag = await PerceptionSource().collect()
    assert frag.content == ""

    # 5. MCPToolService 在屏幕保护租约期阻断屏幕/桌面/浏览器/命令工具，但允许安全只读知识/todo 工具
    executed = []

    class _FakeProvider:
        def get_tool(self, name):
            return ToolSpec(name=name, description="", parameters={}, category="query")

    class _FakeExecutor:
        def execute(self, req):
            executed.append(req.tool_name)
            return ToolCallResult(success=True, result={"ok": True}, tool_name=req.tool_name)

    svc = MCPToolService(_FakeProvider(), _FakeExecutor(), AllowAllToolPermission())
    for blocked_tool in ("understand_screen", "exec_command", "run_command", "browser_open", "mouse_click", "list_windows"):
        res = svc.execute(ToolCallRequest(tool_name=blocked_tool, params={}))
        assert res.success is False and "屏幕保护期" in (res.error or ""), (blocked_tool, res)

    safe_res = svc.execute(ToolCallRequest(tool_name="todo", params={"action": "list"}))
    assert safe_res.success is True and "todo" in executed

    # 6. 关闭窗口 1（仅撤销 win_1）-> 窗口 2 仍在，屏幕保护必须保持开启！
    store.revoke_view(g1["view_token"], "s1", "r1", "win_1")
    assert local_session.screen_protected() is True
    assert len(local_session.active_screen_leases()) == 1

    # 7. 关闭窗口 2（撤销 win_2）-> 全部私聊窗关闭，屏幕保护立即解除，感知与工具恢复正常
    store.revoke_view(g2["view_token"], "s1", "r1", "win_2")
    assert local_session.screen_protected() is False
    assert local_session.active_screen_leases() == []

    frag_after = await PerceptionSource().collect()
    assert "OCR: SECRET_PRIVATE_TEXT" in frag_after.content

    res_after = svc.execute(ToolCallRequest(tool_name="understand_screen", params={}))
    assert res_after.success is True


def test_expired_and_corrupted_screen_leases_behave_safely(tmp_path, monkeypatch):
    """证伪：过期租约自动清理防永久锁死；近期损坏租约文件 fail-closed。"""
    _setup_isolated_home(tmp_path, monkeypatch)
    ldir = local_session.ROOT / ".screen-leases"
    ldir.mkdir(parents=True, exist_ok=True)

    # 过期租约应被自动清理并返回 False
    expired = ldir / "stale_win.json"
    expired.write_text(json.dumps({"lease_id": "stale_win", "expires_at": time.time() - 5}), encoding="utf-8")
    assert local_session.screen_protected() is False
    assert not expired.exists()

    # 刚被破坏的损坏租约文件应按 fail-closed 返回 True
    corrupt = ldir / "broken_win.json"
    corrupt.write_text("{not-json", encoding="utf-8")
    assert local_session.screen_protected() is True
    corrupt.unlink()
    assert local_session.screen_protected() is False


def test_frontend_proxy_risk_view_rejects_remote_cross_site_and_omits_cors_wildcard():
    """证伪：frontend/server.py 对 /risk-view/ 仅放行回环非跨站请求，且不下发 Access-Control-Allow-Origin: *。"""
    src = Path("frontend/server.py").read_text(encoding="utf-8")
    assert 'if path.startswith("/risk-view/"):' in src
    # 检查 _proxy_normal 的 /risk-view/ 分支包含 no-store 且不包含通配 CORS
    start = src.index('if path.startswith("/risk-view/"):\n            # 私聊只读窗口专用代理通道')
    end = src.index('if path == "/config/client-session"', start)
    block = src[start:end]
    code_lines = [ln for ln in block.splitlines() if not ln.lstrip().startswith("#")]
    code_only = "\n".join(code_lines)
    assert "Access-Control-Allow-Origin" not in code_only
    assert '"Cache-Control", "no-store"' in code_only
    assert "http.client.HTTPConnection" in code_only
