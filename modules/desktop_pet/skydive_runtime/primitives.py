"""Skydive 底层动作原语、帧校验、截屏与键鼠执行。

从已退役的 v1 `skydive.py` 抽离出纯底层原语，供 `skydive_runtime` 的
`PhysicalExecutor`、`VisionStream` 与 `Planner` 统一复用。
"""
from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import dataclass
from typing import Annotated, Any, Callable, List, Literal, Optional, Tuple, Union

from PIL import Image, ImageChops, ImageStat
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from modules.desktop_pet.skydive_runtime.access import DiveError
from utils.logger import setup_logger

logger = setup_logger("skydive_primitives")

SAFE_KEYS = frozenset({
    "enter", "return", "tab", "escape", "esc", "space",
    "backspace", "delete", "up", "down", "left", "right",
    "home", "end", "pageup", "pagedown",
})


class Pointer(BaseModel):
    model_config = ConfigDict(extra="ignore")
    action: Literal["click", "double", "move"]
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    reason: str = ""


class Scroll(BaseModel):
    model_config = ConfigDict(extra="ignore")
    action: Literal["scroll"]
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    clicks: int = Field(ge=-20, le=20)
    reason: str = ""


class Drag(BaseModel):
    model_config = ConfigDict(extra="ignore")
    action: Literal["drag"]
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    end_x: int = Field(ge=0)
    end_y: int = Field(ge=0)
    reason: str = ""


class Type(BaseModel):
    model_config = ConfigDict(extra="ignore")
    action: Literal["type"]
    text: str = Field(min_length=1, max_length=2000)
    x: Optional[int] = Field(default=None, ge=0)
    y: Optional[int] = Field(default=None, ge=0)
    reason: str = ""


class Press(BaseModel):
    model_config = ConfigDict(extra="ignore")
    action: Literal["press"]
    key: str = Field(min_length=1, max_length=32)
    reason: str = ""


class Stop(BaseModel):
    model_config = ConfigDict(extra="ignore")
    action: Literal["done", "ask"]
    reason: str = ""


Decision = Annotated[
    Union[Pointer, Scroll, Drag, Type, Press, Stop],
    Field(discriminator="action"),
]
_DECISION: TypeAdapter[Decision] = TypeAdapter(Decision)


@dataclass(frozen=True)
class Frame:
    image: Image.Image
    window: Tuple[Optional[str], ...]

    @property
    def size(self) -> Tuple[int, int]:
        return self.image.size

    def matches(
        self,
        other: "Frame",
        decision: Optional[Decision] = None,
        *,
        mask_point: Optional[Tuple[int, int]] = None,
        mask_radius: int = 32,
        threshold: float = 18.0,
    ) -> bool:
        """校验目标点附近画面与前台窗口是否仍与规划帧一致（贴边坐标安全裁剪）。"""
        if self.window[:2] != other.window[:2]:
            return False
        w, h = self.image.size
        ow, oh = other.image.size
        if w <= 0 or h <= 0 or (w, h) != (ow, oh):
            return False
        if mask_point is not None:
            px, py = mask_point
            half = max(1, int(mask_radius))
        elif isinstance(decision, (Pointer, Scroll, Drag)):
            px, py = decision.x, decision.y
            half = max(1, int(mask_radius))
        else:
            return True
        cx = max(0, min(w - 1, int(px)))
        cy = max(0, min(h - 1, int(py)))
        left = max(0, cx - half)
        top = max(0, cy - half)
        right = min(w, cx + half)
        bottom = min(h, cy + half)
        if right <= left:
            right = min(w, left + 1)
        if bottom <= top:
            bottom = min(h, top + 1)
        patch_a = self.image.crop((left, top, right, bottom)).convert("RGB")
        patch_b = other.image.crop((left, top, right, bottom)).convert("RGB")
        diff = ImageChops.difference(patch_a, patch_b)
        mean_diff = sum(ImageStat.Stat(diff).mean) / 3.0
        return mean_diff <= threshold


