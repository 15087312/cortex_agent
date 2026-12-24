"""
图像分析核心 - 仅支持云端多模态视觉 API（OpenAI / OpenRouter / DeepSeek / DashScope 等兼容接口）
"""
import base64
import io
import json
import random
from typing import Dict, Any, List, Optional, Tuple
from PIL import Image, ImageDraw
from utils.logger import setup_logger

logger = setup_logger("image_analyzer")

# 云端视觉分析输出 token 上限（思考模型如 deepseek-v4.1-flash 的推理会吃掉上千 token，
# 1000 会导致正文被腰斩或 content 为空，提高至 4096）
_VISION_MAX_OUTPUT_TOKENS = 4096
# UI 检测要输出一整屏元素的 JSON，思考模型（如 deepseek-v4.1-flash）的推理
# 会先吃掉上千 token；沿用 1000 会导致 content 为空、检测静默返回空列表。
_UI_DETECT_MAX_OUTPUT_TOKENS = 8192


class ImageAnalyzer:
    """图像分析器 - 云端 API 单例"""

    _instance: Optional['ImageAnalyzer'] = None  # 单例实例

# @link:block FnInfraDataProcessCoreImageAnalyzerNew_21f750 = Structure
    def __new__(cls, model_type: str = "auto", local_model: str = None):
        """单例工厂 — 返回已有实例，参数不匹配时记录警告"""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        else:
            if model_type != cls._instance._init_model_type:
                logger.warning(
                    f"ImageAnalyzer 已存在（model_type={cls._instance._init_model_type}），"
                    f"忽略新参数 model_type={model_type}；如需切换后端请调用 ensure_model_type()"
                )
        return cls._instance

# @link:block FnInfraDataProcessCoreImageAnalyzerInit_efb095 = Structure
    def __init__(
        self,
        model_type: str = "auto",
        local_model: str = None
    ):
        """初始化图像分析器（仅支持云端 API）"""
        if hasattr(self, '_init_done'):
            return

        self.model_type = model_type
        self._init_model_type = model_type
        self.local_model = local_model
        self.model: Any = None
        self.processor: Any = None
        self._initialized = False
        self._init_done = True

# @link:block Initialize_Guard = Guard
    async def initialize(self):
        """初始化云端视觉 API 后端"""
        if self._initialized:
            return

        if self.model_type in ("auto", "api"):
            self.model_type = self._detect_available_model()

        if self.model_type == "openai":
            await self._init_openai()
        elif self.model_type == "unavailable":
            logger.warning("云端视觉 API 未配置密钥，视觉分析不可用")
            # 不固化 _initialized=True，允许运行期配置密钥后自动重新探测生效
            self.model_type = self._init_model_type
            return
        else:
            raise ValueError(f"不支持的视觉后端类型（仅支持云端 API）: {self.model_type}")

        self._initialized = True
        logger.info(f"图像分析器初始化完成 (类型: {self.model_type})")

# @link:block Detect_Model_Guard = Guard
    def _detect_available_model(self) -> str:
        """仅使用云端视觉 API（已移除本地视觉模型加载）。"""
        from config.settings import settings

        if settings.effective_vision_api_key:
            return "openai"
        logger.warning("未配置云端视觉 API Key（VISION_API_KEY / OPENAI_API_KEY）")
        return "unavailable"

# @link:block FnInfraDataProcessCoreImageAnalyzerInitOpenai_60ca36 = Structure
    async def _init_openai(self):
        """初始化云端视觉 API"""
        from config.settings import settings
        api_url = settings.effective_vision_api_url
        api_key = settings.effective_vision_api_key
        model = settings.effective_vision_api_model
        if not api_key:
            logger.error("视觉 API 无 Key，不可用")
            self.model_type = "unavailable"
            return
        logger.info(f"视觉 API 初始化: model={model}, url={api_url}")

