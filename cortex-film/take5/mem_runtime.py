"""Run a private filming instance using Cortex's actual application."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

project = Path(__file__).resolve().parents[2]
work = project / "cortex-film/work/recall"
profile = work / "profile"
os.umask(0o077)
os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", TOKENIZERS_PARALLELISM="false")
selected = """
import json
from config.settings import settings
prefixes = ('LARGE_MODEL_', 'MEDIUM_MODEL_', 'SMALL_MODEL_', 'MEMORY_MODEL_', 'VISION_', 'OUTPUT_TTS_', 'PERCEPTION_VOICE_', 'PET_TTS_')
keys = ['NUMES_API_KEY', 'OPENROUTER_API_KEY']
print('FILM_CONFIG:' + json.dumps({key: getattr(settings, key) for key in settings.__class__.model_fields if key.startswith(prefixes) or key in keys}, default=str))
"""
raw = subprocess.check_output([sys.executable, "-c", selected], cwd=project, stderr=subprocess.PIPE, text=True)
model_config = json.loads(next(line.removeprefix("FILM_CONFIG:") for line in raw.splitlines() if line.startswith("FILM_CONFIG:")))
home=Path.home()
Path.home = classmethod(lambda cls: cls(profile))
os.environ["SERVER_PORT"] = "8080"
os.environ["CORTEX_DISABLE_PET"] = "1"
os.chdir(work / "service")
sys.path.insert(0, os.getcwd())
from config.settings import settings
for key, value in model_config.items():
    setattr(settings, key, value)
if os.environ.get("CORTEX_FILM_LOCAL") == "1":
    for tier in ("LARGE", "MEDIUM", "SMALL", "MEMORY"):
        for suffix, value in {
            "API_URL": "http://127.0.0.1:11434/v1",
            "API_KEY": "ollama",
            "NAME": "qwen3.6:27b",
            "API_FORMAT": "openai",
            "PROVIDER": "openai",
            "ENABLE_THINKING": False,
            "CONTEXT_LENGTH": 32768,
            "MAX_TOKENS": 6000,
        }.items():
            key = f"{tier}_MODEL_{suffix}"
            if key in settings.__class__.model_fields:
                setattr(settings,key,value)
for tier in ("LARGE", "MEDIUM", "SMALL", "MEMORY"):
    key = f"{tier}_MODEL_MAX_TOKENS"
    if key in settings.__class__.model_fields:
        setattr(settings, key, 1400)
settings.WORKSPACE_DIR = str(work / "case")
settings.CORTEX_MODE = "agent"
settings.EXECUTION_MODE = os.environ.get("CORTEX_FILM_EXECUTION","control")
settings.EMBEDDING_PRELOAD_ON_STARTUP = True
settings.EMBEDDING_CACHE_FOLDER=str(home/".cache/huggingface/hub")
settings.EMBEDDING_BACKGROUND_WORKER=False
settings.MEMORY_EXTRACT_THRESHOLD=2
settings.MEMORY_MODEL_NAME=settings.LARGE_MODEL_NAME
settings.PET_TTS_QWEN_MODEL=str(next((home/".cache/huggingface/hub/models--mlx-community--Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit/snapshots").iterdir()))
settings.EMBEDDING_LOCAL_FILES_ONLY = True
settings.DESKTOP_PET_ENABLED = False
settings.launch_at_startup = False
settings.SIMPLE_API_KEY = secrets.token_urlsafe(32)
settings.ALLOWED_CORS_ORIGINS = "http://127.0.0.1:18953,http://localhost:18953"
from infra.local_session import proxy_secret
proxy_secret()
from api.main import app
from modules.security_system import tool_security_gate as gate
review_class = next(c for c in vars(gate).values() if isinstance(c, type) and "_check_user_review" in vars(c))
original_review = review_class._check_user_review
async def capture_review(self, tool_name, tool_params, *args, **kwargs):
    with (work / "approvals.jsonl").open("a") as capture:
        print(json.dumps([tool_name, tool_params], ensure_ascii=False, default=str), file=capture)
    return await original_review(self, tool_name, tool_params, *args, **kwargs)
review_class._check_user_review = capture_review
import uvicorn
print("Cortex models", settings.LARGE_MODEL_NAME, settings.MEDIUM_MODEL_NAME, settings.SMALL_MODEL_NAME, flush=True)
uvicorn.run(app, host="127.0.0.1", port=8080, access_log=False, log_level="warning")
