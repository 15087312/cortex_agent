"""macOS 系统隐私权限统一检查与申请封装

诚实原则：
- 不绕过 macOS TCC；系统授权弹窗仍由 macOS 控制。
- PyObjC/系统框架不可用时返回 state="unknown" 与手动设置路径，绝不假装已授权。
- 屏幕录制、辅助功能在授权后通常需要重启应用，明确返回 restart_required=True。
"""
from __future__ import annotations

import ctypes
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from utils.logger import setup_logger

logger = setup_logger("system_permissions")

_UNSET = object()
_objc_meta_registered = False
_notification_probe_ok = False
_ax_guide_lock = threading.Lock()
_last_ax_guide_ts = 0.0

SETTINGS_URLS: Dict[str, str] = {
    "microphone": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
    "screen_recording": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    "notifications": "x-apple.systempreferences:com.apple.preference.notifications",
}

PERMISSION_GUIDES: Dict[str, str] = {
    "microphone": "系统设置 → 隐私与安全性 → 麦克风（用于实时语音对话、主人声纹录入与语音控制）",
    "screen_recording": "系统设置 → 隐私与安全性 → 屏幕录制（用于屏幕理解与 Skydive 桌面辅助，授权后需重启）",
    "accessibility": "系统设置 → 隐私与安全性 → 辅助功能（用于后台控件操作与键鼠辅助，授权后可能需重启）",
    "notifications": "系统设置 → 通知（用于桌宠盯屏提醒、定时任务与异常告警横幅推送）",
}

SUPPORTED_PERMISSIONS = ("microphone", "screen_recording", "accessibility", "notifications")


def _make_perm(
    state: str,
    *,
    can_request: bool,
    restart_required: bool = False,
    permission: str = "",
    message: str = "",
) -> Dict[str, Any]:
    return {
        "state": state,
        "can_request": can_request,
        "restart_required": restart_required,
        "settings_url": SETTINGS_URLS.get(permission, ""),
        "guide": PERMISSION_GUIDES.get(permission, ""),
        "message": message,
    }


def _load_avcapture_device() -> Tuple[Any, str]:
    """优先导入 PyObjC AVFoundation；缺失独立包时通过 PyObjC 核心 objc.loadBundle 直接加载系统框架。"""
    if sys.modules.get("AVFoundation", _UNSET) is None:
        raise ImportError("AVFoundation disabled")
    try:
        import AVFoundation  # type: ignore

        return AVFoundation.AVCaptureDevice, getattr(AVFoundation, "AVMediaTypeAudio", "soun")
    except ImportError:
        global _objc_meta_registered
        import objc  # type: ignore

        ns: Dict[str, Any] = {}
        objc.loadBundle(
            "AVFoundation",
            ns,
            bundle_path="/System/Library/Frameworks/AVFoundation.framework",
        )
        cls = ns.get("AVCaptureDevice") or objc.lookUpClass("AVCaptureDevice")
        if not _objc_meta_registered:
            try:
                objc.registerMetaDataForSelector(
                    b"AVCaptureDevice",
                    b"requestAccessForMediaType:completionHandler:",
                    {
                        "arguments": {
                            3: {
                                "callable": {
                                    "retval": {"type": b"v"},
                                    "arguments": {0: {"type": b"^v"}, 1: {"type": b"Z"}},
                                }
                            }
                        }
                    },
                )
            except (AttributeError, TypeError, RuntimeError) as _exc:
                logger.debug("[_load_avcapture_device] 注册 AVFoundation selector 元数据跳过: %s", _exc)
            _objc_meta_registered = True
        return cls, "soun"


def _check_ax_trusted(*, prompt: bool = False) -> bool:
    """检查/触发 macOS 辅助功能权限（兼容独立 ApplicationServices 包缺失时的 ctypes/objc 回退）。"""
    if sys.modules.get("ApplicationServices", _UNSET) is None:
        raise ImportError("ApplicationServices disabled")
    try:
        if prompt:
            from ApplicationServices import AXIsProcessTrustedWithOptions, kAXTrustedCheckOptionPrompt  # type: ignore

            return bool(AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True}))
        from ApplicationServices import AXIsProcessTrusted  # type: ignore

        return bool(AXIsProcessTrusted())
    except ImportError:
        if prompt:
            import objc  # type: ignore

            ns: Dict[str, Any] = {}
            bundle = objc.loadBundle(
                "ApplicationServices",
                ns,
                bundle_path="/System/Library/Frameworks/ApplicationServices.framework",
            )
            objc.loadBundleFunctions(
                bundle,
                ns,
                [("AXIsProcessTrustedWithOptions", b"Z@")],
            )
            fn = ns.get("AXIsProcessTrustedWithOptions")
            if callable(fn):
                return bool(fn({"AXTrustedCheckOptionPrompt": True}))
        lib = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        lib.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(lib.AXIsProcessTrusted())


