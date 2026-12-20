"""
MCP Server 生命周期管理器

从 MCP_SERVERS 配置读取 server 定义，启动连接，维护状态，支持健康检查。
"""
from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import replace as replace_dataclass
from typing import Any, Dict, List, Optional, cast
from .transport import MCPStdioTransport, MCPSseTransport, MCPStreamableHttpTransport, MCPToolDef
from .types import MCPServerConfig
from utils.logger import setup_logger

logger = setup_logger("mcp_server_manager")

# 原始类引用：用于同时兼容 patch 本模块名与 patch transport 模块名两种测试方式
_ORIG_STDIO = MCPStdioTransport
_ORIG_SSE = MCPSseTransport
_ORIG_HTTP = MCPStreamableHttpTransport


class MCPServerManager:
    """管理所有 MCP server 连接的生命周期（含自动重连）"""

# @link:block FnInfraMcpServerManagerInit_eb0c4a = Structure
    def __init__(self, servers: List[MCPServerConfig]):
        self._transports: Dict[str, MCPStdioTransport | MCPSseTransport | MCPStreamableHttpTransport] = {}
        self._tools_index: Dict[str, MCPToolDef] = {}  # tool_name → tool_def
        self._tool_to_server: Dict[str, str] = {}  # tool_name → server_name
        # 自动重连监控：每个 server 一个后台 asyncio 任务 + 停止事件
        self._watch_tasks: Dict[str, asyncio.Task] = {}
        self._stop_events: Dict[str, asyncio.Event] = {}
        self._configs: Dict[str, MCPServerConfig] = {}
        # 热替换串行化 + 跨线程安全在途调用计数（CombinedToolExecutor 可能在工作线程调用 call_tool）
        self._replace_lock = asyncio.Lock()
        self._inflight: Dict[str, int] = {}
        self._inflight_lock = threading.Lock()
        self._inflight_cond = threading.Condition(self._inflight_lock)
        self._swapping: set[str] = set()
        for cfg in servers:
            if not cfg.enabled:
                continue
            self._configs[cfg.name] = cfg
            transport = self._build_transport(cfg)
            if transport:
                self._transports[cfg.name] = transport

# @link:block FnInfraMcpServerManagerBuildTransport_7a1c42 = Structure
    def _build_transport(self, cfg: MCPServerConfig):
        """按完整配置构造 transport（stdio / sse / streamableHttp），含超时与鉴权头。"""
        # 传输路由（抄 Cherry：stdio | sse | streamableHttp）
        # 同时兼容两种 patch 目标：infra.mcp.server_manager.X 与 infra.mcp.transport.X
        from .transport import MCPStdioTransport as _Stdio, MCPSseTransport as _Sse
        from .transport import MCPStreamableHttpTransport as _Http
        stdio_cls: Any = MCPStdioTransport if (_Stdio is _ORIG_STDIO and MCPStdioTransport is not _ORIG_STDIO) else _Stdio
        sse_cls: Any = MCPSseTransport if (_Sse is _ORIG_SSE and MCPSseTransport is not _ORIG_SSE) else _Sse
        http_cls: Any = MCPStreamableHttpTransport if (_Http is _ORIG_HTTP and MCPStreamableHttpTransport is not _ORIG_HTTP) else _Http

        t = (cfg.transport or "stdio").lower()
        if t == "streamablehttp" or (t == "stdio" and cfg.url and not cfg.command):
            url = cfg.url or cfg.env.get("url", "")
            if not url:
                return None
            return http_cls(
                server_name=cfg.name, url=url,
                headers=cfg.headers, timeout=cfg.timeout_seconds,
            )
        if t == "sse" or cfg.env.get("url"):
            url = cfg.url or cfg.env.get("url", "")
            return sse_cls(server_name=cfg.name, url=url, timeout=cfg.timeout_seconds) if url else None
        if cfg.command:
            return stdio_cls(
                server_name=cfg.name, command=cfg.command, args=cfg.args,
                env=cfg.env, timeout=cfg.timeout_seconds,
            )
        return None

