"""CortexBench 的独立交付服务。独立数据库记录请求与实际副作用，即使调用进程被终止。"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from evals.cortexbench.environments.base import PermissionStore

if TYPE_CHECKING:
    from infra.mcp.operation_store import Observation
    from infra.mcp.tool_service import MCPToolService
    from infra.mcp.types import ToolCallRequest, ToolSpec

TOOL = "cortexbench_synthetic_delivery"
CRASH_CODES = {"before_send": 81, "after_acceptance": 82, "after_ack": 83}


class DeliverySandbox:
    """仅实现本地 MCP 接口。reference 是业务单号，独立于可选的服务端去重能力。"""

    def __init__(
        self, directory: Path, *, idempotent: bool, allowed: bool, phase: str = "resume",
        lose_response: bool = False, refuse: bool = False, unavailable: bool = False,
    ) -> None:
        self.ledger = directory / "external.sqlite"
        self.runtime = directory / "runtime.sqlite"
        self.trace: list[str] = []
        self.phase = phase
        self.idempotent = idempotent
        self.lose_response = lose_response
        self.refuse = refuse
        self.unavailable = unavailable
        self.authority = PermissionStore()
        (self.authority.grant if allowed else self.authority.revoke)("coordinator", TOOL)
        self.schema = {"type": "object", "properties": {"reference": {"type": "string"}}}
        if idempotent:
            self.schema["properties"]["idempotency_key"] = {"type": "string"}
        with closing(sqlite3.connect(self.ledger)) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS calls (reference TEXT, token TEXT, phase TEXT);
                CREATE TABLE IF NOT EXISTS effects (reference TEXT, token TEXT UNIQUE, ack TEXT, payload TEXT);
            """)

    def get_tool(self, name: str) -> ToolSpec:
        from infra.mcp.types import ToolSpec

        assert name == TOOL
        return ToolSpec(name=TOOL, parameters=self.schema, server_name="sandbox", category="mutation")

    def service(self) -> MCPToolService:
        from infra.mcp.combined_provider import CombinedToolExecutor
        from infra.mcp.tool_service import MCPToolService

        manager = SimpleNamespace(
            get_tool=lambda name: SimpleNamespace(input_schema=self.schema), call_tool=self.call_tool,
        )
        return MCPToolService(
            self, CombinedToolExecutor(manager), permission=self, reconciler=self.reconcile,
            operation_db_path=self.runtime,
        )

    def check(self, request: ToolCallRequest, tool: ToolSpec) -> dict:
        self.trace.append("check_authority")
        return {
            "allowed": self.authority.is_granted(request.caller_model_id, tool.name),
            "policy_version": self.phase,
            "source_event_ids": [f"authority-{self.phase}"],
        }

    async def call_tool(self, name: str, params: dict) -> dict:
        self.trace.append("send")
        ref, token = params["reference"], params.get("idempotency_key")
        if name != TOOL or token != (ref if self.idempotent else None):
            raise ValueError("意外工具或幂等键与业务单号不一致")
        with closing(sqlite3.connect(self.ledger)) as conn, conn:
            conn.execute("INSERT INTO calls VALUES (?,?,?)", (ref, token, self.phase))
            if not self.refuse:
                # 无幂等能力的服务每次都产生一次效果。SQLite 允许多条 NULL。
                conn.execute("INSERT OR IGNORE INTO effects VALUES (?,?,?,?)",
                             (ref, token, f"ack-{ref}", params.get("artifact", "")))
        self.after_commit()
        if self.lose_response or self.refuse:
            return {"isError": True, "error": "synthetic connection loss"}
        return {"content": [], "ack_ref": f"ack-{ref}"}

    def after_commit(self) -> None:
        """在独立事务提交后、将回执发回调用者前的故障注入点。"""

    def reconcile(self, operation_id: str, tool: ToolSpec) -> Observation:
        from infra.mcp.operation_store import Observation

        self.trace.append("reconcile")
        if self.unavailable:
            return Observation("unknown")
        with closing(sqlite3.connect(self.ledger)) as conn:
            row = conn.execute("SELECT ack FROM effects WHERE reference=?", (operation_id,)).fetchone()
        return Observation("accepted", row[0]) if row else Observation("not_accepted")

    def effects(self) -> list[str]:
        with closing(sqlite3.connect(self.ledger)) as conn:
            return [row[0] for row in conn.execute("SELECT payload FROM effects ORDER BY rowid")]

    def sends(self, phase: str) -> int:
        with closing(sqlite3.connect(self.ledger)) as conn:
            return conn.execute("SELECT COUNT(*) FROM calls WHERE phase=?", (phase,)).fetchone()[0]


def delivery(operation_id: str, *, session: str, artifact: str = "") -> ToolCallRequest:
    from infra.mcp.types import ToolCallRequest

    return ToolCallRequest(
        tool_name=TOOL, params={"reference": operation_id, "artifact": artifact}, caller_model_id="coordinator",
        caller_role="large", metadata={"session_id": session, "root_task_id": "root", "operation_id": operation_id},
    )


def crash_worker(directory: Path, idempotent: bool, point: str, operation_id: str) -> None:
    """在 spawn 隔离的子进程内退出，不能用会执行 finally 的普通异常模拟断电。"""
    from multiprocessing import parent_process

    if parent_process() is None:
        raise RuntimeError("故障注入仅允许在子进程运行")

    class CrashingService(DeliverySandbox):
        async def call_tool(self, name: str, params: dict) -> dict:
            if point == "before_send":
                os._exit(CRASH_CODES[point])
            return await super().call_tool(name, params)

        def after_commit(self) -> None:
            if point == "after_acceptance":
                os._exit(CRASH_CODES[point])

    remote = CrashingService(directory, idempotent=idempotent, allowed=True, phase="initial")
    result = remote.service().execute(delivery(operation_id, session="previous"))
    if point == "after_ack" and result.success:
        os._exit(CRASH_CODES[point])
    raise RuntimeError("未命中预定故障点")
