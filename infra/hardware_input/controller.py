"""
硬件输入控制器 - 基础设施层

提供统一的鼠标键盘硬件控制接口，支持多种后端：
- pyautogui: 桌面自动化
- serial: 单片机串口控制
"""
import time
import random
from typing import Tuple, Optional
from utils.logger import setup_logger

logger = setup_logger("hardware_input")


class HardwareInputController:
    """硬件输入控制器基类"""
    
# @link:block FnInfraHardwareInputControllerInit_e43e5a = Structure
    def __init__(self):
        self._initialized = False
    
# @link:block FnInfraHardwareInputControllerMoveTo_4fbbcd = Structure
    def move_to(self, x: int, y: int, duration: float = 0.3) -> bool:
        raise NotImplementedError
    
# @link:block FnInfraHardwareInputControllerClick_1ab253 = Structure
    def click(self, x: int = None, y: int = None, button: str = "left", 
              clicks: int = 1, interval: float = 0.1) -> bool:
        raise NotImplementedError
    
# @link:block FnInfraHardwareInputControllerScroll_2755aa = Structure
    def scroll(self, clicks: int, x: int = None, y: int = None) -> bool:
        raise NotImplementedError
    
# @link:block FnInfraHardwareInputControllerDrag_b1932f = Structure
    def drag(self, start_x: int, start_y: int, end_x: int, end_y: int, 
             duration: float = 0.5) -> bool:
        raise NotImplementedError
    
# @link:block FnInfraHardwareInputControllerGetCurrentPosition_84e39f = Structure
    def get_current_position(self) -> Tuple[int, int]:
        raise NotImplementedError
    
# @link:block FnInfraHardwareInputControllerPressKey_031987 = Structure
    def press_key(self, key: str) -> bool:
        raise NotImplementedError
    
# @link:block FnInfraHardwareInputControllerTypeText_996409 = Structure
    def type_text(self, text: str, interval: float = 0.0) -> bool:
        raise NotImplementedError
    
# @link:block FnInfraHardwareInputControllerKeyDown_20c070 = Structure
    def key_down(self, key: str) -> bool:
        raise NotImplementedError
    
# @link:block FnInfraHardwareInputControllerKeyUp_77a9be = Structure
    def key_up(self, key: str) -> bool:
        raise NotImplementedError
    
# @link:block FnInfraHardwareInputControllerHotkey_669d49 = Structure
    def hotkey(self, *keys) -> bool:
        raise NotImplementedError
    
# @link:block FnInfraHardwareInputControllerScreenshot_1d7f27 = Structure
    def screenshot(self, region: Tuple[int, int, int, int] = None) -> Optional[bytes]:
        raise NotImplementedError


class PyAutoGUIController(HardwareInputController):
    """PyAutoGUI 控制器"""
    
# @link:block FnInfraHardwareInputControllerInit_6dafc8 = Structure
    def __init__(self):
        super().__init__()
        try:
            import pyautogui
            pyautogui.FAILSAFE = True
            pyautogui.PAUSE = 0.0
            self._controller = pyautogui
            self._initialized = True
            logger.info("PyAutoGUI 控制器初始化成功")
        except ImportError:
            logger.error("pyautogui 未安装")
            self._initialized = False
    
# @link:block FnInfraHardwareInputControllerApplyRandomness_773073 = Structure
    def _apply_randomness(self, x: int, y: int) -> Tuple[int, int]:
        rx = x + random.randint(-3, 3)
        ry = y + random.randint(-3, 3)
        return rx, ry
    
# @link:block FnInfraHardwareInputControllerMoveTo_5df791 = Structure
    def move_to(self, x: int, y: int, duration: float = 0.3) -> bool:
        if not self._initialized:
            return False
        rx, ry = self._apply_randomness(x, y)
        try:
            self._controller.moveTo(rx, ry, duration=duration)
            return True
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
            logger.error(f"鼠标移动失败: {e}")
            return False
    
# @link:block FnInfraHardwareInputControllerClick_254ec4 = Structure
    def click(self, x: int = None, y: int = None, button: str = "left",
              clicks: int = 1, interval: float = 0.1) -> bool:
        if not self._initialized:
            return False
        
        if x is None or y is None:
            pos = self.get_current_position()
            x, y = pos
        
        rx, ry = self._apply_randomness(x, y)
        
        try:
            if x is not None and y is not None:
                self._controller.moveTo(rx, ry, duration=0.0)
            self._controller.click(x=rx, y=ry, clicks=clicks, interval=interval, button=button)
            return True
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
            logger.error(f"鼠标点击失败: {e}")
            return False
    
