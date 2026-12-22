"""后台应用控件执行器（Background 模式，不移动用户系统鼠标）。

按平台分级实现，并包含 P1-10 目标应用绑定与控件归属校验：
- macOS：ApplicationServices / AXUIElement：
  1) 通过目标应用名查找目标 PID（NSWorkspace），构建应用级 AXUIElement；
  2) 若按坐标 `AXUIElementCopyElementAtPosition` 命中控件，先校验 `AXUIElementGetPid(el)` 与目标应用 PID 一致，
     不一致（窗口被遮挡或已切换）则拒绝误点，并尝试在绑定应用的控件树中按 `target_label` 查找目标控件；
  3) 通过 `AXPress` / `AXValue` 执行操作，零物理鼠标位移。
- Windows：UI Automation：校验顶层窗口/进程名匹配目标应用后再执行 InvokePattern / ValuePattern。
- 不支持的平台或自绘控件：诚实返回 `ok=False, data={"fallback_needed": True, "moved_physical_mouse": False}`。
"""
from __future__ import annotations

import asyncio
import sys
import time
from typing import Any, Callable, Dict, Optional, Tuple

from modules.desktop_pet.skydive_runtime.scheduler import ExecutionResult, ScheduledAction
from utils.logger import setup_logger

logger = setup_logger("skydive_accessibility_exec")

TupleResult = tuple[bool, str]


def _resolve_macos_target_pid(
    target_app: str,
    *,
    target_title: str = "",
    point: Optional[Tuple[float, float]] = None,
) -> Optional[int]:
    """根据应用名、窗口标题与命中坐标解析 macOS 运行中应用的精确 PID（区分多实例 python3 等进程）。"""
    want = (target_app or "").strip().lower()
    want_title = (target_title or "").strip().lower()
    if not want:
        return None

    # 1) 优先用 Quartz 窗口列表按 (应用名 + 标题 + 坐标包含) 精确消歧（如同时存在 cortex 主窗与桌宠悬浮窗两个 python3）
    try:
        import Quartz  # type: ignore

        win_list = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        ) or []
        best_pid: Optional[int] = None
        best_score = -1
        for win in win_list:
            owner = str(win.get("kCGWindowOwnerName") or "").lower()
            wname = str(win.get("kCGWindowName") or "").lower()
            pid = win.get("kCGWindowOwnerPID")
            if not pid or not owner:
                continue
            if not (want == owner or want in owner):
                continue
            alpha = float(win.get("kCGWindowAlpha", 1.0) or 0.0)
            layer = int(win.get("kCGWindowLayer", 0) or 0)
            bounds = win.get("kCGWindowBounds") or {}
            bw = float(bounds.get("Width", 0.0) or 0.0)
            bh = float(bounds.get("Height", 0.0) or 0.0)
            if alpha <= 0.01 or layer >= 25 or bw <= 2.0 or bh <= 2.0:
                continue
            score = 1
            if want == owner:
                score += 2
            if want_title and wname and (want_title == wname or want_title in wname or wname in want_title):
                score += 10
            if point is not None:
                bx = float(bounds.get("X", 0.0) or 0.0)
                by = float(bounds.get("Y", 0.0) or 0.0)
                px, py = float(point[0]), float(point[1])
                if bx <= px <= bx + bw and by <= py <= by + bh:
                    score += 20
            if score > best_score:
                best_score = score
                best_pid = int(pid)
        if best_pid is not None:
            return best_pid
    except (ImportError, OSError, ValueError, TypeError, AttributeError) as _exc:
        logger.debug("[_resolve_macos_target_pid] Quartz 窗口列表查询失败，回退 NSWorkspace: %s", _exc)

    # 2) 回退 NSWorkspace（窗口最小化或测试环境无 Quartz 时）
    try:
        from AppKit import NSWorkspace  # type: ignore

        for app in NSWorkspace.sharedWorkspace().runningApplications():
            name = str(app.localizedName() or "").lower()
            bundle = str(app.bundleIdentifier() or "").lower()
            if want == name or want in name or (bundle and want in bundle):
                return int(app.processIdentifier())
    except (ImportError, OSError, ValueError, AttributeError) as _exc:
        logger.debug("[_resolve_macos_target_pid] NSWorkspace 查询 PID 失败: %s", _exc)
    return None


_EDITABLE_AX_ROLES = frozenset({"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"})
_CONTAINER_AX_ROLES = frozenset({"AXWebArea", "AXGroup", "AXScrollArea", "AXWindow", "AXSplitGroup", "AXSheet", "AXGenericElement"})


def _get_ax_attr(ax_mod: Any, el: Any, attr: str) -> Any:
    copy_fn = getattr(ax_mod, "AXUIElementCopyAttributeValue", None)
    if copy_fn is None or el is None:
        return None
    try:
        err, val = copy_fn(el, attr, None)
        return val if err == 0 else None
    except Exception:
        return None


def _extract_ax_point_size(val: Any) -> Optional[Tuple[float, float]]:
    if val is None:
        return None
    try:
        import ApplicationServices as _ax  # type: ignore

        get_val = getattr(_ax, "AXValueGetValue", None)
        if get_val is not None:
            for type_name in ("kAXValueCGPointType", "kAXValueCGSizeType"):
                tconst = getattr(_ax, type_name, None)
                if tconst is not None:
                    ok, out = get_val(val, tconst, None)
                    if ok and out is not None:
                        if hasattr(out, "x") and hasattr(out, "y"):
                            return float(out.x), float(out.y)
                        if hasattr(out, "width") and hasattr(out, "height"):
                            return float(out.width), float(out.height)
    except (ImportError, TypeError, ValueError, AttributeError) as _exc:
        logger.debug("[_extract_ax_point_size] 解析 AXValue 坐标失败: %s", _exc)
    if hasattr(val, "x") and hasattr(val, "y"):
        return float(val.x), float(val.y)
    if hasattr(val, "width") and hasattr(val, "height"):
        return float(val.width), float(val.height)
    return None


def _drill_down_ax_element_at_point(
    ax_mod: Any,
    el: Any,
    x: float,
    y: float,
    *,
    max_depth: int = 8,
    max_nodes: int = 240,
) -> Any:
    """在 Chromium / QtWebEngine / Electron 的容器控件内按坐标下钻寻找最深层交互叶控件。"""
    if el is None or getattr(ax_mod, "AXUIElementCopyAttributeValue", None) is None:
        return el
    role = str(_get_ax_attr(ax_mod, el, "AXRole") or "")
    if role and role not in _CONTAINER_AX_ROLES:
        return el

    best = el
    best_area = float("inf")
    stack: list[tuple[Any, int]] = [(el, 0)]
    visited = 0
    while stack and visited < max_nodes:
        cur, depth = stack.pop()
        visited += 1
        children = _get_ax_attr(ax_mod, cur, "AXChildren")
        if not children or depth >= max_depth:
            continue
        for ch in children:
            pos = _extract_ax_point_size(_get_ax_attr(ax_mod, ch, "AXPosition"))
            sz = _extract_ax_point_size(_get_ax_attr(ax_mod, ch, "AXSize"))
            if pos is None or sz is None:
                continue
            cx, cy = pos
            cw, ch_h = sz
            if cw <= 0 or ch_h <= 0:
                continue
            if cx <= x <= cx + cw and cy <= y <= cy + ch_h:
                ch_role = str(_get_ax_attr(ax_mod, ch, "AXRole") or "")
                area = cw * ch_h
                if ch_role in _EDITABLE_AX_ROLES:
                    return ch
                if area <= best_area or ch_role not in _CONTAINER_AX_ROLES:
                    best = ch
                    best_area = area
                if ch_role in _CONTAINER_AX_ROLES or not ch_role:
                    stack.append((ch, depth + 1))
    return best


