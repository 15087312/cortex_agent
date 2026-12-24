# @link:block OutputAPI_Emit = Emit · Tool · Throttle
"""
输出 API - 文字、语音、键鼠控制、UI交互

提供：
1. 文字/语音输出
2. 鼠标键盘控制
3. UI元素检测和交互
4. 屏幕操作
"""
import asyncio
from fastapi import Depends,  APIRouter, Body, Query
from infra.auth import require_api_key
from typing import List, Literal, Optional
from pydantic import BaseModel, Field, field_validator

from infra.errors import AppError, ErrorCode
from modules.output_system import OutputSystem
from modules.output_system.input_controller import input_controller
from modules.output_system.ui_interactor import ui_interactor

router = APIRouter(prefix="/output", tags=["输出"],
    dependencies=[Depends(require_api_key)],
)


# ========== 请求模型 ==========

class MouseMoveRequest(BaseModel):
    x: int = Field(..., ge=-16384, le=32768)
    y: int = Field(..., ge=-16384, le=32768)
    duration: float = Field(0.3, ge=0.0, le=10.0)


class MouseClickRequest(BaseModel):
    x: Optional[int] = Field(None, ge=-16384, le=32768)
    y: Optional[int] = Field(None, ge=-16384, le=32768)
    button: Literal["left", "right", "middle"] = "left"
    clicks: int = Field(1, ge=1, le=5)


class MouseDragRequest(BaseModel):
    start_x: int = Field(..., ge=-16384, le=32768)
    start_y: int = Field(..., ge=-16384, le=32768)
    end_x: int = Field(..., ge=-16384, le=32768)
    end_y: int = Field(..., ge=-16384, le=32768)
    duration: float = Field(0.5, ge=0.0, le=10.0)


class KeyboardPressRequest(BaseModel):
    key: str = Field(..., min_length=1, max_length=32)


class KeyboardTypeRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    interval: float = Field(0.05, ge=0.0, le=1.0)


class HotkeyRequest(BaseModel):
    keys: List[str] = Field(..., min_length=1, max_length=6)

    @field_validator("keys")
    @classmethod
    def _validate_keys(cls, v: List[str]) -> List[str]:
        for k in v:
            if not k or len(k) > 32:
                raise ValueError("按键名称长度必须在 1~32 之间")
        return v


class UIClickRequest(BaseModel):
    x: Optional[int] = Field(None, ge=-16384, le=32768)
    y: Optional[int] = Field(None, ge=-16384, le=32768)
    element_type: Optional[str] = Field(None, max_length=64)
    element_text: Optional[str] = Field(None, max_length=200)
    random_offset: bool = True
    offset_range: int = Field(5, ge=0, le=50)


# ========== 文字/语音输出 ==========

