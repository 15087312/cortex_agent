"""Windows 与跨平台适配契约测试（证伪式）。

目标：在非 Windows 宿主上通过精确模拟 Win32 ctypes / sys.platform == "win32"
边界，主动寻找会导致坐标错位、中文丢失、进程误判、快捷键错发、命令注入
或打包崩溃的真实反例。

注意：本文件验证的是分支逻辑与 Win32/API 契约（含 64 位签名与内存所有权），
不替代真实 Windows 桌面下的 HWND 层级、HiDPI 125%/150% 与 Toast 实机冒烟。
"""
from __future__ import annotations

import ast
import ctypes
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[2]


# ── 1. coords.py：Windows DPI 感知回退链与主屏尺寸 ──


def test_windows_dpi_awareness_falls_back_per_monitor_v2_to_shcore_to_user32(monkeypatch):
    """契约：SetProcessDpiAwarenessContext 失败时必须依次回退 shcore 与 user32，且仅在 win32 执行。"""
    from modules.desktop_pet.skydive_runtime import coords

    monkeypatch.setattr(coords, "_WIN_DPI_AWARE_DONE", False)
    monkeypatch.setattr(coords.sys, "platform", "darwin")
    assert coords.ensure_windows_dpi_awareness() is False

    calls = []

    class _Fn:
        def __init__(self, name, ret):
            self._name = name
            self._ret = ret

        def __call__(self, *args):
            calls.append((self._name, args))
            return self._ret

    fake_windll = types.SimpleNamespace(
        user32=types.SimpleNamespace(
            SetProcessDpiAwarenessContext=_Fn("v2", 0),
            SetProcessDPIAware=_Fn("sys_dpi", 1),
        ),
        shcore=types.SimpleNamespace(
            SetProcessDpiAwareness=_Fn("shcore", -1),
        ),
    )
    monkeypatch.setattr(coords.sys, "platform", "win32")
    monkeypatch.setattr(coords.ctypes, "windll", fake_windll, raising=False)

    assert coords.ensure_windows_dpi_awareness() is True
    assert [c[0] for c in calls] == ["v2", "shcore", "sys_dpi"]
    # 幂等：第二次不再重复调用
    calls.clear()
    assert coords.ensure_windows_dpi_awareness() is True
    assert calls == []


def test_detect_primary_desktop_rect_win32_uses_dpi_aware_metrics(monkeypatch):
    """契约：win32 下返回 DPI-aware GetSystemMetrics 尺寸与 GetDpiForSystem 缩放比例。"""
    from modules.desktop_pet.skydive_runtime import coords

    monkeypatch.setattr(coords, "_WIN_DPI_AWARE_DONE", True)
    monkeypatch.setattr(coords.sys, "platform", "win32")

    def _sm(idx):
        return 2560 if idx == 0 else 1440

    def _dpi():
        return 144  # 150%

    fake_windll = types.SimpleNamespace(
        user32=types.SimpleNamespace(GetSystemMetrics=_sm, GetDpiForSystem=_dpi)
    )
    monkeypatch.setattr(coords.ctypes, "windll", fake_windll, raising=False)
    rect = coords.detect_primary_desktop_rect()
    assert (rect.x, rect.y, rect.width, rect.height) == (0, 0, 2560, 1440)
    assert rect.scale == pytest.approx(1.5, abs=1e-3)


# ── 2. primitives.py：Windows Unicode 剪贴板粘贴、所有权与并发改写保护 ──


def _decode_utf16_buf(buf: ctypes.Array) -> str:
    raw = bytes(buf)
    end = len(raw) - (len(raw) % 2)
    for idx in range(0, end, 2):
        if raw[idx] == 0 and raw[idx + 1] == 0:
            end = idx
            break
    return raw[:end].decode("utf-16-le")


