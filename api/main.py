"""
FastAPI 主入口 - 挂载所有模块的路由、全局中间件
"""
# 计时器必须最先导入：它的 _T0 取模块导入时刻，越早越接近进程起点。
from utils.startup_timer import mark as _startup_mark

from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel
from contextlib import AsyncExitStack, asynccontextmanager
import os
import sys
import threading
import time
import uuid
import hmac
import asyncio
from pathlib import Path
from typing import Optional

from infra.errors import (
    ErrorCode, error_response, AppError,
)
from cortex.version import __version__ as _CORTEX_VERSION
from infra.component_paths import ensure_components_on_path as _ensure_components_on_path
from infra.watchdog import enable as _enable_orphan_watchdog

# 用户下载的前置组件（~/.cortex/components）注入 sys.path：打包态没有可写安装目录，
# 组件由设置页「下载」按钮装到用户目录，须在其余模块导入前生效。
try:
    _ensure_components_on_path()
except OSError as _swallowed_err:
    import logging as _logging
    _logging.getLogger("api_main").warning("[module] 路径初始化 OSError: %s", _swallowed_err)

# 防残留: 若启动本后端的 cortex 父进程被强杀，自动退出避免孤儿进程
try:
    _enable_orphan_watchdog()
except (OSError, RuntimeError, ValueError, TypeError) as _swallowed_err:
    # logger 在文件下方才初始化（依赖 config.settings）。这里直接引用它会抛
    # NameError，把真正的 watchdog 故障掩盖掉，所以异常分支必须自足。
    import logging as _logging
    _logging.getLogger("api_main").warning("[module] 孤儿看门狗启用失败，卫星进程可能无法自动退出: %s", _swallowed_err)
from infra.data_process.api import router as data_process_router
from infra.tool_manager.api import router as tool_router
from modules.thinking.chat_gateway import router as stream_router
from modules.desktop_pet.api import router as desktop_pet_router
from modules.management.api import router as management_router
from modules.management.sensitive_setup import (
    SENSITIVE_CONFIG_KEYS as _SENSITIVE_CONFIG_KEYS,
    URL_TO_KEY_BINDING as _URL_TO_KEY_BINDING,
    router as sensitive_setup_router,
)
from modules.output_system.api import router as output_router
from modules.output_system.tts import get_tts_output_dir as _get_tts_dir
from modules.security_system.api import router as security_router
from modules.plugins.api import (
    router as builtin_plugins_router,
    stop_all_builtin_plugins,
)
from modules.shared.plugin_authoring_api import router as authored_plugin_router
from config.settings import settings

# 装配：向 infra 能力端口注册业务服务（消除 infra → modules 逆向依赖）
from bootstrap import register_business_capabilities
register_business_capabilities()

from utils.logger import setup_logger

logger = setup_logger("api_main")
_startup_mark("后端模块导入完成")


# @link:block FnApiMainPush_3a1242 = Structure
def _push(stack: AsyncExitStack, dispose) -> None:
    """登记一个收尾回调，异常吞在回调内。

    卸载路径逐步独立：一个组件停不下来不能挡住后面的组件。原 lifespan 的收尾
    清单是每个条目各写一份 try/except，这里把那个约定收到一处。
    """

# @link:block FnApiMainRunner_725535 = Structure
    def _runner() -> None:
        try:
            dispose()
        except (OSError, RuntimeError, ValueError, TypeError) as e:
            logger.debug(
                f"[lifespan] 收尾失败 (非致命) "
                f"{getattr(dispose, '__qualname__', '?')}: {e}"
            )

    stack.callback(_runner)


# @link:block FnApiMainPushAsync_4fbcbd = Structure
def _push_async(stack: AsyncExitStack, dispose) -> None:
    """登记一个协程收尾回调 — 与 ``_push`` 同一条约定，只是回调是 awaitable。

    ``stack.callback`` 只收同步函数，而自制插件的卸载是协程（作用域效应可以是
    async）。失败同样吞在回调内：一个插件卸不下来不能挡住后面的组件。
    """

# @link:block FnApiMainRunner_1201c1 = Structure
    async def _runner() -> None:
        try:
            await dispose()
        except (OSError, RuntimeError, ValueError, TypeError) as e:
            logger.debug(
                f"[lifespan] 收尾失败 (非致命) "
                f"{getattr(dispose, '__qualname__', '?')}: {e}"
            )

    stack.push_async_callback(_runner)


# @link:block FnApiMainApplyPreventSleep_223cc1 = Structure
def _apply_prevent_sleep(enabled: bool) -> None:
    """应用防休眠设置，并把实现拉起的常驻子进程交给进程登记表收编。

    子进程登记由装配层负责（``utils.power`` 不 import infra，否则 utils ⇄ infra
    成环）；收尾已在 shutdown 里统一处理（shutdown_all_children），这里只把孩子交出去。
    实现经 ``prevent_sleep`` 端口取：插件换了机制后，登记收编的必须是新实现那个进程，
    否则内置 caffeinate 的残留会一直留在机器上。
    """
    from utils.power import get_prevent_sleep

    manager = get_prevent_sleep()
    manager.apply(enabled)
    proc = manager.process()
    if proc is not None:
        from infra.process_registry import register

        register(manager.name, proc)


def _register_process_anchor(stack: AsyncExitStack) -> None:
    """进程锚定：写入 PID 文件（跳过 pytest 与同端口已有健康实例），并登记收尾清理。"""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        from infra.watchdog import (
            _parent_alive,
            _read_backend_pid_file,
            clear_backend_pid_file,
            write_backend_pid_file,
        )
        from utils.port_discovery import probe_health, read_backend_port

        _prev_pid = _read_backend_pid_file()
        _my_port = int(os.environ.get("SERVER_PORT", str(settings.SERVER_PORT)))
        _prev_port = read_backend_port()
        _same_port_alive = (
            _prev_pid > 1
            and _prev_pid != os.getpid()
            and _parent_alive(_prev_pid)
            and _prev_port == _my_port
            and probe_health(_prev_port)
        )
        if _same_port_alive:
            logger.warning(
                f"[lifespan] 端口 {_my_port} 已有健康后端运行 (pid={_prev_pid})，保留原 PID 锚点不覆盖"
            )
        else:
            write_backend_pid_file(os.getpid())

# @link:block FnApiMainUnanchorPidFile_cbc7e6 = Structure
            def _unanchor_pid_file() -> None:
                clear_backend_pid_file(os.getpid())

            _push(stack, _unanchor_pid_file)
    except Exception as e:
        logger.warning(f"[lifespan] 进程收尾注册失败，子进程/锚点可能无法清理: {e}", exc_info=True)


