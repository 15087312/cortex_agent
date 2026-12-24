"""
运行时配置路由 — 配置读写、人设、记忆库管理、角色工具/模型参数、本机会话换取
"""
import os
from typing import Optional
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from infra.errors import ErrorCode, error_response
from modules.management.sensitive_setup import (
    SENSITIVE_CONFIG_KEYS as _SENSITIVE_CONFIG_KEYS,
    URL_TO_KEY_BINDING as _URL_TO_KEY_BINDING,
)
from utils.logger import setup_logger

logger = setup_logger("api_main")
router = APIRouter()


class PutConfigRequest(BaseModel):
    value: str | int | float | bool
    system_override: Optional[str] = None  # 高级设置：完整系统提示词覆盖（可选）


class MemoryLibRequest(BaseModel):
    name: str = ""  # 新建 / 切换时用的记忆库名
    old_name: str = ""  # 重命名：旧名
    new_name: str = ""  # 重命名：新名


def _api_main_mod():
    import api.main as _api_main

    return _api_main


# @link:block FnApiMainGetConfig_3c8351 = Structure
@router.get("/config")
async def get_config():
    """读取当前运行时配置（仅返回可修改的配置项；所有密钥/口令类字段强制脱敏，绝不回传明文）"""
    m = _api_main_mod()
    settings = m.settings
    config_data = {}
    for key in m._MODIFIABLE_CONFIG_KEYS:
        val = getattr(settings, key, None)
        if val is None:
            val = getattr(settings, key.lower(), None)
        if val is not None:
            actual = key if key in type(settings).model_fields else key.lower()
            ku = actual.upper()
            if ku in _SENSITIVE_CONFIG_KEYS or any(tok in ku for tok in ("API_KEY", "SECRET", "PASSWORD", "TOKEN")):
                config_data[actual] = "***" if str(val).strip() else ""
            else:
                config_data[actual] = val
    return {"data": config_data}


# @link:block FnApiMainGetPersonas_2899c0 = Structure
@router.get("/config/personas")
async def get_personas():
    """返回所有角色的人设：默认 / 自定义 / 当前生效（供设置页编辑）"""
    settings = _api_main_mod().settings
    from config.prompts.loader import get_loader

    roles = (get_loader().load("roles") or {}).get("roles") or {}
    result = []
    for key, data in roles.items():
        custom = settings.get_persona(key)
        result.append({
            "role": key,
            "name": data.get("name", key),
            "tier": data.get("tier", ""),
            "default": data.get("personality", ""),
            "custom": custom,
            "system_override": settings.get_system_override(key),
        })
    return {"success": True, "data": {"personas": result}}


# ── 记忆库管理（多记忆库切换 + 命名）──

# @link:block FnApiMainGetMemoryLibs_f53968 = Structure
@router.get("/config/memory-libs")
async def get_memory_libs():
    """列出所有记忆库（含当前库与事件数）"""
    settings = _api_main_mod().settings
    data = settings.get_memory_libs()
    current = data.get("current", "")
    libs = []
    for name, lib in (data.get("libs", {}) or {}).items():
        libs.append({
            "name": name,
            "current": name == current,
            "event_count": settings.memory_lib_event_count(name),
        })
    return {"success": True, "data": {"current": current, "libs": libs}}


# @link:block FnApiMainCreateMemoryLib_b00221 = Structure
@router.post("/config/memory-libs")
async def create_memory_lib(body: MemoryLibRequest):
    """创建并命名一个新记忆库，并切换过去"""
    settings = _api_main_mod().settings
    name = (body.name or "").strip()
    if not name:
        return JSONResponse(status_code=422, content=error_response(ErrorCode.VALIDATION_ERROR, "记忆库名不能为空").model_dump())
    try:
        lib = settings.create_memory_lib(name)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.error(f"记忆库创建失败: {name} - {e}")
        return JSONResponse(status_code=500, content=error_response(ErrorCode.INTERNAL_ERROR, f"创建失败: {e}").model_dump())
    if lib is None:
        return JSONResponse(status_code=409, content=error_response(ErrorCode.BAD_REQUEST, f"记忆库 '{name}' 已存在").model_dump())
    return {"success": True, "data": {"name": name, "lib": lib}}


