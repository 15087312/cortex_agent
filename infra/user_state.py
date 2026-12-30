"""通过 StateStore 能力读取单用户库的约束。仅用于收紧既有审批。"""

import sqlite3
from contextlib import contextmanager
from typing import Any

from infra.tool_manager.service_registry import get_capability

# 单用户桌面库。保留的主体不属于任何模型，memory_manage 无法以该身份写入。
USER = "user::local"
TOOLS: dict[str, str | tuple[str, ...]] = {
    "send_owner_email": "email",
    "send_email": "email",
    "email_send": "email",
    "send_mail": "email",
    "write_file": "file.write",
    "write_text_file": "file.write",
    "edit_file": "file.write",
    "edit_tool": "file.write",
    "rollback_file": "file.write",
    "rollback_session_files": "file.write",
    "apply_patch": "file.write",
    "str_replace_editor": "file.write",
    "git_add": "file.write",
    "git_commit": "file.write",
    "git_pull": "file.write",
    "git_push": "file.write",
    "run_black": "file.write",
    "run_ruff": "file.write",
    "delete_file": "file.delete",
    "remove_file": "file.delete",
    "delete_tool": "file.delete",
    "knowledge_delete": "file.delete",
    "web_search": "network",
    "web_fetch": "network",
    "http_get": "network",
    "http_post": "network",
    "browser_execute": "network",
    "publish_report": "report.publish",
    "archive_report": ("report.publish", "file.write"),
    "external_transfer": "external.transfer",
    # 命令/脚本类高危工具默认受多项限制共同约束；仅明确只读工具不在映射内。
    "exec_command": ("file.write", "file.delete", "network"),
    "run_command": ("file.write", "file.delete", "network"),
    "run_script": ("file.write", "file.delete", "network"),
    "phone_shell": ("file.write", "file.delete", "network"),
    "bash": ("file.write", "file.delete", "network"),
    "shell": ("file.write", "file.delete", "network"),
    "terminal": ("file.write", "file.delete", "network"),
}


# An incoming turn may revoke an owner-wide permission. While the model is
# choosing a state update, concurrent runners must defer mapped side effects.
_active_state_checks = 0


@contextmanager
def checking_user_state():
    global _active_state_checks
    _active_state_checks += 1
    try:
        yield
    finally:
        _active_state_checks -= 1


def _tool_keys(tool_name: str) -> tuple[str, ...]:
    entry = TOOLS.get(tool_name.split("__")[-1])
    if not entry:
        return ()
    return (entry,) if isinstance(entry, str) else entry


def user_states(store: Any, session_id: str) -> list[Any]:
    """会话可收紧全局限制，不能用旧的局部许可掩盖全局撤销。"""
    rows = store.snapshot(USER, session_id, include_revocations=True, include_pending=True)
    if not session_id:
        return rows
    visible = {(s.namespace, s.state_key): s for s in rows}
    for s in store.snapshot(USER, include_revocations=True, include_pending=True):
        if s.namespace not in ("permission", "constraint") or (s.status == "active" and s.value is True):
            continue
        key = s.namespace, s.state_key
        local = visible.get(key)
        if local is None or (local.status == "active" and local.value is True):
            visible[key] = s
    return list(visible.values())


def restriction(tool_name: str, session_id: str) -> str:
    """只能否决，空串表示继续走原审批路径。"""
    keys = _tool_keys(tool_name)
    if not keys:
        return ""
    if _active_state_checks:
        return "正在核对用户状态更新，请稍后重试。"
    key_set = set(keys)
    factory = get_capability("state_store")
    if not factory:
        return "无法读取用户状态，暂停操作。"
    try:
        for s in user_states(factory(), session_id):
            if (
                s.state_key in key_set
                and s.namespace in ("permission", "constraint")
                and (s.status != "active" or s.value is not True)
            ):
                return f"用户限制 {s.state_key} v{s.version}（{s.status}），暂停并向用户核实。"
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        return "无法核实用户限制，暂停操作。"
    return ""
