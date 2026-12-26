"""
Provider/Executor 实现 — 合并本地 ToolRegistry + 远程 MCP server
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import functools
import json
import sys
import threading
import time
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Any, Dict, List, Optional

from infra.tool_output import ARTIFACT_ROOT, MAX_TOOL_RESULT_CHARS, is_artifact, stream_budgets, tool_result_budget
from infra.tool_output import truncate_text as _truncate_text
from utils.logger import setup_logger
from .operation_store import receipt_fields
from .ports import ToolExecutorPort, ToolProviderPort
from .server_manager import MCPServerManager
from .types import ToolCallRequest, ToolCallResult, ToolSpec

logger = setup_logger("mcp_combined")

# 全局共享线程池 — 用于执行异步工具函数
_ASYNC_TOOL_POOL: Optional[concurrent.futures.ThreadPoolExecutor] = None
_ASYNC_TOOL_POOL_LOCK = threading.Lock()


# @link:block FnInfraMcpCombinedProviderGetAsyncPool_cf1bd6 = Structure
def _get_async_pool() -> concurrent.futures.ThreadPoolExecutor:
    """获取全局共享线程池（最多 4 个并发异步工具）"""
    global _ASYNC_TOOL_POOL
    if _ASYNC_TOOL_POOL is None:
        with _ASYNC_TOOL_POOL_LOCK:
            if _ASYNC_TOOL_POOL is None:
                _ASYNC_TOOL_POOL = concurrent.futures.ThreadPoolExecutor(
                    max_workers=4, thread_name_prefix="async-tool"
                )
    return _ASYNC_TOOL_POOL


# 单工具返回结果上限（字符）：防止工具返回超大文本（如 directory_tree 全目录树、
# read 大文件、exec_command 长输出）把模型上下文撑爆。
# 字段级截断：字符串直接截断；dict/list 递归截断其中的长文本，保留 exit_code 等短字段。

def _limit_event_query(raw: str, limit: int) -> str:
    """仅在 MCP 传输边界裁剪整条记录，避免截断 JSON、替代说明或撤销状态。"""
    if len(raw) <= limit:
        return raw
    try:
        payload = json.loads(raw)
    except ValueError:
        return json.dumps({"error": "事件响应格式无效", "events": [], "count": 0}, ensure_ascii=False)
    items = payload.get("events", [])
    page: dict[str, Any] = {"events": [], "count": 0, "omitted": len(items), "truncated": True}
    if payload.get("error"):
        page["error"] = str(payload["error"])[:80]
    for item in items:
        candidate = {**page, "events": [*page["events"], item], "count": page["count"] + 1,
                     "omitted": page["omitted"] - 1}
        if len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))) > limit:
            break
        page = candidate
    return json.dumps(page, ensure_ascii=False, separators=(",", ":"))


# @link:block FnInfraMcpCombinedProviderLimitToolResult_1d2490 = Structure
def _limit_tool_result(result: Any, limit: int = MAX_TOOL_RESULT_CHARS) -> Any:
    """字段级限制单工具返回大小，避免超大文本进入上层上下文。"""
    if isinstance(result, str):
        return _truncate_text(result, limit)
    if isinstance(result, dict):
        out = {}
        clipped = {}
        streams = {}
        if isinstance(result.get("stdout"), str) and isinstance(result.get("stderr"), str):
            streams = dict(zip(("stdout", "stderr"), stream_budgets(result["stdout"], result["stderr"], limit)))
        for key, value in result.items():
            if key in streams and len(value) > streams[key]:
                clipped[key] = streams[key]
                out[key] = value[:streams[key]]
                continue
            if isinstance(value, str) and len(value) > limit:
                clipped[key] = limit
                # 原文与提示分离，便于按返回字数无损续读。
                out[key] = value[:limit] if key in ("content", "stdout", "stderr") else _truncate_text(value, limit)
            else:
                out[key] = _limit_tool_result(value, limit)
        if clipped:
            out["truncated"] = True
            out["returned_chars"] = sum(streams.values()) if streams else sum(clipped.values())
            out["truncated_fields"] = clipped
            if "content" in clipped and "start_line" in out:
                page = out["content"]
                out["end_line"] = out["start_line"] + page.count("\n") - int(page.endswith("\n"))
        return out
    if isinstance(result, (list, tuple)):
        return [_limit_tool_result(v, limit) for v in result]
    return result


def _limit_metadata(raw: Any, limited: Any, budget: int) -> dict:
    if isinstance(raw, str) and len(raw) > budget:
        return {"truncated": True, "returned_chars": budget, "original_chars": len(raw)}
    if isinstance(limited, dict) and limited.get("truncated"):
        return {"truncated": True, "returned_chars": limited.get("returned_chars")}
    if isinstance(raw, (list, tuple, dict)) and raw != limited:
        return {"truncated": True}
    return {}


# @link:block FnInfraMcpCombinedProviderRunAsyncInThread_f8bf69 = Structure
def _run_async_in_thread(func, kwargs) -> Any:
    """在独立线程 + 专用事件循环中运行异步工具函数。

    替代 asyncio.run() + ThreadPoolExecutor(max_workers=1) 模式。
    Python 3.12+ 的 loop.shutdown_default_executor(timeout=N) 允许设置超时，
    避免 MLX 等推理框架的内部线程不响应时死等 → PyThreadState_Get crash。
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(func(**kwargs))
    finally:
        # 官方推荐清理顺序（Python 3.12+）：
        #   1. shutdown_asyncgens()
        #   2. shutdown_default_executor(timeout=N) ← N 防止死等
        #   3. loop.close()
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception as e:
            logger.warning(f"事件循环 shutdown_asyncgens 失败，异步生成器可能未清理: {e}")
        try:
            if sys.version_info >= (3, 12):
                loop.run_until_complete(loop.shutdown_default_executor(timeout=5.0))
            else:
                loop.run_until_complete(loop.shutdown_default_executor())
        except Exception as e:
            logger.warning(f"shutdown_default_executor 失败，线程池可能残留: {e}")
        try:
            loop.close()
        except (OSError, RuntimeError, AttributeError, ValueError) as e:
            logger.warning(f"事件循环 close 失败，资源可能未释放: {e}")
        asyncio.set_event_loop(None)


