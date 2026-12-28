"""桌宠本地 TTS — Qwen3-TTS (MLX) → Kokoro（神经 TTS）→ Piper → macOS say → edge-tts 兜底

背景：原 `output_system.tts` 走 edge-tts，微软侧已返回 403，桌宠完全没声音。
这里给桌宠一条独立的本地合成链路，优先级：

0. **Qwen3-TTS（Apple Silicon MLX，`mlx-audio`）**：
   默认模型 `mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit`，支持自然情感与多中文音色
   （`Vivian` / `Serena` / `Uncle_Fu` 等，通过 `PET_TTS_QWEN_SPEAKER` / `PET_TTS_QWEN_INSTRUCT` 配置）。
   仅在本地缓存已就绪（或显式设 `PET_TTS_QWEN_ALLOW_DOWNLOAD=1`）时自动启用，绝不阻塞普通回复。
1. **Kokoro-82M**（Apache-2.0，82M 参数，明显比系统语音自然）：
   权重与中文 voice 放在 `data/models/kokoro/`（本地文件，不联网）；
   默认 CPU 推理（MPS 上 stft/istft 会抖动）、不切分（交给模型处理标点）、语速 0.95
   —— 这是实测听感最好的组合。女声 `zf_xiaoyi`（晓艺），男声 `zm_yunxi`（云析），
   通过 `settings.PET_TTS_VOICE=female/male` 切换（环境变量 `PET_TTS_KOKORO_VOICE` 优先）。
2. **Piper**（神经 TTS，CPU 实时）：模型放在 `data/models/piper/*.onnx`；
   默认 `zh_CN-huayan-medium`，比 macOS say 自然。
3. **macOS say**：两者都没有时用系统中文语音，零依赖立刻能出声。
4. **edge-tts**：仅作最后兜底（当前服务端 403，可能仍不可用）。

合成产物统一写 `OUTPUT_TTS_OUTPUT_DIR`（默认 data/output，已由后端挂到 /audio）。
"""
import importlib.util
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
import uuid
import wave
from array import array
from pathlib import Path
from typing import Callable, Optional, Tuple

from utils.logger import setup_logger

logger = setup_logger("pet_tts")

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_PIPER_DIR = _PROJECT_ROOT / "data" / "models" / "piper"
_KOKORO_DIR = _PROJECT_ROOT / "data" / "models" / "kokoro"

_VOICE_CACHE: dict = {}
_KOKORO_CACHE: dict = {}
_QWEN3_CACHE: dict = {}
_QWEN3_DIR_CACHE: dict = {}
_QWEN3_DIR_TTL_S = 15.0
_SAY_VOICE: Optional[str] = None
_SAY_VOICE_PROBED = False
# edge-tts 只能靠真实请求验证（当前服务端稳定 403）：记录上一次结果，
# 失败过的就不再在状态里声称 edge 可用，避免"显示有 TTS 其实没声音"
_EDGE_HINT: dict = {"ok": None}
_SAY_HINTS = ("Tingting", "Meijia", "Sinji", "Eddy", "Flo", "Ting-Ting")


# @link:block FnModulesDesktopPetVoiceTtsOutputDir_b1613d = Structure
def _output_dir() -> Path:
    try:
        from config.settings import settings
        p = Path(getattr(settings, "OUTPUT_TTS_OUTPUT_DIR", "data/output"))
    except (ImportError, AttributeError, ValueError):
        p = Path("data/output")
    return p if p.is_absolute() else _PROJECT_ROOT / p


_MAX_KEPT_WAVS = 30
_WAV_CLEANUP_LOCK = __import__("threading").Lock()
_KOKORO_LOCK = __import__("threading").Lock()
_QWEN3_LOCK = threading.Lock()
_SAY_LOCK = __import__("threading").Lock()

_DEFAULT_QWEN3_MODEL = "mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit"
_QWEN3_VOICE_ALIASES = {"female": "Vivian", "gentle": "Serena", "male": "Uncle_Fu"}