def _preload_embedding_and_knowledge() -> None:
    """按配置预加载 Embedding 模型并触发知识库后台增量摄取。"""
    from modules.memory.embedding import get_embedding_engine
    eng = get_embedding_engine()

# @link:block FnApiMainStartKnowledgeWarmup_f82890 = Structure
    def _start_knowledge_warmup() -> None:
        try:
            from modules.knowledge.warmup import start_background_ingest
            if start_background_ingest() is not None:
                logger.info("✓ 知识库后台增量摄取已启动")
        except Exception as e:
            logger.warning(f"知识库后台增量摄取启动失败 (非致命): {e}")

    if not getattr(settings, "EMBEDDING_PRELOAD_ON_STARTUP", True):
        logger.info("✓ Embedding 模型开机预加载已关闭（EMBEDDING_PRELOAD_ON_STARTUP=False），将按需加载")
    elif getattr(settings, "EMBEDDING_PRELOAD_BLOCKING", False):
        logger.debug("开始加载 Embedding 模型...")
        if not eng._load_model():
            raise RuntimeError("Embedding 模型加载失败，无法启动（请检查网络或代理，模型自动下载需要访问 huggingface.co）")
        logger.debug(f"Embedding 模型加载完成，dim={eng.dim}")
        logger.info(f"✓ Embedding 模型已预加载 (dim={eng.dim})")
        _start_knowledge_warmup()
    else:
        import threading as _emb_threading

# @link:block FnApiMainBgPreloadEmbedding_42b11a = Structure
        def _bg_preload_embedding() -> None:
            try:
                if eng._load_model():
                    logger.info(f"✓ Embedding 模型后台预加载完成 (dim={eng.dim})")
                    _start_knowledge_warmup()
                else:
                    logger.warning("Embedding 模型后台预加载失败，将在首次检索时重试或降级为关键词检索")
            except Exception as _emb_err:
                logger.warning(f"Embedding 模型后台预加载异常 (非致命): {_emb_err}")

        _emb_thread = _emb_threading.Thread(
            target=_bg_preload_embedding, name="embedding-preload", daemon=True
        )
        _emb_thread.start()
        logger.info("✓ Embedding 模型与知识库后台预热已启动（非阻塞）")


def _init_error_bus(stack: AsyncExitStack) -> None:
    """初始化全局错误总线 asyncio 处理器。"""
    try:
        from infra.error_bus import get_error_bus
        bus = get_error_bus()
        loop = asyncio.get_running_loop()
        bus.setup_asyncio_handler(loop)
        logger.info("✓ 全局错误总线已初始化")

# @link:block FnApiMainRestoreErrorBus_2195c2 = Structure
        def _restore_error_bus() -> None:
            bus.restore_asyncio_handler(loop)
            logger.info("✓ 全局错误总线 handler 已摘除")

        _push(stack, _restore_error_bus)
    except Exception as e:
        logger.error(f"✗ 全局错误总线初始化失败: {e}")


def _init_error_bus_ws(stack: AsyncExitStack) -> None:
    """注册全局错误总线的前端推送回调（WebSocket ∪ SSE）。"""
    try:
        from infra.error_bus import get_error_bus
        from modules.thinking.api_stream import connection_manager

# @link:block FnApiMainOnError_724dd0 = Structure
        def _on_error(error_type: str, error_msg: str, ctx: dict):
            """错误回调：推送到所有活跃前端出口（WebSocket ∪ SSE）"""
            from modules.thinking.api_stream import _build_event
            for session_id in connection_manager.push_sessions():
                envelope = _build_event(
                    session_id=session_id,
                    msg_type="error",
                    event="system_error",
                    content=error_msg,
                    role="system",
                    data={
                        "error_type": error_type,
                        "error_message": f"[{error_type}] {error_msg}",
                        "module": ctx.get("module", ""),
                        "function": ctx.get("function", ""),
                        "phase": "error",
                    },
                )
                connection_manager.send_json_from_thread(session_id, envelope)
        get_error_bus().set_ws_callback(_on_error)
        _push(stack, lambda: get_error_bus().set_ws_callback(None))
        logger.info("✓ 错误总线 WebSocket 回调已注册")
    except Exception as e:
        logger.warning(f"错误总线 WebSocket 回调注册失败，前端收不到实时错误卡片: {e}", exc_info=True)


def _init_error_bus_and_ws(stack: AsyncExitStack) -> None:
    """兼容入口：初始化全局错误总线 asyncio 处理器与前端推送回调。"""
    _init_error_bus(stack)
    _init_error_bus_ws(stack)


def _start_desktop_pet_and_window(stack: AsyncExitStack) -> None:
    """按开关启动桌宠引擎与 GUI 窗口监管器。"""
    if not settings.DESKTOP_PET_ENABLED:
        return
    try:
        from modules.desktop_pet.pet_engine import PetEngine
        from modules.shared.events import get_event_bus
        _pet_bus = get_event_bus()
        pet = PetEngine.get_instance(_pet_bus)
        pet.start()
        logger.info("✓ 桌宠已启动")

# @link:block FnApiMainStopPet_e6bf48 = Structure
        def _stop_pet() -> None:
            pet.stop()
            logger.info("✓ 桌宠已停止")

        _push(stack, _stop_pet)
    except Exception as e:
        logger.warning(f"桌面宠物启动失败: {e}")

    if _should_auto_launch_pet_window():
        def _auto_launch_pet_window() -> None:
            try:
                from modules.desktop_pet.window_supervisor import get_pet_window_supervisor
                res = get_pet_window_supervisor().start()
                if res.get("ok"):
                    logger.info(f"✓ 桌宠窗口已自动启动 (pid={res.get('pid')})")
                else:
                    logger.warning(f"桌宠窗口自动启动跳过: {res.get('reason')}")
            except Exception as _win_err:
                logger.warning(f"桌宠窗口自动启动失败: {_win_err}")

        _pet_win_timer = threading.Timer(1.5, _auto_launch_pet_window)
        _pet_win_timer.daemon = True
        _pet_win_timer.start()

        def _stop_pet_window() -> None:
            _pet_win_timer.cancel()
            try:
                from modules.desktop_pet.window_supervisor import get_pet_window_supervisor
                get_pet_window_supervisor().shutdown()
            except (ImportError, OSError, RuntimeError) as _exc:
                logger.warning("[_stop_pet_window] 关闭桌宠窗口管理器失败: %s", _exc)

        _push(stack, _stop_pet_window)


