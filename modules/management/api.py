"""
管理 API - 统一控制中心 (Dashboard & Control Center)

为前端控制面板提供完整的数据接口，聚合所有核心模块状态。

API 端点：
1. /dashboard - 仪表盘总览
2. /system - 系统信息
3. /modules - 所有模块状态
4. /modules/{name} - 单个模块详情
5. /modules/{name}/action - 模块操作
6. /memory - 记忆模块
7. /tool-skills - 工具熟练度
9. /database - 数据库状态
10. /resources - 资源状态
"""
import subprocess
import sqlite3
from fastapi import APIRouter, HTTPException, Query, Path
from datetime import datetime
from pathlib import Path as FilePath

PROJECT_ROOT = FilePath(__file__).resolve().parents[2]
import time

from infra.errors import AppError, ErrorCode
from infra.sql_utils import quote_sqlite_ident
from modules.management.core.collector import ModuleRegistry, StatusCollector
from utils.logger import setup_logger

logger = setup_logger("management_api")

# 统一认证：使用 X-API-Key
router = APIRouter(prefix="/management", tags=["管理控制台"])

# 全局实例
_registry = ModuleRegistry()
_collector = StatusCollector(_registry)


# ==============================================================================
# 1. 仪表盘总览 (Dashboard Overview)
# ==============================================================================

# @link:block FnModulesManagementApiGetDashboard_7f1a39 = Structure
@router.get("/dashboard")
async def get_dashboard():
    """
    获取仪表盘核心数据
    """
    module_statuses = _collector.collect_all()
    
    healthy_count = sum(1 for m in module_statuses.values() if m.get("status") == "healthy")
    total_count = len(module_statuses)
    
    return {
        "success": True,
        "data": {
            "timestamp": datetime.now().isoformat(),
            "health": {
                "healthy_modules": healthy_count,
                "total_modules": total_count,
                "health_percent": round(healthy_count / total_count * 100) if total_count > 0 else 100
            },
            "modules": {
                name: info.get("status", "unknown")
                for name, info in module_statuses.items()
            },
            "api_requests": _recent_api_requests(),
        }
    }


# @link:block FnModulesManagementApiRecentApiRequests_7bcd33 = Structure
def _recent_api_requests(limit: int = 50) -> list:
    try:
        from modules.management.api_log_store import ApiLogStore
        store = ApiLogStore.get_instance()
        store.flush()
        return store.query(limit=limit, include_body=False)
    except (sqlite3.Error, ImportError, OSError, RuntimeError) as e:
        logger.warning(f"读取 API 请求日志失败，仪表盘将显示空列表: {e}")
        return []


# @link:block FnModulesManagementApiGetApiRequests_cd37cc = Structure
@router.get("/api-requests")
async def get_api_requests(method: str = "", path: str = "", status: int = 0,
                           limit: int = 50, offset: int = 0, since_hours: float = 0):
    """API 请求日志：按方法/路径/状态/时间筛选 + 分页（可追溯）"""
    from modules.management.api_log_store import ApiLogStore
    store = ApiLogStore.get_instance()
    store.flush()
    return {
        "success": True,
        "data": {
            "items": store.query(method, path, status, limit, offset, since_hours),
            "total": store.count(method, path, status, since_hours),
        }
    }


# @link:block FnModulesManagementApiGetApiRequestsStats_67d278 = Structure
@router.get("/api-requests/stats")
async def get_api_requests_stats(since_hours: float = 0):
    """API 请求统计：总量/平均耗时/按方法/按状态"""
    from modules.management.api_log_store import ApiLogStore
    store = ApiLogStore.get_instance()
    store.flush()
    return {"success": True, "data": store.stats(since_hours)}


# ==============================================================================
# 3. 模块管理 (Module Management)
# ==============================================================================

# @link:block FnModulesManagementApiGetAllModules_510413 = Structure
@router.get("/modules")
async def get_all_modules(count_only: bool = False):
    """默认返回实时模块状态。状态栏只需数量，跳过硬件探测和数据库统计。"""
    if count_only:
        return {"success": True, "data": {"total": len(_registry.get_all_modules())}}

    collected = _collector.collect_all()
    modules = []
    for info in _registry.get_all_modules():
        st = collected.get(info.name) or {}
        if st.get("status"):
            info.status = str(st["status"])
        info.last_check = time.time()
        modules.append({
            "name": info.name,
            "has_api": info.has_api,
            "has_core": info.has_core,
            "status": info.status,
            "last_check": datetime.fromtimestamp(info.last_check).isoformat()
        })
    
    return {
        "success": True,
        "data": {
            "modules": modules,
            "total": len(modules),
            "with_api": sum(1 for m in modules if m["has_api"]),
            "with_core": sum(1 for m in modules if m["has_core"])
        }
    }


# @link:block FnModulesManagementApiGetModulesStatus_2743c7 = Structure
@router.get("/modules/status")
async def get_modules_status():
    """获取所有模块状态详情"""
    return {
        "success": True,
        "data": _collector.collect_all()
    }


# @link:block FnModulesManagementApiGetModuleDetail_e9ffba = Structure
@router.get("/modules/{module_name}")
async def get_module_detail(
    module_name: str = Path(..., description="模块名称")
):
    """获取单个模块详情"""
    module = _registry.get_module(module_name)
    if not module:
        raise AppError(ErrorCode.NOT_FOUND, f"模块 {module_name} 不存在")
    
    status = _collector.collect_all().get(module_name, {})
    
    return {
        "success": True,
        "data": {
            "info": {
                "name": module.name,
                "path": module.module_path,
                "has_api": module.has_api,
                "has_core": module.has_core
            },
            "status": status
        }
    }


# @link:block FnModulesManagementApiGetOrchestration_d880bf = Structure
@router.get("/orchestration")
async def get_orchestration():
    """编排界面数据：Agent 定义（人设/模型/工具/覆盖）——合并内置 + 自定义 agent"""
    from config.prompts.loader import get_loader
    from config.settings import settings
    roles = (get_loader().load("roles") or {}).get("roles") or {}
    agents = []
    # 内置 agent（roles.yaml）
    for key, data in roles.items():
        agents.append({
            "role": key,
            "name": data.get("name", key),
            "tier": data.get("tier", ""),
            "personality": data.get("personality", ""),
            "speaking_style": data.get("speaking_style", ""),
            "expertise": data.get("expertise", ""),
            "model_id": data.get("model_id", ""),
            "custom_persona": settings.get_persona(key),
            "system_override": settings.get_system_override(key),
            "role_tools": settings.get_role_tools(key),
            "model_params": settings.get_model_params(key),
            "active": settings.get_agent_active(key),
            "is_custom": False,
        })
    # 自定义 agent（personas.yaml）
    for ca in settings.get_custom_agents():
        role = ca.get("role", "")
        if role:
            ca["custom_persona"] = settings.get_persona(role)
            ca["system_override"] = settings.get_system_override(role)
            ca["role_tools"] = settings.get_role_tools(role)
            ca["model_params"] = settings.get_model_params(role)
            ca["active"] = settings.get_agent_active(role)
            ca["is_custom"] = True
            agents.append(ca)
    agents.sort(key=lambda a: {"large": 0, "supervisor": 1, "expert": 2}.get(a["tier"], 9))
    return {"success": True, "data": {"agents": agents}}