def _tts_engine_pref() -> str:
    """读取期望的本地 TTS 引擎：auto / qwen3 / kokoro / piper / say。"""
    val = os.environ.get("PET_TTS_ENGINE")
    if not val:
        try:
            from config.settings import settings
            val = getattr(settings, "PET_TTS_ENGINE", "auto")
        except (ImportError, TypeError, ValueError, KeyError, AttributeError):
            val = "auto"
    return str(val or "auto").strip().lower()


def _qwen3_model_id() -> str:
    val = os.environ.get("PET_TTS_QWEN_MODEL")
    if not val:
        try:
            from config.settings import settings
            val = getattr(settings, "PET_TTS_QWEN_MODEL", _DEFAULT_QWEN3_MODEL)
        except (ImportError, TypeError, ValueError, KeyError, AttributeError):
            val = _DEFAULT_QWEN3_MODEL
    return str(val or _DEFAULT_QWEN3_MODEL).strip()


def _qwen3_speaker() -> str:
    val = os.environ.get("PET_TTS_QWEN_SPEAKER")
    if not val:
        try:
            from config.settings import settings
            val = getattr(settings, "PET_TTS_QWEN_SPEAKER", "") or getattr(settings, "PET_TTS_VOICE", "Vivian")
        except (ImportError, TypeError, ValueError, KeyError, AttributeError):
            val = "Vivian"
    raw = str(val or "Vivian").strip()
    return _QWEN3_VOICE_ALIASES.get(raw.lower(), raw)


def _qwen3_instruct() -> str:
    val = os.environ.get("PET_TTS_QWEN_INSTRUCT")
    if val is None:
        try:
            from config.settings import settings
            val = getattr(settings, "PET_TTS_QWEN_INSTRUCT", "")
        except (ImportError, TypeError, ValueError, KeyError, AttributeError):
            val = ""
    return str(val or "").strip()


def _qwen3_local_dir(model_id: str) -> Optional[Path]:
    """非阻塞探测本地是否已缓存 Qwen3-TTS 权重（带 15s TTL 缓存，绝不在状态检查中联网下载）。"""
    p = Path(model_id).expanduser()
    if p.is_dir():
        return p
    now = time.monotonic()
    cached_entry = _QWEN3_DIR_CACHE.get(model_id)
    if cached_entry is not None and (now - cached_entry[0]) < _QWEN3_DIR_TTL_S:
        return cached_entry[1]
    result: Optional[Path] = None
    try:
        from huggingface_hub import snapshot_download
        cached = snapshot_download(repo_id=model_id, local_files_only=True)
        cp = Path(cached)
        result = cp if cp.is_dir() else None
    except (ImportError, OSError, ValueError, RuntimeError):
        result = None
    _QWEN3_DIR_CACHE[model_id] = (now, result)
    return result


def _qwen3_available() -> bool:
    """检查当前环境是否满足启用 Qwen3-TTS MLX 的条件（非阻塞）。"""
    if os.environ.get("PET_TTS_DISABLE_QWEN3") == "1":
        return False
    if sys.platform != "darwin" or platform.machine().lower() not in ("arm64", "aarch64"):
        return False
    if _tts_engine_pref() not in ("auto", "qwen3", "qwen3-mlx"):
        return False
    try:
        if importlib.util.find_spec("mlx_audio") is None:
            return False
    except (ImportError, ValueError):
        return False
    model_id = _qwen3_model_id()
    if _qwen3_local_dir(model_id) is not None:
        return True
    return os.environ.get("PET_TTS_QWEN_ALLOW_DOWNLOAD") == "1"