def _start_risk_private_purge(stack: AsyncExitStack) -> None:
    """Risk 过期私聊自动清理：启动时清理一次，并挂每小时低频后台维护任务。"""
    import sqlite3 as _sqlite3
    try:
        from modules.database.risk_private_repo import get_risk_private_repo as _get_risk_private_repo

        _purged = _get_risk_private_repo().purge_expired()
        if _purged:
            logger.info(f"✓ 已清理过期 Risk 私聊线程 {_purged} 条")

        async def _risk_private_purge_loop() -> None:
            while True:
                await asyncio.sleep(3600)
                try:
                    cnt = await asyncio.to_thread(_get_risk_private_repo().purge_expired)
                    if cnt:
                        logger.info(f"✓ 定时清理过期 Risk 私聊线程 {cnt} 条")
                except (OSError, _sqlite3.Error, ValueError, RuntimeError) as _purge_err:
                    logger.warning(f"定时清理过期 Risk 私聊失败 (非致命): {_purge_err}")

        _risk_purge_task = asyncio.create_task(_risk_private_purge_loop())

        async def _stop_risk_private_purge() -> None:
            _risk_purge_task.cancel()
            try:
                await _risk_purge_task
            except asyncio.CancelledError:
                pass

        _push_async(stack, _stop_risk_private_purge)
    except (ImportError, OSError, _sqlite3.Error, ValueError) as _risk_purge_init_err:
        logger.warning(f"Risk 过期私聊清理任务初始化失败 (非致命): {_risk_purge_init_err}")


def _apply_startup_system_settings() -> None:
    """启动时应用系统级设置：防休眠 + 开机启动。"""
    try:
        _apply_prevent_sleep(bool(getattr(settings, "prevent_sleep", False)))
    except (OSError, RuntimeError, ValueError, TypeError) as e:
        logger.warning(f"防休眠设置应用失败: {e}", exc_info=True)
    try:
        from utils.autostart import apply as _apply_autostart
        if getattr(settings, "launch_at_startup", False):
            _apply_autostart(True)
    except Exception as e:
        logger.warning(f"开机启动设置应用失败: {e}", exc_info=True)


# @link:block FnApiMainLifespan_bba00f = Structure
@asynccontextmanager
# @link:block App
async def lifespan(app: FastAPI):
    """应用生命周期管理 — 每一步把「怎么撤」登记在「怎么起」旁边。"""
    logger.info("Starting Cortex Agent...")
    from utils.startup_timer import mark as _mark, report as _report
    _mark("后端 lifespan 开始")
    async with AsyncExitStack() as stack:
# @link:block FnApiMainCloseDatabase_d261d9 = Structure
        def _close_database() -> None:
            from modules.database.connection import get_db_manager
            get_db_manager().close()
            logger.info("✓ 数据库连接已关闭")

        _push(stack, _close_database)
        _register_process_anchor(stack)

        try:
            from infra.process_registry import shutdown_all_children
            _push(stack, shutdown_all_children)
        except Exception as e:
            logger.warning(f"[lifespan] 进程收尾注册失败，子进程/锚点可能无法清理: {e}", exc_info=True)

        try:
            from infra.mcp.factory import shutdown_mcp_async
            _push_async(stack, shutdown_mcp_async)
        except Exception as e:
            logger.warning(f"[lifespan] 进程收尾注册失败，子进程/锚点可能无法清理: {e}", exc_info=True)

# @link:block FnApiMainShutdownPetWindows_ccc2fd = Structure
        def _shutdown_pet_windows() -> None:
            from modules.desktop_pet.window_supervisor import get_pet_window_supervisor
            get_pet_window_supervisor().shutdown()
            logger.info("✓ 桌宠窗口监管器已关闭")

        _push(stack, _shutdown_pet_windows)

        # @link:block App_Guard = Guard
        if settings.APP_ENV == "production" and not _SIMPLE_API_KEY:
            logger.error("FATAL: API Key not configured in production mode. Set SIMPLE_API_KEY environment variable.")
            raise RuntimeError("API Key must be configured in production mode")

        settings.validate_production()

        try:
            from pathlib import Path
            base = Path.home() / ".cordex"
            for sub in ("debug", "skills", "plans", "todos", "edits", "memories", "projects"):
                (base / sub).mkdir(parents=True, exist_ok=True)
            logger.info("✓ ~/.cordex/ 本地存储目录已就绪")
        except Exception as e:
            logger.warning(f"~/.cordex/ 目录初始化失败 (非致命): {e}")

        try:
            from utils.screen_capture import init_screen_permission
            init_screen_permission()
        except Exception as e:
            logger.debug(f"屏幕权限检测跳过: {e}")

        try:
            settings._apply_current_memory_lib()
        except Exception as e:
            logger.warning(f"应用当前记忆库失败，沿用旧路径: {e}", exc_info=True)

        _mark(" lifespan 基础初始化完成")

        # @link:block App_Retrieve = Retrieve
        _preload_embedding_and_knowledge()

        try:
            from modules.shared.plugin_authoring import (
                get_default_store,
                load_authored,
                unload_authored,
            )

# @link:block FnApiMainUnloadAuthored_04d741 = Structure
            async def _unload_authored() -> None:
                count = await unload_authored()
                if count:
                    logger.info(f"✓ 自制插件已卸载 {count} 个")

            _push_async(stack, _unload_authored)
            _authored = await load_authored(get_default_store())
            logger.info(f"✓ 自制插件已恢复 {len(_authored)} 个")
        except Exception as e:
            logger.warning(f"自制插件恢复失败 (非致命): {e}")

        try:
            from modules.plugins.cortexflow import start_cortexflow_plugin

            _push_async(stack, stop_all_builtin_plugins)
            if bool(getattr(settings, "CORTEXFLOW_PLUGIN_ENABLED", False)):
                _cf_status = await start_cortexflow_plugin()
                logger.info(
                    f"✓ 内置插件 cortexflow 已启动（提供 {_cf_status['tool_count']} 个工具）"
                )
            else:
                logger.debug("内置插件 cortexflow 默认未启动（按需调用 /plugins/builtin/cortexflow/start 或设 CORTEXFLOW_PLUGIN_ENABLED=true）")
        except Exception as e:
            logger.warning(f"内置插件 cortexflow 启动失败 (非致命): {e}")

        try:
            from modules.thinking.model_factory import get_model_factory
            get_model_factory().ensure_ready()
            logger.debug("模型实例工厂就绪")
            logger.info("✓ 模型实例工厂已就绪")

