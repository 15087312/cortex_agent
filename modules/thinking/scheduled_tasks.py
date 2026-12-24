"""会话定时任务 — 每会话独立，到点调用逻辑（action 可注册扩展）

借鉴 DeterminFlow cron：
- 调度类型：HH:MM(每天) / interval(每N分钟) / once(单次) / cron(简化"分 时")
- 配置存会话 metadata_json.scheduled_tasks: {"tasks": [{"id","schedule","enabled","action","prompt"}]}
- 触发时调用 action 处理器（默认 chat：直接调模型生成定时提醒 → 注入会话 → 推送）
- 执行状态记录到任务配置（last_run / last_status）
"""
import asyncio
import threading
import time
from datetime import datetime
from typing import Callable, Optional

from utils.logger import setup_logger

logger = setup_logger("scheduled_tasks")

JITTER_MINUTES = 5
SCAN_INTERVAL = 30


class ScheduledTaskManager:
# @link:block FnModulesThinkingScheduledTasksInit_4073cc = Structure
    def __init__(self):
        self._handlers: dict = {}
        self._last_fired: dict = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.register_handler("chat", self._handle_chat)

# @link:block FnModulesThinkingScheduledTasksRegisterHandler_f6c59c = Structure
    def register_handler(self, action: str, handler: Callable) -> None:
        """注册定时任务逻辑：action -> async handler(session_id, task)"""
        self._handlers[action] = handler

# @link:block FnModulesThinkingScheduledTasksStart_805234 = Structure
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="scheduled-tasks")
        self._thread.start()
        logger.info("会话定时任务已启动")

# @link:block FnModulesThinkingScheduledTasksStop_656440 = Structure
    def stop(self) -> None:
        self._stop.set()

# @link:block FnModulesThinkingScheduledTasksLoop_af9e1a = Structure
    def _loop(self) -> None:
        while not self._stop.wait(SCAN_INTERVAL):
            try:
                # 优先调度到主事件循环执行，避免跨循环操作 ConnectionManager / WebSocket / SSE Queue
                main_loop = None
                try:
                    from modules.thinking import api_stream
                    main_loop = getattr(api_stream, "_main_event_loop", None)
                except (ImportError, TypeError, ValueError, KeyError, AttributeError):
                    main_loop = None
                if main_loop is not None and not main_loop.is_closed() and main_loop.is_running():
                    fut = asyncio.run_coroutine_threadsafe(self._scan(), main_loop)
                    fut.result(timeout=60)
                else:
                    asyncio.run(self._scan())
            except Exception as e:
                logger.warning(f"定时任务扫描失败，本轮提醒可能未触发: {e}", exc_info=True)

# @link:block FnModulesThinkingScheduledTasksScan_0f9673 = Structure
    async def _scan(self) -> None:
        from modules.database.session_repo import get_session_repo
        repo = get_session_repo()
        try:
            sessions = repo.get_all_sessions(limit=200)
        except Exception as e:
            logger.warning(f"会话列表获取失败，定时任务不会执行: {e}")
            return
        now = datetime.now()
        for s in sessions:
            sid = s.get("session_id") if isinstance(s, dict) else getattr(s, "session_id", "")
            if not sid:
                continue
            try:
                cfg = repo.get_scheduled_tasks(sid)
                for task in (cfg.get("tasks") or []):
                    if not task.get("enabled"):
                        continue
                    if self._due(sid, task, now):
                        await self._fire(sid, task)
            except Exception as e:
                logger.warning(f"会话 {sid[:8]} 定时任务失败: {e}")

    # ── 调度判定（DeterminFlow 式）──

# @link:block FnModulesThinkingScheduledTasksDue_01917f = Structure
    def _due(self, session_id: str, task: dict, now: datetime) -> bool:
        sched = task.get("schedule", task.get("time"))
        if isinstance(sched, str) and ":" in str(sched):
            return self._due_daily(session_id, task, sched, now)
        if isinstance(sched, dict):
            kind = sched.get("kind")
            if kind == "interval":
                return self._due_interval(session_id, task, sched.get("every_minutes", 30), now)
            if kind == "once":
                return self._due_once(session_id, task, sched.get("at", ""), now)
            if kind == "cron":
                return self._due_cron(session_id, task, sched.get("expr", ""), now)
        return False

# @link:block FnModulesThinkingScheduledTasksDueDaily_f4b96f = Structure
    def _due_daily(self, session_id: str, task: dict, hhmm: str, now: datetime) -> bool:
        try:
            h, m = map(int, str(hhmm).split(":"))
        except (ValueError, TypeError):
            return False
        now_min = now.hour * 60 + now.minute
        target_min = h * 60 + m
        key = (session_id, task.get("id") or str(hhmm))
        today = now.date().isoformat()
        with self._lock:
            if self._last_fired.get(key) == today:
                return False
            if abs(now_min - target_min) <= JITTER_MINUTES:
                self._last_fired[key] = today
                return True
        return False

# @link:block FnModulesThinkingScheduledTasksDueInterval_50f128 = Structure
    def _due_interval(self, session_id: str, task: dict, every_minutes: int, now: datetime) -> bool:
        key = (session_id, task.get("id") or "interval")
        interval_sec = max(1, int(every_minutes or 30)) * 60
        with self._lock:
            last = self._last_fired.get(key)
            if last is None or (now.timestamp() - last) >= interval_sec:
                self._last_fired[key] = now.timestamp()
                return True
        return False

