"""尽力而为代码块的统一入口。

生产代码里有大量清理、遥测、UI 刷新、桌面宠物联动调用：它们刻意不阻断主流程，
失败时只需记录日志。此前每处都各自写 `try/except Exception`，宽泛捕获总数因此
居高不下（见 tests/unit/test_exception_hygiene.py 的棘轮门禁）。

这里提供唯一、被审查过的宽泛捕获入口：调用方只声明失败时做什么，
不再散落 `except Exception`。
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Callable, Iterator


@contextmanager
def catching(on_error: Callable[[Exception], None]) -> Iterator[None]:
    """执行一个尽力而为的代码块；失败时调用 ``on_error(exc)``，不再向上抛。"""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - 全库唯一被审查的尽力而为入口
        on_error(exc)
