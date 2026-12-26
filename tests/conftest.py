"""
共享测试 fixtures
"""
import os

# macOS 双 libomp 兜底（OMP: Error #15）：根因修复见 scripts/fix_macos_libomp.py，
# 此变量仅兜底未跑脚本的环境。必须在任何重库导入前设置。
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

# 测试关闭后台向量化 worker：EventStore 保存事件后会在后台线程延迟加载 embedding
# 模型并推理，与主线程并发触发双 libomp 段错误（见 docs/ERRORS_AND_FIXES.md §27）。
# 测试用按需加载即可，不需要后台异步向量化。
os.environ.setdefault("EMBEDDING_BACKGROUND_WORKER", "false")

# 测试关闭知识库启动预热：TestClient 会执行 lifespan，预热线程会向真实
# data/knowledge.db 增量摄取 docs/（且测试里 embedding 未就绪，只会写入无向量片段）。
# 预热逻辑本身由 tests/unit/test_knowledge_warmup.py 直接驱动，不依赖真实启动。
os.environ.setdefault("KNOWLEDGE_AUTO_INGEST", "false")

import pytest
import sys
import tempfile

# 桌宠独立记忆库测试目录：避免测试写入项目 data/pet_memory
os.environ.setdefault("PET_MEMORY_DIR", tempfile.mkdtemp(prefix="cortex_pet_memory_"))

# 确保项目根目录在 path 中
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(autouse=True)
def _isolate_mcp_servers(monkeypatch):
    """单测不连接真实 MCP server。

    开发者 ~/.cortex/settings.json 若配置了 MCP_SERVERS，工具执行时
    get_mcp_tool_service() 会 `asyncio.create_task(start_all())` 拉起真实子进程；
    该任务在测试结束、事件循环关闭时无法被取消，pytest-asyncio 收尾会卡满超时。
    这里把 MCP_SERVERS 置空并重置单例，测试自身需要时再显式构造。
    """
    from config.settings import settings as _settings
    saved = getattr(_settings, "MCP_SERVERS", "")
    try:
        setattr(_settings, "MCP_SERVERS", "")
    except Exception:
        object.__setattr__(_settings, "MCP_SERVERS", "")
    try:
        from infra.mcp import factory as _mcp_factory
        monkeypatch.setattr(_mcp_factory, "_manager", None, raising=False)
        monkeypatch.setattr(_mcp_factory, "_service", None, raising=False)
    except Exception:
        pass
    yield
    try:
        setattr(_settings, "MCP_SERVERS", saved)
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _disable_pet_memory_extraction(monkeypatch):
    """单测不触发桌宠自动记忆提炼（避免真实 LLM 调用/后台任务）。"""
    try:
        from modules.desktop_pet.pet_engine import PetEngine
        monkeypatch.setattr(PetEngine, "_get_memory_model_client", lambda self: None)
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_local_session_root(tmp_path, monkeypatch):
    """隔离测试期间的 local_session.ROOT，防止屏幕保护租约或凭据标记污染真实 ~/.cortex。"""
    try:
        from infra import local_session as _ls
        monkeypatch.setattr(_ls, "ROOT", tmp_path / ".cortex_session")
    except (ImportError, AttributeError):
        pass


@pytest.fixture(autouse=True)
def _reset_session_delegation_budgets(tmp_path, monkeypatch):
    """每条测试前后重置会话级全局委托预算表，防止共用 session_id='s1' 互相污染。"""
    monkeypatch.setenv("CORTEX_RUNTIME_DB_PATH", str(tmp_path / "runtime.db"))
    monkeypatch.setenv("CORTEX_CHECKPOINT_DIR", str(tmp_path / "checkpoints"))
    from modules.thinking.core import workflow_checkpoint as checkpoints
    from modules.thinking.communication import message_bus as bus
    monkeypatch.setattr(checkpoints, "_default_checkpoint_manager", None)
    monkeypatch.setattr(bus, "_message_bus", None)
    try:
        from modules.thinking.core.delegation_budget import clear_all_session_budgets
        clear_all_session_budgets()
    except Exception:
        pass
    yield
    try:
        from modules.thinking.core.delegation_budget import clear_all_session_budgets
        clear_all_session_budgets()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 内存上限保护：超预期内存占用自动终止测试进程（默认关闭，显式启用）
