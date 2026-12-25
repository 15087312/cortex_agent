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


def test_dev_file_history_knowledge_tools_block_private_paths_and_screen_lease(tmp_path, monkeypatch):
    """证伪：dev_tools/file_history/knowledge_tools 直连防护与屏幕保护期拦截（含外部 MCP）。"""
    from infra.private_isolation import is_tool_blocked_under_screen_protection
    from infra.tool_manager.tools import file_history_tools, knowledge_tools

    home, priv_dir, priv_db, ws = _setup_isolated_home(tmp_path, monkeypatch)
    # 在 private 下放一个 .py 文件，确保 find_definition / find_references 遍历 home 时也不会扫出
    (priv_dir / "secret_mod.py").write_text("def super_secret_fn():\n    return 42\n", encoding="utf-8")
    (ws / "normal.py").write_text("def normal_fn():\n    return 1\n", encoding="utf-8")

    # 1. find_definition / find_references 直接传私聊目录被拦截，扫父目录时跳过 private
    assert "error" in dev_tools.find_definition("super_secret_fn", path=str(priv_dir))
    assert "error" in dev_tools.find_references("super_secret_fn", path=str(priv_dir))
    res_def = dev_tools.find_definition("super_secret_fn", path=str(home))
    assert res_def.get("success") is True and res_def["count"] == 0
    res_ref = dev_tools.find_references("super_secret_fn", path=str(home))
    assert res_ref.get("success") is True and res_ref["count"] == 0

    # 2. run_pytest / npm_run / npm_install 拦截受保护路径与命令注入
    assert "error" in dev_tools.run_pytest(path=str(priv_dir))
    assert "error" in dev_tools.run_pytest(args=f"-k foo {priv_db}")
    assert "error" in dev_tools.npm_run("test", cwd=str(priv_dir))
    assert "error" in dev_tools.npm_install("lodash", cwd=str(priv_dir))

    # 3. 屏幕保护期间 run_pytest / npm_run / npm_install / mcp_call_tool 均暂停
    for name in ("run_pytest", "npm_run", "npm_install", "mcp_call_tool"):
        assert is_tool_blocked_under_screen_protection(name) is True
    local_session.acquire_screen_lease("test_lease", ttl_s=30.0)
    try:
        assert "屏幕保护暂停" in (dev_tools.run_pytest(path=str(ws)).get("error") or "")
        assert "屏幕保护暂停" in (dev_tools.npm_run("test", cwd=str(ws)).get("error") or "")
        assert "屏幕保护暂停" in (dev_tools.npm_install("lodash", cwd=str(ws)).get("error") or "")
    finally:
        local_session.release_screen_lease("test_lease")

    # 4. file_history_tools 即使允许工作区包含 home 也拦截 private
    monkeypatch.setattr(file_history_tools, "_allowed_workspace_roots", lambda: [home])
    resolved, err = file_history_tools._validate_workspace_path(str(priv_db))
    assert resolved is None and "私聊隔离拦截" in (err or "")

    # 5. knowledge_tools 拦截受保护私聊路径
    ks = json.loads(knowledge_tools.knowledge_search("secret", path_prefix=str(priv_dir)))
    assert "私聊隔离拦截" in (ks.get("error") or "")
    ki = json.loads(knowledge_tools.knowledge_ingest(path=str(priv_dir)))
    assert "私聊隔离拦截" in (ki.get("error") or "")


