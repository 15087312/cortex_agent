"""低延迟本地 SenseVoice-Small (int8) 流式语音识别（sherpa-onnx）。

移植自 MiG-NJU/MiniSkydive (`src/skydive_agent/audio/asr.py`, Apache-2.0)，适配 Cortex 桌宠实时语音：
- 单次增量识别仅 ~20-40ms，支持中/英/日/韩/粤多语种 + 自动标点（ITN）；
- 与现有 Whisper/API 后端无缝共存：检测到 `sherpa-onnx` 且模型就绪时优先走 SenseVoice，
  否则自动回落至本地 Whisper 或云端 ASR，绝不阻断现有语音链路；
- 保留模型多路径解析（`~/.cortex/models/sensevoice` / MiniSkydive 缓存目录 / `SKYDIVE_LOCAL_ASR_DIR`）与按需镜像下载。
"""
from __future__ import annotations

import os
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

from utils.logger import setup_logger

logger = setup_logger("pet_sensevoice_asr")

_SENSEVOICE_FILES = ("tokens.txt", "model.int8.onnx")
_SENSEVOICE_MIRRORS = (
    "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
    "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
)


def default_sensevoice_dir() -> Path:
    return Path.home() / ".cortex" / "models" / "sensevoice"


def _legacy_miniskydive_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Skydive-Agent" / "models" / "sensevoice"
    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA")
        base = Path(local_appdata) if local_appdata else (Path.home() / "AppData" / "Local")
        return base / "MiniSkydive" / "models" / "sensevoice"
    return Path.home() / ".cache" / "skydive-agent" / "models" / "sensevoice"


def resolve_sensevoice_dir(configured: str = "") -> Path:
    """按优先级定位 SenseVoice-Small int8 模型目录（兼容已有 MiniSkydive 模型缓存）。"""
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured).expanduser())
    if env_dir := os.environ.get("SKYDIVE_LOCAL_ASR_DIR"):
        candidates.append(Path(env_dir).expanduser())
    candidates.append(default_sensevoice_dir())
    candidates.append(_legacy_miniskydive_dir())
    try:
        cwd_models = Path.cwd() / "models" / "sensevoice"
        if cwd_models.is_dir():
            candidates.append(cwd_models)
    except OSError as _exc:
        logger.debug("[resolve_sensevoice_dir] 忽略 OSError: %s", _exc)
    for cand in candidates:
        if (cand / "model.int8.onnx").is_file() and (cand / "tokens.txt").is_file():
            return cand
    return candidates[0] if configured else default_sensevoice_dir()


def _is_nonempty_file(p: Path) -> bool:
    try:
        return p.is_file() and p.stat().st_size > 0
    except OSError:
        return False


def has_sensevoice_model(configured: str = "") -> bool:
    d = resolve_sensevoice_dir(configured)
    return _is_nonempty_file(d / "model.int8.onnx") and _is_nonempty_file(d / "tokens.txt")


def ensure_sensevoice_model(model_dir: Optional[Path] = None, *, timeout_s: float = 20.0) -> Path:
    """按需从镜像下载 `model.int8.onnx` 与 `tokens.txt`（原子落盘，失败清理半截文件）。"""
    import math

    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(float(timeout_s)) or float(timeout_s) <= 0:
        timeout_s = 20.0
    else:
        timeout_s = float(timeout_s)
    target = model_dir or resolve_sensevoice_dir()
    target.mkdir(parents=True, exist_ok=True)
    missing = [f for f in _SENSEVOICE_FILES if not _is_nonempty_file(target / f)]
    if not missing:
        return target
    max_file_bytes = 512 * 1024 * 1024  # 512 MiB 上限，防恶意/异常响应耗尽磁盘
    for fname in missing:
        dst = target / fname
        tmp = target / f".{fname}.{os.getpid()}.{threading.get_ident()}.part"
        last_err: Optional[Exception] = None
        for base in _SENSEVOICE_MIRRORS:
            url = f"{base}/{fname}"
            try:
                logger.info(f"[SenseVoice] 正在下载 {fname} -> {dst}")
                req = urllib.request.Request(url, headers={"User-Agent": "Cortex-Skydive/2.2"})
                written = 0
                with urllib.request.urlopen(req, timeout=timeout_s) as resp, tmp.open("wb") as out:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > max_file_bytes:
                            raise ValueError(f"{fname} 下载超过上限 {max_file_bytes} bytes")
                        out.write(chunk)
                if written <= 0:
                    raise ValueError(f"{fname} 下载内容为空")
                tmp.replace(dst)
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                tmp.unlink(missing_ok=True)
        if last_err is not None:
            raise RuntimeError(f"下载 SenseVoice 模型文件 {fname} 失败: {last_err}") from last_err
    return target


