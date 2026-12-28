"""
模型实例工厂 — 创建独立配置的模型实例

每个模型实例 = ModelIdentity + ModelClient + 独立配置
不再使用全局单例模式，每个模型都是独立个体。
"""
import threading as _threading
from contextlib import suppress
from typing import Dict, Optional, Any
from dataclasses import dataclass

from utils.logger import setup_logger
from config.settings import settings
from .identity import ModelIdentity

logger = setup_logger("model_factory")

# 异步关闭任务的强引用集合：防止 task 被 GC 中途回收导致 aiohttp 会话泄漏
_closing_tasks: set = set()


def _close_client_safely(client: Any) -> None:
    """尽力关闭模型 client（含 aiohttp 会话）。同步 close 直接执行，异步 close 调度到运行中的事件循环。"""
    closer = getattr(client, "close", None)
    if not callable(closer):
        return
    try:
        result = closer()
    except Exception as e:
        logger.warning(f"[工厂] 关闭 client 失败: {e}")
        return
    if not hasattr(result, "__await__"):
        return
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # 无运行中事件循环：销毁协程对象避免 'never awaited' 警告，会话将由 GC 回收
        with suppress(Exception):
            result.close()
        return
    task = loop.create_task(result)
    _closing_tasks.add(task)
    task.add_done_callback(_closing_tasks.discard)


@dataclass
class ModelInstance:
    """模型实例 — 一个完整的独立模型个体"""

    identity: ModelIdentity
    client: Any  # LargeModelClient | MediumModelClient | SmallModelClient | LiteModelClient
    created_at: float = 0.0
    status: str = "idle"  # idle | busy | error

# @link:block FnModulesThinkingModelFactoryModelId_c0bfda = Structure
    @property
    def model_id(self) -> str:
        return self.identity.model_id

# @link:block FnModulesThinkingModelFactoryTier_6b196b = Structure
    @property
    def tier(self) -> str:
        return self.identity.tier

# @link:block FnModulesThinkingModelFactoryToolWhitelist_b47657 = Structure
    @property
    def tool_whitelist(self) -> list:
        return self.identity.tool_whitelist

# @link:block FnModulesThinkingModelFactoryCanUseTool_b399b3 = Structure
    def can_use_tool(self, tool_name: str) -> bool:
        """检查该实例是否有权使用某工具（统一出口：ToolPermissionController）

        不再直接读取 identity.tool_whitelist（YAML 中为空时会导致误判），
        而是交给 ToolPermissionController 按 tier/role/模式统一裁决。
        """
        try:
            from infra.security_gate import get_tool_permission_controller
            from config.settings import settings as _cfg
            ctrl = get_tool_permission_controller()
            visible = ctrl.get_visible_tools(
                tier=self.identity.tier,
                mode=_cfg.effective_execution_mode,
                role=self.identity.role,
            )
            if "*" in visible:
                return True
            return tool_name in visible
        except Exception:
            whitelist = self.tool_whitelist
            if "*" in whitelist:
                return True
            return tool_name in whitelist

# @link:block FnModulesThinkingModelFactoryToDict_f3615e = Structure
    def to_dict(self) -> dict:
        return {
            "model_id": self.model_id,
            "name": self.identity.name,
            "tier": self.tier,
            "role": self.identity.role,
            "status": self.status,
            "tool_whitelist": self.tool_whitelist,
            "expertise": self.identity.expertise,
        }


class ModelInstanceFactory:
    """模型实例工厂

    职责:
    - 创建独立配置的模型实例 (不再使用全局单例)
    - 管理实例生命周期
    - 按层级限制实例数 (large≤1, supervisor≤5, expert≤10)
    - 实例数限制优先使用 identity.permissions.max_instances
    """

    # 默认上限（当 identity 未提供 permissions 时回退使用）
    DEFAULT_MAX_INSTANCES = {
        "large": 1,
        "supervisor": 5,
        "expert": 10,
    }

