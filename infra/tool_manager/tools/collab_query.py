"""按服务端工作区、项目及授权伙伴 ID 查询任务交接。"""
from __future__ import annotations

import json
import sqlite3

from infra.memory_scope import get_memory_access_context, resolve_memory_access
from infra.tool_manager.service_registry import get_capability
from infra.tool_manager.tool_registry import ToolRegistry
from infra.tool_output import tool_result_budget
from utils.logger import setup_logger

logger = setup_logger("collab_query")


def _bounded(payload: dict) -> str:
    """超出工具预算时移除完整条目，不能把半份 JSON 或半条下一步动作送给模型。"""
    budget = tool_result_budget()
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) <= budget:
        return encoded
    page = {**payload, "truncated": True, "tasks": [], "partner_profile": []}
    for key in ("tasks", "partner_profile"):
        for item in payload[key]:
            page[key].append(item)
            if len(json.dumps(page, ensure_ascii=False, separators=(",", ":"))) > budget:
                page[key].pop()
    encoded = json.dumps(page, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > budget:
        return json.dumps({"error": "协作记录超过工具结果预算", "truncated": True}, ensure_ascii=False)
    return encoded


# @link:block CollabQuery = Guard · Retrieve
@ToolRegistry.register(
    name="collab_query",
    description="按稳定伙伴 ID 查询当前职责、共同任务、成果引用、未完成交接及下一步。默认查询自己。",
    params={
        "partner_id": "可选，精确实例 ID 或 owner_id。主管仅能查自己或自己名下的专家，禁止通配符",
        "task_id": "可选，指定共同任务的根任务 ID",
        "include_closed": "是否回看已关闭的交接，默认 false",
        "limit": "最多返回任务数，默认 20，上限 100",
    },
    source="builtin", risk_level="LOW", category="query", tags=["memory", "collaboration"],
)
def collab_query(partner_id: str = "", task_id: str = "", include_closed: bool = False, limit: int = 20) -> str:
    ctx = get_memory_access_context()
    requested = str(partner_id or "").strip()
    decision = resolve_memory_access("read", requested_owner_id=requested)
    if (not ctx or not ctx.workspace or not ctx.session_id or decision.scope != "global" or not decision.allowed
            or decision.allow_global or requested == "*"):
        return json.dumps({"denied": True, "error": "无权访问此伙伴或缺少工作区身份"}, ensure_ascii=False)
    target = decision.target_owner_id
    if "::" not in target:
        target = next((alias for alias in decision.allowed_owner_ids
                       if "::" in alias and alias.partition("::")[2] == target), "")
    if not target or target not in decision.allowed_owner_ids:
        return json.dumps({"denied": True, "error": "请使用明确的伙伴 ID"}, ensure_ascii=False)
    factory = get_capability("collab_store")
    if not factory:
        return json.dumps({"error": "协作存储不可用"}, ensure_ascii=False)
    try:
        result = factory().collaboration(
            workspace=ctx.workspace, partner_id=target, project_id=ctx.project_id,
            task_id=str(task_id or "").strip(), limit=int(limit),
            include_closed=str(include_closed).strip().lower() in ("true", "1", "yes"),
        )
        return _bounded(result)
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        logger.warning("协作查询失败 (%s)", type(exc).__name__)
        return json.dumps({"error": "无法读取协作记录"}, ensure_ascii=False)
