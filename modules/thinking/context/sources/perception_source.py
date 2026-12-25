"""PerceptionSource — 感知系统 → TurnContext 接入点"""
# ContextFragment 来自 infra 契约模块：本文件虽在 thinking 内，但 Fragment 是
# 感知/记忆/良知共享的数据单位，走 infra 可避免与 perception 形成逻辑循环。
from infra.context_types import ContextFragment


class PerceptionSource:
    """从 PerceptionPool 取快照 → ContextFragment"""

# @link:block FnModulesThinkingContextSourcesPerceptionSourceCollect_da2018 = Structure
    async def collect(self) -> ContextFragment:
        from infra.local_session import screen_protected
        if screen_protected():
            return ContextFragment(
                source="perception",
                content="",
                target_roles=(),
                section_title="环境感知",
                priority=5,
            )
        # 经端口取用感知整合器，避免 thinking → perception 模块边
        from infra.ports import resolve
        integrator = resolve("perception.integrator")
        if integrator is None:
            # 感知模块未加载：返回空片段而非报错，与「总开关关闭」同语义，
            # 使 agent/纯对话路径不会因感知缺席而中断。
            return ContextFragment(
                source="perception",
                content="",
                target_roles=(),
                section_title="环境感知",
                priority=5,
            )
        fragment = integrator.pool.snapshot()
        # 空池时 snapshot 返回占位文本"无感知数据"；不要把它当环境事实注入 prompt，
        # 返回空片段与"感知总开关关闭/模块未加载"的语义保持一致。
        if not getattr(fragment, "content", "") or fragment.content.strip() == "无感知数据":
            return ContextFragment(
                source="perception",
                content="",
                target_roles=(),
                section_title="环境感知",
                priority=5,
            )
        return fragment