def _get_main_bundle_id() -> Optional[str]:
    try:
        from Foundation import NSBundle  # type: ignore

        bid = NSBundle.mainBundle().bundleIdentifier()
        return str(bid) if bid else None
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _load_un_center() -> Any:
    """加载 macOS UserNotifications.framework（仅在 .app Bundle 进程内调用，避免 CLI 进程抛 NSInternalInconsistencyException）。"""
    if sys.modules.get("UserNotifications", _UNSET) is None:
        raise ImportError("UserNotifications disabled")
    try:
        import UserNotifications  # type: ignore

        return UserNotifications.UNUserNotificationCenter.currentNotificationCenter()
    except ImportError:
        import objc  # type: ignore

        ns: Dict[str, Any] = {}
        objc.loadBundle(
            "UserNotifications",
            ns,
            bundle_path="/System/Library/Frameworks/UserNotifications.framework",
        )
        try:
            objc.registerMetaDataForSelector(
                b"UNUserNotificationCenter",
                b"getNotificationSettingsWithCompletionHandler:",
                {
                    "arguments": {
                        2: {
                            "callable": {
                                "retval": {"type": b"v"},
                                "arguments": {0: {"type": b"^v"}, 1: {"type": b"@"}},
                            }
                        }
                    }
                },
            )
            objc.registerMetaDataForSelector(
                b"UNUserNotificationCenter",
                b"requestAuthorizationWithOptions:completionHandler:",
                {
                    "arguments": {
                        3: {
                            "callable": {
                                "retval": {"type": b"v"},
                                "arguments": {
                                    0: {"type": b"^v"},
                                    1: {"type": b"Z"},
                                    2: {"type": b"@"},
                                },
                            }
                        }
                    }
                },
            )
        except (AttributeError, TypeError, RuntimeError) as _exc:
            logger.debug("[_load_un_center] 注册 UserNotifications selector 元数据跳过: %s", _exc)
        cls = ns.get("UNUserNotificationCenter") or objc.lookUpClass("UNUserNotificationCenter")
        return cls.currentNotificationCenter()


def microphone_status() -> Dict[str, Any]:
    if sys.platform != "darwin":
        return _make_perm("granted", can_request=False, permission="microphone", message="非 macOS 平台无需 TCC 授权")
    try:
        device_cls, media_type = _load_avcapture_device()
        status = int(device_cls.authorizationStatusForMediaType_(media_type))
        # AVAuthorizationStatus: 0=NotDetermined, 1=Restricted, 2=Denied, 3=Authorized
        if status == 3:
            return _make_perm("granted", can_request=False, permission="microphone", message="麦克风权限已授予")
        if status == 0:
            return _make_perm(
                "not_determined",
                can_request=True,
                permission="microphone",
                message="尚未申请麦克风权限，点击「立即申请/检测」触发系统授权弹窗",
            )
        if status == 1:
            return _make_perm("restricted", can_request=False, permission="microphone", message="麦克风权限受系统策略限制")
        return _make_perm(
            "denied",
            can_request=False,
            permission="microphone",
            message="麦克风权限已被拒绝，请在 系统设置 → 隐私与安全性 → 麦克风 中勾选开启",
        )
    except Exception as e:
        logger.debug(f"[permissions] 麦克风权限检测不可用: {e}")
        return _make_perm(
            "unknown",
            can_request=True,
            permission="microphone",
            message="无法自动检测麦克风权限，请在 系统设置 → 隐私与安全性 → 麦克风 中确认",
        )


def request_microphone() -> Dict[str, Any]:
    cur = microphone_status()
    if cur["state"] in ("granted", "denied", "restricted"):
        return cur
    if sys.platform != "darwin":
        return cur
    try:
        device_cls, media_type = _load_avcapture_device()
        done = threading.Event()
        granted_box = {"ok": False}

        def _cb(granted: bool) -> None:
            granted_box["ok"] = bool(granted)
            done.set()

        device_cls.requestAccessForMediaType_completionHandler_(media_type, _cb)
        done.wait(timeout=15.0)
        if done.is_set():
            if granted_box["ok"]:
                return _make_perm("granted", can_request=False, permission="microphone", message="麦克风权限已授予")
            return _make_perm(
                "denied",
                can_request=False,
                permission="microphone",
                message="麦克风权限被拒绝，请在 系统设置 → 隐私与安全性 → 麦克风 中勾选开启",
            )
        return microphone_status()
    except Exception as e:
        logger.debug(f"[permissions] 申请麦克风权限失败: {e}")
        return _make_perm(
            "unknown",
            can_request=True,
            permission="microphone",
            message="请在 系统设置 → 隐私与安全性 → 麦克风 中手动授权",
        )