def _find_editable_ancestor(ax_mod: Any, el: Any, *, max_hops: int = 3) -> Any:
    cur = el
    for _ in range(max_hops + 1):
        if cur is None:
            break
        role = str(_get_ax_attr(ax_mod, cur, "AXRole") or "")
        if role in _EDITABLE_AX_ROLES:
            return cur
        cur = _get_ax_attr(ax_mod, cur, "AXParent")
    return None


def _read_ax_str_attr(ax_mod: Any, el: Any, attr: str) -> Tuple[bool, Optional[str]]:
    """读取 AX 字符串属性；返回 (属性是否可读, 字符串值)。"""
    copy_fn = getattr(ax_mod, "AXUIElementCopyAttributeValue", None)
    if copy_fn is None or el is None:
        return False, None
    try:
        err, val = copy_fn(el, attr, None)
        if err != 0:
            return False, None
        if val is None:
            return True, ""
        if isinstance(val, str):
            return True, val
        return False, None
    except Exception:
        return False, None


def _has_ax_web_ancestor(ax_mod: Any, el: Any, *, max_hops: int = 8) -> bool:
    """判断控件是否位于 Chromium / QtWebEngine / Electron 的 AXWebArea 内。"""
    cur = el
    for _ in range(max_hops + 1):
        if cur is None:
            break
        role = str(_get_ax_attr(ax_mod, cur, "AXRole") or "")
        if role == "AXWebArea":
            return True
        cur = _get_ax_attr(ax_mod, cur, "AXParent")
    return False


def _ax_value_reflects_text(before_val: Optional[str], after_val: Optional[str], text: str) -> bool:
    """校验回读的 AXValue 是否确实反映了刚刚写入的文本。"""
    if after_val is None:
        return False
    probe = (text.splitlines()[0] if text else "")[:12]
    if not probe:
        return after_val != before_val
    return (probe in after_val) and (after_val != before_val or before_val == text)


def _paste_text_via_clipboard_cmd_v(text: str) -> TupleResult:
    """零物理鼠标位移：暂存剪贴板 -> 写入 text -> 发送 Cmd+V -> 延迟后无损还原原剪贴板。

    兼容中文、Emoji、简体拼音 IME 开启状态，并能稳定触发 QtWebEngine / Chromium / Vue v-model 的 paste + input 事件。
    """
    try:
        from infra.tool_manager.tool_registry import ToolRegistry
        from modules.output_system.input_controller import input_controller

        if not ToolRegistry.is_tool_enabled("keyboard_type"):
            return False, "keyboard_type 工具已停用"
        st = input_controller.get_status()
        if st.get("paused") or not st.get("controller_available"):
            return False, "键盘控制不可用，请检查暂停状态与输入控制器"
    except Exception as exc:
        return False, f"键盘权限检查失败: {exc}"

    try:
        from AppKit import NSPasteboard, NSPasteboardTypeString  # type: ignore
        import Quartz  # type: ignore
    except Exception as exc:
        return False, f"缺少 AppKit/Quartz 粘贴依赖: {exc}"

    pb = NSPasteboard.generalPasteboard()
    prev_items = []
    try:
        for t in list(pb.types() or []):
            data = pb.dataForType_(t)
            if data is not None and len(bytes(data)) <= 4 * 1024 * 1024:
                prev_items.append((t, data))
    except Exception:
        prev_items = []

    pb.clearContents()
    if not pb.setString_forType_(text, NSPasteboardTypeString):
        return False, "写入剪贴板失败"
    our_change_count = int(pb.changeCount())

    try:
        ev_down = Quartz.CGEventCreateKeyboardEvent(None, 9, True)  # macOS kVK_ANSI_V = 9
        ev_up = Quartz.CGEventCreateKeyboardEvent(None, 9, False)
        if ev_down is None or ev_up is None:
            return False, "创建 Cmd+V 键盘事件失败（请检查辅助功能权限）"
        Quartz.CGEventSetFlags(ev_down, Quartz.kCGEventFlagMaskCommand)
        Quartz.CGEventSetFlags(ev_up, Quartz.kCGEventFlagMaskCommand)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
        time.sleep(0.02)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
        time.sleep(0.14)
        return True, "paste_cmd_v"
    except Exception as exc:
        return False, f"发送 Cmd+V 失败: {exc}"
    finally:
        try:
            # 仅在剪贴板未被用户并发覆盖时无损恢复原内容
            if int(pb.changeCount()) == our_change_count:
                pb.clearContents()
                for t, data in prev_items:
                    pb.setData_forType_(data, t)
        except (OSError, RuntimeError, AttributeError) as _exc:
            logger.debug("[_paste_text_via_clipboard_cmd_v] 恢复剪贴板内容失败: %s", _exc)


def _type_unicode_via_cgevent(text: str) -> TupleResult:
    """零物理鼠标位移：通过 Quartz CGEventKeyboardSetUnicodeString 分块输入任意 Unicode/中文文本。"""
    try:
        from infra.tool_manager.tool_registry import ToolRegistry
        from modules.output_system.input_controller import input_controller

        if not ToolRegistry.is_tool_enabled("keyboard_type"):
            return False, "keyboard_type 工具已停用"
        st = input_controller.get_status()
        if st.get("paused") or not st.get("controller_available"):
            return False, "键盘控制不可用，请检查暂停状态与输入控制器"
    except Exception as exc:
        return False, f"键盘权限检查失败: {exc}"

    try:
        import Quartz  # type: ignore
    except Exception as exc:
        return False, f"缺少 Quartz Unicode 输入依赖: {exc}"

    try:
        # 按 UTF-16 码元安全分块（避免拆断 Emoji 代理对）
        chunk = ""
        chunk_units = 0
        chunks = []
        for ch in text:
            units = 2 if ord(ch) > 0xFFFF else 1
            if chunk and chunk_units + units > 16:
                chunks.append((chunk, chunk_units))
                chunk = ""
                chunk_units = 0
            chunk += ch
            chunk_units += units
        if chunk:
            chunks.append((chunk, chunk_units))

        for part, u16_len in chunks:
            ev_down = Quartz.CGEventCreateKeyboardEvent(None, 0, True)
            ev_up = Quartz.CGEventCreateKeyboardEvent(None, 0, False)
            if ev_down is None or ev_up is None:
                return False, "创建 Unicode 键盘事件失败（请检查辅助功能权限）"
            Quartz.CGEventKeyboardSetUnicodeString(ev_down, u16_len, part)
            Quartz.CGEventKeyboardSetUnicodeString(ev_up, u16_len, part)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
            time.sleep(0.01)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
            time.sleep(0.02)
        time.sleep(0.08)
        return True, "cgevent_unicode"
    except Exception as exc:
        return False, f"Quartz Unicode 输入失败: {exc}"


