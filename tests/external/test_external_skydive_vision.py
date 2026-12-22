"""Skydive 真实视觉能力测试（external）。

unit 层只验证「截图与 prompt 是否传给配置的视觉分析器」，不能用测试内伪造的
analyze() 返回值证明模型真的能定位控件。本用例调用配置的真实视觉模型，
在合成 UI 截图上定位 Search 按钮；缺少视觉 API Key 时直接失败，不用 skip 冒充通过。
"""
from __future__ import annotations

import pytest
from PIL import Image, ImageDraw

from modules.desktop_pet import skydive as dive

pytestmark = [pytest.mark.external]


@pytest.fixture
def require_vision_key():
    from config.settings import settings

    if not settings.effective_vision_api_key:
        pytest.fail(
            "external Skydive 视觉测试缺少 VISION_API_KEY：请配置支持图片输入的视觉 API 后运行；"
            "不允许用 skip 冒充通过（docs/bugfixes/08-testing-ci.md §110）"
        )


@pytest.mark.asyncio
async def test_real_vision_locates_search_button_in_synthetic_ui(require_vision_key):
    screen = Image.new("RGB", (800, 450), "#eef2f8")
    draw = ImageDraw.Draw(screen)
    draw.rounded_rectangle((80, 90, 720, 300), radius=14, fill="white")
    draw.text((110, 130), "Document search", fill="#18304b", font_size=24)
    draw.rounded_rectangle((110, 190, 520, 246), radius=5, outline="#576880", width=2)
    draw.rounded_rectangle((546, 190, 680, 246), radius=8, fill="#165ccd")
    draw.text((613, 218), "Search", anchor="mm", fill="white", font_size=22)

    jpeg = dive.Frame(screen, ("Test", "Editor")).encode()
    decision = await dive.plan(jpeg, screen.size, "单击 Search 按钮", [])

    assert decision.action == "click", f"真实视觉模型未返回 click：{decision!r}"
    assert 546 <= decision.x <= 680 and 190 <= decision.y <= 246, (
        f"真实视觉模型未点击 Search 按钮区域：({decision.x}, {decision.y})"
    )
