"""M4 后端韧性层回归测试：LLM 熔断/退避/降级/预算帽 + SSE Last-Event-ID 续传与断开取消 + SQLite Checkpoint。"""
from __future__ import annotations

import asyncio
import json

import pytest

from infra.model.resilience_gateway import (
    BudgetExceededError,
    CircuitBreaker,
    CircuitOpenError,
    CircuitState,
    LLMResilienceGateway,
    TokenBudgetGuard,
    compute_retry_delay,
    is_transient_status,
    parse_retry_after,
)
from modules.thinking.core.workflow_checkpoint import (
    CheckpointStatus,
    WorkflowCheckpointManager,
)


class _StatusError(RuntimeError):
    def __init__(self, msg: str, status_code: int, retry_after: str | None = None):
        super().__init__(msg)
        self.status_code = status_code
        self.retry_after = retry_after


def test_retry_after_and_status_classification():
    assert parse_retry_after("3.5") == 3.5
    assert parse_retry_after("999", max_seconds=60.0) == 60.0
    assert parse_retry_after("-1") is None
    assert parse_retry_after("not-a-num") is None

    assert is_transient_status(429) is True
    assert is_transient_status(503) is True
    assert is_transient_status(408) is True
    assert is_transient_status(400) is False
    assert is_transient_status(401) is False
    assert is_transient_status(403) is False

    assert compute_retry_delay(1, retry_after_header="7", jitter=False) == 7.0
    assert compute_retry_delay(3, base_delay=1.0, jitter=False) == 4.0


def test_circuit_breaker_ignores_4xx_and_opens_on_5xx():
    cb = CircuitBreaker(failure_threshold=2, recovery_timeout_seconds=1.0)
    # 4xx 不触发熔断
    cb.record_failure("openai:m1", status_code=401)
    cb.record_failure("openai:m1", status_code=400)
    cb.record_failure("openai:m1", status_code=422)
    assert cb.get_state("openai:m1") == CircuitState.CLOSED
    assert cb.allow_request("openai:m1") is True

    # 连续两次 503 打开熔断
    cb.record_failure("openai:m1", status_code=503)
    assert cb.get_state("openai:m1") == CircuitState.CLOSED
    cb.record_failure("openai:m1", status_code=503)
    assert cb.get_state("openai:m1") == CircuitState.OPEN
    assert cb.allow_request("openai:m1") is False


@pytest.mark.asyncio
async def test_resilience_gateway_fallback_and_budget_guard():
    cb = CircuitBreaker(failure_threshold=1, recovery_timeout_seconds=60.0)
    gw = LLMResilienceGateway(breaker=cb, max_retries=2, base_delay=0.01)

    primary_calls = {"n": 0}
    fallback_calls = {"n": 0}

    async def primary():
        primary_calls["n"] += 1
        raise _StatusError("rate limited", status_code=429, retry_after="0")

    async def fallback():
        fallback_calls["n"] += 1
        return "fallback-ok"

    # 主模型 429 触发熔断并自动降级至备模型
    res = await gw.execute("p:m1", primary, fallback_key="fb:m2", fallback_fn=fallback)
    assert res == "fallback-ok"
    assert primary_calls["n"] == 1
    assert fallback_calls["n"] == 1
    assert cb.get_state("p:m1") == CircuitState.OPEN

    # 4xx 错误绝不降级也不重试，直接抛出
    async def bad_req():
        raise _StatusError("invalid key", status_code=401)

    with pytest.raises(_StatusError):
        await gw.execute("p:m3", bad_req, fallback_key="fb:m2", fallback_fn=fallback)

    # 无 fallback 且主熔断开启 → CircuitOpenError
    with pytest.raises(CircuitOpenError):
        await gw.execute("p:m1", primary)

    # TokenBudgetGuard 硬熔断
    budget = TokenBudgetGuard(max_steps=2, max_total_tokens=100, max_cost_usd=0.05)
    budget.record_step(tokens=60, cost_usd=0.02)
    budget.check_before_step()
    budget.record_step(tokens=50, cost_usd=0.01)
    with pytest.raises(BudgetExceededError):
        budget.check_before_step()


