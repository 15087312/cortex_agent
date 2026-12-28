"""P0 证伪回归测试：Risk 总指挥直答/取消防锁死/owner_id 对齐、删会话级联清理、
非 LLM 密钥保护、ModelFactory 会话关闭与异步 Embedding 线程卸载。
"""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.database.connection import DatabaseManager, config as db_config
from modules.database.risk_repo import RiskRepository
from modules.database.session_repo import SessionRepository
from modules.thinking.risk.contracts import (
    MemberSpec,
    RiskSettingsModel,
    RunSpec,
    RunState,
    StopReason,
)
from modules.thinking.risk.engine import ModelTurnResult, run_risk_session
from modules.thinking.risk.model_caller import build_roster_from_settings
from modules.thinking.risk.rounds import get_active_risk_run_registry


def _make_risk_repo(tmp_path, monkeypatch) -> RiskRepository:
    monkeypatch.setattr(db_config, "sqlite_path", str(tmp_path / "p0_reg.db"))
    mgr = DatabaseManager()
    mgr.initialize()
    return RiskRepository(mgr)


def _roster():
    return (
        MemberSpec(
            member_id="orchestrator",
            instance_id="large_primary",
            owner_id="large::large_primary",
            tier="large",
            display_name="总指挥",
            role="orchestrator",
            can_delegate_experts=True,
        ),
        MemberSpec(
            member_id="supervisor_code_001",
            instance_id="supervisor_code_001",
            owner_id="supervisor::supervisor_code_001",
            tier="supervisor",
            display_name="代码主管",
            role="code_supervisor",
            can_delegate_experts=True,
        ),
    )


@pytest.mark.asyncio
async def test_risk_commander_direct_answer_skips_supervisors_in_one_call(tmp_path, monkeypatch):
    """min_rounds=0 且总指挥判断 need_supervisors=False 时：仅 1 次 LLM 调用直接收尾，并下发 private_isolation_ready。"""
    repo = _make_risk_repo(tmp_path, monkeypatch)
    events = []
    calls = []

    class DirectCaller:
        async def call_commander_open(self, **kw):
            calls.append("open")
            return ModelTurnResult(
                public_post="",
                draft_final="测试成功",
                need_supervisors=False,
                tokens_used=120,
            )

        async def call_supervisor_report(self, **kw):
            calls.append("sup")
            raise AssertionError("简单问题不应调用主管")

        async def call_commander_review(self, **kw):
            calls.append("rev")
            raise AssertionError("简单问题不应进入评审")

        async def call_commander_finalize(self, **kw):
            calls.append("fin")
            raise AssertionError("直答路径不应重复收尾调用")

    cfg = RiskSettingsModel(round_policy="adaptive", rounds=4, min_rounds=0, max_supervisors=2)
    spec = RunSpec(
        session_id="ses_direct",
        run_id="rrun_direct",
        user_message_id="u1",
        mode="risk",
        config_version=1,
        settings=cfg,
        roster=_roster(),
    )

    async def _emit(ev):
        events.append(ev)

    res = await run_risk_session(
        spec=spec,
        user_input="请只回复四个字：测试成功。",
        caller=DirectCaller(),
        repo=repo,
        emit_event=_emit,
    )
    assert calls == ["open"]
    assert res["state"] == RunState.COMPLETED.value
    assert res["stop_reason"] == StopReason.DIRECT_ANSWER.value
    assert res["final_response"] == "测试成功"
    started = [e for e in events if e.get("event") == "run.started"]
    assert len(started) == 1
    assert "private_isolation_ready" in started[0]["data"]