#
# 原理: 看门狗线程周期采样当前进程 RSS（psutil），超过上限立即 os._exit(1)。
#   - 进程内无法用 RLIMIT_AS（macOS 不允许设低于当前已用地址空间）
#   - 仅在本文件（tests/conftest.py）内由 pytest 加载时生效，生产/后端进程
#     不加载本文件，绝不会触发
#
# 环境变量: CORTEX_TEST_MEM_LIMIT_MB  上限 MB；**必须显式设置才启用**
#   （默认 0=关闭；CI 显式设 4096；设为 0 或未设一律不启动看门狗）
# ---------------------------------------------------------------------------
_MEM_LIMIT_MB = int(os.environ.get("CORTEX_TEST_MEM_LIMIT_MB", "0") or "0")


def _mem_watchdog() -> None:
    """看门狗线程：RSS 超上限立即终止进程（仅测试进程，见上方说明）。"""
    import time
    try:
        import psutil
        _get_rss = lambda: psutil.Process().memory_info().rss  # bytes，跨平台统一
    except ImportError:
        import resource
        # 退化：ru_maxrss 为峰值（Linux=KB，macOS=bytes），只能做峰值兜底
        def _get_rss():
            v = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            return v * 1024 if sys.platform != "darwin" else v
    limit = _MEM_LIMIT_MB * 1024 * 1024
    while True:
        try:
            if _get_rss() > limit:
                print(f"\n[TEST-MEM-WATCHDOG] 测试进程内存超限 {_MEM_LIMIT_MB}MB，自动终止",
                      file=sys.stderr, flush=True)
                os._exit(1)
        except Exception:
            pass
        time.sleep(0.5)


@pytest.fixture(scope="session", autouse=True)
def _memory_limit():
    if _MEM_LIMIT_MB <= 0:
        yield
        return
    import threading
    threading.Thread(target=_mem_watchdog, daemon=True).start()
    print(f"\n[TEST-MEM-WATCHDOG] 测试进程内存上限: {_MEM_LIMIT_MB} MB（超限自动终止）",
          file=sys.stderr, flush=True)
    yield


import threading

@pytest.fixture(autouse=True)
def _reset_feature_flags(monkeypatch, tmp_path):
    """每个测试前重置本地 config 中被禁用的功能开关和自定义代理为默认值。

    开发者 ~/.cortex/settings.json 可能关闭了 MENTAL_ACTIVITY_ENABLED、
    MEMORY_SUMMARY_ENABLED 等开关，也可能注册了自定义 agent，
    但单元测试的 mock 是按"功能开启 + 无自定义 agent"路径写的。
    此 fixture 在每个测试前把开关恢复为 True、清空自定义 agent，
    测试结束后还原。
    """
    from config.settings import settings
    flags = [
        "MENTAL_ACTIVITY_ENABLED",
        "MEMORY_SUMMARY_ENABLED",
        "SPATIAL_ENHANCEMENT_ENABLED",
    ]
    # EXECUTION_MODE 不是 bool：除写 os.environ 外，必须把内存中的单例也固定住——
    # settings 在 import 时已从 ~/.cortex/settings.json 读入持久化值，
    # 仅靠环境变量无法影响已有单例（toolgate/core_validator 等直接读单例）。
    saved_exec_mode = os.environ.get("EXECUTION_MODE")
    saved_exec_mode_inmem = getattr(settings, "EXECUTION_MODE", "edit")
    os.environ["EXECUTION_MODE"] = "plan"
    try:
        setattr(settings, "EXECUTION_MODE", "plan")
    except Exception:
        object.__setattr__(settings, "EXECUTION_MODE", "plan")
    saved_app_env = os.environ.pop("APP_ENV", None)
    os.environ["APP_ENV"] = "development"
    saved = {f: getattr(settings, f, True) for f in flags}
    saved_env = {f: os.environ.get(f) for f in flags}
    for f in flags:
        setattr(settings, f, True)
        # 同时写 os.environ，确保测试中新建 Settings() 实例也读到正确值
        os.environ[f] = "true"
    # 清空自定义 agent：让 get_custom_agents() 返回 []，避免影响测试。
    # 关键保护：同时重定向 _personas_yaml_path 到临时目录，
    # 防止 settings.set_* 通过 _save_personas_yaml 写入真实 ~/.cortex/personas.yaml（导致用户人设丢失）。
    from config.settings import Settings as _SettingsCls
    from pathlib import Path as _Path
    import tempfile as _tmpfile
    _fake_cortex = _Path(_tmpfile.mkdtemp(prefix="cortex_test_"))
    _fake_personas = _fake_cortex / "personas.yaml"
    monkeypatch.setattr(_SettingsCls, '_personas_yaml_path', property(lambda self: _fake_personas))
    # 阻止 ~/.cortex/settings.json 覆盖测试环境变量
    _fake_uc_path = _fake_cortex / "settings.json"
    monkeypatch.setattr(_SettingsCls, "_USER_CONFIG_PATH", _fake_uc_path)
    yield
    for f, v in saved.items():
        setattr(settings, f, v)
    # 还原 os.environ 中的 flag 值
    for f in flags:
        if saved_env.get(f) is not None:
            os.environ[f] = saved_env[f]
        else:
            os.environ.pop(f, None)
    # 还原 EXECUTION_MODE
    try:
        setattr(settings, "EXECUTION_MODE", saved_exec_mode_inmem)
    except Exception:
        object.__setattr__(settings, "EXECUTION_MODE", saved_exec_mode_inmem)
    if saved_exec_mode is not None:
        os.environ["EXECUTION_MODE"] = saved_exec_mode
    else:
        os.environ.pop("EXECUTION_MODE", None)
    # 还原 APP_ENV
    if saved_app_env is not None:
        os.environ["APP_ENV"] = saved_app_env
    else:
        os.environ.pop("APP_ENV", None)


