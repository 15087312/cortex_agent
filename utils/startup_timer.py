"""轻量启动耗时追踪 — 按阶段打点，退出/就绪时打印汇总。

设计目标：零依赖、可降级（任何异常都不影响启动）、只在 Cortex 启动链路使用。
各阶段用 `mark("阶段名")` 打点，相邻 mark 的差值即为该阶段耗时；
`t0` 在模块首次 import 时固定（≈进程起点）。
"""
import sys
import time
from typing import List, Tuple

_T0 = time.perf_counter()
_MARKS: List[Tuple[str, float]] = []
_ENABLED = True


# @link:block FnUtilsStartupTimerMark_91f803 = Structure
def mark(label: str) -> None:
    """记录一个阶段完成的时间点。相邻 mark 的差值 = 上一阶段耗时。"""
    if not _ENABLED:
        return
    try:
        _MARKS.append((label, time.perf_counter()))
    except Exception:
        pass


# @link:block FnUtilsStartupTimerElapsedSinceT0_1a3e46 = Structure
def elapsed_since_t0() -> float:
    return time.perf_counter() - _T0


# @link:block FnUtilsStartupTimerReport_61f85d = Structure
def report(title: str = "启动耗时") -> None:
    """打印阶段耗时汇总表到 stderr（不干扰正常 stdout 输出）。"""
    if not _ENABLED or not _MARKS:
        return
    try:
        lines = [f"\n=== {title} ==="]
        prev_t = _T0
        prev_label = "进程起点"
        for label, t in _MARKS:
            lines.append(f"  {prev_label} → {label}: {t - prev_t:.2f}s")
            prev_t = t
            prev_label = label
        lines.append(f"  累计（至最后一标记）: {prev_t - _T0:.2f}s")
        print("\n".join(lines), file=sys.stderr, flush=True)
    except Exception:
        pass