def _activate_macos_target_window(ax_mod: Any, target_pid: Optional[int], el: Any) -> None:
    """激活目标应用并抬升所属窗口，确保焦点离开桌宠悬浮框落入目标控件（不移动物理鼠标）。"""
    pid = target_pid
    if pid is None and el is not None:
        get_pid = getattr(ax_mod, "AXUIElementGetPid", None)
        if get_pid is not None:
            try:
                perr, ep = get_pid(el, None)
                if perr == 0 and ep:
                    pid = int(ep)
            except (ValueError, TypeError, RuntimeError) as _exc:
                logger.debug("[_activate_macos_target_window] 从 AX 元素读取 PID 失败: %s", _exc)
    if pid is not None:
        try:
            # macOS 14+ 推荐协同激活；同时通过 Accessibility AXFrontmost 强制把键盘焦点从桌宠悬浮框切到目标 PID
            app_el = ax_mod.AXUIElementCreateApplication(pid)
            ax_mod.AXUIElementSetAttributeValue(app_el, "AXFrontmost", True)
        except (AttributeError, RuntimeError, OSError) as _exc:
            logger.debug("[_activate_macos_target_window] 设置 AXFrontmost 失败: %s", _exc)
        try:
            from AppKit import (  # type: ignore
                NSApplicationActivateAllWindows,
                NSApplicationActivateIgnoringOtherApps,
                NSRunningApplication,
            )

            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            if app is not None:
                if hasattr(app, "activate"):
                    app.activate()
                app.activateWithOptions_(
                    NSApplicationActivateIgnoringOtherApps | NSApplicationActivateAllWindows
                )
        except (ImportError, AttributeError, RuntimeError, OSError) as _exc:
            logger.debug("[_activate_macos_target_window] NSRunningApplication 激活窗口失败: %s", _exc)
    if el is not None:
        win = _get_ax_attr(ax_mod, el, "AXWindow")
        if win is not None:
            try:
                ax_mod.AXUIElementSetAttributeValue(win, "AXMain", True)
                ax_mod.AXUIElementPerformAction(win, "AXRaise")
            except (AttributeError, RuntimeError, OSError) as _exc:
                logger.debug("[_activate_macos_target_window] 提升目标窗口 AXMain/AXRaise 失败: %s", _exc)


def _find_macos_ax_element_by_label(root: Any, label: str, *, max_depth: int = 6, max_nodes: int = 240) -> Any:
    """在绑定应用的 Accessibility 控件树中按标题/描述查找控件（用于被部分遮挡时的后台定位）。"""
    want = (label or "").strip().lower()
    if not want or root is None:
        return None
    try:
        from ApplicationServices import AXUIElementCopyAttributeValue  # type: ignore
    except Exception:
        return None

    queue: list[tuple[Any, int]] = [(root, 0)]
    visited = 0
    while queue and visited < max_nodes:
        el, depth = queue.pop(0)
        visited += 1
        for attr in ("AXTitle", "AXDescription", "AXHelp"):
            err, val = AXUIElementCopyAttributeValue(el, attr, None)
            if err == 0 and isinstance(val, str) and want in val.lower():
                return el
        if depth >= max_depth:
            continue
        err, children = AXUIElementCopyAttributeValue(el, "AXChildren", None)
        if err == 0 and children:
            for ch in children:
                queue.append((ch, depth + 1))
    return None


def _find_pressable_macos_ax_element(
    el: Any,
    *,
    target_pid: Optional[int] = None,
    max_hops: int = 6,
) -> Tuple[Any, str]:
    """从命中控件向上遍历 AXParent，寻找真正支持点击动作（AXPress/AXConfirm/AXPick/AXShowMenu）的祖先控件。

    常见场景：AXUIElementCopyElementAtPosition 命中按钮内部的 AXStaticText/AXImage 子节点，
    直接对其调 AXPress 会失败，向上找到父级 AXButton/AXLink/AXMenuItem 即可精准无障碍点击。
    """
    if el is None:
        return None, "AXPress"
    try:
        from ApplicationServices import (  # type: ignore
            AXUIElementCopyActionNames,
            AXUIElementCopyAttributeValue,
            AXUIElementGetPid,
        )
    except Exception:
        return el, "AXPress"

    preferred_actions = ("AXPress", "AXConfirm", "AXPick", "AXShowMenu", "AXOpen", "AXSelect")
    cur = el
    for _ in range(max_hops + 1):
        if cur is None:
            break
        if target_pid is not None:
            try:
                pid_err, cur_pid = AXUIElementGetPid(cur, None)
                if pid_err != 0 or int(cur_pid) != target_pid:
                    break
            except Exception:
                break
        try:
            err, names = AXUIElementCopyActionNames(cur, None)
            if err == 0 and names:
                name_list = [str(n) for n in names]
                for act in preferred_actions:
                    if act in name_list:
                        return cur, act
        except (TypeError, ValueError, RuntimeError) as _exc:
            logger.debug("[_find_pressable_macos_ax_element] 读取 AXActionNames 失败: %s", _exc)
        try:
            p_err, parent = AXUIElementCopyAttributeValue(cur, "AXParent", None)
            if p_err != 0 or parent is None:
                break
            cur = parent
        except Exception:
            break
    return el, "AXPress"


def _find_macos_window_for_point(
    x: float,
    y: float,
    *,
    target_pid: Optional[int] = None,
    allow_cross_app: bool = False,
) -> Optional[Tuple[int, int, float, float, float, float]]:
    """按 Quartz Z 序查找坐标 (x, y) 下最顶层可见窗口；返回 (pid, window_number, bx, by, bw, bh)。"""
    try:
        import Quartz  # type: ignore

        wins = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        ) or []
        px, py = float(x), float(y)
        best_non_normal: Optional[Tuple[int, int, float, float, float, float]] = None
        for win in wins:
            pid = int(win.get("kCGWindowOwnerPID") or 0)
            win_num = int(win.get("kCGWindowNumber") or 0)
            if pid <= 0 or win_num <= 0:
                continue
            if (not allow_cross_app) and target_pid is not None and pid != int(target_pid):
                continue
            alpha = float(win.get("kCGWindowAlpha", 1.0) or 0.0)
            layer = int(win.get("kCGWindowLayer", 0) or 0)
            owner = str(win.get("kCGWindowOwnerName") or "").strip().lower()
            wname = str(win.get("kCGWindowName") or "").strip().lower()
            # 跳过桌面小组件(<0)、透明窗、高层覆盖层(>=25，如 Skydive 虚拟光标透明层)
            if alpha <= 0.01 or layer < 0 or layer >= 25:
                continue
            # macOS 程序坞(Dock) 会创建一个 alpha=1.0 的全屏透明 layer=20 占位窗口，必须跳过以免吞掉全部点击与滚轮
            if layer == 20 and (wname == "dock" or owner in ("dock", "程序坞")):
                if target_pid is None or pid != int(target_pid):
                    continue
            # 菜单栏(layer=24)仅在顶部区域生效
            if layer == 24 and py > 36.0:
                continue
            bounds = win.get("kCGWindowBounds") or {}
            bx = float(bounds.get("X", 0.0) or 0.0)
            by = float(bounds.get("Y", 0.0) or 0.0)
            bw = float(bounds.get("Width", 0.0) or 0.0)
            bh = float(bounds.get("Height", 0.0) or 0.0)
            if bw <= 2.0 or bh <= 2.0:
                continue
            if bx <= px <= bx + bw and by <= py <= by + bh:
                cand = (pid, win_num, bx, by, bw, bh)
                if layer == 0:
                    return cand
                if best_non_normal is None:
                    best_non_normal = cand
        return best_non_normal
    except (ImportError, OSError, ValueError, TypeError, AttributeError) as _exc:
        logger.debug("[_find_macos_window_for_point] 查询坐标命中窗口失败: %s", _exc)
    return None