def _qwen3_model():
    """进程内加锁缓存 Qwen3-TTS MLX 模型；加载失败时记录标记避免反复卡顿。"""
    if not _qwen3_available():
        return None
    model_id = _qwen3_model_id()
    local_dir = _qwen3_local_dir(model_id)
    target = str(local_dir) if local_dir is not None else model_id
    with _QWEN3_LOCK:
        if _QWEN3_CACHE.get("key") == target:
            if "model" in _QWEN3_CACHE:
                return _QWEN3_CACHE["model"]
            if _QWEN3_CACHE.get("failed"):
                return None
        try:
            from mlx_audio.tts.utils import load_model

            model = load_model(target)
            # 防御性兼容：若 mlx_audio 未能完成 Qwen3-TTS post_load_hook 导致 tokenizer 为空，主动补调；
            # 仍为空时立即标记失败以回退 Kokoro/Piper，避免每句话重复打印堆栈报错。
            if getattr(model, "tokenizer", None) is None and callable(getattr(model, "post_load_hook", None)):
                try:
                    model = model.post_load_hook(model, Path(target)) or model
                except (ImportError, OSError, RuntimeError, ValueError) as _hook_err:
                    logger.warning(f"Qwen3-TTS post_load_hook 补调失败: {_hook_err}")
            if hasattr(model, "generate_custom_voice") and getattr(model, "tokenizer", None) is None:
                raise ValueError("Tokenizer not loaded after post_load_hook")
            _QWEN3_CACHE.clear()
            _QWEN3_CACHE.update({"key": target, "model": model})
            logger.info(f"Qwen3-TTS MLX 已加载: {model_id}")
            return model
        except (ImportError, OSError, RuntimeError, ValueError) as e:
            _QWEN3_CACHE.clear()
            _QWEN3_CACHE.update({"key": target, "failed": True})
            logger.warning(f"Qwen3-TTS MLX 加载失败，回退其他后端: {e}", exc_info=True)
            return None


def _synth_qwen3(text: str) -> Optional[str]:
    model = _qwen3_model()
    if model is None:
        return None
    path = _new_wav_path()
    try:
        import numpy as np
        import soundfile as sf

        speaker = _qwen3_speaker()
        instruct = _qwen3_instruct() or None
        sr = int(getattr(model, "sample_rate", 24000) or 24000)
        chunks = []
        with _TTS_LOCK:
            if hasattr(model, "generate_custom_voice"):
                gen = model.generate_custom_voice(
                    text=text,
                    speaker=speaker,
                    language="Chinese",
                    instruct=instruct,
                    verbose=False,
                )
            else:
                gen = model.generate(
                    text=text,
                    voice=speaker,
                    lang_code="Chinese",
                    instruct=instruct,
                    verbose=False,
                )
            for res in gen:
                audio = getattr(res, "audio", None)
                if audio is None:
                    continue
                arr = np.asarray(audio, dtype=np.float32).reshape(-1)
                if arr.size:
                    chunks.append(arr)
                res_sr = getattr(res, "sample_rate", None)
                if res_sr:
                    sr = int(res_sr)
        if not chunks:
            return None
        wav = np.concatenate(chunks)
        sf.write(str(path), wav, sr, subtype="PCM_16")
        if path.stat().st_size > 1024 and wav_is_audible(path):
            return str(path)
    except (ImportError, OSError, RuntimeError, ValueError) as e:
        logger.warning(f"Qwen3-TTS MLX 合成失败，回退其他后端: {e}", exc_info=True)
    try:
        path.unlink(missing_ok=True)
    except OSError as _exc:
        logger.debug("[_synth_qwen3] 忽略 OSError: %s", _exc)
    return None


# @link:block FnModulesDesktopPetVoiceTtsNewWavPath_1ca970 = Structure
def _new_wav_path() -> Path:
    d = _output_dir()
    d.mkdir(parents=True, exist_ok=True)
    # 定期加锁清理过旧的 pet_tts_*.wav，防止长驻运行耗尽磁盘
    with _WAV_CLEANUP_LOCK:
        try:
            entries = []
            for p in d.glob("pet_tts_*.wav"):
                try:
                    entries.append((p.stat().st_mtime, p))
                except OSError:
                    continue
            entries.sort(key=lambda item: item[0], reverse=True)
            for _, stale in entries[_MAX_KEPT_WAVS:]:
                try:
                    stale.unlink(missing_ok=True)
                except OSError as _exc:
                    logger.debug("[_new_wav_path] 忽略 OSError: %s", _exc)
        except OSError as _exc:
            logger.debug("[_new_wav_path] 忽略 OSError: %s", _exc)
    return d / f"pet_tts_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}.wav"


