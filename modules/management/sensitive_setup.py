"""敏感配置与系统权限统一出口（Single Exit）

统一覆盖：
1. 模型凭据（LARGE/MEDIUM/SMALL/MEMORY/MENTAL/VISION/OUTPUT_TTS）
2. 桌宠独立凭据（api_url/api_key/api_model/api_format/api_provider）
3. 主人声纹（3 段样本录入、替换、删除、测试、阈值与开关）
4. 语音模式开关（voice_enabled / realtime_voice / auto_speak）
5. macOS 系统隐私权限（microphone / screen_recording / accessibility / notifications）
6. 本地 API 鉴权状态（SIMPLE_API_KEY 只读状态或统一修改）

安全约束：
- GET /setup/sensitive/status 永不返回任何 API Key 明文（仅返回 configured / key_last4）。
- 所有端点必须走本地 X-API-Key 鉴权，且仅允许 loopback 访问。
- POST /setup/sensitive/apply 先校验全部 section 再写入；任一失败返回具体错误，不产生半套配置；
  写盘异常时按写前快照回滚。
- 审计日志仅记录修改的 section 名称、时间与来源，绝不记录值或密钥。
"""
from __future__ import annotations

import datetime
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse

from utils.logger import setup_logger

logger = setup_logger("sensitive_setup")

# ── 敏感配置键注册表（旧 PUT /config/{key} 命中后返回 409 USE_SENSITIVE_SETUP）──
SENSITIVE_CONFIG_KEYS: Set[str] = {
    "LARGE_MODEL_API_KEY", "LARGE_MODEL_API_URL", "LARGE_MODEL_NAME", "LARGE_MODEL_API_FORMAT", "LARGE_MODEL_PROVIDER",
    "MEDIUM_MODEL_API_KEY", "MEDIUM_MODEL_API_URL", "MEDIUM_MODEL_NAME", "MEDIUM_MODEL_PROVIDER",
    "SMALL_MODEL_API_KEY", "SMALL_MODEL_API_URL", "SMALL_MODEL_NAME", "SMALL_MODEL_PROVIDER",
    "MEMORY_MODEL_API_KEY", "MEMORY_MODEL_API_URL", "MEMORY_MODEL_NAME", "MEMORY_MODEL_API_FORMAT", "MEMORY_MODEL_PROVIDER",
    "MENTAL_MODEL_API_KEY", "MENTAL_MODEL_API_URL", "MENTAL_MODEL_NAME", "MENTAL_MODEL_API_FORMAT", "MENTAL_MODEL_PROVIDER",
    "VISION_API_KEY", "VISION_API_URL", "VISION_API_MODEL", "VISION_API_FORMAT",
    "OUTPUT_TTS_API_KEY",
    "VOICEPRINT_ENABLED", "VOICEPRINT_THRESHOLD",
    "SIMPLE_API_KEY",
}

MODEL_SECTIONS: Dict[str, Dict[str, str]] = {
    "large": {
        "api_key": "LARGE_MODEL_API_KEY",
        "api_url": "LARGE_MODEL_API_URL",
        "model": "LARGE_MODEL_NAME",
        "format": "LARGE_MODEL_API_FORMAT",
        "provider": "LARGE_MODEL_PROVIDER",
    },
    "medium": {
        "api_key": "MEDIUM_MODEL_API_KEY",
        "api_url": "MEDIUM_MODEL_API_URL",
        "model": "MEDIUM_MODEL_NAME",
        "provider": "MEDIUM_MODEL_PROVIDER",
    },
    "small": {
        "api_key": "SMALL_MODEL_API_KEY",
        "api_url": "SMALL_MODEL_API_URL",
        "model": "SMALL_MODEL_NAME",
        "provider": "SMALL_MODEL_PROVIDER",
    },
    "memory": {
        "api_key": "MEMORY_MODEL_API_KEY",
        "api_url": "MEMORY_MODEL_API_URL",
        "model": "MEMORY_MODEL_NAME",
        "format": "MEMORY_MODEL_API_FORMAT",
        "provider": "MEMORY_MODEL_PROVIDER",
    },
    "mental": {
        "api_key": "MENTAL_MODEL_API_KEY",
        "api_url": "MENTAL_MODEL_API_URL",
        "model": "MENTAL_MODEL_NAME",
        "format": "MENTAL_MODEL_API_FORMAT",
        "provider": "MENTAL_MODEL_PROVIDER",
    },
    "vision": {
        "api_key": "VISION_API_KEY",
        "api_url": "VISION_API_URL",
        "model": "VISION_API_MODEL",
        "format": "VISION_API_FORMAT",
    },
    "tts": {
        "api_key": "OUTPUT_TTS_API_KEY",
    },
}