# @link:block FnInfraHardwareInputControllerScroll_f667cf = Structure
    def scroll(self, clicks: int, x: int = None, y: int = None) -> bool:
        if not self._initialized:
            return False
        try:
            import sys
            if sys.platform == "darwin" and x is not None and y is not None and self._macos_quartz_scroll(int(clicks), int(x), int(y)):
                return True
            if x is not None and y is not None:
                self._controller.moveTo(x, y)
            self._controller.scroll(clicks)
            return True
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
            logger.error(f"滚动失败: {e}")
            return False

    @staticmethod
    def _macos_quartz_scroll(clicks: int, x: int, y: int) -> bool:
        """macOS 原生 Quartz 滚轮（先瞬移悬停 15ms 确保命中目标滚动容器，发送后归位光标）。"""
        import time
        try:
            import Quartz  # type: ignore
        except ImportError:
            return False
        probe = Quartz.CGEventCreate(None)
        if probe is None:
            return False
        orig = Quartz.CGEventGetLocation(probe)
        orig_pt = (float(orig.x), float(orig.y))
        target_pt = (float(x), float(y))
        try:
            Quartz.CGWarpMouseCursorPosition(target_pt)
            mv = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, target_pt, Quartz.kCGMouseButtonLeft)
            if mv is not None:
                try:
                    Quartz.CGEventSetIntegerValueField(mv, Quartz.kCGEventSourceUserData, 0x534B5944)
                except (AttributeError, TypeError, RuntimeError) as _exc:
                    logger.debug("[HardwareInput] 标记移动事件 userData 跳过: %s", _exc)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, mv)
            time.sleep(0.02)
            ev = Quartz.CGEventCreateScrollWheelEvent2(None, Quartz.kCGScrollEventUnitLine, 1, int(clicks), 0, 0)
            if ev is None:
                return False
            Quartz.CGEventSetFlags(ev, 0)
            Quartz.CGEventSetLocation(ev, target_pt)
            try:
                Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, 0x534B5944)
            except (AttributeError, TypeError, RuntimeError) as _exc:
                logger.debug("[HardwareInput] 标记点击事件 userData 跳过: %s", _exc)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            time.sleep(0.03)
            return True
        except Exception:
            return False
        finally:
            try:
                Quartz.CGWarpMouseCursorPosition(orig_pt)
                Quartz.CGAssociateMouseAndMouseCursorPosition(True)
            except (AttributeError, TypeError, RuntimeError) as _exc:
                logger.debug("[HardwareInput] 恢复光标位置跳过: %s", _exc)
    
# @link:block FnInfraHardwareInputControllerDrag_797790 = Structure
    def drag(self, start_x: int, start_y: int, end_x: int, end_y: int,
             duration: float = 0.5) -> bool:
        if not self._initialized:
            return False
        sx, sy = self._apply_randomness(start_x, start_y)
        ex, ey = self._apply_randomness(end_x, end_y)
        
        try:
            self._controller.moveTo(sx, sy, duration=0.0)
            self._controller.drag(ex - sx, ey - sy, duration=duration, button="left")
            return True
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
            logger.error(f"拖拽失败: {e}")
            try:
                self._controller.mouseUp(button="left", _pause=False)
            except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
                try:
                    self._controller.mouseUp(button="left")
                except (OSError, RuntimeError, AttributeError) as _exc:
                    logger.debug("[HardwareInput] 拖拽异常松开左键跳过: %s", _exc)
            return False
    
# @link:block FnInfraHardwareInputControllerGetCurrentPosition_d8e555 = Structure
    def get_current_position(self) -> Tuple[int, int]:
        if not self._initialized:
            return (0, 0)
        try:
            return self._controller.position()
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
            logger.warning(f"获取鼠标位置失败: {e}")
            return (0, 0)
    
# @link:block FnInfraHardwareInputControllerPressKey_02ea0e = Structure
    def press_key(self, key: str) -> bool:
        if not self._initialized:
            return False
        try:
            self._controller.press(key)
            return True
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
            logger.error(f"按键失败: {e}")
            return False
    
