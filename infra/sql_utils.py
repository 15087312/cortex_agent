"""SQLite 标识符安全引用工具 — 统一收口动态表名/列名校验与引号转义。"""

import re

_STRICT_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def quote_sqlite_ident(name: str, *, allow_any: bool = False) -> str:
    """校验并安全引用 SQLite 标识符（表名/列名）。

    Args:
        name: 原始标识符字符串。
        allow_any: 为 False（默认）时强制匹配 ``^[A-Za-z_][A-Za-z0-9_]*$``（用于
            代码内白名单表/列名）；为 True 时允许 ``sqlite_master`` 返回的任意非空
            表名（拒绝空串和 NUL 字节，双引号按 SQL 标准翻倍转义）。

    Returns:
        用双引号安全包裹后的 SQLite 标识符。

    Raises:
        ValueError: 标识符不合法。
    """
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError(f"非法的 SQLite 标识符: {name!r}")
    if not allow_any and not _STRICT_IDENT_RE.match(name):
        raise ValueError(f"SQLite 标识符不在允许格式内: {name!r}")
    escaped = name.replace('"', '""')
    return f'"{escaped}"'