def parse_decision(raw: str, size: Tuple[int, int]) -> Decision:
    """解析单条 JSON 动作决策并校验坐标范围与安全按键。"""
    cleaned = (raw or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        data = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError, ValueError) as e:
        raise DiveError(f"视觉模型返回的动作 JSON 无法解析: {e}") from e
    try:
        decision = _DECISION.validate_python(data)
    except (ValueError, TypeError, KeyError) as e:
        raise DiveError(f"动作参数不合法: {e}") from e

    w, h = size
    if isinstance(decision, (Pointer, Scroll, Drag)):
        if not (0 <= decision.x < w and 0 <= decision.y < h):
            raise DiveError(f"坐标 ({decision.x}, {decision.y}) 超出画面范围 {w}x{h}")
    if isinstance(decision, Drag):
        if not (0 <= decision.end_x < w and 0 <= decision.end_y < h):
            raise DiveError(f"拖拽终点 ({decision.end_x}, {decision.end_y}) 超出画面范围 {w}x{h}")
    if isinstance(decision, Press):
        if decision.key.strip().lower() not in SAFE_KEYS:
            raise DiveError(f"按键 {decision.key!r} 不在安全白名单内")
    return decision


def _input_permission_hint() -> str:
    if sys.platform == "darwin":
        return "请检查辅助功能权限"
    if sys.platform == "win32":
        return "请检查键鼠控制状态（若目标为管理员权限窗口，请以管理员身份运行本程序）"
    return "请检查桌面输入控制权限"


def _grab_screen_image() -> Image.Image:
    """抓取主屏 RGB 图像；macOS 回落 screencapture，Windows/其他平台回落 mss。"""
    import os
    import subprocess
    import tempfile
    import time
    from pathlib import Path
    from PIL import ImageGrab

    last_exc: Optional[Exception] = None
    if sys.platform == "win32":
        try:
            from modules.desktop_pet.skydive_runtime.coords import ensure_windows_dpi_awareness
            ensure_windows_dpi_awareness()
        except Exception as _exc:
            logger.debug("[_grab_screen_image] Windows DPI 感知设置跳过: %s", _exc)
    for attempt in range(2):
        try:
            return ImageGrab.grab().convert("RGB")
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.12)
    if sys.platform == "darwin":
        tmp_path: Optional[Path] = None
        try:
            fd, raw_path = tempfile.mkstemp(prefix="skydive_cap_", suffix=".png")
            os.close(fd)
            tmp_path = Path(raw_path)
            res = subprocess.run(
                ["screencapture", "-x", "-t", "png", str(tmp_path)],
                capture_output=True,
                timeout=3.0,
            )
            if res.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                with Image.open(tmp_path) as im:
                    return im.convert("RGB").copy()
        except Exception as exc:
            last_exc = exc
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
    else:
        try:
            import mss  # type: ignore

            with mss.mss() as sct:
                mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                raw = sct.grab(mon)
                return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        except Exception as exc:
            last_exc = exc
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("无法获取当前屏幕")


def capture() -> Frame:
    """截取当前主屏与前台窗口身份（抓图前后双检防 TOCTOU），返回 Frame。"""
    from modules.desktop_pet.window_detector import WindowDetector

    detector = WindowDetector()
    win_before: Tuple[Optional[str], ...] = (None, None)
    if detector.is_available():
        try:
            win_before = detector.get_active_window_with_identity()
        except Exception:
            win_before = detector._get_active_window()
    img = _grab_screen_image()
    if detector.is_available():
        try:
            win_after = detector.get_active_window_with_identity()
            if win_before[:2] != win_after[:2]:
                raise DiveError("抓屏期间前台窗口发生切换，已丢弃本帧")
            win_before = win_after
        except DiveError:
            raise
        except Exception as _exc:
            logger.debug("[capture] 抓屏后二次校验前台窗口身份失败: %s", _exc)
    return Frame(image=img, window=win_before)


