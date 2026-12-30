"""CortexFlow 插件工具定义 — 通过 ctx.provide_tool 随插件启停挂载/卸载（不做 import 期自注册）。"""

from __future__ import annotations

import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from modules.plugins.cortexflow.runtime import (
    InProcessCortexFlowRuntime,
    parse_definition,
)

logger = logging.getLogger("cortexflow_plugin.tools")

_RUN_TIMEOUT = 300
_PLUGIN_TAGS = ["plugin", "cortexflow", "workflow"]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    func: Callable[..., Any]
    description: str
    params: Dict[str, Any]
    risk_level: str = "LOW"
    category: str = "query"
    core: bool = False


def _run_async(coro: Any) -> Any:
    """在同步工具入口中执行异步运行时方法：无 loop 直跑，有 loop 切线程跑。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _parse_json_object(raw: Any, field_name: str) -> tuple[Optional[Dict[str, Any]], str]:
    if not raw:
        return None, ""
    if isinstance(raw, dict):
        return raw, ""
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError) as exc:
            return None, f"{field_name} 不是合法 JSON：{exc}"
        if not isinstance(parsed, dict):
            return None, f"{field_name} 必须是 JSON 对象"
        return parsed, ""
    return None, f"{field_name} 必须是 JSON 对象或对象字符串"


def _parse_timeout(timeout: Optional[int]) -> int:
    if timeout is None or timeout == "":
        return _RUN_TIMEOUT
    try:
        value = int(timeout)
    except (TypeError, ValueError) as exc:
        logger.warning("timeout=%r 非法，使用默认值 %s: %s", timeout, _RUN_TIMEOUT, exc)
        return _RUN_TIMEOUT
    return max(value, 10)


def build_cortexflow_tools(runtime: InProcessCortexFlowRuntime) -> List[ToolSpec]:
    """构造绑定到指定进程内运行时的 15 个 cortexflow_* 工具描述。"""

    def cortexflow_list_workflows() -> Dict[str, Any]:
        return runtime.list_workflows()

    def cortexflow_get_workflow(workflow_id: str) -> Dict[str, Any]:
        return runtime.get_workflow(workflow_id)

    def cortexflow_run(
        workflow_id: str,
        variables: Optional[str] = None,
        timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not workflow_id:
            return {"success": False, "error": "workflow_id 不能为空"}
        parsed_vars, err = _parse_json_object(variables, "variables")
        if err:
            return {"success": False, "error": err}
        wait = _parse_timeout(timeout)
        return _run_async(runtime.run_workflow(workflow_id, variables=parsed_vars, timeout=wait))

    def cortexflow_status(workflow_id: str) -> Dict[str, Any]:
        return runtime.get_status(workflow_id)

    def cortexflow_trace(workflow_id: str) -> Dict[str, Any]:
        return _run_async(runtime.get_trace(workflow_id))

    def cortexflow_resume(
        workflow_id: str,
        event_type: Optional[str] = None,
        payload: Optional[str] = None,
        timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not workflow_id:
            return {"success": False, "error": "workflow_id 不能为空"}
        parsed_payload, err = _parse_json_object(payload, "payload")
        if err:
            return {"success": False, "error": err}
        wait = _parse_timeout(timeout)
        return _run_async(
            runtime.resume_workflow(
                workflow_id,
                event_type=event_type or "user_input",
                payload=parsed_payload or {},
                timeout=wait,
            )
        )

    def cortexflow_cancel(workflow_id: str) -> Dict[str, Any]:
        return _run_async(runtime.cancel_workflow(workflow_id))

    def cortexflow_list_examples() -> Dict[str, Any]:
        return runtime.list_examples()

    def cortexflow_get_example(filename: str) -> Dict[str, Any]:
        return runtime.get_example(filename)

    def cortexflow_validate_workflow(definition: str) -> Dict[str, Any]:
        defn, err = parse_definition(definition)
        if err or defn is None:
            return {"success": False, "error": err}
        result = runtime.validate_definition(defn)
        if result["ok"]:
            nodes = defn.get("nodes") or {}
            return {
                "success": True,
                "valid": True,
                "node_count": len(nodes) if isinstance(nodes, dict) else 0,
                "entry": defn.get("entry"),
            }
        return {
            "success": True,
            "valid": False,
            "errors": result["errors"],
            "hint": "按 errors 修正 definition 后重新校验。",
        }

    def cortexflow_create_workflow(
        workflow_id: str,
        name: str,
        definition: str,
        skip_validate: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if not workflow_id:
            return {"success": False, "error": "workflow_id 不能为空"}
        defn, err = parse_definition(definition)
        if err or defn is None:
            return {"success": False, "error": err}
        return runtime.create_workflow(
            workflow_id,
            name,
            defn,
            skip_validate=bool(skip_validate),
        )

    def cortexflow_update_workflow(
        workflow_id: str,
        definition: Optional[str] = None,
        name: Optional[str] = None,
        message: Optional[str] = None,
        skip_validate: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if not workflow_id:
            return {"success": False, "error": "workflow_id 不能为空"}
        if definition is None and name is None:
            return {"success": False, "error": "definition 与 name 至少要提供一个"}
        defn: Optional[Dict[str, Any]] = None
        if definition is not None:
            defn, err = parse_definition(definition)
            if err or defn is None:
                return {"success": False, "error": err}
        return runtime.update_workflow(
            workflow_id,
            definition=defn,
            name=name,
            message=message,
            skip_validate=bool(skip_validate),
        )

    def cortexflow_delete_workflow(workflow_id: str) -> Dict[str, Any]:
        return runtime.delete_workflow(workflow_id)

    def cortexflow_list_versions(workflow_id: str) -> Dict[str, Any]:
        return runtime.list_versions(workflow_id)

    def cortexflow_rollback_workflow(workflow_id: str, version: int) -> Dict[str, Any]:
        if not workflow_id:
            return {"success": False, "error": "workflow_id 不能为空"}
        try:
            ver = int(version)
        except (TypeError, ValueError):
            return {"success": False, "error": f"version 必须是整数，收到 {version!r}"}
        return runtime.rollback_workflow(workflow_id, ver)

    return [
        ToolSpec(
            name="cortexflow_list_workflows",
            func=cortexflow_list_workflows,
            description=(
                "列出内置 CortexFlow 工作流引擎中已注册的全部工作流（返回 id/名称/状态/节点数）。"
                "需要运行某个工作流但不知道它的 id 时，先调用本工具。"
            ),
            params={},
            risk_level="LOW",
            category="query",
        ),
        ToolSpec(
            name="cortexflow_get_workflow",
            func=cortexflow_get_workflow,
            description=(
                "查看某个 CortexFlow 工作流的完整定义（节点、连线、入口节点）。"
                "在运行工作流之前想确认它需要哪些输入变量时使用。"
            ),
            params={"workflow_id": "工作流 ID（来自 cortexflow_list_workflows）"},
            risk_level="LOW",
            category="query",
        ),
        ToolSpec(
            name="cortexflow_run",
            func=cortexflow_run,
            description=(
                "运行一个内置 CortexFlow 工作流并等待其返回。"
                "注意：本调用会阻塞直到工作流完成/挂起/失败（最长约 5 分钟）。"
                "返回 status=completed 时结果在 result 中；"
                "status=suspended 表示工作流在提问或等事件，需再用 cortexflow_resume 继续；"
                "status=failed 看 error 字段。"
            ),
            params={
                "workflow_id": "工作流 ID",
                "variables": '可选，工作流输入变量（JSON 对象字符串，如 {"topic": "AI"}）',
                "timeout": "可选，等待超时秒数（默认 300）",
            },
            risk_level="MEDIUM",
            category="execute",
        ),
        ToolSpec(
            name="cortexflow_status",
            func=cortexflow_status,
            description="查询某个 CortexFlow 工作流的最近执行状态（若无执行记录则返回工作流自身状态）。",
            params={"workflow_id": "工作流 ID"},
            risk_level="LOW",
            category="query",
        ),
        ToolSpec(
            name="cortexflow_trace",
            func=cortexflow_trace,
            description=(
                "获取某个 CortexFlow 工作流的执行轨迹：每个节点的类型、状态、耗时与报错。"
                "工作流失败或结果不符合预期时用它定位是哪一步出了问题。"
            ),
            params={"workflow_id": "工作流 ID"},
            risk_level="LOW",
            category="query",
        ),
        ToolSpec(
            name="cortexflow_resume",
            func=cortexflow_resume,
            description=(
                "继续（唤醒）一个处于 suspended 状态的 CortexFlow 工作流。"
                "当 cortexflow_run 返回 status=suspended 且带 question 时，"
                "把用户对该问题的回答通过 payload 传回；等事件时传事件名与数据。"
            ),
            params={
                "workflow_id": "工作流 ID",
                "event_type": "可选，事件类型（默认 user_input）",
                "payload": '可选，事件数据（JSON 对象字符串）。回答提问时通常形如 {"answer": "..."}',
                "timeout": "可选，等待超时秒数（默认 300）",
            },
            risk_level="MEDIUM",
            category="execute",
        ),
        ToolSpec(
            name="cortexflow_cancel",
            func=cortexflow_cancel,
            description="取消某个正在运行的 CortexFlow 工作流。",
            params={"workflow_id": "工作流 ID"},
            risk_level="MEDIUM",
            category="execute",
        ),
        ToolSpec(
            name="cortexflow_list_examples",
            func=cortexflow_list_examples,
            description=(
                "列出内置 CortexFlow 插件自带的示例工作流模板（文件名+说明+节点数）。"
                "需要从零创建一个工作流、但不确定 DSL 怎么写时，先看这里有哪些模板可参考。"
            ),
            params={},
            risk_level="LOW",
            category="query",
        ),
        ToolSpec(
            name="cortexflow_get_example",
            func=cortexflow_get_example,
            description=(
                "读取某个示例工作流的完整 YAML 原文。可以把它当作模板，"
                "改完后用 cortexflow_create_workflow 保存成自己的工作流。"
            ),
            params={"filename": "示例文件名（来自 cortexflow_list_examples，如 basic_flow.yaml）"},
            risk_level="LOW",
            category="query",
        ),
        ToolSpec(
            name="cortexflow_validate_workflow",
            func=cortexflow_validate_workflow,
            description=(
                "只校验工作流定义是否合法，不保存任何东西。"
                "写定义后建议先调本工具确认无误，再 create/update，能提前暴露节点类型、"
                "必填字段、可达性等错误。definition 支持 YAML 或 JSON 文本。"
            ),
            params={"definition": "工作流定义（YAML 或 JSON 文本）"},
            risk_level="LOW",
            category="query",
        ),
        ToolSpec(
            name="cortexflow_create_workflow",
            func=cortexflow_create_workflow,
            description=(
                "在内置 CortexFlow 引擎中新建一个工作流。definition 支持 YAML 或 JSON 文本，"
                "需包含 id/name/entry/nodes（可选 variables/tiers/config 等）。"
                "默认会先校验，校验失败则不会保存并返回具体错误，可修正后重试。"
                "不确定 DSL 结构时先用 cortexflow_get_example 拿模板改。"
            ),
            params={
                "workflow_id": "工作流唯一 ID（英文/数字/下划线，创建后即以此调用）",
                "name": "工作流显示名称",
                "definition": "工作流定义（YAML 或 JSON 文本）",
                "skip_validate": "可选，true 则跳过预校验直接保存（默认 false，不建议）",
            },
            risk_level="HIGH",
            category="execute",
        ),
        ToolSpec(
            name="cortexflow_update_workflow",
            func=cortexflow_update_workflow,
            description=(
                "修改一个已存在工作流的定义或名称（不存在时会创建，即 upsert）。"
                "每次保存都会记一个新版本，可用 cortexflow_rollback_workflow 回退。"
                "definition 支持 YAML 或 JSON 文本；默认先校验，校验失败不保存。"
                "只想改名称时可省略 definition。"
            ),
            params={
                "workflow_id": "要修改的工作流 ID",
                "definition": "可选，新的工作流定义（YAML 或 JSON 文本）。不填则只改名称",
                "name": "可选，新的显示名称",
                "message": "可选，本次改动的说明（会记进版本历史）",
                "skip_validate": "可选，true 跳过预校验（默认 false）",
            },
            risk_level="HIGH",
            category="execute",
        ),
        ToolSpec(
            name="cortexflow_delete_workflow",
            func=cortexflow_delete_workflow,
            description=(
                "删除一个工作流及其全部版本历史。这是不可逆操作（只能靠删除前自己备份定义）。"
                "删除前建议先用 cortexflow_get_workflow 取出定义留存。"
            ),
            params={"workflow_id": "要删除的工作流 ID"},
            risk_level="HIGH",
            category="execute",
        ),
        ToolSpec(
            name="cortexflow_list_versions",
            func=cortexflow_list_versions,
            description=(
                "列出某个工作流的版本历史（每次保存定义都会记一版）。"
                "想回退到之前的版本时，先用它拿到 version 号。"
            ),
            params={"workflow_id": "工作流 ID"},
            risk_level="LOW",
            category="query",
        ),
        ToolSpec(
            name="cortexflow_rollback_workflow",
            func=cortexflow_rollback_workflow,
            description=(
                "把工作流回退到某个历史版本（回退本身也会记为新版本，不会丢历史）。"
                "改坏了定义、或想撤销上一次修改时用。版本号来自 cortexflow_list_versions。"
            ),
            params={
                "workflow_id": "工作流 ID",
                "version": "要恢复到的版本号（整数）",
            },
            risk_level="HIGH",
            category="execute",
        ),
    ]


CORTEXFLOW_TOOL_NAMES = frozenset({
    "cortexflow_list_workflows",
    "cortexflow_get_workflow",
    "cortexflow_run",
    "cortexflow_status",
    "cortexflow_trace",
    "cortexflow_resume",
    "cortexflow_cancel",
    "cortexflow_list_examples",
    "cortexflow_get_example",
    "cortexflow_validate_workflow",
    "cortexflow_create_workflow",
    "cortexflow_update_workflow",
    "cortexflow_delete_workflow",
    "cortexflow_list_versions",
    "cortexflow_rollback_workflow",
})