def _replay_ports() -> None:
    """清空端口表并重放「已导入模块」的注册钩子。

    端口表是进程级全局状态（见 infra/ports.py、infra/security_gate.py）。
    任何测试导入某模块都会触发其 register()，对其他测试可见；monkeypatch 对
    模块属性的打桩也可能经端口扩散。典型症状是「单跑通过、混跑失败」。

    这里不采用快照/还原：快照会丢掉测试**执行期间**才发生的导入期注册
    （例如某测试首次 import thinking.core.control_tools，还原后该端口永久消失）。
    改为按 sys.modules 重放，把注册表恢复成「当前已导入模块应有的状态」，
    每个测试看到确定性的基线。
    """
    import sys

    from infra import ports

    ports.clear()
    # 只重放已导入模块的钩子；未导入的模块保持未注册（与其缺席语义一致）
    replayers = (
        ("modules.security_system", "_register_security_ports"),
        ("modules.security_system", "_register_security_facade_ports"),
        ("modules.security_system", "_register_keywords_port"),
        ("modules.security_system", "_register_narrowing_port"),
        ("modules.security_system.memory_access_policy", "register_memory_access_policy"),
        ("modules.database.agent_instance_repo", "_register_agent_instances_port"),
        ("modules.thinking.core.control_tools", "_register_control_tools_port"),
        ("modules.thinking.identity", "_register_identity_port"),
        ("modules.thinking.model_factory", "_register_model_factory_port"),
    )
    for mod_name, fn_name in replayers:
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        fn = getattr(mod, fn_name, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass


@pytest.fixture(autouse=True)
def _isolate_port_registry():
    """测试结束后把端口表重建为「已导入模块应有」的确定性状态。

    只在**测试后**重放，不在测试前 clear：测试前清空会误删此前导入触发的
    注册（例如某测试文件只 import 了 tool_permission_controller，尚未 import
    thinking.identity，此时 clear 会让身份端口消失，权限查询退化为最小权限）。
    测试后重放足以消除「本测试注册的东西泄漏给下一个测试」这一唯一问题。
    """
    yield
    try:
        import infra.ports  # noqa: F401
    except Exception:
        return
    _replay_ports()


@pytest.fixture(scope="session", autouse=True)
def block_real_native_libs():
    """unit 测试不真实加载重量级原生库。

    torch / transformers / onnxruntime / mlx-vlm 初始化会创建 OpenMP/线程池线程，
    与已加载的 faiss 等原生库双 OpenMP 冲突（见 docs/ERRORS_AND_FIXES.md §27），
    表现为测试进程随机 GIL 死锁（sample 确认：主线程卡 take_gil，libtorch_cpu
    线程持 GIL 死锁）。unit 测试这些库一律用假模块（sys.modules 注入）测分支。
    """
    for mod in (
        "torch",
        "transformers",
        "sentence_transformers",
        "mlx_vlm",
        "paddleocr",
        "rapidocr_onnxruntime",
    ):
        sys.modules[mod] = None
    yield
    for mod in (
        "torch",
        "transformers",
        "sentence_transformers",
        "mlx_vlm",
        "paddleocr",
        "rapidocr_onnxruntime",
    ):
        sys.modules.pop(mod, None)


@pytest.fixture(scope="session", autouse=True)
def mock_pyqt6_if_missing():
    """PyQt6 不可用（CI/无桌面依赖环境）时注入假模块，使 frontend.pet_widget 可导入。

    pet_widget 是 Qt 桌宠窗口，顶层 import PyQt6；测试只读其 BACKEND_URL（端口发现逻辑），
    不实例化 Qt 控件——因此环境缺 PyQt6 时用 MagicMock 模块树顶替即可。
    """
    try:
        import PyQt6  # noqa: F401
        yield
        return
    except ImportError:
        pass

    from unittest.mock import MagicMock

    root = MagicMock()
    sys.modules["PyQt6"] = root
    _SUBS = ("QtCore", "QtGui", "QtWebChannel", "QtWebEngineCore",
             "QtWebEngineWidgets", "QtWidgets")
    for sub in _SUBS:
        sys.modules[f"PyQt6.{sub}"] = MagicMock()
    yield
    sys.modules.pop("PyQt6", None)
    for sub in _SUBS:
        sys.modules.pop(f"PyQt6.{sub}", None)


@pytest.fixture(scope="session", autouse=True)
def register_capabilities():
    """注册业务能力到 infra 端口。

    生产环境由 api/main → bootstrap 注册；测试会话开始时统一注册，
    否则工具层 get_capability() 返回 None 会走降级分支。
    测试需要 mock 具体能力时用 ``take_over`` / ``drop_capability`` 夹具
    （它们负责还原），别直接调 register/unregister——那会永久改掉本会话其余测试的端口。
    """
    from bootstrap import register_business_capabilities
    register_business_capabilities()
    yield
    from infra.tool_manager.service_registry import _capabilities
    _capabilities.clear()


@pytest.fixture
def take_over(request):
    """接管一条业务能力端口，测试结束原样放回。

    端口优先访问器（``get_embedding_engine()``、``EventStore.get_instance()``
    这一类）先看端口、再看内置实现，所以换掉调用点拿到的对象只能打桩**端口**。
    patch ``SomeClass.get_instance`` 不行：bootstrap 给端口的 provider 指的是
    ``_builtin_instance``，绕过被 patch 的入口，表现为「mock 没生效、真去加载模型」。
    """
    from infra.tool_manager.service_registry import provide_capability

    def _take_over(name: str, provider) -> None:
        request.addfinalizer(provide_capability(name, provider))

    return _take_over


@pytest.fixture
def drop_capability(request):
    """让一条端口在测试期间「没接线上」，验证访问器的降级分支。

    与 :func:`take_over` 相对：那个换实现，这个取走实现。``provide_capability``
    的撤销按身份判断，这里直接用 unregister + 终值还原。
    """
    from infra.tool_manager.service_registry import (
        _capabilities,
        get_capability,
        unregister_capability,
    )

    def _drop(name: str) -> None:
        previous = get_capability(name)
        unregister_capability(name)
        if previous is not None:
            request.addfinalizer(lambda: _capabilities.__setitem__(name, previous))

    return _drop


@pytest.fixture
def take_over_port(request):
    """接管一条横切端口（点号名，如 ``security.tool_gate``），测试结束原样放回。

    本项目有两套端口注册表：``service_registry`` 装业务能力（bootstrap 填满，蛇形名），
    ``infra/ports.py`` 装横切契约（提供方模块在自己 import 期登记）。:func:`take_over`
    只管前者，拿它打桩点号端口会**悄悄什么都不换**——表现和被接管的端口不存在一样。
    撤销走 ``ports.provide`` 返回的操作，和插件卸载用的是同一条路。
    """
    from infra import ports

    def _take_over(name: str, provider) -> None:
        request.addfinalizer(ports.provide(name, provider))

    return _take_over


@pytest.fixture
def drop_port(request):
    """让一条横切端口在测试期间没人登记，验证消费侧的降级分支。

    ``infra/ports.py`` 的门面（security_gate 那批）在端口缺失时必须 fail-closed/空集
    降级；这些分支只有把端口取走才测得到。和 :func:`take_over_port` 一样按身份还原。
    """
    from infra import ports

    def _drop(name: str) -> None:
        previous = ports.snapshot().get(name)
        ports.unregister(name)
        if previous is not None:
            # 还原用 register 而不是 provide 的撤销：撤销按身份判断，而这里中间没有
            # 别人的接管，身份匹配不上时它会**什么都不做**，端口就此永久消失。
            request.addfinalizer(lambda: ports.register(name, previous))

    return _drop


@pytest.fixture
def settings():
    """提供测试用 Settings 实例"""
    from config.settings import Settings
    return Settings(_env_file=None)


@pytest.fixture
def mock_model_runner():
    """模拟 ModelRunner"""
    from unittest.mock import MagicMock, AsyncMock
    runner = MagicMock()
    runner.is_running = False
    runner.model_id = "test-model"
    runner.config = MagicMock()
    runner.config.model_name = "test"
    runner.config.api_key = "test-key"
    runner.process_input = AsyncMock(return_value="test response")
    return runner


@pytest.fixture
def blackboard():
    """提供测试用 CognitiveBlackboard 实例"""
    from modules.thinking.cognition.blackboard import CognitiveBlackboard
    return CognitiveBlackboard(max_entries=100)


@pytest.fixture
def app_state():
    """提供测试用 AppState 实例"""
    from cli_tui.state import AppState
    return AppState(api_url="http://localhost:8080")


@pytest.fixture
def memory_manager():
    """提供测试用 MemoryManager 实例（新系统暂存根）"""
    return None


@pytest.fixture(autouse=True)
def _stop_background_sources():
    """每个测试后 stop 所有遗留的屏幕监控/差异源实例。

    修复：ScreenMonitorSource / ScreenDiffSource 的 daemon 后台线程在测试未显式
    stop 时会继续运行（无限调用被 mock 的 reader），干扰 pytest capture 导致偶发挂起。
    通过类级 weakref 注册表统一清理。
    """
    yield
    for mod, cls_name, stop_method in (
        ("modules.shared.events", "PerceptionEventBus", "shutdown"),
    ):
        try:
            module = __import__(mod, fromlist=["x"])
            cls = getattr(module, cls_name)
            for inst in list(getattr(cls, "_all_instances", ())):
                try:
                    getattr(inst, stop_method)()
                except Exception:
                    pass
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 内存泄漏检测 —— 默认开启，覆盖全项目（unit + integration，经 tests/conftest.py）
#
# 两层检测：
#   1. 增长趋势（轻量）：pytest_runtest_teardown 每 LEAK_INTERVAL 个测试采样
#      sys.getallocatedobjects()，会话结束对后半段采样点拟合斜率；
#      若存活对象数随测试数持续线性增长 → 跨测试泄漏。
#   2. 类型定位（pympler）：会话前后 SummaryTracker 快照 diff，
#      列出会话内创建但未释放的对象类型，供人工确认泄漏点。
#
# 开销：getallocatedobjects 为 O(1)；pympler 仅在会话结束遍历一次对象表。
# 环境变量可调：LEAK_INTERVAL（采样间隔，默认 50）、LEAK_REPORT（0 关闭报告）。
# ---------------------------------------------------------------------------

LEAK_INTERVAL = int(os.environ.get("LEAK_INTERVAL", "100"))
LEAK_REPORT = os.environ.get("LEAK_REPORT", "1") == "1"

# 每测试新增存活字节数超过此阈值判定为泄漏嫌疑（保守，避免误报；单位 KiB/测试）
LEAK_RATE_THRESHOLD = int(os.environ.get("LEAK_RATE_THRESHOLD", "256"))

_LEAK_CTX = {"count": 0, "samples": [], "tracker": None}


def _is_unsafe_leak_inspect_obj(obj) -> bool:
    """判断对象在 pympler 反射（asizeof / isinstance / __getattr__）时是否会抛异常。

    典型案例：openai>=1.x 的 APIRemovedInV1Proxy（openai.Edit / Completion 等）
    继承自 LazyProxy，访问 __class__ / __repr__ / 任意属性都会触发 __load__()
    抛出 APIRemovedInV1，导致 pympler.muppy / SummaryTracker 整段崩溃。
    使用 type(obj)（C 层 ob_type，不触发 __class__ 描述符）安全识别。
    """
    cls = type(obj)
    cls_name = cls.__name__
    mod_name = getattr(cls, "__module__", "") or ""
    if "APIRemovedInV1" in cls_name or mod_name.startswith("openai.lib._old_api"):
        return True
    if "Proxy" in cls_name:
        try:
            _ = obj.__class__
        except Exception:
            return True
    return False


def _safe_gc_objects() -> list:
    """获取 gc 存活对象列表，跳过栈帧与会在反射/isinstance 时抛错的惰性代理。"""
    import gc
    import types

    res = []
    for obj in gc.get_objects():
        if type(obj) is types.FrameType:
            continue
        if _is_unsafe_leak_inspect_obj(obj):
            continue
        res.append(obj)
    return res


def _fallback_summarize(objs) -> list:
    """安全降级汇总：仅用 type(o) 与 sys.getsizeof，绝不触发代理对象的 __getattr__/__class__。"""
    counts: dict = {}
    sizes: dict = {}
    for o in objs:
        cls = type(o)
        key = (
            f"<class '{cls.__module__}.{cls.__name__}'>"
            if cls.__module__ != "builtins"
            else cls.__name__
        )
        counts[key] = counts.get(key, 0) + 1
        try:
            sz = sys.getsizeof(o, 0)
        except Exception:
            sz = 0
        sizes[key] = sizes.get(key, 0) + sz
    return [[k, counts[k], sizes[k]] for k in counts]


def _make_safe_summary_tracker():
    """构造过滤 openai.Edit 等惰性废弃代理的 SummaryTracker，防止 pympler 反射崩溃。"""
    from pympler import summary, tracker

    class _SafeSummaryTracker(tracker.SummaryTracker):
        def create_summary(self):
            objs = _safe_gc_objects()
            try:
                return summary.summarize(objs)
            except Exception:
                return _fallback_summarize(objs)

    return _SafeSummaryTracker()


def _leak_sample_mem_kib() -> int:
    """采样当前存活对象总字节数（过滤不安全代理，避免 pympler 崩溃导致采样静默失效）。"""
    objs = _safe_gc_objects()
    try:
        from pympler import muppy
        return muppy.get_size(objs) // 1024
    except Exception:
        total = 0
        for o in objs:
            try:
                total += sys.getsizeof(o, 0)
            except Exception:
                pass
        return total // 1024


def pytest_runtest_teardown(item, nextitem):
    """每 LEAK_INTERVAL 个测试采样存活内存 KiB（真实字节，含 bytes/numpy 内容）。

    开销：muppy 遍历存活对象约 0.1-1s/次（随进程对象数），默认每 100 测试一次。
    """
    _LEAK_CTX["count"] += 1
    if _LEAK_CTX["count"] % LEAK_INTERVAL == 0:
        try:
            _LEAK_CTX["samples"].append(
                (_LEAK_CTX["count"], _leak_sample_mem_kib(), getattr(item, "nodeid", "")),
            )
        except ImportError:
            pass  # pympler 未安装：跳过采样（报告会提示）
        except Exception:
            pass


def pytest_sessionstart(session):
    """会话开始：构造 pympler baseline（用于会话结束的类型 diff）。"""
    try:
        import gc
        gc.collect()
        _LEAK_CTX["tracker"] = _make_safe_summary_tracker()
    except ImportError:
        _LEAK_CTX["tracker"] = None  # pympler 未安装：无法检测，报告会提示


def pytest_sessionfinish(session, exitstatus):
    """会话结束（capture 已释放）：输出泄漏检测报告 + 全量会话模块覆盖清单。"""
    try:
        import gc as _gc
        _gc.collect()
        _report_leak_detector(_LEAK_CTX["tracker"])
    except Exception:
        pass
    try:
        _report_module_coverage(session)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 生产模块执行覆盖清单 —— 保证"所有模块都在泄漏检测覆盖范围内"
#
# 泄漏检测是 session 级聚合趋势，只对"被测试执行过"的模块有效。
# 若某生产模块从未被任何测试 import/执行，它就不在检测范围。
# 本清单仅在全量测试会话（pytest / pytest tests）或显式设置
# CORTEX_TEST_MODULE_COVERAGE=1 时输出，避免单文件/局部回归天天刷屏误报。
#
# 环境变量:
#   CORTEX_TEST_MODULE_COVERAGE       auto（默认：仅全量会话）/ 1（强制开启）/ 0（关闭）
#   CORTEX_TEST_MODULE_UNCOVERED_MAX  允许未覆盖的生产模块数（默认 10，
#      超限在报告中标 ⚠；设 -1 关闭检查）
# ---------------------------------------------------------------------------
_PRODUCTION_DIRS = ("modules", "infra", "utils", "config", "api", "cortex", "frontend")
_MODULE_UNCOVERED_MAX = int(os.environ.get("CORTEX_TEST_MODULE_UNCOVERED_MAX", "10"))
_MODULE_COVERAGE_MODE = os.environ.get("CORTEX_TEST_MODULE_COVERAGE", "auto").strip().lower()

# frontend 下依赖 GUI 的启动器/桌面宠物：无显示环境（CI）无法测试，清单豁免。
# 说明：frontend/server.py 为标准库代理层纳入覆盖；main.py/pet_launch.py/pet_widget.py
# 分别依赖 Qt 启动器与 PyQt6（CI 未安装 PyQt6，import 即失败）→ 豁免。
_FRONTEND_EXCLUDE = (
    "frontend/main.py", "frontend/pet_launch.py", "frontend/pet_widget.py",
    # 启动/环境探测类小模块：单元测试语境下不适合直接 import Qt/os 环境，
    # 已在其它覆盖手段里处理过，清单里单独豁免，避免放大“未测试模块”噪音。
    "frontend/qt_env.py",
)


def _is_full_suite_run(session) -> bool:
    """判断本次 pytest 是否为无筛选的全量测试运行（如 `pytest` 或 `pytest tests`）。"""
    if session is None:
        return False
    cfg = getattr(session, "config", None)
    if cfg is None:
        return False
    opt = getattr(cfg, "option", None)
    if opt is not None:
        if (
            getattr(opt, "keyword", "")
            or getattr(opt, "markexpr", "")
            or getattr(opt, "lf", False)
        ):
            return False
    args = list(getattr(cfg, "args", None) or [])
    if not args:
        return True
    root = os.path.abspath(str(getattr(cfg, "rootpath", os.getcwd())))
    tests_dir = os.path.abspath(os.path.join(root, "tests"))
    for a in args:
        s = str(a)
        if "::" in s:
            return False
        if os.path.abspath(s) not in (root, tests_dir):
            return False
    return True


def _should_report_module_coverage(session=None) -> bool:
    """根据环境变量与运行范围决定是否打印生产模块覆盖清单。"""
    if _MODULE_UNCOVERED_MAX < 0 or _MODULE_COVERAGE_MODE in ("0", "false", "off", "no"):
        return False
    if _MODULE_COVERAGE_MODE in ("1", "true", "on", "yes"):
        return True
    return _is_full_suite_run(session)


def _all_production_modules() -> set:
    """扫描生产目录下的全部 .py 模块路径（不含 __init__）。"""
    found = set()
    for base in _PRODUCTION_DIRS:
        if not os.path.isdir(base):
            continue
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for f in files:
                if f.endswith(".py") and f != "__init__.py":
                    rel = os.path.relpath(os.path.join(root, f))
                    if rel in _FRONTEND_EXCLUDE:  # noqa: F841
                        continue
                    found.add(rel[:-3].replace(os.sep, "."))
    return found


def _report_module_coverage(session=None) -> None:
    """报告未被测试执行（import）的生产模块 —— 这些不在泄漏检测覆盖范围。"""
    if not _should_report_module_coverage(session):
        return
    all_mods = _all_production_modules()
    executed = {m for m in sys.modules if m in all_mods}
    uncovered = sorted(all_mods - executed)

    print("\n" + "=" * 60)
    print("[MODULE-COVERAGE] 生产模块执行覆盖清单")
    print(f"  生产模块总数: {len(all_mods)}  测试已执行: {len(executed)}  "
          f"未执行: {len(uncovered)}")
    if uncovered:
        print(f"  —— 以下 {len(uncovered)} 个生产模块无测试触及，不在泄漏检测覆盖范围：")
        for m in uncovered[:20]:
            print(f"    ⚠ {m}")
        if len(uncovered) > 20:
            print(f"    … 等共 {len(uncovered)} 个")
        if len(uncovered) > _MODULE_UNCOVERED_MAX:
            print(f"  ⚠ 未覆盖模块数 {len(uncovered)} 超过上限 "
                  f"{_MODULE_UNCOVERED_MAX}，请为这些模块补测试以纳入泄漏检测")
    else:
        print("  ✓ 所有生产模块均被测试执行，全部在泄漏检测覆盖范围内")
    print("=" * 60)


def _report_leak_detector(pympler_tracker) -> None:
    if not LEAK_REPORT:
        return
    print("\n" + "=" * 60)
    print("[LEAK-DETECT] 内存泄漏检测报告")
    print("=" * 60)

    # 1) 增长趋势判定（基于 pympler.muppy 真实字节数）
    samples = _LEAK_CTX["samples"]
    if len(samples) >= 3:
        half = samples[len(samples) // 2:]
        delta_kib = half[-1][1] - half[0][1]
        delta_tests = max(1, half[-1][0] - half[0][0])
        rate = delta_kib / delta_tests  # KiB/测试
        print(f"  [趋势] 采样点(测试数, 存活KiB, 节点):")
        for n, kib, nid in samples:
            print(f"    {n:5d}  {kib:8d} KiB  {nid}")
        print(f"  [趋势] 后 {len(half)} 个采样点: {half[0][1]} → {half[-1][1]} KiB "
              f"(每测试新增 {rate:.1f} KiB)")
        if rate > LEAK_RATE_THRESHOLD:
            print(f"  ⚠ 疑似内存泄漏: 每测试持续新增 {rate:.1f} KiB，"
                  f"超过阈值 {LEAK_RATE_THRESHOLD} KiB/测试")
            print(f"    → 用 scripts/leak_check.py 缩小范围定位泄漏点")
        else:
            print(f"  ✓ 内存稳定（每测试 {rate:.1f} KiB，阈值 {LEAK_RATE_THRESHOLD} KiB/测试）")
    else:
        print(f"  [趋势] 测试样本不足（{len(samples)} 个采样点 < 3，跳过增长判定）")

    # 2) pympler 类型定位
    if pympler_tracker is None:
        print("  [警告] pympler 未安装，无法做类型 diff；请 pip install pympler")
    else:
        print("  [pympler] 会话内创建但未释放的对象类型 top（随测试数增长的 = 泄漏候选）:")
        try:
            pympler_tracker.print_diff()
        except Exception as e:
            print(f"  pympler 分析失败: {e}")
    print("=" * 60)





@pytest.fixture(autouse=True)
def isolated_credential_vault(monkeypatch, tmp_path):
    """Unit tests must never write API credentials to a user's login keychain."""
    from infra import secret_store, local_session

    class TestVault:
        def __init__(self):
            self.entries = {}

        def set_password(self, service, account, value):
            self.entries[service, account] = value

        def get_password(self, service, account):
            return self.entries.get((service, account))

        def delete_password(self, service, account):
            del self.entries[service, account]

    vault = TestVault()
    monkeypatch.setattr(secret_store, "backend", lambda: vault)
    monkeypatch.setattr(local_session, "ROOT", tmp_path / "ui")
    monkeypatch.setattr(local_session, "_grants", {})
    return vault