@pytest.mark.asyncio
async def test_risk_engine_respects_max_experts_limit(tmp_path, monkeypatch):
    """证伪：RiskSettingsModel.max_experts 在运行时真实截断专家数量（含 0 禁用专家）。"""
    from modules.database.connection import DatabaseManager, config as db_config
    from modules.database.risk_private_repo import RiskPrivateRepository
    from modules.database.risk_repo import RiskRepository
    from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel, RunSpec
    from modules.thinking.risk.engine import ModelTurnResult, run_risk_session

    roster = (
        MemberSpec("cmd", "cmd", "large::cmd", "large", "总指挥", "orchestrator", True),
        MemberSpec("sup1", "sup1", "supervisor::sup1", "supervisor", "主管甲", "sup1", True),
        MemberSpec("exp1", "exp1", "expert::exp1", "expert", "专家一", "exp1", False),
        MemberSpec("exp2", "exp2", "expert::exp2", "expert", "专家二", "exp2", False),
        MemberSpec("exp3", "exp3", "expert::exp3", "expert", "专家三", "exp3", False),
    )

    class _FakeCaller:
        async def call_commander_open(self, **kwargs):
            return ModelTurnResult(public_post="开场", next_question="q", tokens_used=20)

        async def call_supervisor_report(self, **kwargs):
            return ModelTurnResult(public_post="汇报内容", tokens_used=20)

        async def call_commander_review(self, **kwargs):
            return ModelTurnResult(public_post="评审结论", checks={"c": True}, tokens_used=20)

        async def call_commander_finalize(self, **kwargs):
            return ModelTurnResult(draft_final="最终结论", tokens_used=20)

    for limit, expected_ids in ((0, []), (1, ["exp1"])):
        monkeypatch.setattr(db_config, "sqlite_path", str(tmp_path / f"risk_{limit}.db"))
        mgr = DatabaseManager()
        mgr.initialize()
        risk_db = RiskRepository(mgr)
        priv_db = RiskPrivateRepository(db_path=str(tmp_path / f"priv_{limit}.db"))
        cfg = RiskSettingsModel(rounds=1, min_rounds=1, max_experts=limit, private_enabled=False)
        spec = RunSpec(
            session_id="sess_exp",
            run_id=f"run_exp_{limit}",
            user_message_id=f"u_{limit}",
            mode="risk",
            config_version=1,
            settings=cfg,
            roster=roster,
            client_request_id=f"req_exp_{limit}",
            generation=1,
        )
        await run_risk_session(
            spec=spec,
            user_input="测试专家截断",
            caller=_FakeCaller(),
            repo=risk_db,
            private_repo=priv_db,
        )
        experts = [m["member_id"] for m in risk_db.list_members(spec.run_id) if m["tier"] == "expert"]
        assert experts == expected_ids