class _FakeWin32Clipboard:
    """用真实 ctypes buffer 模拟 Win32 GlobalAlloc/GlobalLock/Clipboard，暴露截断或双释放缺陷。"""

    def __init__(self, initial_text: str | None = "旧剪贴板", *, set_ok: bool = True, tamper_seq_on_hotkey: bool = False):
        self.seq = 10
        self.set_ok = set_ok
        self.tamper_seq_on_hotkey = tamper_seq_on_hotkey
        self.opened = False
        self.freed = []
        self.buffers = {}
        self.next_handle = 1000
        self.current_handle = None
        self.history = []
        if initial_text is not None:
            h = self._alloc_text(initial_text)
            self.current_handle = h

        self.user32 = types.SimpleNamespace(
            OpenClipboard=lambda _hwnd: self._open(),
            CloseClipboard=lambda: self._close(),
            EmptyClipboard=lambda: self._empty(),
            GetClipboardData=lambda fmt: self.current_handle if fmt == 13 else None,
            SetClipboardData=lambda fmt, h: self._set_data(fmt, h),
            GetClipboardSequenceNumber=lambda: self.seq,
        )
        self.kernel32 = types.SimpleNamespace(
            GlobalAlloc=lambda _flags, size: self._alloc_size(size),
            GlobalLock=lambda h: ctypes.addressof(self.buffers[h]) if h in self.buffers else 0,
            GlobalUnlock=lambda _h: 1,
            GlobalFree=lambda h: self._free(h),
            GlobalSize=lambda h: len(self.buffers[h]) if h in self.buffers else 0,
        )

    def _alloc_size(self, size: int) -> int:
        self.next_handle += 1
        h = self.next_handle
        self.buffers[h] = ctypes.create_string_buffer(size)
        return h

    def _alloc_text(self, text: str) -> int:
        raw = (text + "\x00").encode("utf-16-le")
        h = self._alloc_size(len(raw))
        ctypes.memmove(ctypes.addressof(self.buffers[h]), raw, len(raw))
        return h

    def _open(self):
        self.opened = True
        return 1

    def _close(self):
        self.opened = False
        return 1

    def _empty(self):
        self.current_handle = None
        return 1

    def _set_data(self, fmt, h):
        if not self.set_ok:
            return 0
        self.current_handle = h
        self.seq += 1
        txt = _decode_utf16_buf(self.buffers[h])
        self.history.append(txt)
        return h

    def _free(self, h):
        self.freed.append(h)
        self.buffers.pop(h, None)
        return 0

    def current_text(self):
        if not self.current_handle or self.current_handle not in self.buffers:
            return None
        return _decode_utf16_buf(self.buffers[self.current_handle])


def test_windows_paste_unicode_preserves_chinese_emoji_multiline_and_restores_clipboard(monkeypatch):
    from modules.desktop_pet.skydive_runtime import primitives

    fake = _FakeWin32Clipboard(initial_text="用户原本复制的内容")
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(user32=fake.user32, kernel32=fake.kernel32), raising=False)
    monkeypatch.setattr(primitives.time, "sleep", lambda _s: None)

    hotkeys = []
    ctrl = types.SimpleNamespace(hotkey=lambda *keys: (hotkeys.append(keys), True)[1])
    sample = "你好世界😀\n第二行测试"
    assert primitives._windows_paste_unicode_text(sample, ctrl) is True
    assert hotkeys == [("ctrl", "v")]
    # 先写入目标文本，后恢复用户原内容
    assert fake.history == [sample, "用户原本复制的内容"]
    assert fake.current_text() == "用户原本复制的内容"
    # SetClipboardData 成功后绝不能 GlobalFree（否则系统堆损坏）
    assert fake.freed == []
    assert fake.opened is False