# @link:block FnModulesDesktopPetVoiceTtsPiperModel_21f9d9 = Structure
def piper_model() -> Optional[Path]:
    """查找可用的 Piper 中文模型（.onnx + 同名 .onnx.json）"""
    try:
        models = sorted(_PIPER_DIR.glob("*.onnx"))
    except OSError:
        return None
    for m in models:
        if Path(str(m) + ".json").is_file():
            # 完整性粗检：huayan-medium 约 63MB，明显过小的当作未下完
            try:
                if m.stat().st_size < 5 * 1024 * 1024:
                    logger.warning(f"Piper 模型疑似未下载完整（{m.stat().st_size} bytes）: {m}")
                    continue
            except OSError:
                continue
            return m
    return None


_PIPER_LOCK = __import__("threading").Lock()


# @link:block FnModulesDesktopPetVoiceTtsPiperVoice_f3e903 = Structure
def _piper_voice():
    model = piper_model()
    if model is None:
        return None
    key = str(model)
    with _PIPER_LOCK:
        if key in _VOICE_CACHE:
            return _VOICE_CACHE[key]
        try:
            from piper import PiperVoice
            voice = PiperVoice.load(str(model), config_path=str(model) + ".json")
            _VOICE_CACHE[key] = voice
            logger.info(f"Piper 语音已加载: {model.name}")
            return voice
        except Exception as e:
            logger.warning(f"Piper 语音加载失败: {e}")
            return None


_TTS_LOCK = __import__("threading").Lock()
_SAFE_VOICE_RE = __import__("re").compile(r"^[A-Za-z0-9_-]{1,64}$")


# @link:block FnModulesDesktopPetVoiceTtsSayVoice_f089bd = Structure
def _say_voice() -> Optional[str]:
    """挑一个系统中文语音（避免念英文腔），结果加锁缓存"""
    global _SAY_VOICE, _SAY_VOICE_PROBED
    if _SAY_VOICE_PROBED:
        return _SAY_VOICE
    with _SAY_LOCK:
        if _SAY_VOICE_PROBED:
            return _SAY_VOICE
        if not shutil.which("say"):
            _SAY_VOICE_PROBED = True
            return None
        try:
            out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            _SAY_VOICE_PROBED = True
            return None
        names = []
        re_mod = __import__("re")
        for line in out.splitlines():
            if "zh_CN" not in line:
                continue
            head = line.split("#", 1)[0].strip()
            # 优先按 locale 标识截断（macOS `say -v ?` 常见无括号格式: "Tingting            zh_CN    # 你好"）
            name = re_mod.split(r"\s+[a-z]{2}_[A-Z]{2}\b", head, maxsplit=1)[0].strip()
            # 兼容带括号 locale 的旧格式/测试 mock（如 "Tingting (zh_CN)"）
            if name.endswith("(zh_CN)"):
                name = name[: -len("(zh_CN)")].strip()
            if name:
                names.append(name)
        if names:
            chosen = names[0]
            for hint in _SAY_HINTS:
                for name in names:
                    if name.lower().startswith(hint.lower()):
                        chosen = name
                        break
                else:
                    continue
                break
            _SAY_VOICE = chosen
        _SAY_VOICE_PROBED = True
        return _SAY_VOICE


