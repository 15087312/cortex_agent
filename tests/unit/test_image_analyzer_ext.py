"""ImageAnalyzer 扩展测试：单例 / 初始化 / 模型加载 / UI 检测辅助

关键：绝不真实加载 torch/transformers/mlx-vlm（conftest 已全局 sys.modules=None），
全部注入假模块测试分支，避免触发真实模型推理与双 OpenMP 死锁。
"""
import asyncio
import base64
import io
import json
import os
import sys
import tempfile
import types
from unittest.mock import MagicMock

import pytest
from PIL import Image

import infra.data_process.core.image_analyzer as ia_mod
from config.settings import settings


def _make(**attrs):
    """创建不受单例污染的全新实例（结束后恢复单例）"""
    cls = ia_mod.ImageAnalyzer
    orig = cls._instance
    cls._instance = None
    try:
        inst = cls.__new__(cls)
        inst.__init__()
        for k, v in attrs.items():
            setattr(inst, k, v)
        return inst
    finally:
        cls._instance = orig


@pytest.fixture(autouse=True)
def _reset_model_cache():
    yield
    cache = getattr(ia_mod, "_MODEL_CACHE", None)
    if isinstance(cache, dict):
        for k in cache:
            cache[k] = None


def _png(size=(4, 4), mode="RGB"):
    buf = io.BytesIO()
    Image.new(mode, size, (255, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


def _install_mlx(monkeypatch):
    """注入假 mlx_vlm 模块（load/generate/utils/prompt_utils）"""
    mod = types.ModuleType("mlx_vlm")
    mod.load = lambda n: ("model", "processor")
    mod.generate = lambda *a, **k: types.SimpleNamespace(text="生成结果")
    mod.utils = types.ModuleType("mlx_vlm.utils")
    mod.utils.load_config = lambda n: {"model_type": "mlx_vlm"}
    mod.prompt_utils = types.ModuleType("mlx_vlm.prompt_utils")
    mod.prompt_utils.apply_chat_template = lambda *a, **k: "tpl"
    monkeypatch.setitem(sys.modules, "mlx_vlm", mod)
    monkeypatch.setitem(sys.modules, "mlx_vlm.utils", mod.utils)
    monkeypatch.setitem(sys.modules, "mlx_vlm.prompt_utils", mod.prompt_utils)
    return mod


def _install_torch(monkeypatch, cuda=False, mps=False):
    class _NoGrad:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    mod = types.ModuleType("torch")
    mod.cuda = types.SimpleNamespace(is_available=lambda: cuda)
    backends = types.ModuleType("torch.backends")
    backends.mps = types.SimpleNamespace(is_available=lambda: mps)
    mod.backends = backends
    mod.float16 = "fp16"
    mod.float32 = "fp32"
    mod.no_grad = lambda: _NoGrad()
    monkeypatch.setitem(sys.modules, "torch", mod)
    return mod


def _install_qwen_transformers(monkeypatch):
    tf = types.ModuleType("transformers")

    class _Proc:
        @staticmethod
        def from_pretrained(n):
            return "processor"

    class _Model:
        def __init__(self):
            self.to_called = None

        def to(self, d):
            self.to_called = d
            return self

        @staticmethod
        def from_pretrained(n, **k):
            return _Model()

    tf.AutoProcessor = _Proc
    tf.Qwen2VLForConditionalGeneration = _Model
    monkeypatch.setitem(sys.modules, "transformers", tf)
    qvu = types.ModuleType("qwen_vl_utils")
    qvu.process_vision_info = lambda m: ([], [])
    monkeypatch.setitem(sys.modules, "qwen_vl_utils", qvu)
    return tf


# ── 单例 & __init__ ─────────────────────────────────────────────────────────

def test_new_returns_singleton_and_warns_on_mismatch(monkeypatch):
    cls = ia_mod.ImageAnalyzer
    orig = cls._instance
    cls._instance = None
    fake_logger = MagicMock()
    monkeypatch.setattr(ia_mod, "logger", fake_logger)
    try:
        a1 = cls(model_type="qwen_vl")
        a2 = cls(model_type="openai")
        assert a2 is a1
        assert any("忽略新参数" in str(c) for c in fake_logger.warning.call_args_list)
    finally:
        cls._instance = orig


def test_new_same_params_returns_without_warning(monkeypatch):
    cls = ia_mod.ImageAnalyzer
    orig = cls._instance
    cls._instance = None
    fake_logger = MagicMock()
    monkeypatch.setattr(ia_mod, "logger", fake_logger)
    try:
        a1 = cls(model_type="qwen_vl")
        a2 = cls(model_type="qwen_vl")
        assert a2 is a1
        assert fake_logger.warning.call_count == 0
    finally:
        cls._instance = orig


def test_init_sets_fields_and_is_idempotent():
    cls = ia_mod.ImageAnalyzer
    orig = cls._instance
    cls._instance = None
    try:
        inst = cls.__new__(cls)
        inst.__init__(model_type="qwen_vl", local_model="LM")
        assert inst.model_type == "qwen_vl"
        assert inst._init_model_type == "qwen_vl"
        assert inst.local_model == "LM"
        assert inst.model is None and inst.processor is None
        assert inst._initialized is False and inst._init_done is True
        inst.__init__(model_type="openai")
        assert inst.model_type == "qwen_vl"
    finally:
        cls._instance = orig


# ── initialize() 分支 ───────────────────────────────────────────────────────

def test_initialize_already_initialized_returns(monkeypatch):
    inst = _make()
    inst._initialized = True
    called = []

    async def fake_load():
        called.append(1)

    inst._load_mlx_vlm = fake_load
    asyncio.run(inst.initialize())
    assert called == []


def test_initialize_auto_detects(monkeypatch):
    inst = _make()
    inst._detect_available_model = lambda: "openai"
    called = []

    async def fake_init():
        called.append("openai")

    inst._init_openai = fake_init
    asyncio.run(inst.initialize())
    assert called == ["openai"]
    assert inst._initialized is True


def test_initialize_unsupported_raises():
    inst = _make(model_type="bad")
    with pytest.raises(ValueError):
        asyncio.run(inst.initialize())


def test_detect_api_without_key_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "VISION_BACKEND", "api")
    monkeypatch.setattr(settings, "VISION_API_KEY", "")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    assert _make()._detect_available_model() == "unavailable"


def test_detect_api_with_key_openai(monkeypatch):
    monkeypatch.setattr(settings, "VISION_BACKEND", "api")
    monkeypatch.setattr(settings, "VISION_API_KEY", "sk-test")
    assert _make()._detect_available_model() == "openai"


def test_init_openai_without_key(monkeypatch):
    inst = _make(model_type="openai")
    monkeypatch.setattr(settings, "VISION_API_KEY", "")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    asyncio.run(inst._init_openai())
    assert inst.model_type == "unavailable"


def test_init_openai_with_key(monkeypatch):
    inst = _make(model_type="openai")
    monkeypatch.setattr(settings, "VISION_API_KEY", "sk")
    monkeypatch.setattr(settings, "VISION_API_URL", "https://x/v1")
    asyncio.run(inst._init_openai())
    assert inst.model_type == "openai"


# ── analyze() 分发 ──────────────────────────────────────────────────────────

def test_analyze_initializes_when_needed(monkeypatch):
    inst = _make(model_type="openai")
    inst._initialized = False
    inst._detect_available_model = lambda: "openai"

    async def fake_init():
        inst._initialized = True

    async def fake_oa(data, prompt, extra_images=None, **kwargs):
        return {"description": "ok", "format": "openai"}

    inst._init_openai = fake_init
    inst._analyze_openai = fake_oa
    r = asyncio.run(inst.analyze(b"x"))
    assert r["format"] == "openai"
    assert inst._initialized is True



    class FakeClient:
        def __init__(self, *a, **kw):
            self.base_url = kw.get("base_url")
            captured["base_url"] = self.base_url
            self.chat = type("C", (), {"completions": type("CC", (), {"create": self._create})()})()

        async def _create(self, **kw):
            captured["payload"] = kw
            return type("R", (), {"choices": [type("C", (), {"message": type("M", (), {"content": content})()})()]})()

        async def close(self):
            pass

    import openai as openai_mod
    monkeypatch.setattr(openai_mod, "AsyncOpenAI", FakeClient)
    import httpx as httpx_mod
    monkeypatch.setattr(httpx_mod, "AsyncClient", lambda *a, **k: object())


def _patch_openai_analyze(monkeypatch, captured, content="描述结果"):
    import openai as openai_mod
    import httpx as httpx_mod

    class FakeClient:
        def __init__(self, *a, **kw):
            self.base_url = kw.get("base_url")
            captured["base_url"] = self.base_url
            self.chat = type("C", (), {"completions": type("CC", (), {"create": self._create})()})()

        async def _create(self, **kw):
            captured["payload"] = kw
            return type("R", (), {"choices": [type("C", (), {"message": type("M", (), {"content": content})()})()]})()

        async def close(self):
            pass

    monkeypatch.setattr(openai_mod, "AsyncOpenAI", FakeClient)
    import httpx as httpx_mod
    monkeypatch.setattr(httpx_mod, "AsyncClient", lambda *a, **k: object())


def test_analyze_openai_success_and_url_normalize(monkeypatch):
    inst = _make(model_type="openai")

def test_analyze_openai_success_and_url_normalize(monkeypatch):
    inst = _make(model_type="openai")

def _patch_openai_analyze(monkeypatch, captured, content="描述结果"):
    import openai as openai_mod
    import httpx as httpx_mod

    class FakeClient:
        def __init__(self, *a, **kw):
            self.base_url = kw.get("base_url")
            captured["base_url"] = self.base_url
            self.chat = type("C", (), {"completions": type("CC", (), {"create": self._create})()})()

        async def _create(self, **kw):
            captured["payload"] = kw
            return type("R", (), {"choices": [type("C", (), {"message": type("M", (), {"content": content})()})()]})()

        async def close(self):
            pass

    monkeypatch.setattr(openai_mod, "AsyncOpenAI", FakeClient)
    import httpx as httpx_mod
    monkeypatch.setattr(httpx_mod, "AsyncClient", lambda *a, **k: object())


def test_analyze_openai_success_and_url_normalize(monkeypatch):
    inst = _make(model_type="openai")

def test_analyze_openai_success_and_url_normalize(monkeypatch):
    inst = _make(model_type="openai")
    monkeypatch.setattr(settings, "VISION_API_URL", "https://x.com/v1/chat/completions")
    monkeypatch.setattr(settings, "VISION_API_KEY", "sk")
    monkeypatch.setattr(settings, "VISION_API_MODEL", "gpt-4o")
    monkeypatch.setattr(settings, "VISION_API_FORMAT", "openai")
    captured = {}
    _patch_openai_analyze(monkeypatch, captured)
    r = asyncio.run(inst._analyze_openai(_png(), "描述"))
    assert r["format"] == "openai"
    assert r["description"] == "描述结果"
    assert captured["base_url"] == "https://x.com/v1"
    msg = captured["payload"]["messages"][0]["content"]
    assert isinstance(msg, list) and msg[0]["type"] == "image_url"


def test_analyze_openai_deepseek_format_inline(monkeypatch):
    inst = _make(model_type="openai")
    monkeypatch.setattr(settings, "VISION_API_URL", "https://api.example.com/v1")
    monkeypatch.setattr(settings, "VISION_API_KEY", "sk")
    monkeypatch.setattr(settings, "VISION_API_MODEL", "deepseek-vl")
    monkeypatch.setattr(settings, "VISION_API_FORMAT", "deepseek")
    captured = {}
    _patch_openai_analyze(monkeypatch, captured)
    asyncio.run(inst._analyze_openai(_png(), "描述"))
    msg = captured["payload"]["messages"][0]["content"]
    assert isinstance(msg, str) and msg.startswith("[image: data:image/jpeg;base64,")


# ── _detect_objects / _classify_scene 异常分支 ─────────────────────────────

def test_detect_objects_invalid_image():
    inst = _make()
    assert asyncio.run(inst._detect_objects(b"not image")) == []


def test_classify_scene_invalid_image():
    inst = _make()
    assert asyncio.run(inst._classify_scene(b"not image")) == "unknown"


def test_detect_objects_valid_image():
    inst = _make()
    r = asyncio.run(inst._detect_objects(_png()))
    assert len(r) == 1 and r[0]["label"] == "物体"


# ── analyze_base64 / close / ensure_model_type ──────────────────────────────

def test_analyze_base64():
    inst = _make(model_type="unavailable")
    inst._initialized = True
    r = asyncio.run(inst.analyze_base64(base64.b64encode(b"x").decode()))
    assert r.get("format") == "unavailable"


def test_close_releases_model():
    inst = _make()
    inst.model = object()
    inst.processor = object()
    inst._mlx_generate = lambda: None
    inst._initialized = True
    inst._init_model_type = "qwen_vl"
    inst.model_type = "mlx_vlm"
    asyncio.run(inst.close())
    assert inst.model is None
    assert inst.processor is None
    assert inst._mlx_generate is None
    assert inst._initialized is False
    assert inst.model_type == "qwen_vl"


def test_close_without_model_or_mlx_generate():
    inst = _make()
    inst.model = None
    inst.processor = None
    inst._initialized = True
    inst._init_model_type = "openai"
    inst.model_type = "openai"
    asyncio.run(inst.close())
    assert inst._initialized is False
    assert inst.model_type == "openai"


def test_ensure_model_type_same_type_skips(monkeypatch):
    inst = _make(model_type="qwen_vl")
    inst._initialized = True
    called = []

    async def init():
        called.append("init")

    inst.initialize = init
    asyncio.run(inst.ensure_model_type("qwen_vl"))
    assert called == []


def test_ensure_model_type_switch_reinitializes(monkeypatch):
    inst = _make(model_type="openai")
    inst._initialized = True
    events = []

    async def close():
        events.append("close")
        inst._initialized = False

    async def init():
        events.append("init")

    inst.close = close
    inst.initialize = init
    asyncio.run(inst.ensure_model_type("qwen_vl"))
    assert events == ["close", "init"]
    assert inst.model_type == "qwen_vl"


def test_ensure_model_type_uninitialized(monkeypatch):
    inst = _make(model_type="openai")
    inst._initialized = False
    called = []

    async def init():
        called.append("init")

    inst.initialize = init
    asyncio.run(inst.ensure_model_type("qwen_vl"))
    assert called == ["init"]
    assert inst.model_type == "qwen_vl"


# ── detect_ui_elements 分发 ─────────────────────────────────────────────────

def test_detect_ui_elements_initializes_if_needed(monkeypatch):
    inst = _make(model_type="unavailable")
    inst._initialized = False

    async def fake_init():
        inst._initialized = True

    inst.initialize = fake_init
    r = asyncio.run(inst.detect_ui_elements(_png(), ["button"]))
    assert r.get("mock") is True
    assert inst._initialized is True


def test_detect_ui_elements_mock_branch():
    inst = _make(model_type="unavailable")
    inst._initialized = True
    r = asyncio.run(inst.detect_ui_elements(_png(), ["button"]))
    assert r == {"elements": [], "layout": {}, "mock": True, "error": "视觉后端不可用"}


# ── _detect_ui_openai ───────────────────────────────────────────────────────

def _patch_vision(monkeypatch, url, model, fmt=""):
    """视觉配置走 VISION_*（与 analyze() 一致），不再用 OPENAI_*/IMAGE_MODEL_NAME"""
    monkeypatch.setattr(settings, "VISION_API_URL", url)
    monkeypatch.setattr(settings, "VISION_API_KEY", "sk")
    monkeypatch.setattr(settings, "VISION_API_MODEL", model)
    monkeypatch.setattr(settings, "VISION_API_FORMAT", fmt)


def _patch_openai_client(monkeypatch, captured, content, reasoning=None):
    import openai as openai_mod
    import httpx as httpx_mod

    class FakeClient:
        def __init__(self, *a, **kw):
            self.base_url = kw.get("base_url")
            captured["base_url"] = self.base_url
            self.chat = type("C", (), {"completions": type("CC", (), {"create": self._create})()})()

        async def _create(self, **kw):
            captured["payload"] = kw
            captured.setdefault("calls", []).append(kw)
            msg = type("M", (), {"content": content})()
            if reasoning is not None:
                msg.reasoning_content = reasoning
            return type("R", (), {"choices": [type("C", (), {"message": msg})()]})()

        async def close(self):
            pass

    import openai as openai_mod
    monkeypatch.setattr(openai_mod, "AsyncOpenAI", FakeClient)
    import httpx as httpx_mod
    monkeypatch.setattr(httpx_mod, "AsyncClient", lambda *a, **k: object())


def test_detect_ui_openai_deepseek_inline(monkeypatch):
    inst = _make(model_type="openai")

def test_detect_ui_openai_deepseek_inline(monkeypatch):
    inst = _make(model_type="openai")
    _patch_vision(monkeypatch, "https://api.deepseek.com/v1", "deepseek-vl")
    captured = {}
    _patch_openai_client(monkeypatch, captured, '{"elements": [{"type": "button"}]}')
    r = asyncio.run(inst._detect_ui_openai(_png(), ["button"]))
    assert r["elements"][0]["type"] == "button"
    assert captured["payload"]["model"] == "deepseek-vl"
    content = captured["payload"]["messages"][0]["content"]
    assert isinstance(content, str) and content.startswith("[image: data:image/jpeg;base64,")


def test_detect_ui_openai_image_url(monkeypatch):
    inst = _make(model_type="openai")
    _patch_vision(monkeypatch, "https://api.openai.com/v1", "gpt-4o", fmt="openai")
    captured = {}
    _patch_openai_client(monkeypatch, captured, '{"elements": []}')
    asyncio.run(inst._detect_ui_openai(_png(), ["button"]))
    content = captured["payload"]["messages"][0]["content"]
    assert isinstance(content, list)
    assert content[0]["type"] == "image_url"
    assert captured["payload"]["model"] == "gpt-4o"


def test_detect_ui_openai_normalizes_chat_completions_url(monkeypatch):
    inst = _make(model_type="openai")
    _patch_vision(monkeypatch, "https://x.com/v1/chat/completions", "gpt-4o", fmt="openai")
    captured = {}
    _patch_openai_client(monkeypatch, captured, "{}")
    asyncio.run(inst._detect_ui_openai(_png(), ["button"]))
    assert captured["base_url"] == "https://x.com/v1"
    assert captured["payload"]["messages"][0]["content"][0]["type"] == "image_url"


def test_detect_ui_openai_invalid_json_fallback(monkeypatch):
    inst = _make(model_type="openai")
    _patch_vision(monkeypatch, "https://api.openai.com/v1", "gpt-4o", fmt="openai")
    captured = {}
    _patch_openai_client(monkeypatch, captured, "不是json")
    async def fake_mock(data, types):
        return {"mock": True}
    inst._detect_ui_mock = fake_mock
    r = asyncio.run(inst._detect_ui_openai(_png(), ["button"]))
    assert r == {"mock": True}


def test_detect_ui_openai_fenced_json_in_reasoning(monkeypatch):
    """思考模型把 JSON 放在 reasoning_content 且带 ```json 围栏时也能解析"""
    inst = _make(model_type="openai")
    _patch_vision(monkeypatch, "https://api.openai.com/v1", "gpt-4o", fmt="openai")
    captured = {}
    _patch_openai_client(
        monkeypatch, captured, None,
        reasoning='```json\n{"elements": [{"type": "input", "text": "搜索"}]}\n```',
    )
    r = asyncio.run(inst._detect_ui_openai(_png(), ["input"]))
    assert r["elements"][0]["text"] == "搜索"


def test_detect_ui_openai_truncated_fence_and_surrounding_text(monkeypatch):
    """围栏未闭合 / JSON 前后有说明文字时也能解析"""
    inst = _make(model_type="openai")
    _patch_vision(monkeypatch, "https://api.openai.com/v1", "gpt-4o", fmt="openai")
    captured = {}
    _patch_openai_client(monkeypatch, captured, '```json\n{"elements": [{"type": "button"}]}')
    r = asyncio.run(inst._detect_ui_openai(_png(), ["button"]))
    assert r["elements"][0]["type"] == "button"

    captured2 = {}
    _patch_openai_client(monkeypatch, captured2, '说明\n{"elements": []}\n完毕')
    r2 = asyncio.run(inst._detect_ui_openai(_png(), ["button"]))
    assert r2 == {"elements": []}


def test_detect_ui_openai_retry_on_empty_content(monkeypatch):
    """思考模型偶尔把预算全用在 reasoning：重试一次并加倍预算"""
    inst = _make(model_type="openai")
    _patch_vision(monkeypatch, "https://openrouter.ai/api/v1", "deepseek/deepseek-v4.1-flash", fmt="openai")
    import openai as openai_mod
    import httpx as httpx_mod

    calls = []

    class FakeClient:
        def __init__(self, *a, **kw):
            self.chat = type("C", (), {"completions": type("CC", (), {"create": self._create})()})()

        async def _create(self, **kw):
            calls.append(kw)
            content = "" if len(calls) == 1 else '{"elements": [{"type": "button"}]}'
            msg = type("M", (), {"content": content})()
            return type("R", (), {"choices": [type("C", (), {"message": msg})()]})()

        async def close(self):
            pass

    import openai as openai_mod
    monkeypatch.setattr(openai_mod, "AsyncOpenAI", FakeClient)
    import httpx as httpx_mod
    monkeypatch.setattr(httpx_mod, "AsyncClient", lambda *a, **k: object())

    r = asyncio.run(inst._detect_ui_openai(_png(), ["button"]))
    assert len(calls) == 2
    assert calls[0]["extra_body"] == {"reasoning": {"effort": "low"}}
    assert calls[1]["max_tokens"] == calls[0]["max_tokens"] * 2
    assert r["elements"][0]["type"] == "button"


# ── 工具方法：_estimate_grid / draw_elements / 查找 ─────────────────────────

def test_estimate_grid():
    inst = _make()
    assert inst._estimate_grid(800, 600) == "2x2"
    assert inst._estimate_grid(0, 0) == "1x1"


def test_draw_elements(monkeypatch):
    inst = _make()
    image_bytes = _png(size=(200, 100))
    elements = [{"type": "button", "text": "提交", "bounds": {"x": 10, "y": 10, "width": 50, "height": 30}}]
    out = inst.draw_elements(image_bytes, elements)
    assert out.startswith(b"\x89PNG")

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        inst.draw_elements(image_bytes, elements, output_path=f.name)
        assert os.path.exists(f.name)

    long_label = [{"type": "button", "text": "x" * 40, "bounds": {"x": 0, "y": 0, "width": 10, "height": 10}}]
    inst.draw_elements(image_bytes, long_label)


def test_draw_elements_invalid_image_returns_input():
    inst = _make()
    bad = b"not an image"
    assert inst.draw_elements(bad, []) == bad


def test_get_click_point():
    p = ia_mod.ImageAnalyzer.get_click_point({"center": {"x": 100, "y": 200}}, offset_range=0, random_seed=1)
    assert p == (100, 200)
    p2 = ia_mod.ImageAnalyzer.get_click_point({"center": {"x": 100, "y": 200}}, offset_range=5, random_seed=42)
    assert -5 <= p2[0] - 100 <= 5
    p3 = ia_mod.ImageAnalyzer.get_click_point({}, random_seed=1)
    assert -5 <= p3[0] <= 5 and -5 <= p3[1] <= 5


def test_find_element_by_text():
    elems = [{"type": "button", "text": "提交"}, {"type": "input", "text": "用户名"}]
    assert ia_mod.ImageAnalyzer.find_element_by_text(elems, "提交")["type"] == "button"
    assert ia_mod.ImageAnalyzer.find_element_by_text(elems, "提交", "input") is None
    assert ia_mod.ImageAnalyzer.find_element_by_text(elems, "不存在") is None
    assert ia_mod.ImageAnalyzer.find_element_by_text(elems, "提") is not None


def test_find_element_by_color():
    elems = [{"colors": {"bg": "#3498db", "text": "#ffffff"}}]
    assert ia_mod.ImageAnalyzer.find_element_by_color(elems, "#3498db") is not None
    assert ia_mod.ImageAnalyzer.find_element_by_color(elems, "#000000") is None
    assert ia_mod.ImageAnalyzer.find_element_by_color([{}], "#fff") is None


# ── get_default_analyzer ────────────────────────────────────────────────────

def test_get_default_analyzer_singleton(monkeypatch):
    monkeypatch.setattr(ia_mod, "_default_analyzer", None)

    async def fake_initialize(self):
        self._initialized = True

    monkeypatch.setattr(ia_mod.ImageAnalyzer, "initialize", fake_initialize)
    a1 = asyncio.run(ia_mod.get_default_analyzer())
    a2 = asyncio.run(ia_mod.get_default_analyzer())
    assert a1 is a2
