"""事件、状态与查询工具共用的有效期规则。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

MEMORY_STATUSES = frozenset({"active", "superseded", "revoked", "expired", "pending"})


def parse_valid_until(value: str) -> datetime:
    """无时区日期和时间视为 UTC。"""
    stamp = datetime.fromisoformat(value.strip())
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def is_current(valid_until: str, now: datetime | None = None) -> bool:
    if not valid_until:
        return True
    try:
        return parse_valid_until(valid_until) > (now or datetime.now(UTC))
    except (AttributeError, ValueError, TypeError, OverflowError):
        # 非空但无法解析的期限不能被解释成永久授权。
        return False


def effective_status(record: Any, now: datetime | None = None) -> str:
    status = getattr(record, "status", "active")
    if status == "active" and not is_current(getattr(record, "valid_until", ""), now):
        return "expired"
    return status


def in_memory_scope(record: Any, *, session_id: str = "", task_id: str = "") -> bool:
    """在检索端口返回时复核作用域。未知范围、缺少当前标识时禁止扩大访问。"""
    def read(name: str, default: str = "") -> str:
        return record.get(name, default) if isinstance(record, dict) else getattr(record, name, default)

    scope = read("scope", "owner")
    return scope == "owner" or bool(
        (scope == "session" and session_id and read("session_id") == session_id)
        or (scope == "task" and task_id and read("task_id") == task_id)
    )
