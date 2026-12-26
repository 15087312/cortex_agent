"""本地评测命令在首次加载 Cortex 内核前隔离用户目录、日志、追踪和默认存储。"""
from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


@contextmanager
def local_runtime() -> Iterator[None]:
    """仅用于独立 CLI 进程，子进程继承同一沙箱。不可在运行中的后端切换全局配置。"""
    with TemporaryDirectory(prefix="cortexbench-local-") as tmp:
        folder = Path(tmp)
        overrides = {
            "HOME": tmp, "USERPROFILE": tmp, "LOGGING_ENABLED": "false",
            "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "EMBEDDING_BACKGROUND_WORKER": "false",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "", "OBSERVABILITY_TRACE_DB_PATH": str(folder / "traces.db"),
            "CORTEX_RUNTIME_DB_PATH": str(folder / "runtime.db"), "CORTEX_CHECKPOINT_DIR": str(folder / "checkpoints"),
            "SQLITE_PATH": str(folder / "chat.db"), "CACHE_DIR": str(folder / "cache"),
            "MEMORY_DB_PATH": str(folder / "memory.db"), "CAUSAL_DB_PATH": str(folder / "causal.db"),
            "MEMORY_FAISS_INDEX": str(folder / "memory.index"), "MEMORY_ID_MAP": str(folder / "ids.json"),
        }
        previous = {key: os.environ.get(key) for key in overrides}
        os.environ.update(overrides)
        try:
            yield
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