def _post_pid_mouse_event(
    pid: int,
    win_num: int,
    win_bounds: Tuple[float, float, float, float],
    event_type: int,
    x: float,
    y: float,
    *,
    click_state: int = 1,
    pressure: float = 1.0,
) -> bool:
    """进程级事件投递：通过 NSEvent(windowNumber) -> CGEvent -> CGEventPostToPid 发送，绝不移动用户物理鼠标。"""
    try:
        import AppKit  # type: ignore
        import Quartz  # type: ignore

        bx, by, _bw, bh = win_bounds
        # Cocoa NSWindow 局部坐标原点在窗口左下角；scr_h 自动抵消，天然兼容多屏
        loc = AppKit.NSPoint(float(x) - bx, bh - (float(y) - by))
        ns_ev = AppKit.NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
            event_type,
            loc,
            0,
            AppKit.NSProcessInfo.processInfo().systemUptime(),
            int(win_num),
            None,
            0,
            int(click_state),
            float(pressure),
        )
        if ns_ev is None:
            return False
        cg_ev = ns_ev.CGEvent()
        if cg_ev is None:
            return False
        Quartz.CGEventPostToPid(int(pid), cg_ev)
        return True
    except Exception:
        return False


def _post_pid_click(
    x: float,
    y: float,
    *,
    target_pid: Optional[int] = None,
    allow_cross_app: bool = False,
    double: bool = False,
) -> TupleResult:
    """零物理鼠标移动：向坐标下目标窗口 PID 发送真实点击或双击（clickState=1/2）。"""
    win_info = _find_macos_window_for_point(x, y, target_pid=target_pid, allow_cross_app=allow_cross_app)
    if win_info is None:
        return False, f"未在坐标 ({x}, {y}) 找到可投递进程级鼠标事件的可见窗口"
    win_pid, win_num, bx, by, bw, bh = win_info
    bounds = (bx, by, bw, bh)
    try:
        import AppKit  # type: ignore

        down_t = AppKit.NSEventTypeLeftMouseDown
        up_t = AppKit.NSEventTypeLeftMouseUp
    except Exception as exc:
        return False, f"缺少 AppKit NSEvent 支持: {exc}"

    states = (1, 2) if double else (1,)
    for st in states:
        if not _post_pid_mouse_event(win_pid, win_num, bounds, down_t, x, y, click_state=st, pressure=1.0):
            return False, "构造/投递进程级 leftMouseDown 失败"
        time.sleep(0.025)
        if not _post_pid_mouse_event(win_pid, win_num, bounds, up_t, x, y, click_state=st, pressure=0.0):
            return False, "构造/投递进程级 leftMouseUp 失败"
        if double and st == 1:
            time.sleep(0.03)
    label = "双击" if double else "点击"
    return True, f"macOS 进程级 CGEventPostToPid {label}成功（pid={win_pid}, win={win_num}，零物理鼠标移动）"


def _post_pid_drag(
    x: float,
    y: float,
    end_x: float,
    end_y: float,
    *,
    target_pid: Optional[int] = None,
    allow_cross_app: bool = False,
    steps: int = 6,
) -> TupleResult:
    """零物理鼠标移动：向起点坐标所属窗口 PID 发送平滑 drag 事件序列。"""
    win_info = _find_macos_window_for_point(x, y, target_pid=target_pid, allow_cross_app=allow_cross_app)
    if win_info is None:
        return False, f"未在起点 ({x}, {y}) 找到可投递拖拽事件的可见窗口"
    win_pid, win_num, bx, by, bw, bh = win_info
    bounds = (bx, by, bw, bh)
    try:
        import AppKit  # type: ignore

        down_t = AppKit.NSEventTypeLeftMouseDown
        drag_t = AppKit.NSEventTypeLeftMouseDragged
        up_t = AppKit.NSEventTypeLeftMouseUp
    except Exception as exc:
        return False, f"缺少 AppKit NSEvent 支持: {exc}"

    if not _post_pid_mouse_event(win_pid, win_num, bounds, down_t, x, y, click_state=1, pressure=1.0):
        return False, "投递拖拽起点 mouseDown 失败"
    n_steps = max(2, int(steps))
    for i in range(1, n_steps + 1):
        t = i / float(n_steps)
        cx = float(x) + (float(end_x) - float(x)) * t
        cy = float(y) + (float(end_y) - float(y)) * t
        time.sleep(0.016)
        _post_pid_mouse_event(win_pid, win_num, bounds, drag_t, cx, cy, click_state=1, pressure=1.0)
    time.sleep(0.016)
    if not _post_pid_mouse_event(win_pid, win_num, bounds, up_t, end_x, end_y, click_state=1, pressure=0.0):
        return False, "投递拖拽终点 mouseUp 失败"
    return True, f"macOS 进程级 CGEventPostToPid 拖拽成功（pid={win_pid}, win={win_num}，零物理鼠标移动）"


def _post_pid_scroll(
    x: float,
    y: float,
    clicks: int,
    *,
    target_pid: Optional[int] = None,
    allow_cross_app: bool = False,
) -> TupleResult:
    """零物理鼠标移动：向坐标所属窗口 PID 发送像素级平滑滚轮事件（兼容 Chrome/QtWebEngine/Electron/微信）。"""
    win_info = _find_macos_window_for_point(x, y, target_pid=target_pid, allow_cross_app=allow_cross_app)
    if win_info is None:
        return False, f"未在坐标 ({x}, {y}) 找到可投递滚轮事件的可见窗口"
    win_pid = win_info[0]
    try:
        import Quartz  # type: ignore

        clamped = max(-20, min(20, int(clicks or -3)))
        if clamped == 0:
            return True, "滚动量为 0，跳过"
        total_px = clamped * 45  # 正数向上，负数向下
        parts = 3
        base_step = int(total_px / parts)
        remainder = total_px - base_step * parts
        for i in range(parts):
            dy = base_step + (remainder if i == parts - 1 else 0)
            if dy == 0:
                continue
            ev = Quartz.CGEventCreateScrollWheelEvent2(
                None,
                Quartz.kCGScrollEventUnitPixel,
                1,
                int(dy),
                0,
                0,
            )
            if ev is None:
                return False, "创建 CGEvent 滚轮事件失败（请检查辅助功能权限）"
            if hasattr(Quartz, "kCGScrollWheelEventIsContinuous"):
                Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGScrollWheelEventIsContinuous, 1)
            Quartz.CGEventSetLocation(ev, (float(x), float(y)))
            Quartz.CGEventPostToPid(int(win_pid), ev)
            if i < parts - 1:
                time.sleep(0.015)
        return True, f"macOS 进程级 CGEventPostToPid 滚轮滑动成功（dy={total_px}px, pid={win_pid}，零物理鼠标移动）"
    except Exception as exc:
        return False, f"进程级滚轮事件发送失败: {exc}"


