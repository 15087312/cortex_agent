"""Management-facing module status ports."""
from __future__ import annotations

from typing import Any, Dict, Protocol, runtime_checkable


@runtime_checkable
class ModuleStatusPort(Protocol):
# @link:block FnModulesManagementCoreInterfacesGetStatus_4606a9 = Structure
    def get_status(self) -> Dict[str, Any]:
        """Return module status for management collection."""


class PerceptionStatusAdapter:
# @link:block FnModulesManagementCoreInterfacesGetStatus_0a4210 = Structure
    def get_status(self) -> Dict[str, Any]:
        import platform

        from infra.ports import resolve

        ps = resolve("perception.system")
        if ps is None:
            # 感知模块未加载：如实报告，不去 import 它（那会形成 management → perception 实依赖）
            return {"status": "unknown", "reason": "perception 未加载"}
        started = bool(getattr(ps, "_started", False))
        return {
            "status": "healthy" if started else "stopped",
            "platform": platform.system(),
            "started": started,
            "voice_detector": ps.voice_detector is not None,
            "world_state": ps.world_state is not None,
        }


class SecurityStatusAdapter:
# @link:block FnModulesManagementCoreInterfacesGetStatus_02c814 = Structure
    def get_status(self) -> Dict[str, Any]:
        from infra.ports import resolve

        port = resolve("security.port")
        if port is None:
            return {"status": "unknown", "reason": "security_system 未加载"}
        sec_state = port.get_security_state()
        audit_enabled = bool(sec_state.get("audit_enabled", True)) if isinstance(sec_state, dict) else True
        return {
            "status": "healthy" if sec_state is not None else "degraded",
            "audit_enabled": audit_enabled,
            "available": sec_state is not None,
            "state": sec_state,
        }


# @link:block FnModulesManagementCoreInterfacesGetPerceptionStatusPort_e8983e = Structure
def get_perception_status_port() -> ModuleStatusPort:
    return PerceptionStatusAdapter()


# @link:block FnModulesManagementCoreInterfacesGetSecurityStatusPort_09ad91 = Structure
def get_security_status_port() -> ModuleStatusPort:
    return SecurityStatusAdapter()


__all__ = [
    "ModuleStatusPort",
    "get_perception_status_port",
    "get_security_status_port",
]
