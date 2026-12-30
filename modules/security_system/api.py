# @link:block SecurityAPI_Guard = Guard
"""
安全系统统一API - 全局唯一入口 + HTTP路由
"""
from typing import Tuple, Dict
import sqlite3
from fastapi import Depends, APIRouter, Body, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict
from infra.auth import require_api_key
from infra.errors import AppError, ErrorCode
from .security_level import SecurityLevel
from .switch_manager import SecuritySwitchManager
from .audit_logger import SecurityAuditLogger
from .validators import (
    CoreValidator, ContentValidator
)
from utils.logger import setup_logger

logger = setup_logger("security_api")

# 只读端点（GET）由中间件白名单控制（/security/status、/security/audit 免鉴权）；
# 写操作端点单独挂 require_api_key。
router = APIRouter(prefix="/security", tags=["安全系统"])


class SecurityAPI:
# @link:block FnModulesSecuritySystemApiInit_4cd6d8 = Structure
    def __init__(self):
        self.switch_manager = SecuritySwitchManager()
        self.audit_logger = SecurityAuditLogger()

        self.core_validator = CoreValidator()
        self.content_validator = ContentValidator()

        logger.info("安全系统API初始化完成")

# @link:block FnModulesSecuritySystemApiValidateInput_5ae610 = Structure
    def validate_input(self, user_input: str) -> Tuple[bool, str]:
        passed, result = self.core_validator.validate_all(user_input)
        self.audit_logger.log("输入校验", "L0", user_input, passed)
        if not passed:
            return False, result

        if self.switch_manager.is_enabled(SecurityLevel.CONTENT):
            passed, result = self.content_validator.validate(user_input)
            self.audit_logger.log("输入校验", "L1", user_input, passed)
            if not passed:
                return False, result

        return True, user_input

# @link:block FnModulesSecuritySystemApiSetSecuritySwitch_342128 = Structure
    def set_security_switch(self, level: SecurityLevel, enable: bool, user_auth: bool = False) -> bool:
        result = self.switch_manager.set_switch(level, enable, user_auth)
        if result:
            self.audit_logger.log("开关修改", level.value, f"设置为{enable}", True)
        return result

# @link:block FnModulesSecuritySystemApiGetSecurityState_8a2b05 = Structure
    def get_security_state(self) -> Dict[str, bool]:
        return self.switch_manager.get_all_state()

# @link:block FnModulesSecuritySystemApiGetAuditLogs_1453ee = Structure
    def get_audit_logs(self, limit: int = 50) -> list:
        return self.audit_logger.get_recent_logs(limit)


# ========== HTTP 路由 ==========

# @link:block FnModulesSecuritySystemApiGetSecurityStatus_aa5a34 = Structure
@router.get("/status")
async def get_security_status():
    """获取安全系统状态"""
    api = get_security_api()
    return {"success": True, "data": {
        "state": api.get_security_state(),
        "audit_enabled": True
    }}


# @link:block FnModulesSecuritySystemApiGetAuditLogs_4026b9 = Structure
@router.get("/audit")
async def get_audit_logs(limit: int = 50):
    """获取审计日志"""
    safe_limit = max(1, min(1000, int(limit)))
    api = get_security_api()
    logs = api.get_audit_logs(safe_limit)
    return {"success": True, "data": {"logs": logs, "count": len(logs)}}


# @link:block FnModulesSecuritySystemApiSetSecuritySwitch_eb9a3b = Structure
@router.post("/switch", dependencies=[Depends(require_api_key)])
async def set_security_switch(
    level: str,
    enable: bool
):
    """设置安全开关（路由已由 require_api_key 鉴权，显式传递 user_auth=True）"""
    api = get_security_api()
    try:
        sec_level = SecurityLevel(level)
        result = api.set_security_switch(sec_level, enable, user_auth=True)
        return {"success": True, "data": {"result": result}}
    except ValueError:
        raise AppError(ErrorCode.BAD_REQUEST, f"无效的安全级别: {level}")


# @link:block FnModulesSecuritySystemApiValidateInput_a64608 = Structure
@router.post("/validate/input", dependencies=[Depends(require_api_key)])
async def validate_input(content: str = Body(..., description="要校验的输入内容")):
    """校验输入 - SEC-13: Use request body instead of query parameters"""
    api = get_security_api()
    passed, result = api.validate_input(content)
    return {"success": True, "data": {"passed": passed, "result": result}}


class ReportGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    workspace: str
    model_id: str
    report_ids: list[str]
    expires_at: int | None = None
    mode: str | None = None


def _report_owner(request: Request, response: Response, key: str = Depends(require_api_key)):
    # No query-string credentials, forwarded clients or remote browser origins.
    from infra.local_session import local_origin
    response.headers["Cache-Control"] = "no-store"
    origin = request.headers.get("origin")
    if (not request.client or request.client.host not in ("127.0.0.1", "::1")
            or request.headers.get("sec-fetch-site", "").lower() == "cross-site"
            or any(h in request.headers for h in ("forwarded", "x-forwarded-for", "x-real-ip"))
            or request.headers.get("x-api-key") != key or (origin and not local_origin(origin))):
        raise HTTPException(403, "归档授权仅允许经过认证的本机请求")


@router.post("/report-grants", dependencies=[Depends(_report_owner)])
def issue_report_grant(body: ReportGrantRequest):
    from infra import report_authorization
    try:
        gid = report_authorization.issue(**body.model_dump())
    except ValueError:
        raise HTTPException(422, "请核对工作区、文件清单、模式和有效期") from None
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "归档目录或授权记录不可用") from None
    return {"grant_id": gid}


@router.get("/report-grants", dependencies=[Depends(_report_owner)])
def list_report_grants():
    from infra import report_authorization
    from config.settings import settings
    from infra.security_gate import get_identities
    primary = get_identities().get("orchestrator") or {}
    scope = {"workspace": settings.effective_workspace_dir, "mode": settings.effective_execution_mode,
             "model_id": primary.get("model_id", "") if primary.get("tier") == "large" else ""}
    try:
        return {"scope": scope, "grants": report_authorization.grants()}
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "授权记录不可用") from None


@router.delete("/report-grants/{grant_id}", dependencies=[Depends(_report_owner)])
def revoke_report_grant(grant_id: str):
    from infra import report_authorization
    try:
        if not report_authorization.revoke(grant_id):
            raise HTTPException(404, "未找到该授权")
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "撤销尚未确认") from None
    return {"revoked": True}


import threading as _threading

_security_api = None
_security_api_lock = _threading.Lock()


# @link:block FnModulesSecuritySystemApiGetSecurityApi_6bfa69 = Structure
def get_security_api() -> SecurityAPI:
    """端口优先取安全系统 API：接管 ``security_api`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_security_api`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("security_api")
    if factory is None:
        return _default_security_api()
    return factory()


# @link:block FnModulesSecuritySystemApiDefaultSecurityApi_3e5d06 = Structure
def _default_security_api() -> SecurityAPI:
    """获取安全系统 API 单例"""
    global _security_api
    if _security_api is None:
        with _security_api_lock:
            if _security_api is None:
                _security_api = SecurityAPI()
    return _security_api