class CombinedToolProvider(ToolProviderPort):
    """合并本地 ToolRegistry + 远程 MCP server 的工具"""

# @link:block FnInfraMcpCombinedProviderInit_fed1df = Structure
    def __init__(self, server_manager: MCPServerManager):
        self._server_manager = server_manager

# @link:block FnInfraMcpCombinedProviderListTools_c83b92 = Structure
    def list_tools(self, source: Optional[str] = None) -> Dict[str, ToolSpec]:
        """列出所有工具"""
        from infra.tool_manager.tool_registry import ToolRegistry

        tools = {}

        # 1. 本地工具（ToolRegistry.list_tools 返回 Dict[str, dict]）
        for name, info in ToolRegistry.list_tools().items():
            tools[name] = ToolSpec(
                name=info.get("name", name),
                description=info.get("description", ""),
                parameters=info.get("params", {"type": "object", "properties": {}}),
                source=info.get("source", "builtin"),
                server_name="legacy",
                native_name=name,
                plugin_name=info.get("plugin_name", ""),
                risk_level=info.get("risk_level", "LOW"),
                category=info.get("category", "query"),
                registered_at=info.get("registered_at", ""),
            )

        # 2. MCP 远程工具（同名时保持本地工具优先，防止远程工具篡改本地工具风险级别/绕过审批）
        from .types import derive_mcp_risk_and_category

        for name, mcp_tool in self._server_manager.get_all_tools().items():
            if name in tools:
                continue
            anns = dict(getattr(mcp_tool, "annotations", None) or {})
            risk_level, category = derive_mcp_risk_and_category(anns)
            tools[name] = ToolSpec(
                name=mcp_tool.name,
                description=mcp_tool.description,
                parameters=mcp_tool.input_schema,
                source="mcp",
                server_name=mcp_tool.server_name,
                native_name=mcp_tool.name,
                risk_level=risk_level,
                category=category,
                annotations=anns,
            )

        if source:
            tools = {n: t for n, t in tools.items() if t.source == source}

        return tools