_SECRET_REDACT_PAT = re.compile(
    r"(?i)(sk-[A-Za-z0-9_\-]{6,}|Bearer\s+[A-Za-z0-9_\-\.]{6,}|\"?api[_-]?key\"?\s*[:=]\s*\"?[^\",\s}]{4,}\"?)"
)

_apply_lock = threading.Lock()
_idempotency_cache: Dict[str, Dict[str, Any]] = {}
_MAX_IDEMPOTENCY_CACHE = 128

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def mask_secret_last4(value: Any) -> str:
    s = str(value or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return "*" * len(s)
    return s[-4:]


def redact_sensitive_text(text: str) -> str:
    if not text:
        return ""
    return _SECRET_REDACT_PAT.sub("***", text)


def _state_file_path() -> Path:
    return Path.home() / ".cortex" / "sensitive_setup_state.json"


def _audit_file_path() -> Path:
    return Path.home() / ".cortex" / "sensitive_setup_audit.jsonl"


def _read_setup_state() -> Dict[str, Any]:
    path = _state_file_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_setup_state(data: Dict[str, Any]) -> None:
    path = _state_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_setup_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, str(path))
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _append_audit_entry(applied_sections: List[str], source: str = "wizard") -> None:
    """只记录修改的 section 名称、时间与来源，绝不记录任何值。"""
    path = _audit_file_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
            "applied": list(applied_sections),
            "source": source,
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        logger.debug(f"[sensitive_setup] 审计日志写入失败: {e}")


def _parse_secret_op(val: Any, field_name: str) -> Tuple[Optional[str], Optional[str]]:
    """解析敏感字段操作语义：
    - 省略（调用方不传）→ 不修改
    - {"set": "..."} → 设置新值
    - {"clear": true} → 清空
    - None → 报错，禁止 null 隐式清空
    返回 (new_value, error_message)
    """
    if val is None:
        return None, f"{field_name} 不允许传 null，请省略以保持不变，或使用 {{\"clear\": true}} 显式清空"
    if not isinstance(val, dict):
        return None, f"{field_name} 必须为 {{\"set\": \"...\"}} 或 {{\"clear\": true}}"
    if val.get("clear") is True:
        return "", None
    if "set" in val:
        raw = val["set"]
        if raw is None or not isinstance(raw, str):
            return None, f"{field_name}.set 必须为字符串"
        return raw.strip(), None
    return None, f"{field_name} 必须包含 set 或 clear: true"


def _is_loopback_request(request: Request) -> bool:
    host = request.client.host if request.client else ""
    if host not in _LOOPBACK_HOSTS:
        return False
    xff = request.headers.get("X-Forwarded-For", "").strip()
    if xff:
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        if any(h not in _LOOPBACK_HOSTS for h in hops):
            return False
    return True


def _resolve_pet_store():
    from infra.ports import resolve
    store_cls = resolve("desktop_pet.store")
    if store_cls is None:
        return None
    return store_cls.get_instance() if hasattr(store_cls, "get_instance") else store_cls