# @link:block FnModulesManagementApiGetTodos_a9d3f3 = Structure
@router.get("/todos")
async def get_todos(session_id: str = ""):
    """读取指定会话的任务列表（todo 工具数据，按会话隔离）"""
    from infra.tool_manager.tools.todo import _load_todos
    return {"success": True, "data": {"todos": _load_todos(session_id)}}


# @link:block FnModulesManagementApiClearTodos_f3b17c = Structure
@router.delete("/todos")
async def clear_todos_api(session_id: str = ""):
    """清空指定会话的全部任务（前端"清空待办"按钮）"""
    from infra.tool_manager.tools.todo import clear_todos
    deleted = clear_todos(session_id)
    return {"success": True, "data": {"deleted": deleted}}


# @link:block FnModulesManagementApiSetTodoStatus_418284 = Structure
@router.put("/todos/{task_id}/status")
async def set_todo_status(task_id: str, body: dict = None, session_id: str = ""):
    """更新任务状态（前端勾选/取消完成）"""
    import time
    body = body or {}
    status = str(body.get("status", "pending"))
    if status not in ("pending", "in_progress", "completed"):
        return {"success": False, "error": {"code": "VALIDATION_ERROR", "message": f"无效状态: {status}"}}
    from infra.tool_manager.tools.todo import _load_todos, _save_todos
    todos = _load_todos(session_id)
    for t in todos:
        if t.get("id") == task_id:
            t["status"] = status
            t["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _save_todos(todos, session_id)
            return {"success": True, "data": {"id": task_id, "status": status, "todos": todos}}
    return {"success": False, "error": {"code": "NOT_FOUND", "message": f"任务不存在: {task_id}"}}


# @link:block FnModulesManagementApiListSkills_54193d = Structure
@router.get("/skills")
async def list_skills():
    """技能管理列表（含 enabled/source/metadata）"""
    from modules.thinking.skills import get_skill_manager
    return {"success": True, "data": {"skills": get_skill_manager().to_listing()}}


# @link:block FnModulesManagementApiGetForcedSkill_86108d = Structure
@router.get("/skills/forced")
async def get_forced_skill():
    """获取全局强制技能配置（非空时所有对话必须使用该技能，不可切换/停用）"""
    from config.settings import settings
    skill_id = settings.get_forced_skill()
    skill = None
    if skill_id:
        from modules.thinking.skills import get_skill_manager
        s = get_skill_manager().get_skill(skill_id)
        if s:
            skill = {"id": s.id, "name": s.name, "description": s.description[:120]}
    return {"success": True, "data": {"forced_skill": skill_id, "skill": skill}}


# @link:block FnModulesManagementApiSetForcedSkill_0ad203 = Structure
@router.put("/skills/forced")
async def set_forced_skill(body: dict = None):
    """设置/清除全局强制技能（body: {"skill_id": "xxx"} 或 {"skill_id": ""} 清除）"""
    body = body or {}
    from config.settings import settings
    skill_id = str(body.get("skill_id") or "").strip()
    if skill_id:
        from modules.thinking.skills import get_skill_manager
        s = get_skill_manager().get_skill(skill_id)
        if not s:
            return {"success": False, "error": {"code": "SKILL_NOT_FOUND", "message": f"技能不存在: {skill_id}"}}
        if not s.enabled:
            return {"success": False, "error": {"code": "SKILL_DISABLED", "message": f"技能已禁用: {skill_id}"}}
    try:
        settings.set_forced_skill(skill_id)
    except Exception as e:
        return {"success": False, "error": {"code": "SAVE_FAILED", "message": f"保存失败: {e}"}}
    skill = None
    if skill_id:
        from modules.thinking.skills import get_skill_manager
        s = get_skill_manager().get_skill(skill_id)
        skill = {"id": s.id, "name": s.name} if s else None
    return {"success": True, "data": {"forced_skill": skill_id, "skill": skill}}


# @link:block FnModulesManagementApiGetSkillDetail_184338 = Structure
@router.get("/skills/{skill_id}")
async def get_skill_detail(skill_id: str):
    """技能详情（含原文 raw_content 供编辑回填）"""
    from modules.thinking.skills import get_skill_manager
    skill = get_skill_manager().get_skill(skill_id)
    if not skill:
        return {"success": False, "error": {"code": "SKILL_NOT_FOUND", "message": f"技能不存在: {skill_id}"}}
    return {"success": True, "data": {
        "id": skill.id, "name": skill.name, "description": skill.description,
        "keywords": list(skill.keywords), "source": skill.source,
        "enabled": skill.enabled, "metadata": skill.metadata,
        "tool_rules": skill.tool_rules, "trigger": skill.trigger,
        "raw_content": skill.raw_content, "path": skill.path,
    }}


# @link:block FnModulesManagementApiCreateSkill_99ab25 = Structure
@router.post("/skills")
async def create_skill(body: dict = None):
    """创建新技能（写 skills/<id>/SKILL.md）"""
    body = body or {}
    from modules.thinking.skills import get_skill_manager
    ok, msg = get_skill_manager().create_skill(
        skill_id=str(body.get("id") or ""),
        name=str(body.get("name") or ""),
        description=str(body.get("description") or ""),
        keywords=body.get("keywords") or [],
        trigger=body.get("trigger"),
        tool_rules=body.get("tool_rules"),
    )
    if not ok:
        return {"success": False, "error": {"code": "SKILL_CREATE_ERROR", "message": msg}}
    return {"success": True, "data": {"message": msg}}


# @link:block FnModulesManagementApiUpdateSkill_bddbd1 = Structure
@router.put("/skills/{skill_id}")
async def update_skill(skill_id: str, body: dict = None):
    """更新技能（改 frontmatter/正文并重载）"""
    body = body or {}
    from modules.thinking.skills import get_skill_manager
    ok, msg = get_skill_manager().update_skill(
        skill_id,
        name=body.get("name") if "name" in body else None,
        description=body.get("description") if "description" in body else None,
        keywords=body.get("keywords") if "keywords" in body else None,
        trigger=body.get("trigger") if "trigger" in body else None,
        tool_rules=body.get("tool_rules") if "tool_rules" in body else None,
    )
    if not ok:
        return {"success": False, "error": {"code": "SKILL_UPDATE_ERROR", "message": msg}}
    return {"success": True, "data": {"message": msg}}


# @link:block FnModulesManagementApiSetSkillEnabled_d7748a = Structure
@router.put("/skills/{skill_id}/enabled")
async def set_skill_enabled(skill_id: str, body: dict = None):
    """启用/禁用技能"""
    body = body or {}
    from modules.thinking.skills import get_skill_manager
    ok, msg = get_skill_manager().set_enabled(skill_id, bool(body.get("enabled", True)))
    if not ok:
        return {"success": False, "error": {"code": "SKILL_STATE_ERROR", "message": msg}}
    return {"success": True, "data": {"id": skill_id, "enabled": bool(body.get("enabled", True))}}


# @link:block FnModulesManagementApiDeleteSkill_9a11b3 = Structure
@router.delete("/skills/{skill_id}")
async def delete_skill(skill_id: str):
    """删除技能（内置技能受保护）"""
    from modules.thinking.skills import get_skill_manager
    ok, msg = get_skill_manager().delete_skill(skill_id)
    if not ok:
        return {"success": False, "error": {"code": "SKILL_DELETE_ERROR", "message": msg}}
    return {"success": True, "data": {"message": msg}}


# @link:block FnModulesManagementApiReloadSkills_65666f = Structure
@router.post("/skills/reload")
async def reload_skills():
    """重载全部技能"""
    from modules.thinking.skills import get_skill_manager
    n = get_skill_manager().reload()
    return {"success": True, "data": {"count": n}}


# @link:block FnModulesManagementApiGetRoleSkills_6f08ae = Structure
@router.get("/config/role-skills/{role}")
async def get_role_skills(role: str):
    """读取角色可见技能白名单"""
    from config.settings import settings
    return {"success": True, "data": {"role": role, "skills": settings.get_role_skills(role)}}


# @link:block FnModulesManagementApiUpdateRoleSkills_3bc306 = Structure
@router.put("/config/role-skills/{role}")
async def update_role_skills(role: str, body: dict = None):
    """写入角色可见技能白名单（[] 或含 * 表示全部）"""
    body = body or {}
    from config.settings import settings
    ids = body.get("skills") or []
    if not isinstance(ids, list):
        return {"success": False, "error": {"code": "VALIDATION_ERROR", "message": "skills 需为数组"}}
    try:
        settings.set_role_skills(role, ids)
    except Exception as e:
        return {"success": False, "error": {"code": "SAVE_FAILED", "message": f"保存失败: {e}"}}
    return {"success": True, "data": {"role": role, "skills": settings.get_role_skills(role)}}


# @link:block FnModulesManagementApiOrchestrationPreview_835844 = Structure
@router.post("/orchestration/preview")
async def orchestration_preview(body: dict = None):
    """预览指定角色的实际 system prompt（应用人设/system_override 覆盖）"""
    from config.prompts.composer import PromptComposer, PromptRequest
    from config.settings import settings as _cfg
    body = body or {}
    role = str(body.get("role") or "orchestrator")
    tier = str(body.get("tier") or "large")
    try:
        composer = PromptRequest(
            tier=tier,
            role=role,
            mode=_cfg.effective_execution_mode,
        )
        prompt = PromptComposer().build_system(composer)
        return {"success": True, "data": {"role": role, "tier": tier, "prompt": prompt}}
    except Exception as e:
        return {"success": False, "error": {"code": "PREVIEW_ERROR", "message": str(e)}}


# @link:block FnModulesManagementApiOpenFolder_b870e7 = Structure
@router.post("/open-folder")
async def open_folder(body: dict = None):
    """打开模型/数据文件夹（Finder）——桌宠模型 / 语音模型 等（与设置项一一对应）"""
    import subprocess
    from pathlib import Path
    folder = (body or {}).get("folder", "") if isinstance(body, dict) else ""
    root = Path(__file__).resolve().parents[2]
    paths = {
        "pet": root / "frontend" / "pet" / "models",
        "voice": Path.home() / ".cache" / "whisper",
        "vision": root / "data" / "models" / "vision",
        "data": root / "data",
    }
    target = paths.get(folder)
    if not target:
        return {"success": False, "error": {"code": "BAD_FOLDER", "message": f"未知目录: {folder}"}}
    try:
        target.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(["open", str(target)])
        return {"success": True, "data": {"folder": str(target)}}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as e:
        return {"success": False, "error": {"code": "OPEN_FAILED", "message": str(e)}}


# @link:block FnModulesManagementApiPickFolderNative_86fe23 = Structure
def _pick_folder_native(initial_dir: str = "", prompt: str = "选择工作区文件夹") -> tuple[str, bool]:
    """跨平台呼出系统原生文件夹选择器；返回 (path, cancelled)。"""
    import subprocess
    import sys as _sys
    from pathlib import Path

    init_path = ""
    if initial_dir:
        try:
            p = Path(initial_dir).expanduser().resolve()
            if p.is_dir():
                init_path = str(p)
        except Exception:
            init_path = ""

    if _sys.platform == "darwin":
        # 通过 osascript argv 传参而非字符串拼接，彻底阻断 AppleScript 注入（含反斜杠/引号逃逸）
        if init_path:
            script = (
                'on run argv\n'
                '  set p to item 1 of argv\n'
                '  set d to item 2 of argv\n'
                '  return POSIX path of (choose folder with prompt p default location (POSIX file d))\n'
                'end run'
            )
            cmd = ["osascript", "-e", script, "--", prompt, init_path]
        else:
            script = (
                'on run argv\n'
                '  set p to item 1 of argv\n'
                '  return POSIX path of (choose folder with prompt p)\n'
                'end run'
            )
            cmd = ["osascript", "-e", script, "--", prompt]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode != 0:
            return "", True
        picked = (res.stdout or "").strip().rstrip("/") or "/"
        return picked, False

    if _sys.platform.startswith("win"):
        # 通过环境变量传入 prompt / init_path，彻底阻断 PowerShell 单引号注入
        import os as _os
        env = _os.environ.copy()
        env["CORTEX_PICK_PROMPT"] = prompt
        env["CORTEX_PICK_INIT"] = init_path
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$d.Description = $env:CORTEX_PICK_PROMPT; "
            "if ($env:CORTEX_PICK_INIT) { $d.SelectedPath = $env:CORTEX_PICK_INIT }; "
            "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.SelectedPath }"
        )
        res = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=180, env=env)
        picked = (res.stdout or "").strip()
        if not picked:
            return "", True
        return picked, False

    # Linux: 优先 zenity，其次 kdialog
    for cmd in (
        ["zenity", "--file-selection", "--directory", f"--title={prompt}"],
        ["kdialog", "--getexistingdirectory", init_path or str(Path.home())],
    ):
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            if res.returncode == 0 and (res.stdout or "").strip():
                return res.stdout.strip().rstrip("/") or "/", False
            return "", True
        except FileNotFoundError:
            continue
    raise RuntimeError("当前系统未检测到可用的文件夹选择对话框工具（osascript/powershell/zenity/kdialog）")