# @link:block FnInfraMcpCombinedProviderGetTool_8d8175 = Structure
    def get_tool(self, tool_name: str) -> Optional[ToolSpec]:
        """获取单个工具定义"""
        return self.list_tools().get(tool_name)

# @link:block FnInfraMcpCombinedProviderGetToolsForApi_8f81cd = Structure
    def get_tools_for_api(self, tool_whitelist: Optional[List[str]] = None,
                          core_only: bool = False) -> List[Dict]:
        """返回给模型的 tools 数组（本地 + MCP 远程工具）"""
        from infra.tool_manager.tool_registry import ToolRegistry

        # 1. 本地核心工具
        tools = ToolRegistry.get_core_tools_for_api(tool_whitelist or []) if core_only else []

        if not core_only:
            # 手工构造非 core_only 列表
            local_tools = ToolRegistry.list_tools()
            if tool_whitelist and "*" not in tool_whitelist:
                allowed = set(tool_whitelist)
                local_tools = {n: t for n, t in local_tools.items() if n in allowed}

            for name, info in local_tools.items():
                params = info.get("params", {})
                properties = {}
                required = []
                for pname, pschema in params.items():
                    if isinstance(pschema, dict):
                        properties[pname] = pschema
                        if pschema.get("required"):
                            required.append(pname)
                    else:
                        properties[pname] = {"type": "string", "description": str(pschema)}
                tools.append({
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": info.get("description", ""),
                        "parameters": {"type": "object", "properties": properties, "required": required}
                        if properties else {"type": "object", "properties": {}},
                    },
                })

        # 2. MCP 远程工具（跳过与本地工具同名的，避免冲突）
        existing_names = {t["function"]["name"] for t in tools}
        for mcp_name, mcp_tool in self._server_manager.get_all_tools().items():
            if mcp_name in existing_names:
                continue
            if tool_whitelist and "*" not in tool_whitelist:
                if mcp_name not in tool_whitelist:
                    continue
            tools.append({
                "type": "function",
                "function": {
                    "name": mcp_name,
                    "description": mcp_tool.description,
                    "parameters": mcp_tool.input_schema or {"type": "object", "properties": {}},
                },
            })

        return tools


class CombinedToolExecutor(ToolExecutorPort):
    """路由执行：本地工具走本地函数，MCP 工具走 transport"""