# @link:block FnInfraMcpServerManagerStartAll_ade0df = Structure
    async def start_all(self) -> int:
        """启动所有已配置的 MCP server 连接"""
        count = 0
        for name, transport in self._transports.items():
            ok = await transport.connect()
            if ok:
                tools = await transport.list_tools()
                # 工具级开关（抄 Cherry disabledTools）：禁用的工具不注册
                cfg = self._configs.get(name)
                disabled = set(cfg.disabled_tools) if cfg else set()
                for tool in tools:
                    if tool.name in disabled:
                        logger.info(f"[MCP] {name}/{tool.name} 已按配置禁用，跳过注册")
                        continue
                    self._tools_index[tool.name] = tool
                    self._tool_to_server[tool.name] = name
                count += 1
                if cfg:
                    self._start_reconnect_watch(name, cfg)
        if count:
            logger.info(f"[MCP] {count}/{len(self._transports)} server(s) 已连接, {len(self._tools_index)} tools")
        return count

    # ── 自动重连（断线指数退避，等价 dsh startConnection）──

# @link:block FnInfraMcpServerManagerStartReconnectWatch_18a8b4 = Structure
    def _start_reconnect_watch(self, name: str, cfg) -> None:
        """连接成功后启动断线监控任务（cfg.reconnect 时）。"""
        if not cfg.reconnect:
            return
        if name in self._watch_tasks and not self._watch_tasks[name].done():
            return  # 已有监控
        self._stop_events[name] = asyncio.Event()
        self._watch_tasks[name] = asyncio.create_task(
            self._watch_connection(name, cfg)
        )
        logger.info(f"[MCP] 已启动断线自动重连监控: {name}")

# @link:block FnInfraMcpServerManagerWatchConnection_07a626 = Structure
    async def _watch_connection(self, name: str, cfg) -> None:
        """后台监控：周期性检查连接，断线则指数退避重连 + 刷新工具索引。"""
        stop = self._stop_events.get(name)
        if stop is None:
            return
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=cfg.reconnect_interval)
                break  # 收到停止信号
            except asyncio.TimeoutError as _swallowed_err:
                logger.debug(f"[_watch_connection] ignored asyncio.TimeoutError: {_swallowed_err}") # 轮询间隔到，检查连接
            t = self._transports.get(name)
            if t is None:
                break
            if not t.is_connected:
                if await self._reconnect_with_backoff(name, cfg):
                    await self._refresh_tools(name)
                else:
                    logger.warning(f"[MCP] {name} 重连失败（{cfg.reconnect_max_retries} 次），等待下轮")

# @link:block FnInfraMcpServerManagerReconnectWithBackoff_938b31 = Structure
    async def _reconnect_with_backoff(self, name: str, cfg) -> bool:
        """指数退避重连：base_delay × 2^(attempt-1)。"""
        t = self._transports.get(name)
        if t is None:
            return False
        for attempt in range(1, cfg.reconnect_max_retries + 1):
            stop = self._stop_events.get(name)
            if stop is not None and stop.is_set():
                return False
            try:
                ok = await t.connect()
                if ok:
                    return True
            except Exception as e:
                logger.debug(f"[MCP] {name} 重连异常: {e}")
            if attempt < cfg.reconnect_max_retries:
                await asyncio.sleep(cfg.reconnect_base_delay * (2 ** (attempt - 1)))
        return False

# @link:block FnInfraMcpServerManagerRefreshTools_896b98 = Structure
    async def _refresh_tools(self, name: str) -> None:
        """重连成功后刷新工具索引：先摘旧工具，再重新 list_tools。"""
        for tname in [t for t, s in self._tool_to_server.items() if s == name]:
            self._tool_to_server.pop(tname, None)
            self._tools_index.pop(tname, None)
        t = self._transports.get(name)
        if t:
            try:
                tools = await t.list_tools()
                cfg = self._configs.get(name)
                disabled = set(cfg.disabled_tools) if cfg else set()
                registered = 0
                for tool in tools:
                    if tool.name in disabled:
                        logger.info(f"[MCP] {name}/{tool.name} 已按配置禁用，重连后继续跳过")
                        continue
                    self._tools_index[tool.name] = tool
                    self._tool_to_server[tool.name] = name
                    registered += 1
                logger.info(f"[MCP] {name} 重连成功，工具已刷新 ({registered}/{len(tools)})")
            except Exception as e:
                logger.warning(f"[MCP] {name} 重连后 list_tools 失败: {e}")

