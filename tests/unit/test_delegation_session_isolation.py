"""委托链路 session 隔离与兜底修复的回归测试。

覆盖真实测试发现的根因：
1. 同名 model_id 跨会话串台 → 收发地址必须带 session 隔离
2. delegation_id 失配静默丢响应 → 唯一 pending 时兜底匹配 + 告警
3. 原 delegations 模块与 addressing 工具的互操作
"""

import pytest

from modules.thinking.communication.addressing import (
    orch_channel,
    runner_bus_addr,
    runner_manager_channel,
    return_bus_addr,
)


class TestAddressIsolation:
    """地址生成：同名 model_id 在不同 session 必须隔离。"""

    def test_runner_addr_isolated_by_session(self):
        a = runner_bus_addr("large_primary_001", "session_aaaa")
        b = runner_bus_addr("large_primary_001", "session_bbbb")
        assert a != b
        assert a == "large_primary_001@session_aaaa"
        assert b == "large_primary_001@session_bbbb"

    def test_same_prefix_sessions_isolated(self):
        """回归：前缀相同但不同的 session（如 deltest_*）必须隔离。"""
        a = runner_bus_addr("large_primary_001", "deltest_1795408203")
        b = runner_bus_addr("large_primary_001", "deltest_1795409999")
        assert a != b

    def test_runner_addr_no_session_fallback(self):
        assert runner_bus_addr("large_primary_001", "") == "large_primary_001"
        assert runner_bus_addr("", "s1") == ""

    def test_return_addr_matches_runner_addr(self):
        """父 runner 的收发地址必须与子级回传 recipient 完全一致。"""
        parent_session = "session_aaaa"
        assert (
            return_bus_addr("large_primary_001", parent_session)
            == runner_bus_addr("large_primary_001", parent_session)
        )

    def test_runner_manager_channel_not_truncated(self):
        """回归：manager 监听通道曾按 session[:8] 命名，同前缀会话的 probe 会串台。"""
        a, b = "ses_dual_a_429614", "ses_dual_b_429614"
        assert a[:8] == b[:8]
        assert runner_manager_channel(a) != runner_manager_channel(b)
        assert runner_manager_channel(a) == f"model_runner_manager_{a}"

    def test_orchestrator_addr_keeps_legacy_format(self):
        """编排器通道保持 orchestrator_{session[:12]}，且收发两端共用同一函数。"""
        assert return_bus_addr("orchestrator", "session_abcdefghijkl") == "orchestrator_session_abcd"
        assert return_bus_addr("orchestrator", "") == "orchestrator"
        assert return_bus_addr("orchestrator", "session_abcdefghijkl") == orch_channel("session_abcdefghijkl")

    def test_return_addr_no_session_fallback(self):
        assert return_bus_addr("supervisor_001", "") == "supervisor_001"


class TestDelegationResponseFallback:
    """delegation_id 失配时唯一 pending 兜底匹配。"""

    def test_unique_pending_fallback_match(self):
        from modules.thinking.core.workflow_thinker import WorkflowThinker

        t = WorkflowThinker.__new__(WorkflowThinker)
        import logging
        t.logger = logging.getLogger("test")
        t._pending_delegations = {
            "probe_expert_abc": {"status": "pending", "task": "1+1"}
        }
        t._blackboard = None
        # 回传的 delegation_id 与登记 key 不一致（模拟现场失配）
        t._process_delegation_response("答案是 2", "task_wrong_id")
        # 兜底：唯一 pending 被标记 completed
        assert t._pending_delegations["probe_expert_abc"]["status"] == "completed"
        assert t._pending_delegations["probe_expert_abc"]["response"] == "答案是 2"

    def test_ambiguous_pending_drops_response(self):
        """多个 pending 候选时不猜测，避免误完成错误的委托。"""
        from modules.thinking.core.workflow_thinker import WorkflowThinker

        t = WorkflowThinker.__new__(WorkflowThinker)
        import logging
        t.logger = logging.getLogger("test")
        t._pending_delegations = {
            "probe_a": {"status": "pending", "task": "A"},
            "probe_b": {"status": "pending", "task": "B"},
        }
        t._blackboard = None
        t._process_delegation_response("结果", "task_wrong_id")
        # 两个都仍 pending（未被误标记）
        assert all(
            v["status"] == "pending" for v in t._pending_delegations.values()
        )