def _scale_xy(frame: Frame, x: int, y: int, screen_size: Tuple[int, int]) -> Tuple[int, int]:
    fw, fh = frame.size
    sw, sh = screen_size
    if fw <= 0 or fh <= 0 or sw <= 0 or sh <= 0:
        return int(x), int(y)
    return int(round(x * sw / fw)), int(round(y * sh / fh))


AI_EVENT_USER_DATA_TAG = 0x534B5944  # "SKYD"：写入 CGEvent field 42 (kCGEventSourceUserData) 供自发事件识别


def _tag_ai_event(Quartz: Any, ev: Any) -> None:
    if ev is None:
        return
    try:
        Quartz.CGEventSetIntegerValueField(
            ev, Quartz.kCGEventSourceUserData, AI_EVENT_USER_DATA_TAG
        )
    except Exception as _exc:
        logger.debug("[_tag_ai_event] 写入 CGEventSourceUserData 失败: %s", _exc)


def _macos_instant_warp_click(sx: int, sy: int, *, double: bool = False) -> bool:
    """macOS 毫秒级瞬移点击并立刻归位：保存当前物理光标 → 瞬移并短悬停 → 点击 → 立即还原。"""
    try:
        import Quartz  # type: ignore
    except ImportError as _exc:
        logger.debug("[_macos_instant_warp_click] 导入 Quartz 失败: %s", _exc)
        return False

    probe = Quartz.CGEventCreate(None)
    if probe is None:
        return False
    orig = Quartz.CGEventGetLocation(probe)
    orig_pt = (float(orig.x), float(orig.y))
    target_pt = (float(sx), float(sy))

    states = (1, 2) if double else (1,)
    try:
        Quartz.CGWarpMouseCursorPosition(target_pt)
        move_to = Quartz.CGEventCreateMouseEvent(
            None, Quartz.kCGEventMouseMoved, target_pt, Quartz.kCGMouseButtonLeft
        )
        if move_to is not None:
            _tag_ai_event(Quartz, move_to)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, move_to)
        # 给网页/Electron 按钮留出短暂悬停时间，确保 hover/mouseover 状态已激活
        time.sleep(0.005)

        for st in states:
            ev_down = Quartz.CGEventCreateMouseEvent(
                None, Quartz.kCGEventLeftMouseDown, target_pt, Quartz.kCGMouseButtonLeft
            )
            ev_up = Quartz.CGEventCreateMouseEvent(
                None, Quartz.kCGEventLeftMouseUp, target_pt, Quartz.kCGMouseButtonLeft
            )
            if ev_down is None or ev_up is None:
                return False
            Quartz.CGEventSetIntegerValueField(ev_down, Quartz.kCGMouseEventClickState, st)
            Quartz.CGEventSetIntegerValueField(ev_up, Quartz.kCGMouseEventClickState, st)
            _tag_ai_event(Quartz, ev_down)
            _tag_ai_event(Quartz, ev_up)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
            posted_down = True
            time.sleep(0.002)
            try:
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
            except Exception:
                if posted_down:
                    try:
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
                    except Exception as _retry_exc:
                        logger.debug("[_macos_instant_warp_click] 重试释放鼠标左键失败: %s", _retry_exc)
                raise
            if double and st == 1:
                time.sleep(0.005)
        return True
    except Exception as _exc:
        logger.debug("[_macos_instant_warp_click] 瞬移点击失败 (%s, %s): %s", sx, sy, _exc)
        return False
    finally:
        try:
            Quartz.CGWarpMouseCursorPosition(orig_pt)
            Quartz.CGAssociateMouseAndMouseCursorPosition(True)
            move_back = Quartz.CGEventCreateMouseEvent(
                None, Quartz.kCGEventMouseMoved, orig_pt, Quartz.kCGMouseButtonLeft
            )
            if move_back is not None:
                _tag_ai_event(Quartz, move_back)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, move_back)
        except Exception as _restore_exc:
            logger.debug("[_macos_instant_warp_click] 归位物理光标失败: %s", _restore_exc)


