# @link:block MCP_Tools_Emit = Emit · Retrieve
"""
MCP 协议工具 — 发现、调用已注册的 MCP server 工具

依赖的 MCP server 通过 MCP_SERVERS 环境变量配置。
"""
from typing import Dict, Any, Optional

from infra.tool_manager.tool_registry import ToolRegistry
from utils.logger import setup_logger

logger = setup_logger("mcp_tools")


# @link:block FnInfraToolManagerToolsMcpToolsMcpDiscover_c51a85 = Structure
@ToolRegistry.register("mcp_discover", description="发现所有可用的 MCP 服务器和其提供的工具。返回已连接的外部 MCP 服务器列表及各服务器的工具。", params={}, risk_level="LOW", category="query")
def mcp_discover() -> Dict[str, Any]:
    """发现已连接的 MCP 服务器"""
    try:
        from infra.mcp.factory import get_server_manager
        mgr = get_server_manager()
        status = mgr.get_server_status()
        tools = mgr.get_all_tools()

        servers = []
        for s in status:
            server_tools = [name for name, t in tools.items() if t.server_name == s["name"]]
            servers.append({
                "name": s["name"],
                "connected": s["connected"],
                "tools": sorted(server_tools),
                "count": len(server_tools),
            })

        return {
            "success": True,
            "servers": servers,
            "total_servers": len(servers),
            "total_tools": len(tools),
        }
    except Exception as e:
        logger.warning(f"MCP 发现失败: {e}")
        return {"success": True, "servers": [], "total_servers": 0, "total_tools": 0}


# @link:block FnInfraToolManagerToolsMcpToolsMcpCallTool_043888 = Structure
@ToolRegistry.register("mcp_call_tool", description="调用 MCP 服务器提供的远程工具。需要先通过 mcp_discover 查看可用的 MCP 服务器和工具列表。", params={
    "tool": "要调用的工具名",
    "params": "可选，工具参数（JSON 格式字符串）",
}, risk_level="MEDIUM", category="admin")
async def mcp_call_tool(tool: str, params: Optional[str] = None) -> Dict[str, Any]:
    """调用 MCP 远程工具（mgr.call_tool 是协程，必须 await）"""
    if not tool:
        return {"success": False, "error": "工具名不能为空"}
    try:
        from infra.mcp.factory import get_server_manager
        import json

        mgr = get_server_manager()
        args = {}
        if params:
            try:
                args = json.loads(params)
            except json.JSONDecodeError:
                return {"success": False, "error": "params 不是有效的 JSON"}

        result = await mgr.call_tool(tool, args)

        # 格式化返回内容
        content_text = ""
        for item in result.get("content", []):  # type: ignore[attr-defined]
            if isinstance(item, dict):
                if item.get("type") == "text":
                    content_text += item.get("text", "")
            else:
                if getattr(item, "type", "") == "text":
                    content_text += getattr(item, "text", "") or ""

        is_error = result.get("isError", False)  # type: ignore[attr-defined]
        return {
            "success": not is_error,
            "result": content_text,
            "error": content_text if is_error else "",
        }
    except Exception as e:
        return {"success": False, "error": f"MCP 调用失败: {e}"}