# @link:block FnModulesDesktopPetVoiceTtsWavIsAudible_897a74 = Structure
def wav_is_audible(path, min_seconds: float = 0.15, min_peak: int = 8) -> bool:
    """音频文件是否真的有声音（而不是空壳/静音）

    只看文件大小会被"44 字节 WAV 头 + padding"骗过；edge-tts 403 时代
    的测试恰恰只断言了"文件存在"，等于没测。这里校验时长 + 峰值。
    """
    try:
        with wave.open(str(path)) as wf:
            frames = wf.getnframes()
            rate = wf.getframerate() or 1
            width = wf.getsampwidth()
            if frames / rate < min_seconds:
                return False
            raw = wf.readframes(min(frames, rate * 5))
        if width == 1:
            # 8bit WAV 是无符号的，静音是 128 而不是 0（曾经直接 return True，
            # 静音文件会被当成有声，桌宠「说」了一段空气也不算失败）
            return bool(raw) and max(abs(b - 128) for b in raw) >= min_peak
        if width != 2:
            return True   # 非 8/16bit（少见）：时长够就算可播
        samples = array("h")
        samples.frombytes(raw)
        return bool(samples) and max(abs(s) for s in samples) >= min_peak
    except Exception:
        return False


# @link:block FnModulesDesktopPetVoiceTtsKokoro_9d21a4 = Structure
_KOKORO_VOICE_ALIASES = {"female": "zf_xiaoyi", "male": "zm_yunxi"}


def _kokoro_voice_name() -> str:
    """环境变量 > settings.PET_TTS_VOICE > 默认女声。支持直接写 voice id。"""
    name = os.environ.get("PET_TTS_KOKORO_VOICE")
    if not name:
        try:
            from config.settings import settings
            name = getattr(settings, "PET_TTS_VOICE", "female")
        except (ImportError, TypeError, ValueError, KeyError, AttributeError):
            name = "female"
    name = str(name or "female")
    return _KOKORO_VOICE_ALIASES.get(name, name)


def _kokoro_files() -> Optional[tuple]:
    """Kokoro 本地权重是否齐全（缺一个就回退 Piper，绝不联网下载；严格校验 voice 路径防穿越）。"""
    if os.environ.get("PET_TTS_DISABLE_KOKORO") == "1":
        return None
    model = _KOKORO_DIR / "kokoro-v1_0.pth"
    config = _KOKORO_DIR / "config.json"
    voice_name = _kokoro_voice_name()
    if not _SAFE_VOICE_RE.match(voice_name):
        logger.warning(f"非法 Kokoro voice 名称，拒绝加载: {voice_name!r}")
        return None
    voices_root = (_KOKORO_DIR / "voices").resolve()
    voice = (voices_root / f"{voice_name}.pt").resolve()
    if voice.parent != voices_root:
        logger.warning(f"Kokoro voice 路径越界，拒绝加载: {voice}")
        return None
    if model.is_file() and config.is_file() and voice.is_file():
        return model, config, voice
    return None


def _kokoro_pipeline():
    """进程内加锁缓存 Kokoro 模型 + 中文 G2P（冷启动几秒，之后复用）。"""
    files = _kokoro_files()
    if files is None:
        return None
    key = tuple(str(p) for p in files)
    with _KOKORO_LOCK:
        if _KOKORO_CACHE.get("key") == key:
            if "pipeline" in _KOKORO_CACHE:
                return _KOKORO_CACHE["pipeline"]
            if _KOKORO_CACHE.get("failed"):
                return None
        try:
            from kokoro import KModel, KPipeline

            model, config, voice = files
            # 默认 CPU：MPS 上 torch.stft/istft 会产生抖动与伪影（实测），CPU 更稳。
            device = os.environ.get("PET_TTS_KOKORO_DEVICE", "cpu").lower()
            if device not in ("cpu", "mps"):
                device = "cpu"
            kmodel = KModel(config=str(config), model=str(model)).to(device).eval()
            pipeline = KPipeline(lang_code="z", model=kmodel)
            pack = pipeline.load_voice(str(voice))
            _KOKORO_CACHE.clear()
            _KOKORO_CACHE.update({"key": key, "pipeline": pipeline, "voice": pack})
            logger.info(f"Kokoro 语音已加载: {voice.name} ({device})")
            return pipeline
        except ImportError as e:
            _KOKORO_CACHE.clear()
            _KOKORO_CACHE.update({"key": key, "failed": True})
            logger.warning(
                f"Kokoro 依赖不可用（{e}），本进程已跳过 Kokoro 并回退 Piper；"
                "如需静默请设 PET_TTS_DISABLE_KOKORO=1 或安装兼容版本的 transformers (<5)"
            )
            return None
        except Exception as e:
            _KOKORO_CACHE.clear()
            _KOKORO_CACHE.update({"key": key, "failed": True})
            logger.warning(f"Kokoro 语音加载失败，回退 Piper: {e}", exc_info=True)
            return None