# @link:block FnModulesManagementApiPickFolder_a6130d = Structure
@router.post("/pick-folder")
async def pick_folder(body: dict = None):
    """呼出系统原生文件夹选择器，供前端选择工作区目录。"""
    import asyncio as _asyncio
    initial = str((body or {}).get("initial_dir") or "").strip() if isinstance(body, dict) else ""
    prompt = str((body or {}).get("prompt") or "选择工作区文件夹").strip() if isinstance(body, dict) else "选择工作区文件夹"
    try:
        picked, cancelled = await _asyncio.to_thread(_pick_folder_native, initial, prompt)
        return {"success": True, "data": {"path": picked, "cancelled": cancelled}}
    except (subprocess.SubprocessError, OSError) as e:
        return {"success": False, "error": {"code": "PICK_FOLDER_FAILED", "message": str(e)}}


# @link:block FnModulesManagementApiListVisionModels_9a768b = Structure
@router.get("/vision-models")
async def list_vision_models():
    """扫描本地视觉模型文件夹，返回可用模型列表"""
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    vision_dir = root / "data" / "models" / "vision"
    vision_dir.mkdir(parents=True, exist_ok=True)

    models = []
    for item in sorted(vision_dir.iterdir()):
        if not item.is_dir():
            continue
        # 检查是否是有效的模型目录（包含 config.json 或 preprocessor_config.json）
        cfg = item / "config.json"
        pre_cfg = item / "preprocessor_config.json"
        if cfg.exists() or pre_cfg.exists():
            # 尝试读取模型类型信息
            model_type = ""
            if cfg.exists():
                try:
                    import json
                    with open(cfg) as f:
                        c = json.load(f)
                    model_type = c.get("model_type", "")
                except Exception as e:
                    logger.warning(f"[list_vision_models] 读取模型类型失败 path={cfg}: {e}")
            models.append({
                "name": item.name,
                "path": str(item),
                "model_type": model_type,
            })

    return {"success": True, "data": {"models": models, "dir": str(vision_dir)}}