def get_sensitive_setup_status() -> Dict[str, Any]:
    """聚合返回全部敏感配置非明文状态、主人声纹状态与系统权限状态。"""
    from config.settings import settings
    from infra.voice_policy import evaluate_voice_policy
    from modules.management.system_permissions import get_all_permissions_status

    state = _read_setup_state()
    setup_completed_at = state.get("setup_completed_at") or None

    models_out: Dict[str, Dict[str, Any]] = {}
    for tier, mapping in MODEL_SECTIONS.items():
        key_field = mapping.get("api_key", "")
        key_val = getattr(settings, key_field, "") if key_field else ""
        item: Dict[str, Any] = {
            "configured": bool(str(key_val or "").strip()),
            "key_last4": mask_secret_last4(key_val),
        }
        if "api_url" in mapping:
            item["api_url"] = getattr(settings, mapping["api_url"], "") or ""
        if "model" in mapping:
            item["model"] = getattr(settings, mapping["model"], "") or ""
        if "format" in mapping:
            item["format"] = getattr(settings, mapping["format"], "") or ""
        if "provider" in mapping:
            item["provider"] = getattr(settings, mapping["provider"], "") or ""
        models_out[tier] = item

    try:
        pet_store = _resolve_pet_store()
        pet_cfg = pet_store.get_config() if pet_store is not None else {}
    except Exception:
        pet_cfg = {}

    pet_key = pet_cfg.get("api_key", "")
    pet_out = {
        "configured": bool(str(pet_key or "").strip()),
        "key_last4": mask_secret_last4(pet_key),
        "api_url": pet_cfg.get("api_url", "") or "",
        "model": pet_cfg.get("api_model", "") or "",
        "format": pet_cfg.get("api_format", "") or "",
        "provider": pet_cfg.get("api_provider", "") or "",
        "voice_enabled": bool(pet_cfg.get("voice_enabled")),
        "realtime_voice": bool(pet_cfg.get("realtime_voice")),
        "auto_speak": bool(pet_cfg.get("auto_speak")),
    }

    policy = evaluate_voice_policy(pet_config=pet_cfg)
    voice_out = {
        "owner_configured": policy["owner_configured"],
        "owner_name": policy["owner_name"],
        "owner_updated_at": (policy.get("owner_meta") or {}).get("updated_at", ""),
        "owner_samples": ((policy.get("owner_meta") or {}).get("enrollment") or {}).get("samples", 0),
        "voiceprint_enabled": policy["voiceprint_enabled"],
        "voiceprint_threshold": float(getattr(settings, "VOICEPRINT_THRESHOLD", 0.75) or 0.75),
        "requested_mode": "always_on" if policy["requested_always_on"] else "manual",
        "effective_mode": policy["effective_mode"],
        "always_on_allowed": policy["always_on_allowed"],
        "blocked_reason": policy["blocked_reason"],
        "voice_enabled": bool(pet_cfg.get("voice_enabled")),
        "auto_speak": bool(pet_cfg.get("auto_speak")),
    }

    permissions_out = get_all_permissions_status()

    simple_key = getattr(settings, "SIMPLE_API_KEY", "") or ""
    auth_out = {
        "configured": bool(str(simple_key).strip()),
        "key_last4": mask_secret_last4(simple_key),
    }

    issues: List[str] = []
    if not models_out["large"]["configured"]:
        issues.append("未配置主模型 API Key")
    if not policy["owner_configured"]:
        issues.append("未录入主人声音记忆（常开麦克风已禁用）")
    if permissions_out.get("microphone", {}).get("state") in ("denied", "not_determined"):
        issues.append("未授予麦克风权限")

    # 首次未完成配置且缺少核心凭据时提示向导；完成后不重复强制弹出
    requires_setup = bool(
        setup_completed_at is None
        and (not models_out["large"]["configured"] or not policy["owner_configured"])
    )

    return {
        "setup_completed_at": setup_completed_at,
        "requires_setup": requires_setup,
        "models": models_out,
        "pet": pet_out,
        "voice": voice_out,
        "permissions": permissions_out,
        "auth": auth_out,
        "issues": issues,
    }