def test_sqlite_workflow_checkpoint_recovery_and_signed_hitl(tmp_path):
    mgr1 = WorkflowCheckpointManager(base_dir=tmp_path)
    cp = mgr1.suspend(
        session_id="sess-42",
        model_id="large",
        node_id="approval_gate",
        state={"plan": ["step1", "step2"]},
        waiting_delegation_id="dlg-99",
    )
    assert cp.status == CheckpointStatus.SUSPENDED
    assert (tmp_path / "checkpoints.db").exists()

    # 模拟进程重启：新建 Manager 实例从 SQLite WAL 完整恢复
    mgr2 = WorkflowCheckpointManager(base_dir=tmp_path)
    recovered = mgr2.get_checkpoint("sess-42_large")
    assert recovered is not None
    assert recovered.status == CheckpointStatus.SUSPENDED
    assert recovered.state["plan"] == ["step1", "step2"]

    # HITL 签名防篡改校验：错误签名拒绝唤醒，正确签名成功唤醒
    bad = mgr2.resume(
        "dlg-99",
        "approved",
        signature="deadbeef",
        secret="top-secret",
        expected_payload_hash="sha256:abc",
    )
    assert bad is None
    assert mgr2.get_checkpoint("sess-42_large").status == CheckpointStatus.SUSPENDED

    good_sig = WorkflowCheckpointManager.compute_resume_signature(
        "sess-42_large", "dlg-99", "sha256:abc", "top-secret"
    )
    resumed = mgr2.resume(
        "dlg-99",
        "approved",
        signature=good_sig,
        secret="top-secret",
        expected_payload_hash="sha256:abc",
    )
    assert resumed is not None
    assert resumed.status == CheckpointStatus.ACTIVE
    assert resumed.state["last_delegation_result"] == "approved"

    # 兼容迁移旧版 JSON 文件
    legacy_path = tmp_path / "legacy_large.json"
    legacy_path.write_text(
        json.dumps(
            {
                "checkpoint_id": "legacy_large",
                "session_id": "legacy",
                "model_id": "large",
                "node_id": "n1",
                "status": "suspended",
                "state": {"k": "v"},
                "waiting_delegation_id": "dlg-legacy",
                "created_at": 1.0,
                "updated_at": 2.0,
            }
        ),
        encoding="utf-8",
    )
    mgr3 = WorkflowCheckpointManager(base_dir=tmp_path)
    assert mgr3.get_checkpoint("legacy_large") is not None
    assert mgr3.delete_checkpoint("legacy_large") is True
    assert not legacy_path.exists()


@pytest.mark.asyncio
async def test_sse_last_event_id_replay_and_disconnect_cancel(monkeypatch):
    from modules.thinking import api_stream as stream

    class _FakeRepo:
        def list_events(self, session_id: str, after_seq: int = 0, limit: int = 500):
            all_ev = [
                {"type": "thinking", "event": "thinking", "content": "c1", "_seq": 1},
                {"type": "tool", "event": "tool_call", "content": "c2", "_seq": 2},
                {"type": "message", "event": "final", "content": "c3", "_seq": 3},
            ]
            return [e for e in all_ev if e["_seq"] > after_seq]

    monkeypatch.setattr(
        "modules.database.session_events.get_session_event_repo",
        lambda: _FakeRepo(),
    )

    # 1) 纯断线补发（Last-Event-ID=1，无新 question）：只补发 seq=2,3 且带 SSE id 字段
    replayed = [e async for e in stream._stream_sse("s-resume", "", last_event_id="1")]
    assert [e["id"] for e in replayed] == ["2", "3"]
    assert [e["event"] for e in replayed] == ["tool_call", "final"]

    # 2) 客户端断开时 request.is_disconnected() 触发后端任务级联取消
    cancelled = {"flag": False}

    class _FakeSystem:
        sessions = {"s-disc": {"processing": True}}

        async def start(self, sid):
            return None

    async def _slow_think(system, sid, q, callback=None, *, mode=None, client_request_id=""):
        assert mode == "agent" and client_request_id == "resume-1"
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled["flag"] = True
            raise

    class _DisconnectedReq:
        async def is_disconnected(self):
            await asyncio.sleep(0)  # 让 _slow_think 进入运行态后再模拟客户端断连
            return True

    monkeypatch.setattr(stream, "get_thinking_system", lambda: _FakeSystem())
    monkeypatch.setattr(stream, "_safe_think", _slow_think)
    frames = [e async for e in stream._stream_sse(
        "s-disc", "hello", request=_DisconnectedReq(), mode="agent", client_request_id="resume-1",
    )]
    await asyncio.sleep(0.05)
    assert frames == []
    assert cancelled["flag"] is True
    assert _FakeSystem.sessions["s-disc"]["processing"] is False