def _install_voice_deps_sync() -> dict:
    """同步安装语音识别依赖（供 asyncio.to_thread 在工作线程中执行）。"""
    import subprocess
    import sys

    packages = [
        ("SpeechRecognition", "speech_recognition"),
        ("pyaudio", "pyaudio"),
        ("openai-whisper", "whisper"),
        ("pynput", "pynput"),
    ]

    results = []
    all_success = True

    for pkg_name, import_name in packages:
        try:
            # 先检查是否已安装
            __import__(import_name)
            results.append({"package": pkg_name, "status": "already_installed"})
            continue
        except ImportError as _swallowed_err:
            logger.debug(f"[install_voice_deps] ignored ImportError: {_swallowed_err}")

        # 尝试安装
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", pkg_name, "-q"],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode == 0:
                # 验证安装
                try:
                    __import__(import_name)
                    results.append({"package": pkg_name, "status": "installed"})
                except ImportError:
                    results.append({"package": pkg_name, "status": "install_failed", "reason": "import 失败"})
                    all_success = False
            else:
                results.append({"package": pkg_name, "status": "install_failed", "reason": proc.stderr[:200]})
                all_success = False
        except Exception as e:
            results.append({"package": pkg_name, "status": "error", "reason": str(e)})
            all_success = False

    return {
        "success": all_success,
        "data": {
            "results": results,
            "message": "所有依赖安装成功" if all_success else "部分依赖安装失败，请查看日志"
        }
    }


# @link:block FnModulesManagementApiInstallVoiceDeps_04326e = Structure
@router.post("/install-voice-deps")
async def install_voice_deps():
    """一键安装语音识别依赖

    安装：SpeechRecognition, pyaudio, openai-whisper, pynput
    返回安装状态和输出信息
    """
    import asyncio as _asyncio

    return await _asyncio.to_thread(_install_voice_deps_sync)


# ── 前置组件安装（系统体检卡片 + 实时进度条）──────────────────────────────
# 具体下载/安装与实时进度追踪逻辑收敛在 modules.management.component_installer。
from modules.management.component_installer import (
    ALL_INSTALLABLE as _ALL_INSTALLABLE,
    ComponentInstallManager,
    run_component_installer,
)

_install_manager = ComponentInstallManager()


# @link:block FnModulesManagementApiInstallComponent_67afbb = Structure
@router.post("/install-component")
async def install_component(body: dict = None):
    """同步安装单个前置组件（兼容旧调用方）。

    body: { "component": "pyaudio" | "pynput" | "resemblyzer" | "vision_local_deps" | ... }
    返回 { success, data: { ok, status, detail } }
    """
    import asyncio as _asyncio

    component = (body or {}).get("component", "").strip()
    if not component:
        raise AppError(ErrorCode.VALIDATION_ERROR, "缺少 component 参数")
    if component not in _ALL_INSTALLABLE:
        raise AppError(ErrorCode.NOT_FOUND, f"不支持的组件: {component}")

    result = await _asyncio.to_thread(run_component_installer, component)
    return {"success": result["ok"], "data": result}


# @link:block FnModulesManagementApiInstallAllComponents_1cb8f4 = Structure
@router.post("/install-all-components")
async def install_all_components():
    """一键安装缺失的常规前置组件（默认跳过需 4GB+ 内存的本地视觉依赖）。"""
    import asyncio as _asyncio
    from api.doctor import run_doctor

    doc = run_doctor()
    checks = doc.get("data", {}).get("checks", [])

    results = []
    all_ok = True
    for c in checks:
        name = c.get("name", "")
        if c.get("ok") or name not in _ALL_INSTALLABLE or c.get("heavy_memory"):
            continue
        r = await _asyncio.to_thread(run_component_installer, name)
        results.append({"component": name, **r})
        if not r["ok"]:
            all_ok = False

    return {
        "success": all_ok,
        "data": {
            "results": results,
            "message": "全部组件安装成功" if all_ok else "部分组件安装失败，请查看详情",
        }
    }


# @link:block FnModulesManagementApiCreateInstallTask_4a12c8 = Structure
@router.post("/install-tasks")
async def create_install_task(body: dict = None):
    """创建可观测进度的后台组件下载/安装任务（支持单选或多选）。

    body: { "components": ["resemblyzer", "ffmpeg", ...] }
    """
    raw = (body or {}).get("components")
    if isinstance(raw, str):
        components = [raw]
    elif isinstance(raw, list):
        components = [str(x).strip() for x in raw if str(x).strip()]
    else:
        components = []

    if not components:
        raise AppError(ErrorCode.VALIDATION_ERROR, "缺少 components 参数，请至少选择一个组件")

    mgr = _install_manager
    try:
        task = mgr.start_task(components)
    except ValueError as e:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(e))
    return {"success": True, "data": task}


# @link:block FnModulesManagementApiListInstallTasks_91c2ef = Structure
@router.get("/install-tasks")
async def list_install_tasks():
    """列出进行中及最近的组件下载任务（用于刷新页面后恢复进度条显示）。"""
    return {"success": True, "data": {"tasks": _install_manager.list_tasks()}}


# @link:block FnModulesManagementApiGetInstallTask_3b9d01 = Structure
@router.get("/install-tasks/{task_id}")
async def get_install_task(task_id: str = Path(..., description="安装任务 ID")):
    """轮询单个组件下载/安装任务的实时进度快照。"""
    task = _install_manager.get_task(task_id)
    if task is None:
        raise AppError(ErrorCode.NOT_FOUND, f"安装任务不存在: {task_id}")
    return {"success": True, "data": task}


# @link:block FnModulesManagementApiCancelInstallTask_8e77c0 = Structure
@router.post("/install-tasks/{task_id}/cancel")
async def cancel_install_task(task_id: str = Path(..., description="安装任务 ID")):
    """取消正在进行的组件下载/安装任务。"""
    task = _install_manager.cancel_task(task_id)
    if task is None:
        raise AppError(ErrorCode.NOT_FOUND, f"安装任务不存在: {task_id}")
    return {"success": True, "data": task}


# @link:block FnModulesManagementApiStreamInstallTask_1f5a99 = Structure
@router.get("/install-tasks/{task_id}/stream")
async def stream_install_task(task_id: str = Path(..., description="安装任务 ID")):
    """SSE 实时推送组件下载/安装进度帧，直到任务进入终态。"""
    import asyncio as _asyncio
    import json as _json
    from fastapi.responses import StreamingResponse

    mgr = _install_manager
    initial = mgr.get_task(task_id)
    if initial is None:
        raise AppError(ErrorCode.NOT_FOUND, f"安装任务不存在: {task_id}")

    async def _gen():
        snap = initial
        last_ver = -1
        while snap is not None:
            if snap.get("version") != last_ver:
                last_ver = snap.get("version", last_ver)
                yield f"event: progress\ndata: {_json.dumps(snap, ensure_ascii=False)}\n\n"
            if snap.get("status") not in ("pending", "running"):
                break
            snap = await _asyncio.to_thread(mgr.wait_for_update, task_id, last_ver, 0.8)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# @link:block FnModulesManagementApiRefreshModule_cc37db = Structure
