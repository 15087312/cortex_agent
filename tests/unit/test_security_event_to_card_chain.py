"""安全事件 → 按会话分发 → 卡片登记 → 前端快照帧的真实链路测试。

旧测试用手写 dict 直接喂 register_from_stage_event，覆盖不到：
- 门面 emit 是否真的按 session_id 分发到对应会话队列（§131/§132 同构 bug）；
- api_stream 的 _format_scheduler_event → register_from_stage_event 钩子是否还在（§133）。

这里只用真实组件：infra.security_gate 门面 + tsg emitter + 真 _format_scheduler_event +
真 pending_requests + 真 ConnectionManager(SSE 出口)。只替换 LLM 与网络传输。
"""
import asyncio

import pytest

import infra.security_gate as sg
from modules.thinking import pending_requests as pr
from modules.thinking.api_stream import ConnectionManager, StreamThinkingSystem


@pytest.fixture(autouse=True)
def _reset_globals():
    sg.clear_security_event_subscribers()
    pr.reset_registry()
    yield
    sg.clear_security_event_subscribers()
    pr.reset_registry()


@pytest.mark.asyncio
async def test_security_event_to_card_chain_is_per_session(monkeypatch):
    queues = {sid: asyncio.Queue() for sid in ("s1", "s2")}
    # 用真实门面注册：固定 dispatcher 只装一次，按 session_id 精确路由
    for sid in queues:
        sg.set_security_event_callback(
            lambda e, q=queues[sid]: q.put_nowait(e), session_id=sid,
        )

    # 走真实 emit 路径（emitter → tsg → dispatcher → 本会话 callback）
    sg.emit_security_event(
        "user_intent_request", "ask_user_intent", "runnerA", True, "A的问题?",
        request_id="qa",
        extra_fields={"question": "A的问题?", "options": ["红色", "蓝色"]},
        session_id="s1",
    )
    sg.emit_security_event(
        "user_intent_request", "ask_user_intent", "runnerB", True, "B的问题?",
        request_id="qb",
        extra_fields={"question": "B的问题?", "options": ["猫", "狗"]},
        session_id="s2",
    )

    ev_a = queues["s1"].get_nowait()
    ev_b = queues["s2"].get_nowait()
    assert queues["s1"].empty() and queues["s2"].empty()
    assert ev_a["payload"]["request_id"] == "qa"
    assert ev_b["payload"]["request_id"] == "qb"

    # 真生产的事件格式化 + 卡片登记钩子
    system = StreamThinkingSystem.__new__(StreamThinkingSystem)
    for sid, event in (("s1", ev_a), ("s2", ev_b)):
        formatted = system._format_scheduler_event(event)
        assert formatted is not None and formatted["data"]["event_type"] == "security"
        pr.register_from_stage_event(sid, formatted)

    reg = pr.get_registry()
    assert [r["request_id"] for r in reg.snapshot("s1")] == ["qa"]
    assert [r["request_id"] for r in reg.snapshot("s2")] == ["qb"]
    assert reg.snapshot("s1")[0]["options"] == ["红色", "蓝色"]

    # 真 ConnectionManager 的 SSE 出口收到本会话的整快照，另一个会话收不到
    cm = ConnectionManager()
    out1, out2 = cm.subscribe_stream("s1"), cm.subscribe_stream("s2")
    monkeypatch.setattr("modules.thinking.api_stream.connection_manager", cm)
    pr.broadcast("s1")
    frame = await asyncio.wait_for(out1.get(), timeout=1)
    assert frame["event"] == "requests_snapshot"
    assert frame["data"]["requests"][0]["request_id"] == "qa"
    assert out2.empty()

    # 回答后真清卡片并推空快照
    pr.resolve_and_broadcast("s1", "qa", {"answer": "红色"})
    assert reg.snapshot("s1") == []
    cleared = await asyncio.wait_for(out1.get(), timeout=1)
    assert cleared["data"]["requests"] == []
