"""桌宠串行任务队列 — 所有对话触发源统一入队，单一 worker 串行消费

背景：桌宠有多条对话触发路径（页面聊天 SSE、语音事件、定时/主动思考、
桌宠窗口互动按键），它们都汇聚到 PetEngine.chat / stream_chat。此前各路径
直接并发调用模型循环，会出现同一桌宠同时跑多个思考、历史乱序、last_reply
互相覆盖等问题。

本队列做成类消息队列式消费：
- 所有触发源 submit 一个任务工厂（coroutine factory）后拿 Future 等结果；
- 单一 worker 按 FIFO 逐个执行，同一时间只跑一个模型任务（严格串行）；
- 任务可取消（如 SSE 客户端断开），取消后 worker 继续消费下一个；
- worker 绑定创建时的事件循环；检测到调用方换循环（如测试里多次 asyncio.run、
  进程内重启）时废弃旧队列/旧 worker，在当前循环重建（未执行任务快速失败）。
"""
import asyncio
import threading
from typing import Any, Callable, Coroutine, List, Optional

from utils.logger import setup_logger

logger = setup_logger("pet_task_queue")


class PetTask:
    """队列任务：工厂函数产出实际协程，future 绑定提交方的事件循环"""

# @link:block FnModulesDesktopPetTaskQueueInit_11584a = Structure
    def __init__(self, kind: str, factory: Callable[[], Coroutine[Any, Any, Any]]):
        self.kind = kind
        self.factory = factory
        try:
            loop = asyncio.get_running_loop()
            self.future: Optional[asyncio.Future] = loop.create_future()
        except RuntimeError:
            self.future = None
        self._task: Optional[asyncio.Task] = None  # worker 启动后指向执行任务

# @link:block FnModulesDesktopPetTaskQueueCancel_59b4be = Structure
    def cancel(self) -> None:
        """取消任务（排队中/执行中均可）"""
        if self.future is not None and not self.future.done():
            self.future.cancel()
        if self._task is not None and not self._task.done():
            self._task.cancel()

# @link:block FnModulesDesktopPetTaskQueueSetResult_eaeaae = Structure
    def _set_result(self, result: Any) -> None:
        try:
            if self.future is not None and not self.future.done():
                self.future.set_result(result)
        except (asyncio.QueueFull, asyncio.QueueEmpty, asyncio.InvalidStateError, RuntimeError) as _swallowed_err:
            logger.debug(f"[_set_result] ignored Exception: {_swallowed_err}") # 提交方循环已关闭等场景：结果无人接收，静默丢弃

# @link:block FnModulesDesktopPetTaskQueueSetException_5b08dc = Structure
    def _set_exception(self, exc: BaseException) -> None:
        try:
            if self.future is not None and not self.future.done():
                self.future.set_exception(exc)
        except (asyncio.QueueFull, asyncio.QueueEmpty, asyncio.InvalidStateError, RuntimeError) as _swallowed_err:
            logger.debug(f"[_set_exception] ignored Exception: {_swallowed_err}")

# @link:block FnModulesDesktopPetTaskQueueExecute_800391 = Structure
    async def execute(self) -> None:
        """worker 调用：运行工厂协程并把结果/异常转写到提交方 future"""
        if self.future is not None and self.future.cancelled():
            return
        self._task = asyncio.current_task()
        try:
            result = await self.factory()
            self._set_result(result)
        except asyncio.CancelledError:
            if self.future is not None and not self.future.done():
                self.future.cancel()
            raise
        except Exception as e:
            self._set_exception(e)
        finally:
            self._task = None


class PetTaskQueue:
    """桌宠串行任务队列（单例）——类消息队列式消费，不并发"""

    _instance: Optional["PetTaskQueue"] = None
    _lock = threading.Lock()

# @link:block FnModulesDesktopPetTaskQueueInit_7d5010 = Structure
    def __init__(self):
        self._queue: Optional[asyncio.Queue] = None
        self._worker: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._running_kind = ""  # 当前正在执行的任务类型（诊断用）
        self._current_task: Optional[PetTask] = None

# @link:block FnModulesDesktopPetTaskQueueGetInstance_bbb149 = Structure
    @classmethod
    def get_instance(cls) -> "PetTaskQueue":
        """端口优先取桌宠任务队列：接管 ``pet_task_queue`` 端口 = 换掉全部调用点。

        内置单例挪进 ``_builtin_instance``，bootstrap 给这条端口的 provider 指的也是
        它 —— 指回本函数就是 端口→本函数→端口 的一调用即递归，那种接线由
        scripts/seam_catalogue.py 在生成目录时判错。
        """
        from infra.tool_manager.service_registry import get_capability

        factory = get_capability("pet_task_queue")
        if factory is not None:
            return factory()
        return cls._builtin_instance()

# @link:block FnModulesDesktopPetTaskQueueBuiltinInstance_87483e = Structure
    @classmethod
    def _builtin_instance(cls) -> "PetTaskQueue":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    # ── 对外接口 ──

    def preempt_kinds(self, kinds: tuple[str, ...] = ("auto_think",)) -> bool:
        """打断当前正在执行或排队中的指定类型后台循环任务，避免持续循环堵死新的用户输入。"""
        preempted = False
        cur = getattr(self, "_current_task", None)
        if cur is not None and self._running_kind in kinds:
            cur.cancel()
            preempted = True
        q = self._queue
        if q is not None:
            kept: List[PetTask] = []
            while True:
                try:
                    t = q.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if t.kind in kinds:
                    t.cancel()
                    preempted = True
                    q.task_done()
                else:
                    q.task_done()
                    kept.append(t)
            for t in kept:
                q.put_nowait(t)
        if preempted:
            logger.info(f"[Pet] 用户新消息到达，已中断后台持续循环任务 ({','.join(kinds)})")
        return preempted

    def preempt_auto_think(self) -> bool:
        """用户主动说话或发送消息时，立即打断正在进行的后台主动思考与后台持续循环。"""
        return self.preempt_kinds(("auto_think", "chat_loop"))