def test_windows_paste_skips_restore_when_clipboard_changed_externally(monkeypatch):
    from modules.desktop_pet.skydive_runtime import primitives

    fake = _FakeWin32Clipboard(initial_text="旧内容")
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(user32=fake.user32, kernel32=fake.kernel32), raising=False)
    monkeypatch.setattr(primitives.time, "sleep", lambda _s: None)

    def _hotkey_with_user_copy(*_keys):
        # 模拟用户在粘贴期间复制了新文本
        h = fake._alloc_text("用户新复制")
        fake.current_handle = h
        fake.seq += 1
        return True

    ctrl = types.SimpleNamespace(hotkey=_hotkey_with_user_copy)
    assert primitives._windows_paste_unicode_text("AI要输入的文本", ctrl) is True
    assert fake.current_text() == "用户新复制"


def test_windows_paste_frees_hglobal_only_when_setclipboarddata_fails(monkeypatch):
    from modules.desktop_pet.skydive_runtime import primitives

    fake = _FakeWin32Clipboard(initial_text="旧内容", set_ok=False)
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(user32=fake.user32, kernel32=fake.kernel32), raising=False)
    monkeypatch.setattr(primitives.time, "sleep", lambda _s: None)

    ctrl = types.SimpleNamespace(hotkey=lambda *_k: True)
    assert primitives._windows_paste_unicode_text("测试", ctrl) is False
    # 失败路径必须释放未交出所有权的句柄，防止内存泄漏
    assert len(fake.freed) == 1
    assert fake.opened is False


def test_primitives_execute_type_win32_does_not_silently_drop_chinese_when_paste_fails(monkeypatch):
    """契约：Windows 上中文输入若剪贴板粘贴失败，绝不能回落 PyAutoGUI write() 悄悄丢字伪造成功。"""
    import importlib
    from PIL import Image
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.desktop_pet.skydive_runtime import primitives
    from modules.desktop_pet.skydive_runtime.access import DiveError
    ic_mod = sys.modules.get("modules.output_system.input_controller") or importlib.import_module("modules.output_system.input_controller")

    monkeypatch.setattr(primitives.sys, "platform", "win32")
    monkeypatch.setattr(ToolRegistry, "is_tool_enabled", lambda _name: True)
    monkeypatch.setattr(primitives, "_windows_paste_unicode_text", lambda _t, _c: False)

    type_calls = []
    fake_ic = types.SimpleNamespace(
        get_status=lambda: {"paused": False, "controller_available": True},
        get_screen_size=lambda: (1920, 1080),
        type_text=lambda text, interval=0.0: (type_calls.append(text), True)[1],
    )
    monkeypatch.setattr(ic_mod, "input_controller", fake_ic)

    frame = primitives.Frame(image=Image.new("RGB", (100, 100)), window=("Note", "notepad.exe"))
    with pytest.raises(DiveError) as exc_info:
        primitives.execute(frame, primitives.Type(action="type", text="你好"), lambda: False)
    assert type_calls == []
    assert "辅助功能权限" not in str(exc_info.value)  # Windows 错误提示不应误导用户去 macOS 设置

    # 纯单行 ASCII 允许回落 type_text
    primitives.execute(frame, primitives.Type(action="type", text="hello"), lambda: False)
    assert type_calls == ["hello"]


# ── 3. physical.py & planner.py：Windows 快捷键映射 ──


def test_normalize_hotkey_for_platform():
    from modules.desktop_pet.skydive_runtime.executors.physical import normalize_hotkey_for_platform
    from modules.desktop_pet.skydive_runtime.planner import SAFE_HOTKEYS

    assert normalize_hotkey_for_platform(("command", "a"), platform="win32") == ("ctrl", "a")
    assert normalize_hotkey_for_platform(("command", "v"), platform="win32") == ("ctrl", "v")
    assert normalize_hotkey_for_platform(("command", "shift", "z"), platform="win32") == ("ctrl", "shift", "z")
    assert normalize_hotkey_for_platform(("command", "space"), platform="win32") == ("win", "s")
    assert normalize_hotkey_for_platform(("command", "tab"), platform="win32") == ("alt", "tab")
    # macOS 保持原样
    assert normalize_hotkey_for_platform(("command", "space"), platform="darwin") == ("command", "space")
    assert ("win", "s") in SAFE_HOTKEYS
    assert ("ctrl", "shift", "z") in SAFE_HOTKEYS


