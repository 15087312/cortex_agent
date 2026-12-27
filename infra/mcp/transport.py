"""
MCP 传输层 — 连接外部 MCP server 并通信

支持两种传输方式：
1. stdio: 启动子进程并通过 stdin/stdout 通信（本地 MCP server）
2. SSE: 通过 HTTP SSE 连接远程 MCP server

使用 mcp Python SDK 实现。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import os
from typing import Any, Dict, List, Optional
from dataclasses import dataclass, field

from utils.logger import setup_logger

logger = setup_logger("mcp_transport")

# 第三方 stdio MCP 子进程默认最小环境白名单（避免继承父进程全部 API Key / Token）
_STDIO_SAFE_ENV_KEYS = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM",
    "TMPDIR", "TMP", "TEMP", "TZ", "PWD", "SYSTEMROOT", "WINDIR",
    "COMSPEC", "PATHEXT", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
    "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "PYTHONPATH", "VIRTUAL_ENV",
    "CONDA_PREFIX", "NODE_PATH", "NPM_CONFIG_CACHE",
})


def build_safe_stdio_env(extra_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """为第三方 stdio MCP 子进程构造最小安全环境变量字典。

    仅透传基础运行环境白名单（及 LC_* 区域设置），再加上配置中显式声明的 `server.env`；
    阻断父进程中的 LLM API Key、SMTP 密码、SIMPLE_API_KEY 等敏感凭据隐式泄漏给子进程。
    """
    safe: Dict[str, str] = {}
    for k, v in os.environ.items():
        if k in _STDIO_SAFE_ENV_KEYS or k.startswith("LC_"):
            safe[k] = v
    if extra_env:
        for k, v in extra_env.items():
            if v is not None:
                safe[str(k)] = str(v)
    return safe


def _structured_result(result: Any) -> Dict[str, Any]:
    """保留 SDK 的结构化结果，让执行器能核对业务状态和回执编号。"""
    payload = getattr(result, "structuredContent", None)
    return {"structuredContent": payload} if isinstance(payload, dict) else {}


@dataclass
class MCPToolDef:
    """MCP server 返回的工具定义"""
    name: str
    description: str = ""
    input_schema: Dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    server_name: str = ""
    annotations: Dict[str, Any] = field(default_factory=dict)


# @link:block FnInfraMcpTransportToolAnnotations_61a102 = Structure
def _tool_annotations(t: Any) -> Dict[str, Any]:
    """提取 MCP Tool Annotations（readOnlyHint / destructiveHint / idempotentHint / openWorldHint）。"""
    raw = getattr(t, "annotations", None)
    if raw is None and isinstance(t, dict):
        raw = t.get("annotations")
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if hasattr(raw, "model_dump"):
        try:
            dumped = raw.model_dump(exclude_none=True)
            if isinstance(dumped, dict):
                return dumped
        except (TypeError, ValueError, AttributeError) as _exc:
            logger.debug("[_tool_annotations] model_dump 失败，回退字段提取: %s", _exc)
    out: Dict[str, Any] = {}
    for key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint",
                "read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint"):
        val = getattr(raw, key, None)
        if val is not None:
            out[key] = val
    return out


# @link:block FnInfraMcpTransportToolInputSchema_3c0fab = Structure
def _tool_input_schema(t: Any) -> Dict[str, Any]:
    """兼容 MCP SDK 的工具 schema 字段名：1.x 用 inputSchema，2.x 改为 input_schema。

    某些 server/测试桩直接返回 dict，这里一并兜住，避免整个 MCP 连接因单个
    字段命名差异而失败（历史上 filesystem / screen_monitor 连接即因此报错）。
    """
    for attr in ("input_schema", "inputSchema"):
        schema = getattr(t, attr, None)
        if isinstance(schema, dict):
            return dict(schema)
    if isinstance(t, dict):
        for key in ("input_schema", "inputSchema"):
            schema = t.get(key)
            if isinstance(schema, dict):
                return dict(schema)
    return {}


# @link:block FnInfraMcpTransportNewHttpClient_502af8 = Structure
def _new_http_client(headers: Dict[str, str]):
    """构造带默认头的 HTTP 客户端（mcp 2.x 用 httpx2，老环境退回标准 httpx）"""
    import importlib
    for module_name in ("httpx2", "httpx"):
        try:
            module = importlib.import_module(module_name)
        except Exception:
            continue
        try:
            return module.AsyncClient(headers=dict(headers))
        except Exception as e:
            logger.debug(f"[MCP-HTTP] 构造 {module_name} 客户端失败: {e}")
    return None


# @link:block FnInfraMcpTransportOpenStreamableHttp_312679 = Structure
def _open_streamable_http(url: str, headers: Optional[Dict[str, str]] = None):
    """打开 StreamableHTTP 传输上下文（兼容 mcp 1.x / 2.x 两套 API）。

    - mcp 1.x：`streamablehttp_client(url, headers=...)`，__aenter__ 返回 3 元组
      `(read, write, get_session_id)`；
    - mcp 2.x：改名 `streamable_http_client(url, http_client=...)`，不再有 headers
      形参（头部要挂在自带的 HTTP 客户端上），__aenter__ 只返回 `(read, write)`。

    返回 `(ctx, http_client)`：2.x 不会替我们关闭传入的客户端，需调用方在 close 时关。
    """
    try:
        from mcp.client.streamable_http import streamable_http_client
    except ImportError:  # mcp 1.x
        from mcp.client.streamable_http import streamablehttp_client
        return streamablehttp_client(url=url, headers=headers or None), None

    if not headers:
        return streamable_http_client(url=url), None
    client = _new_http_client(headers)
    if client is None:
        logger.warning("[MCP-HTTP] 未找到 httpx/httpx2，headers 无法附加（鉴权将缺失）")
        return streamable_http_client(url=url), None
    return streamable_http_client(url=url, http_client=client), client


class MCPStdioTransport:
    """通过 stdio 连接 MCP server（本地子进程）"""

# @link:block FnInfraMcpTransportInit_51d682 = Structure
    def __init__(self, server_name: str, command: str, args: List[str] = None,
                 env: Dict[str, str] = None, timeout: float = 30.0):
        self.server_name = server_name
        self._command = command
        self._args = args or []
        self._env = env or {}
        self._timeout = timeout
        self._session: Any = None
        self._stdio_ctx: Any = None
        self._session_ctx: Any = None
        self._tools_cache: List[MCPToolDef] = []
        self._connected = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._runner_task: Optional[asyncio.Task] = None

    # @link:block StdioSubmit = Guard
    def _submit_on_loop(self, coro_factory) -> Any:
        """把 session 调用提交回其绑定的常驻事件循环。

        MCP ClientSession 的读循环/响应 Future 绑定在 connect() 时的事件循环，
        若在其它线程的新 loop 里 await 会跨事件循环挂起。这里用
        run_coroutine_threadsafe 把调用送回原 loop，并同步等待结果。
        """
        if self._loop is None:
            raise RuntimeError(f"MCP server {self.server_name} 未记录事件循环")
        if self._loop.is_closed():
            raise RuntimeError(f"MCP server {self.server_name} 事件循环已关闭")
        fut = asyncio.run_coroutine_threadsafe(coro_factory(), self._loop)
        return fut.result(timeout=self._timeout)

    async def _teardown_contexts(self) -> None:
        """关闭 session/stdio 上下文（必须在进入它们的同一个 Task 内调用）。"""
        self._connected = False
        self._tools_cache = []
        try:
            if self._session_ctx:
                await self._session_ctx.__aexit__(None, None, None)
        except Exception as e:
            logger.warning(f"MCP session 关闭失败，连接可能残留 {self.server_name}: {e}")
        try:
            if self._stdio_ctx:
                await self._stdio_ctx.__aexit__(None, None, None)
        except Exception as e:
            logger.warning(f"MCP stdio 关闭失败，子进程/管道可能残留 {self.server_name}: {e}")
        self._session = None
        self._session_ctx = None
        self._stdio_ctx = None

    async def _run_session(self, ready_future: asyncio.Future, stop_event: asyncio.Event) -> None:
        """独立生命周期 Task：确保 stdio_client / ClientSession 的 __aenter__ 与 __aexit__ 在同一 Task。"""
        try:
            from mcp.client.stdio import stdio_client
            from mcp import StdioServerParameters, ClientSession

            params = StdioServerParameters(
                command=self._command,
                args=self._args,
                env=build_safe_stdio_env(self._env),
            )
            self._stdio_ctx = stdio_client(params)
            self._read, self._write = await self._stdio_ctx.__aenter__()

            self._session_ctx = ClientSession(self._read, self._write)
            self._session = await self._session_ctx.__aenter__()

            await self._session.initialize()
            self._connected = True

            # 获取工具列表
            tools_result = await self._session.list_tools()
            self._tools_cache = [
                MCPToolDef(
                    name=t.name,
                    description=t.description or "",
                    input_schema=_tool_input_schema(t),
                    server_name=self.server_name,
                    annotations=_tool_annotations(t),
                )
                for t in tools_result.tools
            ]
            logger.info(
                f"[MCP] 连接成功: {self.server_name} "
                f"({len(self._tools_cache)} tools)"
            )
            if not ready_future.done():
                ready_future.set_result(True)
            await stop_event.wait()
        except asyncio.CancelledError:
            if not ready_future.done():
                ready_future.set_result(False)
            raise
        except Exception as e:
            logger.error(f"[MCP] 连接失败 {self.server_name}: {e}")
            if not ready_future.done():
                ready_future.set_result(False)
        finally:
            await self._teardown_contexts()

    # @link:block StdioConnect
    async def connect(self) -> bool:
        """启动子进程并建立 MCP 连接，保持 session 活跃直到 close()"""
        if self._runner_task is not None:
            await self.close()
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        ready_future: asyncio.Future = self._loop.create_future()
        self._runner_task = self._loop.create_task(
            self._run_session(ready_future, self._stop_event),
            name=f"mcp-stdio-{self.server_name}",
        )
        ok = await ready_future
        if not ok:
            await self.close()
        return ok

    # @link:block StdioList
    async def list_tools(self) -> List[MCPToolDef]:
        """获取工具列表（优先从缓存返回）"""
        if self._tools_cache:
            return self._tools_cache
        if not self._session:
            logger.warning(f"[MCP] {self.server_name} 未连接")
            return []
        try:
            if asyncio.get_running_loop() is self._loop:
                tools_result = await self._session.list_tools()
            else:
                tools_result = await asyncio.to_thread(
                    self._submit_on_loop,
                    lambda: self._session.list_tools(),
                )
            self._tools_cache = [
                MCPToolDef(
                    name=t.name,
                    description=t.description or "",
                    input_schema=_tool_input_schema(t),
                    server_name=self.server_name,
                    annotations=_tool_annotations(t),
                )
                for t in tools_result.tools
            ]
            return self._tools_cache
        except Exception as e:
            logger.error(f"[MCP] list_tools 失败 {self.server_name}: {e}")
            return self._tools_cache

    # @link:block StdioCall
    async def call_tool(self, tool_name: str, arguments: Dict[str, Any] = None) -> Dict[str, Any]:
        """调用 MCP server 上的工具"""
        if not self._session:
            return {"isError": True, "content": [{"type": "text", "text": f"MCP server {self.server_name} 未连接"}]}
        try:
            if asyncio.get_running_loop() is self._loop:
                result = await asyncio.wait_for(
                    self._session.call_tool(tool_name, arguments or {}),
                    timeout=self._timeout,
                )
            else:
                result = await asyncio.to_thread(
                    self._submit_on_loop,
                    lambda: self._session.call_tool(tool_name, arguments or {}),
                )
            return {
                "isError": getattr(result, "isError", False),
                "content": getattr(result, "content", []),
                **_structured_result(result),
            }
        except (asyncio.TimeoutError, concurrent.futures.TimeoutError):
            logger.error(f"[MCP] call_tool 超时 {self.server_name}/{tool_name}")
            return {"isError": True, "content": [{"type": "text", "text": f"MCP 工具超时 ({self._timeout}s): {tool_name}"}]}
        except Exception as e:
            if isinstance(e, (BrokenPipeError, ConnectionError, EOFError, OSError)):
                self._connected = False
            logger.error(f"[MCP] call_tool 失败 {self.server_name}/{tool_name}: {e}")
            return {"isError": True, "content": [{"type": "text", "text": str(e)}]}

    # @link:block StdioClose = Guard
    async def close(self):
        """关闭连接，清理子进程和 session 资源"""
        self._connected = False
        self._tools_cache = []
        runner = self._runner_task
        stop_event = self._stop_event
        self._runner_task = None
        self._stop_event = None

        if runner is not None:
            current_loop = asyncio.get_running_loop()
            if stop_event is not None:
                if self._loop is None or current_loop is self._loop:
                    stop_event.set()
                elif not self._loop.is_closed():
                    self._loop.call_soon_threadsafe(stop_event.set)
            try:
                if not runner.done():
                    if self._loop is None or current_loop is self._loop:
                        await runner
                    elif not self._loop.is_closed():
                        await asyncio.to_thread(
                            self._submit_on_loop,
                            lambda: asyncio.shield(runner),
                        )
            except Exception as e:
                logger.warning(f"MCP 生命周期任务关闭异常 {self.server_name}: {e}")
            self._session = None
            self._session_ctx = None
            self._stdio_ctx = None
            logger.info(f"[MCP] 已断开: {self.server_name}")
            return

        # 兼容未通过 connect() 直接注入上下文的调用（如部分单元测试）
        try:
            if self._session_ctx:
                if self._loop is None or asyncio.get_running_loop() is self._loop:
                    await self._session_ctx.__aexit__(None, None, None)
                else:
                    await asyncio.to_thread(
                        self._submit_on_loop,
                        lambda: self._session_ctx.__aexit__(None, None, None),
                    )
        except Exception as e:
            logger.warning(f"MCP session 关闭失败，连接可能残留 {self.server_name}: {e}")
        try:
            if self._stdio_ctx:
                if self._loop is None or asyncio.get_running_loop() is self._loop:
                    await self._stdio_ctx.__aexit__(None, None, None)
                else:
                    await asyncio.to_thread(
                        self._submit_on_loop,
                        lambda: self._stdio_ctx.__aexit__(None, None, None),
                    )
        except Exception as e:
            logger.warning(f"MCP stdio 关闭失败，子进程/管道可能残留 {self.server_name}: {e}")
        self._session = None
        self._session_ctx = None
        self._stdio_ctx = None
        logger.info(f"[MCP] 已断开: {self.server_name}")

# @link:block FnInfraMcpTransportIsConnected_893bb4 = Structure
    @property
    def is_connected(self) -> bool:
        return self._connected


class MCPSseTransport:
    """通过 SSE 连接远程 MCP server"""

# @link:block FnInfraMcpTransportInit_35c884 = Structure
    def __init__(self, server_name: str, url: str, timeout: float = 30.0):
        self.server_name = server_name
        self._url = url
        self._timeout = timeout
        self._session: Any = None
        self._sse_ctx: Any = None
        self._session_ctx: Any = None
        self._tools_cache: List[MCPToolDef] = []
        self._connected = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._runner_task: Optional[asyncio.Task] = None

# @link:block FnInfraMcpTransportSubmitOnLoop_3fe1cc = Structure
    def _submit_on_loop(self, coro_factory) -> Any:
        if self._loop is None:
            raise RuntimeError(f"MCP server {self.server_name} 未记录事件循环")
        if self._loop.is_closed():
            raise RuntimeError(f"MCP server {self.server_name} 事件循环已关闭")
        fut = asyncio.run_coroutine_threadsafe(coro_factory(), self._loop)
        return fut.result(timeout=self._timeout)

    async def _teardown_contexts(self) -> None:
        """关闭 session/sse 上下文（必须在进入它们的同一个 Task 内调用）。"""
        self._connected = False
        self._session = None
        self._tools_cache = []
        try:
            if self._session_ctx:
                await self._session_ctx.__aexit__(None, None, None)
        except Exception as e:
            logger.warning(f"MCP-SSE session 关闭失败，连接可能残留 {self.server_name}: {e}")
        try:
            if self._sse_ctx:
                await self._sse_ctx.__aexit__(None, None, None)
        except Exception as e:
            logger.warning(f"MCP-SSE 连接关闭失败，连接可能残留 {self.server_name}: {e}")
        self._session_ctx = None
        self._sse_ctx = None

    async def _run_session(self, ready_future: asyncio.Future, stop_event: asyncio.Event) -> None:
        """独立生命周期 Task：确保 sse_client / ClientSession 的 __aenter__ 与 __aexit__ 在同一 Task。"""
        try:
            from mcp.client.sse import sse_client
            from mcp import ClientSession

            self._sse_ctx = sse_client(url=self._url)
            self._read, self._write = await self._sse_ctx.__aenter__()

            self._session_ctx = ClientSession(self._read, self._write)
            self._session = await self._session_ctx.__aenter__()

            await self._session.initialize()
            self._connected = True

            tools_result = await self._session.list_tools()
            self._tools_cache = [
                MCPToolDef(
                    name=t.name,
                    description=t.description or "",
                    input_schema=_tool_input_schema(t),
                    server_name=self.server_name,
                    annotations=_tool_annotations(t),
                )
                for t in tools_result.tools
            ]
            logger.info(
                f"[MCP-SSE] 连接成功: {self.server_name} "
                f"({len(self._tools_cache)} tools)"
            )
            if not ready_future.done():
                ready_future.set_result(True)
            await stop_event.wait()
        except asyncio.CancelledError:
            if not ready_future.done():
                ready_future.set_result(False)
            raise
        except Exception as e:
            logger.error(f"[MCP-SSE] 连接失败 {self.server_name}: {e}")
            if not ready_future.done():
                ready_future.set_result(False)
        finally:
            await self._teardown_contexts()

    # @link:block SseConnect
    async def connect(self) -> bool:
        """连接远程 SSE MCP server"""
        if self._runner_task is not None:
            await self.close()
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        ready_future: asyncio.Future = self._loop.create_future()
        self._runner_task = self._loop.create_task(
            self._run_session(ready_future, self._stop_event),
            name=f"mcp-sse-{self.server_name}",
        )
        ok = await ready_future
        if not ok:
            await self.close()
        return ok

    # @link:block SseList
    async def list_tools(self) -> List[MCPToolDef]:
        if self._tools_cache:
            return self._tools_cache
        if not self._session:
            return []
        try:
            if asyncio.get_running_loop() is self._loop:
                tools_result = await self._session.list_tools()
            else:
                tools_result = await asyncio.to_thread(
                    self._submit_on_loop,
                    lambda: self._session.list_tools(),
                )
            self._tools_cache = [
                MCPToolDef(
                    name=t.name,
                    description=t.description or "",
                    input_schema=_tool_input_schema(t),
                    server_name=self.server_name,
                    annotations=_tool_annotations(t),
                )
                for t in tools_result.tools
            ]
            return self._tools_cache
        except Exception as e:
            logger.error(f"[MCP-SSE] list_tools 失败 {self.server_name}: {e}")
            return self._tools_cache

    # @link:block SseCall
    async def call_tool(self, tool_name: str, arguments: Dict[str, Any] = None) -> Dict[str, Any]:
        if not self._session:
            return {"isError": True, "content": [{"type": "text", "text": f"MCP server {self.server_name} 未连接"}]}
        try:
            if asyncio.get_running_loop() is self._loop:
                result = await asyncio.wait_for(
                    self._session.call_tool(tool_name, arguments or {}),
                    timeout=self._timeout,
                )
            else:
                result = await asyncio.to_thread(
                    self._submit_on_loop,
                    lambda: self._session.call_tool(tool_name, arguments or {}),
                )
            return {
                "isError": getattr(result, "isError", False),
                "content": getattr(result, "content", []),
                **_structured_result(result),
            }
        except (asyncio.TimeoutError, concurrent.futures.TimeoutError):
            logger.error(f"[MCP-SSE] call_tool 超时 {self.server_name}/{tool_name}")
            return {"isError": True, "content": [{"type": "text", "text": f"MCP 工具超时 ({self._timeout}s): {tool_name}"}]}
        except Exception as e:
            if isinstance(e, (BrokenPipeError, ConnectionError, EOFError, OSError)):
                self._connected = False
            logger.error(f"[MCP-SSE] call_tool 失败 {self.server_name}/{tool_name}: {e}")
            return {"isError": True, "content": [{"type": "text", "text": str(e)}]}

    # @link:block SseClose = Guard
    async def close(self):
        self._connected = False
        self._session = None
        self._tools_cache = []
        runner = self._runner_task
        stop_event = self._stop_event
        self._runner_task = None
        self._stop_event = None

        if runner is not None:
            current_loop = asyncio.get_running_loop()
            if stop_event is not None:
                if self._loop is None or current_loop is self._loop:
                    stop_event.set()
                elif not self._loop.is_closed():
                    self._loop.call_soon_threadsafe(stop_event.set)
            try:
                if not runner.done():
                    if self._loop is None or current_loop is self._loop:
                        await runner
                    elif not self._loop.is_closed():
                        await asyncio.to_thread(
                            self._submit_on_loop,
                            lambda: asyncio.shield(runner),
                        )
            except Exception as e:
                logger.warning(f"MCP-SSE 生命周期任务关闭异常 {self.server_name}: {e}")
            self._session_ctx = None
            self._sse_ctx = None
            return

        # 兼容未通过 connect() 直接注入上下文的调用（如部分单元测试）
        try:
            if self._session_ctx:
                if self._loop is None or asyncio.get_running_loop() is self._loop:
                    await self._session_ctx.__aexit__(None, None, None)
                else:
                    await asyncio.to_thread(
                        self._submit_on_loop,
                        lambda: self._session_ctx.__aexit__(None, None, None),
                    )
        except Exception as e:
            logger.warning(f"MCP-SSE session 关闭失败，连接可能残留 {self.server_name}: {e}")
        try:
            if self._sse_ctx:
                if self._loop is None or asyncio.get_running_loop() is self._loop:
                    await self._sse_ctx.__aexit__(None, None, None)
                else:
                    await asyncio.to_thread(
                        self._submit_on_loop,
                        lambda: self._sse_ctx.__aexit__(None, None, None),
                    )
        except Exception as e:
            logger.warning(f"MCP-SSE 连接关闭失败，连接可能残留 {self.server_name}: {e}")
        self._session_ctx = None
        self._sse_ctx = None

# @link:block FnInfraMcpTransportIsConnected_7ef0ed = Structure
    @property
    def is_connected(self) -> bool:
        return self._connected


class MCPStreamableHttpTransport:
    """通过 StreamableHTTP 连接远程 MCP server（抄 Cherry：新标准，SSE 后继）

    与 SSE 的区别：单端点双向流，支持 405/404 时自动降级到 SSE。
    """

# @link:block FnInfraMcpTransportInit_8ed203 = Structure
    def __init__(self, server_name: str, url: str, headers: Dict[str, str] = None,
                 timeout: float = 30.0):
        self.server_name = server_name
        self._url = url
        self._headers = headers or {}
        self._timeout = timeout
        self._session: Any = None
        self._ctx: Any = None
        self._session_ctx: Any = None
        self._http_client: Any = None   # mcp 2.x：headers 挂在自带 httpx 客户端上，close 时要关
        self._tools_cache: List[MCPToolDef] = []
        self._connected = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._runner_task: Optional[asyncio.Task] = None

# @link:block FnInfraMcpTransportSubmitOnLoop_c52282 = Structure
    def _submit_on_loop(self, coro_factory) -> Any:
        if self._loop is None:
            raise RuntimeError(f"MCP server {self.server_name} 未记录事件循环")
        if self._loop.is_closed():
            raise RuntimeError(f"MCP server {self.server_name} 事件循环已关闭")
        fut = asyncio.run_coroutine_threadsafe(coro_factory(), self._loop)
        return fut.result(timeout=self._timeout)

    async def _teardown_contexts(self) -> None:
        """关闭 session/http/sse 上下文（必须在进入它们的同一个 Task 内调用）。"""
        self._connected = False
        self._session = None
        self._tools_cache = []
        try:
            if self._session_ctx:
                await self._session_ctx.__aexit__(None, None, None)
        except Exception as _swallowed_err:
            logger.warning(f"[close] MCP 资源关闭失败，句柄可能残留: {_swallowed_err}")
        try:
            if self._ctx:
                await self._ctx.__aexit__(None, None, None)
        except Exception as _swallowed_err:
            logger.warning(f"[close] MCP 资源关闭失败，句柄可能残留: {_swallowed_err}")
        try:
            # mcp 2.x 不会关闭外部传入的 http_client → 自己关，避免连接泄漏
            if self._http_client is not None:
                await self._http_client.aclose()
        except Exception as _swallowed_err:
            logger.warning(f"[close] 关闭 http client 失败，连接可能泄漏: {_swallowed_err}")
        self._session_ctx = None
        self._ctx = None
        self._http_client = None

    async def _run_session(self, ready_future: asyncio.Future, stop_event: asyncio.Event) -> None:
        """独立生命周期 Task：确保 streamable_http / sse / ClientSession 的 __aenter__ 与 __aexit__ 在同一 Task。"""
        try:
            try:
                from mcp import ClientSession

                self._ctx, self._http_client = _open_streamable_http(self._url, self._headers)
                # 1.x 返回 3 元组（带 get_session_id），2.x 只有 2 元组
                self._read, self._write, *_ = await self._ctx.__aenter__()

                self._session_ctx = ClientSession(self._read, self._write)
                self._session = await self._session_ctx.__aenter__()

                await self._session.initialize()
                self._connected = True

                tools_result = await self._session.list_tools()
                self._tools_cache = [
                    MCPToolDef(
                        name=t.name,
                        description=t.description or "",
                        input_schema=_tool_input_schema(t),
                        server_name=self.server_name,
                        annotations=_tool_annotations(t),
                    )
                    for t in tools_result.tools
                ]
                logger.info(
                    f"[MCP-HTTP] {self.server_name} 已连接，工具数={len(self._tools_cache)}"
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[MCP-HTTP] {self.server_name} 连接失败，尝试 SSE 降级: {e}")
                # 在同一 Task 内先清理半开的 StreamableHTTP 上下文与 httpx 客户端，避免泄漏
                await self._teardown_contexts()
                # 抄 Cherry getTransportCandidates：405/404 时自动切 SSE
                from mcp.client.sse import sse_client
                from mcp import ClientSession

                self._ctx = sse_client(url=self._url, headers=self._headers or None)
                self._read, self._write = await self._ctx.__aenter__()
                self._session_ctx = ClientSession(self._read, self._write)
                self._session = await self._session_ctx.__aenter__()
                await self._session.initialize()
                self._connected = True
                tools_result = await self._session.list_tools()
                self._tools_cache = [
                    MCPToolDef(
                        name=t.name,
                        description=t.description or "",
                        input_schema=_tool_input_schema(t),
                        server_name=self.server_name,
                        annotations=_tool_annotations(t),
                    )
                    for t in tools_result.tools
                ]
                logger.info(f"[MCP-HTTP→SSE] {self.server_name} 降级成功，工具数={len(self._tools_cache)}")

            if not ready_future.done():
                ready_future.set_result(True)
            await stop_event.wait()
        except asyncio.CancelledError:
            if not ready_future.done():
                ready_future.set_result(False)
            raise
        except Exception as e2:
            logger.error(f"[MCP-HTTP] {self.server_name} 连接+降级均失败: {e2}")
            if not ready_future.done():
                ready_future.set_result(False)
        finally:
            await self._teardown_contexts()

# @link:block FnInfraMcpTransportConnect_796045 = Structure
    async def connect(self) -> bool:
        """连接 StreamableHTTP MCP server，失败时尝试 SSE 降级"""
        if self._runner_task is not None:
            await self.close()
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        ready_future: asyncio.Future = self._loop.create_future()
        self._runner_task = self._loop.create_task(
            self._run_session(ready_future, self._stop_event),
            name=f"mcp-http-{self.server_name}",
        )
        ok = await ready_future
        if not ok:
            await self.close()
        return ok

# @link:block FnInfraMcpTransportListTools_693612 = Structure
    async def list_tools(self) -> List[MCPToolDef]:
        if not self._connected:
            ok = await self.connect()
            if not ok:
                return []
        return list(self._tools_cache)

# @link:block FnInfraMcpTransportCallTool_bdfc5c = Structure
    async def call_tool(self, tool_name: str, arguments: Dict[str, Any] = None) -> Dict[str, Any]:
        if not self._session:
            return {"isError": True, "content": [{"type": "text", "text": f"MCP server {self.server_name} 未连接"}]}

        def _format_result(result) -> Dict[str, Any]:
            return {
                "isError": getattr(result, "isError", False),
                **_structured_result(result),
                "content": [
                    {"type": getattr(c, "type", "text"), "text": getattr(c, "text", str(c))}
                    for c in (getattr(result, "content", None) or [])
                ],
            }

        try:
            if asyncio.get_running_loop() is self._loop:
                result = await asyncio.wait_for(
                    self._session.call_tool(tool_name, arguments or {}),
                    timeout=self._timeout,
                )
            else:
                result = await asyncio.to_thread(
                    self._submit_on_loop,
                    lambda: self._session.call_tool(tool_name, arguments or {}),
                )
            return _format_result(result)
        except (asyncio.TimeoutError, concurrent.futures.TimeoutError):
            logger.error(f"[MCP-HTTP] call_tool 超时 {self.server_name}/{tool_name}")
            return {"isError": True, "content": [{"type": "text", "text": f"MCP 工具超时 ({self._timeout}s): {tool_name}"}]}
        except Exception as e:
            if isinstance(e, (BrokenPipeError, ConnectionError, EOFError, OSError)):
                self._connected = False
            logger.error(f"[MCP-HTTP] call_tool 失败 {self.server_name}/{tool_name}: {e}")
            return {"isError": True, "content": [{"type": "text", "text": str(e)}]}

# @link:block FnInfraMcpTransportClose_da78fb = Structure
    async def close(self):
        self._connected = False
        self._session = None
        self._tools_cache = []
        runner = self._runner_task
        stop_event = self._stop_event
        self._runner_task = None
        self._stop_event = None

        if runner is not None:
            current_loop = asyncio.get_running_loop()
            if stop_event is not None:
                if self._loop is None or current_loop is self._loop:
                    stop_event.set()
                elif not self._loop.is_closed():
                    self._loop.call_soon_threadsafe(stop_event.set)
            try:
                if not runner.done():
                    if self._loop is None or current_loop is self._loop:
                        await runner
                    elif not self._loop.is_closed():
                        await asyncio.to_thread(
                            self._submit_on_loop,
                            lambda: asyncio.shield(runner),
                        )
            except Exception as e:
                logger.warning(f"[close] MCP-HTTP 生命周期任务关闭异常 {self.server_name}: {e}")
            self._session_ctx = None
            self._ctx = None
            self._http_client = None
            return

        # 兼容未通过 connect() 直接注入上下文的调用（如部分单元测试）
        await self._teardown_contexts()

# @link:block FnInfraMcpTransportIsConnected_eb7eda = Structure
    @property
    def is_connected(self) -> bool:
        return self._connected
