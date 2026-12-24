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
import sqlite3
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

# ── 敏感配置键注册表（仅锁定真实密钥；非密钥参数如模型名/格式/声纹阈值允许直接保存）──
SENSITIVE_CONFIG_KEYS: Set[str] = {
    "LARGE_MODEL_API_KEY",
    "MEDIUM_MODEL_API_KEY",
    "SMALL_MODEL_API_KEY",
    "MEMORY_MODEL_API_KEY",
    "MENTAL_MODEL_API_KEY",
    "VISION_API_KEY",
    "OUTPUT_TTS_API_KEY",
    "PERCEPTION_VOICE_API_KEY",
    "SIMPLE_API_KEY",
}

# URL → 配对密钥映射：仅当对应密钥已配置且变更 URL 时才要求走统一向导（防 SSRF / 误把旧 Key 发往新地址）
URL_TO_KEY_BINDING: Dict[str, str] = {
    "LARGE_MODEL_API_URL": "LARGE_MODEL_API_KEY",
    "MEDIUM_MODEL_API_URL": "MEDIUM_MODEL_API_KEY",
    "SMALL_MODEL_API_URL": "SMALL_MODEL_API_KEY",
    "MEMORY_MODEL_API_URL": "MEMORY_MODEL_API_KEY",
    "MENTAL_MODEL_API_URL": "MENTAL_MODEL_API_KEY",
    "VISION_API_URL": "VISION_API_KEY",
    "OUTPUT_TTS_API_URL": "OUTPUT_TTS_API_KEY",
    "PERCEPTION_VOICE_API_URL": "PERCEPTION_VOICE_API_KEY",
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
        "api_url": "OUTPUT_TTS_API_URL",
        "model": "OUTPUT_TTS_API_MODEL",
        "voice": "OUTPUT_TTS_API_VOICE",
        "backend": "OUTPUT_TTS_BACKEND",
    },
    "asr": {
        "api_key": "PERCEPTION_VOICE_API_KEY",
        "api_url": "PERCEPTION_VOICE_API_URL",
        "model": "PERCEPTION_VOICE_API_MODEL",
        "backend": "PERCEPTION_VOICE_BACKEND",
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
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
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
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError as _exc:
                logger.debug("[_write_setup_state] 忽略 OSError: %s", _exc)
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
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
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
        if "voice" in mapping:
            item["voice"] = getattr(settings, mapping["voice"], "") or ""
        if "backend" in mapping:
            item["backend"] = getattr(settings, mapping["backend"], "") or ""
        models_out[tier] = item

    try:
        pet_store = _resolve_pet_store()
        pet_cfg = pet_store.get_config() if pet_store is not None else {}
    except (sqlite3.Error, ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError):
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
        "voiceprint_threshold": (
            0.75
            if getattr(settings, "VOICEPRINT_THRESHOLD", 0.75) in (None, "")
            else max(0.0, float(getattr(settings, "VOICEPRINT_THRESHOLD", 0.75)))
        ),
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
    else:
        import os as _os
        from infra.data_process.core.speaker_classifier import resolve_campplus_model_path
        owner_backend = str((policy.get("owner_meta") or {}).get("backend") or "")
        if (
            owner_backend
            and owner_backend not in ("campplus_onnx", "resemblyzer", "uninitialized")
            and _os.path.isfile(resolve_campplus_model_path())
        ):
            issues.append("当前主人声纹由旧版编码器生成，与 CAM++ 模型不兼容，请在向导中重新录入主人声音记忆")
    if permissions_out.get("microphone", {}).get("state") in ("denied", "not_determined", "restricted", "unknown"):
        issues.append("未授予麦克风权限（实时语音与声纹录入不可用）")
    if permissions_out.get("notifications", {}).get("state") in ("denied", "not_determined"):
        issues.append("未授予系统通知权限（盯屏提醒与告警横幅可能无法弹出）")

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


def _validate_models_section(
    models_in: Any,
    settings_updates: Dict[str, Any],
    applied_sections: List[str],
    errors: Dict[str, str],
) -> None:
    if not isinstance(models_in, dict):
        errors["models"] = "models 必须为对象"
        return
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


def _validate_pet_section(
    pet_in: Any,
    pet_updates: Dict[str, Any],
    applied_sections: List[str],
    errors: Dict[str, str],
) -> None:
    if not isinstance(pet_in, dict):
        errors["pet"] = "pet 必须为对象"
        return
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


def _validate_voice_section(
    voice_in: Any,
    settings: Any,
    settings_updates: Dict[str, Any],
    pet_updates: Dict[str, Any],
    applied_sections: List[str],
    errors: Dict[str, str],
) -> Dict[str, Any]:
    opts: Dict[str, Any] = {
        "delete_owner_req": False,
        "owner_name_req": "主人",
        "replace_owner_req": False,
        "old_owner_action": "demote",
        "requested_mode": None,
        "next_vp_enabled": bool(getattr(settings, "VOICEPRINT_ENABLED", False)),
    }
    if voice_in is None:
        return opts
    if not isinstance(voice_in, dict):
        errors["voice"] = "voice 必须为对象"
        return opts
    if "voiceprint_enabled" in voice_in:
        if voice_in["voiceprint_enabled"] is None:
            errors["voice.voiceprint_enabled"] = "不允许传 null"
        else:
            opts["next_vp_enabled"] = bool(voice_in["voiceprint_enabled"])
            settings_updates["VOICEPRINT_ENABLED"] = opts["next_vp_enabled"]
            applied_sections.append("voice.voiceprint")
    if "voiceprint_threshold" in voice_in:
        try:
            thr = float(voice_in["voiceprint_threshold"])
            if not (0.0 <= thr <= 0.99):
                raise ValueError("阈值须在 0.00 - 0.99 之间")
            settings_updates["VOICEPRINT_THRESHOLD"] = thr
        except (ValueError, TypeError) as e:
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
            opts["requested_mode"] = rm
            pet_updates["realtime_voice"] = (rm == "always_on")
    if "owner_name" in voice_in and voice_in["owner_name"] is not None:
        opts["owner_name_req"] = str(voice_in["owner_name"]).strip() or "主人"
    opts["replace_owner_req"] = bool(voice_in.get("replace_existing_owner", False))
    opts["old_owner_action"] = str(voice_in.get("old_owner_action") or "demote").strip().lower()
    opts["delete_owner_req"] = bool(voice_in.get("delete_owner", False))
    return opts


def _validate_credential_url_bindings(
    settings: Any,
    settings_updates: Dict[str, Any],
    pet_updates: Dict[str, Any],
    errors: Dict[str, str],
) -> None:
    """防止已保存密钥静默跟随新 URL/供应商，并要求带密钥服务使用 HTTPS 或回环地址。"""
    from urllib.parse import urlsplit
    for tier, mapping in {**MODEL_SECTIONS, "pet": {"api_url": "api_url", "api_key": "api_key"}}.items():
        updates = pet_updates if tier == "pet" else settings_updates
        url_field, key_field = mapping["api_url"], mapping["api_key"]
        provider_field = mapping.get("provider", "api_provider")
        if not {url_field, key_field, provider_field}.intersection(updates):
            continue
        if tier == "pet":
            store = _resolve_pet_store()
            if store is None:
                errors["pet"] = "桌宠存储不可用"
                continue
            current = store.get_config().get
        else:
            current = lambda k: getattr(settings, k, "")
        old = str(current(url_field) or "").strip()
        dest = updates.get(url_field, old)
        changed_provider = provider_field in updates and updates[provider_field] != current(provider_field)
        if (dest != old or changed_provider) and current(key_field) and key_field not in updates:
            errors[tier] = "变更服务地址或供应商时请重新输入或清除对应密钥"
        if not dest and updates.get(key_field):
            if tier == "pet":
                dest = settings_updates.get("LARGE_MODEL_API_URL", settings.resolve_model_tier("large")["base_url"])
                if dest:
                    updates[url_field] = dest
            elif tier == "vision":
                dest = settings.OPENAI_API_BASE_URL
        if dest and updates.get(key_field):
            try:
                url = urlsplit(dest)
                if not url.hostname or url.username or url.password or url.query or url.fragment or not (
                    url.scheme == "https" or (url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost", "::1"})
                ):
                    raise ValueError
            except ValueError:
                errors[tier] = "携带密钥的服务需使用 HTTPS 或本机回环地址"


def _persist_setup_transaction(
    settings: Any,
    store: Any,
    settings_updates: Dict[str, Any],
    pet_updates: Dict[str, Any],
    applied_sections: List[str],
) -> Optional[Tuple[int, Dict[str, Any]]]:
    """事务式写入 settings.json 与 pet.db；失败时按写前快照回滚。"""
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
        return None
    except Exception as e:
        logger.error(f"[sensitive_setup] 写入失败，触发回滚: {redact_sensitive_text(str(e))}")
        if settings_written and settings_snapshot:
            try:
                settings.save_user_config(list(settings_snapshot.keys()), values=settings_snapshot)
                for k, v in settings_snapshot.items():
                    object.__setattr__(settings, k, v)
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as rb_err:
                logger.error(f"[sensitive_setup] settings 回滚失败: {rb_err}")
        if pet_written and pet_snapshot:
            try:
                restore_patch = {k: pet_snapshot.get(k) for k in pet_updates if k in pet_snapshot}
                if restore_patch:
                    store.update_config(restore_patch)
            except (sqlite3.Error, ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as rb_err:
                logger.error(f"[sensitive_setup] pet_config 回滚失败: {rb_err}")
        return 500, {
            "success": False,
            "code": "PERSIST_FAILED",
            "message": f"配置保存失败并已回滚: {redact_sensitive_text(str(e))}",
        }


async def _run_setup_side_effects(
    settings_updates: Dict[str, Any],
    pet_updates: Dict[str, Any],
    owner_samples: Optional[List[bytes]],
    delete_owner_req: bool,
) -> None:
    """运行配置落盘后的热重载与缓存刷新副作用。"""
    if any(k.startswith(("LARGE_MODEL_", "MEDIUM_MODEL_", "SMALL_MODEL_", "MEMORY_MODEL_")) for k in settings_updates):
        try:
            from modules.thinking.model_factory import get_model_factory
            await get_model_factory().reload_from_config()
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.debug(f"[sensitive_setup] 模型工厂热重载跳过: {e}")
    if any(k.startswith(("MEMORY_MODEL_", "VISION_API_")) for k in settings_updates):
        try:
            from modules.memory.event_reducer import reset_memory_model_client
            reset_memory_model_client()
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.debug(f"[sensitive_setup] 记忆模型缓存重置跳过: {e}")
    if "SIMPLE_API_KEY" in settings_updates:
        try:
            import api.main as _api_main
            _api_main._SIMPLE_API_KEY = settings_updates["SIMPLE_API_KEY"]
        except ImportError as _exc:
            logger.debug("[apply_sensitive_setup] api.main 未加载，跳过内存 Key 同步: %s", _exc)
    if owner_samples or delete_owner_req or "VOICEPRINT_ENABLED" in settings_updates or "realtime_voice" in pet_updates:
        try:
            from infra.ports import resolve
            get_engine = resolve("desktop_pet.engine")
            engine = get_engine() if callable(get_engine) else None
            if engine is not None:
                engine.refresh_voice()
        except (ImportError, RuntimeError, AttributeError, TypeError, ValueError) as e:
            logger.debug(f"[sensitive_setup] 刷新桌宠语音状态失败: {e}")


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

    if payload.get("models") is not None:
        _validate_models_section(payload["models"], settings_updates, applied_sections, errors)
    if payload.get("pet") is not None:
        _validate_pet_section(payload["pet"], pet_updates, applied_sections, errors)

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

    voice_opts = _validate_voice_section(
        payload.get("voice"), settings, settings_updates, pet_updates, applied_sections, errors
    )
    _validate_credential_url_bindings(settings, settings_updates, pet_updates, errors)

    if errors:
        return 422, {
            "success": False,
            "code": "VALIDATION_ERROR",
            "message": "敏感配置校验失败，未写入任何修改",
            "errors": errors,
        }

    from infra.data_process.core.speaker_classifier import get_default_classifier
    classifier = await get_default_classifier()
    delete_owner_req = voice_opts["delete_owner_req"]
    will_have_owner = False if delete_owner_req else (True if owner_samples else classifier.has_owner())

    if voice_opts["requested_mode"] == "always_on":
        if not will_have_owner:
            return 409, {
                "success": False,
                "code": "OWNER_VOICEPRINT_REQUIRED",
                "message": "请先录入主人声音记忆，才能开启常开麦克风",
                "errors": {"voice.requested_mode": "请先录入主人声音记忆"},
            }
        if not voice_opts["next_vp_enabled"]:
            return 409, {
                "success": False,
                "code": "VOICEPRINT_DISABLED",
                "message": "请先开启声纹识别开关，才能开启常开麦克风",
                "errors": {"voice.requested_mode": "声纹识别开关未开启"},
            }

    if delete_owner_req:
        pet_updates["realtime_voice"] = False

    owner_result: Optional[Dict[str, Any]] = None
    if owner_samples:
        enroll_res = await classifier.enroll_owner(
            voice_opts["owner_name_req"],
            owner_samples,
            replace_existing=voice_opts["replace_owner_req"],
            old_owner_action=voice_opts["old_owner_action"],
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
            "name": enroll_res.get("speaker", voice_opts["owner_name_req"]),
            "samples": enroll_res.get("samples", len(owner_samples)),
            "quality": enroll_res.get("quality"),
        }
        applied_sections.append("voice.owner")
    elif delete_owner_req:
        del_res = await classifier.delete_owner()
        if del_res.get("success"):
            owner_result = {"configured": False, "name": "", "samples": 0}
            applied_sections.append("voice.owner.delete")

    persist_err = _persist_setup_transaction(
        settings, _resolve_pet_store(), settings_updates, pet_updates, applied_sections
    )
    if persist_err is not None:
        return persist_err

    await _run_setup_side_effects(settings_updates, pet_updates, owner_samples, delete_owner_req)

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

    now_iso = datetime.datetime.now().isoformat(timespec="seconds")
    try:
        state_data = _read_setup_state()
        state_data["setup_completed_at"] = now_iso
        state_data["last_applied"] = applied_sections
        _write_setup_state(state_data)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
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


@router.post("/ticket")
async def credential_ticket(request: Request):
    from infra.local_session import issue, local_origin, protect_screen, trusted_proxy
    origin = request.headers.get("origin", "")
    if not (_is_loopback_request(request) and local_origin(origin) and trusted_proxy(request.headers)):
        return JSONResponse({"success": False}, status_code=403)
    if request.query_params.get("entry") == "1":
        protect_screen()
        for attr in ("skydive", "skydive_v2"):
            active = getattr(request.app.state, attr, None)
            if active:
                active.stop()
    token = issue("apply", (origin, request.headers.get("x-api-key", "")), 30)
    return JSONResponse({"ticket": token}, headers={"Cache-Control": "no-store"})


_MAX_OWNER_SAMPLES = 5
_MAX_AUDIO_UPLOAD_BYTES = 25 * 1024 * 1024
_MAX_OWNER_TOTAL_BYTES = 50 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 65536


async def _read_upload_limited(upload: UploadFile, max_bytes: int) -> Optional[bytes]:
    """按 64 KiB 分块读取上传文件，超限时立即中止并返回 None。"""
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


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
    from infra.local_session import trusted_proxy, valid
    origin = request.headers.get("origin", "")
    if not trusted_proxy(request.headers) or not valid(
        request.headers.get("x-cortex-ticket", ""), "apply",
        (origin, request.headers.get("x-api-key", "")), consume=True,
    ):
        return JSONResponse({"success": False, "message": "需要重新授权保存"}, status_code=403)
    try:
        parsed = json.loads(payload) if payload else {}
    except (json.JSONDecodeError, TypeError, ValueError) as e:
        return JSONResponse(
            status_code=422,
            content={"success": False, "code": "INVALID_JSON", "message": f"payload JSON 解析失败: {e}"},
        )

    if not isinstance(parsed, dict):
        return JSONResponse({"success": False, "message": "配置必须为对象"}, status_code=422)
    models = parsed.get("models")
    sections = [parsed.get("pet"), parsed.get("auth")]
    if isinstance(models, dict):
        sections.extend(models.values())
    writes_secret = any(
        isinstance(section, dict) and isinstance(section.get(field), dict) and "set" in section[field]
        for section in sections for field in ("api_key", "simple_api_key")
    )
    if writes_secret and not origin.startswith("https://") and request.headers.get("x-cortex-native") != "1":
        return JSONResponse({"success": False, "message": "请使用桌面端安全输入或本机 HTTPS"}, status_code=403)
    sample_bytes_list: Optional[List[bytes]] = None
    if owner_samples:
        if len(owner_samples) > _MAX_OWNER_SAMPLES:
            return JSONResponse(
                status_code=413,
                content={
                    "success": False,
                    "code": "TOO_MANY_SAMPLES",
                    "message": f"声纹样本数量超过上限（最多 {_MAX_OWNER_SAMPLES} 个）",
                },
            )
        sample_bytes_list = []
        total_sample_bytes = 0
        for f in owner_samples:
            data = await _read_upload_limited(f, _MAX_AUDIO_UPLOAD_BYTES)
            if data is None:
                return JSONResponse(
                    status_code=413,
                    content={
                        "success": False,
                        "code": "AUDIO_TOO_LARGE",
                        "message": f"单个声纹样本超过大小上限（最大 {_MAX_AUDIO_UPLOAD_BYTES // (1024 * 1024)} MB）",
                    },
                )
            total_sample_bytes += len(data)
            if total_sample_bytes > _MAX_OWNER_TOTAL_BYTES:
                return JSONResponse(
                    status_code=413,
                    content={
                        "success": False,
                        "code": "AUDIO_TOO_LARGE",
                        "message": f"声纹样本总大小超过上限（最大 {_MAX_OWNER_TOTAL_BYTES // (1024 * 1024)} MB）",
                    },
                )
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
    audio_bytes = await _read_upload_limited(file, _MAX_AUDIO_UPLOAD_BYTES)
    if audio_bytes is None:
        return JSONResponse(
            status_code=413,
            content={
                "success": False,
                "code": "AUDIO_TOO_LARGE",
                "message": f"测试音频超过大小上限（最大 {_MAX_AUDIO_UPLOAD_BYTES // (1024 * 1024)} MB）",
            },
        )
    if not audio_bytes:
        return JSONResponse(
            status_code=400,
            content={"success": False, "code": "EMPTY_AUDIO", "message": "测试音频为空"},
        )
    from config.settings import settings
    from infra.data_process.core.speaker_classifier import get_default_classifier

    clf = await get_default_classifier()
    raw_thr = getattr(settings, "VOICEPRINT_THRESHOLD", 0.75)
    threshold = 0.75 if raw_thr is None or raw_thr == "" else max(0.0, float(raw_thr))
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


@router.post("/request-permission")
async def sensitive_setup_request_permission(request: Request, body: dict = None):
    """向导/设置页内即时触发指定系统权限检测或授权提示（含麦克风、系统通知、屏幕录制、辅助功能）。"""
    import asyncio

    if not _is_loopback_request(request):
        return JSONResponse(
            status_code=403,
            content={"success": False, "code": "LOOPBACK_ONLY", "message": "仅允许本机回环访问"},
        )
    from modules.management.system_permissions import (
        SUPPORTED_PERMISSIONS,
        get_all_permissions_status,
        request_permissions,
    )

    data = body or {}
    raw_list = data.get("permissions")
    if isinstance(raw_list, list):
        names = [str(p or "").strip().lower() for p in raw_list if str(p or "").strip()]
    else:
        single = str(data.get("permission") or "").strip().lower()
        names = [single] if single else []

    invalid = [n for n in names if n not in SUPPORTED_PERMISSIONS]
    if not names or invalid:
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "code": "INVALID_PERMISSION",
                "message": f"不支持的权限项: {', '.join(invalid) or '空'}",
            },
        )

    results = await asyncio.to_thread(request_permissions, names)
    all_status = await asyncio.to_thread(get_all_permissions_status)
    return {
        "success": True,
        "data": {
            "results": results,
            "permissions": all_status,
        },
    }