# @link:block FnApiMainShutdownModels_f4a3ad = Structure
            async def _shutdown_models() -> None:
                # 必须 await close_all：同步 shutdown() 只摘实例不关 aiohttp 会话（Unclosed client session）
                factory = get_model_factory()
                try:
                    res = factory.close_all()
                    if hasattr(res, "__await__"):
                        await res
                except Exception as _close_err:
                    logger.warning(f"关闭模型 aiohttp 会话失败: {_close_err}")
                factory.shutdown()
                try:
                    from modules.security_system.tool_security_gate import close_tool_security_gate
                    await close_tool_security_gate()
                except Exception as _sg_close_err:
                    logger.debug(f"关闭安全门控客户端跳过: {_sg_close_err}")
                logger.info("✓ 模型实例已关闭")

            _push_async(stack, _shutdown_models)
        except Exception as e:
            logger.error(f"✗ 模型调度管理器初始化失败: {e}")

        # @link:block App_Think = Think
        try:
            from modules.thinking.api_stream import initialize_system
            logger.debug("开始初始化流式思考系统...")
            await initialize_system()
            logger.debug("流式思考系统就绪")
            logger.info("✓ 流式思考系统已初始化")
        except Exception as e:
            logger.error(f"✗ 流式思考系统初始化失败: {e}")

        from modules.memory.threshold_extract import maintain_turn_extract_queue

        turn_extract_task = asyncio.create_task(maintain_turn_extract_queue())

        async def stop_turn_extract_recovery() -> None:
            turn_extract_task.cancel()
            await asyncio.gather(turn_extract_task, return_exceptions=True)

        _push_async(stack, stop_turn_extract_recovery)

        # @link:block App_Write = Write
        _init_error_bus(stack)

        # @link:block App_Emit = Emit
        _init_error_bus_ws(stack)

        def _stop_api_log_store():
            from modules.management.api_log_store import ApiLogStore
            inst = getattr(ApiLogStore, "_instance", None)
            if inst is not None:
                inst.stop()
        _push(stack, _stop_api_log_store)

        _start_desktop_pet_and_window(stack)
        _start_risk_private_purge(stack)

        try:
            from modules.thinking.scheduled_tasks import get_task_manager
            task_manager = get_task_manager()
            task_manager.start()
            logger.info("✓ 会话定时任务已启动")

# @link:block FnApiMainStopScheduledTasks_0a3912 = Structure
            def _stop_scheduled_tasks() -> None:
                task_manager.stop()
                logger.info("✓ 会话定时任务已停止")

            _push(stack, _stop_scheduled_tasks)
        except Exception as e:
            logger.warning(f"会话定时任务启动失败: {e}")

        _mark(" lifespan 模型/桌宠/定时任务初始化完成")
        _apply_startup_system_settings()
        _mark(" lifespan MCP 屏幕源启动完成")
        _report("后端启动耗时（到端口就绪前）")
        yield
        logger.info("Shutting down Cortex Agent...")
        try:
            from infra.tool_manager.tools.web_search import close_crawler
            await close_crawler()
        except Exception as _crawler_err:
            logger.debug(f"关闭 crawl4ai 爬虫失败 (非致命): {_crawler_err}")


# ---------------------------------------------------------------------------
# Config API — 安全允许列表（从 Settings._MODIFIABLE_FIELDS 读取）
# ---------------------------------------------------------------------------

_MODIFIABLE_CONFIG_KEYS = settings._MODIFIABLE_FIELDS

# 记忆总结专用模型配置键：变更后需重置内存缓存，下一轮自动按新配置重建
_MEMORY_MODEL_CONFIG_KEYS = {
    "MEMORY_MODEL_API_KEY", "MEMORY_MODEL_API_URL", "MEMORY_MODEL_NAME",
    "MEMORY_MODEL_API_FORMAT", "MEMORY_MODEL_PROVIDER",
    "MEMORY_MODEL_OPENROUTER_SUPPLIER", "MEMORY_MODEL_MAX_TOKENS", "MEMORY_MODEL_TIMEOUT",
}

# 心理活动专用模型配置键（客户端按配置指纹懒重建，不需要全局 reload）
_MENTAL_MODEL_CONFIG_KEYS = {
    "MENTAL_MODEL_API_KEY", "MENTAL_MODEL_API_URL", "MENTAL_MODEL_NAME",
    "MENTAL_MODEL_API_FORMAT", "MENTAL_MODEL_PROVIDER",
    "MENTAL_MODEL_OPENROUTER_SUPPLIER", "MENTAL_MODEL_MAX_TOKENS",
    "MENTAL_MODEL_TEMPERATURE", "MENTAL_MODEL_TIMEOUT",
}

# 主模型配置键：变更后需重建模型实例（客户端在构造时读取配置）
_MODEL_CONFIG_KEYS = {
    "LARGE_MODEL_API_KEY", "LARGE_MODEL_API_URL", "LARGE_MODEL_NAME", "LARGE_MODEL_API_FORMAT",
    "LARGE_MODEL_PROVIDER", "LARGE_MODEL_CONTEXT_LENGTH", "LARGE_MODEL_MAX_TOKENS", "LARGE_MODEL_OPENROUTER_SUPPLIER",
    "MEDIUM_MODEL_API_KEY", "MEDIUM_MODEL_API_URL", "MEDIUM_MODEL_NAME",
    "MEDIUM_MODEL_PROVIDER", "MEDIUM_MODEL_CONTEXT_LENGTH", "MEDIUM_MODEL_MAX_TOKENS", "MEDIUM_MODEL_OPENROUTER_SUPPLIER",
    "SMALL_MODEL_API_KEY", "SMALL_MODEL_API_URL", "SMALL_MODEL_NAME",
    "SMALL_MODEL_PROVIDER", "SMALL_MODEL_CONTEXT_LENGTH", "SMALL_MODEL_MAX_TOKENS", "SMALL_MODEL_OPENROUTER_SUPPLIER",
    *_MEMORY_MODEL_CONFIG_KEYS,
}


app = FastAPI(
    title="Cortex Agent",
    description="类人智能架构系统 API",
    version=_CORTEX_VERSION,
    lifespan=lifespan
)

# ── TTS 音频输出静态挂载（/speech 生成的 mp3 通过 /audio/ 对外提供） ──
# check_dir=False：目录不存在时不崩溃启动，由 TTSEngine 首次合成时创建
_tts_dir = _get_tts_dir()
_tts_dir.mkdir(parents=True, exist_ok=True)
app.mount("/audio", StaticFiles(directory=str(_tts_dir), check_dir=False), name="audio")

# ── 桌宠静态挂载（Live2D 需经 http 加载 wasm，file:// 会被 Chromium 阻止） ──
_PET_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend", "pet")
if os.path.isdir(_PET_DIR):
    app.mount("/pet", StaticFiles(directory=_PET_DIR), name="pet")

# ── 自定义表情包静态挂载（data/stickers/，只读） ──
_STICKERS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "stickers")
os.makedirs(_STICKERS_DIR, exist_ok=True)
app.mount("/stickers", StaticFiles(directory=_STICKERS_DIR, check_dir=False), name="stickers")