def _chunk_utf16_text(text: str, max_units: int = 16) -> List[str]:
    """按 UTF-16 代码单元上限切分文本，避免 Emoji 代理对导致单事件超 20 单元截断。"""
    chunks: List[str] = []
    buf: List[str] = []
    units = 0
    for ch in text:
        u = len(ch.encode("utf-16-le")) // 2
        if buf and units + u > max_units:
            chunks.append("".join(buf))
            buf = [ch]
            units = u
        else:
            buf.append(ch)
            units += u
    if buf:
        chunks.append("".join(buf))
    return chunks


def _macos_type_unicode_text(text: str, *, cancelled: Optional[Callable[[], bool]] = None) -> int:
    """macOS 原生 Quartz Unicode 直输；返回 1=完整成功, 0=零输出失败(可回退粘贴), -1=中途失败/取消(禁回退避免双输)。"""
    try:
        import Quartz  # type: ignore
    except ImportError as _exc:
        logger.debug("[_macos_type_unicode_text] 导入 Quartz 失败，回退剪贴板粘贴: %s", _exc)
        return 0

    src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
    raw = str(text or "")
    if not raw:
        return 1
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    emitted_any = False
    for line_idx, line in enumerate(lines):
        # macOS CGEventKeyboardSetUnicodeString 单事件建议 ≤ 20 个 UTF-16 单元，按 UTF-16 单元切分更稳
        line_chunks = _chunk_utf16_text(line, max_units=16)
        for c_idx, chunk in enumerate(line_chunks):
            if cancelled is not None and cancelled():
                return -1 if emitted_any else 0
            u16_len = len(chunk.encode("utf-16-le")) // 2
            ev_down = Quartz.CGEventCreateKeyboardEvent(src, 0, True)
            ev_up = Quartz.CGEventCreateKeyboardEvent(src, 0, False)
            if ev_down is None or ev_up is None:
                return -1 if emitted_any else 0
            Quartz.CGEventKeyboardSetUnicodeString(ev_down, u16_len, chunk)
            Quartz.CGEventKeyboardSetUnicodeString(ev_up, u16_len, chunk)
            _tag_ai_event(Quartz, ev_down)
            _tag_ai_event(Quartz, ev_up)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
            emitted_any = True
            if c_idx + 1 < len(line_chunks):
                time.sleep(0.005)
        if line_idx < len(lines) - 1:
            if cancelled is not None and cancelled():
                return -1 if emitted_any else 0
            # 使用 Shift+Return 插入换行（避免在聊天/表单输入框里误触发发送提交）
            ev_sd = Quartz.CGEventCreateKeyboardEvent(src, 36, True)
            ev_su = Quartz.CGEventCreateKeyboardEvent(src, 36, False)
            if ev_sd is None or ev_su is None:
                return -1 if emitted_any else 0
            Quartz.CGEventSetFlags(ev_sd, Quartz.kCGEventFlagMaskShift)
            Quartz.CGEventSetFlags(ev_su, 0)
            _tag_ai_event(Quartz, ev_sd)
            _tag_ai_event(Quartz, ev_su)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_sd)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_su)
            emitted_any = True
            time.sleep(0.005)
    return 1


def _win32_set_unicode_clipboard(user32: Any, kernel32: Any, text: str) -> bool:
    """在已打开剪贴板的前提下写入 CF_UNICODETEXT；遵守 Win32 SetClipboardData 所有权规则。"""
    import ctypes

    cf_unicodetext = 13
    gmem_moveable = 0x0002
    raw = (str(text) + "\x00").encode("utf-16-le")
    h_mem = kernel32.GlobalAlloc(gmem_moveable, len(raw))
    if not h_mem:
        return False
    ptr = kernel32.GlobalLock(h_mem)
    if not ptr:
        kernel32.GlobalFree(h_mem)
        return False
    try:
        ctypes.memmove(ptr, raw, len(raw))
    finally:
        kernel32.GlobalUnlock(h_mem)
    user32.EmptyClipboard()
    res = user32.SetClipboardData(cf_unicodetext, h_mem)
    if not res:
        # 仅在 SetClipboardData 失败时由调用方释放句柄；成功后所有权归系统
        kernel32.GlobalFree(h_mem)
        return False
    return True


