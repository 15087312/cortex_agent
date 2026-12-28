"""MCP server configuration registry.

This module is intentionally lightweight for the first migration step. It owns
server config parsing/lifecycle metadata, while concrete MCP transport adapters
can be added behind the same interface later.
"""
from __future__ import annotations

from dataclasses import replace as _replace_dataclass
import json
import os
import sys
from typing import Any, Dict, List, Optional

from utils.logger import setup_logger

from .types import MCPServerConfig

logger = setup_logger("mcp_server_registry")


# @link:block FnInfraMcpServerRegistryParseMcpServers_8cfc0f = Structure
def parse_mcp_servers(raw: str) -> List[MCPServerConfig]:
    """Parse MCP server config from JSON string.

    Expected shape:
    {
      "filesystem": {"command": "npx", "args": ["..."], "enabled": true}
    }
    """
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.warning(f"MCP_SERVERS JSON 解析失败: {e}")
        return []

    if not isinstance(data, dict):
        logger.warning("MCP_SERVERS JSON 顶层不是对象，已忽略")
        return []

    servers = []
    for name, cfg in data.items():
        if not isinstance(cfg, dict):
            continue

        args = list(cfg.get("args", []) or [])
        headers = dict(cfg.get("headers", {}) or {})
        disabled_tools = list(cfg.get("disabled_tools", cfg.get("disabledTools", [])) or [])

        config = MCPServerConfig(
            name=name,
            command=str(cfg.get("command", "") or ""),
            args=args,
            env=dict(cfg.get("env", {}) or {}),
            enabled=bool(cfg.get("enabled", True)),
            timeout_seconds=float(cfg.get("timeout_seconds", 30.0)),
            reconnect=bool(cfg.get("reconnect", False)),
            reconnect_interval=float(cfg.get("reconnect_interval", 5.0)),
            reconnect_max_retries=int(cfg.get("reconnect_max_retries", 5)),
            reconnect_base_delay=float(cfg.get("reconnect_base_delay", 0.5)),
            transport=str(cfg.get("transport", "stdio") or "stdio"),
            url=str(cfg.get("url", "") or ""),
            headers=headers,
            disabled_tools=disabled_tools,
        )

        # 对 python 类本地脚本，将 args 中的相对路径转为绝对路径
        _resolved = _resolve_mcp_script_path(config)
        if _resolved is not None:
            config = _resolved

        servers.append(config)
    return servers


# @link:block FnInfraMcpServerRegistryResolveMcpScriptPath_78c46e = Structure
def _resolve_mcp_script_path(config: MCPServerConfig) -> Optional[MCPServerConfig]:
    """将 MCP server args 中的相对脚本路径解析为项目根目录的绝对路径，
    并将通用 python/python3 命令解析为当前运行环境的 sys.executable。

    screen_monitor_server.py / screen_diff_server.py 等脚本使用相对于
    项目根目录的路径（如 infra/mcp/servers/xxx.py）。MCP 子进程的 CWD
    可能不在项目根目录，导致 FileNotFoundError；使用系统 python3 则可能
    缺少当前虚拟环境依赖（如 pydantic_settings）。
    """
    if not config.args or not config.args[0]:
        return None

    arg0 = config.args[0]
    resolved_path: Optional[str] = None
    if os.path.isabs(arg0):
        if os.path.isfile(arg0):
            resolved_path = arg0
    else:
        _candidates = [
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),  # repo root
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),  # infra/mcp/..
            os.getcwd(),
        ]
        for _cwd in _candidates:
            _abs = os.path.join(_cwd, arg0)
            if os.path.isfile(_abs):
                resolved_path = _abs
                break

    if not resolved_path:
        return None

    updates: Dict[str, Any] = {}
    if resolved_path != arg0:
        updates["args"] = [resolved_path] + list(config.args[1:])
    if config.command in ("python", "python3") and resolved_path.endswith(".py") and sys.executable:
        updates["command"] = sys.executable

    return _replace_dataclass(config, **updates) if updates else None
