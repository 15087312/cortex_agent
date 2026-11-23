"""挂起（暂停计时）机制 — 当工具调用等待用户审批时，暂停所有思考/轮次计时器。

用法：
    # 安全门控等待用户审批时：
    Suspension.suspend()
    ... await 审批 ...
    Suspension.resume()

    # 各计时器改用 pausable_wait_for 代替 asyncio.wait_for：
    await pausable_wait_for(coro, timeout=120)
"""
import asyncio
import threading
import time
from typing import Any, Awaitable, Optional
from utils.logger import setup_logger


logger = setup_logger(__name__)
_lock = threading.Lock()
_suspended_at: Optional[float] = None   # 本轮挂起开始时间（未挂起为 None）
_total_suspended: float = 0.0            # 累计挂起时长（秒）
_suspend_count: int = 0                  # 并行挂起计数（引用计数）


# @link:block Suspension_Class = Guard
class Suspension:
    """线程安全的全局面板 — 记录挂起状态与累计挂起时长。

    用引用计数而不是布尔位：多会话并行审批时，A/B 各自 suspend()，
    先完成的 A resume() 不能提前解冻、让仍在等待的 B 失去计时保护。
    """

# @link:block FnUtilsSuspensionSuspend_c69131 = Structure
    @staticmethod
    def suspend() -> None:
        global _suspended_at, _suspend_count
        with _lock:
            if _suspend_count == 0:
                _suspended_at = time.monotonic()
            _suspend_count += 1

# @link:block FnUtilsSuspensionResume_4fb832 = Structure
    @staticmethod
    def resume() -> None:
        global _suspended_at, _total_suspended, _suspend_count
        with _lock:
            if _suspend_count <= 0:
                return
            _suspend_count -= 1
            if _suspend_count == 0 and _suspended_at is not None:
                _total_suspended += time.monotonic() - _suspended_at
                _suspended_at = None

# @link:block FnUtilsSuspensionReset_117676 = Structure
    @staticmethod
    def reset() -> None:
        """测试用：清空挂起状态与计数。"""
        global _suspended_at, _suspend_count, _total_suspended
        with _lock:
            _suspended_at = None
            _suspend_count = 0
            _total_suspended = 0.0

# @link:block FnUtilsSuspensionSuspendedDuration_f16c9d = Structure
    @staticmethod
    def suspended_duration() -> float:
        """返回自程序启动以来累计的挂起秒数（含当前正在挂起的时间）"""
        with _lock:
            d = _total_suspended
            if _suspended_at is not None:
                d += time.monotonic() - _suspended_at
            return d

# @link:block FnUtilsSuspensionIsSuspended_dee20a = Structure
    @staticmethod
    def is_suspended() -> bool:
        with _lock:
            return _suspended_at is not None


# @link:block FnUtilsSuspensionEffectiveElapsedSince_d33008 = Structure
def effective_elapsed_since(mono_start: float, susp_start: float) -> float:
    """自某一起点以来的有效耗时（秒），扣除期间挂起的时间。

    Args:
        mono_start: time.monotonic() 记录的起点
        susp_start: 起点时刻 Suspension.suspended_duration() 的值
    """
    return time.monotonic() - mono_start - (
        Suspension.suspended_duration() - susp_start
    )


# @link:block Suspension_PausableWait = Guard
async def pausable_wait_for(
    awaitable: Awaitable,
    timeout: float,
    activity: Any = None,
    max_wall: Optional[float] = None,
) -> Any:
    """asyncio.wait_for 的挂起感知版本 — 挂起期间不计入超时。

    在等待审批（挂起）时，倒计时冻结；恢复后继续计时。

    Args:
        timeout: 超时秒数。传了 ``activity`` 时语义变为**静默超时**：
            距上次活动超过 timeout 秒才判定超时（有进展会自动重新计时）。
        activity: ``utils.activity.ActivityClock``，由被等待的任务在产出时 touch()。
            为 None 时退回原来的“整体墙钟”语义。
        max_wall: 可选的整体墙钟上限（秒），无论是否有活动，超过即超时。
            为 None 表示不限制。
    """
    task = asyncio.ensure_future(awaitable)
    start = time.monotonic()
    suspended_before = Suspension.suspended_duration()
    try:
        while True:
            wall = time.monotonic() - start - (
                Suspension.suspended_duration() - suspended_before
            )
            if activity is not None:
                remaining = timeout - activity.idle()
            else:
                remaining = timeout - wall
            if max_wall is not None:
                remaining = min(remaining, max_wall - wall)
            if remaining <= 0:
                raise asyncio.TimeoutError()
            # 轮询而非一次等到底：活动时钟会在等待期间被 touch()，需要及时重新计时
            done, _ = await asyncio.wait({task}, timeout=min(remaining, 0.5))
            if task in done:
                return task.result()
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception) as _swallowed_err:
                logger.debug(f"[pausable_wait_for] ignored (asyncio.CancelledError, Exception): {_swallowed_err}")
