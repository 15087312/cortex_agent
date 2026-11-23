"""消息总线地址的 session 隔离工具。

背景：runner 的 model_id 是身份名（如 large_primary_001 / expert_implementer_001），
在多个会话里会重复。MessageBus 的队列/订阅都按键（recipient）索引，若直接用裸
model_id，跨会话的同名 runner 会互相串台——A 会话的子结果被 B 会话的同名父级
抢先消费，导致 A 永远等不到结果而卡死。

本模块提供统一的地址生成函数：
- runner_bus_addr: runner 自身在总线上的收发地址（订阅 / receive 用）
- return_bus_addr: 回传给目标（父 runner 或 orchestrator）时的 recipient

编排器通道格式（orchestrator_{session[:12]}）与历史实现保持一致，避免破坏现有
编排器订阅逻辑；普通 runner 用 model_id@{完整 session_id} 做隔离（见 runner_bus_addr）。
"""

from __future__ import annotations

# 编排器通道：历史格式 orchestrator_{session[:12]}，收发两端必须共用本函数，
# 不能在各自模块里再写一份切片（改常量时会造成收发不一致）。
_ORCHESTRATOR_PREFIX = "orchestrator"
_ORCH_SESSION_LEN = 12


# @link:block FnModulesThinkingCommunicationAddressingOrchChannel_baebbf = Structure
def orch_channel(session_id: str) -> str:
    return f"{_ORCHESTRATOR_PREFIX}_{(session_id or '')[:_ORCH_SESSION_LEN]}"


# @link:block FnModulesThinkingCommunicationAddressingRunnerManagerChannel_c741d8 = Structure
def runner_manager_channel(session_id: str) -> str:
    """ModelRunnerManager 在消息总线上的监听通道（收发两端必须共用）。

    §130 制作经验：不能用 session_id 的前缀做隔离键。真实会话名
    ``ses_dual_a_...`` / ``ses_dual_b_...`` 前 8 位相同，截断后会让不同会话的
    probe/委托消息串台。通道名只存在于进程内存，无持久化兼容负担。
    """
    return f"model_runner_manager_{session_id or ''}"


# @link:block FnModulesThinkingCommunicationAddressingRunnerBusAddr_50d9c1 = Structure
def runner_bus_addr(model_id: str, session_id: str = "") -> str:
    """runner 自身在 MessageBus 上的收发地址。

    - 有 session：``{model_id}@{session_id}``（用完整 session_id 隔离）
    - 无 session：原样返回（兼容脚本/测试/无 session 场景）

    注意：不能用 session_id[:8] 之类的截断——真实 session 名如
    ``deltest_1795408203``、``session_aaaa`` 的前缀高度相似，截断后仍会碰撞串台。
    必须用完整 session_id 作为隔离键。
    """
    if not model_id:
        return ""
    if not session_id:
        return model_id
    return f"{model_id}@{session_id}"


# @link:block FnModulesThinkingCommunicationAddressingReturnBusAddr_0e4140 = Structure
def return_bus_addr(recipient_id: str, session_id: str = "") -> str:
    """回传给目标的 recipient 地址（与 runner_bus_addr 成对使用）。

    - orchestrator → ``orchestrator_{session[:12]}``（与编排器订阅一致）
    - 普通 model_id → ``{model_id}@{session}``（与父 runner 的收发地址一致）
    - 无 session：原样返回（兼容）
    """
    if not recipient_id:
        return ""
    if not session_id:
        return recipient_id
    if recipient_id == _ORCHESTRATOR_PREFIX:
        return orch_channel(session_id)
    return f"{recipient_id}@{session_id}"