def screen_recording_status() -> Dict[str, Any]:
    if sys.platform != "darwin":
        return _make_perm("granted", can_request=False, permission="screen_recording", message="非 macOS 平台无需 TCC 授权")
    try:
        from Quartz import CGPreflightScreenCaptureAccess  # type: ignore

        ok = bool(CGPreflightScreenCaptureAccess())
        if ok:
            return _make_perm("granted", can_request=False, restart_required=False, permission="screen_recording", message="屏幕录制权限已授予")
        return _make_perm(
            "denied",
            can_request=True,
            restart_required=True,
            permission="screen_recording",
            message="未授予屏幕录制权限；授权后通常需要重启应用生效",
        )
    except Exception as e:
        logger.debug(f"[permissions] Quartz 屏幕录制检测不可用: {e}")
        return _make_perm(
            "unknown",
            can_request=True,
            restart_required=True,
            permission="screen_recording",
            message="请在 系统设置 → 隐私与安全性 → 屏幕录制 中手动授权，授权后需重启应用",
        )


def request_screen_recording() -> Dict[str, Any]:
    cur = screen_recording_status()
    if cur["state"] == "granted" or sys.platform != "darwin":
        return cur
    try:
        from Quartz import CGRequestScreenCaptureAccess  # type: ignore

        ok = bool(CGRequestScreenCaptureAccess())
        try:
            from utils.screen_capture import init_screen_permission
            init_screen_permission()
        except (ImportError, OSError, RuntimeError) as _exc:
            logger.warning("[request_screen_recording] 初始化屏幕权限缓存失败: %s", _exc)
        if ok:
            return _make_perm("granted", can_request=False, restart_required=False, permission="screen_recording", message="屏幕录制权限已授予")
        return _make_perm(
            "denied",
            can_request=True,
            restart_required=True,
            permission="screen_recording",
            message="已发起屏幕录制权限申请；请在系统设置中勾选并重启应用后生效",
        )
    except Exception as e:
        logger.debug(f"[permissions] 申请屏幕录制权限失败: {e}")
        return _make_perm(
            "unknown",
            can_request=True,
            restart_required=True,
            permission="screen_recording",
            message="请在 系统设置 → 隐私与安全性 → 屏幕录制 中手动授权并重启应用",
        )


def accessibility_status() -> Dict[str, Any]:
    if sys.platform != "darwin":
        return _make_perm("granted", can_request=False, permission="accessibility", message="非 macOS 平台无需 TCC 授权")
    try:
        ok = _check_ax_trusted(prompt=False)
        if ok:
            return _make_perm("granted", can_request=False, restart_required=False, permission="accessibility", message="辅助功能权限已授予")
        return _make_perm(
            "not_determined",
            can_request=True,
            restart_required=True,
            permission="accessibility",
            message="未授予辅助功能权限；授权后可能需要重启应用生效",
        )
    except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError) as e:
        logger.debug(f"[permissions] 辅助功能权限检测不可用: {e}")
        return _make_perm(
            "unknown",
            can_request=True,
            restart_required=True,
            permission="accessibility",
            message="请在 系统设置 → 隐私与安全性 → 辅助功能 中手动授权",
        )


def request_accessibility(*, open_settings_if_denied: bool = True) -> Dict[str, Any]:
    cur = accessibility_status()
    if cur["state"] == "granted" or sys.platform != "darwin":
        return cur
    try:
        ok = _check_ax_trusted(prompt=True)
        if ok:
            return _make_perm("granted", can_request=False, restart_required=False, permission="accessibility", message="辅助功能权限已授予")
        settings_opened = open_system_settings("accessibility") if open_settings_if_denied else False
        msg = (
            "已触发系统辅助功能授权提示，并为你直接打开「系统设置 → 隐私与安全性 → 辅助功能」；勾选启动应用并重启后生效"
            if settings_opened
            else "已触发系统辅助功能授权提示；请在 系统设置 → 隐私与安全性 → 辅助功能 中开启并重启应用"
        )
        res = _make_perm(
            "denied",
            can_request=True,
            restart_required=True,
            permission="accessibility",
            message=msg,
        )
        res["settings_opened"] = settings_opened
        return res
    except Exception as e:
        logger.debug(f"[permissions] 申请辅助功能权限失败: {e}")
        settings_opened = open_system_settings("accessibility") if open_settings_if_denied else False
        res = _make_perm(
            "unknown",
            can_request=True,
            restart_required=True,
            permission="accessibility",
            message=(
                "已为你打开「系统设置 → 隐私与安全性 → 辅助功能」，请手动勾选启动应用并重启后生效"
                if settings_opened
                else "请在 系统设置 → 隐私与安全性 → 辅助功能 中手动授权"
            ),
        )
        res["settings_opened"] = settings_opened
        return res


