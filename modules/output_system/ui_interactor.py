"""
UI交互器 - 基于图像分析的UI元素检测和点击

功能：
1. 屏幕截图
2. UI元素检测（按钮、输入框等）
3. 基于元素位置点击
4. 随机偏移（模拟人类行为）
"""
import io
import re
import sys
import time
import random
from typing import Any, List, Optional, Tuple
from dataclasses import dataclass
from .input_controller import input_controller
from utils.logger import setup_logger

logger = setup_logger("ui_interactor")


@dataclass
class UIElement:
    """UI元素"""
    element_type: str
    text: str = ""
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    confidence: float = 0.0
    center_x: int = 0
    center_y: int = 0
    
# @link:block FnModulesOutputSystemUiInteractorRandomOffset_f6295b = Structure
    def random_offset(self, offset_range: int = 5) -> Tuple[int, int]:
        """生成随机偏移的点击坐标"""
        cx = self.center_x + random.randint(-offset_range, offset_range)
        cy = self.center_y + random.randint(-offset_range, offset_range)
        return cx, cy


@dataclass
class ClickResult:
    """点击结果"""
    success: bool
    element: str
    x: int
    y: int
    mode: str
    message: str = ""


class UIInteractor:
    """
    UI交互器
    
    基于图像分析的UI自动化，支持：
    - 截图
    - UI元素检测
    - 智能点击
    """
    
# @link:block FnModulesOutputSystemUiInteractorInit_665b2f = Structure
    def __init__(
        self,
        controller=None,
        image_analyzer=None,
        confidence_threshold: float = 0.7
    ):
        self.controller = controller
        self.image_analyzer = image_analyzer
        self.confidence_threshold = confidence_threshold
        
        self._init_dependencies()
    
# @link:block FnModulesOutputSystemUiInteractorInitDependencies_b695a3 = Structure
    @staticmethod
    def _parse_bounds(bounds: Any) -> Tuple[int, int, int, int]:
        """解析视觉模型返回的 bounds，兼容 ``[x1,y1,x2,y2]`` 与 ``{x,y,width,height}``"""
        try:
            if isinstance(bounds, (list, tuple)) and len(bounds) >= 4:
                x1, y1, x2, y2 = (int(float(bounds[0])), int(float(bounds[1])),
                                  int(float(bounds[2])), int(float(bounds[3])))
                return x1, y1, max(0, x2 - x1), max(0, y2 - y1)
            if isinstance(bounds, dict):
                return (int(float(bounds.get("x", 0))), int(float(bounds.get("y", 0))),
                        int(float(bounds.get("width", 0))), int(float(bounds.get("height", 0))))
        except (TypeError, ValueError) as _exc:
            logger.debug("[_parse_bounds] 忽略 (TypeError, ValueError): %s", _exc)
        return 0, 0, 0, 0

    @staticmethod
    def _screen_scale(image_data: bytes) -> float:
        """截图会被缩放到 1280px 宽，检测坐标需换算回真实屏幕坐标才能点准"""
        try:
            from PIL import Image
            import pyautogui
            with Image.open(io.BytesIO(image_data)) as img:
                shot_width = img.width
            real_width = pyautogui.size().width
            if shot_width > 0 and real_width > shot_width:
                return real_width / shot_width
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.warning(f"屏幕缩放比例计算失败，按 1.0 处理，点击坐标可能偏移: {e}")
        return 1.0

    def _init_dependencies(self) -> None:
        """初始化依赖"""
        if self.controller is None:
            try:
                from modules.output_system.input_controller import InputController
                self.controller = InputController()
            except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
                logger.warning(f"无法初始化输入控制器: {e}")
        
        if self.image_analyzer is None:
            try:
                from infra.data_process.core.image_analyzer import ImageAnalyzer
                self.image_analyzer = ImageAnalyzer()
            except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
                logger.warning(f"无法初始化图像分析器: {e}")
    
# @link:block FnModulesOutputSystemUiInteractorCaptureScreen_2152ef = Structure
    def capture_screen(self, region: Tuple[int, int, int, int] = None) -> Optional[bytes]:
        """截图（统一走 screen_capture：macOS 上避免 PyAutoGUI 的 ImageGrab X11 错误）"""
        from utils.screen_capture import SCREENSHOT_ENABLED, capture_screen_bytes
        if not SCREENSHOT_ENABLED:
            return None
        return capture_screen_bytes(max_width=1280, region=region)
    
