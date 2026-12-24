"""后端子进程登记 — 后端拉起的子进程统一登记，shutdown 时收编。

位置说明：原在 cortex/process_registry.py，已下沉 infra。纯基础设施（只依赖
标准库，与 cortex 无任何关系），消费者是 api、utils.power、desktop_pet。
留在 cortex 下会让 utils → cortex 与 cortex → infra 构成逻辑循环。
cortex/process_registry.py 保留同名转发壳。

caffeinate（utils.power）等常驻子进程此前只有模块内句柄、退出时从不终止，
后端重启/退出后会残留。这里提供登记表 + shutdown 收编，与 watchdog 的
「卫星进程绑定后端」互补：登记表覆盖后端直接拉起的子进程，watchdog 覆盖
外部拉起的卫星进程。
"""
import logging
import subprocess
import threading
from typing import List, Optional, Tuple

logger = logging.getLogger("process_registry")

_lock = threading.Lock()
_children: List[Tuple[str, subprocess.Popen]] = []


# @link:block FnInfraProcessRegistryRegister_38116f = Structure
def register(name: str, proc: Optional[subprocess.Popen]) -> None:
    """登记一个后端拉起的子进程（重复名字覆盖旧登记）"""
    if proc is None:
        return
    with _lock:
        _children[:] = [(n, p) for n, p in _children if n != name]
        _children.append((name, proc))


# @link:block FnInfraProcessRegistryUnregister_c78054 = Structure
def unregister(name: str) -> None:
    """取消登记（子进程被正常终止时）"""
    with _lock:
        _children[:] = [(n, p) for n, p in _children if n != name]


# @link:block FnInfraProcessRegistrySnapshot_83ff60 = Structure
def snapshot() -> List[Tuple[str, subprocess.Popen]]:
    with _lock:
        return list(_children)


# @link:block FnInfraProcessRegistryShutdownAllChildren_5bd0f4 = Structure
def shutdown_all_children(timeout: float = 3.0) -> None:
    """终止所有登记的子进程（先 SIGTERM，超时 SIGKILL）。幂等。"""
    with _lock:
        children = list(_children)
        _children.clear()
    for name, proc in children:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=1.0)
                    except (subprocess.TimeoutExpired, OSError) as _exc:
                        logger.debug("[shutdown_all_children] 忽略 (subprocess.TimeoutExpired, OSError): %s", _exc)
        except (subprocess.SubprocessError, OSError, ValueError, TypeError) as e:
            logger.warning(f"终止子进程 {name} 失败: {e}", exc_info=True)
            try:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except (subprocess.TimeoutExpired, OSError) as _exc:
                    logger.debug("[shutdown_all_children] 忽略 (subprocess.TimeoutExpired, OSError): %s", _exc)
            except (subprocess.SubprocessError, OSError, ValueError, TypeError) as e2:
                # 连 SIGKILL 都失败 = 进程很可能残留，必须 error 级告警
                logger.error(f"子进程 {name} 无法杀死，可能残留: {e2}", exc_info=True)
