"""
异步工具 - 异步任务包装、并发控制
"""
import asyncio
from typing import List, Callable, Any
from functools import wraps


# @link:block FnUtilsAsyncUtilsAsyncWrap_63c56f = Structure
def async_wrap(func: Callable) -> Callable:
    """将同步函数包装为异步函数"""

# @link:block FnUtilsAsyncUtilsAsyncWrapper_319cd0 = Structure
    @wraps(func)
    async def async_wrapper(*args, **kwargs):
        # Q-14: Use asyncio.to_thread() instead of deprecated get_event_loop()
        # Compatible with Python 3.9+
        return await asyncio.to_thread(func, *args, **kwargs)

    return async_wrapper


# 注：纯并发工具（Semaphore + asyncio.gather），无取数无副作用；旧有的
# `Async_Gather = Retrieve` 是幻影声明（唯一“证据”是 asyncio.gather），已删除。
# @link:block FnUtilsAsyncUtilsGatherWithConcurrency_015709 = Structure
async def gather_with_concurrency(n: int, *coros) -> List[Any]:
    """带并发限制的 gather"""
    semaphore = asyncio.Semaphore(n)
    
# @link:block FnUtilsAsyncUtilsSemCoro_dd8a07 = Structure
    async def sem_coro(coro):
        async with semaphore:
            return await coro
    
    return await asyncio.gather(*(sem_coro(coro) for coro in coros))


# @link:block FnUtilsAsyncUtilsRunWithTimeout_6d15d2 = Structure
async def run_with_timeout(coro, timeout_seconds: float) -> Any:
    """带超时的异步任务"""
    try:
        return await asyncio.wait_for(coro, timeout=timeout_seconds)
    except asyncio.TimeoutError:
        raise TimeoutError(f"Task timed out after {timeout_seconds} seconds")


class AsyncTaskGroup:
    """异步任务组"""
    
# @link:block FnUtilsAsyncUtilsInit_43a39c = Structure
    def __init__(self, max_concurrent: int = 10):
        self.max_concurrent = max_concurrent
        self.semaphore = asyncio.Semaphore(max_concurrent)
    
# @link:block FnUtilsAsyncUtilsAddTask_10f636 = Structure
    async def add_task(self, coro) -> Any:
        """添加任务"""
        async with self.semaphore:
            return await coro
    
# @link:block FnUtilsAsyncUtilsRunAll_cccf3e = Structure
    async def run_all(self, coros: List) -> List[Any]:
        """运行所有任务"""
        tasks = [self.add_task(coro) for coro in coros]
        return await asyncio.gather(*tasks, return_exceptions=True)