# @link:block FnModulesOutputSystemUiInteractorFindElementByImage_0868b3 = Structure
    def find_element_by_image(
        self,
        template_path: str,
        confidence: float = 0.8
    ) -> Optional[Tuple[int, int]]:
        """通过模板图像查找元素"""
        from utils.screen_capture import SCREENSHOT_ENABLED
        if not SCREENSHOT_ENABLED:
            return None
        try:
            import pyautogui
            
            location = pyautogui.locateOnScreen(template_path, confidence=confidence)
            
            if location:
                center = pyautogui.center(location)
                return (center.x, center.y)
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.error(f"查找图像失败: {e}")
        return None
    
# @link:block FnModulesOutputSystemUiInteractorFindAllElementsByImage_743d5c = Structure
    def find_all_elements_by_image(
        self,
        template_path: str,
        confidence: float = 0.8
    ) -> List[Tuple[int, int]]:
        """查找所有匹配的图像"""
        from utils.screen_capture import SCREENSHOT_ENABLED
        if not SCREENSHOT_ENABLED:
            return []
        results = []
        try:
            import pyautogui
            
            for location in pyautogui.locateAllOnScreen(template_path, confidence=confidence):
                center = pyautogui.center(location)
                results.append((center.x, center.y))
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.error(f"查找图像失败: {e}")
        return results
    
# @link:block FnModulesOutputSystemUiInteractorDetectUiElements_29c7e8 = Structure
    async def detect_ui_elements(
        self,
        image_data: bytes = None,
        element_types: List[str] = None
    ) -> List[UIElement]:
        """检测UI元素"""
        captured = image_data is None
        if captured:
            image_data = self.capture_screen()

        if image_data is None or self.image_analyzer is None:
            return []

        try:
            analyzer = self.image_analyzer
            if hasattr(analyzer, "initialize") and not getattr(analyzer, "_initialized", True):
                await analyzer.initialize()

            result = await analyzer.detect_ui_elements(image_data, element_types)

            # 内部截图被缩小过，换算回真实屏幕坐标（外部传入图片不做换算）
            scale = self._screen_scale(image_data) if captured else 1.0
            elements = []
            for item in result.get("elements", []):
                x, y, w, h = self._parse_bounds(item.get("bounds", {}))
                if scale != 1.0:
                    x, y = int(x * scale), int(y * scale)
                    w, h = int(w * scale), int(h * scale)
                    # 视觉模型偶尔给出超出屏幕的幻觉坐标，裁剪到真实屏幕范围
                    try:
                        import pyautogui
                        screen_size = pyautogui.size()
                        screen_w, screen_h = screen_size.width, screen_size.height
                        x = max(0, min(x, screen_w))
                        y = max(0, min(y, screen_h))
                        w = max(0, min(w, screen_w - x))
                        h = max(0, min(h, screen_h - y))
                    except (ImportError, OSError, RuntimeError) as _exc:
                        logger.debug("[detect_ui_elements] 获取屏幕尺寸跳过裁剪: %s", _exc)

                element = UIElement(
                    element_type=item.get("type", "unknown"),
                    text=item.get("text", ""),
                    x=x, y=y, width=w, height=h,
                    confidence=item.get("confidence", 0.0),
                    center_x=x + w // 2,
                    center_y=y + h // 2
                )
                elements.append(element)

            return elements
        except Exception as e:
            logger.error(f"检测UI元素失败: {e}")
        return []
    
# @link:block FnModulesOutputSystemUiInteractorClickElement_8dc2fb = Structure
    def click_element(
        self,
        element: UIElement,
        random_offset: bool = True,
        offset_range: int = 5
    ) -> ClickResult:
        """点击UI元素"""
        if self.controller is None:
            return ClickResult(
                success=False,
                element=element.element_type,
                x=0, y=0,
                mode="unknown",
                message="控制器未初始化"
            )
        
        if random_offset:
            x, y = element.random_offset(offset_range)
        else:
            x, y = element.center_x, element.center_y
        
        success = self.controller.click(x, y)
        
        return ClickResult(
            success=success,
            element=f"{element.element_type}: {element.text}",
            x=x, y=y,
            mode="real",
            message="" if success else "点击失败"
        )
    
# @link:block FnModulesOutputSystemUiInteractorClickAtPosition_2f4c72 = Structure
    def click_at_position(
        self,
        x: int,
        y: int,
        random_offset: bool = True,
        offset_range: int = 5
    ) -> ClickResult:
        """点击指定位置"""
        if self.controller is None:
            return ClickResult(
                success=False,
                element="position",
                x=0, y=0,
                mode="unknown",
                message="控制器未初始化"
            )
        
        if random_offset:
            x += random.randint(-offset_range, offset_range)
            y += random.randint(-offset_range, offset_range)
        
        success = self.controller.click(x, y)
        
        return ClickResult(
            success=success,
            element="position",
            x=x, y=y,
            mode="real",
            message="" if success else "点击失败"
        )
    