# @link:block FnApiMainSwitchMemoryLib_f9c883 = Structure
@router.put("/config/memory-libs/current")
async def switch_memory_lib(body: MemoryLibRequest):
    """切换当前记忆库"""
    settings = _api_main_mod().settings
    name = (body.name or "").strip()
    try:
        if not settings.switch_memory_lib(name):
            return JSONResponse(status_code=404, content=error_response(ErrorCode.NOT_FOUND, f"记忆库 '{name}' 不存在").model_dump())
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.error(f"记忆库切换失败: {name} - {e}")
        return JSONResponse(status_code=500, content=error_response(ErrorCode.INTERNAL_ERROR, f"切换失败: {e}").model_dump())
    return {"success": True, "data": {"current": name}}


# @link:block FnApiMainRenameMemoryLib_161427 = Structure
@router.put("/config/memory-libs/rename")
async def rename_memory_lib(body: MemoryLibRequest):
    """重命名记忆库"""
    settings = _api_main_mod().settings
    old = (body.old_name or "").strip()
    new = (body.new_name or "").strip()
    if not old or not new:
        return JSONResponse(status_code=422, content=error_response(ErrorCode.VALIDATION_ERROR, "需提供 old_name 与 new_name").model_dump())
    try:
        if not settings.rename_memory_lib(old, new):
            return JSONResponse(status_code=409, content=error_response(ErrorCode.BAD_REQUEST, "重命名失败（记忆库不存在或名称冲突）").model_dump())
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.error(f"记忆库重命名失败: {old} -> {new} - {e}")
        return JSONResponse(status_code=500, content=error_response(ErrorCode.INTERNAL_ERROR, f"重命名失败: {e}").model_dump())
    return {"success": True, "data": {"old_name": old, "new_name": new}}


# @link:block FnApiMainDeleteMemoryLib_ae8b70 = Structure
@router.delete("/config/memory-libs/{name}")
async def delete_memory_lib(name: str):
    """删除记忆库（默认库不可删；若删的是当前库则切回默认）"""
    settings = _api_main_mod().settings
    try:
        if not settings.delete_memory_lib(name):
            return JSONResponse(status_code=404, content=error_response(ErrorCode.NOT_FOUND, f"记忆库 '{name}' 不存在或不可删除").model_dump())
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.error(f"记忆库删除失败: {name} - {e}")
        return JSONResponse(status_code=500, content=error_response(ErrorCode.INTERNAL_ERROR, f"删除失败: {e}").model_dump())
    return {"success": True, "data": {"deleted": name}}