# @link:block FnModulesThinkingModelFactoryInit_c05793 = Structure
    def __init__(self):
        self._instances: Dict[str, ModelInstance] = {}
        self._count_by_tier: Dict[str, int] = {"large": 0, "supervisor": 0, "expert": 0}
        self._ready: bool = False

# @link:block FnModulesThinkingModelFactoryGetMaxForIdentity_52a56d = Structure
    def _get_max_for_identity(self, identity: ModelIdentity) -> int:
        """获取指定身份的最大实例数，优先使用 identity.permissions"""
        if hasattr(identity, 'permissions') and identity.permissions:
            return identity.permissions.max_instances
        return self.DEFAULT_MAX_INSTANCES.get(identity.tier, 1)

    # ------------------------------------------------------------------
    # 创建
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingModelFactoryEnsureCapacity_b9175c = Structure
    def _ensure_capacity(self, identity: ModelIdentity, max_n: int) -> None:
        """确保同角色实例数不超上限，若已达上限则回收最旧的同名实例

        按 identity.role 分组计数，不同角色的实例互不影响。
        """
        same_role = [
            i for i in self._instances.values()
            if i.identity.role == identity.role
        ]
        if len(same_role) < max_n:
            return
        # 回收最旧的同名实例
        same_role.sort(key=lambda i: i.created_at)
        target = same_role[0]
        logger.debug(
            f"[工厂] {identity.role} 已达上限 ({max_n})，"
            f"自动回收最旧实例: {target.model_id}"
        )
        self.destroy(target.model_id)

# @link:block FnModulesThinkingModelFactoryCreateLarge_57faa7 = Structure
    def create_large(self, identity: ModelIdentity = None, **kwargs) -> ModelInstance:
        """创建大模型实例（上限由 identity.permissions.max_instances 控制）"""
        if identity is None:
            identity = ModelIdentity.from_template("orchestrator")
        max_n = self._get_max_for_identity(identity)
        self._ensure_capacity(identity, max_n)

        from infra.model.large_model_client import LargeModelClient

        # 优先级：kwargs > identity > 全局配置
        api_key = kwargs.get("api_key") or identity.api_key
        api_url = kwargs.get("api_url") or identity.api_url

        if api_key or api_url:
            client = LargeModelClient(
                api_key=api_key,
                api_url=api_url,
                timeout=kwargs.get("timeout", 120),
                enable_thinking=settings.LARGE_MODEL_ENABLE_THINKING,
            )
        else:
            client = LargeModelClient.from_config()
            client.enable_thinking = settings.LARGE_MODEL_ENABLE_THINKING
        _cfg_max = settings.get_max_tokens("large")
        client.max_tokens = _cfg_max if _cfg_max > 0 else max(identity.max_tokens or 40000, 40000)
        client.temperature = identity.temperature or 0.7
        client.reasoning_effort = getattr(identity, "reasoning_effort", "") or ""
        # 输入上下文长度：以该模型层级的配置为标准（0 → 全局 CONTEXT_WINDOW_SIZE）
        if not getattr(identity, "context_length", 0):
            identity.context_length = settings.get_context_length("large")

        return self._register(identity, client)

