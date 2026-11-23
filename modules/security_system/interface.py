# @link:block SecurityInterface_Guard = Guard
"""安全系统接口门面。"""
from __future__ import annotations

from typing import Dict, Tuple, Protocol, runtime_checkable


@runtime_checkable
class SecurityPort(Protocol):
# @link:block FnModulesSecuritySystemInterfaceValidateInput_047b07 = Structure
    def validate_input(self, user_input: str) -> Tuple[bool, str]: ...
# @link:block FnModulesSecuritySystemInterfaceGetSecurityState_f0fb61 = Structure
    def get_security_state(self) -> Dict[str, bool]: ...


_security_port: SecurityPort | None = None
# 显式 override：生产经 bootstrap 注册 capability 后，单例 setter 只写 _security_port
# 不会生效（get 优先取 capability）——测试/集成的接管语义必须优先于端口注册。
_security_port_override: SecurityPort | None = None


# @link:block FnModulesSecuritySystemInterfaceGetSecurityPort_229c95 = Structure
def get_security_port() -> SecurityPort:
    """优先返回显式接管的端口，其次取端口注册，最后回退内置单例。

    bootstrap 注册的 provider 必须是 ``_default_security_port`` 而不是本函数，
    否则端口→本函数→端口一调用就递归。
    """
    if _security_port_override is not None:
        return _security_port_override
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("security_port")
    if factory is None:
        return _default_security_port()
    return factory()


# @link:block FnModulesSecuritySystemInterfaceDefaultSecurityPort_77284c = Structure
def _default_security_port() -> SecurityPort:
    """返回默认安全端口。"""
    global _security_port
    if _security_port is None:
        from modules.security_system.api import get_security_api
        _security_port = get_security_api()  # type: ignore[assignment]
    return _security_port


# @link:block FnModulesSecuritySystemInterfaceSetSecurityPort_14b0f3 = Structure
def set_security_port(port: SecurityPort | None) -> None:
    """覆盖安全端口（优先于端口注册），None 表示撤销接管、恢复默认。"""
    global _security_port, _security_port_override
    _security_port_override = port
    _security_port = port
    if _security_port is None:
        from modules.security_system.api import get_security_api
        _security_port = get_security_api()  # type: ignore[assignment]


__all__ = ["SecurityPort", "get_security_port", "set_security_port"]