# @link:block FnModulesDesktopPetTaskQueueSubmit_f39f65 = Structure
    async def submit(self, kind: str, factory: Callable[[], Coroutine[Any, Any, Any]]) -> Optional[asyncio.Future]:
        """入队一个任务，返回绑定调用方循环的 Future（await 它拿结果）。

        kind 仅用于日志与抢占策略（chat / stream / chat_loop / auto_think ...）。
        """
        self._ensure_worker()
        if kind in ("chat", "stream"):
            self.preempt_kinds(("auto_think", "chat_loop"))
        elif kind == "chat_loop":
            self.preempt_kinds(("auto_think", "chat_loop", "stream"))
        task = PetTask(kind, factory)
        assert self._queue is not None
        depth = self._queue.qsize()
        if depth:
            logger.info(f"[Pet] 任务入队 kind={kind} 排队中={depth}（串行等待前序任务）")
        self._queue.put_nowait(task)
        if task.future is not None:
            # 反向引用：提交方（如 SSE 断开）可通过 future 找到任务并取消
            task.future._pet_task = task  # type: ignore[attr-defined]
        return task.future

# @link:block FnModulesDesktopPetTaskQueuePending_96c26e = Structure
    def pending(self) -> int:
        try:
            return self._queue.qsize() if self._queue else 0
        except (asyncio.QueueFull, asyncio.QueueEmpty, asyncio.InvalidStateError, RuntimeError):
            return 0

    # ── worker ──

# @link:block FnModulesDesktopPetTaskQueueShutdown_eccda6 = Structure
    def shutdown(self) -> None:
        """停掉 worker、清空队列（桌宠 stop / 事件循环切换时调用）

        不取消 worker 的话，它会在循环关闭后作为 pending task 被 GC，
        打出 `Task was destroyed but it is pending` + `Event loop is closed`，
        单例还会一直引用已死的循环。
        """
        worker, self._worker = self._worker, None
        q, self._queue = self._queue, None
        cur, self._current_task = self._current_task, None
        self._loop = None
        self._running_kind = ""
        if cur is not None:
            try:
                cur.cancel()
            except RuntimeError:
                logger.debug("[Pet] 当前任务所在事件循环已关闭，取消未送达")
        if q is not None:
            abandoned: List[PetTask] = []
            while True:
                try:
                    abandoned.append(q.get_nowait())
                except asyncio.QueueEmpty:
                    break
            for t in abandoned:
                logger.warning(f"[Pet] 队列关闭，丢弃未执行任务 kind={t.kind}")
                t._set_exception(RuntimeError("pet task queue shut down"))
        if worker is not None and not worker.done():
            try:
                worker.cancel()
            except RuntimeError:
                # 旧循环已关闭：cancel 无法投递，任务只能等 GC（原因见 docstring）
                logger.debug("[Pet] worker 所在事件循环已关闭，取消未送达")

# @link:block FnModulesDesktopPetTaskQueueEnsureWorker_45653e = Structure
    def _ensure_worker(self) -> None:
        """确保 worker 在当前事件循环上运行；换循环时废弃旧 worker 重建"""
        loop = asyncio.get_running_loop()
        if self._worker is not None and self._worker.done():
            self._worker = None
        if self._queue is not None and self._loop is loop and self._worker is not None:
            return
        # 换循环（或首次调用）：旧 worker/旧队列必须显式收尾，否则变成 pending task
        if self._queue is not None or self._worker is not None:
            self.shutdown()
        self._queue = asyncio.Queue()
        self._loop = loop
        self._worker = loop.create_task(self._run_worker(self._queue))

# @link:block FnModulesDesktopPetTaskQueueRunWorker_4fcb6b = Structure
    async def _run_worker(self, q: Optional[asyncio.Queue] = None) -> None:
        """单一消费者：FIFO 逐个执行，同一时间只跑一个任务"""
        queue = q if q is not None else self._queue
        assert queue is not None
        while True:
            task = await queue.get()
            # 排队中被取消的任务直接跳过（future 已取消 = 提交方不再需要结果）
            if task.future is not None and task.future.cancelled():
                queue.task_done()
                continue
            self._running_kind = task.kind
            self._current_task = task
            # 每个任务独立 task 运行：单个任务被取消（SSE 断开）不影响 worker；
            # 同步绑定 task._task 消除 create_task 到 execute 启动之间的取消竞态窗口
            job = asyncio.create_task(task.execute())
            task._task = job
            try:
                await asyncio.wait({job})
            except asyncio.CancelledError:
                # worker 自身被取消（事件循环关停）→ 连同正在执行的任务一起退出，
                # 绝不能吞掉取消继续循环（否则 asyncio.run 关停时 _cancel_all_tasks 永远等不完）
                job.cancel()
                if self._queue is queue:
                    self._running_kind = ""
                    self._current_task = None
                raise
            except Exception as e:
                logger.error(f"[Pet] 任务执行失败 kind={task.kind}: {e}")
            finally:
                if self._queue is queue:
                    self._running_kind = ""
                    self._current_task = None
                queue.task_done()