# @link:block FnModulesThinkingModelFactoryCreateSupervisor_bbeeea = Structure
    def create_supervisor(self, template_key: str = "code_supervisor",
                          identity: ModelIdentity = None, **kwargs) -> ModelInstance:
        """创建主管模型实例（上限由 identity.permissions.max_instances 控制）"""
        if identity is None:
            identity = ModelIdentity.from_template(template_key)
        max_n = self._get_max_for_identity(identity)
        self._ensure_capacity(identity, max_n)

        from infra.model.medium_model_client import MediumModelClient

        # 优先级：kwargs > identity > 全局配置
        api_key = kwargs.get("api_key") or identity.api_key
        api_url = kwargs.get("api_url") or identity.api_url

        if api_key or api_url:
            client = MediumModelClient(
                api_key=api_key,
                api_url=api_url,
                timeout=kwargs.get("timeout", 60),
                enable_thinking=settings.MEDIUM_MODEL_ENABLE_THINKING,
            )
        else:
            client = MediumModelClient.from_config()
            client.enable_thinking = settings.MEDIUM_MODEL_ENABLE_THINKING
        _cfg_max = settings.get_max_tokens("supervisor")
        client.max_tokens = _cfg_max if _cfg_max > 0 else max(identity.max_tokens or 40000, 40000)
        client.temperature = identity.temperature or 0.1
        # 输入上下文长度：主管走 MEDIUM 模型配置
        if not getattr(identity, "context_length", 0):
            identity.context_length = settings.get_context_length("supervisor")

        return self._register(identity, client)

# @link:block FnModulesThinkingModelFactoryCreateExpert_977d7a = Structure
    def create_expert(self, template_key: str = "code_writer",
                      identity: ModelIdentity = None, **kwargs) -> ModelInstance:
        """创建专家模型实例（云端 7B，上限由 identity.permissions.max_instances 控制）"""
        if identity is None:
            identity = ModelIdentity.from_template(template_key)
        max_n = self._get_max_for_identity(identity)
        self._ensure_capacity(identity, max_n)

        from infra.model.small_model_client import SmallModelClient

        # 优先级：kwargs > identity > 全局配置
        api_key = kwargs.get("api_key") or identity.api_key
        api_url = kwargs.get("api_url") or identity.api_url

        _cfg_max = settings.get_max_tokens("expert")
        if api_key or api_url:
            exp_max_tokens = _cfg_max if _cfg_max > 0 else max(identity.max_tokens or 40000, 40000)
            client = SmallModelClient(
                model_name=identity.model_name or settings.SMALL_MODEL_NAME,
                max_tokens=exp_max_tokens,
                temperature=identity.temperature or 0.3,
                api_key=api_key or settings.SMALL_MODEL_API_KEY or settings.LARGE_MODEL_API_KEY,
                api_url=api_url or settings.SMALL_MODEL_API_URL or settings.LARGE_MODEL_API_URL,
                enable_thinking=settings.SMALL_MODEL_ENABLE_THINKING,
            )
        else:
            client = SmallModelClient.from_config()
            client.enable_thinking = settings.SMALL_MODEL_ENABLE_THINKING
            client.model_name = identity.model_name or client.model_name
            client.max_tokens = _cfg_max if _cfg_max > 0 else max(identity.max_tokens or client.max_tokens or 40000, 40000)
            client.temperature = identity.temperature or client.temperature
        # 输入上下文长度：专家走 SMALL 模型配置
        if not getattr(identity, "context_length", 0):
            identity.context_length = settings.get_context_length("expert")

        return self._register(identity, client)

# @link:block FnModulesThinkingModelFactoryCreateLite_c5360e = Structure
    def create_lite(self, template_key: str = "expert_analyzer",
                    identity: ModelIdentity = None, **kwargs) -> ModelInstance:
        """创建轻量专家实例（用于快速API调用）"""
        if identity is None:
            identity = ModelIdentity.from_template(template_key)

        from infra.model.small_model_client import SmallModelClient

        _cfg_max = settings.get_max_tokens("expert")
        client = SmallModelClient(
            model_name=kwargs.get("model_name") or settings.SMALL_MODEL_NAME,
            max_tokens=_cfg_max if _cfg_max > 0 else max(identity.max_tokens or 40000, 40000),
            temperature=identity.temperature or 0.1,
            api_key=kwargs.get("api_key") or settings.SMALL_MODEL_API_KEY or settings.LARGE_MODEL_API_KEY,
            api_url=kwargs.get("api_url") or settings.SMALL_MODEL_API_URL or settings.LARGE_MODEL_API_URL,
            enable_thinking=settings.SMALL_MODEL_ENABLE_THINKING,
        )

        return self._register(identity, client)

    # ------------------------------------------------------------------
    # 注册 / 注销
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingModelFactoryRegister_636782 = Structure
    def _register(self, identity: ModelIdentity, client: Any) -> ModelInstance:
        import time
        instance = ModelInstance(
            identity=identity,
            client=client,
            created_at=time.time(),
            status="idle",
        )
        self._instances[identity.model_id] = instance
        self._count_by_tier[identity.tier] += 1
        if identity.tier == "large":
            self._ready = True
        logger.info(
            f"[工厂] 创建实例: {identity.name} ({identity.tier}/{identity.role}) "
            f"id={identity.model_id} "
            f"tier_count={self._count_by_tier[identity.tier]}"
        )
        return instance