# @link:block FnApiMainUpdatePersona_1eb7ae = Structure
@router.put("/config/persona/{role}")
async def update_persona(role: str, body: PutConfigRequest):
    """更新指定角色的人设提示词（value 为空则恢复默认；system_override 可选）"""
    settings = _api_main_mod().settings
    try:
        result = settings.set_persona_and_override(
            role,
            str(body.value or ""),
            body.system_override if body.system_override is not None else None,
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.error(f"人设保存失败: {role} - {e}")
        return JSONResponse(status_code=500, content={"success": False,
                            "error": {"code": "SAVE_FAILED", "message": f"保存失败: {e}"}})
    logger.info(f"人设已更新: {role}")
    return {
        "success": True,
        "data": {
            "role": role,
            "custom": result["persona"],
            "system_override": result["system_override"],
        },
    }


# @link:block FnApiMainGetRoleTools_4e3ab3 = Structure
@router.get("/config/tools/{role}")
async def get_role_tools(role: str):
    """读取指定角色的工具权限覆盖 {whitelist, blacklist}"""
    return {"success": True, "data": {"role": role, "tools": _api_main_mod().settings.get_role_tools(role)}}


# @link:block FnApiMainUpdateRoleTools_bf0426 = Structure
@router.put("/config/tools/{role}")
async def update_role_tools(role: str, body: dict = None):
    """写入指定角色的工具权限覆盖 {whitelist: [], blacklist: []}（空则清除）"""
    settings = _api_main_mod().settings
    body = body or {}
    cfg = body.get("tools") or {}
    if not isinstance(cfg, dict):
        return JSONResponse(status_code=422, content={"success": False,
                            "error": {"code": "VALIDATION_ERROR", "message": "tools 需为对象 {whitelist, blacklist}"}})
    try:
        settings.set_role_tools(role, cfg)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.error(f"工具权限保存失败: {role} - {e}")
        return JSONResponse(status_code=500, content={"success": False,
                            "error": {"code": "SAVE_FAILED", "message": f"保存失败: {e}"}})
    logger.info(f"工具权限已更新: {role}")
    return {"success": True, "data": {"role": role, "tools": settings.get_role_tools(role)}}


# @link:block FnApiMainGetModelParams_daa7cf = Structure
@router.get("/config/model-params/{role}")
async def get_model_params(role: str):
    """读取指定角色的模型参数覆盖 {temperature, max_tokens}"""
    return {"success": True, "data": {"role": role, "params": _api_main_mod().settings.get_model_params(role)}}


# @link:block FnApiMainUpdateModelParams_6b05f8 = Structure
@router.put("/config/model-params/{role}")
async def update_model_params(role: str, body: dict = None):
    """写入指定角色的模型参数覆盖（空则清除）"""
    settings = _api_main_mod().settings
    body = body or {}
    params = body.get("params") or {}
    if not isinstance(params, dict):
        return JSONResponse(status_code=422, content={"success": False,
                            "error": {"code": "VALIDATION_ERROR", "message": "params 需为对象"}})
    try:
        settings.set_model_params(role, params)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.error(f"模型参数保存失败: {role} - {e}")
        return JSONResponse(status_code=500, content={"success": False,
                            "error": {"code": "SAVE_FAILED", "message": f"保存失败: {e}"}})
    try:
        from modules.thinking.model_factory import get_model_factory

        await get_model_factory().reload_from_config()
        logger.info(f"模型参数已更新并重建实例: {role}")
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.warning(f"模型参数已保存但实例重建失败: {e}")
    return {"success": True, "data": {"role": role, "params": settings.get_model_params(role)}}


# @link:block FnApiMainGetApiKey_989b5c = Structure
@router.get("/config/api-key")
async def get_api_key(request: Request):
    m = _api_main_mod()
    return JSONResponse(
        {"success": True, "data": {"configured": bool(m._SIMPLE_API_KEY), "api_key": ""}},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/config/client-session")
async def local_client_session(request: Request):
    from infra.local_session import issue, local_origin, trusted_proxy

    m = _api_main_mod()
    if not (
        m._is_loopback_client(request)
        and local_origin(request.headers.get("origin", ""))
        and trusted_proxy(request.headers)
    ):
        return JSONResponse({"success": False}, status_code=403)
    token = issue("ui", m._SIMPLE_API_KEY, 900) if m._SIMPLE_API_KEY else ""
    return JSONResponse(
        {"success": True, "data": {"session_token": token, "expires_in": 900}},
        headers={"Cache-Control": "no-store"},
    )


# @link:block FnApiMainUpdateConfig_946514 = Structure
@router.put("/config/{key}")
async def update_config(key: str, body: PutConfigRequest):
    """更新运行时配置项（仅限允许列表内的非敏感 key；敏感 key 统一走 /setup/sensitive/apply）"""
    m = _api_main_mod()
    settings = m.settings
    key_upper = key.upper()
    if key_upper in _SENSITIVE_CONFIG_KEYS:
        msg = f"密钥配置项 '{key_upper}' 请通过安全向导 (/setup/sensitive/apply) 保存"
        return JSONResponse(
            status_code=409,
            content={
                "success": False,
                "code": "USE_SENSITIVE_SETUP",
                "message": msg,
                "endpoint": "/setup/sensitive/apply",
                "error": {"code": "USE_SENSITIVE_SETUP", "message": msg},
            },
        )
    paired_key = _URL_TO_KEY_BINDING.get(key_upper)
    if paired_key and bool(str(getattr(settings, paired_key, "") or "").strip()):
        cur_url = str(getattr(settings, key_upper, "") or "").strip()
        new_url = str(body.value or "").strip()
        if new_url != cur_url:
            msg = f"'{key_upper}' 已绑定密钥 '{paired_key}'，为防止密钥发送到新地址，请在安全向导中同时更新地址与密钥"
            return JSONResponse(
                status_code=409,
                content={
                    "success": False,
                    "code": "USE_SENSITIVE_SETUP",
                    "message": msg,
                    "endpoint": "/setup/sensitive/apply",
                    "error": {"code": "USE_SENSITIVE_SETUP", "message": msg},
                },
            )
    if key_upper not in m._MODIFIABLE_CONFIG_KEYS:
        return JSONResponse(
            status_code=403,
            content=error_response(ErrorCode.FORBIDDEN, f"配置项 '{key}' 不允许通过 API 修改").model_dump(),
        )

    fields = type(settings).model_fields
    key_lower = key.lower()
    actual = (
        key_upper
        if key_upper in fields
        else (key if key in fields else (key_lower if key_lower in fields else None))
    )
    field_info = fields.get(actual) if actual else None
    if field_info is None or actual is None:
        return JSONResponse(
            status_code=404,
            content=error_response(ErrorCode.NOT_FOUND, f"配置项 '{key_upper}' 不存在").model_dump(),
        )

    try:
        import inspect
        from pydantic import TypeAdapter

        validated = TypeAdapter(field_info.annotation).validate_python(body.value)
        settings_cls = type(settings)
        for _dec in settings_cls.__pydantic_decorators__.field_validators.values():
            if actual in _dec.info.fields or "*" in _dec.info.fields:
                _fn = _dec.func
                if isinstance(_fn, classmethod):
                    validated = _fn.__func__(settings_cls, validated)
                elif inspect.ismethod(_fn):
                    validated = _fn(validated)
                else:
                    validated = _fn(settings_cls, validated)
    except Exception as e:
        return JSONResponse(
            status_code=422,
            content=error_response(ErrorCode.VALIDATION_ERROR, f"配置值校验失败: {e}").model_dump(),
        )

    try:
        old_value = getattr(settings, actual, None)
        settings.save_user_config([actual], values={actual: validated})
        object.__setattr__(settings, actual, validated)
        if key_upper == "CORTEX_MODE":
            os.environ["CORTEX_MODE"] = str(validated)
        if key_upper in m._MODEL_CONFIG_KEYS:
            try:
                from modules.thinking.model_factory import get_model_factory

                await get_model_factory().reload_from_config()
                logger.info(f"模型配置已变更，重建模型实例: {key_upper}")
            except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as _reload_err:
                logger.warning(f"模型实例重建失败（可手动重启后端）: {_reload_err}")
        if key_upper in {
            "LARGE_MODEL_CONTEXT_LENGTH",
            "MEDIUM_MODEL_CONTEXT_LENGTH",
            "SMALL_MODEL_CONTEXT_LENGTH",
            "CONTEXT_WINDOW_SIZE",
        }:
            try:
                from modules.thinking import projections as _proj

                _proj.sync_active_context_window()
                logger.info(f"上下文窗口配置已同步到活跃会话: {key_upper} = {validated}")
            except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as _ctx_sync_err:
                logger.warning(f"活跃会话上下文窗口同步失败: {_ctx_sync_err}")
        if key_upper in m._MEMORY_MODEL_CONFIG_KEYS:
            try:
                from modules.memory.event_reducer import reset_memory_model_client

                reset_memory_model_client()
                logger.info(f"记忆模型配置已变更，重置记忆模型客户端缓存: {key_upper}")
            except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as _mem_reload_err:
                logger.warning(f"记忆模型缓存重置失败: {_mem_reload_err}")
        try:
            if key_upper == "PREVENT_SLEEP":
                m._apply_prevent_sleep(bool(validated))
            elif key_upper == "LAUNCH_AT_STARTUP":
                from utils.autostart import apply as _apply_autostart

                _apply_autostart(bool(validated))
            elif key_upper == "DESKTOP_PET_ENABLED":
                from modules.desktop_pet.pet_engine import PetEngine
                from modules.desktop_pet.window_supervisor import get_pet_window_supervisor
                from modules.perception.events.bus import get_event_bus

                try:
                    _bus = get_event_bus()
                    engine = PetEngine.get_instance(_bus)
                    if getattr(engine, "_event_bus", None) is None and _bus is not None:
                        engine._event_bus = _bus
                    if validated:
                        engine.start()
                        if m._should_auto_launch_pet_window():
                            win_res = get_pet_window_supervisor().start()
                            logger.info(f"桌宠与桌宠窗口已启动（运行时开启）: {win_res}")
                        else:
                            logger.info("桌宠已启动（运行时开启）")
                    else:
                        if m._should_auto_launch_pet_window():
                            get_pet_window_supervisor().stop()
                        engine.stop()
                        logger.info("桌宠与桌宠窗口已停止（运行时关闭）")
                except Exception as _pet_err:
                    logger.warning(f"桌宠运行时切换失败: {_pet_err}")
        except Exception as e:
            logger.warning(f"系统级配置应用失败 {key}: {e}")
        logger.info(f"配置已更新: {actual} = {validated} (旧值: {old_value})")
        return {
            "success": True,
            "data": {"key": actual, "old_value": old_value, "new_value": validated},
        }
    except Exception as e:
        logger.error(f"更新配置失败: {key} -> {e}")
        return JSONResponse(
            status_code=500,
            content=error_response(ErrorCode.INTERNAL_ERROR, f"更新配置失败: {e}").model_dump(),
        )