def _windows_paste_unicode_text(text: str, input_controller: Any) -> bool:
    """Windows Unicode/中文/多行真实键盘输入：无损备份剪贴板 → 写入 CF_UNICODETEXT → Ctrl+V → 按序号恢复。"""
    import ctypes

    windll = getattr(ctypes, "windll", None)
    user32 = getattr(windll, "user32", None) if windll is not None else None
    kernel32 = getattr(windll, "kernel32", None) if windll is not None else None
    if user32 is None or kernel32 is None:
        return False

    cf_unicodetext = 13
    # 显式声明 64 位指针签名，避免 Windows x64 下 HANDLE/HGLOBAL/LPVOID 被截断成 32 位导致崩溃
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_int
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_int
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.GetClipboardSequenceNumber.argtypes = []
    user32.GetClipboardSequenceNumber.restype = ctypes.c_uint
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_int
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p
    has_global_size = hasattr(kernel32, "GlobalSize")
    if has_global_size:
        kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
        kernel32.GlobalSize.restype = ctypes.c_size_t

    def _read_utf16_clipboard(handle: Any, ptr: Any) -> str:
        # 按 UTF-16LE 双字节单元扫描至 NUL（并用 GlobalSize 封顶），兼容 Windows 16-bit wchar_t 与跨平台单测
        raw_limit = int(kernel32.GlobalSize(handle) or 0) if has_global_size else 0
        limit = min(raw_limit, 4 * 1024 * 1024) if raw_limit > 0 else 4 * 1024 * 1024
        if sys.platform == "win32" and raw_limit > 0:
            raw_bytes = ctypes.string_at(ptr, limit)
            # 截断到首个 UTF-16LE NUL (0x00, 0x00) 偶数边界
            end = len(raw_bytes) - (len(raw_bytes) % 2)
            for idx in range(0, end, 2):
                if raw_bytes[idx] == 0 and raw_bytes[idx + 1] == 0:
                    end = idx
                    break
            return raw_bytes[:end].decode("utf-16-le", errors="replace")
        buf = bytearray()
        off = 0
        while off + 1 < limit:
            unit = ctypes.c_uint16.from_address(int(ptr) + off).value
            if unit == 0:
                break
            buf += unit.to_bytes(2, "little")
            off += 2
        return buf.decode("utf-16-le", errors="replace")

    def _open_clipboard_retry() -> bool:
        for _ in range(5):
            if user32.OpenClipboard(None):
                return True
            time.sleep(0.02)
        return False

    saved_text: Optional[str] = None
    has_saved_text = False
    if not _open_clipboard_retry():
        return False
    wrote_seq: Optional[int] = None
    try:
        prev_h = user32.GetClipboardData(cf_unicodetext)
        if prev_h:
            prev_ptr = kernel32.GlobalLock(prev_h)
            if prev_ptr:
                try:
                    saved_text = _read_utf16_clipboard(prev_h, prev_ptr)
                    has_saved_text = True
                finally:
                    kernel32.GlobalUnlock(prev_h)
        if not _win32_set_unicode_clipboard(user32, kernel32, str(text)):
            return False
        wrote_seq = int(user32.GetClipboardSequenceNumber())
    finally:
        user32.CloseClipboard()

    try:
        time.sleep(0.03)
        ok_paste = bool(input_controller.hotkey("ctrl", "v"))
        if ok_paste:
            time.sleep(0.25)
        return ok_paste
    finally:
        try:
            cur_seq = int(user32.GetClipboardSequenceNumber())
            if wrote_seq is not None and cur_seq != wrote_seq:
                pass  # 粘贴期间用户/其他程序改写了剪贴板，绝不覆盖新内容
            elif _open_clipboard_retry():
                try:
                    if has_saved_text and saved_text is not None:
                        _win32_set_unicode_clipboard(user32, kernel32, saved_text)
                    else:
                        user32.EmptyClipboard()
                finally:
                    user32.CloseClipboard()
        except Exception as _exc:
            logger.debug("[_windows_paste_unicode_text] 恢复原剪贴板失败: %s", _exc)