# @link:block FnModulesThinkingModelFactoryDestroy_26dad4 = Structure
    def destroy(self, model_id: str) -> bool:
        """销毁模型实例"""
        instance = self._instances.pop(model_id, None)
        if instance is None:
            return False
        self._count_by_tier[instance.tier] -= 1
        _close_client_safely(instance.client)
        logger.debug(f"[工厂] 销毁实例: {instance.identity.name} ({model_id})")
        return True

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

# @link:block FnModulesThinkingModelFactoryGet_6f55f2 = Structure
    def get(self, model_id: str) -> Optional[ModelInstance]:
        """获取指定实例"""
        return self._instances.get(model_id)

# @link:block FnModulesThinkingModelFactoryListByTier_88f880 = Structure
    def list_by_tier(self, tier: str) -> list:
        """列出指定层级的所有实例"""
        return [i for i in self._instances.values() if i.tier == tier]

# @link:block FnModulesThinkingModelFactoryListAll_587d6e = Structure
    def list_all(self) -> list:
        return list(self._instances.values())

# @link:block FnModulesThinkingModelFactoryGetLarge_4ce251 = Structure
    def get_large(self) -> Optional[ModelInstance]:
        """获取大模型实例（只有一个）"""
        large_instances = self.list_by_tier("large")
        return large_instances[0] if large_instances else None

# @link:block FnModulesThinkingModelFactoryGetSupervisors_ac71b7 = Structure
    def get_supervisors(self) -> list:
        return self.list_by_tier("supervisor")

# @link:block FnModulesThinkingModelFactoryGetExperts_1bc89e = Structure
    def get_experts(self) -> list:
        return self.list_by_tier("expert")

# @link:block FnModulesThinkingModelFactoryGetStatus_163de3 = Structure
    def get_status(self) -> dict:
        return {
            "total_instances": len(self._instances),
            "by_tier": dict(self._count_by_tier),
            "instances": [i.to_dict() for i in self._instances.values()],
        }

# @link:block FnModulesThinkingModelFactoryCloseAll_7f5407 = Structure
    async def close_all(self):
        """关闭所有实例"""
        for instance in self._instances.values():
            try:
                if hasattr(instance.client, 'close'):
                    result = instance.client.close()
                    if hasattr(result, '__await__'):
                        await result
            except Exception as e:
                logger.warning(f"关闭实例 {instance.model_id} 失败: {e}")
        self._instances.clear()
        self._count_by_tier = {"large": 0, "supervisor": 0, "expert": 0}
        self._ready = False

    # ── 生命周期方法 ──

# @link:block FnModulesThinkingModelFactoryEnsureReady_8582d2 = Structure
    def ensure_ready(self) -> None:
        """惰性初始化：确保 large/supervisor/expert 各至少有一个可用实例"""
        if self._count_by_tier.get("large", 0) == 0:
            self.create_large()
        if self._count_by_tier.get("supervisor", 0) == 0:
            self.create_supervisor()
        if self._count_by_tier.get("expert", 0) == 0:
            self.create_expert()