# ── Dashboard 静态文件 ──
_DASHBOARD_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard")

# @link:block FnApiMainServeDashboard_3b486f = Structure
@app.get("/dashboard", response_class=HTMLResponse)
@app.get("/dashboard/", response_class=HTMLResponse)
async def serve_dashboard():
    """因果图可视化 Dashboard"""
    index_path = os.path.join(_DASHBOARD_DIR, "causal_graph.html")
    if os.path.exists(index_path):
        with open(index_path, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    return HTMLResponse(content="<h1>Dashboard not found</h1>", status_code=404)

# SEC-14: HTTPS redirect middleware (production only)
if settings.APP_ENV == "production" and getattr(settings, 'ENABLE_HTTPS_REDIRECT', False):
# @link:block FnApiMainHttpsRedirect_e9d4e4 = Structure
    @app.middleware("http")
    async def https_redirect(request: Request, call_next):
        if request.url.scheme == "http":
            url = str(request.url).replace("http://", "https://", 1)
            return RedirectResponse(url, status_code=301)
        return await call_next(request)

# SEC-14: CORS 中间件 - 限制允许的源
allowed_cors_origins = [o.strip() for o in settings.ALLOWED_CORS_ORIGINS.split(",") if o.strip()]
# 在生产环境中，确保只配置可信域名
if settings.APP_ENV == "production" and len(allowed_cors_origins) == 0:
    logger.warning("CORS origins not configured in production, using secure defaults")
    allowed_cors_origins = []  # 生产环境默认关闭 CORS

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key", "Authorization", "X-Request-ID", "X-Trace-Id", "X-Request-Seq"],
)

# ---------------------------------------------------------------------------
# API Key 认证中间件
# ---------------------------------------------------------------------------

_SIMPLE_API_KEY = settings.SIMPLE_API_KEY
# 单一 fail-closed 鉴权策略（取代原先叠加的 4 套白名单与 _sensitive_write 补丁）
# 1) 仅限只读 GET/HEAD 的公开端点（健康检查、发现文档、法律/许可声明、看板）
_PUBLIC_READ_PATHS = frozenset({
    "/", "/health", "/docs", "/openapi.json", "/redoc", "/favicon.ico",
    "/system/licenses", "/system/legal",
    "/.well-known/agent.json",
    "/dashboard", "/dashboard/",
})
# 2) 仅限只读 GET/HEAD 的静态资源前缀（/audio/ 独立走短期签名或凭据鉴权，不再匿名公开）
_PUBLIC_STATIC_PREFIXES = ("/docs/", "/redoc/", "/pet/", "/stickers/")
# 3) 本机会话换取入口：放行至处理器内，由其强制校验 loopback + local_origin + X-Cortex-Bridge
_SESSION_BOOTSTRAP_PATH = "/config/client-session"
_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _should_auto_launch_pet_window() -> bool:
    """判断当前运行环境是否应自动拉起桌宠 GUI 窗口（测试/禁用不自动拉起；打包版通过 --pet-window 子进程启动）。"""
    if os.environ.get("CORTEX_DISABLE_PET", "0") == "1":
        return False
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return False
    return True


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


# @link:block FnApiMainIsLoopbackClient_30a103 = Structure
def _is_loopback_client(request: Request) -> bool:
    """判断请求是否来自本机回环（校验 X-Forwarded-For 所有跳均为回环，防止客户端伪造最左端 127.0.0.1）。"""
    xff = (request.headers.get("X-Forwarded-For") or "").strip()
    if xff:
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        # 只要转发链中存在任意非回环 IP（含代理追加在最右端的真实远程来源），一律判为非回环
        if any(h not in _LOOPBACK_HOSTS for h in hops):
            return False
    client = getattr(request, "client", None)
    host = (getattr(client, "host", "") or "").strip()
    return host in _LOOPBACK_HOSTS


def _is_cross_site_browser_request(request: Request) -> bool:
    """拒绝来自恶意网页的跨站请求（即使目标为本机回环）。"""
    from infra.local_session import local_origin

    fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if fetch_site == "cross-site":
        return True
    origin = (request.headers.get("Origin") or "").strip()
    if origin and not local_origin(origin):
        return True
    return False