def _paste_unicode_text(text: str, input_controller: Any) -> bool:
    """中文/多行文本真实键盘输入：macOS 走 NSPasteboard+Cmd+V，Windows 走 CF_UNICODETEXT+Ctrl+V。"""
    import time

    if sys.platform == "win32":
        return _windows_paste_unicode_text(text, input_controller)
    if sys.platform != "darwin":
        return bool(input_controller.type_text(text))
    try:
        import AppKit  # type: ignore
    except ImportError as _exc:
        logger.debug("[_paste_unicode_text] 导入 AppKit 失败，回退 type_text: %s", _exc)
        return bool(input_controller.type_text(text))

    pb = AppKit.NSPasteboard.generalPasteboard()
    saved_items = []
    backup_ok = True
    try:
        for item in list(pb.pasteboardItems() or []):
            types = list(item.types() or [])
            data_map = {}
            for t in types:
                d = item.dataForType_(t)
                if d is not None:
                    data_map[str(t)] = bytes(d)
            if data_map:
                saved_items.append(data_map)
    except Exception:
        backup_ok = False
        saved_items = []

    if not backup_ok:
        return False

    wrote_change_count = None
    try:
        pb.clearContents()
        ok_set = pb.setString_forType_(str(text), AppKit.NSPasteboardTypeString)
        if not ok_set:
            return False
        wrote_change_count = int(pb.changeCount()) if callable(getattr(pb, "changeCount", None)) else None
        time.sleep(0.05)
        ok_paste = bool(input_controller.hotkey("command", "v"))
        if ok_paste:
            # 留足时间让目标应用主循环消费 Cmd+V 并读取剪贴板，避免把旧剪贴板内容误粘进输入框
            time.sleep(0.35)
        return ok_paste
    finally:
        try:
            # 仅当剪贴板未被用户在粘贴期间改写时才恢复旧内容
            if wrote_change_count is not None and callable(getattr(pb, "changeCount", None)) and int(pb.changeCount()) != wrote_change_count:
                pass
            else:
                pb.clearContents()
                if saved_items:
                    restored = []
                    for data_map in saved_items:
                        ni = AppKit.NSPasteboardItem.alloc().init()
                        for t_str, raw_bytes in data_map.items():
                            ns_data = AppKit.NSData.dataWithBytes_length_(raw_bytes, len(raw_bytes))
                            ni.setData_forType_(ns_data, t_str)
                        restored.append(ni)
                    pb.writeObjects_(restored)
        except Exception as _exc:
            logger.debug("[_paste_unicode_text] 恢复原剪贴板失败: %s", _exc)


