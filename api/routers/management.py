"""
管理路由 — 自定义 Agent 与人设预设管理
"""
import uuid
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from utils.logger import setup_logger

logger = setup_logger("api_main")
router = APIRouter()


def _settings():
    import api.main as _api_main

    return _api_main.settings


# ── 自定义 Agent 管理 ──

# @link:block FnApiMainCreateCustomAgent_dbf4af = Structure
@router.post("/management/orchestration/agents")
async def create_custom_agent(body: dict = None):
    """新增自定义 agent（存入 personas.yaml）"""
    settings = _settings()
    body = body or {}
    role = (body.get("role") or "").strip()
    name = (body.get("name") or "").strip()
    tier = (body.get("tier") or "").strip()
    if not role or not name or not tier:
        return JSONResponse(status_code=422, content={"success": False,
                            "error": {"code": "VALIDATION_ERROR", "message": "role/name/tier 不能为空"}})
    if tier not in ("large", "supervisor", "expert"):
        return JSONResponse(status_code=422, content={"success": False,
                            "error": {"code": "VALIDATION_ERROR", "message": "tier 必须是 large/supervisor/expert"}})
    from config.prompts.loader import get_loader
    builtin_roles = ((get_loader().load("roles") or {}).get("roles") or {}).keys()
    if role in builtin_roles:
        return JSONResponse(status_code=409, content={"success": False,
                            "error": {"code": "CONFLICT", "message": f"角色 {role} 与内置 agent 冲突"}})
    if settings.get_custom_agent(role):
        return JSONResponse(status_code=409, content={"success": False,
                            "error": {"code": "CONFLICT", "message": f"角色 {role} 已存在"}})
    agent_data = {
        "role": role,
        "name": name,
        "tier": tier,
        "personality": body.get("personality", ""),
        "speaking_style": body.get("speaking_style", ""),
        "expertise": body.get("expertise", ""),
        "model_id": body.get("model_id", ""),
    }
    try:
        settings.set_custom_agent(role, agent_data)
    except Exception as e:
        logger.error(f"自定义 agent 保存失败: {role} - {e}")
        return JSONResponse(status_code=500, content={"success": False,
                            "error": {"code": "SAVE_FAILED", "message": f"保存失败: {e}"}})
    logger.info(f"自定义 agent 已创建: {role}")
    return {"success": True, "data": {"agent": agent_data}}


# @link:block FnApiMainDeleteCustomAgent_c438c9 = Structure
@router.delete("/management/orchestration/agents/{role}")
async def delete_custom_agent(role: str):
    """删除自定义 agent（persona/override/tools/params 由 delete_custom_agent 一并清理）"""
    settings = _settings()
    try:
        if settings.delete_custom_agent(role):
            logger.info(f"自定义 agent 已删除: {role}")
            return {"success": True}
    except (OSError, ValueError, TypeError, KeyError) as e:
        logger.error(f"自定义 agent 删除失败: {role} - {e}")
        return JSONResponse(status_code=500, content={"success": False,
                            "error": {"code": "DELETE_FAILED", "message": f"删除失败: {e}"}})
    return JSONResponse(status_code=404, content={"success": False,
                        "error": {"code": "NOT_FOUND", "message": f"未找到自定义 agent: {role}"}})


# @link:block FnApiMainToggleAgentActive_9b9e0e = Structure
@router.put("/management/orchestration/agents/{role}/active")
async def toggle_agent_active(role: str, body: dict = None):
    """切换 agent 启用/禁用状态"""
    settings = _settings()
    body = body or {}
    raw_active = body.get("active", True)
    if not isinstance(raw_active, bool):
        return JSONResponse(status_code=422, content={"success": False,
                            "error": {"code": "VALIDATION_ERROR", "message": "active 必须为布尔值"}})
    active = raw_active
    from config.prompts.loader import get_loader
    builtin_roles = (get_loader().load("roles") or {}).get("roles") or {}
    is_builtin = role in builtin_roles
    is_custom = settings.get_custom_agent(role) is not None
    if not is_builtin and not is_custom:
        return JSONResponse(status_code=404, content={"success": False,
                            "error": {"code": "NOT_FOUND", "message": f"未找到 agent: {role}"}})
    agent_tier = None
    if role in builtin_roles:
        agent_tier = builtin_roles[role].get("tier", "")
    elif is_custom:
        agent_tier = (settings.get_custom_agent(role) or {}).get("tier", "")
    try:
        if active and agent_tier == "large":
            settings.deactivate_and_set_active(role, agent_tier, builtin_roles, active)
        else:
            settings.set_agent_active(role, active)
    except Exception as e:
        logger.error(f"Agent 启用状态保存失败: {role} - {e}")
        return JSONResponse(status_code=500, content={"success": False,
                            "error": {"code": "SAVE_FAILED", "message": f"保存失败: {e}"}})
    logger.info(f"Agent {role} active={active}")
    return {"success": True, "data": {"role": role, "active": active}}


