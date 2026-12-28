"""防休眠（macOS caffeinate）——让 prevent_sleep 配置真实生效。

后端用 caffeinate -dimsu 保持系统不睡眠（比前端 Web Wake Lock 在 Qt
WebEngine 里可靠）。启用时启动常驻子进程，关闭时终止。

与进程登记的分工
    本模块只负责「起停 caffeinate」，**不负责收编**。子进程句柄经
    `get_process()` 暴露，由装配层（api/main.py）登记进进程登记表。
    这样做是为了让 utils 不 import infra —— 否则 utils ⇄ infra 会构成循环
    （infra 各处都依赖 utils.logger）。登记属生命周期关切，本就该由装配层持有。
"""
import os
import subprocess
import sys
import threading
from typing import Optional

from utils.logger import setup_logger

logger = setup_logger("power")

_proc = None
_lock = threading.Lock()


# @link:block FnUtilsPowerGetProcess_34bff6 = Structure
def get_process() -> Optional[subprocess.Popen]:
    """返回 caffeinate 子进程句柄（供装配层登记收编；未启用时为 None）"""
    return _proc

# @link:block Power_Apply = Guard · Tool
def apply(enabled: bool) -> bool:
    """应用防休眠设置。返回是否成功。"""
    global _proc
    if sys.platform != "darwin":
        logger.debug("[防休眠] 仅 macOS 支持")
        return False
    with _lock:
        if enabled and (_proc is None or _proc.poll() is not None):
            try:
                _proc = subprocess.Popen(
                    ["caffeinate", "-dimsu", "-w", str(os.getpid())],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                logger.info("[防休眠] 已启用 (caffeinate)")
            except (OSError, subprocess.SubprocessError, RuntimeError) as e:
                logger.warning(f"[防休眠] 启动失败: {e}")
                _proc = None
                return False
            except (ValueError, TypeError) as e:
                logger.warning(f"[防休眠] 启动失败: {e}")
                _proc = None
                return False
        elif not enabled and _proc is not None:
            try:
                _proc.terminate()
                try:
                    _proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    _proc.kill()
                    try:
                        _proc.wait(timeout=2)
                    except subprocess.TimeoutExpired as _exc:
                        logger.debug("[apply] 忽略 subprocess.TimeoutExpired: %s", _exc)
            except (subprocess.SubprocessError, OSError, RuntimeError) as e:
                # 进程可能仍在防休眠，_proc 置 None 会让状态查询误报"已关闭"
                logger.warning(f"[防休眠] 停止 caffeinate 失败，进程可能仍在运行: {e}", exc_info=True)
                return False
            except (ValueError, TypeError) as e:
                logger.warning(f"[防休眠] 停止 caffeinate 失败，进程可能仍在运行: {e}", exc_info=True)
                return False
            _proc = None
            logger.info("[防休眠] 已关闭")
        return True


# @link:block FnUtilsPowerIsActive_0faeba = Structure
def is_active() -> bool:
    return _proc is not None and _proc.poll() is None


class _BuiltinPreventSleep:
    """内置防休眠服务：方法转调模块级函数。

    不直接把实现搬进来：既有测试与调用点 patch 的是 ``utils.power.apply`` 这些
    名字，另起一份实现会让那些 patch 静默失效。
    """

    name = "caffeinate"

# @link:block FnUtilsPowerApply_45a710 = Structure
    def apply(self, enabled: bool) -> bool:
        return apply(enabled)

# @link:block FnUtilsPowerProcess_9d3314 = Structure
    def process(self):
        return get_process()

# @link:block FnUtilsPowerIsActive_ec2ced = Structure
    def is_active(self) -> bool:
        return is_active()


_builtin_prevent_sleep = _BuiltinPreventSleep()


# @link:block FnUtilsPowerGetPreventSleep_31f44e = Structure
def get_prevent_sleep():
    """端口优先取防休眠实现：接管 ``prevent_sleep`` 端口 = 换掉装配层用的那一整套。

    装配层要的是**两件事**：应用设置（``apply``）和把拉起的常驻子进程交出去登记
    （``process``）。只把 ``apply`` 做成端口的话，插件换了机制（不是 caffeinate）
    之后，登记表里收编的还是内置那个子进程——旧进程留在机器上。

    bootstrap 注册的 provider 必须是 ``_default_prevent_sleep`` 而不是本函数，
    否则端口→本函数→端口 一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("prevent_sleep")
    if factory is None:
        return _default_prevent_sleep()
    return factory()


# @link:block FnUtilsPowerDefaultPreventSleep_9766af = Structure
def _default_prevent_sleep():
    return _builtin_prevent_sleep