# @link:block FnApiMainApiKeyMiddleware_c74ee8 = Structure
@app.middleware("http")
async def api_key_middleware(request: Request, call_next):
    # CORS 预检请求不携带自定义认证头，交由 CORSMiddleware 处理
    if request.method == "OPTIONS":
        return await call_next(request)

    path = request.url.path
    method = request.method.upper()
    is_loopback = _is_loopback_client(request)

    # 桌面操控与键鼠/截屏端点：仅限本机回环（后续仍走统一凭证校验）
    if (path.startswith("/stream/pet/skydive/") or path.startswith("/output/")) and not is_loopback:
        return JSONResponse(status_code=403, content={"detail": "桌面操作仅限本机"})

    # TTS 音频静态资源：支持短期 HMAC 预签名 URL（<audio> 免请求头零摩擦）或标准凭据，强制 private, no-store
    if method in ("GET", "HEAD") and path.startswith("/audio/"):
        from infra.local_session import trusted_proxy, valid, verify_audio_signature
        audio_name = path[len("/audio/"):]
        q_exp = request.query_params.get("exp", "")
        q_sig = request.query_params.get("sig", "")
        api_key = request.headers.get("X-API-Key", "")
        auth_ok = False
        if verify_audio_signature(audio_name, q_exp, q_sig, api_key=_SIMPLE_API_KEY):
            auth_ok = True
        elif not _SIMPLE_API_KEY:
            force_fail_closed = bool(getattr(settings, "AUTH_FAIL_CLOSED", False))
            auth_ok = (not force_fail_closed) and is_loopback and (not _is_cross_site_browser_request(request))
        else:
            if api_key.isascii() and hmac.compare_digest(api_key, _SIMPLE_API_KEY):
                auth_ok = True
            elif is_loopback and valid(api_key, "ui", _SIMPLE_API_KEY):
                auth_ok = True
            elif is_loopback and not _is_cross_site_browser_request(request) and trusted_proxy(request.headers):
                auth_ok = True
        if not auth_ok:
            return JSONResponse(
                status_code=401,
                content=error_response(ErrorCode.UNAUTHORIZED, "音频访问未授权或签名已过期").model_dump(),
            )
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    # 公开只读 GET/HEAD 端点与静态资源（绝不放行任何写方法）
    if method in ("GET", "HEAD") and (
        path in _PUBLIC_READ_PATHS or path.startswith(_PUBLIC_STATIC_PREFIXES)
    ):
        return await call_next(request)

    # 本机会话换取端点：交由处理器自行强校验 loopback + local_origin + X-Cortex-Bridge
    if method == "POST" and path == _SESSION_BOOTSTRAP_PATH:
        return await call_next(request)

    # 所有写请求强制拦截跨站浏览器来源（防 CSRF / 恶意网页打本机端口）
    if method in _STATE_CHANGING_METHODS and _is_cross_site_browser_request(request):
        return JSONResponse(
            status_code=403,
            content=error_response(ErrorCode.FORBIDDEN, "拒绝跨站来源请求").model_dump(),
        )

    # 本机桌宠组件排除区上报：仅限本机回环且非跨站浏览器来源
    if method == "POST" and path == "/stream/pet/skydive/v2/exclude-regions" and is_loopback:
        return await call_next(request)

    from infra.local_session import trusted_proxy, valid

    # 未配置 API Key 时：仅本机回环（且未开启 AUTH_FAIL_CLOSED）放行；
    # 所有非回环远程来源强制 fail-closed 拒绝，并拦截跨站浏览器请求。
    if not _SIMPLE_API_KEY:
        force_fail_closed = bool(getattr(settings, "AUTH_FAIL_CLOSED", False))
        if force_fail_closed or not is_loopback:
            logger.warning(
                "API Key 未配置且拒绝非受信任来源访问 (fail-closed): host=%s path=%s",
                getattr(getattr(request, "client", None), "host", ""),
                path,
            )
            return JSONResponse(
                status_code=401,
                content=error_response(ErrorCode.UNAUTHORIZED, "未配置 API Key，已按 fail-closed 策略拒绝访问").model_dump(),
            )
        if _is_cross_site_browser_request(request):
            return JSONResponse(
                status_code=403,
                content=error_response(ErrorCode.FORBIDDEN, "拒绝跨站来源请求").model_dump(),
            )
        return await call_next(request)

    # 已配置 API Key 时：默认 fail-closed，必须提供以下三种有效凭证之一：
    # 1) 静态 X-API-Key（hmac.compare_digest）
    # 2) /config/client-session 签发的短期 ui 会话令牌
    # 3) 本机 Qt/代理持有的每用户凭据 X-Cortex-Bridge（仅限回环且非跨站浏览器请求）
    api_key = request.headers.get("X-API-Key", "")
    if api_key.isascii() and hmac.compare_digest(api_key, _SIMPLE_API_KEY):
        return await call_next(request)
    if is_loopback and valid(api_key, "ui", _SIMPLE_API_KEY):
        return await call_next(request)
    if is_loopback and not _is_cross_site_browser_request(request) and trusted_proxy(request.headers):
        return await call_next(request)

    return JSONResponse(
        status_code=401,
        content=error_response(ErrorCode.UNAUTHORIZED, "未授权访问").model_dump(),
    )


# 请求 ID 中间件
# @link:block FnApiMainRequestIdMiddleware_80239f = Structure
@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    request_id = str(uuid.uuid4())[:12]
    request.state.request_id = request_id
    start_time = time.time()
    response = await call_next(request)
    process_time = time.time() - start_time
    response.headers["X-Process-Time"] = str(process_time)
    response.headers["X-Request-ID"] = request_id
    return response


# 日志中间件
# @link:block FnApiMainLoggingMiddleware_8a48bf = Structure
@app.middleware("http")
async def logging_middleware(request: Request, call_next):
    logger.debug(f"{request.method} {request.url.path}")
    response = await call_next(request)
    return response


# 限流中间件（单进程内存计数，--workers 强制为 1）
request_counts: dict = {}
_request_counter_ref: list = [0]
_rate_limit_lock = asyncio.Lock()
_TRUSTED_PROXIES = {"127.0.0.1", "::1"}  # Q-7: Whitelist of trusted reverse proxies (IPv4 + IPv6)
_MAX_RATE_LIMIT_KEYS = 10000  # 防止内存泄漏：最多跟踪的 IP:minute 组合数
# 高频本地轮询端点跳过限流（桌宠轮询/健康检查/前端初始化等只读查询，与 _API_GET_IGNORE 对齐）
_RATE_LIMIT_WHITELIST_PATHS = (
    "/stream/pet/move", "/stream/pet/last-reply", "/stream/pet/events",
    "/stream/status", "/stream/sessions",
    "/config", "/health", "/metrics", "/dashboard", "/dashboard/",
)


