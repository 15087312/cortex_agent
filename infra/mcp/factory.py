"""Factory functions for MCP tool services — 连接真实 MCP server"""
from __future__ import annotations

import asyncio
import threading
from typing import Optional

from config.settings import settings
from utils.logger import setup_logger

from .combined_provider import CombinedToolExecutor, CombinedToolProvider
from .server_manager import MCPServerManager
from .tool_service import MCPToolService

logger = setup_logger("mcp_factory")

_service: Optional[MCPToolService] = None
_manager: Optional[MCPServerManager] = None
_service_lock = threading.Lock()
_manager_lock = threading.Lock()
_startup_tasks: set[asyncio.Task] = set()


# @link:block get_server_manager_Emit = Emit
def get_server_manager() -> MCPServerManager:
    """端口优先取 MCP server 管理器：接管 ``mcp_server_manager`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_server_manager`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("mcp_server_manager")
    if factory is None:
        return _default_server_manager()
    return factory()


# @link:block FnInfraMcpFactoryDefaultServerManager_c59f0c = Structure
def _default_server_manager() -> MCPServerManager:
    """获取全局 MCPServerManager 单例"""
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                from .server_registry import parse_mcp_servers
                servers = parse_mcp_servers(settings.MCP_SERVERS)
                _manager = MCPServerManager(servers)
    return _manager


# @link:block get_mcp_tool_service_Emit = Emit
def get_mcp_tool_service() -> MCPToolService:
    """端口优先取全局 MCP 工具服务：接管 ``mcp_tool_service`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_mcp_tool_service`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("mcp_tool_service")
    if factory is None:
        return _default_mcp_tool_service()
    return factory()


# @link:block FnInfraMcpFactoryDefaultMcpToolService_6eebdc = Structure
def _default_mcp_tool_service() -> MCPToolService:
    """获取全局 MCPToolService 单例（连接本地 ToolRegistry + 远程 MCP server）"""
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                server_mgr = get_server_manager()
                provider = CombinedToolProvider(server_mgr)
                executor = CombinedToolExecutor(server_mgr)
                from .tool_service import AllowAllToolPermission
                _service = MCPToolService(
                    provider=provider,
                    executor=executor,
                    permission=AllowAllToolPermission(),
                )
                # 仅在已运行的持久事件循环上调度 MCP 启动，保留强引用避免 Task 被 GC；
                # 无运行循环时绝不调用 asyncio.run()（临时循环结束即关闭会导致所有 transport 绑定到死循环）
                try:
                    asyncio.get_running_loop()
                    task = asyncio.create_task(server_mgr.start_all())
                    _startup_tasks.add(task)
                    if hasattr(task, "add_done_callback"):
                        task.add_done_callback(_startup_tasks.discard)
                except RuntimeError:
                    logger.debug("[MCP] 当前无运行事件循环，延后至异步入口/lifespan 启动 MCP server 连接")
                except Exception as e:
                    logger.warning(f"[MCP] 启动 server 连接失败 (非致命): {e}")
    return _service


async def shutdown_mcp_async() -> None:
    """在 lifespan 中 await 的 MCP 收尾版本。

    直接 await manager.shutdown()，避免在已运行的事件循环内开新 loop；
    端口接管的 manager 不在 ``_manager`` 里时，也从端口取一次再关。
    """
    global _service, _manager
    manager = _manager
    if manager is None:
        try:
            from infra.tool_manager.service_registry import get_capability
            factory = get_capability("mcp_server_manager")
            if factory is not None:
                manager = factory()
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.debug(f"[MCP] 端口取 manager 失败: {e}")
    try:
        if manager is not None:
            await manager.shutdown()
            logger.info("[MCP] 连接已优雅关闭")
    except Exception as e:
        logger.warning(f"[MCP] 关闭失败 (非致命): {e}")
    _service = None
    _manager = None


# @link:block FnInfraMcpFactoryResetMcpToolService_d753bc = Structure
def reset_mcp_tool_service() -> None:
    """测试用：重置单例"""
    global _service
    with _service_lock:
        _service = None