@router.post("/modules/{module_name}/refresh")
async def refresh_module(
    module_name: str = Path(..., description="模块名称")
):
    """刷新模块状态"""
    module = _registry.get_module(module_name)
    if not module:
        raise AppError(ErrorCode.NOT_FOUND, f"模块 {module_name} 不存在")
    
    st = _collector.collect_all().get(module_name) or {}
    if st.get("status"):
        module.status = str(st["status"])
    module.last_check = time.time()
    
    return {
        "success": True,
        "data": {
            "message": f"模块 {module_name} 已刷新",
            "status": module.status,
        }
    }


# ==============================================================================
# 4. 记忆模块 (Memory Module)
# ==============================================================================

# @link:block FnModulesManagementApiGetMemoryFull_9727d3 = Structure
@router.get("/memory")
async def get_memory_full():
    """获取记忆模块完整信息"""
    # 旧版 MemoryManager 已废弃，事件记忆由 EventStore 管理
    from modules.memory import EventStore
    store = EventStore.get_instance()
    return {
        "success": True,
        "data": {
            "event_system": "active",
            "event_count": store.count_events(),
            "faiss_vectors": store._faiss_index.ntotal if store._faiss_index else 0,
            "type": "事件驱动记忆 (EventReducer + EventStore + EventRetrieval)",
            "note": "旧版 short_term/long_term/personality/blackbox 已移除",
        }
    }


# @link:block FnModulesManagementApiListEvents_1c5e0b = Structure
@router.get("/memory/events")
async def list_events(
    limit: int = Query(50, description="返回条数"),
    type: str = Query("", description="按类型过滤: fact/strategy/thought/emotion"),
    keyword: str = Query("", description="按关键词过滤"),
):
    """查看记忆库中的事件列表"""
    from modules.memory.event_store import EventStore
    store = EventStore.get_instance()
    events = store.list_events(limit=limit)

    # 过滤
    if type:
        events = [e for e in events if e.type == type]
    if keyword:
        kw = keyword.lower()
        events = [e for e in events if kw in e.fact.lower() or any(kw in k.lower() for k in e.keywords)]

    items = []
    for ev in events:
        items.append({
            "id": ev.id,
            "type": ev.type,
            "fact": ev.fact[:150],
            "thought": ev.thought[:100] if ev.thought else "",
            "lesson": ev.lesson[:100] if ev.lesson else "",
            "keywords": ev.keywords,
            "importance": ev.importance,
            "time": ev.time,
            "session_id": ev.session_id[:16] if ev.session_id else "",
            "causal_node_ids": ev.causal_node_ids or [],
        })

    return {
        "success": True,
        "data": {
            "total": store.count_events(),
            "returned": len(items),
            "events": items,
        }
    }


# @link:block FnModulesManagementApiCreateEvent_26ba3e = Structure
@router.post("/memory/events")
async def create_event(
    fact: str = Query(..., description="事件事实"),
    keywords: str = Query("", description="关键词，逗号分隔"),
    importance: float = Query(0.5, description="重要性 0-1"),
    event_type: str = Query("fact", description="类型: fact/strategy/thought/emotion"),
    thought: str = Query("", description="思考"),
    lesson: str = Query("", description="经验教训"),
):
    """创建新事件"""
    from modules.memory.event_store import EventStore, MemoryEvent
    store = EventStore.get_instance()
    kw_list = [k.strip() for k in keywords.split(",") if k.strip()] if keywords else []
    ev = MemoryEvent(
        fact=fact, keywords=kw_list, importance=importance,
        type=event_type, thought=thought, lesson=lesson,
    )
    eid = store.save_event(ev)
    return {"success": True, "data": {"id": eid, "fact": fact[:100]}}


# @link:block FnModulesManagementApiGetEvent_962e32 = Structure
@router.get("/memory/events/{event_id}")
async def get_event(event_id: str = Path(...), as_recorded: bool = False):
    """普通事实默认返回更正后的内容，as_recorded 可回看原始记录。"""
    from modules.memory.event_store import EventStore
    store = EventStore.get_instance()
    ev = store.get_event(event_id)
    if not ev:
        raise AppError(ErrorCode.NOT_FOUND, f"事件 {event_id} 不存在")
    seen = {event_id}
    while not as_recorded and not ev.version and ev.status == "superseded" and ev.superseded_by not in seen:
        newer = store.get_event(ev.superseded_by)
        if (not newer or newer.version or newer.owner_id != ev.owner_id or newer.scope != ev.scope
                or newer.session_id != ev.session_id or newer.task_id != ev.task_id):
            break
        ev = newer
        seen.add(ev.id)
    from infra.memory_lifecycle import effective_status
    return {
        "success": True,
        "data": {
            "requested_id": event_id, "status": effective_status(ev), "superseded_by": ev.superseded_by,
            "scope": ev.scope, "source_message_id": ev.source_message_id, "event_time": ev.event_time,
            "valid_until": ev.valid_until, "source_refs": ev.source_refs, "task_id": ev.task_id,
            "event_type": ev.event_type, "version": ev.version,
            "id": ev.id, "type": ev.type, "fact": ev.fact,
            "thought": ev.thought, "lesson": ev.lesson,
            "keywords": ev.keywords, "importance": ev.importance,
            "time": ev.time, "session_id": ev.session_id,
            "causal_node_ids": ev.causal_node_ids or [],
            "access_count": ev.access_count, "mention_count": ev.mention_count,
        }
    }


# @link:block FnModulesManagementApiUpdateEvent_05a78d = Structure
@router.put("/memory/events/{event_id}")
async def update_event(
    event_id: str = Path(...),
    fact: str = Query(None),
    keywords: str = Query(None),
    importance: float = Query(None),
    event_type: str = Query(None),
):
    """更新事件"""
    from modules.memory.event_store import EventStore
    store = EventStore.get_instance()
    try:
        new_id = store.correct_fact(
            event_id, fact=fact, importance=importance, event_type=event_type,
            keywords=[k.strip() for k in keywords.split(",") if k.strip()] if keywords is not None else None,
        )
    except KeyError as exc:
        raise AppError(ErrorCode.NOT_FOUND, f"事件 {event_id} 不存在") from exc
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(exc)) from exc
    return {"success": True, "data": {"id": new_id, "previous_id": event_id}}


# @link:block FnModulesManagementApiDeleteEvent_b01536 = Structure
@router.delete("/memory/events/{event_id}")
async def delete_event(event_id: str = Path(...)):
    """删除事件"""
    from modules.memory.event_store import EventStore
    store = EventStore.get_instance()
    ok = store.delete_event(event_id)
    if not ok:
        raise AppError(ErrorCode.NOT_FOUND, f"事件 {event_id} 不存在")
    return {"success": True, "data": {"deleted": event_id}}


# @link:block FnModulesManagementApiGetToolSkills_cf54f0 = Structure
@router.get("/memory/tool-skills")
async def get_tool_skills():
    """获取工具熟练度（旧版 MemoryManager 已废弃）"""
    return {
        "success": True,
        "data": {
            "skills": [],
            "top_tools": [],
            "note": "旧版 tool_skills 已移除，事件记忆替代",
        }
    }


# @link:block FnModulesManagementApiRecordToolSuccess_604fc3 = Structure
@router.post("/memory/tool-skills/{tool_name}/success")
async def record_tool_success(
    tool_name: str = Path(..., description="工具名称")
):
    """记录工具使用成功（旧版 MemoryManager 已废弃）"""
    return {
        "success": True,
        "data": {"message": "旧版 MemoryManager 已废弃", "tool": tool_name}
    }


