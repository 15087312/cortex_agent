"""thinking/core/delegation_port 测试（此前 44% 覆盖）：委托分发适配器"""
import asyncio
from unittest.mock import MagicMock

from modules.thinking.core.delegation_port import (
    DelegationRequest,
    DelegationResult,
    ProbeDelegationAdapter,
    _resolve_role,
)


def _req(**kw):
    d = dict(role="expert", task="分析代码", session_id="s1", caller_tier="large")
    d.update(kw)
    return DelegationRequest(**d)


def _adapter():
    return ProbeDelegationAdapter.__new__(ProbeDelegationAdapter)


def _stub_active(monkeypatch, active=True):
    """隔离真实 personas.yaml 的启停状态：默认全部启用（测试默认场景）"""
    from config.settings import Settings
    monkeypatch.setattr(Settings, "get_agent_active", lambda self, role: active)


def test_dataclass_defaults():
    r = DelegationResult(success=True)
    assert r.probe_id == ""
    assert r.metadata == {}
    req = DelegationRequest(role="expert", task="t")
    assert req.caller_tier == "large"


def test_resolve_role():
    assert _resolve_role("code_writer") is not None
    assert _resolve_role("代码实现专家") is not None
    assert _resolve_role("不存在的角色") is None
    assert _resolve_role("") is None


def test_delegate_unknown_role():
    a = _adapter()
    result = asyncio.run(a.delegate(_req(role="ghost")))
    assert result.success is False
    assert "未知" in result.error


def test_delegate_permission_denied(monkeypatch):
    _stub_active(monkeypatch, True)
    import modules.thinking.probes.probe_permission as pp
    ppm = MagicMock()
    ppm.validate_probe_start.return_value = "无权限"
    monkeypatch.setattr(pp, "get_probe_permission_manager", lambda: ppm)
    a = _adapter()
    result = asyncio.run(a.delegate(_req(role="code_writer")))
    assert result.success is False
    assert "无权限" in result.error


def test_delegate_success(monkeypatch):
    _stub_active(monkeypatch, True)
    import modules.thinking.probes.probe_permission as pp
    import modules.thinking.identity as ident_mod
    import modules.thinking.communication.message_bus as mb

    from modules.thinking.communication.message_bus import ModelMessageBus
    from modules.thinking.communication.addressing import runner_manager_channel

    ppm = MagicMock()
    ppm.validate_probe_start.return_value = None
    monkeypatch.setattr(pp, "get_probe_permission_manager", lambda: ppm)
    monkeypatch.setattr(ident_mod, "get_identities", lambda: {"code_writer": {"tier": "expert"}})
    # 真 MessageBus：结论是"probe_started 投到本会话的 manager 通道"，假 bus 看不到 recipient
    bus = ModelMessageBus()
    monkeypatch.setattr(mb, "get_message_bus", lambda: bus)
    sa, sb = "ses_dual_a_429614", "ses_dual_b_429614"
    assert sa[:8] == sb[:8]  # 同前缀：截断到 8 位会串台

    a = _adapter()
    result = asyncio.run(a.delegate(_req(role="code_writer", task_id="t1", session_id=sa)))
    assert result.success is True
    assert result.probe_id.startswith("probe_expert")

    got_a = asyncio.run(bus.receive(runner_manager_channel(sa)))
    got_b = asyncio.run(bus.receive(runner_manager_channel(sb)))
    assert len(got_a) == 1 and got_b == [], "probe 只能进本会话通道，不能串到同前缀会话"
    msg = got_a[0]
    assert msg.recipient == runner_manager_channel(sa)
    assert msg.content["action"] == "probe_started"
    assert msg.content["probe_id"] == result.probe_id