# @link:block FnInfraMcpServerManagerStopReconnectWatch_0c6bc4 = Structure
    async def _stop_reconnect_watch(self, name: str) -> None:
        """停止指定 server 的重连监控（remove/关闭时调用，防后台任务遗留）。"""
        stop = self._stop_events.pop(name, None)
        if stop:
            stop.set()
        task = self._watch_tasks.pop(name, None)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError as _swallowed_err:
                logger.debug(f"[_stop_reconnect_watch] ignored asyncio.CancelledError: {_swallowed_err}")

# @link:block FnInfraMcpServerManagerStopAllReconnectWatches_fe0f4f = Structure
    async def _stop_all_reconnect_watches(self) -> None:
        for name in list(self._watch_tasks):
            await self._stop_reconnect_watch(name)

# @link:block FnInfraMcpServerManagerAddServer_72b9b1 = Structure
    async def add_server(self, name: str, command: Optional[str] = None,
                         args: list = None, env: dict = None,
                         url: str = "",
                         *, reconnect: bool = False,
                         reconnect_interval: float = 5.0,
                         reconnect_max_retries: int = 5,
                         reconnect_base_delay: float = 0.5,
                         cfg: Optional[MCPServerConfig] = None) -> bool:
        """动态添加并连接新的 MCP server。

        `cfg` 由 replace_server 传入，携带完整的 14 个配置字段（含 headers、
        disabled_tools、transport、timeout 等），避免热替换时认证/开关丢失。
        """
        if name in self._transports:
            logger.warning(f"[MCP] server {name} 已存在，跳过")
            return False

        if cfg is None:
            cfg = MCPServerConfig(
                name=name, command=command or "", args=args or [], env=env or {},
                enabled=True, url=url,
                # 动态 url 添加沿用旧行为走 SSE；streamableHttp 需显式指定 transport
                transport="sse" if url else "stdio",
                reconnect=reconnect,
                reconnect_interval=reconnect_interval,
                reconnect_max_retries=reconnect_max_retries,
                reconnect_base_delay=reconnect_base_delay,
            )
        elif cfg.name != name:
            logger.error(f"[MCP] 配置名 {cfg.name} 与 server 名 {name} 不一致")
            return False

        transport = self._build_transport(cfg)
        if transport is None:
            logger.error(f"[MCP] 添加 server {name} 失败: 需要 command 或 url")
            return False

        self._transports[name] = transport
        ok = await transport.connect()
        if ok:
            tools = await transport.list_tools()
            disabled = set(cfg.disabled_tools)
            for tool in tools:
                if tool.name in disabled:
                    logger.info(f"[MCP] {name}/{tool.name} 已按配置禁用，跳过注册")
                    continue
                self._tools_index[tool.name] = tool
                self._tool_to_server[tool.name] = name
            logger.info(f"[MCP] 动态添加 server: {name} ({len(tools)} tools)")
            self._configs[name] = cfg
            self._start_reconnect_watch(name, cfg)
        else:
            self._transports.pop(name, None)
        return ok

# @link:block FnInfraMcpServerManagerGetAllTools_70af80 = Structure
    def get_all_tools(self) -> Dict[str, MCPToolDef]:
        """获取所有 MCP server 暴露的工具"""
        return dict(self._tools_index)

# @link:block FnInfraMcpServerManagerGetTool_45da86 = Structure
    def get_tool(self, name: str) -> Optional[MCPToolDef]:
        """按名查找工具"""
        return self._tools_index.get(name)