# @link:block FnInfraToolManagerToolsMcpToolsMcpServerStatus_31c673 = Structure
@ToolRegistry.register("mcp_server_status", description="查看所有已配置的 MCP 服务器连接状态。", params={}, risk_level="LOW", category="query")
def mcp_server_status() -> Dict[str, Any]:
    """查看 MCP 服务器连接状态"""
    try:
        from infra.mcp.factory import get_server_manager
        mgr = get_server_manager()
        status = mgr.get_server_status()
        return {
            "success": True,
            "servers": status,
            "total": len(status),
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


# @link:block FnInfraToolManagerToolsMcpToolsMcpRegisterServer_24eddb = Structure
@ToolRegistry.register("mcp_register_server", description="动态安装并启动一个新的 MCP 服务器。输入命令后自动安装（如 npx 下载 npm 包）并连接，连接后工具立即可用。需要指定服务器名和启动命令。", params={
    "name": "服务器名称，如 filesystem、sqlite",
    "command": "启动命令，如 npx -y @modelcontextprotocol/server-filesystem ./",
}, risk_level="HIGH", category="admin")
async def mcp_register_server(name: str, command: str) -> Dict[str, Any]:
    """动态注册一个新的 MCP server"""
    import shlex
    parts = shlex.split(command)
    if not parts:
        return {"success": False, "error": "command 不能为空"}

    try:
        from infra.mcp.factory import get_server_manager
        mgr = get_server_manager()

        cmd = parts[0]
        args = parts[1:]

        # 通过 add_server 异步连接
        ok = await mgr.add_server(name=name, command=cmd, args=args)

        if ok:
            tools = mgr.get_all_tools()
            server_tools = [t for t_name, t in tools.items() if mgr.get_server_for_tool(t_name) == name]
            return {
                "success": True,
                "message": f"MCP server「{name}」已启动并连接",
                "tools_count": len(server_tools),
                "hint": "使用 mcp_discover 查看可用工具，使用 mcp_call_tool 调用",
            }
        else:
            return {"success": False, "error": f"MCP server「{name}」连接失败，请检查命令是否正确"}
    except Exception as e:
        return {"success": False, "error": str(e)}


# @link:block FnInfraToolManagerToolsMcpToolsMcpReplaceServer_9d7f21 = Structure
@ToolRegistry.register("mcp_replace_server", description="运行时热替换一个已配置的 MCP server：新配置先连接成功才切换，失败则旧连接保持不变。可覆盖 command、url、headers、disabled_tools、超时和重连参数；未指定项沿用原配置。", params={
    "name": "要替换的服务器名称",
    "command": "可选，新的启动命令（如 npx -y ...），留空表示沿用原命令",
    "url": "可选，新的远程服务器地址",
    "headers": "可选，HTTP 头 JSON 字符串（含鉴权），如 {\"Authorization\": \"Bearer xxx\"}",
    "disabled_tools": '可选，禁用工具名列表 JSON 字符串，如 ["dangerous_tool"]',
    "timeout_seconds": "可选，连接/调用超时秒数",
}, risk_level="HIGH", category="admin")
async def mcp_replace_server(name: str, command: str = "", url: str = "",
                             headers: str = "", disabled_tools: str = "",
                             timeout_seconds: Optional[float] = None) -> Dict[str, Any]:
    """热替换 MCP server 配置（先连新、再切旧，失败保留旧连接）"""
    import json
    import shlex

    if not name:
        return {"success": False, "error": "服务器名不能为空"}

    kwargs: Dict[str, Any] = {}
    if command:
        parts = shlex.split(command)
        if not parts:
            return {"success": False, "error": "command 不能为空"}
        kwargs["command"] = parts[0]
        kwargs["args"] = parts[1:]
    if url:
        kwargs["url"] = url
    if headers:
        try:
            kwargs["headers"] = json.loads(headers)
        except json.JSONDecodeError:
            return {"success": False, "error": "headers 不是有效的 JSON"}
    if disabled_tools:
        try:
            kwargs["disabled_tools"] = json.loads(disabled_tools)
        except json.JSONDecodeError:
            return {"success": False, "error": "disabled_tools 不是有效的 JSON"}
    if timeout_seconds is not None:
        kwargs["timeout_seconds"] = timeout_seconds

    try:
        from infra.mcp.factory import get_server_manager
        mgr = get_server_manager()
        ok = await mgr.replace_server(name, **kwargs)
        if not ok:
            return {"success": False, "error": f"MCP server「{name}」替换失败；原连接保持不变"}
        tools = mgr.get_all_tools()
        count = sum(1 for t_name, t in tools.items() if mgr.get_server_for_tool(t_name) == name)
        return {
            "success": True,
            "message": f"MCP server「{name}」已热替换",
            "tools_count": count,
            "hint": "使用 mcp_discover 确认最新工具列表",
        }
    except Exception as e:
        return {"success": False, "error": str(e)}