@pytest.mark.asyncio
async def test_risk_view_threads_includes_member_names_and_run_status(tmp_path, monkeypatch):
    """证伪：/risk-view/{session}/{run}/threads 返回 members 显示名映射与 run_status。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from modules.database.connection import DatabaseManager, config as db_config
    from modules.database.risk_private_repo import RiskPrivateRepository
    from modules.database.risk_repo import RiskRepository
    from modules.thinking.risk import api as risk_api

    _setup_isolated_home(tmp_path, monkeypatch)
    monkeypatch.setattr(db_config, "sqlite_path", str(tmp_path / "risk.db"))
    mgr = DatabaseManager()
    mgr.initialize()
    risk_db = RiskRepository(mgr)
    priv_db = RiskPrivateRepository(db_path=str(tmp_path / "priv.db"))
    store = PrivateViewGrantStore()
    monkeypatch.setattr(risk_api, "get_risk_repo", lambda: risk_db)
    monkeypatch.setattr(risk_api, "get_risk_private_repo", lambda: priv_db)
    monkeypatch.setattr(risk_api, "get_private_view_grant_store", lambda: store)

    risk_db.create_run(
        session_id="s_names",
        run_id="r_names",
        client_request_id="req_names",
        user_message_id="u_names",
        mode="risk",
        config_version=1,
        config_snapshot={},
        memory_lib_id="default",
        target_rounds=2,
        round_policy="fixed",
        generation=1,
    )
    risk_db.update_run_state("r_names", state="discussing", expected_generation=1)
    risk_db.register_member(
        run_id="r_names",
        member_id="sup_alpha",
        instance_id="sup_alpha",
        owner_id="sup_alpha",
        tier="supervisor",
        display_name="架构主管",
        role="architect",
        can_delegate_experts=True,
        joined_seq=0,
    )
    risk_db.register_member(
        run_id="r_names",
        member_id="sup_beta",
        instance_id="sup_beta",
        owner_id="sup_beta",
        tier="supervisor",
        display_name="安全主管",
        role="security",
        can_delegate_experts=True,
        joined_seq=0,
    )
    priv_db.get_or_create_thread(session_id="s_names", run_id="r_names", member_a="sup_alpha", member_b="sup_beta")

    app = FastAPI()
    app.include_router(risk_api.risk_view_router)
    client = TestClient(app)

    g = client.post("/risk-view/s_names/r_names/grant", headers={"X-Risk-Window-Id": "w_names"}).json()["data"]
    resp = client.get(
        "/risk-view/s_names/r_names/threads",
        headers={"X-Risk-View-Token": g["view_token"], "X-Risk-Window-Id": "w_names"},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["members"]["sup_alpha"] == "架构主管"
    assert data["members"]["sup_beta"] == "安全主管"
    assert data["run_status"] == "discussing"


def test_private_view_grant_store_enforces_window_cap_reuse_and_rate_limit(tmp_path, monkeypatch):
    """证伪：单运行窗口并发上限、全局上限、同窗续签不漏槽位，以及 60 秒签发频控返回 429。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from modules.database.connection import DatabaseManager, config as db_config
    from modules.database.risk_repo import RiskRepository
    from modules.thinking.risk import api as risk_api
    from modules.thinking.risk.access import PrivateViewLimitError

    _setup_isolated_home(tmp_path, monkeypatch)
    monkeypatch.setattr(db_config, "sqlite_path", str(tmp_path / "risk_cap.db"))
    mgr = DatabaseManager()
    mgr.initialize()
    risk_db = RiskRepository(mgr)
    for rid in ("r_cap_1", "r_cap_2"):
        risk_db.create_run(
            session_id="s_cap",
            run_id=rid,
            client_request_id=f"req_{rid}",
            user_message_id=f"u_{rid}",
            mode="risk",
            config_version=1,
            config_snapshot={},
            memory_lib_id="default",
            target_rounds=1,
            round_policy="fixed",
            generation=1,
        )

    store = PrivateViewGrantStore(max_active_per_run=2, max_total_grants=3, max_issues_per_minute=4)
    monkeypatch.setattr(risk_api, "get_risk_repo", lambda: risk_db)
    monkeypatch.setattr(risk_api, "get_private_view_grant_store", lambda: store)

    app = FastAPI()
    app.include_router(risk_api.risk_view_router)
    client = TestClient(app)

    # 1. 同一窗口续签替换旧 token，不额外占用并发槽位
    g1_a = client.post("/risk-view/s_cap/r_cap_1/grant", headers={"X-Risk-Window-Id": "w1"})
    assert g1_a.status_code == 200
    tok1_a = g1_a.json()["data"]["view_token"]
    g1_b = client.post("/risk-view/s_cap/r_cap_1/grant", headers={"X-Risk-Window-Id": "w1"})
    assert g1_b.status_code == 200
    tok1_b = g1_b.json()["data"]["view_token"]
    assert store.verify(tok1_a, session_id="s_cap", run_id="r_cap_1", window_id="w1") is False
    assert store.verify(tok1_b, session_id="s_cap", run_id="r_cap_1", window_id="w1") is True

    # 2. 第 2 个窗口放行，第 3 个不同窗口命中单运行并发上限 -> 429 WINDOW_LIMIT_EXCEEDED
    g2 = client.post("/risk-view/s_cap/r_cap_1/grant", headers={"X-Risk-Window-Id": "w2"})
    assert g2.status_code == 200
    g3 = client.post("/risk-view/s_cap/r_cap_1/grant", headers={"X-Risk-Window-Id": "w3"})
    assert g3.status_code == 429
    assert g3.json()["error"]["code"] == "WINDOW_LIMIT_EXCEEDED"
    assert "no-store" in (g3.headers.get("cache-control") or "").lower()
    assert int(g3.headers.get("retry-after") or 0) >= 1

    # 3. 跨运行命中全局上限（已有 w1, w2 共 2 条；r_cap_2 开 w3 占满 3 条，开 w4 被拦）
    assert client.post("/risk-view/s_cap/r_cap_2/grant", headers={"X-Risk-Window-Id": "w3"}).status_code == 200
    g4 = client.post("/risk-view/s_cap/r_cap_2/grant", headers={"X-Risk-Window-Id": "w4"})
    assert g4.status_code == 429
    assert g4.json()["error"]["code"] == "WINDOW_LIMIT_EXCEEDED"

    # 4. 释放全部槽位后，超过 60 秒滑动窗口签发频控 -> 429 RATE_LIMITED
    store.revoke_run("s_cap", "r_cap_1")
    assert client.post("/risk-view/s_cap/r_cap_1/grant", headers={"X-Risk-Window-Id": "w1"}).status_code == 200
    # 此前 r_cap_1 已成功签发 4 次（w1_a, w1_b, w2, 再次 w1），第 5 次触发 RATE_LIMITED
    g_rl = client.post("/risk-view/s_cap/r_cap_1/grant", headers={"X-Risk-Window-Id": "w2"})
    assert g_rl.status_code == 429
    assert g_rl.json()["error"]["code"] == "RATE_LIMITED"
    with pytest.raises(PrivateViewLimitError) as exc_info:
        store.issue(session_id="s_cap", run_id="r_cap_1", window_id="w9")
    assert exc_info.value.code == "RATE_LIMITED"