class LocalSenseVoiceASR:
    """线程安全的本地 SenseVoice-Small int8 识别器（~20-40ms/句，支持 250ms 流式增量识别）。"""

    def __init__(
        self,
        *,
        model_dir: str = "",
        language: str = "",
        auto_download: bool = False,
        recognizer_factory: Optional[Any] = None,
    ):
        self.configured_dir = model_dir
        self.language = language
        self.auto_download = auto_download
        self._recognizer_factory = recognizer_factory
        self._recognizer: Any = None
        self._lock = threading.Lock()
        self._resolved_dir: Optional[Path] = None

    def is_available(self) -> bool:
        if self._recognizer is not None or self._recognizer_factory is not None:
            return True
        try:
            import sherpa_onnx  # noqa: F401
        except ImportError:
            return False
        return self.auto_download or has_sensevoice_model(self.configured_dir)

    def _ensure_loaded(self) -> Any:
        if self._recognizer is not None:
            return self._recognizer
        with self._lock:
            if self._recognizer is not None:
                return self._recognizer
            if self._recognizer_factory is not None:
                self._recognizer = self._recognizer_factory()
                return self._recognizer
            import sherpa_onnx  # type: ignore

            model_dir = resolve_sensevoice_dir(self.configured_dir)
            if self.auto_download:
                ensure_sensevoice_model(model_dir)
            model_path = model_dir / "model.int8.onnx"
            tokens_path = model_dir / "tokens.txt"
            if not model_path.is_file() or not tokens_path.is_file():
                raise FileNotFoundError(f"未找到 SenseVoice 模型文件: {model_dir}")
            t0 = time.perf_counter()
            threads = max(2, min(4, os.cpu_count() or 4))
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model_path),
                tokens=str(tokens_path),
                num_threads=threads,
                language=self.language or "",
                use_itn=True,
                debug=False,
            )
            self._resolved_dir = model_dir
            logger.info(
                f"[SenseVoice] 模型已加载 ({(time.perf_counter() - t0) * 1000:.0f}ms): {model_dir}"
            )
            return self._recognizer

    def transcribe_pcm(self, pcm: bytes, sample_rate: int = 16000) -> Optional[str]:
        if not pcm or len(pcm) < 320:
            return None
        import numpy as np

        sr = max(1, int(sample_rate))
        rec = self._ensure_loaded()
        samples = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype=np.int16).astype(np.float32) / 32768.0
        with self._lock:
            stream = rec.create_stream()
            stream.accept_waveform(sr, samples)
            rec.decode_stream(stream)
            text = str(getattr(stream.result, "text", "") or "").strip()
            return text or None


_DEFAULT_SENSEVOICE: Optional[LocalSenseVoiceASR] = None
_DEFAULT_LOCK = threading.Lock()


def get_sensevoice_asr(*, auto_download: bool = False) -> LocalSenseVoiceASR:
    global _DEFAULT_SENSEVOICE
    with _DEFAULT_LOCK:
        if _DEFAULT_SENSEVOICE is None:
            _DEFAULT_SENSEVOICE = LocalSenseVoiceASR(auto_download=auto_download)
        elif auto_download and not _DEFAULT_SENSEVOICE.auto_download:
            _DEFAULT_SENSEVOICE.auto_download = True
        return _DEFAULT_SENSEVOICE
