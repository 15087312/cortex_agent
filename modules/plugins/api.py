"""内置插件启停 API — 让管理端/脚本按需启停 CortexFlow 等内置插件。"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict

from fastapi import APIRouter, Depends, HTTPException

from infra.auth import require_api_key
from modules.plugins.cortexflow import (
    get_cortexflow_plugin_status,
    start_cortexflow_plugin,
    stop_cortexflow_plugin,
)

router = APIRouter(
    prefix="/plugins/builtin",
    tags=["plugins"],
    dependencies=[Depends(require_api_key)],
)

_BUILTIN_PLUGINS: Dict[str, Dict[str, Callable[[], Any]]] = {
    "cortexflow": {
        "status": get_cortexflow_plugin_status,
        "start": start_cortexflow_plugin,
        "stop": stop_cortexflow_plugin,
    },
}

__all__ = ["router", "stop_all_builtin_plugins"]


async def stop_all_builtin_plugins() -> None:
    """lifespan 收尾时统一卸载全部运行中的内置插件。"""
    for entry in _BUILTIN_PLUGINS.values():
        stop_fn: Callable[[], Awaitable[Dict[str, Any]]] = entry["stop"]
        await stop_fn()


@router.get("")
async def list_builtin_plugins():
    """列出全部内置插件及其启停状态与工具清单。"""
    plugins = [entry["status"]() for entry in _BUILTIN_PLUGINS.values()]
    return {"success": True, "data": {"plugins": plugins, "count": len(plugins)}}


@router.get("/{name}")
async def get_builtin_plugin(name: str):
    """查询单个内置插件状态。"""
    entry = _BUILTIN_PLUGINS.get(name)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"未找到内置插件: {name}")
    return {"success": True, "data": entry["status"]()}


@router.post("/{name}/start")
async def start_builtin_plugin(name: str):
    """启动内置插件，挂载它提供的全部模型工具。"""
    entry = _BUILTIN_PLUGINS.get(name)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"未找到内置插件: {name}")
    status = await entry["start"]()
    return {"success": True, "data": status}


@router.post("/{name}/stop")
async def stop_builtin_plugin(name: str):
    """停止内置插件，撤销它提供的全部模型工具并释放资源。"""
    entry = _BUILTIN_PLUGINS.get(name)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"未找到内置插件: {name}")
    status = await entry["stop"]()
    return {"success": True, "data": status}
