"""异常治理回归守卫（AST 静态检查）。

防止代码库回退到“假治理”状态：
1. 禁止再次引入 `logger.debug("[...] 忽略 Exception: ...")` 这类默认 INFO 级别下静默吞错的模板。
2. 禁止生产代码出现裸 `except:`、`except Exception: pass` 以及 `except (..., Exception): pass`。
3. 禁止无 `raise` 且无 `# noqa: BLE001` 理由的 `except BaseException`（含元组内）。
4. 禁止新增 6+ 类型或混杂编程错误与 IO/运行时的“大杂烩”异常元组伪装收窄。
5. 对生产目录真实宽泛 `except` 总数（含裸 except、Exception/BaseException、含它们的元组及大杂烩元组）设立棘轮上限，只降不升。
"""
from __future__ import annotations

import ast
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROD_DIRS = ("modules", "infra", "utils", "config", "api", "cortex", "frontend", "cli_tui", "scripts")

# 编程错误类异常与 IO/运行时类异常：若在 >=5 项元组中混杂出现，视为伪装宽泛捕获的“大杂烩元组”
_BUG_EXC = frozenset({"AttributeError", "TypeError", "KeyError"})
_IO_RT_EXC = frozenset({"OSError", "RuntimeError"})

# 真实宽泛 except 总数棘轮上限（含裸 except、Exception/BaseException、元组内 Exception/BaseException 与大杂烩元组）
BROAD_EXCEPT_RATCHET_MAX = 1204

# 大杂烩元组棘轮上限（当前仅剩未触碰脏文件 frontend/main.py 中的 10 处，零新增）
GRAB_BAG_TUPLE_RATCHET_MAX = 10


def _exc_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_exc_name(node.value)}.{node.attr}"
    return "?"


def _tuple_exc_names(h: ast.ExceptHandler) -> list[str]:
    if isinstance(h.type, ast.Tuple):
        return [_exc_name(e) for e in h.type.elts]
    return []


def _is_grab_bag_tuple(names: list[str]) -> bool:
    if len(names) >= 6:
        return True
    if len(names) >= 5 and (set(names) & _BUG_EXC) and (set(names) & _IO_RT_EXC):
        return True
    return False


def _iter_prod_py_files():
    for base in PROD_DIRS:
        base_dir = ROOT / base
        if not base_dir.is_dir():
            continue
        for root, dirs, files in os.walk(base_dir):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for fn in sorted(files):
                if fn.endswith(".py"):
                    yield Path(root) / fn


def _iter_handlers():
    for path in _iter_prod_py_files():
        rel = str(path.relative_to(ROOT))
        src = path.read_text(encoding="utf-8")
        lines = src.splitlines()
        tree = ast.parse(src, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Try):
                for h in node.handlers:
                    yield rel, lines, h


def test_no_silent_ignore_exception_debug_leftovers():
    """生产代码中不得残留 `忽略 Exception` / `忽略 BaseException` 静默吞错模板。"""
    offenders = []
    for rel, lines, h in _iter_handlers():
        body_src = "\n".join(lines[h.lineno - 1 : h.end_lineno])
        if "忽略 Exception" in body_src or "忽略 BaseException" in body_src:
            offenders.append(f"{rel}:{h.lineno}")
    assert not offenders, f"发现静默忽略宽泛异常模板: {offenders[:20]}"


def test_no_bare_except_or_except_exception_pass():
    """生产代码中禁止裸 `except:`、`except Exception: pass` 以及 `except (..., Exception): pass`。"""
    bare = []
    swallow_pass = []
    for rel, _lines, h in _iter_handlers():
        is_pass = len(h.body) == 1 and isinstance(h.body[0], ast.Pass)
        if h.type is None:
            bare.append(f"{rel}:{h.lineno}")
        elif isinstance(h.type, ast.Name) and h.type.id in ("Exception", "BaseException") and is_pass:
            swallow_pass.append(f"{rel}:{h.lineno}")
        elif isinstance(h.type, ast.Tuple) and is_pass:
            names = _tuple_exc_names(h)
            if any(n in ("Exception", "BaseException") for n in names):
                swallow_pass.append(f"{rel}:{h.lineno} ({', '.join(names)})")
    assert not bare, f"发现裸 except: {bare}"
    assert not swallow_pass, f"发现静默 pass 吞掉宽泛异常: {swallow_pass}"


def test_base_exception_must_reraise_or_explicitly_justified():
    """`except BaseException`（含元组内）必须重新抛出、记录并转交上层抛出，或显式标注 `# noqa: BLE001`。"""
    offenders = []
    for rel, lines, h in _iter_handlers():
        is_base = (isinstance(h.type, ast.Name) and h.type.id == "BaseException") or (
            isinstance(h.type, ast.Tuple) and "BaseException" in _tuple_exc_names(h)
        )
        if not is_base:
            continue
        header = lines[h.lineno - 1]
        if "noqa: BLE001" in header:
            continue
        has_raise = any(isinstance(n, ast.Raise) for n in ast.walk(h))
        # 允许 producer_error = exc 这种在协程外层统一 re-raise 的模式
        body_src = "\n".join(lines[h.lineno - 1 : h.end_lineno])
        if has_raise or "producer_error" in body_src:
            continue
        offenders.append(f"{rel}:{h.lineno}")
    assert not offenders, f"发现未重新抛出且无 BLE001 说明的 BaseException: {offenders}"


def test_grab_bag_except_tuples_do_not_regress():
    """禁止新增 6+ 类型或混杂编程错误与 IO/运行时的大杂烩异常元组。"""
    grab_bags = []
    for rel, _lines, h in _iter_handlers():
        names = _tuple_exc_names(h)
        if names and _is_grab_bag_tuple(names):
            grab_bags.append(f"{rel}:{h.lineno} ({', '.join(names)})")
    assert len(grab_bags) <= GRAB_BAG_TUPLE_RATCHET_MAX, (
        f"大杂烩异常元组数反弹至 {len(grab_bags)}（上限 {GRAB_BAG_TUPLE_RATCHET_MAX}）：{grab_bags[:15]}"
    )


def test_broad_except_count_does_not_regress():
    """真实宽泛 except 总数（含裸 except、Exception/BaseException、元组内宽泛异常与大杂烩元组）不得反弹。"""
    broad = 0
    for _rel, _lines, h in _iter_handlers():
        if h.type is None:
            broad += 1
        elif isinstance(h.type, ast.Name) and h.type.id in ("Exception", "BaseException"):
            broad += 1
        elif isinstance(h.type, ast.Tuple):
            names = _tuple_exc_names(h)
            if any(n in ("Exception", "BaseException") for n in names) or _is_grab_bag_tuple(names):
                broad += 1
    assert broad <= BROAD_EXCEPT_RATCHET_MAX, (
        f"生产代码真实宽泛 except 数反弹至 {broad}（上限 {BROAD_EXCEPT_RATCHET_MAX}），"
        "请改用真正狭窄的具体异常类型（<=4 项，不要混入 AttributeError/TypeError/KeyError 伪装收窄）"
    )
