"""基于 Skydive 视觉管线的按需屏幕理解适配器。

复用 `skydive_runtime` 的核心视觉能力供 `understand_screen` 工具统一调用：
1. 抓屏：复用 `primitives._grab_screen_image()`（macOS ImageGrab 短重试 + screencapture 兜底），
   并经 `vision_stream._resize_frame(..., STANDARD_FRAME_SIZE)` 缩放至 `1022×664` 后编码为 JPEG (quality=75)；
2. 视觉理解：复用 `DualModeVisionLLM.call_fast_action()`（自动解析 PetStore OpenRouter 或系统视觉 API、
   关闭思考低延迟流式、400 扩展字段自动降级、回环直连不污染系统代理）。
"""
from __future__ import annotations

import base64
import io
import time
from typing import Any, Dict, Optional, Tuple, List

import httpx
from PIL import Image, UnidentifiedImageError

from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM, _is_loopback_url
from modules.desktop_pet.skydive_runtime.primitives import _grab_screen_image
from modules.desktop_pet.skydive_runtime.vision_stream import STANDARD_FRAME_SIZE, _resize_frame
from utils.logger import setup_logger

logger = setup_logger("skydive_screen_understand")

_DEFAULT_JPEG_QUALITY = 75

_SYSTEM_PROMPT = (
    "你是纯视觉描述模块，只负责客观描述屏幕上实际可见的视觉内容，不具备人格。"
    "不给任何操作建议或引导（不说'你应该…'、不指导下一步、不提醒等待）。"
    "请用 2~4 句话客观描述当前屏幕：什么应用、主要界面、可见的关键标题或文字内容，"
    "以及画面布局、状态提示或整体氛围。"
)


def _encode_image_to_skydive_jpeg_b64(
    image: Image.Image,
    *,
    target_size: Tuple[int, int] = STANDARD_FRAME_SIZE,
    quality: int = _DEFAULT_JPEG_QUALITY,
) -> str:
    """按 Skydive 标准视觉分辨率（1022×664）缩放并编码为 JPEG base64。"""
    resized = _resize_frame(image.convert("RGB"), target_size)
    buf = io.BytesIO()
    q = max(1, min(95, int(quality)))
    resized.save(buf, format="JPEG", quality=q)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _prepare_skydive_jpeg_b64(
    screenshot_b64: str,
    *,
    quality: int = _DEFAULT_JPEG_QUALITY,
) -> Tuple[str, str]:
    """将输入的 base64 图像规范化为 Skydive 标准 1022×664 JPEG；非图像占位数据原样透传。"""
    raw_b64 = (screenshot_b64 or "").strip()
    if raw_b64.startswith("data:") and "," in raw_b64:
        raw_b64 = raw_b64.split(",", 1)[1].strip()
    try:
        raw_bytes = base64.b64decode(raw_b64)
        with Image.open(io.BytesIO(raw_bytes)) as img:
            return _encode_image_to_skydive_jpeg_b64(img, quality=quality), "image/jpeg"
    except (ValueError, OSError, UnidentifiedImageError):
        return raw_b64, "image/jpeg"


def skydive_capture_screen(*, quality: int = _DEFAULT_JPEG_QUALITY) -> str:
    """使用 Skydive 抓屏与 1022×664 JPEG 编码管线截取当前主屏，失败时回落通用截图。"""
    try:
        img = _grab_screen_image()
        return _encode_image_to_skydive_jpeg_b64(img, quality=quality)
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        logger.debug("[skydive_capture_screen] Skydive 抓屏失败，回落 utils.screen_capture: %s", exc)
        from utils.screen_capture import capture_screen

        return capture_screen() or ""


async def skydive_vision_understand(
    screenshot_b64: str,
    window_info: str = "",
    focus: str = "",
    *,
    llm: Optional[DualModeVisionLLM] = None,
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    """使用 Skydive `DualModeVisionLLM`（Fast 关思考流式）对屏幕截图做视觉理解。"""
    owns_llm = llm is None
    client = llm or DualModeVisionLLM(
        timeout_s=timeout_s,
        action_max_tokens=512,
        session_id="understand_screen",
    )
    try:
        cfg = client._resolve_config()
        if not cfg.get("base_url") or not cfg.get("fast_model"):
            return {"error": "视觉模型未配置：请设置视觉 API 地址与模型"}
        if not cfg.get("api_key") and not _is_loopback_url(cfg["base_url"]):
            return {"error": "视觉模型未配置 API Key"}

        img_b64, mime = _prepare_skydive_jpeg_b64(screenshot_b64)
        user_text = "请客观描述当前屏幕内容。"
        if window_info and window_info != "未知":
            user_text += f"\n当前前台应用：{window_info}"
        if focus:
            user_text += f"\n重点描述：{focus}"

        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img_b64}"}},
                ],
            },
        ]

        logger.info("[Skydive视觉理解] 开始分析屏幕（model=%s）...", cfg.get("fast_model", ""))
        t0 = time.perf_counter()
        result = await client.call_fast_action(messages)
        elapsed_ms = result.elapsed_ms or round((time.perf_counter() - t0) * 1000.0, 1)
        logger.info("[Skydive视觉理解] 分析完成 (%.1fms, ttft=%sms)", elapsed_ms, result.ttft_ms)

        understanding = (result.content or "").strip()
        if not understanding:
            return {"error": "视觉理解返回空内容"}

        method = f"skydive_fast:{result.model}" if result.model else "skydive_fast"
        out: Dict[str, Any] = {
            "understanding": understanding,
            "method": method,
            "elapsed_ms": elapsed_ms,
        }
        if result.ttft_ms is not None:
            out["ttft_ms"] = result.ttft_ms
        if result.usage:
            out["usage"] = result.usage
        return out
    except (httpx.HTTPError, RuntimeError, TimeoutError, OSError) as exc:
        logger.error("[Skydive视觉理解] 失败: %s", exc)
        return {"error": f"视觉理解失败: {exc}"}
    finally:
        if owns_llm:
            await client.aclose()
