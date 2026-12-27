"""list_windows 工具 — 列出当前所有应用窗口"""
import sys
import subprocess
from typing import Dict, List, Any

from infra.tool_manager.tool_registry import ToolRegistry
from infra.tool_manager.service_registry import get_capability
from utils.logger import setup_logger

logger = setup_logger("list_windows_tool")

# 缓存 Electron 检测结果避免重复扫描
_electron_cache: Dict[str, bool] = {}


# @link:block FnInfraToolManagerToolsListWindowsIsElectron_aedd4c = Structure
def _is_electron(app_name: str) -> bool:
    """检测应用是否为 Electron"""
    if app_name in _electron_cache:
        return _electron_cache[app_name]

    # macOS: 从 touchpoint window 找 PID，再查进程命令行
    if sys.platform == "darwin":
        try:
            import touchpoint as tp
            for w in tp.windows():
                if getattr(w, "app", "") == app_name:
                    pid = getattr(w, "pid", 0)
                    if pid:
                        try:
                            cmdline = subprocess.run(
                                ["ps", "-p", str(pid), "-o", "command="],
                                capture_output=True, text=True, timeout=3,
                            ).stdout.lower()
                            is_elec = "electron" in cmdline or "cef" in cmdline or "helper (renderer)" in cmdline
                            _electron_cache[app_name] = is_elec
                            return is_elec
                        except (OSError, subprocess.SubprocessError, ValueError, TypeError) as _swallowed_err:
                            logger.debug(f"[_is_electron] ignored Exception: {_swallowed_err}")
                    break
        except Exception as _swallowed_err:
            logger.debug(f"[_is_electron] ignored Exception: {_swallowed_err}")

        # 降级：检查 .app bundle 结构（仅 macOS）
        try:
            factory = get_capability("touchpoint_detector")
            if factory is not None:
                TouchpointDetector = factory()
                app_path = TouchpointDetector._find_app_path(app_name)
                if app_path:
                    result = TouchpointDetector._is_electron_app(app_path)
                    _electron_cache[app_name] = result
                    return result
        except Exception as _swallowed_err:
            logger.debug(f"[_is_electron] ignored Exception: {_swallowed_err}")

    # Windows: 改用 psutil 遍历命令行（避免已从 Win11 24H2 移除的 wmic 及 WQL 注入风险）
    elif sys.platform == "win32":
        target = (app_name or "").strip().lower()
        if target:
            try:
                import psutil

                for proc in psutil.process_iter(["name", "cmdline"]):
                    info = proc.info or {}
                    pname = str(info.get("name") or "").lower()
                    if target not in pname:
                        continue
                    cmdline = " ".join(str(x) for x in (info.get("cmdline") or [])).lower()
                    if "electron" in cmdline or "cef" in cmdline:
                        _electron_cache[app_name] = True
                        return True
            except Exception as _swallowed_err:
                logger.debug(f"[_is_electron] Windows psutil 检测失败: {_swallowed_err}")

    _electron_cache[app_name] = False
    return False


# @link:block FnInfraToolManagerToolsListWindowsMacosQuartzFallback_72a104 = Structure
def _list_windows_macos_quartz(only_active: bool = False) -> Dict[str, Any]:
    """macOS 无辅助功能权限时的 Quartz 回退：列出可见桌面窗口（无需 Accessibility 授权）。"""
    import Quartz  # type: ignore[import-not-found]

    raw = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID,
    )
    result: List[Dict[str, Any]] = []
    seen_apps: set = set()
    for idx, w in enumerate(raw or []):
        if int(w.get("kCGWindowLayer", 0) or 0) != 0:
            continue
        app_name = str(w.get("kCGWindowOwnerName") or "").strip()
        if not app_name or app_name in seen_apps:
            continue
        seen_apps.add(app_name)
        is_active = len(result) == 0  # CGWindowList 按前景 Z-order 排列，首个正常层窗口即前台应用
        if only_active and not is_active:
            continue
        title = str(w.get("kCGWindowName") or "").strip()
        result.append({
            "app": app_name,
            "title": title,
            "active": is_active,
            "type": "electron" if _is_electron(app_name) else "native",
        })
    return {
        "success": True,
        "windows": result,
        "count": len(result),
        "backend": "macos_quartz_fallback",
        "hint": "当前未开启 macOS 辅助功能权限，已通过 Quartz 列出可见窗口（标题可能受屏幕录制权限限制）。",
    }


# @link:block FnInfraToolManagerToolsListWindowsListWindows_2e7469 = Structure
@ToolRegistry.register(
    "list_windows",
    description="列出当前所有运行中的桌面应用窗口，返回每个应用的名称和类型（native/electron）。"
    "可用于先查询当前打开了哪些应用，再对指定应用进行操作。\n\n"
    "【使用流程】\n"
    "1. list_windows() → 查看当前有哪些应用在运行及类型\n"
    "2. open_app(app_name=\"...\") → 打开或切换到目标应用\n"
    "3. detect_ui_elements(app=\"...\") → 扫描目标应用的 UI 元素\n"
    "4. mouse_click/keyboard_type 等 → 操作界面元素\n\n"
    "注意：Electron 应用（如微信、网易云音乐）需要 CDP 端口才能扫描内部元素，"
    "detect_ui_elements 会自动处理无需手动配置。",
    params={
        "only_active": {
            "type": "boolean",
            "description": "可选，仅返回当前活跃（前台）窗口（默认 false 返回全部窗口）",
        },
    },
    risk_level="LOW",
    category="query",
    tags=[],
    core=True,
)
def list_windows(only_active: bool = False) -> Dict[str, Any]:
    """列出当前所有运行中的应用窗口

    Args:
        only_active: 仅返回前台活跃窗口

    Returns:
        包含窗口列表的字典
    """
    windows = None
    tp_error = ""
    try:
        import touchpoint as tp
        windows = tp.windows()
    except Exception as e:
        tp_error = str(e)

    if windows is None:
        if sys.platform == "darwin":
            try:
                return _list_windows_macos_quartz(only_active=only_active)
            except Exception as qe:
                logger.debug(f"[list_windows] Quartz 回退失败: {qe}")
        return {"success": False, "error": f"获取窗口列表失败: {tp_error}"}

    if not windows:
        return {"success": True, "windows": [], "message": "未检测到任何窗口"}

    result: List[Dict[str, Any]] = []
    seen_apps: set = set()

    for w in windows:
        app_name = getattr(w, "app", "") or "未知"
        win_title = getattr(w, "title", "") or ""
        is_active = bool(getattr(w, "is_active", False))

        if only_active and not is_active:
            continue
        if not only_active and app_name in seen_apps:
            continue
        seen_apps.add(app_name)

        is_elec = _is_electron(app_name)

        result.append({
            "app": app_name,
            "title": win_title,
            "active": is_active,
            "type": "electron" if is_elec else "native",
        })

    result.sort(key=lambda x: (not x["active"], x["app"]))

    electron_apps = [w["app"] for w in result if w["type"] == "electron"]
    msg = "使用 detect_ui_elements(app=\"应用名\") 扫描指定窗口的 UI 元素"
    if electron_apps:
        msg += f"。Electron 应用（{'/'.join(electron_apps)}）会自动配置 CDP 扫描"

    return {
        "success": True,
        "windows": result,
        "count": len(result),
        "hint": msg,
    }
