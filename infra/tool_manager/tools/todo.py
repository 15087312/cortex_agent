"""
任务管理工具 — 创建、查看、更新和完成任务列表

对应 Claude Code 的 TodoWriteTool / TaskCreateTool / TaskListTool / TaskUpdateTool。
基于 JSON 文件持久化任务。
"""
import json
import os
import time
from pathlib import Path
from typing import Dict, Any, Optional

from infra.tool_manager.tool_registry import ToolRegistry
from utils.logger import setup_logger

logger = setup_logger("todo")

# 任务列表上限：防止反复 create 把单会话 JSON 列表撑成无界增长
MAX_TODOS = 50

# @link:block FnInfraToolManagerToolsTodoTodosPath_c81537 = Structure
def _todos_path(session_id: str = "") -> str:
    """每个会话独立的任务文件（严格清洗 session_id 防止路径遍历）"""
    import re
    sid = re.sub(r"[^A-Za-z0-9_-]", "_", (session_id or "default").strip()) or "default"
    return str(Path.home() / ".cortex" / "todos" / f"{sid}.json")


# @link:block FnInfraToolManagerToolsTodoLoadTodos_1fe6a4 = Structure
def _load_todos(session_id: str = "") -> list:
    """加载指定会话的任务列表"""
    path = _todos_path(session_id)
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as e:
        logger.debug(f"任务文件加载失败，返回空列表: {e}")
    return []


# @link:block FnInfraToolManagerToolsTodoSaveTodos_272d6c = Structure
def _save_todos(todos: list, session_id: str = ""):
    """保存指定会话的任务列表"""
    path = _todos_path(session_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(todos, f, ensure_ascii=False, indent=2)


# @link:block FnInfraToolManagerToolsTodoClearTodos_6f2a91 = Structure
def clear_todos(session_id: str = "") -> int:
    """清空并删除指定会话的任务文件（返回清空前条数）。

    会话删除/清空消息时必须调用，否则 JSON 源文件残留，下一次读取会复活旧任务。
    """
    path = _todos_path(session_id)
    count = len(_load_todos(session_id))
    try:
        if os.path.exists(path):
            os.remove(path)
    except (OSError, ValueError) as e:
        logger.debug(f"任务文件删除失败，改写空列表: {e}")
        _save_todos([], session_id)
    return count


# @link:block FnInfraToolManagerToolsTodoTodo_73e8bf = Structure
@ToolRegistry.register(
    "todo",
    description=(
        "任务管理工具。用于规划当前任务并创建、查看、更新、标记完成的待办列表"
        "（类似 Claude Code 的 TodoWrite）。开始执行任务时先创建步骤清单，"
        "每完成一步用 update 标记为 completed，让用户实时看到进度。"
        "用法：action='list' 查看任务，action='create' 创建，"
        "action='update' 更新状态/内容，action='delete' 删除单条，"
        "action='clear' 清空整个列表（新任务开始前建议先清空）。"
    ),
    params={
        "action": "操作类型: list（列出）、create（创建）、update（更新状态）、delete（删除单条）、clear（清空整个列表）",
        "items": (
            "任务列表，JSON 字符串格式。每个任务包含 id（可选，自动生成）、"
            "content（任务描述）、status（pending/in_progress/completed）。"
            "创建时传 [{'content': '...'}]；更新时传 [{'id': '...', 'status': 'completed'}]"
        ),
        "session_id": "可选，会话 ID（系统自动注入，无需填写）",
    },
    risk_level="LOW",
    category="query",
    core=True,
)
def todo(action: str = "list", items: Optional[str] = None, session_id: str = "") -> Dict[str, Any]:
    """任务管理"""
    action = action.lower().strip()

    if action == "clear":
        deleted = clear_todos(session_id)
        return {"action": "clear", "deleted": deleted}

    if action == "list":
        todos = _load_todos(session_id)
        return {
            "action": "list",
            "total": len(todos),
            "items": todos,
        }

    elif action == "create":
        if not items:
            return {"error": "创建任务需要提供 items 参数"}
        try:
            parsed = json.loads(items) if isinstance(items, str) else items
        except json.JSONDecodeError:
            return {"error": "items 必须是有效的 JSON 字符串"}

        todos = _load_todos(session_id)
        created: list = []
        for item in parsed:
            task = {
                "id": f"task_{int(time.time())}_{len(todos) + len(created)}",
                "content": item.get("content", ""),
                "status": item.get("status", "pending"),
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            todos.append(task)
            created.append(task)
        if len(todos) > MAX_TODOS:
            todos = todos[-MAX_TODOS:]
        _save_todos(todos, session_id)

        return {
            "action": "create",
            "created": len(created),
            "items": created,
        }

    elif action == "update":
        if not items:
            return {"error": "更新任务需要提供 items 参数"}
        try:
            parsed = json.loads(items) if isinstance(items, str) else items
        except json.JSONDecodeError:
            return {"error": "items 必须是有效的 JSON 字符串"}

        todos = _load_todos(session_id)
        updated = []
        not_found = []
        for update in parsed:
            task_id = update.get("id", "")
            found = False
            for t in todos:
                if t["id"] == task_id:
                    if "content" in update:
                        t["content"] = update["content"]
                    if "status" in update:
                        t["status"] = update["status"]
                    t["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    updated.append(t)
                    found = True
                    break
            if not found:
                not_found.append(task_id)

        _save_todos(todos, session_id)
        result = {"action": "update", "updated": len(updated)}
        if updated:
            result["items"] = updated
        if not_found:
            result["not_found"] = not_found
        return result

    elif action == "delete":
        if not items:
            return {"error": "删除任务需要提供 items 参数"}
        try:
            parsed = json.loads(items) if isinstance(items, str) else items
        except json.JSONDecodeError:
            return {"error": "items 必须是有效的 JSON 字符串"}

        ids_to_delete = set()
        for item in parsed:
            # 兼容两种格式：["id"] 或 [{"id": "..."}]（模型可能传字符串 id）
            tid = item.get("id", "") if isinstance(item, dict) else item
            if tid:
                ids_to_delete.add(tid)

        todos = _load_todos(session_id)
        remaining = [t for t in todos if t["id"] not in ids_to_delete]
        deleted = len(todos) - len(remaining)
        _save_todos(remaining, session_id)

        return {"action": "delete", "deleted": deleted}

    else:
        return {"error": f"不支持的操作: {action}，支持: list/create/update/delete/clear"}