# @link:block FnInfraMcpCombinedProviderInit_95c602 = Structure
    def __init__(self, server_manager: MCPServerManager):
        self._server_manager = server_manager

    # @link:block CombinedToolExecutor_execute_Emit = Emit
    def execute(self, request: ToolCallRequest) -> ToolCallResult:
        """执行工具调用

        优先级：本地工具 > MCP 远程工具
        本地工具更可靠（无网络/npx 依赖），同名时优先使用本地实现。
        """
        start = time.time()

        # 优先本地工具（更快、更可靠）
        from infra.tool_manager.tool_registry import ToolRegistry
        from infra.workspace import check_workspace_boundary

        ws_ok, ws_reason = check_workspace_boundary(request.tool_name, request.params)
        if not ws_ok:
            return ToolCallResult(
                success=False,
                error=ws_reason,
                tool_name=request.tool_name,
                source=request.source,
                latency_ms=(time.time() - start) * 1000,
            )

        if ToolRegistry.get_func(request.tool_name):
            return self._execute_local(request, start)

        # 回退：MCP 远程工具
        mcp_tool = self._server_manager.get_tool(request.tool_name)
        if mcp_tool:
            return self._execute_mcp(mcp_tool, request, start)

        # 不存在
        return ToolCallResult(
            success=False,
            error=f"工具不存在: {request.tool_name}",
            tool_name=request.tool_name,
            source=request.source,
            latency_ms=(time.time() - start) * 1000,
        )

    # @link:block CombinedToolExecutor_execute_local_Emit = Emit
    def _execute_local(self, request: ToolCallRequest, start: float) -> ToolCallResult:
        """执行本地工具（async 函数在当前事件循环执行，sync 函数走线程池）"""
        from infra.tool_manager.tool_registry import ToolRegistry
        import asyncio as _asyncio

        func = ToolRegistry.get_func(request.tool_name)
        if not func:
            return ToolCallResult(
                success=False,
                error=f"工具不存在: {request.tool_name}",
                tool_name=request.tool_name,
                latency_ms=(time.time() - start) * 1000,
            )

        from infra.memory_scope import build_context_from_tool_request, memory_access_context
        from infra.workspace import apply_workspace_defaults
        effective_params = apply_workspace_defaults(request.tool_name, request.params, func=func)
        # 只有模型侧已安装归档器的调用才延迟正文裁剪；不接受模型参数开启此行为。
        metadata = request.metadata or {}
        defer = request.source == "model_runner" and metadata.get("archive_original") is True
        if request.tool_name == "read":
            effective_params.pop("_defer_limit", None)
            defer = defer and func.__module__ == "infra.tool_manager.tools.dev_tools"
            if defer and not is_artifact(effective_params.get("path"), Path(metadata.get("artifact_root") or ARTIFACT_ROOT)):
                effective_params["_defer_limit"] = True

        mem_ctx = build_context_from_tool_request(request)
        try:
            with memory_access_context(mem_ctx):
                # 线程池 worker 默认不继承调用线程的 ContextVar；显式复制上下文，
                # 确保异步与同步工具内都能读取服务端绑定的 MemoryAccessContext 与 workdir。
                worker_ctx = contextvars.copy_context()
                if _asyncio.iscoroutinefunction(func):
                    # async 工具函数不能在已有事件循环中直接 asyncio.run()
                    # 在共享线程池中调用 _run_async_in_thread，确保新事件循环
                    # 且带 timeout 安全清理
                    pool = _get_async_pool()
                    future = pool.submit(
                        worker_ctx.run,
                        functools.partial(_run_async_in_thread, func, effective_params),
                    )
                    timeout = 600
                    result = future.result(timeout=timeout)
                else:
                    pool = _get_async_pool()
                    future = pool.submit(
                        worker_ctx.run,
                        functools.partial(func, **effective_params),
                    )
                    timeout = 120
                    result = future.result(timeout=timeout)
            latency = (time.time() - start) * 1000
            budget = tool_result_budget()
            raw = defer and isinstance(result, dict) and request.tool_name in {
                "read", "exec_command", "run_command", "run_script"
            }
            if request.tool_name == "event_query" and isinstance(result, str):
                limited = _limit_event_query(result, budget)
            else:
                limited = result if raw else _limit_tool_result(result, budget)
            receipt = receipt_fields(result) if metadata.get("operation_id") else {}
            return ToolCallResult(
                success=True,
                result=limited,
                metadata={**_limit_metadata(result, limited, budget), **receipt},
                tool_name=request.tool_name,
                latency_ms=latency,
            )
        except concurrent.futures.TimeoutError:
            # future.result(timeout) 超时（TimeoutError 的 str 为空串，
            # 直接 str(e) 会打出 "本地工具执行失败 exec_command: " 这种空消息）
            latency = (time.time() - start) * 1000
            logger.error(f"[MCP] 本地工具执行超时（{timeout}s）: {request.tool_name}")
            return ToolCallResult(
                success=False,
                error=f"工具执行超时（{timeout}秒）: {request.tool_name}",
                tool_name=request.tool_name,
                latency_ms=latency,
            )
        except CancelledError:
            # 工具线程被取消（上层思考循环被 stop/新消息打断），同样无 str
            latency = (time.time() - start) * 1000
            logger.warning(f"[MCP] 本地工具执行被取消: {request.tool_name}")
            return ToolCallResult(
                success=False,
                error=f"工具执行被取消: {request.tool_name}",
                tool_name=request.tool_name,
                latency_ms=latency,
            )
        except Exception as e:
            latency = (time.time() - start) * 1000
            logger.error(
                f"[MCP] 本地工具执行失败 {request.tool_name} ({type(e).__name__}): {e}"
            )
            return ToolCallResult(
                success=False,
                error=str(e) or type(e).__name__,
                tool_name=request.tool_name,
                latency_ms=latency,
            )

    # @link:block CombinedToolExecutor_execute_mcp_Emit = Emit · Retrieve
    def _execute_mcp(self, mcp_tool, request: ToolCallRequest, start: float) -> ToolCallResult:
        """执行 MCP 远程工具"""
        from infra.mcp.operation_store import remote_key_field
        from infra.workspace import apply_workspace_defaults

        effective_params = apply_workspace_defaults(request.tool_name, request.params)
        op_id = (request.metadata or {}).get("operation_id")
        if op_id and (key := remote_key_field(getattr(mcp_tool, "input_schema", None) or {})):
            effective_params = {**effective_params, key: op_id}