# @link:block FnModulesManagementApiRecordToolFailure_9d4468 = Structure
@router.post("/memory/tool-skills/{tool_name}/failure")
async def record_tool_failure(
    tool_name: str = Path(..., description="工具名称")
):
    """记录工具使用失败（旧版 MemoryManager 已废弃）"""
    return {
        "success": True,
        "data": {"message": "旧版 MemoryManager 已废弃", "tool": tool_name}
    }


# @link:block FnModulesManagementApiClearMemory_d0226c = Structure
@router.post("/memory/clear")
async def clear_memory(
    scope: str = Query("short_term", description="清理范围: short_term / long_term / all")
):
    """清空记忆"""
    if scope not in ("short_term", "long_term", "all"):
        raise HTTPException(status_code=400, detail=f"无效的清理范围: {scope}")
    if scope != "all":
        return {
            "success": True,
            "data": {"message": f"EventStore 仅支持全量清理，已跳过 {scope} 范围清理（如需清空请传 scope=all）", "cleared": False}
        }
    from modules.memory import EventStore
    store = EventStore.get_instance()
    store.clear_all()
    return {
        "success": True,
        "data": {"message": "事件记忆已清空", "cleared": True}
    }


# @link:block FnModulesManagementApiGetCausalGraph_ab754e = Structure
@router.get("/causal-graph")
async def get_causal_graph(
    time_window: str = Query("", description="时间窗口过滤，如 30d/7d/24h"),
):
    """获取因果图数据（用于可视化）- O(1) 索引查询"""
    from modules.memory.causal_graph import CausalGraph
    from modules.memory.event_store import EventStore
    graph = CausalGraph.get_instance()

    nodes = graph.list_nodes(limit=200)
    nodes_data = []
    for n in nodes:
        nodes_data.append({
            "id": n.id,
            "label": n.label,
            "type": n.node_type,
            "confidence": round(n.confidence, 3),
            "event_count": n.event_count,
            "keywords": n.keywords,
        })

    # 优化：使用 list_all_edges O(1) 索引查询，非 O(N²) 遍历
    edges = graph.list_all_edges(time_window=time_window or None)
    edges_data = []
    for e in edges:
        edges_data.append({
            "id": e.id,
            "from": e.from_id,
            "to": e.to_id,
            "relation": e.relation,
            "confidence": round(e.confidence, 3),
            "label": e.label or "",
        })

    # 统计
    event_store = EventStore.get_instance()
    total_events = event_store.count_events()
    linked_events = 0
    try:
        events = event_store.list_events(limit=500)
        linked_events = sum(1 for e in events if e.causal_node_ids)
    except Exception as _swallowed_err:
        logger.warning(f"[get_causal_graph] 关联事件统计失败，仪表盘将显示 0: {_swallowed_err}")

    # 使用优化的统计查询
    edge_stats = graph.get_edge_stats()

    return {
        "success": True,
        "data": {
            "nodes": nodes_data,
            "edges": edges_data,
            "stats": {
                "total_nodes": len(nodes_data),
                "total_edges": len(edges_data),
                "total_events": total_events,
                "linked_events": linked_events,
                "root_nodes": sum(1 for n in nodes_data if n["type"] == "root"),
                "cause_nodes": sum(1 for n in nodes_data if n["type"] == "cause"),
                "effect_nodes": sum(1 for n in nodes_data if n["type"] == "effect"),
                "edge_stats": edge_stats,
            }
        }
    }


# @link:block FnModulesManagementApiGetCausalGraphMetrics_bb2985 = Structure
@router.get("/causal-graph/metrics")
async def get_causal_graph_metrics():
    """获取因果图监控指标（Prometheus 格式）"""
    from modules.memory.causal_graph import CausalGraph
    graph = CausalGraph.get_instance()
    return {
        "success": True,
        "data": {
            "metrics": graph.get_metrics(),
            "prometheus": graph.get_metrics_prometheus(),
        }
    }


# @link:block FnModulesManagementApiGetCausalNodeDetail_69991c = Structure
@router.get("/causal-graph/{node_id}")
async def get_causal_node_detail(node_id: str = Path(..., description="节点 ID")):
    """获取单个因果节点的详情（包括关联事件和因果链）"""
    from modules.memory.causal_graph import CausalGraph
    from modules.memory.event_store import EventStore

    graph = CausalGraph.get_instance()
    node = graph.get_node(node_id)
    if not node:
        raise AppError(ErrorCode.NOT_FOUND, f"节点 {node_id} 不存在")

    # 前驱和后继
    predecessors = graph.get_predecessors(node_id)
    successors = graph.get_successors(node_id)

    # 关联事件：统一走 CausalGraph.get_related_events，避免与图模块的内联重复实现
    store = EventStore.get_instance()
    linked_events = [
        {
            "id": ev.id,
            "fact": ev.fact[:100],
            "importance": ev.importance,
            "type": ev.type,
        }
        for ev in graph.get_related_events(node_id, limit=200, store=store)
    ]

    return {
        "success": True,
        "data": {
            "node": {
                "id": node.id,
                "label": node.label,
                "type": node.node_type,
                "confidence": node.confidence,
                "event_count": node.event_count,
                "keywords": node.keywords,
            },
            "predecessors": [{"id": p.id, "label": p.label} for p in predecessors],
            "successors": [{"id": s.id, "label": s.label} for s in successors],
            "linked_events": linked_events,
        }
    }


# @link:block FnModulesManagementApiGetCausalTreeFromNode_61c3c8 = Structure
@router.get("/causal-graph/tree/{node_id}")
async def get_causal_tree_from_node(
    node_id: str = Path(..., description="锚点节点 ID"),
    depth: int = Query(3, description="遍历深度"),
):
    """从指定节点展开因果树（用于树形可视化）"""
    from modules.memory.causal_graph import CausalGraph
    from modules.memory.causal_tree import CausalTree

    graph = CausalGraph.get_instance()
    tree = CausalTree(graph)

    node = graph.get_node(node_id)
    if not node:
        raise AppError(ErrorCode.NOT_FOUND, f"节点 {node_id} 不存在")

    # 上溯（溯源链）
    up_chains = tree.trace_up(node_id, max_depth=depth)
    # 下钻（预测链）
    down_chains = tree.trace_down(node_id, max_depth=depth)

# @link:block FnModulesManagementApiChainToDict_098776 = Structure
    def chain_to_dict(chain):
        # 过滤掉只包含锚点自身的自环链
        if len(chain.nodes) <= 1 and chain.nodes[0].id == node_id:
            return None
        return {
            "nodes": [{"id": n.id, "label": n.label, "type": n.node_type} for n in chain.nodes],
            "edges": [{"relation": e.relation, "confidence": e.confidence} for e in chain.edges],
            "confidence": round(chain.confidence, 3),
            "direction": chain.direction,
        }

    return {
        "success": True,
        "data": {
            "anchor": {"id": node.id, "label": node.label, "type": node.node_type},
            "trace_up": [c for c in (chain_to_dict(ch) for ch in up_chains) if c],
            "trace_down": [c for c in (chain_to_dict(ch) for ch in down_chains) if c],
        }
    }


