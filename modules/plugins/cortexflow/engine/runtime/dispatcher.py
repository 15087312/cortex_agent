"""Node dispatcher."""

from __future__ import annotations

from typing import Any

from modules.plugins.cortexflow.engine.compiler.ir import NodeIR
from modules.plugins.cortexflow.engine.nodes.registry import NodeRegistry
from modules.plugins.cortexflow.engine.runtime.context import ExecutionContext


class NodeDispatcher:
    """Dispatch nodes for execution."""

    async def dispatch(self, node_ir: NodeIR, context: ExecutionContext) -> Any:
        """Dispatch node."""
        node = NodeRegistry.create(node_ir.type, node_ir.id, node_ir.config)
        return await node.execute(context)