# ── 4. window_detector.py：无 pywin32 时的 Win32 ctypes 回退与 hwnd==0 保护 ──


def test_window_detector_win32_ctypes_fallback_and_zero_hwnd(monkeypatch):
    from modules.desktop_pet import window_detector as wd_mod

    monkeypatch.setitem(sys.modules, "win32gui", None)  # 强制模拟未安装 pywin32
    hwnd_state = {"val": 0}

    def _get_text_len(_h):
        return len("微信 - 文件传输助手")

    def _get_text(_h, buf, _n):
        buf.value = "微信 - 文件传输助手"
        return len(buf.value)

    def _get_tid_pid(_h, pid_ptr):
        pid_ptr._obj.value = 4321
        return 1

    fake_user32 = types.SimpleNamespace(
        GetForegroundWindow=lambda: hwnd_state["val"],
        GetWindowTextLengthW=_get_text_len,
        GetWindowTextW=_get_text,
        GetWindowThreadProcessId=_get_tid_pid,
    )
    fake_kernel32 = types.SimpleNamespace(
        OpenProcess=lambda *_a: 999,
        CloseHandle=lambda *_a: 1,
        QueryFullProcessImageNameW=lambda _h, _f, buf, sz_ptr: (
            setattr(buf, "value", r"C:\Program Files\Tencent\WeChat\WeChat.exe"),
            setattr(sz_ptr._obj, "value", len(buf.value)),
            1,
        )[2],
    )
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(user32=fake_user32, kernel32=fake_kernel32), raising=False)

    # 强制走 kernel32 分支（不依赖 psutil 恰好有 PID 4321）
    fake_psutil = types.SimpleNamespace(Process=lambda _pid: (_ for _ in ()).throw(RuntimeError("no psutil")))
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)

    det = wd_mod.WindowDetector()
    det._platform = "Windows"
    assert det.is_available() is True
    assert det._backend == "win32_ctypes"

    # hwnd == 0（锁屏/无前台窗）必须安全返回 None 元组，不得报错或返回空串假成功
    assert det._get_active_window() == (None, None)
    assert det.get_active_window_with_identity() == (None, None, None)

    hwnd_state["val"] = 0x1234
    title, app, exe = det.get_active_window_with_identity()
    assert title == "微信 - 文件传输助手"
    assert app == "WeChat.exe"
    assert exe == r"C:\Program Files\Tencent\WeChat\WeChat.exe"


# ── 5. window_supervisor.py & watchdog.py：Windows 进程管理 ──