# @link:block FnModulesOutputSystemApiTextOutput_6d2587 = Structure
@router.post("/text")
async def text_output(text: str = Body(..., embed=True, min_length=1, max_length=10000)):
    """文字输出接口"""
    try:
        output_system = OutputSystem()
        output_system.output_text(text, stream=False)
        return {"success": True, "data": {"output": text}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiSpeechOutput_7c1f8a = Structure
@router.post("/speech")
async def speech_output(text: str = Body(..., embed=True, min_length=1, max_length=5000)):
    """语音输出接口 — 文本转语音（TTS）"""
    try:
        output_system = OutputSystem()
        output_system.output_text(text)

        from modules.output_system.tts import TTSEngine
        from config.settings import settings
        engine = TTSEngine()
        audio_path = await engine.synthesize(text)
        if not audio_path and engine.enabled and getattr(settings, "OUTPUT_TTS_BACKEND", "local") == "local":
            # edge-tts 受限/403 时回退本地神经或系统语音（Kokoro → Piper → say）
            from modules.desktop_pet.voice import tts as _local_tts
            for _fn in (_local_tts._synth_kokoro, _local_tts._synth_piper, _local_tts._synth_say):
                audio_path = await asyncio.to_thread(_fn, text)
                if audio_path:
                    break
        if audio_path:
            from pathlib import Path as _Path
            audio_url = f"/audio/{_Path(audio_path).name}"
            return {"success": True, "data": {"audio_url": audio_url, "text": text, "message": "TTS 合成成功"}}
        return {"success": True, "data": {"audio_url": None, "text": text, "message": "TTS 未启用或合成失败（请检查 OUTPUT_TTS_ENABLED、本地语音模型或云端 TTS 配置）"}}
    except Exception:
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# ========== 鼠标控制 ==========

# @link:block FnModulesOutputSystemApiMouseMove_8b0de6 = Structure
@router.post("/mouse/move")
async def mouse_move(request: MouseMoveRequest):
    """移动鼠标到指定位置"""
    try:
        success = input_controller.move_to(request.x, request.y, request.duration)
        return {
            "success": success,
            "data": {"x": request.x, "y": request.y, "action": "move_to"}
        }
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiMouseClick_3dff76 = Structure
@router.post("/mouse/click")
async def mouse_click(request: MouseClickRequest):
    """点击鼠标"""
    try:
        success = input_controller.click(request.x, request.y, button=request.button, clicks=request.clicks)
        pos_x = request.x if request.x is not None else 0
        pos_y = request.y if request.y is not None else 0
        return {
            "success": success,
            "data": {"x": pos_x, "y": pos_y, "action": f"click_{request.button}_{request.clicks}x"}
        }
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiMouseDoubleClick_f1724b = Structure
@router.post("/mouse/double-click")
async def mouse_double_click(
    x: Optional[int] = Query(None, ge=-16384, le=32768),
    y: Optional[int] = Query(None, ge=-16384, le=32768),
):
    """双击"""
    try:
        success = input_controller.double_click(x, y)
        return {"success": success, "data": {"x": x or 0, "y": y or 0, "action": "double_click"}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiMouseRightClick_0e397d = Structure
@router.post("/mouse/right-click")
async def mouse_right_click(
    x: Optional[int] = Query(None, ge=-16384, le=32768),
    y: Optional[int] = Query(None, ge=-16384, le=32768),
):
    """右键点击"""
    try:
        success = input_controller.right_click(x, y)
        return {"success": success, "data": {"x": x or 0, "y": y or 0, "action": "right_click"}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiMouseScroll_0b2a96 = Structure
@router.post("/mouse/scroll")
async def mouse_scroll(
    clicks: int = Body(..., ge=-100, le=100),
    x: Optional[int] = Query(None, ge=-16384, le=32768),
    y: Optional[int] = Query(None, ge=-16384, le=32768),
):
    """滚动鼠标"""
    try:
        success = input_controller.scroll(clicks, x, y)
        return {"success": success, "data": {"clicks": clicks}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiMouseDrag_363084 = Structure
@router.post("/mouse/drag")
async def mouse_drag(request: MouseDragRequest):
    """拖拽操作"""
    try:
        success = input_controller.drag(request.start_x, request.start_y, request.end_x, request.end_y, request.duration)
        return {"success": success, "data": {"x": request.end_x, "y": request.end_y, "action": "drag"}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiGetMousePosition_7d23e0 = Structure
@router.get("/mouse/position")
async def get_mouse_position():
    """获取当前鼠标位置"""
    try:
        x, y = input_controller.get_current_position()
        return {"success": True, "data": {"x": x, "y": y}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# ========== 键盘控制 ==========

# @link:block FnModulesOutputSystemApiKeyboardPress_a89857 = Structure
@router.post("/keyboard/press")
async def keyboard_press(request: KeyboardPressRequest):
    """按下按键"""
    try:
        success = input_controller.press(request.key)
        return {"success": success, "data": {"key": request.key, "action": "press"}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiKeyboardType_f4847b = Structure
@router.post("/keyboard/type")
async def keyboard_type(request: KeyboardTypeRequest):
    """输入文本"""
    try:
        success = input_controller.typewrite(request.text, request.interval)
        return {"success": success, "data": {"text": request.text, "length": len(request.text)}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiKeyboardHotkey_f66871 = Structure
@router.post("/keyboard/hotkey")
async def keyboard_hotkey(request: HotkeyRequest):
    """组合键"""
    try:
        success = input_controller.hotkey(*request.keys)
        return {"success": success, "data": {"keys": request.keys}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiKeyboardKeyDown_99f8fd = Structure
@router.post("/keyboard/key-down")
async def keyboard_key_down(key: str = Body(..., embed=True, min_length=1, max_length=32)):
    """按住按键"""
    try:
        success = input_controller.key_down(key)
        return {"success": success, "data": {"key": key}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiKeyboardKeyUp_99de92 = Structure
@router.post("/keyboard/key-up")
async def keyboard_key_up(key: str = Body(..., embed=True, min_length=1, max_length=32)):
    """释放按键"""
    try:
        success = input_controller.key_up(key)
        return {"success": success, "data": {"key": key}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# ========== UI交互 ==========

# @link:block FnModulesOutputSystemApiUiScreenshot_222fb8 = Structure
@router.post("/ui/screenshot")
async def ui_screenshot(
    x: Optional[int] = Query(None, ge=-16384, le=32768),
    y: Optional[int] = Query(None, ge=-16384, le=32768),
    width: Optional[int] = Query(None, ge=1, le=16384),
    height: Optional[int] = Query(None, ge=1, le=16384),
):
    """截图"""
    try:
        region = (x, y, width, height) if all(v is not None for v in [x, y, width, height]) else None
        screenshot = ui_interactor.capture_screen(region)
        
        if screenshot:
            import base64
            return {"success": True, "data": base64.b64encode(screenshot).decode(), "format": "base64_png"}
        return {"success": False, "message": "截图失败"}
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiUiDetectElements_b1139f = Structure
@router.post("/ui/detect")
async def ui_detect_elements(
    element_types: str = Query(None, description="逗号分隔: button,input,icon")
):
    """检测UI元素"""
    try:
        types = element_types.split(",") if element_types else None
        elements = await ui_interactor.detect_ui_elements(element_types=types)
        
        return {
            "success": True,
            "data": {
                "elements": [
                    {
                        "type": e.element_type,
                        "text": e.text,
                        "bounds": {"x": e.x, "y": e.y, "width": e.width, "height": e.height},
                        "center": {"x": e.center_x, "y": e.center_y},
                        "confidence": e.confidence
                    }
                    for e in elements
                ],
                "count": len(elements)
            }
        }
    except Exception:
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiUiClick_269212 = Structure
@router.post("/ui/click")
async def ui_click(request: UIClickRequest):
    """点击UI元素或指定位置"""
    try:
        if request.element_text:
            result = await ui_interactor.find_and_click(request.element_text, request.element_type)
        elif request.x is not None and request.y is not None:
            result = ui_interactor.click_at_position(request.x, request.y, request.random_offset, request.offset_range)
        else:
            pos = input_controller.get_current_position()
            result = ui_interactor.click_at_position(pos[0], pos[1], request.random_offset, request.offset_range)
        
        return {
            "success": result.success,
            "data": {"x": result.x, "y": result.y, "element": result.element, "mode": result.mode},
            "message": result.message if result.message else None
        }
    except Exception:
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiUiHover_30dfaa = Structure
@router.post("/ui/hover")
async def ui_hover(
    x: int = Body(..., ge=-16384, le=32768),
    y: int = Body(..., ge=-16384, le=32768),
):
    """悬停到指定位置"""
    try:
        success = input_controller.move_to(x, y, duration=0.3)
        return {"success": success, "data": {"x": x, "y": y}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# @link:block FnModulesOutputSystemApiUiType_91b4d3 = Structure
@router.post("/ui/type")
async def ui_type(
    text: str = Body(..., min_length=1, max_length=2000),
    x: Optional[int] = Query(None, ge=-16384, le=32768),
    y: Optional[int] = Query(None, ge=-16384, le=32768),
):
    """在指定位置输入文本"""
    try:
        if x is not None and y is not None:
            input_controller.click(x, y)
            await asyncio.sleep(0.1)
        
        success = input_controller.typewrite(text)
        return {"success": success, "data": {"text": text}}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        raise AppError(ErrorCode.INTERNAL_ERROR, "输出系统错误")


# ========== 控制 ==========

# @link:block FnModulesOutputSystemApiPauseController_4cf929 = Structure
@router.post("/controller/pause")
async def pause_controller():
    """暂停控制器"""
    input_controller.pause()
    return {"success": True, "data": {"message": "控制器已暂停"}}


# @link:block FnModulesOutputSystemApiResumeController_0bb6c6 = Structure
@router.post("/controller/resume")
async def resume_controller():
    """恢复控制器"""
    input_controller.resume()
    return {"success": True, "data": {"message": "控制器已恢复"}}


# ========== 状态 ==========

# @link:block FnModulesOutputSystemApiGetStatus_ec7049 = Structure
@router.get("/status")
async def get_status():
    """获取输出模块状态"""
    controller_status = input_controller.get_status()
    is_paused = bool(isinstance(controller_status, dict) and controller_status.get("paused"))
    
    return {
        "success": True,
        "data": {
            "module": "output",
            "status": "degraded" if is_paused else "healthy",
            "capabilities": ["text", "speech", "mouse_control", "keyboard_control", "ui_interaction", "screen_capture"],
            "controller": controller_status
        }
    }
