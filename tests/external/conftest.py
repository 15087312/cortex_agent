"""external 层纪律（§110）：缺后端/缺模型一律失败，不允许 skip 冒充跑过。"""
import os

import pytest


def _api_key_available() -> bool:
    from config.settings import settings
    return bool(
        getattr(settings, "SMALL_MODEL_API_KEY", None)
        or getattr(settings, "LARGE_MODEL_API_KEY", None)
        or os.environ.get("LARGE_MODEL_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
    )


@pytest.fixture
def require_api_key():
    if not _api_key_available():
        pytest.fail(
            "external 测试缺少大模型 API key：请配置 LARGE_MODEL_API_KEY 后运行；"
            "不允许用 skip 冒充通过（docs/bugfixes/08-testing-ci.md §110）"
        )


@pytest.fixture
def require_tts():
    try:
        import gtts  # noqa: F401
    except ImportError:
        pytest.fail(
            "external TTS 测试缺少 gTTS：请 pip install gtts 后运行；"
            "不允许用 skip 冒充通过（docs/bugfixes/08-testing-ci.md §110）"
        )