# misaki 的中文 G2P 会把全角标点原样塞进音素串，而 Kokoro 词表只有半角
# , . ? ! ; : —— 全角符号是 OOV，模型不会在正确的位置停顿，听感就是"断句奇怪"。
_KOKORO_PUNCT = str.maketrans({
    "，": ",", "。": ".", "？": "?", "！": "!", "；": ";", "：": ":",
    "、": ",", "（": "(", "）": ")", "【": "[", "】": "]",
    "“": '"', "”": '"', "‘": "'", "’": "'",
})


def _normalize_for_kokoro(text: str) -> str:
    return text.translate(_KOKORO_PUNCT)


# Kokoro 词表没有显式"停顿"token，中文标点只会被当成普通符号，停顿时长学不稳。
# 开源社区（Kokoro FastAPI / FluidAudio issue #1105）的通用做法是：按标点切句，
# 分段合成后在段间插入可控静音。这里用同样的思路，秒数按中文朗读习惯取值。
_KOKORO_PAUSES = {",": 0.16, ";": 0.20, ":": 0.18, ".": 0.30, "?": 0.32, "!": 0.34, "…": 0.40}


def _split_for_kokoro(text: str) -> list:
    """切成 (短语, 该短语后的停顿秒数)；标点留在短语末尾。"""
    import re

    phrases = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in _KOKORO_PAUSES:
            phrases.append((buf.strip(), _KOKORO_PAUSES[ch]))
            buf = ""
    if buf.strip():
        phrases.append((buf.strip(), 0.0))
    return [p for p in phrases if p[0]]


def _synth_kokoro(text: str) -> Optional[str]:
    pipeline = _kokoro_pipeline()
    if pipeline is None:
        return None
    with _KOKORO_LOCK:
        pack = _KOKORO_CACHE.get("voice")
        cached_pipe = _KOKORO_CACHE.get("pipeline")
    if pack is None:
        return None
    pipeline = cached_pipe or pipeline
    path = _new_wav_path()
    try:
        import soundfile as sf
        import torch

        chunks = []
        normalized = _normalize_for_kokoro(text)
        # 默认不切分：显式插静音在这两个中文音色上显得生硬，由模型自己处理标点更自然。
        # 需要强制分句时用 PET_TTS_KOKORO_SPLIT=1（旧变量 NO_SPLIT=1 仍然兼容）。
        split = os.environ.get("PET_TTS_KOKORO_SPLIT") == "1" and os.environ.get("PET_TTS_KOKORO_NO_SPLIT") != "1"
        phrases = _split_for_kokoro(normalized) if split else [(normalized, 0.0)]
        import math
        try:
            raw_speed = float(os.environ.get("PET_TTS_KOKORO_SPEED", "0.95"))
            speed = max(0.25, min(4.0, raw_speed)) if math.isfinite(raw_speed) else 0.95
        except ValueError:
            speed = 0.95
        with _TTS_LOCK:
            for phrase, pause in phrases:
                for _gs, _ps, audio in pipeline(
                    phrase, voice=pack,
                    speed=speed,
                ):
                    if audio is None:
                        continue
                    chunks.append(audio)
                if pause and chunks:
                    # 标点后的可控停顿（开源社区通用的 Kokoro 中文断句方案）
                    chunks.append(torch.zeros(int(24000 * pause), dtype=chunks[-1].dtype, device=chunks[-1].device))
        if not chunks:
            return None
        wav = torch.cat(chunks).detach().cpu().numpy()
        sf.write(str(path), wav, 24000, subtype="PCM_16")
        if path.stat().st_size > 1024 and wav_is_audible(path):
            return str(path)
    except Exception as e:
        logger.warning(f"Kokoro 合成失败，回退 Piper: {e}", exc_info=True)
    try:
        path.unlink()
    except OSError as _exc:
        logger.debug("[_synth_kokoro] 忽略 OSError: %s", _exc)
    return None


