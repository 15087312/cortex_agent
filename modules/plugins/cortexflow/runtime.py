"""进程内 CortexFlow 运行时 — 直接托管 Engine 与 SQLite 存储，替代外部 9000 HTTP 服务。"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from modules.plugins.cortexflow.engine.config import ProviderConfig, config as engine_config
from modules.plugins.cortexflow.engine.dsl.schema import WorkflowDefinition
from modules.plugins.cortexflow.engine.dsl.validator import Validator
from modules.plugins.cortexflow.engine.engine import Engine
from modules.plugins.cortexflow.engine.events.types import Event
from modules.plugins.cortexflow.engine.runtime.events import AskQuestion, WaitEvent
from modules.plugins.cortexflow.engine.store.common import default_db_path
from modules.plugins.cortexflow.engine.store.executions import ExecutionStore
from modules.plugins.cortexflow.engine.store.templates import TemplateStore
from modules.plugins.cortexflow.engine.store.testcases import TestCaseStore
from modules.plugins.cortexflow.engine.store.workflows import WorkflowStore

logger = logging.getLogger("cortexflow_plugin.runtime")

_DEFAULT_EXAMPLES_DIR = Path(__file__).resolve().parent / "examples"


def _resolve_db_path(explicit: Path | str | None = None) -> Path:
    if explicit is not None and str(explicit).strip():
        return Path(explicit)
    try:
        from config.settings import settings

        configured = str(getattr(settings, "CORTEXFLOW_DB_PATH", "") or "").strip()
        if configured:
            return Path(configured)
    except Exception as exc:
        logger.debug("[cortexflow_plugin] 读取 settings.CORTEXFLOW_DB_PATH 跳过: %s", exc)
    env = (os.environ.get("CORTEXFLOW_DB_PATH") or "").strip()
    if env:
        return Path(env)
    return default_db_path()


def _seed_host_model_provider() -> None:
    """当未显式配置 OPENAI_API_KEY 等环境变量时，复用宿主 LARGE_MODEL_* 配置作为兜底。"""
    try:
        from config.settings import settings
    except Exception as exc:
        logger.debug("[cortexflow_plugin] 跳过宿主模型配置同步: %s", exc)
        return

    api_key = str(getattr(settings, "LARGE_MODEL_API_KEY", "") or "").strip()
    api_url = str(getattr(settings, "LARGE_MODEL_API_URL", "") or "").strip()
    model_name = str(getattr(settings, "LARGE_MODEL_NAME", "") or "").strip()
    if not (api_key and model_name):
        return

    current = engine_config.get_provider("openai")
    if current is not None and current.api_key:
        return

    engine_config._providers["openai"] = ProviderConfig(
        name="openai",
        base_url=api_url or "https://api.openai.com/v1",
        api_key=api_key,
        model=model_name,
    )


def summarize_workflow(wf: dict[str, Any]) -> dict[str, Any]:
    """把工作流记录裁剪成适合模型读取的摘要。"""
    definition = wf.get("definition") or {}
    nodes = definition.get("nodes") or {}
    return {
        "id": wf.get("id"),
        "name": wf.get("name"),
        "status": wf.get("status"),
        "version": wf.get("version"),
        "description": definition.get("description", ""),
        "node_count": len(nodes) if isinstance(nodes, dict) else 0,
    }


def summarize_run(payload: dict[str, Any]) -> dict[str, Any]:
    """把 run/resume 结果整理为模型可行动的结构，清晰区分 suspended 状态。"""
    status = payload.get("status")
    out: dict[str, Any] = {"status": status, "workflow_id": payload.get("workflow_id")}
    if status == "completed":
        out["result"] = payload.get("result")
    elif status == "suspended":
        if payload.get("question"):
            out["question"] = payload["question"]
            out["node_id"] = payload.get("node_id")
            out["hint"] = "工作流在提问，请调用 cortexflow_resume 传入回答后继续。"
        elif payload.get("event"):
            out["waiting_event"] = payload["event"]
            out["hint"] = (
                f"工作流正在等待事件 {payload['event']!r}，"
                "可用 cortexflow_resume 发送该事件后继续。"
            )
        else:
            out["hint"] = "工作流已挂起，可用 cortexflow_resume 继续。"
    elif status == "failed":
        out["error"] = payload.get("error")
    else:
        out.update(payload)
    return out


def parse_definition(definition: Any) -> tuple[dict[str, Any] | None, str]:
    """把 YAML/JSON 文本或字典解析为工作流定义对象。"""
    if isinstance(definition, dict):
        return dict(definition), ""
    if not isinstance(definition, str) or not definition.strip():
        return None, "definition 不能为空（需要 YAML 或 JSON 文本）"
    try:
        data = yaml.safe_load(definition)
    except Exception as exc:
        return None, f"YAML/JSON 解析失败：{exc}"
    if not isinstance(data, dict):
        return None, (
            f"definition 必须解析成对象（键值对），当前是 {type(data).__name__}。"
            "请检查缩进，或确认顶层就是 id/name/entry/nodes 这些字段。"
        )
    return data, ""


def format_validation_error(errors: list[str]) -> str:
    joined = "；".join(errors)[:1800]
    return (
        f"工作流定义校验未通过（未写入）：{joined}\n"
        "请按上面的字段/取值提示修正 definition 后重试；"
        "不确定正确结构时，可先调用 cortexflow_get_example 参考现成模板。"
    )


class InProcessCortexFlowRuntime:
    """托管 CortexFlow 引擎与 SQLite 存储的进程内运行时。"""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        examples_dir: Path | str | None = None,
        sync_host_model: bool = True,
    ) -> None:
        self._db_path = _resolve_db_path(db_path)
        self._examples_dir = Path(examples_dir) if examples_dir else _DEFAULT_EXAMPLES_DIR
        self._closed = False
        if sync_host_model:
            _seed_host_model_provider()

        self.engine = Engine(db_path=self._db_path)
        self.workflows = WorkflowStore(path=self._db_path)
        self.execution_log = ExecutionStore(path=self._db_path)
        self.testcases = TestCaseStore(path=self._db_path)
        self.marketplace = TemplateStore(path=self._db_path)
        self._executions: dict[str, dict[str, Any]] = {}

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def examples_dir(self) -> Path:
        return self._examples_dir

    @property
    def closed(self) -> bool:
        return self._closed

    async def close(self) -> None:
        """关闭 HTTP 客户端与全部 SQLite 连接（幂等）。"""
        if self._closed:
            return
        self._closed = True
        try:
            await self.engine.close()
        finally:
            for store in (self.workflows, self.execution_log, self.testcases, self.marketplace):
                try:
                    store.close()
                except Exception as exc:
                    logger.debug("[cortexflow_plugin] 关闭存储失败: %s", exc)

    # ── 内部工具 ──────────────────────────────────────────────

    async def _serialize_traces(self, workflow_id: str) -> list[dict[str, Any]]:
        traces = await self.engine.get_trace(workflow_id)
        return [
            {
                "node_id": t.node_id,
                "node_type": t.node_type,
                "state": t.state,
                "started_at": t.started_at.isoformat(),
                "completed_at": t.completed_at.isoformat() if t.completed_at else None,
                "error": t.error,
                "inputs": t.input_summary or {},
                "outputs": t.output_summary or {},
            }
            for t in traces
        ]

    def _scan_examples(self) -> list[dict[str, Any]]:
        base = self._examples_dir
        if not base.is_dir():
            return []
        files: list[Path] = sorted(base.glob("*.yaml")) + sorted(base.glob("*.yml"))
        for subdir in ("integrations", "domain"):
            sub = base / subdir
            if sub.is_dir():
                files += sorted(sub.glob("*.yaml")) + sorted(sub.glob("*.yml"))

        results: list[dict[str, Any]] = []
        base_resolved = base.resolve()
        for f in files:
            try:
                if not f.resolve().is_relative_to(base_resolved):
                    continue
                data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            except Exception as exc:
                logger.debug("[cortexflow_plugin] 跳过无法解析的示例模板 %s: %s", f, exc)
                continue
            if not isinstance(data, dict) or "nodes" not in data:
                continue
            nodes = data.get("nodes") or {}
            results.append({
                "filename": f.relative_to(base).as_posix(),
                "id": str(data.get("id") or f.stem),
                "name": str(data.get("name") or f.stem),
                "description": str(data.get("description") or ""),
                "node_count": len(nodes) if isinstance(nodes, dict) else 0,
            })
        return results

    def validate_definition(self, definition: dict[str, Any]) -> dict[str, Any]:
        """校验工作流定义，不写库。"""
        try:
            wf = WorkflowDefinition(**definition)
            Validator().validate(wf)
            return {"ok": True, "errors": []}
        except Exception as exc:
            return {"ok": False, "errors": [str(exc)]}

    async def _run_and_record(
        self,
        workflow_id: str,
        coro: Any,
        *,
        variables: dict[str, Any] | None,
        timeout: int,
        action_label: str,
    ) -> dict[str, Any]:
        started = datetime.now(UTC).isoformat()
        try:
            result = await asyncio.wait_for(coro, timeout=max(int(timeout), 1))
            traces = await self._serialize_traces(workflow_id)
            self._executions[workflow_id] = {"status": "completed", "result": result}
            self.execution_log.record(
                workflow_id,
                "completed",
                variables=variables,
                result=result,
                error=action_label or None,
                traces=traces,
                started_at=started,
            )
            return {
                "success": True,
                **summarize_run({"status": "completed", "workflow_id": workflow_id, "result": result}),
            }
        except AskQuestion as ask:
            traces = await self._serialize_traces(workflow_id)
            self._executions[workflow_id] = {
                "status": "suspended",
                "node_id": ask.node_id,
                "question": ask.question,
            }
            self.execution_log.record(
                workflow_id,
                "suspended",
                variables=variables,
                error=ask.question,
                traces=traces,
                started_at=started,
            )
            return {
                "success": True,
                **summarize_run({
                    "status": "suspended",
                    "workflow_id": workflow_id,
                    "node_id": ask.node_id,
                    "question": ask.question,
                }),
            }
        except WaitEvent as wait_ev:
            traces = await self._serialize_traces(workflow_id)
            self._executions[workflow_id] = {"status": "suspended", "event": wait_ev.event_type}
            self.execution_log.record(
                workflow_id,
                "suspended",
                variables=variables,
                error=f"waiting for {wait_ev.event_type}",
                traces=traces,
                started_at=started,
            )
            return {
                "success": True,
                **summarize_run({
                    "status": "suspended",
                    "workflow_id": workflow_id,
                    "event": wait_ev.event_type,
                }),
            }
        except TimeoutError:
            err = f"工作流执行超时（{timeout}s）：{workflow_id}"
            traces = await self._serialize_traces(workflow_id)
            self._executions[workflow_id] = {"status": "failed", "error": err}
            self.execution_log.record(
                workflow_id,
                "failed",
                variables=variables,
                error=err,
                traces=traces,
                started_at=started,
            )
            return {"success": False, "error": err}
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            traces = await self._serialize_traces(workflow_id)
            self._executions[workflow_id] = {"status": "failed", "error": err}
            self.execution_log.record(
                workflow_id,
                "failed",
                variables=variables,
                error=err,
                traces=traces,
                started_at=started,
            )
            return {"success": False, "error": err}

    # ── 对外能力（对应 15 个工具） ────────────────────────────

    def list_workflows(self) -> dict[str, Any]:
        items = self.workflows.list()
        workflows = [summarize_workflow(w) for w in items if isinstance(w, dict)]
        return {"success": True, "count": len(workflows), "workflows": workflows}

    def get_workflow(self, workflow_id: str) -> dict[str, Any]:
        if not workflow_id:
            return {"success": False, "error": "workflow_id 不能为空"}
        wf = self.workflows.get(workflow_id)
        if not wf:
            return {"success": False, "error": f"工作流不存在：{workflow_id}"}
        definition = wf.get("definition") or {}
        nodes = definition.get("nodes") or {}
        node_list = []
        if isinstance(nodes, dict):
            for nid, nd in nodes.items():
                nd = nd if isinstance(nd, dict) else {}
                node_list.append({
                    "id": nid,
                    "type": nd.get("type"),
                    "description": nd.get("description", ""),
                })
        return {
            "success": True,
            "workflow": {
                "id": wf.get("id"),
                "name": wf.get("name"),
                "status": wf.get("status"),
                "version": wf.get("version"),
                "description": definition.get("description", ""),
                "entry": definition.get("entry"),
                "variables": definition.get("variables"),
                "nodes": node_list,
            },
        }

    async def run_workflow(
        self,
        workflow_id: str,
        variables: dict[str, Any] | None = None,
        timeout: int = 300,
    ) -> dict[str, Any]:
        wf_data = self.workflows.get(workflow_id)
        if not wf_data:
            return {"success": False, "error": f"工作流不存在：{workflow_id}"}
        try:
            workflow = WorkflowDefinition(**wf_data["definition"])
        except Exception as exc:
            return {"success": False, "error": f"工作流定义解析失败：{exc}"}
        return await self._run_and_record(
            workflow_id,
            self.engine.run(workflow, variables),
            variables=variables,
            timeout=timeout,
            action_label="",
        )

    def get_status(self, workflow_id: str) -> dict[str, Any]:
        if not workflow_id:
            return {"success": False, "error": "workflow_id 不能为空"}
        if workflow_id in self._executions:
            return {"success": True, "workflow_id": workflow_id, **self._executions[workflow_id]}
        wf = self.workflows.get(workflow_id)
        if not wf:
            return {"success": False, "error": f"工作流不存在：{workflow_id}"}
        return {"success": True, "workflow_id": workflow_id, "status": wf["status"]}

    async def get_trace(self, workflow_id: str) -> dict[str, Any]:
        if not workflow_id:
            return {"success": False, "error": "workflow_id 不能为空"}
        traces = await self._serialize_traces(workflow_id)
        if not traces:
            recent = self.execution_log.list(workflow_id=workflow_id, limit=1)
            if recent:
                full = self.execution_log.get(recent[0]["id"])
                traces = list((full or {}).get("traces") or [])
        compact = [
            {
                "node_id": t.get("node_id"),
                "node_type": t.get("node_type"),
                "state": t.get("state"),
                "error": t.get("error"),
                "started_at": t.get("started_at"),
                "completed_at": t.get("completed_at"),
            }
            for t in traces
            if isinstance(t, dict)
        ]
        return {
            "success": True,
            "workflow_id": workflow_id,
            "node_count": len(compact),
            "traces": compact,
        }

    async def resume_workflow(
        self,
        workflow_id: str,
        event_type: str = "user_input",
        payload: dict[str, Any] | None = None,
        timeout: int = 300,
    ) -> dict[str, Any]:
        event = Event(type=event_type or "user_input", payload=payload or {})
        return await self._run_and_record(
            workflow_id,
            self.engine.resume(workflow_id, event),
            variables=None,
            timeout=timeout,
            action_label="resumed",
        )

    async def cancel_workflow(self, workflow_id: str) -> dict[str, Any]:
        if not workflow_id:
            return {"success": False, "error": "workflow_id 不能为空"}
        was_running = workflow_id in self.engine._running
        await self.engine.cancel(workflow_id)
        return {
            "success": True,
            "status": "cancelled",
            "workflow_id": workflow_id,
            "was_running": was_running,
        }

    def list_examples(self) -> dict[str, Any]:
        examples = self._scan_examples()
        return {"success": True, "count": len(examples), "examples": examples}

    def get_example(self, filename: str) -> dict[str, Any]:
        if not filename:
            return {"success": False, "error": "filename 不能为空"}
        allowed = {e["filename"]: e for e in self._scan_examples()}
        if filename not in allowed:
            return {"success": False, "error": f"示例不存在：{filename}"}
        target = (self._examples_dir / filename).resolve()
        if not target.is_relative_to(self._examples_dir.resolve()):
            return {"success": False, "error": f"示例路径非法：{filename}"}
        content = target.read_text(encoding="utf-8")
        return {
            "success": True,
            "filename": filename,
            "content": content,
            "meta": allowed[filename],
        }

    def create_workflow(
        self,
        workflow_id: str,
        name: str,
        definition: dict[str, Any],
        *,
        skip_validate: bool = False,
    ) -> dict[str, Any]:
        if self.workflows.exists(workflow_id):
            return {"success": False, "error": f"工作流已存在：{workflow_id}"}
        if definition.get("id") and definition["id"] != workflow_id:
            return {
                "success": False,
                "error": (
                    f"definition.id（{definition['id']!r}）与 workflow_id（{workflow_id!r}）不一致。"
                    "请把 definition 里的 id 改成同一个值，或改 workflow_id。"
                ),
            }
        defn = dict(definition)
        defn["id"] = workflow_id
        defn.setdefault("name", name)

        if not skip_validate:
            check = self.validate_definition(defn)
            if not check["ok"]:
                return {
                    "success": False,
                    "error": format_validation_error(check["errors"]),
                    "validation_errors": check["errors"],
                }

        saved = self.workflows.save(workflow_id, name, defn, message="created")
        return {
            "success": True,
            "action": "created",
            "workflow_id": saved.get("id", workflow_id),
            "name": saved.get("name", name),
            "node_count": len(defn.get("nodes") or {}),
            "next": "可用 cortexflow_run 试跑，或 cortexflow_get_workflow 复核定义。",
        }

    def update_workflow(
        self,
        workflow_id: str,
        *,
        definition: dict[str, Any] | None = None,
        name: str | None = None,
        message: str | None = None,
        skip_validate: bool = False,
    ) -> dict[str, Any]:
        current = self.workflows.get(workflow_id)
        final_name = name if name is not None else (current["name"] if current else workflow_id)
        node_count: int | None = None

        if definition is not None:
            if definition.get("id") and definition["id"] != workflow_id:
                return {
                    "success": False,
                    "error": (
                        f"definition.id（{definition['id']!r}）与 workflow_id（{workflow_id!r}）不一致。"
                        "修改已有工作流时，definition.id 必须与目标 id 相同。"
                    ),
                }
            final_defn = dict(definition)
            final_defn["id"] = workflow_id
            if name is None and final_defn.get("name"):
                final_name = str(final_defn["name"])
            if not skip_validate:
                check = self.validate_definition(final_defn)
                if not check["ok"]:
                    return {
                        "success": False,
                        "error": format_validation_error(check["errors"]),
                        "validation_errors": check["errors"],
                    }
            node_count = len(final_defn.get("nodes") or {})
        else:
            final_defn = dict(current["definition"]) if current else {}

        saved = self.workflows.save(
            workflow_id,
            final_name,
            final_defn,
            message=message or "updated",
        )
        out: dict[str, Any] = {
            "success": True,
            "action": "updated",
            "workflow_id": saved.get("id", workflow_id),
            "name": saved.get("name", final_name),
            "version": saved.get("version"),
        }
        if node_count is not None:
            out["node_count"] = node_count
        out["next"] = "可用 cortexflow_run 验证改动是否按预期工作。"
        return out

    def delete_workflow(self, workflow_id: str) -> dict[str, Any]:
        if not workflow_id:
            return {"success": False, "error": "workflow_id 不能为空"}
        if not self.workflows.delete(workflow_id):
            return {"success": False, "error": f"工作流不存在：{workflow_id}"}
        self._executions.pop(workflow_id, None)
        return {
            "success": True,
            "action": "deleted",
            "workflow_id": workflow_id,
            "note": "该工作流的版本历史一并删除，无法回滚。",
        }

    def list_versions(self, workflow_id: str) -> dict[str, Any]:
        if not workflow_id:
            return {"success": False, "error": "workflow_id 不能为空"}
        if not self.workflows.exists(workflow_id):
            return {"success": False, "error": f"工作流不存在：{workflow_id}"}
        versions = self.workflows.list_versions(workflow_id)
        return {
            "success": True,
            "workflow_id": workflow_id,
            "count": len(versions),
            "versions": versions,
        }

    def rollback_workflow(self, workflow_id: str, version: int) -> dict[str, Any]:
        saved = self.workflows.rollback(workflow_id, version)
        if not saved:
            return {"success": False, "error": f"工作流或版本不存在：{workflow_id} v{version}"}
        return {
            "success": True,
            "action": "rolled back",
            "workflow_id": workflow_id,
            "restored_from_version": version,
            "new_version": saved.get("version"),
        }