def test_window_supervisor_win32_paths_no_sigkill_and_no_ps(monkeypatch, tmp_path):
    from modules.desktop_pet import window_supervisor as ws

    monkeypatch.setattr(ws.sys, "platform", "win32")
    # 模拟 os.kill 抛错且无 SIGKILL（验证不会走到 POSIX 路径）
    monkeypatch.setattr(ws.os, "kill", lambda *_a: (_ for _ in ()).throw(AssertionError("win32 should not call os.kill")))

    # _win32_pid_alive: STILL_ACTIVE(259) -> True, exit code 0 -> False
    code_box = {"val": 259}
    closed = []
    fake_k32 = types.SimpleNamespace(
        OpenProcess=lambda *_a: 77,
        GetExitCodeProcess=lambda _h, code_ptr: (setattr(code_ptr._obj, "value", code_box["val"]), 1)[1],
        CloseHandle=lambda h: (closed.append(h), 1)[1],
        GetLastError=lambda: 0,
    )
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=fake_k32), raising=False)
    assert ws._pid_alive(1234) is True
    code_box["val"] = 0
    assert ws._pid_alive(1234) is False
    assert closed == [77, 77]

    # _pid_is_pet 走 psutil cmdline，不调 `ps`
    monkeypatch.setattr(ws.subprocess, "run", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not invoke ps")))
    fake_proc = MagicMock()
    fake_proc.cmdline.return_value = ["python.exe", "frontend/pet_launch.py"]
    monkeypatch.setitem(sys.modules, "psutil", types.SimpleNamespace(Process=lambda _pid: fake_proc, TimeoutExpired=TimeoutError, NoSuchProcess=LookupError))
    assert ws._pid_is_pet(1234) is True
    fake_proc.cmdline.return_value = ["notepad.exe"]
    assert ws._pid_is_pet(1234) is False

    # _terminate_pid 走 psutil terminate/wait，绝不触碰 signal.SIGKILL
    fake_proc.terminate.reset_mock()
    fake_proc.wait.return_value = 0
    assert ws._terminate_pid(1234, timeout=0.5) is True
    fake_proc.terminate.assert_called_once()


def test_window_supervisor_resolve_qt_python_win32(monkeypatch, tmp_path):
    from modules.desktop_pet import window_supervisor as ws

    fake_py = tmp_path / "python.exe"
    fake_py.write_text("", encoding="utf-8")
    monkeypatch.setenv("CORTEX_PET_PYTHON", "")
    monkeypatch.setattr(ws, "_CACHED_QT_PYTHON", None)
    monkeypatch.setattr(ws.sys, "platform", "win32")
    monkeypatch.setattr(ws.importlib.util, "find_spec", lambda _n: None)
    monkeypatch.setattr(ws.shutil, "which", lambda name: str(fake_py) if name == "python" else None)
    monkeypatch.setattr(ws, "_python_has_pyqt6", lambda p: p == str(fake_py))

    assert ws._resolve_qt_python() == str(fake_py)


def test_window_supervisor_spawn_win32_avoids_detached_conflict(monkeypatch, tmp_path):
    from modules.desktop_pet import window_supervisor as ws

    captured = {}

    def _fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return types.SimpleNamespace(pid=4242)

    monkeypatch.setattr(ws.sys, "platform", "win32")
    monkeypatch.setattr(ws.sys, "frozen", False, raising=False)
    monkeypatch.setattr(ws, "_log_file", lambda: tmp_path / "pet.log")
    monkeypatch.setattr(ws.subprocess, "Popen", _fake_popen)
    sup = ws.PetWindowSupervisor()
    proc = sup._spawn_locked()
    assert proc is not None
    flags = captured["kwargs"]["creationflags"]
    assert flags & 0x08000000  # CREATE_NO_WINDOW
    assert not (flags & 0x00000008)  # 严禁混用 DETACHED_PROCESS（MSDN 互斥）


def test_watchdog_parent_alive_win32_detects_dead_pid(monkeypatch):
    """契约：Windows 下 dead PID 必须返回 False（修复原 os.kill(pid, 0) 捕获 OSError 返回 True 导致永不退出的 bug）。"""
    from infra import watchdog

    monkeypatch.setattr(watchdog.sys, "platform", "win32")
    fake_k32 = types.SimpleNamespace(
        OpenProcess=lambda *_a: 88,
        GetExitCodeProcess=lambda _h, code_ptr: (setattr(code_ptr._obj, "value", 0), 1)[1],
        CloseHandle=lambda _h: 1,
        GetLastError=lambda: 0,
    )
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=fake_k32), raising=False)
    assert watchdog._parent_alive(5555) is False

    # 无权限 (ERROR_ACCESS_DENIED=5) 时进程仍视为存活
    fake_k32_denied = types.SimpleNamespace(
        OpenProcess=lambda *_a: 0,
        GetExitCodeProcess=lambda *_a: 0,
        CloseHandle=lambda _h: 1,
        GetLastError=lambda: 5,
    )
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=fake_k32_denied), raising=False)
    assert watchdog._parent_alive(5555) is True


# ── 6. list_windows / pet_interaction_tools / pet_bridge / start.bat / spec ──


