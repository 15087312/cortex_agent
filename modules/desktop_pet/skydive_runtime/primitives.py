"""Skydive 底层动作原语、帧校验、截屏与键鼠执行。

从已退役的 v1 `skydive.py` 抽离出纯底层原语，供 `skydive_runtime` 的
`PhysicalExecutor`、`VisionStream` 与 `Planner` 统一复用。
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from typing import Annotated, Any, Callable, Literal, Optional, Tuple, Union

from PIL import Image, ImageChops, ImageStat
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from modules.desktop_pet.skydive_runtime.access import DiveError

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
    except Exception as e:
        raise DiveError(f"视觉模型返回的动作 JSON 无法解析: {e}") from e
    try:
        decision = _DECISION.validate_python(data)
    except Exception as e:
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


def capture() -> Frame:
    """截取当前主屏与前台窗口身份，返回 Frame。"""
    from PIL import ImageGrab
    from modules.desktop_pet.window_detector import WindowDetector

    detector = WindowDetector()
    win: Tuple[Optional[str], ...] = (None, None)
    if detector.is_available():
        try:
            win = detector.get_active_window_with_identity()
        except Exception:
            win = detector.get_active_window()
    img = ImageGrab.grab().convert("RGB")
    return Frame(image=img, window=win)


def _scale_xy(frame: Frame, x: int, y: int, screen_size: Tuple[int, int]) -> Tuple[int, int]:
    fw, fh = frame.size
    sw, sh = screen_size
    if fw <= 0 or fh <= 0 or sw <= 0 or sh <= 0:
        return int(x), int(y)
    return int(round(x * sw / fw)), int(round(y * sh / fh))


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
        from Quartz import CGPreflightPostEventAccess

        if not CGPreflightPostEventAccess():
            raise DiveError("请在系统设置中授予辅助功能权限")

    if cancelled():
        raise DiveError("会话已停止")

    screen_size = input_controller.get_screen_size() if hasattr(input_controller, "get_screen_size") else frame.size

    if isinstance(decision, Pointer):
        sx, sy = _scale_xy(frame, decision.x, decision.y, screen_size)
        if decision.action == "click":
            ok = input_controller.click(sx, sy)
        elif decision.action == "double":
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
        ok = input_controller.type_text(decision.text)
    elif isinstance(decision, Press):
        key = decision.key.strip().lower()
        if key not in SAFE_KEYS:
            raise DiveError(f"按键 {decision.key!r} 不在安全白名单内")
        ok = input_controller.press(key)
    else:
        raise DiveError(f"不支持的动作类型: {type(decision).__name__}")

    if ok is False:
        raise DiveError(f"动作 {decision.action} 执行失败，请检查辅助功能权限")