# @link:block FnInfraDataProcessCoreImageAnalyzerAnalyze_f4a2ab = Structure
    async def analyze(
        self,
        image_data: bytes,
        prompt: str = "详细描述这张图片",
        *,
        extra_images: Optional[List[bytes]] = None,
        model_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        分析图像（支持传入 extra_images 实现当前高清帧 + 多帧拼图联合推理）
        """
        if not self._initialized:
            await self.initialize()

        if self.model_type == "openai":
            return await self._analyze_openai(
                image_data,
                prompt,
                extra_images=extra_images,
                model_override=model_override,
            )
        return {
            "error": "视觉后端不可用：未配置云端 VISION_API_KEY",
            "description": "",
            "format": "unavailable"
        }

# @link:block FnInfraDataProcessCoreImageAnalyzerAnalyzeOpenai_115bcb = Structure
    async def _analyze_openai(
        self,
        image_data: bytes,
        prompt: str,
        *,
        extra_images: Optional[List[bytes]] = None,
        model_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """使用云端视觉 API 分析（OpenAI / DeepSeek / DashScope / 兼容接口）"""
        from config.settings import settings
        import openai
        import httpx

        all_images = [image_data] + [img for img in (extra_images or []) if img]
        images_b64 = [base64.b64encode(img).decode() for img in all_images]

        api_key = settings.effective_vision_api_key
        api_url = settings.effective_vision_api_url
        # 去除 base_url 尾部 /chat/completions，避免 openai SDK 再拼接导致双重路径 404
        # （与 config/providers/openai.py:76-78 的处理保持一致）
        api_url = api_url.rstrip("/")
        if api_url.endswith("/chat/completions"):
            api_url = api_url.rsplit("/chat/completions", 1)[0]
        model = (model_override or "").strip() or settings.effective_vision_api_model

        # 创建自定义 httpx client，避免 openai 库的 proxies 参数错误
        # 本地模型较慢时增加超时（300s = 5分钟）
        http_client = httpx.AsyncClient(timeout=300.0, trust_env=True)
        client = openai.AsyncOpenAI(
            api_key=api_key,
            base_url=api_url,
            http_client=http_client
        )

        try:
            # 检测 API 类型：仅 DeepSeek 原生格式走 base64 内联文本，OpenAI/DashScope(Qwen-VL)/OpenRouter 均走标准 image_url 数组
            api_format = str(getattr(settings, "VISION_API_FORMAT", "") or "").lower()
            is_deepseek = api_format == "deepseek" or (
                not api_format and "deepseek" in api_url.lower()
            )

            if is_deepseek:
                # DeepSeek: 使用 base64 图片内联在 content 中（支持多图顺序拼接）
                inline_imgs = "\n".join(
                    f"[image: data:image/jpeg;base64,{b64}]" for b64 in images_b64
                )
                messages: List[Dict[str, Any]] = [{
                    "role": "user",
                    "content": f"{inline_imgs}\n{prompt}"
                }]
            else:
                # OpenAI/DashScope: 使用标准多图 image_url 数组格式
                content_parts: List[Dict[str, Any]] = [
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
                    for b64 in images_b64
                ]
                content_parts.append({"type": "text", "text": prompt})
                messages = [{"role": "user", "content": content_parts}]

            create_kwargs: Dict[str, Any] = {
                "model": model,
                "messages": messages,
                "max_tokens": _VISION_MAX_OUTPUT_TOKENS,
            }
            # 与 _detect_ui_openai 一致：OpenRouter 思考模型降低推理强度，避免 content 被 reasoning 吃光
            if "openrouter" in api_url.lower():
                create_kwargs["extra_body"] = {"reasoning": {"effort": "low"}}
            response = await client.chat.completions.create(**create_kwargs)

            # 思考模型（如 Qwen3 / OpenRouter DeepSeek）可能把实际回复放在 reasoning_content / reasoning 而非 content
            message = response.choices[0].message
            description = message.content or ""
            if not description:
                description = getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None) or ""
                if not description and isinstance(getattr(message, "model_extra", None), dict):
                    description = str(
                        message.model_extra.get("reasoning")
                        or message.model_extra.get("reasoning_content")
                        or ""
                    )

            return {
                "description": description,
                "objects": [],
                "scene": "unknown",
                "colors": [],
                "format": api_format or ("deepseek" if is_deepseek else "openai"),
                "model": model,
                "image_count": len(all_images),
            }
        finally:
            await client.close()



# @link:block FnInfraDataProcessCoreImageAnalyzerDetectObjects_d893bd = Structure
    async def _detect_objects(self, image_data: bytes) -> List[Dict[str, Any]]:
        """目标检测（简化版）"""
        try:
            Image.open(io.BytesIO(image_data))
            return [
                {"label": "物体", "confidence": 0.9, "bbox": [0, 0, 100, 100]}
            ]
        except (OSError, ValueError, TypeError, KeyError):
            return []

# @link:block FnInfraDataProcessCoreImageAnalyzerClassifyScene_4c765a = Structure
    async def _classify_scene(self, image_data: bytes) -> str:
        """场景分类"""
        try:
            Image.open(io.BytesIO(image_data))
            return "场景"
        except (OSError, ValueError, TypeError, KeyError):
            return "unknown"

# @link:block FnInfraDataProcessCoreImageAnalyzerAnalyzeBase64_0fbe4d = Structure
    async def analyze_base64(
        self,
        image_b64: str,
        prompt: str = "详细描述这张图片"
    ) -> Dict[str, Any]:
        """分析Base64编码的图像"""
        image_data = base64.b64decode(image_b64)
        return await self.analyze(image_data, prompt)

# @link:block FnInfraDataProcessCoreImageAnalyzerClose_0a3779 = Structure
    async def close(self):
        """关闭模型"""
        if self.model is not None:
            del self.model
        self.model: Any = None
        self.processor: Any = None
        if hasattr(self, '_mlx_generate'):
            self._mlx_generate = None
        self._initialized = False
        self.model_type = self._init_model_type

# @link:block FnInfraDataProcessCoreImageAnalyzerEnsureModelType_6591c9 = Structure
    async def ensure_model_type(self, model_type: str) -> None:
        """确保使用指定后端，必要时重新初始化

        允许在运行时切换视觉后端（例如：本地模型失败后切换到 API）。
        如果当前后端与目标一致且已初始化，跳过。
        如果不一致，关闭当前模型后重新初始化。
        """
        if self._initialized and self.model_type == model_type:
            return
        if self._initialized:
            await self.close()
        self.model_type = model_type
        await self.initialize()

# @link:block FnInfraDataProcessCoreImageAnalyzerDetectUiElements_5f95e7 = Structure
    async def detect_ui_elements(
        self,
        image_data: bytes,
        element_types: List[str] = None
    ) -> Dict[str, Any]:
        """
        检测UI元素（按钮、输入框、图标等）
        
        Args:
            image_data: 图像数据
            element_types: 要检测的元素类型列表
        
        Returns:
            {
                "elements": [
                    {
                        "type": "button",
                        "text": "提交",
                        "bounds": {"x": 100, "y": 200, "width": 80, "height": 30},
                        "center": {"x": 140, "y": 215},
                        "colors": {"bg": "#3498db", "text": "#ffffff"},
                        "confidence": 0.95
                    },
                    ...
                ],
                "layout": {
                    "width": 1920,
                    "height": 1080,
                    "grid": "3x4"
                }
            }
        """
        if not self._initialized:
            await self.initialize()

        if self.model_type == "openai":
            return await self._detect_ui_openai(image_data, element_types or [])
        return await self._detect_ui_mock(image_data, element_types or [])

# @link:block FnInfraDataProcessCoreImageAnalyzerDetectUiMock_733158 = Structure
    async def _detect_ui_mock(
        self,
        image_data: bytes,
        element_types: List[str]
    ) -> Dict[str, Any]:
        """视觉后端不可用时的降级 UI 检测（返回空结果，不崩）

        此前 detect_ui_elements 的 else 分支调用此方法但类中未定义，
        视觉后端不可用时直接 AttributeError（非预期错误 bug，已修）。
        """
        return {"elements": [], "layout": {}, "mock": True, "error": "视觉后端不可用"}

# @link:block FnInfraDataProcessCoreImageAnalyzerDetectUiOpenai_78b8a9 = Structure
    async def _detect_ui_openai(
        self,
        image_data: bytes,
        element_types: List[str]
    ) -> Dict[str, Any]:
        """使用 OpenAI/DeepSeek 检测 UI 元素"""
        image_b64 = base64.b64encode(image_data).decode()

        from config.settings import settings
        import openai
        import httpx

        # 与 analyze()/_analyze_openai 共用「有效视觉配置」：VISION_* → OPENAI_* 回退。
        # 旧实现直接用 OPENAI_API_BASE_URL + IMAGE_MODEL_NAME：当独立配置了
        # VISION_API_URL/VISION_API_MODEL 时，会把 IMAGE_MODEL_NAME(gpt-4o) 发给
        # 不支持它的视觉端点（400 invalid_request_error），UI 检测因此静默返回空。
        api_key = settings.effective_vision_api_key
        api_url = settings.effective_vision_api_url
        # 去除 base_url 尾部 /chat/completions，避免 openai SDK 再拼接导致双重路径 404
        api_url = api_url.rstrip("/")
        if api_url.endswith("/chat/completions"):
            api_url = api_url.rsplit("/chat/completions", 1)[0]
        model = settings.effective_vision_api_model

        # 创建自定义 httpx client，避免 openai 库的 proxies 参数错误
        # 本地模型较慢时增加超时（300s = 5分钟）
        http_client = httpx.AsyncClient(timeout=300.0, trust_env=True)
        client = openai.AsyncOpenAI(
            api_key=api_key,
            base_url=api_url,
            http_client=http_client,
        )

        prompt = """你是纯视觉描述模块，只客观描述屏幕上实际可见的 UI 元素，不做任何评价、不给任何操作建议或引导。
分析这张截图，找出所有UI元素。输出JSON格式：
{"elements": [
  {"type":"button","text":"确定","bounds":[100,200,180,230],"colors":{"bg":"#2196F3","text":"#FFFFFF"}},
  {"type":"input","text":"","bounds":[50,100,300,140],"colors":{"bg":"#FFFFFF","border":"#CCCCCC"}}
]}

每行一个元素，bounds为[x1,y1,x2,y2]像素坐标。"""

        try:
            # 与 _analyze_openai 一致：仅 DeepSeek 原生格式走内联文本，OpenAI/DashScope(Qwen-VL) 均走标准 image_url 数组
            api_format = str(getattr(settings, "VISION_API_FORMAT", "") or "").lower()
            is_deepseek = api_format == "deepseek" or (
                not api_format and "deepseek" in api_url.lower()
            )

            if is_deepseek:
                # DeepSeek: 使用 base64 图片内联在 content 中
                messages: List[Dict[str, Any]] = [{
                    "role": "user",
                    "content": f"[image: data:image/jpeg;base64,{image_b64}]\n{prompt}"
                }]
            else:
                # OpenAI/DashScope: 使用标准 image_url 格式
                messages = [{
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                        {"type": "text", "text": prompt}
                    ]
                }]

            def _create(max_tokens: int):
                kwargs: Dict[str, Any] = {
                    "model": model, "messages": messages, "max_tokens": max_tokens,
                }
                # OpenRouter 上的思考模型支持降低推理强度，避免 content 被 reasoning 吃光
                if "openrouter" in api_url.lower():
                    kwargs["extra_body"] = {"reasoning": {"effort": "low"}}
                return client.chat.completions.create(**kwargs)

            def _content_of(resp) -> str:
                message = resp.choices[0].message
                text = message.content or ""
                if not text and hasattr(message, "reasoning_content"):
                    text = message.reasoning_content or ""
                return text.strip()

            content = _content_of(await _create(_UI_DETECT_MAX_OUTPUT_TOKENS))
            if not content:
                # 思考模型偶尔把预算全用在 reasoning 上：重试一次并加倍预算
                content = _content_of(await _create(_UI_DETECT_MAX_OUTPUT_TOKENS * 2))
            if not content:
                return await self._detect_ui_mock(image_data, element_types)

            # 模型常给 JSON 套 ```json 围栏；预算耗尽时可能没有闭合围栏
            if content.startswith("```"):
                content = content[3:]
                if content.lower().startswith("json"):
                    content = content[4:]
                content = content.split("```", 1)[0].strip()

            try:
                return json.loads(content)
            except (json.JSONDecodeError, TypeError, ValueError):
                # 围栏外若还有说明文字，截取最外层 JSON 对象再试
                start, end = content.find("{"), content.rfind("}")
                if start >= 0 and end > start:
                    try:
                        return json.loads(content[start:end + 1])
                    except (json.JSONDecodeError, TypeError, ValueError) as _exc:
                        logger.warning("[_detect_ui_openai] 模型返回 JSON 解析失败，回退 mock: %s", _exc)
                return await self._detect_ui_mock(image_data, element_types)
        finally:
            await client.close()



# @link:block FnInfraDataProcessCoreImageAnalyzerEstimateGrid_01607c = Structure
    def _estimate_grid(self, width: int, height: int) -> str:
        """估算布局网格"""
        cols = max(1, round(width / 400))
        rows = max(1, round(height / 300))
        return f"{cols}x{rows}"

# @link:block FnInfraDataProcessCoreImageAnalyzerDrawElements_d549cc = Structure
    def draw_elements(
        self,
        image_data: bytes,
        elements: List[Dict],
        output_path: str = None
    ) -> bytes:
        """
        在图像上绘制UI元素标注
        
        Args:
            image_data: 原始图像
            elements: UI元素列表
            output_path: 输出文件路径
        
        Returns:
            标注后的图像字节
        """
        try:
            image = Image.open(io.BytesIO(image_data)).convert("RGB")
            draw = ImageDraw.Draw(image)
            
            type_colors = {
                "button": "#e74c3c",
                "input": "#3498db",
                "text": "#2ecc71",
                "icon": "#9b59b6",
                "link": "#f39c12",
                "container": "#95a5a6"
            }
            
            for elem in elements:
                bounds = elem.get("bounds")
                if isinstance(bounds, (list, tuple)) and len(bounds) >= 4:
                    x1, y1, x2, y2 = bounds[0], bounds[1], bounds[2], bounds[3]
                elif isinstance(bounds, dict):
                    x1 = bounds.get("x", 0)
                    y1 = bounds.get("y", 0)
                    x2 = x1 + bounds.get("width", 50)
                    y2 = y1 + bounds.get("height", 30)
                else:
                    continue
                
                color = type_colors.get(elem.get("type", "text"), "#ffffff")
                
                draw.rectangle([x1, y1, x2, y2], outline=color, width=2)
                
                label = f"{elem.get('type', '?')} | {elem.get('text', '')}"
                if len(label) > 25:
                    label = label[:22] + "..."
                draw.text((x1 + 5, y1 + 5), label, fill=color)
            
            if output_path:
                image.save(output_path)
            
            output = io.BytesIO()
            image.save(output, format="PNG")
            return output.getvalue()
            
        except Exception as e:
            logger.error(f"绘制UI元素失败: {e}")
            return image_data

    async def analyze_with_coordinates(
        self,
        image_data: bytes,
        query: str = "详细描述这张图片，包含所有UI元素的位置和颜色",
    ) -> Dict[str, Any]:
        """结合自然语言查询与 UI 元素检测，返回问答描述与坐标信息。"""
        analysis = await self.analyze(image_data, prompt=query)
        elements = await self.detect_ui_elements(image_data)
        coords = None
        if isinstance(elements, list) and elements:
            first = elements[0]
            if isinstance(first, dict):
                if isinstance(first.get("center"), dict):
                    coords = first["center"]
                elif isinstance(first.get("bounds"), (list, tuple)) and len(first["bounds"]) >= 4:
                    b = first["bounds"]
                    coords = {"x": int((b[0] + b[2]) / 2), "y": int((b[1] + b[3]) / 2)}
        return {
            "answer": analysis.get("description", "") if isinstance(analysis, dict) else str(analysis),
            "elements": elements,
            "coordinates": coords,
        }

# @link:block FnInfraDataProcessCoreImageAnalyzerGetClickPoint_47467a = Structure
    @staticmethod
    def get_click_point(
        element: Dict[str, Any],
        offset_range: int = 5,
        random_seed: int = None
    ) -> Tuple[int, int]:
        """
        获取点击坐标（带随机偏移，防止被检测）
        
        Args:
            element: UI元素
            offset_range: 偏移范围（像素），默认5像素
            random_seed: 随机种子（用于调试）
        
        Returns:
            (x, y) 点击坐标
        """
        if random_seed is not None:
            random.seed(random_seed)
        
        center = element.get("center", {})
        cx = center.get("x", 0)
        cy = center.get("y", 0)
        
        offset_x = random.randint(-offset_range, offset_range)
        offset_y = random.randint(-offset_range, offset_range)
        
        return (cx + offset_x, cy + offset_y)

# @link:block FnInfraDataProcessCoreImageAnalyzerFindElementByText_766d7a = Structure
    @staticmethod
    def find_element_by_text(
        elements: List[Dict],
        text: str,
        element_type: str = None
    ) -> Optional[Dict[str, Any]]:
        """
        根据文字查找UI元素
        
        Args:
            elements: UI元素列表
            text: 要查找的文字
            element_type: 元素类型过滤
        
        Returns:
            匹配的UI元素，未找到返回None
        """
        for elem in elements:
            if element_type and elem.get("type") != element_type:
                continue
            elem_text = elem.get("text", "")
            if text in elem_text or elem_text in text:
                return elem
        return None

# @link:block FnInfraDataProcessCoreImageAnalyzerFindElementByColor_e027b4 = Structure
    @staticmethod
    def find_element_by_color(
        elements: List[Dict],
        color_hex: str
    ) -> Optional[Dict[str, Any]]:
        """
        根据颜色查找UI元素
        
        Args:
            elements: UI元素列表
            color_hex: 颜色值，如 "#3498db"
        
        Returns:
            匹配的UI元素
        """
        for elem in elements:
            colors = elem.get("colors", {})
            if any(color_hex in str(v) for v in colors.values()):
                return elem
        return None


_default_analyzer: Optional[ImageAnalyzer] = None


# @link:block FnInfraDataProcessCoreImageAnalyzerGetDefaultAnalyzer_f9284a = Structure
async def get_default_analyzer() -> ImageAnalyzer:
    """获取默认分析器单例"""
    global _default_analyzer
    if _default_analyzer is None:
        _default_analyzer = ImageAnalyzer()
        await _default_analyzer.initialize()
    return _default_analyzer