@pytest.mark.asyncio
async def test_risk_cancelled_with_defer_finalize_releases_active_slot(tmp_path, monkeypatch):
    """证伪：SSE 断连触发 CancelledError + defer_finalize=True 时，不得永久锁死会话返回 conflict。"""
    repo = _make_risk_repo(tmp_path, monkeypatch)
    reg = get_active_risk_run_registry()
    started = asyncio.Event()

    class BlockingCaller:
        async def call_commander_open(self, **kw):
            started.set()
            await asyncio.sleep(60)
            return ModelTurnResult(public_post="never")

        async def call_supervisor_report(self, **kw):
            return ModelTurnResult(public_post="sup", tokens_used=10)

        async def call_commander_review(self, **kw):
            return ModelTurnResult(public_post="rev", checks={"ok": True}, suggest_stop=True, tokens_used=10)

        async def call_commander_finalize(self, **kw):
            return ModelTurnResult(public_post="fin", draft_final="fin", tokens_used=10)

    class QuickDirectCaller:
        async def call_commander_open(self, **kw):
            return ModelTurnResult(public_post="", draft_final="恢复成功", need_supervisors=False, tokens_used=10)

        async def call_supervisor_report(self, **kw):
            raise AssertionError()

        async def call_commander_review(self, **kw):
            raise AssertionError()

        async def call_commander_finalize(self, **kw):
            raise AssertionError()

    cfg = RiskSettingsModel(round_policy="adaptive", rounds=2, min_rounds=0, max_supervisors=1)
    spec1 = RunSpec(
        session_id="ses_cancel_lock",
        run_id="rrun_c1",
        user_message_id="u1",
        mode="risk",
        config_version=1,
        settings=cfg,
        roster=_roster(),
    )
    task = asyncio.create_task(
        run_risk_session(
            spec=spec1,
            user_input="阻塞测试",
            caller=BlockingCaller(),
            repo=repo,
            defer_finalize=True,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    res1 = await task
    assert res1["state"] == RunState.CANCELLED.value
    assert reg.get("ses_cancel_lock") is None

    # 同会话再次发起必须正常完成，不得返回 conflict
    spec2 = RunSpec(
        session_id="ses_cancel_lock",
        run_id="rrun_c2",
        user_message_id="u2",
        mode="risk",
        config_version=1,
        settings=cfg,
        roster=_roster(),
    )
    res2 = await run_risk_session(
        spec=spec2,
        user_input="重试",
        caller=QuickDirectCaller(),
        repo=repo,
        defer_finalize=False,
    )
    assert res2["state"] == RunState.COMPLETED.value
    assert res2["final_response"] == "恢复成功"


def test_owner_id_alignment_for_risk_roster_and_conscience():
    """证伪：Risk 名册与 Conscience 查询 owner_id 必须包含规范形式 large::large_primary / supervisor::<model_id>。"""
    from modules.thinking.conscience import Conscience

    roster = build_roster_from_settings()
    large = next(m for m in roster if m.tier == "large")
    assert large.owner_id.startswith("large::large")
    sups = [m for m in roster if m.tier == "supervisor"]
    assert all(m.owner_id == f"supervisor::{m.member_id}" for m in sups)

    c_owners = Conscience._resolve_conscience_owners("large_primary")
    assert "large::large_primary" in c_owners
    assert "large_primary" in c_owners


def test_delete_session_purges_all_derived_tables(tmp_path, monkeypatch):
    """证伪：删除会话必须同时清除黑板观察/快照、事件日志、投影与上下文快照，不得明文残留。"""
    from sqlalchemy import text

    monkeypatch.setattr(db_config, "sqlite_path", str(tmp_path / "purge.db"))
    mgr = DatabaseManager()
    mgr.initialize()
    srepo = SessionRepository()
    srepo._db = mgr
    srepo.create_session("ses_purge")
    srepo.save_message("ses_purge", "user", "敏感消息")

    derived = [
        ("blackboard_observations", "CREATE TABLE IF NOT EXISTS blackboard_observations (id TEXT PRIMARY KEY, session_id TEXT, content TEXT)", "INSERT INTO blackboard_observations (id, session_id, content) VALUES ('o1', 'ses_purge', 'obs')"),
        ("blackboard_snapshots", "CREATE TABLE IF NOT EXISTS blackboard_snapshots (id TEXT PRIMARY KEY, session_id TEXT, blackboard_id TEXT, snapshot_json TEXT)", "INSERT INTO blackboard_snapshots (id, session_id, blackboard_id, snapshot_json) VALUES ('b1', 'ses_purge', 'bb1', '{}')"),
        ("session_events", "CREATE TABLE IF NOT EXISTS session_events (session_id TEXT, seq INTEGER, type TEXT, event TEXT)", "INSERT INTO session_events (session_id, seq, type, event) VALUES ('ses_purge', 1, 'tool', 'tool_call')"),
        ("session_projections", "CREATE TABLE IF NOT EXISTS session_projections (session_id TEXT, key TEXT, value_json TEXT, seq INTEGER)", "INSERT INTO session_projections (session_id, key, value_json, seq) VALUES ('ses_purge', 'todos', '{}', 1)"),
        ("context_snapshots", "CREATE TABLE IF NOT EXISTS context_snapshots (session_id TEXT PRIMARY KEY, payload TEXT)", "INSERT INTO context_snapshots (session_id, payload) VALUES ('ses_purge', '{}')"),
    ]
    with mgr.get_session() as s:
        for _, ddl, ins in derived:
            s.execute(text(ddl))
            s.execute(text(ins))

    assert srepo.delete_session("ses_purge") is True
    with mgr.get_session() as s:
        for tbl, _, _ in derived:
            cnt = s.execute(text(f"SELECT COUNT(*) FROM {tbl} WHERE session_id='ses_purge'")).scalar()
            assert cnt == 0, f"{tbl} 残留了 {cnt} 条已删会话数据"


def test_non_llm_secrets_are_protected_in_sensitive_setup_and_vault():
    """证伪：非 LLM 凭据不得绕过敏感向导与系统凭据库，且配对 URL 须受绑定约束。"""
    from infra.secret_store import FIELDS as VAULT_FIELDS
    from modules.management.sensitive_setup import SENSITIVE_CONFIG_KEYS, URL_TO_KEY_BINDING

    for key in ("EMAIL_SMTP_PASSWORD", "CORTEXFLOW_PASSWORD", "CORTEXFLOW_TOKEN"):
        assert key in SENSITIVE_CONFIG_KEYS
        assert key in VAULT_FIELDS
    assert URL_TO_KEY_BINDING["EMAIL_SMTP_HOST"] == "EMAIL_SMTP_PASSWORD"
    assert URL_TO_KEY_BINDING["CORTEXFLOW_URL"] == "CORTEXFLOW_PASSWORD"


@pytest.mark.asyncio
async def test_model_factory_destroy_closes_async_client():
    """证伪：ModelInstanceFactory.destroy() 必须异步关闭 aiohttp 客户端，不得只摘引用造成泄漏。"""
    from modules.thinking.identity import ModelIdentity
    from modules.thinking.model_factory import ModelInstanceFactory, _closing_tasks

    f = ModelInstanceFactory()
    client = SimpleNamespace(close=AsyncMock())
    ident = ModelIdentity(model_id="large_leak_test", name="测试", tier="large", role="orchestrator")
    f._register(ident, client)
    assert f.destroy("large_leak_test") is True
    loop = asyncio.get_running_loop()
    pending = [t for t in _closing_tasks if t.get_loop() is loop]
    if pending:
        await asyncio.gather(*pending)
    client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_event_retrieval_offloads_embed_to_worker_thread():
    """证伪：EventRetrieval.retrieve() 不得在 FastAPI 主事件循环线程同步跑 PyTorch embed()。"""
    from modules.memory.event_retrieval import EventRetrieval

    main_tid = threading.get_ident()
    seen_tids = []

    class FakeEmbedder:
        def embed(self, q):
            seen_tids.append(threading.get_ident())
            return None  # 早退即可验证线程卸载

    er = EventRetrieval()
    er._embedder = FakeEmbedder()
    await er.retrieve("测试查询", owner_id="large::large_primary")
    assert seen_tids
    assert seen_tids[0] != main_tid


@pytest.mark.asyncio
async def test_conscience_isolates_dialog_buffer_per_session():
    """证伪：同一 owner_id=large_primary 下不同 session_id 的内心独白不得串入对方对话缓冲。"""
    from modules.thinking.conscience import Conscience

    seen_prompts = []

    class FakeMentalClient:
        async def generate(self, prompt, **kw):
            seen_prompts.append(prompt)
            return f"独白_{len(seen_prompts)}"

    cons = Conscience(model_client=FakeMentalClient())
    await cons.think("会话A隐私内容", owner_id="large_primary", session_id="ses_A")
    await cons.think("会话B无关内容", owner_id="large_primary", session_id="ses_B")
    assert "独白_1" not in seen_prompts[1]
    assert "ses_A" in cons._dialog_buffers and "ses_B" in cons._dialog_buffers


@pytest.mark.asyncio
async def test_medium_and_small_clients_fail_fast_on_401_without_mutating_provider(monkeypatch):
    """证伪：401 等不可重试 4xx 必须立即失败（不退避重试），且不得原地修改共享 provider.model_name。"""
    from infra.model.base_model import ChatMessage
    from infra.model.medium_model_client import MediumModelClient
    from infra.model.small_model_client import SmallModelClient

    for cls in (MediumModelClient, SmallModelClient):
        client = cls(api_key="bad-key", api_url="https://example.invalid/v1/chat/completions")
        base_model = client._provider.model_name
        attempts = []

        class FakeResp:
            status = 401

            async def text(self):
                return "unauthorized"

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class FakeSession:
            def post(self, *a, **k):
                attempts.append(k.get("json", {}).get("model"))
                return FakeResp()

        async def _fake_get_session():
            return FakeSession()

        monkeypatch.setattr(client, "_get_session", _fake_get_session)
        with pytest.raises(Exception, match="401"):
            await client.chat([ChatMessage(role="user", content="hi")], model="override-model")
        assert len(attempts) == 1
        assert attempts[0] == "override-model"
        assert client._provider.model_name == base_model


def test_gemini_parse_stream_line_extracts_usage_metadata():
    """证伪：Gemini 流式响应含 usageMetadata 时必须保留 token 用量而非丢弃为 None。"""
    import json
    from config.providers.gemini import GeminiProvider

    p = GeminiProvider(api_key="k", base_url="https://generativelanguage.googleapis.com/v1beta", model_name="gemini-2.5-flash")
    line = "data: " + json.dumps({
        "candidates": [{"content": {"parts": [{"text": "你好"}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 8, "totalTokenCount": 20},
    })
    chunk = p.parse_stream_line(line)
    assert chunk["content"] == "你好"
    assert chunk["usage"] == {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}


@pytest.mark.asyncio
async def test_close_tool_security_gate_closes_singleton_model(monkeypatch):
    """证伪：退出时 close_tool_security_gate() 必须关闭单例所持 LLM 客户端。"""
    import modules.security_system.tool_security_gate as tsg

    fake_model = SimpleNamespace(close=AsyncMock())
    fake_gate = SimpleNamespace(_lite_model=fake_model)
    monkeypatch.setattr(tsg, "_tool_security_gate", fake_gate)
    await tsg.close_tool_security_gate()
    fake_model.close.assert_awaited_once()