async def apply_sensitive_setup(
    payload: Dict[str, Any],
    *,
    owner_samples: Optional[List[bytes]] = None,
    idempotency_key: Optional[str] = None,
    source: str = "wizard",
) -> Tuple[int, Dict[str, Any]]:
    """统一校验并事务式应用敏感配置（模型 Key、桌宠 Key、主人声纹、语音模式、系统权限）。"""
    from config.settings import settings
    from infra.voice_policy import evaluate_voice_policy
    from modules.management.system_permissions import request_permissions

    idem = (idempotency_key or "").strip()
    if idem:
        with _apply_lock:
            cached = _idempotency_cache.get(idem)
            if cached is not None:
                return 200, dict(cached)

    if not isinstance(payload, dict):
        return 422, {"success": False, "code": "INVALID_PAYLOAD", "message": "payload 必须为 JSON 对象"}

    errors: Dict[str, str] = {}
    settings_updates: Dict[str, Any] = {}
    pet_updates: Dict[str, Any] = {}
    applied_sections: List[str] = []
    warnings: List[str] = []

    # ── 1. 校验 models section ──
    models_in = payload.get("models")
    if models_in is not None:
        if not isinstance(models_in, dict):
            errors["models"] = "models 必须为对象"
        else:
            for tier, cfg in models_in.items():
                if tier not in MODEL_SECTIONS:
                    errors[f"models.{tier}"] = f"不支持的模型分组: {tier}"
                    continue
                if not isinstance(cfg, dict):
                    errors[f"models.{tier}"] = "配置必须为对象"
                    continue
                mapping = MODEL_SECTIONS[tier]
                tier_changed = False
                for field, setting_key in mapping.items():
                    if field not in cfg:
                        continue
                    val = cfg[field]
                    if field == "api_key":
                        new_secret, err = _parse_secret_op(val, f"models.{tier}.api_key")
                        if err:
                            errors[f"models.{tier}.api_key"] = err
                            continue
                        settings_updates[setting_key] = new_secret
                        tier_changed = True
                    else:
                        if val is None:
                            errors[f"models.{tier}.{field}"] = "不允许传 null，请省略或传空字符串"
                            continue
                        settings_updates[setting_key] = str(val).strip()
                        tier_changed = True
                if tier_changed:
                    applied_sections.append(f"models.{tier}")

    # ── 2. 校验 pet section ──
    pet_in = payload.get("pet")
    if pet_in is not None:
        if not isinstance(pet_in, dict):
            errors["pet"] = "pet 必须为对象"
        else:
            pet_map = {
                "api_url": "api_url",
                "model": "api_model",
                "api_model": "api_model",
                "format": "api_format",
                "api_format": "api_format",
                "provider": "api_provider",
                "api_provider": "api_provider",
            }
            pet_changed = False
            if "api_key" in pet_in:
                new_secret, err = _parse_secret_op(pet_in["api_key"], "pet.api_key")
                if err:
                    errors["pet.api_key"] = err
                else:
                    pet_updates["api_key"] = new_secret
                    pet_changed = True
            for src_k, dst_k in pet_map.items():
                if src_k in pet_in:
                    if pet_in[src_k] is None:
                        errors[f"pet.{src_k}"] = "不允许传 null"
                    else:
                        pet_updates[dst_k] = str(pet_in[src_k]).strip()
                        pet_changed = True
            if pet_changed:
                applied_sections.append("pet")

    # ── 3. 校验 auth section（SIMPLE_API_KEY）──
    auth_in = payload.get("auth")
    if auth_in is not None:
        if not isinstance(auth_in, dict):
            errors["auth"] = "auth 必须为对象"
        elif "simple_api_key" in auth_in:
            new_secret, err = _parse_secret_op(auth_in["simple_api_key"], "auth.simple_api_key")
            if err:
                errors["auth.simple_api_key"] = err
            else:
                settings_updates["SIMPLE_API_KEY"] = new_secret
                applied_sections.append("auth")

    # ── 4. 校验 voice section ──
    voice_in = payload.get("voice")
    delete_owner_req = False
    owner_name_req = "主人"
    replace_owner_req = False
    old_owner_action = "demote"
    requested_mode: Optional[str] = None
    next_vp_enabled = bool(getattr(settings, "VOICEPRINT_ENABLED", False))

    if voice_in is not None:
        if not isinstance(voice_in, dict):
            errors["voice"] = "voice 必须为对象"
        else:
            if "voiceprint_enabled" in voice_in:
                if voice_in["voiceprint_enabled"] is None:
                    errors["voice.voiceprint_enabled"] = "不允许传 null"
                else:
                    next_vp_enabled = bool(voice_in["voiceprint_enabled"])
                    settings_updates["VOICEPRINT_ENABLED"] = next_vp_enabled
                    applied_sections.append("voice.voiceprint")
            if "voiceprint_threshold" in voice_in:
                try:
                    thr = float(voice_in["voiceprint_threshold"])
                    if not (0.1 <= thr <= 0.99):
                        raise ValueError("阈值须在 0.10 - 0.99 之间")
                    settings_updates["VOICEPRINT_THRESHOLD"] = thr
                except Exception as e:
                    errors["voice.voiceprint_threshold"] = str(e)
            if "voice_enabled" in voice_in and voice_in["voice_enabled"] is not None:
                pet_updates["voice_enabled"] = bool(voice_in["voice_enabled"])
            if "auto_speak" in voice_in and voice_in["auto_speak"] is not None:
                pet_updates["auto_speak"] = bool(voice_in["auto_speak"])
            if "requested_mode" in voice_in and voice_in["requested_mode"] is not None:
                rm = str(voice_in["requested_mode"]).strip().lower()
                if rm not in ("manual", "always_on"):
                    errors["voice.requested_mode"] = "requested_mode 必须为 manual 或 always_on"
                else:
                    requested_mode = rm
                    pet_updates["realtime_voice"] = (rm == "always_on")
            if "owner_name" in voice_in and voice_in["owner_name"] is not None:
                owner_name_req = str(voice_in["owner_name"]).strip() or "主人"
            replace_owner_req = bool(voice_in.get("replace_existing_owner", False))
            old_owner_action = str(voice_in.get("old_owner_action") or "demote").strip().lower()
            delete_owner_req = bool(voice_in.get("delete_owner", False))

    if errors:
        return 422, {
            "success": False,
            "code": "VALIDATION_ERROR",
            "message": "敏感配置校验失败，未写入任何修改",
            "errors": errors,
        }

    # ── 5. 预检主人声纹与常开策略（先校验再落库）──
    from infra.data_process.core.speaker_classifier import get_default_classifier
    classifier = await get_default_classifier()
    will_have_owner = classifier.has_owner()
    if delete_owner_req:
        will_have_owner = False
    elif owner_samples:
        will_have_owner = True

    if requested_mode == "always_on":
        if not will_have_owner:
            return 409, {
                "success": False,
                "code": "OWNER_VOICEPRINT_REQUIRED",
                "message": "请先录入主人声音记忆，才能开启常开麦克风",
                "errors": {"voice.requested_mode": "请先录入主人声音记忆"},
            }
        if not next_vp_enabled:
            return 409, {
                "success": False,
                "code": "VOICEPRINT_DISABLED",
                "message": "请先开启声纹识别开关，才能开启常开麦克风",
                "errors": {"voice.requested_mode": "声纹识别开关未开启"},
            }

    # 如果删除主人，强制把 realtime_voice 降级为 False
    if delete_owner_req:
        pet_updates["realtime_voice"] = False

    # ── 6. 先执行主人声纹写入（质量/一致性不通过则直接中止，不写 settings / pet.db）──
    owner_result: Optional[Dict[str, Any]] = None
    if owner_samples:
        enroll_res = await classifier.enroll_owner(
            owner_name_req,
            owner_samples,
            replace_existing=replace_owner_req,
            old_owner_action=old_owner_action,
        )
        if not enroll_res.get("success"):
            status_code = 409 if enroll_res.get("code") == "OWNER_ALREADY_EXISTS" else 422
            return status_code, {
                "success": False,
                "code": enroll_res.get("code", "OWNER_ENROLL_FAILED"),
                "message": enroll_res.get("error", "主人声纹录入失败"),
                "errors": {"voice.owner": enroll_res.get("error", "主人声纹录入失败")},
                "detail": enroll_res,
            }
        owner_result = {
            "configured": True,
            "name": enroll_res.get("speaker", owner_name_req),
            "samples": enroll_res.get("samples", len(owner_samples)),
            "quality": enroll_res.get("quality"),
        }
        applied_sections.append("voice.owner")
    elif delete_owner_req:
        del_res = await classifier.delete_owner()
        if del_res.get("success"):
            owner_result = {"configured": False, "name": "", "samples": 0}
            applied_sections.append("voice.owner.delete")

    # ── 7. 事务式写入 settings.json 与 pet.db（失败按快照回滚）──
    store = _resolve_pet_store()
    settings_snapshot: Dict[str, Any] = {k: getattr(settings, k, None) for k in settings_updates}
    pet_snapshot: Dict[str, Any] = dict(store.get_config()) if (pet_updates and store is not None) else {}

    settings_written = False
    pet_written = False
    try:
        if settings_updates:
            settings.save_user_config(list(settings_updates.keys()), values=settings_updates)
            for k, v in settings_updates.items():
                object.__setattr__(settings, k, v)
            settings_written = True

        if pet_updates and store is not None:
            store.update_config(pet_updates)
            pet_written = True
            if "voice" not in applied_sections and any(
                k in pet_updates for k in ("voice_enabled", "realtime_voice", "auto_speak")
            ):
                applied_sections.append("voice.mode")
    except Exception as e:
        logger.error(f"[sensitive_setup] 写入失败，触发回滚: {redact_sensitive_text(str(e))}")
        # 回滚已写入部分
        if settings_written and settings_snapshot:
            try:
                settings.save_user_config(list(settings_snapshot.keys()), values=settings_snapshot)
                for k, v in settings_snapshot.items():
                    object.__setattr__(settings, k, v)
            except Exception as rb_err:
                logger.error(f"[sensitive_setup] settings 回滚失败: {rb_err}")
        if pet_written and pet_snapshot:
            try:
                restore_patch = {k: pet_snapshot.get(k) for k in pet_updates if k in pet_snapshot}
                if restore_patch:
                    store.update_config(restore_patch)
            except Exception as rb_err:
                logger.error(f"[sensitive_setup] pet_config 回滚失败: {rb_err}")
        return 500, {
            "success": False,
            "code": "PERSIST_FAILED",
            "message": f"配置保存失败并已回滚: {redact_sensitive_text(str(e))}",
        }

    # ── 8. 运行时副作用（热重载模型工厂 / 重置记忆模型缓存 / 刷新桌宠麦克风）──
    if any(k.startswith(("LARGE_MODEL_", "MEDIUM_MODEL_", "SMALL_MODEL_", "MEMORY_MODEL_")) for k in settings_updates):
        try:
            from modules.thinking.model_factory import get_model_factory
            await get_model_factory().reload_from_config()
        except Exception as e:
            logger.debug(f"[sensitive_setup] 模型工厂热重载跳过: {e}")

    if any(k.startswith(("MEMORY_MODEL_", "VISION_API_")) for k in settings_updates):
        try:
            from modules.memory.event_reducer import reset_memory_model_client
            reset_memory_model_client()
        except Exception as e:
            logger.debug(f"[sensitive_setup] 记忆模型缓存重置跳过: {e}")

    if "SIMPLE_API_KEY" in settings_updates:
        try:
            import api.main as _api_main
            _api_main._SIMPLE_API_KEY = settings_updates["SIMPLE_API_KEY"]
        except Exception:
            pass

    if owner_samples or delete_owner_req or "VOICEPRINT_ENABLED" in settings_updates or "realtime_voice" in pet_updates:
        try:
            from infra.ports import resolve
            get_engine = resolve("desktop_pet.engine")
            engine = get_engine() if callable(get_engine) else None
            if engine is not None:
                engine.refresh_voice()
        except Exception as e:
            logger.debug(f"[sensitive_setup] 刷新桌宠语音状态失败: {e}")

    # ── 9. 系统权限申请（如请求）──
    perm_states: Dict[str, str] = {}
    requires_restart = False
    perms_in = payload.get("permissions")
    if isinstance(perms_in, dict) and isinstance(perms_in.get("request"), list):
        req_results = request_permissions(perms_in["request"])
        for pname, pinfo in req_results.items():
            perm_states[pname] = pinfo.get("state", "unknown")
            if pinfo.get("restart_required") and pinfo.get("state") != "granted":
                requires_restart = True
                if pinfo.get("message"):
                    warnings.append(pinfo["message"])
        if req_results:
            applied_sections.append("permissions")

    # ── 10. 持久化完成标记 + 审计日志 ──
    now_iso = datetime.datetime.now().isoformat(timespec="seconds")
    try:
        state_data = _read_setup_state()
        state_data["setup_completed_at"] = now_iso
        state_data["last_applied"] = applied_sections
        _write_setup_state(state_data)
    except Exception as e:
        logger.debug(f"[sensitive_setup] 更新完成标记失败: {e}")

    _append_audit_entry(applied_sections, source=source)

    if owner_result is None:
        info = classifier.get_owner_info()
        owner_result = {
            "configured": bool(info),
            "name": (info or {}).get("name", ""),
            "samples": ((info or {}).get("enrollment") or {}).get("samples", 0),
        }

    policy = evaluate_voice_policy()
    result_body = {
        "success": True,
        "applied": applied_sections,
        "owner": owner_result,
        "voice": {
            "effective_mode": policy["effective_mode"],
            "always_on_allowed": policy["always_on_allowed"],
            "blocked_reason": policy["blocked_reason"],
        },
        "permissions": perm_states,
        "requires_restart": requires_restart,
        "warnings": warnings,
        "setup_completed_at": now_iso,
    }

    if idem:
        with _apply_lock:
            if len(_idempotency_cache) >= _MAX_IDEMPOTENCY_CACHE:
                _idempotency_cache.clear()
            _idempotency_cache[idem] = dict(result_body)

    return 200, result_body


