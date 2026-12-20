"""当前回合图片上下文 — 把用户上传的图片透传给本轮多模型请求（直连多模态 + 跨层委派）。

两级作用域：
1. contextvar (`set_turn_images` / `get_turn_images` / `clear_turn_images`)：
   随 `asyncio.create_task` 复制到当前 LLM 请求，ModelClient 序列化时读取并立即清除，
   避免同一回合 ReAct 循环重复附图。
2. 会话回合缓存 (`set_session_turn_images` / `get_session_turn_images` / `clear_session_turn_images`)：
   在 agent 编排回合期间保存本回合原始图片列表与共享视觉描述，使被 `delegate_task`
   唤醒的主管（medium）与专家（small）能够按各自层级的 `*_MODEL_ENABLE_IMAGE` 开关
   决定直传原图还是复用文本描述；回合结束即清理，不跨回合残留。
"""
import contextvars
import threading
from typing import Dict, List, Optional

_turn_images: contextvars.ContextVar = contextvars.ContextVar(
    "cortex_turn_images", default=None
)

_session_images_lock = threading.Lock()
_session_turn_images: Dict[str, Dict[str, object]] = {}


# @link:block FnModulesThinkingTurnImagesSetTurnImages_e2087f = Structure
def set_turn_images(images: Optional[List[str]]) -> None:
    """设置当前回合的图片 dataURL 列表；无图片传 None/[] 以清除。"""
    _turn_images.set(images)


# @link:block FnModulesThinkingTurnImagesGetTurnImages_4a7093 = Structure
def get_turn_images() -> Optional[List[str]]:
    return _turn_images.get()


# @link:block FnModulesThinkingTurnImagesClearTurnImages_93e41f = Structure
def clear_turn_images() -> None:
    _turn_images.set(None)


def set_session_turn_images(
    session_id: str,
    images: Optional[List[str]],
    description: str = "",
) -> None:
    """保存指定会话当前回合的图片列表与可选共享视觉描述（供跨层委派消费）。"""
    if not session_id:
        return
    clean = [img for img in (images or []) if isinstance(img, str) and img]
    with _session_images_lock:
        if not clean and not description:
            _session_turn_images.pop(session_id, None)
        else:
            _session_turn_images[session_id] = {
                "images": list(clean),
                "description": str(description or ""),
            }


def get_session_turn_images(session_id: str) -> List[str]:
    """读取指定会话当前回合的图片 dataURL 列表（只读副本）。"""
    if not session_id:
        return []
    with _session_images_lock:
        entry = _session_turn_images.get(session_id)
        if not entry:
            return []
        imgs = entry.get("images")
        return list(imgs) if isinstance(imgs, (list, tuple)) else []


def get_session_turn_image_description(session_id: str) -> str:
    """读取指定会话当前回合的共享视觉文本描述（无则返回空串）。"""
    if not session_id:
        return ""
    with _session_images_lock:
        entry = _session_turn_images.get(session_id)
        return str((entry or {}).get("description") or "")


def set_session_turn_image_description(session_id: str, description: str) -> None:
    """缓存会话当前回合的视觉文本描述，避免多个专家重复调用视觉模型。"""
    if not session_id or not description:
        return
    with _session_images_lock:
        entry = _session_turn_images.setdefault(session_id, {"images": [], "description": ""})
        entry["description"] = str(description)


def clear_session_turn_images(session_id: str) -> None:
    """回合结束时清理会话图片缓存，防止泄漏或跨回合误附。"""
    if not session_id:
        return
    with _session_images_lock:
        _session_turn_images.pop(session_id, None)