# @link:block FnModulesDesktopPetVoiceTtsSynthPiper_6375cf = Structure
def _synth_piper(text: str) -> Optional[str]:
    voice = _piper_voice()
    if voice is None:
        return None
    path = _new_wav_path()
    try:
        with _TTS_LOCK:
            with wave.open(str(path), "wb") as wf:
                voice.synthesize_wav(text, wf)
        if path.stat().st_size > 1024 and wav_is_audible(path):
            return str(path)
    except (OSError, RuntimeError, ValueError, wave.Error) as e:
        logger.warning(f"Piper 合成失败: {e}")
    try:
        path.unlink()
    except OSError as _exc:
        logger.debug("[_synth_piper] 忽略 OSError: %s", _exc)
    return None


# @link:block FnModulesDesktopPetVoiceTtsSynthSay_e55e95 = Structure
def _synth_say(text: str) -> Optional[str]:
    name = _say_voice()
    if name is None:
        return None
    path = _new_wav_path()
    try:
        r = subprocess.run(
            ["say", "-v", name, "--data-format=LEI16@22050", "-r", "190", "-o", str(path), "--", text],
            capture_output=True, text=True, timeout=60,
        )
        if (
            r.returncode == 0
            and path.is_file()
            and path.stat().st_size > 1024
            and wav_is_audible(path)
        ):
            return str(path)
        logger.debug(
            f"say 合成失败: rc={r.returncode} size={path.stat().st_size if path.is_file() else 0} "
            f"err={r.stderr[:200]}"
        )
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as e:
        logger.debug(f"say 合成异常: {e}")
    try:
        path.unlink()
    except OSError as _exc:
        logger.debug("[_synth_say] 忽略 OSError: %s", _exc)
    return None


# @link:block FnModulesDesktopPetVoiceTtsSynthEdge_c06449 = Structure
def _synth_edge(text: str) -> Optional[str]:
    try:
        from modules.output_system.tts import TTSEngine
        path = TTSEngine().synthesize_sync(text)
        _EDGE_HINT["ok"] = path is not None
        return path
    except Exception as e:
        _EDGE_HINT["ok"] = False
        logger.debug(f"edge-tts 兜底失败: {e}")
        return None


def _api_tts_configured() -> bool:
    """用户是否显式配置了云端 TTS API（OUTPUT_TTS_BACKEND=api 且有可用 Key）"""
    try:
        from config.settings import settings
        if getattr(settings, "OUTPUT_TTS_BACKEND", "local") != "api":
            return False
        url = getattr(settings, "OUTPUT_TTS_API_URL", "") or "https://api.openai.com/v1/audio/speech"
        key = getattr(settings, "OUTPUT_TTS_API_KEY", "") or (
            getattr(settings, "OPENAI_API_KEY", "") if url == "https://api.openai.com/v1/audio/speech" else ""
        )
        return bool(str(key or "").strip())
    except (ImportError, TypeError, ValueError, KeyError, AttributeError):
        return False


def _synth_api(text: str) -> Optional[str]:
    if not _api_tts_configured():
        return None
    try:
        from modules.output_system.tts import TTSEngine
        return TTSEngine()._synthesize_api(text)
    except (ImportError, OSError, RuntimeError, ValueError) as e:
        logger.debug(f"云端 TTS 合成失败，回退本地链路: {e}")
        return None