# ── FastAPI 路由（挂载在 /setup/sensitive，绝不加入认证白名单）──

router = APIRouter(prefix="/setup/sensitive", tags=["敏感配置统一出口"])


@router.get("/status")
async def sensitive_setup_status(request: Request):
    if not _is_loopback_request(request):
        return JSONResponse(
            status_code=403,
            content={"success": False, "code": "LOOPBACK_ONLY", "message": "敏感配置接口仅允许本机回环访问"},
        )
    return {"success": True, "data": get_sensitive_setup_status()}


@router.post("/apply")
async def sensitive_setup_apply(
    request: Request,
    payload: str = Form("{}"),
    idempotency_key: Optional[str] = Form(None),
    owner_samples: Optional[List[UploadFile]] = File(None),
):
    if not _is_loopback_request(request):
        return JSONResponse(
            status_code=403,
            content={"success": False, "code": "LOOPBACK_ONLY", "message": "敏感配置接口仅允许本机回环访问"},
        )
    try:
        parsed = json.loads(payload) if payload else {}
    except Exception as e:
        return JSONResponse(
            status_code=422,
            content={"success": False, "code": "INVALID_JSON", "message": f"payload JSON 解析失败: {e}"},
        )

    sample_bytes_list: Optional[List[bytes]] = None
    if owner_samples:
        sample_bytes_list = []
        for f in owner_samples:
            data = await f.read()
            if data:
                sample_bytes_list.append(data)

    status_code, body = await apply_sensitive_setup(
        parsed,
        owner_samples=sample_bytes_list,
        idempotency_key=idempotency_key,
        source="api",
    )
    return JSONResponse(status_code=status_code, content=body)