# @link:block FnModulesThinkingModelFactoryIsReady_c1d8e2 = Structure
    @property
    def is_ready(self) -> bool:
        return self._ready or self._count_by_tier.get("large", 0) > 0

# @link:block FnModulesThinkingModelFactoryGetClient_8e072b = Structure
    def get_client(self, tier: str):
        """获取指定层级的原始模型 client"""
        instances = self.list_by_tier(tier)
        if instances:
            return instances[0].client
        return None

# @link:block FnModulesThinkingModelFactoryShutdown_8b4d6e = Structure
    def shutdown(self) -> None:
        """关闭所有实例（同步版本）"""
        for model_id in list(self._instances.keys()):
            self.destroy(model_id)
        self._ready = False

# @link:block FnModulesThinkingModelFactoryReloadFromConfig_c1d593 = Structure
    async def reload_from_config(self) -> None:
        """按最新配置重建默认三件套实例（模型 API Key/URL/名称变更后调用）。

        模型客户端在构造时读取 settings.LARGE/MEDIUM/SMALL_MODEL_*，
        配置变更后关闭旧实例（含 aiohttp 会话）并按新配置重建 large/supervisor/expert，
        保证智能体模式后续对话立即使用新配置，无需重启后端。
        在途请求持有的旧 client 引用不会崩溃（close 不中断既有请求）。
        """
        await self.close_all()
        try:
            self.ensure_ready()
            logger.info("[工厂] 配置变更，已按最新配置重建默认实例")
        except Exception as e:
            logger.error(f"[工厂] 配置变更后重建实例失败: {e}")


# ---------------------------------------------------------------------------
# 全局工厂单例
# ---------------------------------------------------------------------------

_factory: Optional[ModelInstanceFactory] = None
_factory_lock = _threading.Lock()


# @link:block FnModulesThinkingModelFactoryGetModelFactory_46ea7d = Structure
def get_model_factory() -> ModelInstanceFactory:
    """端口优先取模型实例工厂：接管 ``model_factory`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册的
    provider 必须是 ``_default_model_factory`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("model_factory")
    if factory is None:
        return _default_model_factory()
    return factory()


# @link:block FnModulesThinkingModelFactoryDefaultModelFactory_3ff0c6 = Structure
def _default_model_factory() -> ModelInstanceFactory:
    """获取全局模型实例工厂"""
    global _factory
    if _factory is None:
        with _factory_lock:
            if _factory is None:
                _factory = ModelInstanceFactory()
    return _factory


# ── 门面注册（供 security_system 取用，避免其 import 本模块）──────────────
class _FactoryProvider:
    """延迟查找 model factory，而不是在注册时快照函数对象。

    若直接 register(get_model_factory)，端口里存的是**注册那一刻的函数对象**；
    此后 `monkeypatch.setattr(model_factory, "get_model_factory", fake)` 对端口
    无效 —— 打桩静默失效，并跨测试泄漏（先跑的测试换了实现，后续测试仍看到它）。
    改为每次调用重新读取模块属性，打桩在任何时刻都生效。
    """

# @link:block FnModulesThinkingModelFactoryCall_8d6ec0 = Structure
    def __call__(self):
        return get_model_factory()

# @link:block FnModulesThinkingModelFactoryGet_848527 = Structure
    def get(self):
        return get_model_factory()


# @link:block FnModulesThinkingModelFactoryRegisterModelFactoryPort_e81a1d = Structure
def _register_model_factory_port() -> None:
    """登记模型工厂端口（只依赖 infra.ports，不 import 门面——避免与门面成环）。"""
    try:
        from infra import ports as _ports
        _ports.register("thinking.model_factory", _FactoryProvider())
    except Exception as e:
        logger.warning(f"端口注册失败 thinking.model_factory: {e}", exc_info=True)


_register_model_factory_port()