def test_delegate_think_timeout_passed(monkeypatch):
    """委托时 wait_seconds 作为 think_timeout 传入 probe_started 消息"""
    _stub_active(monkeypatch, True)
    import modules.thinking.probes.probe_permission as pp
    import modules.thinking.identity as ident_mod
    import modules.thinking.communication.message_bus as mb

    ppm = MagicMock()
    ppm.validate_probe_start.return_value = None
    monkeypatch.setattr(pp, "get_probe_permission_manager", lambda: ppm)
    monkeypatch.setattr(ident_mod, "get_identities", lambda: {"code_writer": {"tier": "expert"}})
    # 真 MessageBus：结论是 probe_started 真送达本会话的 manager 通道，
    # 假 bus 的 send.call_args 只能证明"造了个消息"，证明不了投递。
    from modules.thinking.communication.message_bus import ModelMessageBus
    from modules.thinking.communication.addressing import runner_manager_channel
    bus = ModelMessageBus()
    monkeypatch.setattr(mb, "get_message_bus", lambda: bus)

    a = _adapter()
    result = asyncio.run(a.delegate(_req(role="code_writer", task_id="t1", wait_seconds=150)))
    assert result.success is True
    got = asyncio.run(bus.receive(runner_manager_channel("s1")))
    assert len(got) == 1
    sent = got[0]
    content = sent.content
    assert content["think_timeout"] == 150
    # 回归：recipient 必须按完整 session_id 隔离（曾截断到 [:8] 导致同前缀串台）
    assert sent.recipient == runner_manager_channel("s1")


def test_delegate_think_timeout_fallback(monkeypatch):
    """委托未指定 wait_seconds → 使用兜底超时并告警"""
    _stub_active(monkeypatch, True)
    import modules.thinking.probes.probe_permission as pp
    import modules.thinking.identity as ident_mod
    import modules.thinking.communication.message_bus as mb
    import modules.thinking.core.delegation_port as dp

    ppm = MagicMock()
    ppm.validate_probe_start.return_value = None
    monkeypatch.setattr(pp, "get_probe_permission_manager", lambda: ppm)
    monkeypatch.setattr(ident_mod, "get_identities", lambda: {"code_writer": {"tier": "expert"}})
    from modules.thinking.communication.message_bus import ModelMessageBus
    from modules.thinking.communication.addressing import runner_manager_channel
    bus = ModelMessageBus()
    monkeypatch.setattr(mb, "get_message_bus", lambda: bus)

    a = _adapter()
    result = asyncio.run(a.delegate(_req(role="code_writer", task_id="t1", wait_seconds=None)))
    assert result.success is True
    got = asyncio.run(bus.receive(runner_manager_channel("s1")))
    assert len(got) == 1
    assert got[0].content["think_timeout"] == dp.DEFAULT_DELEGATE_THINK_TIMEOUT


def test_resolve_role_dynamic_identity_fallback(monkeypatch):
    """§79：动态回退——get_identities() 里的角色（含自定义 agent）无需硬编码即可解析"""
    fake = {
        "security_supervisor": {"tier": "supervisor", "model_id": "supervisor_sec_001"},
        "data_expert": {"tier": "expert", "model_id": "expert_data_001"},
    }
    monkeypatch.setattr("modules.thinking.identity.get_identities", lambda: fake)
    assert _resolve_role("security_supervisor") == ("supervisor", "security_supervisor")
    assert _resolve_role("data_expert") == ("expert", "data_expert")


def test_resolve_role_dynamic_fallback_substr(monkeypatch):
    """无模糊兜底：半截词不再静默派给别人，直接失败由上层报可用列表"""
    fake = {"security_supervisor": {"tier": "supervisor"}}
    monkeypatch.setattr("modules.thinking.identity.get_identities", lambda: fake)
    assert _resolve_role("security") is None
    assert _resolve_role("ghost") is None


def test_resolve_role_normalized(monkeypatch):
    """归一化：大小写/空格/连字符统一后精确命中"""
    fake = {"code_supervisor": {"tier": "supervisor", "name": "代码主管"}}
    monkeypatch.setattr("modules.thinking.identity.get_identities", lambda: fake)
    assert _resolve_role("Code Supervisor") == ("supervisor", "code_supervisor")
    assert _resolve_role("code-supervisor") == ("supervisor", "code_supervisor")
    assert _resolve_role("CODE_SUPERVISOR") == ("supervisor", "code_supervisor")
    assert _resolve_role("代码主管") == ("supervisor", "code_supervisor")


def test_delegate_disabled_agent_rejected(monkeypatch):
    """编排页关闭的角色委托被拒绝（与能力表过滤一致）"""
    _stub_active(monkeypatch, False)
    import modules.thinking.identity as ident_mod
    monkeypatch.setattr(ident_mod, "get_identities", lambda: {"code_writer": {"tier": "expert"}})
    a = _adapter()
    result = asyncio.run(a.delegate(_req(role="code_writer", task_id="t1")))
    assert result.success is False
    assert "禁用" in result.error