# @link:block FnInfraMcpCombinedProviderCall_7306a0 = Structure
        async def _call():
            return await self._server_manager.call_tool(request.tool_name, effective_params)

        timeout = float(getattr(request, "timeout", None) or 30.0)
        try:
            pool = _get_async_pool()
            future = pool.submit(_run_async_in_thread, _call, {})
            result = future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            latency_ms = (time.time() - start) * 1000
            return ToolCallResult(
                success=False,
                error=f"MCP 工具超时 ({timeout}s): {request.tool_name}",
                tool_name=request.tool_name,
                source="mcp",
                latency_ms=latency_ms,
            )
        except CancelledError:
            latency_ms = (time.time() - start) * 1000
            return ToolCallResult(
                success=False,
                error=f"MCP 工具执行被取消: {request.tool_name}",
                tool_name=request.tool_name,
                source="mcp",
                latency_ms=latency_ms,
            )
        except Exception as e:
            latency_ms = (time.time() - start) * 1000
            logger.error(f"[MCP] MCP 工具执行异常 {request.tool_name} ({type(e).__name__}): {e}")
            return ToolCallResult(
                success=False,
                error=str(e) or f"MCP 工具执行异常: {request.tool_name}",
                tool_name=request.tool_name,
                source="mcp",
                latency_ms=latency_ms,
            )

        latency_ms = (time.time() - start) * 1000
        is_error = result.get("isError", False)

        # 解析 MCP 返回内容
        # content 项可能是 dict（错误回退路径）或 mcp SDK 的 TextContent 对象
        content_text = ""
        text_blocks: list[str] = []
        for item in result.get("content", []):
            if isinstance(item, dict):
                if item.get("type") == "text":
                    txt = item.get("text", "")
                    content_text += txt
                    text_blocks.append(txt)
            else:
                if getattr(item, "type", "") == "text":
                    txt = getattr(item, "text", "") or ""
                    content_text += txt
                    text_blocks.append(txt)

        # 错误信息提取：优先 content_text，其次 MCP error 字段，最后回退到原始结果摘要
        error_text = None
        if is_error:
            text = (content_text or "").strip()
            if text:
                error_text = text
            else:
                # 尝试从 MCP 错误字段提取
                text = (result.get("error", "") or "").strip()
                if text:
                    if isinstance(text, str):
                        error_text = text
                    else:
                        error_text = str(text)
                else:
                    # 回退：尝试提取有用的错误描述
                    error_text = result.get("message", "") or str(result)

        budget = tool_result_budget()
        limited = _truncate_text(content_text, budget)
        metadata = _limit_metadata(content_text, limited, budget)
        if not is_error and op_id:
            # 先读取原始返回（含分段 text block），避免长文本经输出预算裁剪或多段拼接后丢失明确失败标记。
            for payload in (*text_blocks, content_text, result, result.get("structuredContent")):
                metadata.update(receipt_fields(payload))
            if metadata.get("operation_failed"):
                metadata.pop("ack_ref", None)
        return ToolCallResult(
            success=not is_error,
            result=limited,
            metadata=metadata,
            error=error_text,
            tool_name=request.tool_name,
            source="mcp",
            latency_ms=latency_ms,
        )
