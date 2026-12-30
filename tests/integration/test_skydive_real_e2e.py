"""Skydive 方案 B 真实调用集成与 E2E 测试（零 mock）。

验证链路：
1. 真实 bootstrap + ToolManager（150+ 已注册工具）
2. 真实 SkydiveToolBridge 执行 calc / list_directory / read / sleep / memory_manage
3. 真实隐私边界（self_exploration_enabled=False 拦截探索工具，True 放行）
4. 真实 SkydiveOrchestrator._execute_tool_step() 落盘 SkydiveHistoryStore + 更新 SharedKVCacheMemory + 发送会话事件
5. 真实 SkydiveOrchestrator.run_auto_think_loop() 定时退避、去重与取消清理
6. 真实 FastAPI app（api.main:app）HTTP E2E 冒烟
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bootstrap import register_business_capabilities
from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore
from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
from modules.desktop_pet.skydive_runtime.planner import PlanStep
from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
from modules.desktop_pet.skydive_runtime.tool_bridge import SkydiveToolBridge

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module", autouse=True)
def _bootstrap_real_capabilities():
    register_business_capabilities()


@pytest.mark.asyncio
async def test_real_tool_bridge_calc_and_schemas():
    bridge = SkydiveToolBridge()
    cfg_on = {"self_exploration_enabled": True}

    native = bridge.native_tools(cfg_on)
    names = {t["function"]["name"] for t in native}
    assert {"calc", "list_directory", "read", "memory_manage", "sleep", "evolve_self"} <= names

    listing = bridge.tool_listing(cfg_on)
    assert "- calc：" in listing
    assert "- sleep：" in listing

    # 真实调用 ToolManager 中的 calc 工具
    res = await bridge.execute_tool("calc", {"a": 19, "op": "*", "b": 23}, config=cfg_on)
    assert res["ok"] is True, res
    assert "437" in res["result"], res


@pytest.mark.asyncio
async def test_real_tool_bridge_privacy_gate_and_filesystem():
    bridge = SkydiveToolBridge()
    readme_path = str(REPO_ROOT / "README.md")

    # 关闭自主探索：真实拦截探索类工具
    denied_ls = await bridge.execute_tool(
        "list_directory",
        {"path": str(REPO_ROOT)},
        config={"self_exploration_enabled": False},
    )
    assert denied_ls["ok"] is False
    assert "不可用" in denied_ls["result"]

    denied_read = await bridge.execute_tool(
        "read",
        {"path": readme_path, "start_line": 1, "end_line": 5},
        config={"self_exploration_enabled": False},
    )
    assert denied_read["ok"] is False
    assert "不可用" in denied_read["result"]

    # 开启自主探索：真实读取仓库目录和文件
    allowed_ls = await bridge.execute_tool(
        "list_directory",
        {"path": str(REPO_ROOT)},
        config={"self_exploration_enabled": True},
    )
    assert allowed_ls["ok"] is True, allowed_ls
    assert "modules" in allowed_ls["result"]

    allowed_read = await bridge.execute_tool(
        "read",
        {"path": readme_path, "start_line": 1, "end_line": 5},
        config={"self_exploration_enabled": True},
    )
    assert allowed_read["ok"] is True, allowed_read
    assert len(allowed_read["result"].strip()) > 0


@pytest.mark.asyncio
async def test_real_orchestrator_tool_step_persists_history_and_kv(tmp_path: Path):
    session = SkydiveSession(mode=ControlMode.GUIDE, goal="真实工具 E2E")
    event_q = session.subscribe_events()
    hist_store = SkydiveHistoryStore(
        runs_dir=tmp_path / "skydive_runs",
        session_id="real_e2e_session",
        include_legacy_sessions=False,
    )
    orch = SkydiveOrchestrator(
        session,
        history_store=hist_store,
        post_action_wait_s=0.0,
        streaming_dispatch=False,
    )

    step = PlanStep(
        tier="fast_vision",
        action="call_tool",
        params={"tool": "calc", "params": {"a": 12, "op": "+", "b": 30}},
        reason="真实调用 calc",
    )
    res = await orch._execute_tool_step(step, session.generation, config={"self_exploration_enabled": False})
    assert res["status"] == "tool_executed"
    assert res["ok"] is True, res
    assert "42" in res["result"], res

    # 验证真实落盘 events.jsonl
    events_file = tmp_path / "skydive_runs" / "real_e2e_session" / "events.jsonl"
    assert events_file.exists(), f"missing {events_file}"
    lines = [json.loads(ln) for ln in events_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(item.get("action") == "call_tool" and item.get("ok") is True for item in lines), lines

    # 验证真实 KV 记忆与滚动上下文
    kv_msgs = orch.kv_memory.to_openai_messages()
    assert any("TOOL_OBSERVATION" in str(m.get("content", "")) and "42" in str(m.get("content", "")) for m in kv_msgs)

    # 验证真实事件队列
    emitted = []
    while not event_q.empty():
        ev = event_q.get_nowait()
        if isinstance(ev, dict):
            emitted.append(ev.get("event") or ev.get("kind") or ev.get("type"))
    assert "tool_call" in emitted
    assert "tool_result" in emitted

    # 验证 sleep 工具在 orchestrator 中真实生效
    sleep_step = PlanStep(
        tier="fast_vision",
        action="call_tool",
        params={"tool": "sleep", "params": {"seconds": 1.5, "reason": "real_e2e"}},
        reason="短休眠",
    )
    sres = await orch._execute_tool_step(sleep_step, session.generation, config={"self_exploration_enabled": False})
    assert sres["ok"] is True
    assert orch.tool_bridge.consume_extra_sleep() == pytest.approx(1.5)

    orch.stop("e2e_done")


@pytest.mark.asyncio
async def test_real_orchestrator_auto_think_loop_timing_and_cancel(tmp_path: Path):
    session = SkydiveSession(mode=ControlMode.GUIDE, goal="")
    hist_store = SkydiveHistoryStore(
        runs_dir=tmp_path / "autothink_runs",
        session_id="real_autothink_session",
        include_legacy_sessions=False,
    )
    orch = SkydiveOrchestrator(
        session,
        history_store=hist_store,
        post_action_wait_s=0.0,
        streaming_dispatch=False,
    )

    seq = iter(["<say>第一句</say>", "<say>第一句</say>", "", "<say>第二句</say>"])
    t0 = asyncio.get_running_loop().time()
    out = await orch.run_auto_think_loop(
        think_fn=lambda: next(seq),
        interval_s=0.04,
        idle_backoff_max=2.0,
        max_cycles=4,
    )
    elapsed = asyncio.get_running_loop().time() - t0
    assert out == ["<say>第一句</say>", "<say>第二句</say>"]
    # 真实经过 3 次轮间等待（含退避），总耗时应明显 > 0.08s
    assert elapsed >= 0.08, f"expected real sleep elapsed >= 0.08s, got {elapsed:.3f}s"

    task = orch.start_auto_think(think_fn=lambda: "", interval_s=5.0, idle_backoff_max=2.0)
    assert task is not None and not task.done()
    orch.stop("cleanup")
    await asyncio.sleep(0.02)
    assert task.cancelled() or task.done()


def test_real_fastapi_http_e2e_smoke(monkeypatch):
    os.environ.setdefault("APP_ENV", "testing")
    import api.main as api_main

    # 显式配置测试密钥，避免 CI 无 .env 时中间件按本机免鉴权放行，测不到 401 分支
    monkeypatch.setattr(api_main, "_SIMPLE_API_KEY", "integration-smoke-key", raising=True)
    client = TestClient(api_main.app)
    r_health = client.get("/health")
    assert r_health.status_code == 200, r_health.text
    health_body = r_health.json()
    assert health_body.get("success") is True

    auth_headers = {"X-API-Key": "integration-smoke-key"}
    r_cfg = client.get("/config", headers=auth_headers)
    assert r_cfg.status_code == 200, r_cfg.text
    cfg_body = r_cfg.json()
    assert isinstance(cfg_body.get("data"), dict)
    # 确认废弃的旧半双工语音字段已不再出现在运行时 /config 响应中
    for dead_key in (
        "PERCEPTION_VOICE_MODE",
        "PERCEPTION_VOICE_HOTKEY",
        "PERCEPTION_VOICE_WAKE_PREFIX",
        "PERCEPTION_VOICE_WAKE_SUFFIX",
        "PERCEPTION_VOICE_END_STOP",
        "PERCEPTION_VOICE_TIMEOUT",
    ):
        assert dead_key not in cfg_body["data"], f"dead key leaked: {dead_key}"

    # 验证真实鉴权中间件：未授权访问非白名单路径返回 401
    r_unauth = client.get("/stream/pet/skydive/v2/session/status")
    assert r_unauth.status_code == 401, r_unauth.text


@pytest.mark.asyncio
async def test_real_skydive_pet_memory_concurrency_and_cjk_search(tmp_path: Path):
    from concurrent.futures import ThreadPoolExecutor
    from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory

    mem = SkydivePetMemory(runs_dir=tmp_path / "pet_mem_runs")

    # 真实多线程并发写入 24 条事实，验证 ID 严格唯一无冲突
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(
            pool.map(lambda i: mem.add_fact(1, "fact", f"并发事实条目 {i}"), range(24))
        )
    ids = [r["id"] for r in results]
    assert len(ids) == 24
    assert len(set(ids)) == 24, f"duplicate ids detected: {ids}"

    # 真实原子删除
    del_id = ids[0]
    assert mem.delete_fact(1, del_id) is True
    remaining = {f["id"] for f in mem.list_facts(1, limit=50)}
    assert del_id not in remaining

    # 真实中文整句检索（无空格）
    mem.add_fact(1, "preference", "用户喜欢喝龙井茶和冰美式")
    mem.add_fact(1, "fact", "今天天气晴朗适合散步")
    hits = await mem.retrieve("我平时喜欢喝什么茶", max_results=1, persona_id=1)
    assert hits and "龙井茶" in hits[0]["text"]
    ctx = mem.build_context_text(1, query="喜欢喝什么茶", max_facts=1)
    assert "龙井茶" in ctx


def test_real_silence_default_and_voice_route_not_loopback_exempt():
    from config.settings import settings
    from api.main import _PUBLIC_READ_PATHS, _PUBLIC_STATIC_PREFIXES
    from modules.desktop_pet.voice.turn_manager import TurnManager

    assert settings.PERCEPTION_VOICE_SILENCE_DURATION == pytest.approx(0.8)
    tm = TurnManager()
    assert tm._silence_duration == pytest.approx(0.8)
    assert "/stream/pet/voice/route" not in _PUBLIC_READ_PATHS
    assert "/stream/pet/window/layout" not in _PUBLIC_READ_PATHS
    assert "/stream/pet/" not in _PUBLIC_STATIC_PREFIXES