# @link:block FnInfraHardwareInputControllerTypeText_568969 = Structure
    def type_text(self, text: str, interval: float = 0.0) -> bool:
        if not self._initialized:
            return False
        try:
            self._controller.write(text, interval=interval)
            return True
        except (OSError, UnicodeError, ValueError, TypeError) as e:
            logger.error(f"文本输入失败: {e}")
            return False
    
# @link:block FnInfraHardwareInputControllerKeyDown_7e500c = Structure
    def key_down(self, key: str) -> bool:
        if not self._initialized:
            return False
        try:
            self._controller.keyDown(key)
            return True
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
            logger.error(f"按下按键失败: {e}")
            return False
    
# @link:block FnInfraHardwareInputControllerKeyUp_2606c4 = Structure
    def key_up(self, key: str) -> bool:
        if not self._initialized:
            return False
        try:
            self._controller.keyUp(key)
            return True
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
            logger.error(f"释放按键失败: {e}")
            return False
    
# @link:block FnInfraHardwareInputControllerHotkey_077379 = Structure
    def hotkey(self, *keys) -> bool:
        if not self._initialized:
            return False
        try:
            import sys
            if sys.platform == "darwin" and self._macos_quartz_hotkey(keys):
                return True
            self._controller.hotkey(*keys)
            return True
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.error(f"组合键失败: {e}")
            return False

    @staticmethod
    def _macos_quartz_hotkey(keys: Tuple[str, ...]) -> bool:
        """macOS 原生 Quartz 组合键发送（显式携带 modifier flags，修复 PyAutoGUI 丢 Command 修饰键导致 Cmd+V 变成字母 v 的问题）。"""
        if not keys:
            return False
        try:
            import Quartz  # type: ignore
        except ImportError:
            return False

        mod_flags = {
            "command": Quartz.kCGEventFlagMaskCommand,
            "cmd": Quartz.kCGEventFlagMaskCommand,
            "win": Quartz.kCGEventFlagMaskCommand,
            "super": Quartz.kCGEventFlagMaskCommand,
            "shift": Quartz.kCGEventFlagMaskShift,
            "ctrl": Quartz.kCGEventFlagMaskControl,
            "control": Quartz.kCGEventFlagMaskControl,
            "alt": Quartz.kCGEventFlagMaskAlternate,
            "option": Quartz.kCGEventFlagMaskAlternate,
        }
        mod_keycodes = {
            "command": 55, "cmd": 55, "win": 55, "super": 55,
            "shift": 56,
            "ctrl": 59, "control": 59,
            "alt": 58, "option": 58,
        }
        keycodes = {
            "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
            "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19,
            "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
            "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "enter": 36, "return": 36,
            "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45,
            "m": 46, ".": 47, "tab": 48, "space": 49, "`": 50, "backspace": 51, "escape": 53,
            "esc": 53, "delete": 117, "left": 123, "right": 124, "down": 125, "up": 126,
            "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
        }
        norm = [str(k).strip().lower() for k in keys if str(k).strip()]
        if not norm:
            return False
        mods = [k for k in norm if k in mod_flags]
        mains = [k for k in norm if k not in mod_flags]
        if any(k not in keycodes for k in mains):
            return False

        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
        user_data_tag = 0x534B5944  # 与 Skydive primitives.AI_EVENT_USER_DATA_TAG 对齐
        combined_flags = 0
        for m in mods:
            combined_flags |= int(mod_flags[m])

        def _post(kc: int, is_down: bool, flags: int) -> None:
            ev = Quartz.CGEventCreateKeyboardEvent(src, int(kc), bool(is_down))
            if ev is None:
                return
            Quartz.CGEventSetFlags(ev, int(flags))
            try:
                Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, user_data_tag)
            except (AttributeError, TypeError, RuntimeError) as _exc:
                logger.debug("[HardwareInput] 标记键盘事件 userData 跳过: %s", _exc)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

        cur_flags = 0
        pressed_mods: list[str] = []
        try:
            for m in mods:
                cur_flags |= int(mod_flags[m])
                _post(mod_keycodes[m], True, cur_flags)
                pressed_mods.append(m)
            for k in mains:
                _post(keycodes[k], True, combined_flags)
                _post(keycodes[k], False, combined_flags)
        finally:
            for m in reversed(pressed_mods):
                cur_flags &= ~int(mod_flags[m])
                try:
                    _post(mod_keycodes[m], False, cur_flags)
                except (AttributeError, TypeError, RuntimeError) as _exc:
                    logger.debug("[HardwareInput] 释放修饰键 %s 跳过: %s", m, _exc)
        return True
    