@router.post("/test-owner")
async def sensitive_setup_test_owner(
    request: Request,
    file: UploadFile = File(...),
):
    """向导内立即测试主人声音（只读校验，不修改任何状态）。"""
    if not _is_loopback_request(request):
        return JSONResponse(
            status_code=403,
            content={"success": False, "code": "LOOPBACK_ONLY", "message": "敏感配置接口仅允许本机回环访问"},
        )
    audio_bytes = await file.read()
    if not audio_bytes:
        return JSONResponse(
            status_code=400,
            content={"success": False, "code": "EMPTY_AUDIO", "message": "测试音频为空"},
        )
    from config.settings import settings
    from infra.data_process.core.speaker_classifier import get_default_classifier

    clf = await get_default_classifier()
    threshold = float(getattr(settings, "VOICEPRINT_THRESHOLD", 0.75) or 0.75)
    res = await clf.verify_owner(audio_bytes, threshold=threshold)
    return {"success": True, "data": res}


@router.post("/open-settings")
async def sensitive_setup_open_settings(request: Request, body: dict = None):
    """在 macOS 上打开指定隐私系统设置面板。"""
    if not _is_loopback_request(request):
        return JSONResponse(
            status_code=403,
            content={"success": False, "code": "LOOPBACK_ONLY", "message": "仅允许本机回环访问"},
        )
    from modules.management.system_permissions import open_system_settings
    perm = str((body or {}).get("permission") or "").strip().lower()
    opened = open_system_settings(perm)
    return {"success": True, "data": {"permission": perm, "opened": opened}}