# @link:block FnModulesManagementApiGetCausalWhatIf_fcc40b = Structure
@router.get("/causal-graph/what-if/{node_id}")
async def get_causal_what_if(
    node_id: str = Path(..., description="锚点节点 ID"),
    target_node_id: str = Query(..., description="假设连接的目标节点 ID"),
    relation: str = Query("causes", description="假设关系类型: causes/prevents/requires"),
    confidence: float = Query(0.5, description="假设边的置信度"),
    depth: int = Query(3, description="遍历深度"),
):
    """反事实推理：假设两个节点之间存在因果边"""
    from modules.memory.causal_graph import CausalGraph, CausalEdge
    from modules.memory.causal_tree import CausalTree

    graph = CausalGraph.get_instance()
    tree = CausalTree(graph)

    node = graph.get_node(node_id)
    target = graph.get_node(target_node_id)
    if not node:
        raise AppError(ErrorCode.NOT_FOUND, f"节点 {node_id} 不存在")
    if not target:
        raise AppError(ErrorCode.NOT_FOUND, f"目标节点 {target_node_id} 不存在")

    hypothetical_edge = CausalEdge(
        from_id=node_id, to_id=target_node_id,
        relation=relation, confidence=float(confidence),
    )

    chains = tree.what_if(
        node_id=node_id,
        hypothetical_edge=hypothetical_edge,
        max_depth=depth,
    )

# @link:block FnModulesManagementApiChainToDict_33c377 = Structure
    def chain_to_dict(chain):
        return {
            "nodes": [{"id": n.id, "label": n.label, "type": n.node_type} for n in chain.nodes],
            "edges": [{"relation": e.relation, "confidence": e.confidence} for e in chain.edges],
            "confidence": round(chain.confidence, 3),
            "direction": chain.direction,
        }

    return {
        "success": True,
        "data": {
            "anchor": {"id": node.id, "label": node.label},
            "target": {"id": target.id, "label": target.label},
            "hypothetical_edge": {
                "relation": relation,
                "confidence": confidence,
            },
            "chains": [chain_to_dict(c) for c in chains],
        }
    }



# ==============================================================================
# 6. 数据库 (Database)
# ==============================================================================

# @link:block FnModulesManagementApiGetDatabaseInfo_7f487a = Structure
@router.get("/database")
async def get_database_info():
    """获取数据库信息"""
    try:
        import os
        from modules.database.disk_cache import get_disk_cache
        import sqlite3
        
        stats = get_disk_cache().get_stats()
        
        db_path = os.environ.get("SQLITE_PATH") or ""
        if not db_path:
            try:
                from modules.database.connection import get_db_manager
                db_path = getattr(getattr(get_db_manager(), "config", None), "sqlite_path", "") or ""
            except Exception:
                db_path = ""
        if not db_path:
            db_path = str(PROJECT_ROOT / "data" / "memory.db")
        tables_info = []
        
        try:
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [row[0] for row in cursor.fetchall()]
            
            for table in tables:
                try:
                    # 安全标识符引用：table 来自 sqlite_master 而非用户输入，但双引号转义是最佳实践
                    safe_table = quote_sqlite_ident(table, allow_any=True)
                    cursor.execute(f"SELECT COUNT(*) FROM {safe_table}")
                    count = cursor.fetchone()[0]
                    cursor.execute(f"PRAGMA table_info({safe_table})")
                    columns = [col[1] for col in cursor.fetchall()]
                    tables_info.append({
                        "name": table,
                        "row_count": count,
                        "columns": columns
                    })
                except (sqlite3.Error, OSError) as e:
                    logger.warning(f"读取表 {table} 信息失败: {e}")
            conn.close()
        except Exception as e:
            logger.warning(f"读取数据库信息失败: {e}")
        
        return {
            "success": True,
            "data": {
                "type": "sqlite",
                "path": db_path,
                "cache": {
                    "mode": stats.get("mode", "unknown"),
                    "hits": stats.get("hits", 0),
                    "misses": stats.get("misses", 0)
                },
                "tables": tables_info
            }
        }
    except Exception:
        raise AppError(ErrorCode.INTERNAL_ERROR, "管理操作失败")





# ==============================================================================
# 8. 信息处理 (Info Process)
# ==============================================================================

# @link:block FnModulesManagementApiGetInfoProcessStatus_cce86f = Structure
@router.get("/info-process")
async def get_info_process_status():
    """获取信息处理模块状态"""
    try:
        from infra.data_process.core.image_analyzer import ImageAnalyzer
        from infra.data_process.core.speech_recognizer import SpeechRecognizer
        
        analyzer = ImageAnalyzer()
        recognizer = SpeechRecognizer()
        
        return {
            "success": True,
            "data": {
                "image_analyzer": {
                    "type": analyzer.model_type,
                    "initialized": analyzer._initialized,
                    "model": analyzer.local_model
                },
                "speech_recognizer": {
                    "model": recognizer.model_name,
                    "initialized": recognizer._initialized
                }
            }
        }
    except Exception:
        raise AppError(ErrorCode.INTERNAL_ERROR, "管理操作失败")


# ==============================================================================
# 9. 思维模块 (Thinking)
# ==============================================================================

# @link:block FnModulesManagementApiGetThinkingStatus_78644e = Structure
@router.get("/thinking")
async def get_thinking_status():
    """获取思维模块状态"""
    try:
        from modules.thinking.model_factory import get_model_factory

        factory = get_model_factory()
        big_ok = factory.get_client("large") is not None
        medium_ok = factory.get_client("supervisor") is not None
        small_ok = factory.get_client("expert") is not None

        return {
            "success": True,
            "data": {
                "status": "healthy" if big_ok else "degraded",
                "available": big_ok,
                "models": {
                    "big": big_ok,
                    "medium": medium_ok,
                    "small": small_ok,
                },
                "capabilities": [
                    "continuous_thinking",
                    "deep_thinking",
                    "emotion_judgment",
                    "value_matching"
                ]
            }
        }
    except Exception as e:
        logger.warning(f"获取思维模块状态失败: {e}")
        return {
            "success": True,
            "data": {"status": "unavailable", "message": "思维模块暂不可用"}
        }


# ==============================================================================
# 11. 安全模块 (Security)
# ==============================================================================

# @link:block FnModulesManagementApiGetSecurityStatus_0d83c6 = Structure
@router.get("/security")
async def get_security_status():
    """获取安全模块状态"""
    try:
        from infra.ports import resolve

        audit_cls = resolve("security.audit_logger")
        # 保持原有语义：构造失败即视为安全模块不可用（走 except 分支）
        audit = audit_cls() if audit_cls is not None else None
        audit_ok = audit is not None

        return {
            "success": True,
            "data": {
                "status": "healthy" if audit_ok else "degraded",
                "audit_enabled": audit_ok,
                "available": audit_ok
            }
        }
    except Exception as e:
        logger.warning(f"获取安全模块状态失败: {e}")
        return {
            "success": True,
            "data": {
                "status": "unavailable",
                "message": "安全模块暂不可用"
            }
        }


# ==============================================================================
# 12. 状态检查 (Health Check)
# ==============================================================================

# @link:block FnModulesManagementApiHealthCheck_fadcb0 = Structure
@router.get("/health")
async def health_check():
    """健康检查"""
    statuses = _collector.collect_all()
    healthy_count = sum(1 for s in statuses.values() if s.get("status") == "healthy")
    total_count = len(statuses)
    
    return {
        "success": True,
        "data": {
            "status": "healthy" if healthy_count == total_count else "degraded",
            "healthy_modules": healthy_count,
            "total_modules": total_count,
            "timestamp": datetime.now().isoformat()
        }
    }