def warmup_async() -> bool:
    """后台异步预热当前首选本地神经 TTS 模型（Qwen3-TTS MLX 或 Kokoro），避免首次播报冷加载沉默。"""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    if _qwen3_available():
        model_id = _qwen3_model_id()
        local_dir = _qwen3_local_dir(model_id)
        target = str(local_dir) if local_dir is not None else model_id
        with _QWEN3_LOCK:
            same = _QWEN3_CACHE.get("key") == target
            if (same and (_QWEN3_CACHE.get("model") is not None or _QWEN3_CACHE.get("failed"))) or _QWEN3_CACHE.get("warming"):
                return False
            _QWEN3_CACHE["warming"] = True

        def _load_qwen() -> None:
            try:
                _qwen3_model()
            finally:
                with _QWEN3_LOCK:
                    _QWEN3_CACHE.pop("warming", None)

        try:
            threading.Thread(target=_load_qwen, daemon=True, name="pet-qwen3-warmup").start()
        except RuntimeError:
            with _QWEN3_LOCK:
                _QWEN3_CACHE.pop("warming", None)
            return False
        return True

    if _kokoro_files() is None:
        return False
    with _KOKORO_LOCK:
        if _KOKORO_CACHE.get("pipeline") is not None or _KOKORO_CACHE.get("warming") or _KOKORO_CACHE.get("failed"):
            return False
        _KOKORO_CACHE["warming"] = True

    def _load() -> None:
        try:
            _kokoro_pipeline()
        finally:
            with _KOKORO_LOCK:
                _KOKORO_CACHE.pop("warming", None)

    try:
        threading.Thread(target=_load, daemon=True, name="pet-tts-warmup").start()
    except RuntimeError:
        with _KOKORO_LOCK:
            _KOKORO_CACHE.pop("warming", None)
        return False
    return True


# @link:block FnModulesDesktopPetVoiceTtsActiveBackend_3b36fb = Structure
def active_backend() -> str:
    """当前实际会用的合成后端（非阻塞探测，不在状态接口里冷加载大模型）。"""
    if _api_tts_configured():
        return "api"
    pref = _tts_engine_pref()
    if pref in ("auto", "qwen3", "qwen3-mlx") and _qwen3_available():
        model_id = _qwen3_model_id()
        local_dir = _qwen3_local_dir(model_id)
        target = str(local_dir) if local_dir is not None else model_id
        with _QWEN3_LOCK:
            q_failed = bool(_QWEN3_CACHE.get("failed")) and _QWEN3_CACHE.get("key") == target
        if not q_failed:
            return "qwen3-mlx"
    if pref in ("auto", "qwen3", "qwen3-mlx", "kokoro"):
        k_files = _kokoro_files()
        if k_files is not None:
            with _KOKORO_LOCK:
                k_failed = bool(_KOKORO_CACHE.get("failed")) and _KOKORO_CACHE.get("key") == tuple(str(p) for p in k_files)
            if not k_failed:
                return "kokoro"
    if pref in ("auto", "qwen3", "qwen3-mlx", "kokoro", "piper") and piper_model() is not None:
        return "piper"
    if _say_voice():
        return "say"
    try:
        from modules.output_system.tts import TTSEngine
        if TTSEngine().available and _EDGE_HINT["ok"] is not False:
            return "edge"
    except (ImportError, RuntimeError) as _exc:
        logger.debug("[active_backend] 探测 Edge TTS 后端失败: %s", _exc)
    return "none"


# @link:block FnModulesDesktopPetVoiceTtsSynthesize_8a6ee8 = Structure
def synthesize(text: str) -> Optional[str]:
    """文本 → 音频文件路径（失败返回 None）"""
    text = (text or "").strip()
    if not text:
        return None
    pref = _tts_engine_pref()
    chain: Tuple[Callable[[str], Optional[str]], ...]
    if pref == "kokoro":
        chain = (_synth_api, _synth_kokoro, _synth_piper, _synth_say, _synth_edge)
    elif pref == "piper":
        chain = (_synth_api, _synth_piper, _synth_say, _synth_edge)
    elif pref == "say":
        chain = (_synth_api, _synth_say, _synth_edge)
    else:
        chain = (_synth_api, _synth_qwen3, _synth_kokoro, _synth_piper, _synth_say, _synth_edge)
    for fn in chain:
        path = fn(text)
        if path:
            return path
    logger.warning("所有 TTS 后端均不可用（API / Qwen3-TTS / Kokoro / Piper / say / edge-tts 均失败）")
    return None
