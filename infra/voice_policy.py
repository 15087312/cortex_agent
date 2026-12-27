"""桌宠/感知语音常开策略（集中计算层）

唯一真相：
- owner_configured = speaker_store 是否存在 role=owner 的声纹档案
- voiceprint_enabled = settings.VOICEPRINT_ENABLED
- requested_always_on = pet_config.realtime_voice
- owner_only = owner_configured and voiceprint_enabled
- listen_scope = "owner_only" if owner_only else "all"
- always_on_allowed = True（未录入主人声纹或关闭声纹时也允许常开，但会录入所有人说的话）
- effective_mode = "always_on" if requested_always_on else "manual"

任何麦克风常开路径（BackendMicListener / WebSocket 全双工 / VoiceDetector）都必须
调用本策略：仅当 owner_configured 且 voiceprint_enabled 时启用仅主人声纹过滤，
否则以开放收音模式运行（录入所有说话人语音）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple


# @link:block FnInfraVoicePolicyGetOwnerStatusSync_7a2c11 = Structure
def get_owner_status_sync(
    classifier: Optional[Any] = None,
    data_dir: Optional[str] = None,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """同步获取主人声纹配置状态，避免在热路径/状态轮询中触发重量级模型加载。"""
    if classifier is not None:
        info = classifier.get_owner_info() if hasattr(classifier, "get_owner_info") else None
        if info:
            return True, str(info.get("name") or "主人"), info
        return False, "", None

    try:
        from infra.data_process.core import speaker_classifier as sc_mod

        default_clf = getattr(sc_mod, "_default_classifier", None)
        if default_clf is not None and getattr(default_clf, "_initialized", False):
            info = default_clf.get_owner_info()
            if info:
                return True, str(info.get("name") or "主人"), info
            return False, "", None

        target_dir = data_dir
        if not target_dir:
            from config.settings import settings
            target_dir = getattr(settings, "VOICEPRINT_DATA_DIR", "data/speaker_profiles")
        info = sc_mod.get_owner_meta_from_dir(target_dir)
        if info:
            return True, str(info.get("name") or "主人"), info
    except (ImportError, OSError, ValueError, RuntimeError) as _exc:
        import logging as _logging; _logging.getLogger(__name__).warning("[get_owner_status_sync] 读取主人声纹状态失败，降级为未录入: %s", _exc)
    return False, "", None


# @link:block FnInfraVoicePolicyEvaluateVoicePolicy_8b3d22 = Structure
def evaluate_voice_policy(
    *,
    requested_always_on: Optional[bool] = None,
    voiceprint_enabled: Optional[bool] = None,
    owner_configured: Optional[bool] = None,
    owner_name: Optional[str] = None,
    classifier: Optional[Any] = None,
    pet_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """集中计算语音模式策略。"""
    if voiceprint_enabled is None:
        from config.settings import settings
        voiceprint_enabled = bool(getattr(settings, "VOICEPRINT_ENABLED", False))
    else:
        voiceprint_enabled = bool(voiceprint_enabled)

    if requested_always_on is None:
        cfg = pet_config
        if cfg is None:
            try:
                from infra.ports import resolve
                store_cls = resolve("desktop_pet.store")
                if store_cls is not None:
                    store = store_cls.get_instance() if hasattr(store_cls, "get_instance") else store_cls
                    cfg = store.get_config()
                else:
                    cfg = {}
            except Exception:
                cfg = {}
        requested_always_on = bool((cfg or {}).get("realtime_voice"))
    else:
        requested_always_on = bool(requested_always_on)

    owner_meta: Optional[Dict[str, Any]] = None
    if owner_configured is None:
        owner_configured, detected_name, owner_meta = get_owner_status_sync(classifier=classifier)
        if owner_name is None:
            owner_name = detected_name
    else:
        owner_configured = bool(owner_configured)
        if owner_name is None:
            owner_name = "主人" if owner_configured else ""

    owner_only = bool(owner_configured and voiceprint_enabled)
    listen_scope = "owner_only" if owner_only else "all"
    always_on_allowed = True
    effective_mode = "always_on" if requested_always_on else "manual"
    blocked_reason = ""

    return {
        "owner_configured": owner_configured,
        "owner_name": owner_name if owner_configured else "",
        "owner_meta": owner_meta,
        "voiceprint_enabled": voiceprint_enabled,
        "requested_always_on": requested_always_on,
        "always_on_allowed": always_on_allowed,
        "owner_only": owner_only,
        "listen_scope": listen_scope,
        "effective_mode": effective_mode,
        "blocked_reason": blocked_reason,
    }