# ── 人设预设管理 ──

# @link:block FnApiMainListPersonaPresets_c42543 = Structure
@router.get("/management/persona-presets")
async def list_persona_presets():
    """列出所有人设预设"""
    return {"success": True, "data": {"presets": _settings().get_persona_presets()}}


# @link:block FnApiMainSavePersonaPreset_12edfc = Structure
@router.post("/management/persona-presets")
async def save_persona_preset(body: dict = None):
    """保存人设预设（将当前所有人设存为预设）"""
    settings = _settings()
    body = body or {}
    name = (body.get("name") or "").strip()
    if not name:
        return JSONResponse(status_code=422, content={"success": False,
                            "error": {"code": "VALIDATION_ERROR", "message": "预设名不能为空"}})
    preset_id = body.get("id") or str(uuid.uuid4())[:8]
    personas = body.get("personas") or {}
    if not personas:
        from config.prompts.loader import get_loader
        roles = (get_loader().load("roles") or {}).get("roles") or {}
        for key in list(roles.keys()) + [ca["role"] for ca in settings.get_custom_agents()]:
            p = settings.get_persona(key)
            if p:
                personas[key] = p
    try:
        preset = settings.save_persona_preset(preset_id, name, personas)
    except Exception as e:
        logger.error(f"人设预设保存失败: {name} - {e}")
        return JSONResponse(status_code=500, content={"success": False,
                            "error": {"code": "SAVE_FAILED", "message": f"保存失败: {e}"}})
    logger.info(f"人设预设已保存: {name} ({preset_id})")
    return {"success": True, "data": {"preset": preset}}


# @link:block FnApiMainDeletePersonaPreset_e55534 = Structure
@router.delete("/management/persona-presets/{preset_id}")
async def delete_persona_preset(preset_id: str):
    """删除人设预设"""
    try:
        if _settings().delete_persona_preset(preset_id):
            logger.info(f"人设预设已删除: {preset_id}")
            return {"success": True}
    except (OSError, ValueError, TypeError, KeyError) as e:
        logger.error(f"人设预设删除失败: {preset_id} - {e}")
        return JSONResponse(status_code=500, content={"success": False,
                            "error": {"code": "DELETE_FAILED", "message": f"删除失败: {e}"}})
    return JSONResponse(status_code=404, content={"success": False,
                        "error": {"code": "NOT_FOUND", "message": f"未找到预设: {preset_id}"}})


# @link:block FnApiMainApplyPersonaPreset_9f10a6 = Structure
@router.put("/management/persona-presets/{preset_id}/apply")
async def apply_persona_preset(preset_id: str):
    """应用人设预设（将预设人设写入当前生效值）"""
    try:
        if _settings().apply_persona_preset(preset_id):
            logger.info(f"人设预设已应用: {preset_id}")
            return {"success": True}
    except (OSError, ValueError, TypeError, KeyError) as e:
        logger.error(f"人设预设应用失败: {preset_id} - {e}")
        return JSONResponse(status_code=500, content={"success": False,
                            "error": {"code": "SAVE_FAILED", "message": f"应用失败: {e}"}})
    return JSONResponse(status_code=404, content={"success": False,
                        "error": {"code": "NOT_FOUND", "message": f"未找到预设: {preset_id}"}})