def _focus_macos_app_via_ax(app_name: str) -> TupleResult:
    """无障碍切应用：优先 `open -a`（过滤 Helper/XPC 辅助进程，可唤醒窗口被关掉的微信等应用），绝不移动物理鼠标。"""
    want = (app_name or "").strip()
    if not want:
        return False, "缺少要切换的应用名称"
    matched_name = ""
    matched_app = None
    best_score = -1
    try:
        from AppKit import NSWorkspace  # type: ignore

        want_low = want.lower()
        for app in NSWorkspace.sharedWorkspace().runningApplications():
            name = str(app.localizedName() or "")
            bundle = str(app.bundleIdentifier() or "")
            nl, bl = name.lower(), bundle.lower()
            if not (want_low == nl or want_low in nl or (bl and want_low in bl)):
                continue
            # 降权 Helper / XPC / 自动填充等辅助进程，优先命中真正的主应用
            score = 10
            if want_low == nl:
                score += 20
            if any(tok in nl or tok in bl for tok in ("helper", "renderer", "xpc", "自动填充", "service")):
                score -= 15
            if score > best_score:
                best_score = score
                matched_name = name
                matched_app = app
    except (ImportError, AttributeError, RuntimeError) as _exc:
        logger.debug("[_focus_macos_app_via_ax] 枚举运行中应用失败: %s", _exc)
    # macOS 14+ 中 NSRunningApplication.activate 无法重新打开已关闭主窗口的应用（如微信），open -a 可直接拉起主窗
    try:
        import subprocess

        open_target = matched_name or want
        proc = subprocess.run(
            ["open", "-a", open_target],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode == 0:
            return True, f"macOS 已打开并激活应用 {open_target}（未移动物理鼠标）"
    except (OSError, subprocess.SubprocessError) as _exc:
        logger.debug("[_focus_macos_app_via_ax] open -a 拉起应用失败，回退 AX 激活: %s", _exc)
    if matched_app is not None:
        try:
            from AppKit import NSApplicationActivateAllWindows, NSApplicationActivateIgnoringOtherApps  # type: ignore

            if hasattr(matched_app, "activate"):
                matched_app.activate()
            ok = bool(
                matched_app.activateWithOptions_(
                    NSApplicationActivateIgnoringOtherApps | NSApplicationActivateAllWindows
                )
            )
            if ok:
                return True, f"macOS 无障碍已切换到应用 {matched_name or want}（未移动物理鼠标）"
        except (ImportError, AttributeError, RuntimeError) as _exc:
            logger.debug("[_focus_macos_app_via_ax] activateWithOptions_ 激活应用失败: %s", _exc)
    return False, f"未能切换到应用 {want}"


class AccessibilityExecutor:
    """跨平台后台 UI 控件执行器（支持目标应用绑定校验 + 零物理鼠标位移）。"""

    def __init__(
        self,
        *,
        platform_override: Optional[str] = None,
        macos_backend: Optional[Callable[[str, Dict[str, Any]], TupleResult]] = None,
        windows_backend: Optional[Callable[[str, Dict[str, Any]], TupleResult]] = None,
    ):
        self._platform = platform_override or sys.platform
        self._macos_backend = macos_backend
        self._windows_backend = windows_backend

    def is_available(self) -> bool:
        if self._platform == "darwin":
            if self._macos_backend is not None:
                return True
            try:
                import ApplicationServices  # noqa: F401
                return True
            except Exception:
                return False
        if self._platform == "win32":
            if self._windows_backend is not None:
                return True
            try:
                import uiautomation  # noqa: F401
                return True
            except Exception:
                return False
        return False

    @staticmethod
    def _enable_ax_tree(ax_set_attr: Any, app_el: Any) -> None:
        """唤醒 Chromium / QtWebEngine / Electron 的内部 DOM 无障碍树。"""
        for attr in ("AXEnhancedUserInterface", "AXManualAccessibility"):
            try:
                ax_set_attr(app_el, attr, True)
            except (RuntimeError, OSError, AttributeError) as _exc:
                logger.debug("[_enable_ax_tree] 开启无障碍树属性 %s 跳过: %s", attr, _exc)

    @staticmethod
    def _macos_ax_resolve_hit_pid(ax_get_pid: Any, node: Any, target_pid: Optional[int]) -> Optional[int]:
        if node is None:
            return target_pid
        try:
            p_err, ep = ax_get_pid(node, None)
            if p_err == 0 and ep:
                return int(ep)
        except (ValueError, TypeError, RuntimeError) as _exc:
            logger.debug("[_macos_ax_resolve_hit_pid] 读取命中节点 PID 失败: %s", _exc)
        return target_pid

    def _macos_ax_locate_element(
        self,
        ax_mod: Any,
        ax_fns: Dict[str, Any],
        *,
        target_app: str,
        target_pid: Optional[int],
        target_label: str,
        allow_cross_app: bool,
        x: Optional[float],
        y: Optional[float],
    ) -> tuple[Any, Optional[str]]:
        if target_app and target_pid is None and not allow_cross_app:
            return None, f"未找到正在运行的目标应用: {target_app}"

        create_sys = ax_fns["create_system_wide"]
        create_app = ax_fns["create_app"]
        copy_at_pos = ax_fns["copy_at_pos"]
        get_pid = ax_fns["get_pid"]
        set_attr = ax_fns["set_attr"]

        el = None
        if x is not None and y is not None:
            prefer_system = allow_cross_app and float(y) <= 36.0
            if prefer_system:
                s_err, s_found = copy_at_pos(create_sys(), float(x), float(y), None)
                if s_err == 0 and s_found is not None:
                    el = _drill_down_ax_element_at_point(ax_mod, s_found, float(x), float(y))

            if el is None and target_pid is not None:
                root = create_app(target_pid)
                self._enable_ax_tree(set_attr, root)
                err, found = copy_at_pos(root, float(x), float(y), None)
                if err == 0 and found is not None:
                    pid_err, el_pid = get_pid(found, None)
                    if pid_err == 0 and int(el_pid) == target_pid:
                        el = _drill_down_ax_element_at_point(ax_mod, found, float(x), float(y))

            if el is None and (allow_cross_app or target_pid is None):
                s_err, s_found = copy_at_pos(create_sys(), float(x), float(y), None)
                if s_err == 0 and s_found is not None:
                    if target_pid is not None and not allow_cross_app:
                        pid_err, el_pid = get_pid(s_found, None)
                        if pid_err != 0 or int(el_pid) != target_pid:
                            s_found = None
                    if s_found is not None:
                        el = _drill_down_ax_element_at_point(ax_mod, s_found, float(x), float(y))

        if el is None and target_pid is not None and target_label:
            app_el = create_app(target_pid)
            self._enable_ax_tree(set_attr, app_el)
            el = _find_macos_ax_element_by_label(app_el, target_label)

        if el is None:
            return None, f"坐标 ({x}, {y}) 未找到属于目标应用（{target_app or '当前'}）的可访问性控件"
        return el, None

    def _macos_ax_click(
        self,
        ax_mod: Any,
        ax_fns: Dict[str, Any],
        action: str,
        params: Dict[str, Any],
        *,
        target_app: str,
        target_pid: Optional[int],
        allow_cross_app: bool,
        locate: Callable[[Optional[float], Optional[float]], tuple[Any, Optional[str]]],
    ) -> TupleResult:
        px, py = params.get("x"), params.get("y")
        if target_app and target_pid is None and not allow_cross_app:
            return False, f"未找到正在运行的目标应用: {target_app}"
        if action == "double" and px is not None and py is not None:
            d_ok, d_msg = _post_pid_click(
                float(px), float(py), target_pid=target_pid, allow_cross_app=allow_cross_app, double=True,
            )
            if d_ok:
                return True, d_msg
        el, err_msg = locate(px, py)
        if el is None:
            if px is not None and py is not None and (allow_cross_app or target_pid is not None):
                c_ok, c_msg = _post_pid_click(
                    float(px), float(py), target_pid=target_pid, allow_cross_app=allow_cross_app,
                    double=(action == "double"),
                )
                if c_ok:
                    return True, c_msg
            return False, err_msg or "未定位到目标控件"

        set_attr = ax_fns["set_attr"]
        perform = ax_fns["perform"]
        hit_pid = self._macos_ax_resolve_hit_pid(ax_fns["get_pid"], el, target_pid)
        hit_scope = "system_cross_app" if (hit_pid and target_pid and hit_pid != target_pid) else (target_app or "auto")
        if not (hit_pid and target_pid and hit_pid != target_pid):
            _activate_macos_target_window(ax_mod, hit_pid, el)
        editable_el = _find_editable_ancestor(ax_mod, el)
        if editable_el is not None:
            _activate_macos_target_window(ax_mod, hit_pid, editable_el)
            focus_res = set_attr(editable_el, "AXFocused", True)
            press_res = perform(editable_el, "AXPress")
            if focus_res == 0 or press_res == 0:
                time.sleep(0.06)
                return True, f"macOS AXUIElement 无障碍已聚焦输入框（目标: {hit_scope}，pid={hit_pid}，未移动物理鼠标）"
        press_el, ax_act = _find_pressable_macos_ax_element(el, target_pid=hit_pid)
        res = perform(press_el or el, ax_act)
        if res != 0 and press_el is not el:
            res = perform(el, "AXPress")
        if res != 0:
            if px is not None and py is not None:
                c_ok, c_msg = _post_pid_click(
                    float(px), float(py), target_pid=hit_pid or target_pid,
                    allow_cross_app=allow_cross_app, double=(action == "double"),
                )
                if c_ok:
                    return True, c_msg
            if set_attr(press_el or el, "AXFocused", True) == 0:
                return True, f"macOS AXUIElement 无障碍已聚焦控件（目标: {hit_scope}，pid={hit_pid}，未移动物理鼠标）"
            return False, f"{ax_act} 执行失败 (err={res})，该控件可能未暴露 macOS 无障碍动作"
        if action == "double":
            perform(press_el or el, ax_act)
        return True, f"macOS AXUIElement 无障碍点击成功（{ax_act}，目标: {hit_scope}，pid={hit_pid}，未移动物理鼠标）"

    def _macos_ax_type(
        self,
        ax_mod: Any,
        ax_fns: Dict[str, Any],
        params: Dict[str, Any],
        *,
        target_app: str,
        target_pid: Optional[int],
        locate: Callable[[Optional[float], Optional[float]], tuple[Any, Optional[str]]],
    ) -> TupleResult:
        text = str(params.get("text") or "")
        copy_attr = ax_fns["copy_attr"]
        set_attr = ax_fns["set_attr"]
        el = None
        err_msg = None
        if params.get("x") is not None and params.get("y") is not None:
            el, err_msg = locate(params.get("x"), params.get("y"))
            if el is not None:
                ed = _find_editable_ancestor(ax_mod, el)
                if ed is not None:
                    el = ed
        else:
            if target_app and target_pid is None:
                return False, f"未找到正在运行的目标应用: {target_app}"
            if copy_attr is None:
                return False, "当前 ApplicationServices 缺少 AXUIElementCopyAttributeValue，无法读取聚焦控件"
            root = ax_fns["create_app"](target_pid) if target_pid is not None else ax_fns["create_system_wide"]()
            if target_pid is not None:
                self._enable_ax_tree(set_attr, root)
            f_err, focused = copy_attr(root, "AXFocusedUIElement", None)
            if f_err == 0 and focused is not None:
                el = focused
                f_role = str(_get_ax_attr(ax_mod, el, "AXRole") or "")
                if f_role and f_role not in _EDITABLE_AX_ROLES:
                    time.sleep(0.08)
                    f_err2, focused2 = copy_attr(root, "AXFocusedUIElement", None)
                    if f_err2 == 0 and focused2 is not None:
                        el = focused2
            else:
                err_msg = "未找到已聚焦的无障碍输入框，请先点击输入框或提供坐标"
        if el is None:
            return False, err_msg or "无障碍输入需要目标控件坐标、标签或聚焦输入框"
        _activate_macos_target_window(ax_mod, target_pid, el)
        set_attr(el, "AXFocused", True)
        time.sleep(0.06)

        before_ok, before_val = _read_ax_str_attr(ax_mod, el, "AXValue")
        in_webview = _has_ax_web_ancestor(ax_mod, el)
        has_non_ascii = any(ord(ch) > 127 for ch in text)

        def _poll_ax_verified() -> bool:
            for _ in range(3):
                ok_r, after_val = _read_ax_str_attr(ax_mod, el, "AXValue")
                if ok_r and _ax_value_reflects_text(before_val, after_val, text):
                    return True
                time.sleep(0.05)
            return False

        def _try_ax_write() -> Tuple[bool, str]:
            res = set_attr(el, "AXValue", text)
            if res != 0:
                res = set_attr(el, "AXSelectedText", text)
            if res != 0:
                return False, f"ax_err={res}"
            if before_ok:
                if _poll_ax_verified():
                    return True, "macOS AXUIElement 无障碍文本写入成功（已回读校验生效，未移动物理鼠标）"
                return False, "AXValue 返回成功但回读无变化（控件可能忽略 AX 写入）"
            return True, "macOS AXUIElement 无障碍文本写入成功（未移动物理鼠标）"

        def _try_paste() -> Tuple[bool, str]:
            p_ok, p_msg = _paste_text_via_clipboard_cmd_v(text)
            if not p_ok:
                return False, p_msg
            if before_ok:
                if _poll_ax_verified():
                    return True, "macOS 无障碍聚焦 + Cmd+V 粘贴输入成功（已回读校验生效，未移动物理鼠标）"
                return False, "Cmd+V 已发送但回读 AXValue 无变化"
            return True, "macOS 无障碍聚焦 + Cmd+V 粘贴输入已发送（未移动物理鼠标）"

        def _try_unicode_event() -> Tuple[bool, str]:
            u_ok, u_msg = _type_unicode_via_cgevent(text)
            if not u_ok:
                return False, u_msg
            if before_ok:
                if _poll_ax_verified():
                    return True, "macOS 无障碍聚焦 + Quartz Unicode 输入成功（已回读校验生效，未移动物理鼠标）"
                return False, "Quartz Unicode 事件已发送但回读 AXValue 无变化"
            return True, "macOS 无障碍聚焦 + Quartz Unicode 输入已发送（未移动物理鼠标）"

        attempts = (
            (_try_paste, _try_unicode_event, _try_ax_write)
            if (in_webview or has_non_ascii)
            else (_try_ax_write, _try_paste, _try_unicode_event)
        )
        fail_reasons = []
        for fn in attempts:
            ok_step, msg_step = fn()
            if ok_step:
                return True, msg_step
            fail_reasons.append(msg_step)

        if text.isascii():
            try:
                from infra.tool_manager.tool_registry import ToolRegistry
                from modules.output_system.input_controller import input_controller
                if ToolRegistry.is_tool_enabled("keyboard_type"):
                    st = input_controller.get_status()
                    if not st.get("paused") and st.get("controller_available") and input_controller.typewrite(text):
                        if (not before_ok) or _poll_ax_verified():
                            return True, "macOS 无障碍已聚焦控件并通过 ASCII 键盘输入成功（未移动物理鼠标）"
                        fail_reasons.append("ASCII 键盘输入后回读 AXValue 无变化")
            except (OSError, RuntimeError, AttributeError) as _exc:
                logger.warning("[_macos_ax_type] ASCII 键盘输入回退失败: %s", _exc)

        return False, f"macOS 无障碍文本输入未生效（{'; '.join(fail_reasons[:3])}）"

    @staticmethod
    def _macos_ax_scroll(
        ax_fns: Dict[str, Any],
        params: Dict[str, Any],
        *,
        target_app: str,
        target_pid: Optional[int],
        allow_cross_app: bool,
        locate: Callable[[Optional[float], Optional[float]], tuple[Any, Optional[str]]],
    ) -> TupleResult:
        clicks = int(params.get("clicks", -3) or -3)
        sx, sy = params.get("x"), params.get("y")
        if target_app and target_pid is None and not allow_cross_app:
            return False, f"未找到正在运行的目标应用: {target_app}"
        copy_attr = ax_fns["copy_attr"]
        set_attr = ax_fns["set_attr"]
        if copy_attr is not None:
            el, _err_msg = locate(sx, sy)
            if el is not None:
                cur = el
                for _ in range(10):
                    if cur is None:
                        break
                    r_err, role = copy_attr(cur, "AXRole", None)
                    if r_err == 0 and str(role or "") == "AXScrollArea":
                        sb_err, vbar = copy_attr(cur, "AXVerticalScrollBar", None)
                        if sb_err == 0 and vbar is not None:
                            v_err, val = copy_attr(vbar, "AXValue", None)
                            if v_err == 0 and isinstance(val, (int, float)):
                                delta = -0.12 * (clicks / 3.0)
                                new_val = max(0.0, min(1.0, float(val) + delta))
                                if set_attr(vbar, "AXValue", new_val) == 0:
                                    return True, f"macOS AXScrollArea 无障碍滚动成功（进度 {new_val:.0%}，未移动物理鼠标）"
                        break
                    p_err, parent = copy_attr(cur, "AXParent", None)
                    if p_err != 0 or parent is None:
                        break
                    cur = parent
        if sx is not None and sy is not None and (allow_cross_app or target_pid is not None):
            return _post_pid_scroll(
                float(sx), float(sy), clicks, target_pid=target_pid, allow_cross_app=allow_cross_app,
            )
        if copy_attr is None:
            return False, "当前 ApplicationServices 缺少 AXUIElementCopyAttributeValue，无法执行无障碍滚动"
        return False, "坐标处未找到支持无障碍滚动的 AXScrollArea 控件"

    @staticmethod
    def _macos_ax_press_or_hotkey(action: str, params: Dict[str, Any]) -> TupleResult:
        from infra.tool_manager.tool_registry import ToolRegistry
        from modules.output_system.input_controller import input_controller

        if action == "press":
            key = str(params.get("key") or "").strip().lower()
            if not key:
                return False, "缺少要按下的键名"
            if not ToolRegistry.is_tool_enabled("keyboard_press"):
                return False, "keyboard_press 工具已停用"
            status = input_controller.get_status()
            if status.get("paused") or not status.get("controller_available"):
                return False, "键盘控制不可用，请检查暂停状态与输入控制器"
            if not input_controller.press(key):
                return False, f"macOS 无障碍模式按键 {key} 执行失败"
            return True, f"macOS 无障碍模式已发送按键 {key}（未移动物理鼠标）"

        from modules.desktop_pet.skydive_runtime.planner import SAFE_HOTKEYS
        raw_keys = params.get("keys")
        if not isinstance(raw_keys, (list, tuple)) or not raw_keys:
            return False, "缺少快捷键参数"
        norm_keys = tuple(str(k).strip().lower() for k in raw_keys if str(k).strip())
        if norm_keys not in SAFE_HOTKEYS:
            return False, f"快捷键 {'+'.join(norm_keys)} 不在安全白名单内，已拒绝"
        if not ToolRegistry.is_tool_enabled("keyboard_press"):
            return False, "keyboard_press 工具已停用"
        status = input_controller.get_status()
        if status.get("paused") or not status.get("controller_available"):
            return False, "键盘控制不可用，请检查暂停状态与输入控制器"
        if not input_controller.hotkey(*norm_keys):
            return False, f"macOS 无障碍模式快捷键 {'+'.join(norm_keys)} 执行失败"
        return True, f"macOS 无障碍模式已发送快捷键 {'+'.join(norm_keys)}（未移动物理鼠标）"

    def _run_macos_ax(self, action: str, params: Dict[str, Any]) -> TupleResult:
        if self._macos_backend is not None:
            return self._macos_backend(action, params)
        if action == "focus_app":
            return _focus_macos_app_via_ax(str(params.get("app") or ""))
        if action == "move":
            return True, "模拟虚拟光标已移动到目标位置（macOS 无障碍模式，未移动物理鼠标）"
        try:
            import ApplicationServices as _ax  # type: ignore
            from ApplicationServices import (  # type: ignore
                AXIsProcessTrusted,
                AXUIElementCopyElementAtPosition,
                AXUIElementCreateApplication,
                AXUIElementCreateSystemWide,
                AXUIElementGetPid,
                AXUIElementPerformAction,
                AXUIElementSetAttributeValue,
            )
            if not AXIsProcessTrusted():
                return False, "缺少 macOS 辅助功能权限（AXIsProcessTrusted=False）"

            ax_fns = {
                "copy_attr": getattr(_ax, "AXUIElementCopyAttributeValue", None),
                "copy_at_pos": AXUIElementCopyElementAtPosition,
                "create_app": AXUIElementCreateApplication,
                "create_system_wide": AXUIElementCreateSystemWide,
                "get_pid": AXUIElementGetPid,
                "perform": AXUIElementPerformAction,
                "set_attr": AXUIElementSetAttributeValue,
            }

            target_app = str(params.get("_target_app") or "").strip()
            target_title = str(params.get("_target_title") or "").strip()
            target_label = str(params.get("target_label") or "").strip()
            allow_cross_app = bool(params.get("_allow_cross_app"))
            pt_hint = (
                (float(params["x"]), float(params["y"]))
                if params.get("x") is not None and params.get("y") is not None
                else None
            )
            if target_app:
                try:
                    target_pid = _resolve_macos_target_pid(target_app, target_title=target_title, point=pt_hint)
                except TypeError:
                    target_pid = _resolve_macos_target_pid(target_app)
            else:
                target_pid = None

            def _locate(x: Optional[float], y: Optional[float]) -> tuple[Any, Optional[str]]:
                return self._macos_ax_locate_element(
                    _ax, ax_fns,
                    target_app=target_app, target_pid=target_pid, target_label=target_label,
                    allow_cross_app=allow_cross_app, x=x, y=y,
                )

            if action in ("click", "double"):
                return self._macos_ax_click(
                    _ax, ax_fns, action, params,
                    target_app=target_app, target_pid=target_pid,
                    allow_cross_app=allow_cross_app, locate=_locate,
                )
            if action == "type":
                return self._macos_ax_type(
                    _ax, ax_fns, params,
                    target_app=target_app, target_pid=target_pid, locate=_locate,
                )
            if action == "scroll":
                return self._macos_ax_scroll(
                    ax_fns, params,
                    target_app=target_app, target_pid=target_pid,
                    allow_cross_app=allow_cross_app, locate=_locate,
                )
            if action == "drag":
                sx, sy = params.get("x"), params.get("y")
                ex, ey = params.get("end_x"), params.get("end_y")
                if None in (sx, sy, ex, ey):
                    return False, "拖拽缺少起点或终点坐标"
                if target_app and target_pid is None and not allow_cross_app:
                    return False, f"未找到正在运行的目标应用: {target_app}"
                return _post_pid_drag(
                    float(sx), float(sy), float(ex), float(ey),
                    target_pid=target_pid, allow_cross_app=allow_cross_app,
                )
            if action in ("press", "hotkey"):
                return self._macos_ax_press_or_hotkey(action, params)
            return False, f"macOS 无障碍模式暂不支持动作: {action}"
        except Exception as e:
            return False, f"macOS Accessibility 不可用: {e}"

    def _run_windows_uia(self, action: str, params: Dict[str, Any]) -> TupleResult:
        if self._windows_backend is not None:
            return self._windows_backend(action, params)
        try:
            import contextlib
            import uiautomation as auto  # type: ignore

            # Windows UIA 在 asyncio.to_thread 工作线程必须初始化 COM 单元
            init_ctx = (
                auto.UIAutomationInitializerInThread()
                if hasattr(auto, "UIAutomationInitializerInThread")
                else contextlib.nullcontext()
            )
            with init_ctx:
                target_app = str(params.get("_target_app") or "").strip().lower()
                target_title = str(params.get("_target_title") or "").strip().lower()
                x, y = int(params.get("x", 0)), int(params.get("y", 0))
                ctrl = auto.ControlFromPoint(x, y)
                if ctrl is None:
                    return False, f"Windows UIA 坐标 ({x}, {y}) 未定位到控件"

                # P1-10：校验命中控件所属顶层窗口标题或进程名与目标应用一致，避免误操作遮挡窗口
                if target_app or target_title:
                    top = ctrl.GetTopLevelControl()
                    top_name = str(getattr(top, "Name", "") or "").lower()
                    proc_name = ""
                    try:
                        pid = int(getattr(ctrl, "ProcessId", 0) or 0)
                        if pid > 0:
                            import psutil  # type: ignore

                            proc_name = (psutil.Process(pid).name() or "").lower()
                    except (ImportError, OSError, ValueError, RuntimeError) as _exc:
                        logger.debug("[_run_windows_uia] 查询窗口进程名失败: %s", _exc)
                    matched = False
                    if target_app and (target_app in top_name or (proc_name and target_app in proc_name)):
                        matched = True
                    if target_title and target_title in top_name:
                        matched = True
                    if not matched:
                        return False, f"Windows UIA 坐标处控件属于「{top_name or proc_name or '未知'}」，与目标不匹配，已拒绝"

                if action in ("click", "double"):
                    inv = ctrl.GetInvokePattern()
                    if inv is None:
                        return False, "控件不支持 InvokePattern"
                    inv.Invoke()
                    if action == "double":
                        inv.Invoke()
                    return True, "Windows UI Automation 后台点击成功（未移动物理鼠标）"
                if action == "type":
                    val = ctrl.GetValuePattern()
                    if val is None:
                        return False, "控件不支持 ValuePattern"
                    val.SetValue(str(params.get("text") or ""))
                    return True, "Windows UI Automation 后台输入成功"
                return False, f"Windows UIA 暂不支持动作: {action}"
        except Exception as e:
            return False, f"Windows UI Automation 不可用: {e}"

    async def execute(self, item: ScheduledAction) -> ExecutionResult:
        params = dict(item.params)
        target_window: Optional[Tuple[Optional[str], Optional[str]]] = item.metadata.get("target_window")
        target_app = ""
        target_title = ""
        if target_window:
            if len(target_window) >= 1 and target_window[0]:
                target_app = str(target_window[0])
            if len(target_window) >= 2 and target_window[1]:
                target_title = str(target_window[1])
        elif item.window:
            target_app = str(item.window)
        if target_app:
            params["_target_app"] = target_app
        if target_title:
            params["_target_title"] = target_title
        if item.metadata.get("allow_cross_app") is True:
            params["_allow_cross_app"] = True

        if self._platform == "darwin":
            ok, msg = await asyncio.to_thread(self._run_macos_ax, item.action, params)
            executor_name = "accessibility_macos"
        elif self._platform == "win32":
            ok, msg = await asyncio.to_thread(self._run_windows_uia, item.action, params)
            executor_name = "accessibility_win32"
        else:
            ok, msg = False, f"当前平台 ({self._platform}) 暂未配置原生无障碍后台驱动"
            executor_name = "accessibility_none"

        return ExecutionResult(
            ok=ok,
            status="executed" if ok else "failed",
            executor=executor_name,
            message=msg,
            data={
                "fallback_needed": not ok,
                "moved_physical_mouse": False,
                "target_app": target_app,
            },
        )