def guide_accessibility_permission(
    *,
    open_settings: bool = True,
    prompt_system: bool = True,
    cooldown_s: float = 30.0,
) -> Dict[str, Any]:
    """统一引导 macOS 辅助功能权限（带节流保护，避免重复弹出系统设置）。"""
    global _last_ax_guide_ts

    cur = accessibility_status()
    if cur["state"] == "granted" or sys.platform != "darwin":
        return {**cur, "granted": True, "settings_opened": False, "throttled": False}

    now = time.monotonic()
    with _ax_guide_lock:
        throttled = _last_ax_guide_ts > 0.0 and (now - _last_ax_guide_ts) < max(0.0, float(cooldown_s))
        if not throttled:
            _last_ax_guide_ts = now

    if throttled:
        return {
            **cur,
            "granted": False,
            "settings_opened": False,
            "throttled": True,
            "message": "未授予「辅助功能」权限，请在 系统设置 → 隐私与安全性 → 辅助功能 中勾选启动应用并重启后生效",
        }

    settings_opened = False
    if prompt_system:
        try:
            if _check_ax_trusted(prompt=True):
                return _make_perm(
                    "granted",
                    can_request=False,
                    restart_required=False,
                    permission="accessibility",
                    message="辅助功能权限已授予",
                ) | {"granted": True, "settings_opened": False, "throttled": False}
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError) as exc:
            logger.debug("[permissions] 触发辅助功能系统提示跳过: %s", exc)
    if open_settings:
        settings_opened = open_system_settings("accessibility")

    msg = (
        "未授予「辅助功能」权限，已为你打开「系统设置 → 隐私与安全性 → 辅助功能」；请勾选启动 Cortex 的应用（Terminal / Python / Cortex）并重启后生效"
        if settings_opened
        else "未授予「辅助功能」权限，请打开 系统设置 → 隐私与安全性 → 辅助功能 勾选启动应用并重启后生效"
    )
    res = _make_perm(
        cur["state"],
        can_request=True,
        restart_required=True,
        permission="accessibility",
        message=msg,
    )
    res["granted"] = False
    res["settings_opened"] = settings_opened
    res["throttled"] = False
    return res


def notification_status() -> Dict[str, Any]:
    if sys.platform != "darwin":
        return _make_perm("granted", can_request=False, permission="notifications", message="非 macOS 平台无需系统通知授权")
    if sys.modules.get("UserNotifications", _UNSET) is None:
        return _make_perm(
            "unknown",
            can_request=True,
            restart_required=False,
            permission="notifications",
            message="无法自动检测系统通知权限，请在 系统设置 → 通知 中确认开启",
        )

    # 1) .app 打包进程：直接查询 macOS UNUserNotificationCenter 真实授权状态
    if _get_main_bundle_id():
        try:
            center = _load_un_center()
            done = threading.Event()
            box: Dict[str, Optional[int]] = {"status": None}

            def _cb(settings_obj: Any) -> None:
                try:
                    box["status"] = int(settings_obj.authorizationStatus())
                except (ValueError, TypeError, AttributeError):
                    box["status"] = None
                done.set()

            center.getNotificationSettingsWithCompletionHandler_(_cb)
            done.wait(timeout=3.0)
            st_val = box["status"]
            # UNAuthorizationStatus: 0=NotDetermined, 1=Denied, 2=Authorized, 3=Provisional, 4=Ephemeral
            if st_val in (2, 3, 4):
                return _make_perm("granted", can_request=False, permission="notifications", message="系统通知权限已授予")
            if st_val == 0:
                return _make_perm(
                    "not_determined",
                    can_request=True,
                    permission="notifications",
                    message="尚未申请系统通知权限，点击「立即申请/测试」触发系统授权弹窗",
                )
            if st_val == 1:
                return _make_perm(
                    "denied",
                    can_request=False,
                    permission="notifications",
                    message="系统通知已被拒绝，请在 系统设置 → 通知 中开启「允许通知」",
                )
        except Exception as e:
            logger.debug(f"[permissions] UNUserNotificationCenter 检测失败: {e}")

    # 2) 非 .app 进程（Python/终端启动）：使用系统通知测试通道检测与引导
    if _notification_probe_ok:
        return _make_perm(
            "granted",
            can_request=True,
            restart_required=False,
            permission="notifications",
            message="已发送系统测试通知；若右上角未弹出横幅，请在 系统设置 → 通知 中开启「允许通知」",
        )
    if shutil.which("osascript"):
        return _make_perm(
            "not_determined",
            can_request=True,
            restart_required=False,
            permission="notifications",
            message="尚未检测系统通知；点击「立即申请/测试」发送测试横幅并触发系统授权提示",
        )
    return _make_perm(
        "unknown",
        can_request=True,
        restart_required=False,
        permission="notifications",
        message="请在 系统设置 → 通知 中手动确认已开启通知权限",
    )


