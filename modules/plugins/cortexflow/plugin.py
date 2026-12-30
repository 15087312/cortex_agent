"""CortexFlow 插件封装 — 遵循 modules.shared.plugin_api 的 Cordis 风格可撤销契约。

启动时挂载全部 15 个 ``cortexflow_*`` 工具并启动进程内引擎；
卸载时 LIFO 撤销全部工具绑定并关闭引擎 HTTP/SQLite 资源。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, ClassVar, Dict, List, Optional

from modules.plugins.cortexflow.runtime import InProcessCortexFlowRuntime
from modules.plugins.cortexflow.tools import (
    CORTEXFLOW_TOOL_NAMES,
    _PLUGIN_TAGS,
    build_cortexflow_tools,
)
from modules.shared.plugin_api import Ctx, Plugin, install, unmount


class CortexFlowPlugin(Plugin):
    """内置 CortexFlow DAG 工作流引擎插件。"""

    name: ClassVar[str] = "cortexflow"
    version: ClassVar[str] = "0.1.0"
    description: ClassVar[str] = (
        "内置进程内 DAG 工作流编排引擎（原外部 CortexFlow 服务）。"
        "启动后为模型提供 15 个 cortexflow_* 工作流创建、校验、运行、挂起恢复与回滚工具。"
    )

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        examples_dir: Path | str | None = None,
        sync_host_model: bool = True,
    ) -> None:
        self._db_path = db_path
        self._examples_dir = examples_dir
        self._sync_host_model = sync_host_model

    def apply(self, ctx: Ctx) -> None:
        runtime = InProcessCortexFlowRuntime(
            db_path=self._db_path,
            examples_dir=self._examples_dir,
            sync_host_model=self._sync_host_model,
        )
        # 先压入 runtime.close，LIFO 卸载时先撤销全部工具再关闭引擎资源。
        ctx.effect(runtime.close)
        ctx.provide("cortexflow_runtime", runtime)

        for spec in build_cortexflow_tools(runtime):
            ctx.provide_tool(
                spec.name,
                spec.func,
                description=spec.description,
                params=spec.params,
                risk_level=spec.risk_level,
                category=spec.category,
                tags=list(_PLUGIN_TAGS),
                core=spec.core,
            )


_active_ctx: Optional[Ctx] = None
_active_lock = asyncio.Lock()


def is_cortexflow_plugin_running() -> bool:
    return _active_ctx is not None and not _active_ctx.closed


def get_cortexflow_plugin_status() -> Dict[str, Any]:
    running = is_cortexflow_plugin_running()
    runtime: Optional[InProcessCortexFlowRuntime] = None
    if running and _active_ctx is not None:
        runtime = _active_ctx.get("cortexflow_runtime", None)
    tools: List[str] = sorted(CORTEXFLOW_TOOL_NAMES) if running else []
    return {
        "name": CortexFlowPlugin.name,
        "version": CortexFlowPlugin.version,
        "description": CortexFlowPlugin.description,
        "running": running,
        "scope": _active_ctx.path if (running and _active_ctx is not None) else "",
        "tools": tools,
        "tool_count": len(tools),
        "db_path": str(runtime.db_path) if runtime is not None else "",
        "examples_count": len(runtime.list_examples().get("examples", [])) if runtime is not None else 0,
    }


async def start_cortexflow_plugin(
    *,
    db_path: Path | str | None = None,
    examples_dir: Path | str | None = None,
    sync_host_model: bool = True,
    root: Optional[Ctx] = None,
) -> Dict[str, Any]:
    """幂等启动 CortexFlow 内置插件，向模型暴露 15 个 cortexflow_* 工具。"""
    global _active_ctx
    async with _active_lock:
        if _active_ctx is not None and not _active_ctx.closed:
            return get_cortexflow_plugin_status()
        plugin = CortexFlowPlugin(
            db_path=db_path,
            examples_dir=examples_dir,
            sync_host_model=sync_host_model,
        )
        _active_ctx = await install(plugin, root=root)
        return get_cortexflow_plugin_status()


async def stop_cortexflow_plugin() -> Dict[str, Any]:
    """幂等停止 CortexFlow 内置插件，撤销工具绑定并释放引擎资源。"""
    global _active_ctx
    async with _active_lock:
        ctx = _active_ctx
        _active_ctx = None
        if ctx is not None and not ctx.closed:
            await unmount(ctx)
        return get_cortexflow_plugin_status()