# @link:block FnInfraMcpServerManagerGetServerForTool_8bc4ed = Structure
    def get_server_for_tool(self, tool_name: str) -> Optional[str]:
        """返回工具对应的 server 名"""
        return self._tool_to_server.get(tool_name)

    # @link:block MCPServerManager_call_tool_Emit = Emit · Retrieve
    async def call_tool(self, tool_name: str, arguments: Dict = None) -> Dict:
        """调用指定工具（记录在途计数，热替换时先排空）"""
        server_name = self._tool_to_server.get(tool_name)
        if not server_name:
            return {"isError": True, "content": [{"type": "text", "text": f"工具 {tool_name} 不属于任何 MCP server"}]}
        if server_name in self._swapping:
            return {"isError": True, "content": [{"type": "text", "text": f"MCP server {server_name} 正在热替换，请稍后重试"}]}
        transport = self._transports.get(server_name)
        if not transport:
            return {"isError": True, "content": [{"type": "text", "text": f"MCP server {server_name} 不在运行"}]}
        with self._inflight_cond:
            self._inflight[server_name] = self._inflight.get(server_name, 0) + 1
        try:
            return await transport.call_tool(tool_name, arguments)
        finally:
            with self._inflight_cond:
                left = self._inflight.get(server_name, 1) - 1
                if left > 0:
                    self._inflight[server_name] = left
                else:
                    self._inflight.pop(server_name, None)
                self._inflight_cond.notify_all()

# @link:block FnInfraMcpServerManagerDrainInflight_2b8e13 = Structure
    async def _drain_inflight(self, name: str, timeout: float = 5.0) -> bool:
        """等待指定 server 的在途调用排空；超时返回 False（仍继续替换，但记警告）。"""
        def _wait() -> bool:
            deadline = time.monotonic() + timeout
            with self._inflight_cond:
                while self._inflight.get(name, 0) > 0:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._inflight_cond.wait(timeout=remaining)
                return True

        drained = await asyncio.to_thread(_wait)
        if not drained:
            logger.warning(f"[MCP] {name} 热替换等待在途调用超时（{timeout}s），强制切换")
        return drained