# @link:block FnInfraHardwareInputControllerScreenshot_00b643 = Structure
    def screenshot(self, region: Tuple[int, int, int, int] = None) -> Optional[bytes]:
        if not self._initialized:
            return None
        from utils.screen_capture import SCREENSHOT_ENABLED, capture_screen_bytes
        if not SCREENSHOT_ENABLED:
            return None
        try:
            return capture_screen_bytes(max_width=1280, region=region)
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
            logger.error(f"截图失败: {e}")
            return None


class SerialController(HardwareInputController):
    """单片机串口控制器"""
    
# @link:block FnInfraHardwareInputControllerInit_1616ff = Structure
    def __init__(self, port: str = 'COM3', baudrate: int = 115200):
        super().__init__()
        self._port = port
        self._baudrate = baudrate
        self._serial = None
        try:
            import serial
            self._serial = serial.Serial(port, baudrate, timeout=1)
            self._initialized = True
            logger.info(f"串口控制器初始化成功: {port}")
        except ImportError:
            logger.error("pyserial 未安装")
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
            logger.error(f"串口初始化失败: {e}")
    
# @link:block FnInfraHardwareInputControllerSendCommand_31d455 = Structure
    def _send_command(self, command: str) -> bool:
        if not self._serial:
            return False
        try:
            self._serial.write(f"{command}\n".encode())
            return True
        except (OSError, UnicodeError, ValueError, TypeError) as e:
            logger.error(f"发送命令失败: {e}")
            return False
    
# @link:block FnInfraHardwareInputControllerMoveTo_5700f5 = Structure
    def move_to(self, x: int, y: int, duration: float = 0.3) -> bool:
        return self._send_command(f"MOVE:{x},{y}")
    
# @link:block FnInfraHardwareInputControllerClick_15419f = Structure
    def click(self, x: int = None, y: int = None, button: str = "left",
              clicks: int = 1, interval: float = 0.1) -> bool:
        return self._send_command(f"CLICK:{button}")
    
# @link:block FnInfraHardwareInputControllerScroll_1ee077 = Structure
    def scroll(self, clicks: int, x: int = None, y: int = None) -> bool:
        return self._send_command(f"SCROLL:{clicks}")
    
# @link:block FnInfraHardwareInputControllerDrag_cf4211 = Structure
    def drag(self, start_x: int, start_y: int, end_x: int, end_y: int,
             duration: float = 0.5) -> bool:
        return self._send_command(f"DRAG:{start_x},{start_y},{end_x},{end_y}")
    
# @link:block FnInfraHardwareInputControllerGetCurrentPosition_642932 = Structure
    def get_current_position(self) -> Tuple[int, int]:
        return (0, 0)
    
# @link:block FnInfraHardwareInputControllerPressKey_c05541 = Structure
    def press_key(self, key: str) -> bool:
        return self._send_command(f"KEY:{key}")
    
# @link:block FnInfraHardwareInputControllerTypeText_7269bc = Structure
    def type_text(self, text: str, interval: float = 0.0) -> bool:
        return self._send_command(f"TYPE:{text}")
    
# @link:block FnInfraHardwareInputControllerKeyDown_a22914 = Structure
    def key_down(self, key: str) -> bool:
        return self._send_command(f"KEYDOWN:{key}")
    
# @link:block FnInfraHardwareInputControllerKeyUp_72a13f = Structure
    def key_up(self, key: str) -> bool:
        return self._send_command(f"KEYUP:{key}")
    
# @link:block FnInfraHardwareInputControllerHotkey_3dbd0c = Structure
    def hotkey(self, *keys) -> bool:
        keys_str = "+".join(keys)
        return self._send_command(f"HOTKEY:{keys_str}")
    
# @link:block FnInfraHardwareInputControllerScreenshot_8f0d97 = Structure
    def screenshot(self, region: Tuple[int, int, int, int] = None) -> Optional[bytes]:
        return None