# @link:block FnModulesThinkingScheduledTasksDueOnce_aa0e89 = Structure
    def _due_once(self, session_id: str, task: dict, at: str, now: datetime) -> bool:
        key = (session_id, task.get("id") or "once")
        with self._lock:
            if self._last_fired.get(key):
                return False
            if not at:
                return False
            # "HH:MM"（今天）± jitter
            if ":" in at and "-" not in at:
                try:
                    h, m = map(int, at.split(":"))
                except (ValueError, TypeError):
                    return False
                now_min = now.hour * 60 + now.minute
                target_min = h * 60 + m
                if abs(now_min - target_min) <= JITTER_MINUTES:
                    self._last_fired[key] = now.timestamp()
                    return True
                return False
            # ISO 日期时间：单次执行
            try:
                target = datetime.fromisoformat(at)
                if now >= target:
                    self._last_fired[key] = now.timestamp()
                    return True
            except (ValueError, TypeError):
                return False
        return False

# @link:block FnModulesThinkingScheduledTasksDueCron_9e5ac7 = Structure
    def _due_cron(self, session_id: str, task: dict, expr: str, now: datetime) -> bool:
        key = (session_id, task.get("id") or "cron")
        minute_mark = now.strftime("%Y%m%d%H%M")
        try:
            parts = str(expr or "").strip().split()
            if len(parts) == 2:
                min_pat, hour_pat = parts[0], parts[1]
                min_ok = min_pat == "*" or str(now.minute) == min_pat
                hour_ok = hour_pat == "*" or str(now.hour) == hour_pat
                with self._lock:
                    if min_ok and hour_ok and self._last_fired.get(key) != minute_mark:
                        self._last_fired[key] = minute_mark
                        return True
        except (TypeError, ValueError, KeyError, AttributeError) as _swallowed_err:
            logger.debug(f"[_due_cron] ignored Exception: {_swallowed_err}")
        return False

    # ── 执行 ──

# @link:block FnModulesThinkingScheduledTasksFire_fbc0c3 = Structure
    async def _fire(self, session_id: str, task: dict) -> None:
        action = task.get("action", "chat")
        handler = self._handlers.get(action)
        if not handler:
            logger.warning(f"定时任务未知 action: {action} (session={session_id[:8]})")
            self._mark_run(session_id, task, "error")
            return
        try:
            result = await handler(session_id, task)
            if result == "skipped":
                # handler 主动跳过（如全局主动搭话关闭）→ 记录 skipped，不算 success
                self._mark_run(session_id, task, "skipped")
                logger.debug(f"[定时任务] session={session_id[:8]} action={action} 已跳过（未发送）")
            else:
                self._mark_run(session_id, task, "success")
                logger.info(f"[定时任务] session={session_id[:8]} action={action} 已执行")
        except Exception as e:
            self._mark_run(session_id, task, "error")
            logger.error(f"[定时任务] action={action} 失败: {e}")

# @link:block FnModulesThinkingScheduledTasksMarkRun_49ffe3 = Structure
    def _mark_run(self, session_id: str, task: dict, status: str) -> None:
        try:
            from modules.database.session_repo import get_session_repo
            repo = get_session_repo()
            cfg = repo.get_scheduled_tasks(session_id)
            for t in (cfg.get("tasks") or []):
                if t.get("id") == task.get("id"):
                    t["last_run"] = datetime.now().strftime("%m-%d %H:%M")
                    t["last_status"] = status
                    break
            repo.set_scheduled_tasks(session_id, cfg)
        except Exception as _swallowed_err:
            logger.debug(f"[_mark_run] ignored Exception: {_swallowed_err}")

    # ── 默认 action: chat —— 直接调用模型生成定时提醒 → 注入会话 → 推送 ──

# @link:block FnModulesThinkingScheduledTasksHandleChat_b5a7ae = Structure
    async def _handle_chat(self, session_id: str, task: dict) -> Optional[str]:  # type: ignore[return]
        """定时提醒：独立调模型生成简短消息（原主动搭话链路已移除）"""
        prompt = task.get("prompt") or "现在是定时任务时间，请自然地向用户说一句话（简短自然，1-2 句）。"
        agent_type = task.get("agent_type") or ""
        tier = "large"
        if agent_type:
            try:
                from config.prompts.loader import get_loader
                roles = (get_loader().load("roles") or {}).get("roles") or {}
                tier = (roles.get(agent_type) or {}).get("tier", "large")
            except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as _swallowed_err:
                logger.debug(f"[_handle_chat] ignored Exception: {_swallowed_err}")
        from modules.thinking.model_factory import get_model_factory
        from infra.model.base_model import ChatMessage
        from modules.thinking.frontend_channel import generate_and_push

# @link:block FnModulesThinkingScheduledTasksGen_17f825 = Structure
        async def _gen() -> str:
            factory = get_model_factory()
            factory.ensure_ready()
            client = factory.get_client(tier)
            resp = await client.chat([
                ChatMessage(role="system", content="你是助手，正在执行用户设定的定时提醒任务，回复应简短自然（1-2 句）。"),
                ChatMessage(role="user", content=prompt),
            ])
            return (resp.message.content or "").strip() if resp and resp.message else ""

        # 统一出口：握手（前端不可达则跳过 LLM）→ 生成 → 持久化 → 推送
        await generate_and_push(
            session_id,
            _gen,
            msg_type="proactive",
            event="scheduled_task",
            role="assistant",
        )


_manager: Optional[ScheduledTaskManager] = None


# @link:block FnModulesThinkingScheduledTasksGetTaskManager_32de3b = Structure
def get_task_manager() -> ScheduledTaskManager:
    """端口优先取定时任务管理器：接管 ``task_manager`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_task_manager`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("task_manager")
    if factory is None:
        return _default_task_manager()
    return factory()


# @link:block FnModulesThinkingScheduledTasksDefaultTaskManager_855c40 = Structure
def _default_task_manager() -> ScheduledTaskManager:
    global _manager
    if _manager is None:
        _manager = ScheduledTaskManager()
    return _manager