# 每处理 500 次请求清理一次过期的分钟 key（key 格式: ip|minute）
# @link:block FnApiMainCleanupRequestCounts_f5dbf5 = Structure
def _cleanup_request_counts() -> None:
    current_minute = int(time.time() / 60)
    stale = [k for k in request_counts if isinstance(k, str) and "|" in k]
    for k in stale:
        try:
            _ip, minute = k.split("|", 1)
            if int(minute) < current_minute:
                del request_counts[k]
        except (ValueError, KeyError) as _swallowed_err:
            logger.debug(f"[_cleanup_request_counts] ignored (ValueError, KeyError): {_swallowed_err}")
    # 如果清理后仍然超限，强制清空最旧的一半
    if len(request_counts) > _MAX_RATE_LIMIT_KEYS:
        sorted_keys = sorted(request_counts.keys())
        for k in sorted_keys[:len(sorted_keys) // 2]:
            request_counts.pop(k, None)


# @link:block FnApiMainGetClientIp_35fe1b = Structure
def _get_client_ip(request: Request) -> str:
    """Q-7: Extract real client IP by stripping trusted proxies from the RIGHT of X-Forwarded-For."""
    if request.client and request.client.host in _TRUSTED_PROXIES:
        xff = (request.headers.get("X-Forwarded-For") or "").strip()
        if xff:
            hops = [h.strip() for h in xff.split(",") if h.strip()]
            for hop in reversed(hops):
                if hop not in _TRUSTED_PROXIES:
                    return hop
            if hops:
                return hops[-1]
    return request.client.host if request.client else "unknown"


# 高频轮询 GET（桌宠状态/健康检查/模块计数/日志自查等）在 2xx/3xx 时不记录到仪表盘请求日志；4xx/5xx 保留便于排查
_API_GET_IGNORE = {
    "/stream/pet/move", "/stream/pet/last-reply", "/stream/pet/voice/status",
    "/stream/pet/skydive/v2/session/status", "/stream/pet/window",
    "/stream/pet/history", "/stream/proactive-log",
    "/stream/status", "/stream/sessions",
    "/management/modules", "/management/todos", "/management/perception",
    "/management/api-requests", "/management/api-requests/stats", "/management/dashboard",
    "/setup/sensitive/status", "/config/memory-libs", "/.well-known/agent.json",
    "/config", "/health", "/metrics", "/dashboard", "/dashboard/", "/",
}
_API_POST_IGNORE = {
    "/stream/pet/move", "/stream/pet/skydive/v2/exclude-regions",
}

# 敏感路径：严禁将请求/响应体写入 SQLite 请求日志（防嵌套 {"set": "sk-..."}、密钥回显与私聊正文外泄）
_API_SENSITIVE_BODY_PREFIXES = (
    "/setup/sensitive/",
    "/config/api-key",
    "/config/client-session",
    "/stream/pet/skydive/",
    "/risk-view/",
)

# 不记录 body 的内容类型（流式 / 二进制 / 音视频 / 字体 / WASM）
_API_BODY_IGNORE_CT = (
    "text/event-stream", "application/octet-stream",
    "audio/", "image/", "video/", "application/wasm", "font/",
)
# 不读取请求体的内容类型
_API_REQ_BODY_IGNORE_CT = ("multipart/form-data", "application/x-www-form-urlencoded", "text/event-stream")

# 记录上限（与 ApiLogStore._MAX_RESP_BODY 配合，避免超大响应拖慢/撑爆）
_API_LOG_MAX_RESP_BODY = 8000
_API_LOG_MAX_REQ_BODY = 4000
_API_LOG_MAX_CAPTURE_BYTES = 32768       # 响应流最多仅抓取前 32 KiB 用于日志，防止大响应 OOM
_API_LOG_MAX_REQ_CAPTURE_BYTES = 16384   # 请求体最多仅解码/脱敏前 16 KiB
_API_LOG_MAX_REQ_READ_BYTES = 1024 * 1024  # 请求体 Content-Length > 1 MiB 时直接跳过读取

# 脱敏：屏蔽常见密钥/口令字段的值（含嵌套 {"set": "..."}、sk- 密钥与 Bearer token）
import re as _re
_API_SECRET_PAT = _re.compile(
    r'(?i)("?(?:password|passwd|secret|api[_-]?key|access[_-]?token|authorization|token)"?\s*[:=]\s*"?)((?:Bearer\s+)?[^",}\s]{4,})'
)
_API_BEARER_OR_SK_PAT = _re.compile(r'(?i)\b(?:Bearer\s+[A-Za-z0-9._\-]{8,}|sk-[A-Za-z0-9_\-]{12,})')


# @link:block FnApiMainSanitizeBody_81ea36 = Structure
def _sanitize_body(text: str) -> str:
    if not text:
        return ""
    s = _API_SECRET_PAT.sub(r"\1***", text)
    return _API_BEARER_OR_SK_PAT.sub("***", s)


# @link:block FnApiMainTruncateBody_61e481 = Structure
def _truncate_body(text: str, limit: int) -> str:
    if text is None:
        return ""
    if len(text) > limit:
        return text[:limit] + "\n...[已截断]"
    return text


def _parse_content_length(headers) -> Optional[int]:
    raw = (headers.get("content-length") or "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
        return val if val >= 0 else None
    except ValueError:
        return None


def _record_api_log(
    method: str,
    path: str,
    status_code: int,
    elapsed_ms: float,
    req_body: str,
    resp_body: str,
) -> None:
    try:
        from modules.management.api_log_store import ApiLogStore
        ApiLogStore.get_instance().add(
            method, path, status_code, elapsed_ms,
            request_body=req_body,
            response_body=resp_body,
        )
    except Exception as _swallowed_err:
        logger.warning(f"[api_request_log_middleware] 请求日志落库失败: {_swallowed_err}")


# @link:block FnApiMainApiRequestLogMiddleware_98e87f = Structure
@app.middleware("http")
async def api_request_log_middleware(request: Request, call_next):
    """记录 API 请求（持久化 SQLite，供仪表盘筛选/分析/追溯）

    记录详细参数与返回值（请求体/响应体），敏感字段脱敏，超大 body 有界采样截断；
    流式响应（SSE）、二进制内容与超大响应不整包缓冲到内存，避免 OOM。
    """
    t0 = time.monotonic()
    _skip_sensitive_body = any(request.url.path.startswith(p) for p in _API_SENSITIVE_BODY_PREFIXES) or (
        request.url.path.startswith("/config/")
        and any(tok in request.url.path.upper() for tok in ("KEY", "SECRET", "PASSWORD", "TOKEN"))
    )
    # 读取并缓存请求体（Starlette 会写入 request._body，不影响下游消费）
    req_body = ""
    try:
        ct = (request.headers.get("content-type") or "").lower()
        transfer_enc = (request.headers.get("transfer-encoding") or "").lower()
        if _skip_sensitive_body:
            req_body = "[REDACTED_SENSITIVE_BODY]"
        elif request.method in ("POST", "PUT", "PATCH", "DELETE") and not any(k in ct for k in _API_REQ_BODY_IGNORE_CT):
            req_cl = _parse_content_length(request.headers)
            if "chunked" in transfer_enc or req_cl is None:
                req_body = "[分块/未知长度请求体，已跳过日志记录]"
            elif req_cl > _API_LOG_MAX_REQ_READ_BYTES:
                req_body = f"[请求体过大，已跳过日志记录: {req_cl} bytes]"
            else:
                raw_req = await request.body()
                req_overflow = len(raw_req) > _API_LOG_MAX_REQ_CAPTURE_BYTES
                req_body = _truncate_body(
                    _sanitize_body(raw_req[:_API_LOG_MAX_REQ_CAPTURE_BYTES].decode("utf-8", errors="replace")),
                    _API_LOG_MAX_REQ_BODY,
                )
                if req_overflow and not req_body.endswith("\n...[已截断]"):
                    req_body += "\n...[已截断]"
        # GET/DELETE 无 body：记录 query 参数，让详情有内容可看（否则恒为“无记录”）
        elif request.url.query:
            req_body = _truncate_body(
                _sanitize_body("?" + request.url.query), _API_LOG_MAX_REQ_BODY
            )
    except Exception as _swallowed_err:
        logger.warning(f"[api_request_log_middleware] 请求日志落库失败: {_swallowed_err}")

    response = await call_next(request)
    try:
        # 高频轮询（仅在 <400 时跳过，保留 4xx/5xx 错误便于排障）或静态资源挂载不记录/不缓冲
        is_polling_noise = response.status_code < 400 and (
            (request.method == "GET" and request.url.path in _API_GET_IGNORE)
            or (request.method == "POST" and request.url.path in _API_POST_IGNORE)
        )
        if is_polling_noise or request.url.path.startswith(("/audio/", "/pet/")):
            return response

        resp_ct = (response.headers.get("content-type") or "").lower()
        if _skip_sensitive_body:
            _record_api_log(
                request.method, request.url.path, response.status_code,
                (time.monotonic() - t0) * 1000, req_body, "[REDACTED_SENSITIVE_BODY]",
            )
            return response

        if any(k in resp_ct for k in _API_BODY_IGNORE_CT):
            _record_api_log(
                request.method, request.url.path, response.status_code,
                (time.monotonic() - t0) * 1000, req_body, "",
            )
            return response

        resp_cl = _parse_content_length(response.headers)
        if resp_cl is not None and resp_cl > _API_LOG_MAX_CAPTURE_BYTES:
            _record_api_log(
                request.method, request.url.path, response.status_code,
                (time.monotonic() - t0) * 1000, req_body,
                f"[响应体过大，已跳过日志记录: {resp_cl} bytes]",
            )
            return response

        if hasattr(response, "body_iterator"):
            orig_iter = response.body_iterator
            captured = bytearray()
            overflowed = False

            async def _tee_body():
                nonlocal overflowed
                try:
                    async for chunk in orig_iter:
                        chunk_bytes = chunk.encode("utf-8", errors="replace") if isinstance(chunk, str) else bytes(chunk)
                        if len(captured) < _API_LOG_MAX_CAPTURE_BYTES:
                            remaining = _API_LOG_MAX_CAPTURE_BYTES - len(captured)
                            if len(chunk_bytes) > remaining:
                                captured.extend(chunk_bytes[:remaining])
                                overflowed = True
                            else:
                                captured.extend(chunk_bytes)
                        elif chunk_bytes:
                            overflowed = True
                        yield chunk
                finally:
                    rb = ""
                    if captured:
                        try:
                            rb = _truncate_body(
                                _sanitize_body(bytes(captured).decode("utf-8", errors="replace")),
                                _API_LOG_MAX_RESP_BODY,
                            )
                            if overflowed and not rb.endswith("\n...[已截断]"):
                                rb += "\n...[已截断]"
                        except (ValueError, TypeError, KeyError, AttributeError) as _err:
                            logger.warning(f"[api_request_log_middleware] 响应体日志格式化失败: {_err}")
                    _record_api_log(
                        request.method, request.url.path, response.status_code,
                        (time.monotonic() - t0) * 1000, req_body, rb,
                    )

            response.body_iterator = _tee_body()
            return response

        raw_body = getattr(response, "body", b"") or b""
        resp_body = ""
        if raw_body:
            body_overflow = len(raw_body) > _API_LOG_MAX_CAPTURE_BYTES
            resp_body = _truncate_body(
                _sanitize_body(raw_body[:_API_LOG_MAX_CAPTURE_BYTES].decode("utf-8", errors="replace")),
                _API_LOG_MAX_RESP_BODY,
            )
            if body_overflow and not resp_body.endswith("\n...[已截断]"):
                resp_body += "\n...[已截断]"
        _record_api_log(
            request.method, request.url.path, response.status_code,
            (time.monotonic() - t0) * 1000, req_body, resp_body,
        )
    except Exception as _swallowed_err:
        logger.warning(f"[api_request_log_middleware] 请求日志落库失败: {_swallowed_err}")
    return response


# @link:block FnApiMainRateLimitMiddleware_fd9399 = Structure
@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    if request.url.path in _RATE_LIMIT_WHITELIST_PATHS:
        return await call_next(request)
    client_ip = _get_client_ip(request)
    current_minute = int(time.time() / 60)

    key = f"{client_ip}|{current_minute}"
    # 本地回环（127.0.0.1/::1）放宽上限，公网保持 100/分钟防滥用
    limit = 1000 if client_ip in ("127.0.0.1", "::1", "localhost") else 100
    # Q-7: Use async lock to prevent race condition between check and increment
    async with _rate_limit_lock:
        current_count = request_counts.get(key, 0)
        if current_count >= limit:
            logger.warning(f"限流触发: {client_ip} ({request.method} {request.url.path})")
            return JSONResponse(
                status_code=429,
                content=error_response(ErrorCode.RATE_LIMITED, "请求频率超限").model_dump()
            )
        request_counts[key] = current_count + 1

        # 定期清理过期 key（在锁内递增，保证原子性）
        _request_counter_ref[0] += 1
        if _request_counter_ref[0] % 500 == 0:
            _cleanup_request_counts()

    response = await call_next(request)
    return response


# 路由挂载函数（供不同入口复用）
from api.errors import (  # noqa: E402, F401
    app_error_handler,
    general_exception_handler,
    http_exception_handler,
    register_exception_handlers,
    validation_exception_handler,
)
from api.routers.config import (  # noqa: E402, F401
    MemoryLibRequest,
    PutConfigRequest,
    router as config_router,
)
from api.routers.knowledge import (  # noqa: E402, F401
    KnowledgeIngestRequest,
    KnowledgeReindexRequest,
    KnowledgeSearchRequest,
    _kb_service,
    router as knowledge_router,
)
from api.routers.management import router as custom_management_router  # noqa: E402
from api.routers.system import (  # noqa: E402, F401
    _GITHUB_REPO,
    _cmp_versions,
    _fetch_latest_release_version,
    _parse_tag_version,
    router as system_router,
)


# @link:block FnApiMainRegisterModuleRouters_5c2121 = Structure
def register_module_routers(app: FastAPI) -> None:
    """挂载所有业务模块路由"""
    app.include_router(data_process_router)
    app.include_router(tool_router)
    # 记忆 API 已迁移，不再挂载旧路由
    app.include_router(stream_router)
    app.include_router(desktop_pet_router)
    app.include_router(management_router)
    app.include_router(sensitive_setup_router)
    app.include_router(output_router)
    app.include_router(security_router)
    app.include_router(system_router)
    from modules.thinking.risk.api import (
        config_router as risk_config_router,
        risk_view_router,
        stream_risk_router,
    )
    # 静态 /config/risk 必须在 /config/{key} 前注册，防止跳过整组组合校验
    app.include_router(risk_config_router)
    app.include_router(stream_risk_router)
    app.include_router(risk_view_router)
    app.include_router(config_router)
    app.include_router(knowledge_router)
    app.include_router(custom_management_router)
    # 内置插件启停入口（受 require_api_key 保护；不接收任意源码）
    app.include_router(builtin_plugins_router)
    # 自制插件（运行期提交源码那一层）的 HTTP 入口：默认关闭，仅显式开启 PLUGIN_AUTHORING_HTTP_ENABLED 时挂载
    if bool(getattr(settings, "PLUGIN_AUTHORING_HTTP_ENABLED", False)):
        app.include_router(authored_plugin_router)


# 挂载所有模块的路由与全局异常处理器
register_module_routers(app)
register_exception_handlers(app)
