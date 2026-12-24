"""异常治理回归守卫（AST 静态检查）。

防止代码库回退到“假治理”状态：
1. 禁止再次引入 `logger.debug("[...] 忽略 Exception: ...")` 这类默认 INFO 级别下静默吞错的模板。
2. 禁止生产代码出现裸 `except:` 或 `except Exception: pass`。
3. 禁止无 `raise` 且无 `# noqa: BLE001` 理由的 `except BaseException`。
4. 对生产目录宽泛 `except Exception` 总数设立棘轮上限，只允许下降、不允许反弹。
"""
from __future__ import annotations

import ast
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROD_DIRS = ("modules", "infra", "utils", "config", "api", "cortex", "frontend", "cli_tui", "scripts")

# 宽泛 except Exception / BaseException 棘轮上限（治理后当前基线 1280，只降不升）
BROAD_EXCEPT_RATCHET_MAX = 1280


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
    """生产代码中禁止裸 `except:` 以及 `except Exception: pass`。"""
    bare = []
    swallow_pass = []
    for rel, _lines, h in _iter_handlers():
        if h.type is None:
            bare.append(f"{rel}:{h.lineno}")
        elif (
            isinstance(h.type, ast.Name)
            and h.type.id == "Exception"
            and len(h.body) == 1
            and isinstance(h.body[0], ast.Pass)
        ):
            swallow_pass.append(f"{rel}:{h.lineno}")
    assert not bare, f"发现裸 except: {bare}"
    assert not swallow_pass, f"发现 except Exception: pass: {swallow_pass}"


def test_base_exception_must_reraise_or_explicitly_justified():
    """`except BaseException` 必须重新抛出、记录并转交上层抛出，或显式标注 `# noqa: BLE001`。"""
    offenders = []
    for rel, lines, h in _iter_handlers():
        if not (isinstance(h.type, ast.Name) and h.type.id == "BaseException"):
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


def test_broad_except_count_does_not_regress():
    """宽泛 except Exception / BaseException 总数不得超过棘轮上限。"""
    broad = 0
    for _rel, _lines, h in _iter_handlers():
        if h.type is None or (
            isinstance(h.type, ast.Name) and h.type.id in ("Exception", "BaseException")
        ):
            broad += 1
    assert broad <= BROAD_EXCEPT_RATCHET_MAX, (
        f"生产代码宽泛 except 数反弹至 {broad}（上限 {BROAD_EXCEPT_RATCHET_MAX}），"
        "请改用具体异常类型（如 OSError / json.JSONDecodeError / ValueError）"
    )