# @link:block FnInfraMcpServerManagerGetServerStatus_520a98 = Structure
    def get_server_status(self) -> List[Dict]:
        """获取所有 server 状态"""
        return [
            {
                "name": name,
                "connected": t.is_connected,
                "tools_count": sum(1 for ti in self._tools_index.values()
                                   if self._tool_to_server.get(ti.name) == name),
            }
            for name, t in self._transports.items()
        ]

    # @link:block MCPServerManager_remove_server_Emit = Emit
    async def remove_server(self, name: str) -> bool:
        """移除单个 MCP server（独立热卸载）。

        逆序清理：
          1. 先摘除该 server 的工具（模型立刻看不到，避免调用半死工具）
          2. 关闭连接（transport.close 内部终止子进程）
          3. 清理索引
        用于运行时停用单个 MCP server，不影响其他 server。
        """
        if name not in self._transports:
            logger.warning(f"[MCP] server {name} 不存在，无法移除")
            return False

        # 1. 摘除该 server 的工具（列表推导避免迭代中修改 dict）
        for tname in [t for t, s in self._tool_to_server.items() if s == name]:
            self._tool_to_server.pop(tname, None)
            self._tools_index.pop(tname, None)

        # 2. 停止自动重连监控（防后台任务遗留）
        await self._stop_reconnect_watch(name)

        # 3. 关闭连接并清理索引
        transport = self._transports.pop(name, None)
        if transport:
            await transport.close()
        self._configs.pop(name, None)
        logger.info(f"[MCP] 已移除 server: {name}")
        return True

    # @link:block MCPServerManager_replace_server_Emit = Emit · Retrieve
    async def replace_server(self, name: str, command: str = None,
                             args: list = None, env: dict = None,
                             url: str = "", *,
                             transport: str = None,
                             headers: dict = None,
                             timeout_seconds: float = None,
                             disabled_tools: list = None,
                             reconnect: bool = None,
                             reconnect_interval: float = None,
                             reconnect_max_retries: int = None,
                             reconnect_base_delay: float = None) -> bool:
        """热替换 server：按完整配置先建新连接，再原子切换并关旧连接。

        与旧实现的差别（§138 功能性修复）：
        - 继承旧配置的全部 14 个字段，只覆盖显式传入项（不再丢 headers /
          disabled_tools / timeout / transport / reconnect）；
        - 新连接失败时旧的仍完好（无回滚窗口）；
        - 切换前排空在途调用，期间拒绝新调用，避免 transport.close() 掐断请求；
        - 串行化并发替换。
        """
        async with self._replace_lock:
            old_cfg = self._configs.get(name)
            overrides: Dict[str, Any] = {}
            if command is not None:
                overrides["command"] = command
            if args is not None:
                overrides["args"] = list(args)
            if env is not None:
                overrides["env"] = dict(env)
            if url:
                overrides["url"] = url
            if transport is not None:
                overrides["transport"] = transport
            if headers is not None:
                overrides["headers"] = dict(headers)
            if timeout_seconds is not None:
                overrides["timeout_seconds"] = timeout_seconds
            if disabled_tools is not None:
                overrides["disabled_tools"] = list(disabled_tools)
            if reconnect is not None:
                overrides["reconnect"] = reconnect
            if reconnect_interval is not None:
                overrides["reconnect_interval"] = reconnect_interval
            if reconnect_max_retries is not None:
                overrides["reconnect_max_retries"] = reconnect_max_retries
            if reconnect_base_delay is not None:
                overrides["reconnect_base_delay"] = reconnect_base_delay

            if old_cfg is not None:
                new_cfg = cast(Any, replace_dataclass)(old_cfg, **overrides)
            else:
                new_cfg = cast(Any, MCPServerConfig)(name=name, **overrides)

            new_transport = self._build_transport(new_cfg)
            if new_transport is None:
                logger.error(f"[MCP] 替换 server {name} 失败: 新配置缺 command/url")
                return False
            try:
                ok = await new_transport.connect()
                if not ok:
                    logger.warning(f"[MCP] 替换 server {name} 失败: 新配置连接不上，旧连接保留")
                    return False
                tools = await new_transport.list_tools()
            except Exception as e:
                logger.warning(f"[MCP] 替换 server {name} 失败: {e}，旧连接保留")
                try:
                    await new_transport.close()
                except Exception as _close_err:
                    logger.debug(f"[MCP] 清理新 transport 失败: {_close_err}")
                return False

            self._swapping.add(name)
            old_transport = None
            try:
                await self._drain_inflight(name)
                await self._stop_reconnect_watch(name)
                # 摘旧工具 → 装新 transport / 配置 / 工具（切换期间不对外可见半状态）
                for tname in [t for t, s in self._tool_to_server.items() if s == name]:
                    self._tool_to_server.pop(tname, None)
                    self._tools_index.pop(tname, None)
                old_transport = self._transports.pop(name, None)
                self._transports[name] = new_transport
                self._configs[name] = new_cfg
                disabled = set(new_cfg.disabled_tools)
                for tool in tools:
                    if tool.name in disabled:
                        logger.info(f"[MCP] {name}/{tool.name} 已按配置禁用，跳过注册")
                        continue
                    self._tools_index[tool.name] = tool
                    self._tool_to_server[tool.name] = name
                self._start_reconnect_watch(name, new_cfg)
            finally:
                self._swapping.discard(name)

            if old_transport is not None:
                try:
                    await old_transport.close()
                except Exception as e:
                    logger.warning(f"[MCP] 关闭旧 transport 失败: {e}")
            logger.info(f"[MCP] 已热替换 server: {name} ({len(tools)} tools)")
            return True

# @link:block FnInfraMcpServerManagerShutdown_c5811b = Structure
    async def shutdown(self):
        """关闭所有连接（先停止全部重连监控，避免后台任务遗留）"""
        await self._stop_all_reconnect_watches()
        for name, transport in self._transports.items():
            await transport.close()
        self._transports.clear()
        self._tools_index.clear()
        self._tool_to_server.clear()
        self._configs.clear()
        logger.info("[MCP] 所有 server 连接已关闭")