# @link:block FnModulesOutputSystemUiInteractorFindAndClick_581f0b = Structure
    async def find_and_click(
        self,
        text: str,
        element_type: str = None,
        wait_time: float = 1.0
    ) -> ClickResult:
        """查找包含指定文本的真实 UI 元素并点击（截图 → 视觉检测 → 文本匹配 → 点击）"""
        import asyncio

        logger.info(f"查找并点击: {text}")
        if wait_time > 0:
            await asyncio.sleep(wait_time)

        needle = (text or "").strip().lower()
        if not needle:
            return ClickResult(success=False, element=text, x=0, y=0,
                               mode="text", message="元素文本为空")

        try:
            elements = await self.detect_ui_elements(
                element_types=[element_type] if element_type else None
            )
        except Exception as e:
            logger.error(f"查找元素「{text}」失败: {e}")
            return ClickResult(success=False, element=text, x=0, y=0,
                               mode="text", message=f"UI 元素检测失败: {e}")

        if not elements:
            return ClickResult(success=False, element=text, x=0, y=0,
                               mode="text", message="未检测到 UI 元素")

        # 精确匹配优先，其次子串匹配（忽略大小写/首尾空白）
        target = next((e for e in elements if e.text and e.text.strip().lower() == needle), None)
        if target is None:
            target = next((e for e in elements if e.text and needle in e.text.strip().lower()), None)
        if target is None:
            # 视觉模型每次识别的文案可能略有出入（如 "ai_backend — PyCharm" vs "AI_backend"），
            # 用关键词重合度兜底，仍以精确/子串优先，避免误点。
            tokens = [t for t in re.split(r"[\s\-_—·/]+", needle) if len(t) >= 2]
            if tokens:
                scored = [
                    (sum(1 for t in tokens if t in (e.text or "").lower()), e)
                    for e in elements if e.text
                ]
                best_score, best = max(scored, key=lambda item: item[0], default=(0, None))
                if best_score > 0:
                    target = best
        if target is None:
            seen = ", ".join((e.text or e.element_type) for e in elements[:10])
            return ClickResult(success=False, element=text, x=0, y=0, mode="text",
                               message=f"未找到文本为「{text}」的元素（检测到: {seen}）")

        clicked = self.click_element(target)
        label = f"{target.element_type}: {target.text}" if target.text else target.element_type
        return ClickResult(
            success=clicked.success,
            element=label,
            x=clicked.x, y=clicked.y,
            mode="text",
            message=clicked.message,
        )
    
# @link:block FnModulesOutputSystemUiInteractorTypeAtElement_41b9b4 = Structure
    def type_at_element(
        self,
        element: UIElement,
        text: str,
        clear_first: bool = False
    ) -> bool:
        """在元素位置输入文本"""
        if self.controller is None:
            return False
        
        x, y = element.center_x, element.center_y
        
        self.controller.click(x, y)
        time.sleep(0.1)
        
        if clear_first:
            # 全选快捷键按平台区分：macOS 用 cmd，Windows/Linux 用 ctrl
            modifier = 'cmd' if sys.platform == 'darwin' else 'ctrl'
            self.controller.hotkey(modifier, 'a')
            time.sleep(0.05)
            self.controller.press('backspace')
            time.sleep(0.05)
        
        return self.controller.typewrite(text)
    
# @link:block FnModulesOutputSystemUiInteractorHoverElement_033275 = Structure
    def hover_element(self, element: UIElement) -> bool:
        """悬停到元素"""
        if self.controller is None:
            return False
        
        x, y = element.center_x, element.center_y
        result = self.controller.move_to(x, y, duration=0.2)
        return bool(result.success) if hasattr(result, "success") else bool(result)
    
# @link:block FnModulesOutputSystemUiInteractorScrollAtElement_52f6f5 = Structure
    def scroll_at_element(
        self,
        element: UIElement,
        clicks: int
    ) -> bool:
        """在元素位置滚动"""
        if self.controller is None:
            return False
        
        return self.controller.scroll(clicks, element.center_x, element.center_y)


# 全局实例复用输出 API 的惰性控制器，避免挂载路由时初始化桌面硬件。
ui_interactor = UIInteractor(controller=input_controller)