def test_list_windows_is_electron_win32_uses_psutil_no_wmic(monkeypatch):
    from infra.tool_manager.tools import list_windows as lw

    lw._electron_cache.clear()
    monkeypatch.setattr(lw.sys, "platform", "win32")
    monkeypatch.setattr(lw.subprocess, "run", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("wmic must not be called")))
    fake_proc = types.SimpleNamespace(info={"name": "cloudmusic.exe", "cmdline": ["cloudmusic.exe", "--type=renderer", "cef"]})
    monkeypatch.setitem(sys.modules, "psutil", types.SimpleNamespace(process_iter=lambda _attrs: [fake_proc]))
    # 包含单引号的输入不能引起任何注入或异常
    assert lw._is_electron("cloudmusic") is True
    assert lw._is_electron("foo' OR '1'='1") is False


def test_pet_interaction_windows_notification_passes_text_via_env_not_cmdline(monkeypatch):
    from infra.tool_manager.tools import pet_interaction_tools as pit

    captured = {}

    def _fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return MagicMock()

    monkeypatch.setattr(pit.sys, "platform", "win32")
    monkeypatch.setattr(pit.subprocess, "Popen", _fake_popen)
    evil = "hi; Remove-Item -Recurse C:\\"
    assert pit._send_os_notification("标题", evil) is True
    cmdline = " ".join(captured["cmd"])
    assert "Remove-Item" not in cmdline
    assert captured["kwargs"]["env"]["CORTEX_NOTIFY_BODY"] == evil.replace('"', "'").replace("\\", "")
    assert captured["kwargs"]["creationflags"] & 0x08000000


def test_pet_bridge_apply_windows_always_on_top_sets_noactivate_and_topmost(monkeypatch):
    from frontend import pet_bridge

    monkeypatch.setattr(sys, "platform", "win32")
    set_pos_calls = []
    style_box = {"val": 0}
    fake_user32 = types.SimpleNamespace(
        GetWindowLongPtrW=lambda _hwnd, _idx: style_box["val"],
        SetWindowLongPtrW=lambda _hwnd, _idx, val: (style_box.__setitem__("val", val), val)[1],
        SetWindowPos=lambda hwnd, insert_after, x, y, cx, cy, flags: (
            set_pos_calls.append((hwnd, insert_after, flags)),
            1,
        )[1],
    )
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(user32=fake_user32), raising=False)

    fake_widget = types.SimpleNamespace(winId=lambda: 0xABCD)
    assert pet_bridge.apply_window_always_on_top(fake_widget, non_activating=True, order_front=True) is True
    assert style_box["val"] & 0x08000000  # WS_EX_NOACTIVATE
    assert len(set_pos_calls) == 1
    assert set_pos_calls[0][2] & 0x0010  # SWP_NOACTIVATE


def test_start_bat_and_pyinstaller_spec_windows_hygiene():
    bat = (ROOT / "frontend" / "start.bat").read_text(encoding="utf-8")
    assert r".venv311\Scripts\python.exe" in bat
    assert r".venv\Scripts\python.exe" in bat
    assert '"!PYTHON!"' in bat
    assert "call :check_backend" in bat
    assert "Invoke-WebRequest" in bat
    assert "start \"cortex-backend\" /min %PYTHON%" not in bat

    spec_src = (ROOT / "pyinstaller.spec").read_text(encoding="utf-8")
    tree = ast.parse(spec_src)
    # Windows runner stdout 常为 cp1252，print() 中严禁出现非 ASCII 字符
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    assert arg.value.isascii(), f"non-ASCII print in pyinstaller.spec: {arg.value!r}"
                elif isinstance(arg, ast.JoinedStr):
                    for part in arg.values:
                        if isinstance(part, ast.Constant) and isinstance(part.value, str):
                            assert part.value.isascii(), f"non-ASCII f-string print in pyinstaller.spec: {part.value!r}"