def request_notification() -> Dict[str, Any]:
    global _notification_probe_ok
    if sys.platform != "darwin":
        return notification_status()

    # 1) .app 打包进程：调用 UNUserNotificationCenter 弹出原生通知授权窗
    if _get_main_bundle_id():
        try:
            center = _load_un_center()
            done = threading.Event()
            box = {"ok": False}

            def _cb(granted: bool, _err: Any = None) -> None:
                box["ok"] = bool(granted)
                done.set()

            # UNAuthorizationOptionBadge(1) | Sound(2) | Alert(4) = 7
            center.requestAuthorizationWithOptions_completionHandler_(7, _cb)
            done.wait(timeout=15.0)
            if done.is_set():
                if box["ok"]:
                    return _make_perm("granted", can_request=False, permission="notifications", message="系统通知权限已授予")
                return _make_perm(
                    "denied",
                    can_request=False,
                    permission="notifications",
                    message="系统通知被拒绝，请在 系统设置 → 通知 中开启「允许通知」",
                )
            return notification_status()
        except Exception as e:
            logger.debug(f"[permissions] UNUserNotificationCenter 申请失败: {e}")

    # 2) 非 .app 进程：通过 macOS Notification Center 发送真实测试通知，首次将触发系统通知权限弹窗
    if shutil.which("osascript"):
        try:
            proc = subprocess.run(
                [
                    "osascript",
                    "-e",
                    'display notification "系统通知已就绪，将用于桌宠盯屏提醒与任务反馈" with title "Cortex 桌宠"',
                ],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            if proc.returncode == 0:
                _notification_probe_ok = True
                return _make_perm(
                    "granted",
                    can_request=True,
                    restart_required=False,
                    permission="notifications",
                    message="已发送系统测试通知；若右上角未弹出横幅，请点击「打开系统设置」在 通知 中开启允许通知",
                )
            return _make_perm(
                "denied",
                can_request=True,
                restart_required=False,
                permission="notifications",
                message="系统通知发送被拦截，请在 系统设置 → 通知 中允许脚本编辑器/终端发送通知",
            )
        except (OSError, subprocess.SubprocessError, ValueError, TypeError) as e:
            logger.debug(f"[permissions] osascript 测试通知失败: {e}")

    return notification_status()


def get_all_permissions_status() -> Dict[str, Dict[str, Any]]:
    return {
        "microphone": microphone_status(),
        "screen_recording": screen_recording_status(),
        "accessibility": accessibility_status(),
        "notifications": notification_status(),
    }


def request_permissions(names: List[str]) -> Dict[str, Dict[str, Any]]:
    handlers = {
        "microphone": request_microphone,
        "screen_recording": request_screen_recording,
        "accessibility": request_accessibility,
        "notifications": request_notification,
    }
    results: Dict[str, Dict[str, Any]] = {}
    for name in names:
        key = str(name or "").strip().lower()
        fn = handlers.get(key)
        if fn is not None:
            results[key] = fn()
    return results


def open_system_settings(permission: str) -> bool:
    """在 macOS 上打开对应的隐私系统设置面板。"""
    if sys.platform != "darwin":
        return False
    url = SETTINGS_URLS.get(str(permission or "").strip().lower(), "")
    if not url:
        return False
    try:
        subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as e:
        logger.debug(f"[permissions] 打开系统设置失败 ({permission}): {e}")
        return False