# @link:block FnModulesManagementApiRoot_3c0108 = Structure
@router.get("/")
async def root():
    """管理API根路径"""
    return {
        "success": True,
        "data": {
            "module": "management",
            "version": "1.0.0",
            "endpoints": {
                "dashboard": "/management/dashboard",
                "system": "/management/system",
                "modules": "/management/modules",
                "memory": "/management/memory",
                "database": "/management/database",
                "info_process": "/management/info-process",
                "thinking": "/management/thinking",
                "security": "/management/security",
                "health": "/management/health"
            }
        }
    }


# ==============================================================================
# 13. 多模型会话监控 (Multi-Model Session Monitor)
# ==============================================================================

# @link:block FnModulesManagementApiGetSessions_fb547d = Structure
@router.get("/sessions")
async def get_sessions(dialog_limit: int = Query(50, ge=1, le=500)):
    """
    获取所有活跃会话及对话框内容
    """
    try:
        from modules.thinking.multi_model_orchestrator import get_active_sessions

        sessions = []
        for session in get_active_sessions():
            bb = session.get("blackboard")
            dialog = bb.read_dialog(limit=dialog_limit) if bb else []
            sessions.append({
                "session_id": session.get("session_id", ""),
                "state": session.get("state", "?"),
                "is_active": session.get("is_active", False),
                "turn_id": session.get("turn_id", ""),
                "dialog_size": len(dialog),
                "dialog": [e.to_dict() if hasattr(e, 'to_dict') else e for e in dialog],
            })

        return {"success": True, "data": {"sessions": sessions, "total": len(sessions)}}

    except Exception as e:
        logger.error(f"获取会话失败: {e}")
        raise AppError(ErrorCode.INTERNAL_ERROR, f"获取会话失败: {e}")


# ==============================================================================
# 14. 模型实例监控 (Model Runner Status)
# ==============================================================================

# @link:block FnModulesManagementApiGetModelRunners_491f90 = Structure
@router.get("/models")
async def get_model_runners():
    """
    获取所有活跃模型实例（runner）状态
    """
    try:
        from modules.thinking.multi_model_orchestrator import get_active_sessions
        from modules.thinking.core.model_runner import get_runner_manager, ModelRunnerManager

        all_runners = []
        for lifecycle in get_active_sessions():
            sid = lifecycle.get("session_id") if isinstance(lifecycle, dict) else getattr(lifecycle, "session_id", "")
            if not sid:
                continue
            rm = get_runner_manager(sid)
            if rm:
                runners = rm.list_runners()
                all_runners.extend(runners)

        summary = {}
        for r in all_runners:
            tier = r.get("tier", "unknown")
            if tier not in summary:
                summary[tier] = {"active": 0, "max": ModelRunnerManager.MAX_RUNNERS.get(tier, 8)}
            summary[tier]["active"] += 1

        return {
            "success": True,
            "data": {
                "runners": all_runners,
                "summary": summary,
            },
        }
    except Exception as e:
        logger.error(f"获取模型列表失败: {e}")
        return {"success": True, "data": {"runners": [], "summary": {}}}


# @link:block FnModulesManagementApiGetSessionDialog_2f1635 = Structure
@router.get("/sessions/{session_id}/dialog")
async def get_session_dialog(
    session_id: str,
    limit: int = Query(100, ge=1, le=1000),
):
    """
    获取指定会话的对话框内容
    """
    try:
        from modules.thinking.multi_model_orchestrator import get_active_sessions

        bb = None
        for lifecycle in get_active_sessions():
            sid = lifecycle.get("session_id") if isinstance(lifecycle, dict) else getattr(lifecycle, "session_id", "")
            if sid == session_id:
                bb = lifecycle.get("blackboard") if isinstance(lifecycle, dict) else getattr(lifecycle, "blackboard", None)
                break

        if not bb:
            raise AppError(ErrorCode.NOT_FOUND, f"会话不存在: {session_id}")

        dialog = bb.read_dialog(limit=limit)
        return {
            "success": True,
            "data": {
                "session_id": session_id,
                "dialog_size": len(dialog),
                "dialog": [e.to_dict() if hasattr(e, 'to_dict') else e for e in dialog],
            },
        }

    except AppError:
        raise
    except Exception as e:
        logger.error(f"获取会话对话框失败: {e}")
        raise AppError(ErrorCode.INTERNAL_ERROR, f"获取会话对话框失败: {e}")


# @link:block FnModulesManagementApiGetRunners_07f035 = Structure
@router.get("/runners")
async def get_runners():
    """
    获取所有活跃的 ModelRunner
    """
    try:
        from modules.thinking.multi_model_orchestrator import get_active_sessions
        from modules.thinking.core.model_runner import get_runner_manager

        runners = []
        for lifecycle in get_active_sessions():
            # get_active_sessions() 实际返回 dict 列表；兼容旧版对象形式，避免
            # 'dict' object has no attribute 'session_id' 导致整个接口 500。
            if isinstance(lifecycle, dict):
                lifecycle_session_id = str(lifecycle.get("session_id") or "")
            else:
                lifecycle_session_id = str(getattr(lifecycle, "session_id", "") or "")
            if not lifecycle_session_id:
                continue
            rm = get_runner_manager(lifecycle_session_id)
            if rm:
                try:
                    runner_list = rm.list_runners() if hasattr(rm, 'list_runners') else []
                    for r in runner_list:
                        if isinstance(r, dict):
                            runners.append({
                                "model_id": r.get("model_id", ""),
                                "identity_key": r.get("identity_key", ""),
                                "tier": r.get("tier", ""),
                                "role": r.get("role", ""),
                                "status": r.get("status", "active"),
                                "session_id": lifecycle_session_id,
                            })
                except Exception as e:
                    logger.warning(f"读取 runner 信息失败: {e}")

        return {"success": True, "data": {"count": len(runners), "runners": runners}}

    except Exception as e:
        logger.error(f"获取 runner 失败: {e}")
        raise AppError(ErrorCode.INTERNAL_ERROR, f"获取 runner 失败: {e}")


# @link:block FnModulesManagementApiGetBusStats_bad7e5 = Structure
@router.get("/bus")
async def get_bus_stats(peek: bool = Query(False), peek_all: bool = Query(False)):
    """
    获取 MessageBus 统计和消息队列

    Args:
        peek: 是否查看队列消息（不消费）
        peek_all: 是否查看所有队列
    """
    try:
        from modules.thinking.communication.message_bus import get_message_bus

        bus = get_message_bus()
        stats = await bus.get_stats() if hasattr(bus, 'get_stats') else {}
        recipients = await bus.list_recipients() if hasattr(bus, 'list_recipients') else []

        result: dict = {
            "stats": stats,
            "recipients": recipients,
        }

        if peek_all:
            result["queues"] = {}
            if hasattr(bus, 'peek_all'):
                for rid, msgs in bus.peek_all().items():  # type: ignore[attr-defined]
                    result["queues"][rid] = {
                        "count": len(msgs),
                        "messages": [m.to_dict() if hasattr(m, 'to_dict') else str(m) for m in msgs[:50]],
                    }
        elif peek and recipients:
            result["queues"] = {}
            if hasattr(bus, 'peek'):
                for rid in recipients[:10]:
                    msgs = await bus.peek(rid, limit=20)
                    if msgs:
                        result["queues"][rid] = {
                            "count": len(msgs),
                            "messages": [m.to_dict() if hasattr(m, 'to_dict') else str(m) for m in msgs],
                        }

        return {"success": True, "data": result}

    except Exception as e:
        logger.error(f"获取总线统计失败: {e}")
        raise AppError(ErrorCode.INTERNAL_ERROR, f"获取总线统计失败: {e}")