def test_risk_view_rejects_dns_rebinding_host_headers(tmp_path, monkeypatch):
    """证伪：DNS Rebinding 伪造非本机 Host 头访问 /risk-view/* 必须被后端 403 拒绝。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from modules.database.connection import DatabaseManager, config as db_config
    from modules.database.risk_repo import RiskRepository
    from modules.thinking.risk import api as risk_api

    _setup_isolated_home(tmp_path, monkeypatch)
    monkeypatch.setattr(db_config, "sqlite_path", str(tmp_path / "risk_host.db"))
    mgr = DatabaseManager()
    mgr.initialize()
    risk_db = RiskRepository(mgr)
    risk_db.create_run(
        session_id="s_host",
        run_id="r_host",
        client_request_id="req_host",
        user_message_id="u_host",
        mode="risk",
        config_version=1,
        config_snapshot={},
        memory_lib_id="default",
        target_rounds=1,
        round_policy="fixed",
        generation=1,
    )
    store = PrivateViewGrantStore()
    monkeypatch.setattr(risk_api, "get_risk_repo", lambda: risk_db)
    monkeypatch.setattr(risk_api, "get_private_view_grant_store", lambda: store)

    app = FastAPI()
    app.include_router(risk_api.risk_view_router)
    client = TestClient(app)

    for bad_host in ("evil.example", "127.0.0.1.evil.com", "attacker@127.0.0.1:8080", "192.168.1.5:8080"):
        resp = client.post(
            "/risk-view/s_host/r_host/grant",
            headers={"Host": bad_host, "X-Risk-Window-Id": "w_bad"},
        )
        assert resp.status_code == 403, (bad_host, resp.status_code)
        assert "no-store" in (resp.headers.get("cache-control") or "").lower()

    for good_host in ("127.0.0.1:8080", "localhost:8080", "[::1]:8080"):
        resp = client.post(
            "/risk-view/s_host/r_host/grant",
            headers={"Host": good_host, "X-Risk-Window-Id": f"w_{good_host}"},
        )
        assert resp.status_code == 200, (good_host, resp.status_code)

    # 校验 frontend/server.py 私聊代理也包含 Host 校验与请求体上限（413）
    srv_src = Path("frontend/server.py").read_text(encoding="utf-8")
    idx = srv_src.index('if path.startswith("/risk-view/"):')
    block = srv_src[idx:idx + 2000]
    assert 'self.headers.get("Host")' in block
    assert "send_error(413)" in block