def execute(frame: Frame, decision: Decision, cancelled: Callable[[], bool]) -> None:
    """在权限与取消检查通过后，执行单条底层键鼠动作。"""
    if isinstance(decision, Stop):
        return
    if cancelled():
        raise DiveError("会话已停止")

    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.output_system.input_controller import input_controller

    tool_name = "keyboard_press" if isinstance(decision, (Type, Press)) else "mouse_click"
    if not ToolRegistry.is_tool_enabled(tool_name):
        raise DiveError(f"操作工具 {tool_name} 已停用")

    status = input_controller.get_status()
    if status.get("paused") or not status.get("controller_available"):
        raise DiveError("键鼠控制不可用，请检查暂停状态和 PyAutoGUI 安装")

    if sys.platform == "darwin":
        import os
        from Quartz import CGPreflightPostEventAccess

        if not CGPreflightPostEventAccess():
            if not os.environ.get("PYTEST_CURRENT_TEST"):
                try:
                    from modules.management.system_permissions import guide_accessibility_permission

                    info = guide_accessibility_permission(open_settings=True, prompt_system=False)
                    raise DiveError(info.get("message") or "请在系统设置中授予辅助功能权限")
                except DiveError:
                    raise
                except Exception as _exc:
                    logger.debug("[execute] 打开辅助功能权限引导失败: %s", _exc)
            raise DiveError("请在系统设置中授予辅助功能权限")

    if cancelled():
        raise DiveError("会话已停止")

    if hasattr(input_controller, "get_screen_size"):
        screen_size = input_controller.get_screen_size()
    else:
        from modules.desktop_pet.skydive_runtime.coords import detect_primary_desktop_rect
        _rect = detect_primary_desktop_rect()
        screen_size = (int(_rect.width), int(_rect.height))

    if isinstance(decision, Pointer):
        sx, sy = _scale_xy(frame, decision.x, decision.y, screen_size)
        if decision.action == "click":
            if sys.platform == "darwin" and _macos_instant_warp_click(sx, sy, double=False):
                ok = True
            else:
                ok = input_controller.click(sx, sy)
        elif decision.action == "double":
            if sys.platform == "darwin" and _macos_instant_warp_click(sx, sy, double=True):
                ok = True
            else:
                ok = input_controller.double_click(sx, sy)
        else:
            ok = input_controller.move_to(sx, sy)
    elif isinstance(decision, Scroll):
        sx, sy = _scale_xy(frame, decision.x, decision.y, screen_size)
        ok = input_controller.scroll(decision.clicks, x=sx, y=sy)
    elif isinstance(decision, Drag):
        sx, sy = _scale_xy(frame, decision.x, decision.y, screen_size)
        ex, ey = _scale_xy(frame, decision.end_x, decision.end_y, screen_size)
        ok = input_controller.drag(sx, sy, ex, ey)
    elif isinstance(decision, Type):
        if decision.x is not None and decision.y is not None:
            sx, sy = _scale_xy(frame, decision.x, decision.y, screen_size)
            if sys.platform == "darwin" and _macos_instant_warp_click(sx, sy, double=False):
                pass
            else:
                if input_controller.click(sx, sy) is False:
                    raise DiveError("输入前点击聚焦失败，已取消输入")
            time.sleep(0.08)
            if cancelled():
                raise DiveError("输入前聚焦后已被打断，已取消输入")
        if sys.platform == "darwin":
            typed_rc = _macos_type_unicode_text(decision.text, cancelled=cancelled)
            if typed_rc == 1:
                ok = True
            elif typed_rc == 0:
                ok = _paste_unicode_text(decision.text, input_controller)
            else:
                ok = False
        elif sys.platform == "win32":
            # Windows 上 PyAutoGUI write() 会丢弃中文/Emoji 并受输入法干扰，优先走 CF_UNICODETEXT + Ctrl+V
            ok = _windows_paste_unicode_text(decision.text, input_controller)
            if not ok and decision.text.isascii() and "\n" not in decision.text and "\r" not in decision.text:
                ok = bool(input_controller.type_text(decision.text, interval=0.0))
        else:
            ok = input_controller.type_text(decision.text, interval=0.0)
    elif isinstance(decision, Press):
        key = decision.key.strip().lower()
        if key not in SAFE_KEYS:
            raise DiveError(f"按键 {decision.key!r} 不在安全白名单内")
        ok = input_controller.press(key)
    else:
        raise DiveError(f"不支持的动作类型: {type(decision).__name__}")

    if ok is False:
        raise DiveError(f"动作 {decision.action} 执行失败，{_input_permission_hint()}")
