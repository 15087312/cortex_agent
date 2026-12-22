"""
声纹识别与说话人分类 - 优先 Resemblyzer (d-vector)，其次内置 CAM++ ONNX (3D-Speaker 200k 中英文本无关 192 维)，
均不可用时自动回退内置纯 numpy 声学声纹编码器。
支持：全格式音频解码（WAV/FLAC/OGG + ffmpeg 转码 WebM/M4A/MP3）、声纹特征提取、说话人注册/识别/管理。
"""
import asyncio
import datetime
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from utils.logger import setup_logger

logger = setup_logger("speaker_classifier")

DEFAULT_EMBEDDING_DIM = 256
DEFAULT_CAMPPLUS_EMBEDDING_DIM = 192
DEFAULT_SIMILARITY_THRESHOLD = 0.75
DEFAULT_OWNER_MIN_SAMPLES = 3
DEFAULT_OWNER_MIN_DURATION = 1.0
DEFAULT_OWNER_MIN_SPEECH_RATIO = 0.15
DEFAULT_OWNER_MAX_CLIPPING_RATIO = 0.05
DEFAULT_OWNER_MIN_PAIRWISE_SIMILARITY = 0.65
DEFAULT_CAMPPLUS_MODEL_REL_PATH = os.path.join(
    "data", "models", "speaker", "campplus_cn_en_common_200k.onnx"
)
_KNOWN_REAL_BACKENDS = frozenset({"resemblyzer", "campplus_onnx", "acoustic_mfcc"})


def resolve_campplus_model_path() -> str:
    """定位本地 CAM++ ONNX 声纹模型路径（优先项目根目录，其次当前工作目录）。"""
    env_override = os.environ.get("CORTEX_VOICEPRINT_MODEL_PATH", "").strip()
    if env_override and os.path.isfile(env_override):
        return env_override
    repo_candidate = Path(__file__).resolve().parents[3] / DEFAULT_CAMPPLUS_MODEL_REL_PATH
    if repo_candidate.is_file():
        return str(repo_candidate)
    cwd_candidate = Path(DEFAULT_CAMPPLUS_MODEL_REL_PATH)
    if cwd_candidate.is_file():
        return str(cwd_candidate.resolve())
    return str(repo_candidate)


def _atomic_write_json(path: str, data: dict) -> None:
    """原子写入 JSON（临时文件 + fsync + os.replace），失败不破坏旧文件。"""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_profiles_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError as _exc:
                logger.debug("[_atomic_write_json] 忽略 OSError: %s", _exc)
        raise


def _atomic_write_npz(path: str, arrays: Dict[str, np.ndarray]) -> None:
    """原子写入 NPZ（临时文件 + fsync + os.replace），避免 np.savez(**arrays) 参数名冲突。"""
    import zipfile
    import numpy.lib.format as np_format

    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_embeddings_", suffix=".npz", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            with zipfile.ZipFile(f, mode="w", compression=zipfile.ZIP_STORED) as zf:
                for key, arr in arrays.items():
                    buf = io.BytesIO()
                    np_format.write_array(buf, np.asanyarray(arr), allow_pickle=False)
                    zf.writestr(f"{key}.npy", buf.getvalue())
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError as _exc:
                logger.debug("[_atomic_write_npz] 忽略 OSError: %s", _exc)
        raise


def _normalize_meta_entry(name: str, raw: Any, default_backend: str = "uninitialized") -> dict:
    """兼容旧档案：补齐 role / is_owner / created_at / updated_at 字段。"""
    entry = dict(raw) if isinstance(raw, dict) else {}
    role = str(entry.get("role") or ("owner" if entry.get("is_owner") else "member")).strip().lower()
    if role not in ("owner", "member"):
        role = "member"
    is_owner = role == "owner"
    created_at = entry.get("created_at") or entry.get("registered_at") or ""
    updated_at = entry.get("updated_at") or created_at
    entry["name"] = entry.get("name") or name
    entry["role"] = role
    entry["is_owner"] = is_owner
    entry["created_at"] = created_at
    entry["updated_at"] = updated_at
    entry["registered_at"] = entry.get("registered_at") or created_at
    entry["embedding_dim"] = int(entry.get("embedding_dim") or DEFAULT_EMBEDDING_DIM)
    entry["backend"] = entry.get("backend") or default_backend
    return entry


def get_owner_meta_from_dir(data_dir: str) -> Optional[Dict[str, Any]]:
    """无模型加载开销地从磁盘读取当前 owner 元数据（供同步策略检查使用）。"""
    pp = os.path.join(data_dir, "speaker_profiles.json")
    if not os.path.exists(pp):
        return None
    try:
        with open(pp, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return None
        for name, entry in raw.items():
            norm = _normalize_meta_entry(name, entry)
            if norm.get("is_owner"):
                return norm
    except Exception as e:
        logger.debug(f"[speaker_classifier] 读取主人元数据失败: {e}")
    return None


def _resample_linear(wav: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
    """无 librosa 依赖时的纯 numpy 线性重采样。"""
    if orig_sr == target_sr or len(wav) == 0:
        return wav.astype(np.float32, copy=False)
    ratio = float(target_sr) / float(orig_sr)
    out_len = max(1, int(round(len(wav) * ratio)))
    x_old = np.linspace(0.0, 1.0, len(wav), dtype=np.float64)
    x_new = np.linspace(0.0, 1.0, out_len, dtype=np.float64)
    return np.interp(x_new, x_old, wav).astype(np.float32)


class _AcousticSpeakerEncoder:
    """零第三方深度学习依赖的纯 numpy 声学声纹编码器（Resemblyzer 缺失时的真实回退）。

    基于活跃语音帧（能量 VAD）提取：
    - 去除线性谱倾斜后的 40 频带 Mel 频谱共振峰轮廓
    - 高阶共振峰倒谱（MFCC c2..c24，屏蔽音量与粗略信道倾斜）
    - 自相关基频 F0 统计分布（对数均值与四分位数）
    """

    def embed_utterance(self, wav: np.ndarray, sr: int = 16000) -> Optional[np.ndarray]:
        arr = np.asarray(wav, dtype=np.float32)
        if arr.ndim > 1:
            arr = arr.mean(axis=1)
        if len(arr) < int(sr * 0.3):
            return None

        mx = float(np.max(np.abs(arr)))
        if mx <= 1e-6:
            return None
        arr = arr / mx
        arr = np.append(arr[0], arr[1:] - 0.97 * arr[:-1])

        win = int(sr * 0.025)
        hop = int(sr * 0.010)
        n_fft = 512
        if len(arr) < win:
            return None
        n_frames = 1 + (len(arr) - win) // hop
        idx = np.arange(win)[None, :] + (np.arange(n_frames) * hop)[:, None]
        frames = arr[idx] * np.hamming(win)[None, :]

        rms = np.sqrt(np.mean(frames ** 2, axis=1) + 1e-12)
        thr = float(np.percentile(rms, 90)) * 0.15
        active = frames[rms >= max(thr, 1e-4)]
        if len(active) < 8:
            return None

        spec = np.abs(np.fft.rfft(active, n=n_fft)) ** 2
        n_mels = 40

        def hz2mel(f: float) -> float:
            return 2595.0 * float(np.log10(1.0 + f / 700.0))

        def mel2hz(m: np.ndarray) -> np.ndarray:
            return 700.0 * (10.0 ** (m / 2595.0) - 1.0)

        mels = np.linspace(hz2mel(80.0), hz2mel(min(7600.0, sr / 2.0)), n_mels + 2)
        bins = np.floor((n_fft + 1) * mel2hz(mels) / sr).astype(int)
        fb: Any = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
        for m in range(1, n_mels + 1):
            left, center, right = bins[m - 1], bins[m], bins[m + 1]
            if center > left:
                fb[m - 1, left:center] = (np.arange(left, center) - left) / (center - left)
            if right > center:
                fb[m - 1, center:right] = (right - np.arange(center, right)) / (right - center)

        mel_e = np.log(np.maximum(spec @ fb.T, 1e-10))
        x = np.linspace(-1.0, 1.0, n_mels, dtype=np.float32)
        slope = (mel_e @ x) / (x @ x)
        mel_detilt = mel_e - mel_e.mean(axis=1, keepdims=True) - slope[:, None] * x[None, :]

        n_mfcc = 25
        k = np.arange(n_mfcc)[:, None]
        n = np.arange(n_mels)[None, :]
        dct = np.cos(np.pi * k * (n + 0.5) / n_mels).astype(np.float32)
        mfcc = mel_e @ dct.T
        c_formant = mfcc[:, 2:]
        lifter = 1.0 + 0.5 * np.sin(np.pi * np.arange(2, n_mfcc) / 22.0)
        c_w = (c_formant * lifter[None, :]).mean(axis=0)

        min_lag, max_lag = int(sr / 400), int(sr / 65)
        f0_vals: List[float] = []
        for fr in active[::2]:
            ac = np.correlate(fr, fr, mode="full")[len(fr) - 1:]
            if ac[0] > 1e-8 and max_lag < len(ac):
                seg = ac[min_lag:max_lag]
                peak = int(np.argmax(seg))
                if seg[peak] / ac[0] > 0.25:
                    f0_vals.append(float(sr) / float(min_lag + peak))
        f0_arr = np.array(f0_vals, dtype=np.float32) if f0_vals else np.array([150.0], dtype=np.float32)
        f0_log = np.log(np.clip(f0_arr, 50.0, 500.0)) - float(np.log(160.0))

        feat = np.concatenate([
            c_w * 0.6,
            mel_detilt.mean(axis=0) * 3.0,
            np.array(
                [
                    float(f0_log.mean()) * 14.0,
                    float(np.percentile(f0_log, 25)) * 10.0,
                    float(np.percentile(f0_log, 75)) * 10.0,
                ],
                dtype=np.float32,
            ),
        ])
        norm = float(np.linalg.norm(feat)) + 1e-8
        return (feat / norm).astype(np.float32)


def _kaldi_fbank_80(wav: np.ndarray, sr: int = 16000) -> np.ndarray:
    """纯 numpy 实现的 Kaldi 兼容 80 维 log-Mel Fbank（供 3D-Speaker CAM++ ONNX 使用）。

    与 torchaudio.compliance.kaldi.fbank / kaldi-native-fbank 默认参数对齐：
    - 16kHz 单声道，25ms 窗长 / 10ms 帧移，n_fft=512
    - 去直流分量 + preemphasis=0.97 + Povey 窗
    - 20Hz..Nyquist 80 频带 Kaldi 三角滤波器 + log 能量 + 句内均值归一化 (CMVN)
    """
    x = np.asarray(wav, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=1)
    if len(x) == 0:
        return np.zeros((0, 80), dtype=np.float32)
    mx = float(np.max(np.abs(x)))
    if mx <= 1e-6:
        return np.zeros((0, 80), dtype=np.float32)
    # 3D-Speaker / Kaldi 约定输入幅值位于 int16 量纲
    if mx <= 1.5:
        x = x * 32768.0

    frame_len = int(round(sr * 0.025))
    frame_shift = int(round(sr * 0.010))
    n_fft = 1
    while n_fft < frame_len:
        n_fft *= 2
    if len(x) < frame_len:
        return np.zeros((0, 80), dtype=np.float32)

    n_frames = 1 + (len(x) - frame_len) // frame_shift
    idx = np.arange(frame_len)[None, :] + (np.arange(n_frames) * frame_shift)[:, None]
    frames = x[idx].copy()
    frames -= frames.mean(axis=1, keepdims=True)
    frames[:, 1:] -= 0.97 * frames[:, :-1]
    frames[:, 0] *= 0.03

    n = np.arange(frame_len, dtype=np.float32)
    povey = (0.5 - 0.5 * np.cos(2.0 * np.pi * n / (frame_len - 1))) ** 0.85
    frames *= povey[None, :]

    spec = np.abs(np.fft.rfft(frames, n=n_fft, axis=1)) ** 2

    def _hz2mel(f: np.ndarray) -> np.ndarray:
        return 1127.0 * np.log(1.0 + f / 700.0)

    num_bins = 80
    low_mel = float(_hz2mel(np.array(20.0, dtype=np.float64)))
    high_mel = float(_hz2mel(np.array(sr * 0.5, dtype=np.float64)))
    mel_delta = (high_mel - low_mel) / (num_bins + 1)
    fft_freqs = np.arange(n_fft // 2 + 1, dtype=np.float64) * (sr / n_fft)
    fft_mels = _hz2mel(fft_freqs)

    fb = np.zeros((num_bins, n_fft // 2 + 1), dtype=np.float32)
    for b in range(num_bins):
        left = low_mel + b * mel_delta
        center = left + mel_delta
        right = center + mel_delta
        up = (fft_mels - left) / (center - left)
        down = (right - fft_mels) / (right - center)
        fb[b] = np.maximum(0.0, np.minimum(up, down)).astype(np.float32)

    energies = np.maximum(spec @ fb.T, np.finfo(np.float32).eps)
    feats = np.log(energies).astype(np.float32)
    feats -= feats.mean(axis=0, keepdims=True)
    return feats


class _CampPlusOnnxEncoder:
    """3D-Speaker CAM++ 200k (中英文本无关 192 维, Apache-2.0) ONNX 推理封装。"""

    def __init__(self, model_path: str):
        import onnxruntime as ort

        self.model_path = model_path
        self._session = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
        self._input_name = self._session.get_inputs()[0].name

    def embed_utterance(self, wav: np.ndarray, sr: int = 16000) -> Optional[np.ndarray]:
        arr = np.asarray(wav, dtype=np.float32)
        if arr.ndim > 1:
            arr = arr.mean(axis=1)
        if len(arr) < int(sr * 0.3):
            return None
        feats = _kaldi_fbank_80(arr, sr=sr)
        if feats.shape[0] < 10:
            return None
        out = self._session.run(None, {self._input_name: feats[None, :, :]})[0]
        emb = np.asarray(out, dtype=np.float32).reshape(-1)
        if emb.size == 0 or not np.all(np.isfinite(emb)):
            return None
        norm = float(np.linalg.norm(emb))
        if norm <= 1e-8:
            return None
        return (emb / norm).astype(np.float32)


def _decode_with_ffmpeg(audio_bytes: bytes, target_sr: int = 16000) -> Optional[tuple]:
    """用 ffmpeg 将任意浏览器/上传音频（webm/opus/m4a/mp3/mp4）转码为 16kHz 单声道 WAV。"""
    import soundfile as sf

    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-i", "pipe:0",
                "-ac", "1", "-ar", str(target_sr),
                "-f", "wav", "pipe:1",
            ],
            input=audio_bytes,
            capture_output=True,
            timeout=15,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        wav, sr = sf.read(io.BytesIO(proc.stdout), dtype="float32")
        return wav, sr
    except Exception as e:
        logger.debug(f"[speaker_classifier] ffmpeg 转码失败: {e}")
        return None


class SpeakerClassifier:
    """声纹分类器：提取说话人嵌入、注册/识别说话人"""

# @link:block FnInfraDataProcessCoreSpeakerClassifierInit_db75a6 = Structure
    def __init__(self, data_dir: str = "data/speaker_profiles"):
        self.data_dir = data_dir
        self.encoder: Any = None
        self.backend: str = "uninitialized"
        self._initialized = False
        self._speakers: Dict[str, np.ndarray] = {}
        self._speaker_meta: Dict[str, dict] = {}
        self._lock = asyncio.Lock()

# @link:block FnInfraDataProcessCoreSpeakerClassifierInitialize_4332e9 = Structure
    async def initialize(self):
        if self._initialized:
            return
        await self._load_encoder()
        self._load_profiles()
        self._initialized = True
        logger.info(f"声纹分类器初始化完成 (backend={self.backend}, 已加载 {len(self._speakers)} 个说话人)")

# @link:block FnInfraDataProcessCoreSpeakerClassifierLoadEncoder_b4aa82 = Structure
    async def _load_encoder(self):
        try:
            from resemblyzer import VoiceEncoder
            self.encoder = VoiceEncoder()
            self.backend = "resemblyzer"
            logger.info("Resemblyzer VoiceEncoder 加载成功")
            return
        except ImportError as _exc:
            logger.debug("[_load_encoder] 忽略 ImportError: %s", _exc)

        model_path = resolve_campplus_model_path()
        if os.path.isfile(model_path):
            try:
                import onnxruntime  # noqa: F401
                self.encoder = await asyncio.to_thread(_CampPlusOnnxEncoder, model_path)
                self.backend = "campplus_onnx"
                logger.info(f"CAM++ ONNX 声纹编码器加载成功 ({model_path}, 192 维, 中英文本无关)")
                return
            except Exception as e:
                logger.warning(f"CAM++ ONNX 声纹编码器加载失败，尝试回退: {e}")

        self.encoder = _AcousticSpeakerEncoder()
        self.backend = "acoustic_mfcc"
        logger.warning(
            "Resemblyzer 与 CAM++ ONNX 均不可用，已回退到内置声学编码器 (acoustic_mfcc)；"
            "该回退对说话内容与音高敏感，不推荐用于常开麦克风主人门控"
        )

# @link:block FnInfraDataProcessCoreSpeakerClassifierProfilesPath_93c88d = Structure
    def _profiles_path(self) -> str:
        return os.path.join(self.data_dir, "speaker_profiles.json")

# @link:block FnInfraDataProcessCoreSpeakerClassifierEmbeddingsPath_e26061 = Structure
    def _embeddings_path(self) -> str:
        return os.path.join(self.data_dir, "speaker_embeddings.npz")

# @link:block FnInfraDataProcessCoreSpeakerClassifierLoadProfiles_01b0c5 = Structure
    def _load_profiles(self):
        pp = self._profiles_path()
        if os.path.exists(pp):
            try:
                with open(pp, "r", encoding="utf-8") as f:
                    raw_meta = json.load(f)
                if isinstance(raw_meta, dict):
                    self._speaker_meta = {
                        name: _normalize_meta_entry(name, meta, default_backend=self.backend)
                        for name, meta in raw_meta.items()
                    }
                    # 保证全库最多只有一个 owner（如有历史脏数据，只保留第一个）
                    seen_owner = False
                    for name, meta in self._speaker_meta.items():
                        if meta.get("is_owner"):
                            if seen_owner:
                                meta["role"] = "member"
                                meta["is_owner"] = False
                            else:
                                seen_owner = True
                else:
                    self._speaker_meta = {}
            except Exception as e:
                logger.warning(f"加载说话人元数据失败: {e}")
                self._speaker_meta = {}

        ep = self._embeddings_path()
        if os.path.exists(ep):
            try:
                with np.load(ep) as data:
                    for name in data.files:
                        self._speakers[name] = np.array(data[name], copy=True)
            except Exception as e:
                logger.warning(f"加载说话人嵌入失败: {e}")
                self._speakers = {}

# @link:block FnInfraDataProcessCoreSpeakerClassifierSaveProfiles_1c7d9a = Structure
    def _save_profiles(self, *, raise_on_error: bool = False):
        os.makedirs(self.data_dir, exist_ok=True)
        try:
            if self._speakers:
                _atomic_write_npz(self._embeddings_path(), self._speakers)
            else:
                ep = self._embeddings_path()
                if os.path.exists(ep):
                    os.remove(ep)
            _atomic_write_json(self._profiles_path(), self._speaker_meta)
        except Exception as e:
            logger.error(f"保存说话人档案失败: {e}")
            if raise_on_error:
                raise

    def _decode_audio(self, audio_bytes: bytes, sample_rate: int = 16000) -> Tuple[np.ndarray, int]:
        """解码任意支持音频为 16kHz float32 单声道数组。"""
        import soundfile as sf

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp.write(audio_bytes)
            tmp_path = tmp.name

        try:
            try:
                wav, sr = sf.read(tmp_path, dtype="float32")
            except Exception:
                decoded = _decode_with_ffmpeg(audio_bytes, target_sr=sample_rate)
                if decoded is None:
                    raise
                wav, sr = decoded

            wav = np.asarray(wav, dtype=np.float32)
            if len(wav.shape) > 1:
                wav = wav.mean(axis=1)
            if sr != sample_rate:
                try:
                    import librosa
                    wav = librosa.resample(wav, orig_sr=sr, target_sr=sample_rate)
                except ImportError:
                    wav = _resample_linear(wav, sr, sample_rate)
                sr = sample_rate
            return wav, sr
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def _embed_wav(self, wav: np.ndarray, sample_rate: int = 16000) -> Optional[np.ndarray]:
        if isinstance(self.encoder, (_AcousticSpeakerEncoder, _CampPlusOnnxEncoder)):
            if len(wav) < sample_rate * 0.3:
                logger.warning("音频太短（<0.3s），无法提取有效声纹")
                return None
            return self.encoder.embed_utterance(wav, sr=sample_rate)

        from resemblyzer import preprocess_wav
        processed = preprocess_wav(wav, source_sr=sample_rate)
        if len(processed) < sample_rate * 0.3:
            logger.warning("音频太短（<0.3s），无法提取有效声纹")
            return None
        return self.encoder.embed_utterance(processed)

# @link:block FnInfraDataProcessCoreSpeakerClassifierExtractEmbedding_1e0aea = Structure
    async def extract_embedding(self, audio_bytes: bytes, sample_rate: int = 16000) -> Optional[np.ndarray]:
        """从音频字节提取说话人嵌入向量（支持 WAV/FLAC/OGG + ffmpeg WebM/M4A/MP3）"""
        if not self._initialized:
            await self.initialize()
        if self.encoder is None:
            logger.error("声纹模型未加载（encoder 为 None），无法提取声纹")
            return None

        import asyncio
        try:
            wav, sr = await asyncio.to_thread(self._decode_audio, audio_bytes, sample_rate=sample_rate)
            return await asyncio.to_thread(self._embed_wav, wav, sample_rate=sr)
        except Exception as e:
            logger.error(f"声纹提取失败: {e}")
            return None

    async def analyze_sample_quality(
        self,
        audio_bytes: bytes,
        *,
        sample_rate: int = 16000,
        min_duration: float = DEFAULT_OWNER_MIN_DURATION,
        min_speech_ratio: float = DEFAULT_OWNER_MIN_SPEECH_RATIO,
        max_clipping_ratio: float = DEFAULT_OWNER_MAX_CLIPPING_RATIO,
    ) -> Dict[str, Any]:
        """检查单段录音样本质量（时长、有效语音比例、信噪比、削波）并提取声纹向量。"""
        import asyncio
        if not self._initialized:
            await self.initialize()
        if self.encoder is None:
            return {"ok": False, "issues": ["声纹编码器未就绪"], "embedding": None}

        try:
            wav, sr = await asyncio.to_thread(self._decode_audio, audio_bytes, sample_rate=sample_rate)
        except Exception as e:
            return {"ok": False, "issues": [f"音频解码失败: {e}"], "embedding": None}

        duration = float(len(wav)) / float(sr) if sr > 0 else 0.0
        if len(wav) == 0:
            return {
                "ok": False,
                "duration_seconds": 0.0,
                "speech_ratio": 0.0,
                "snr_db": 0.0,
                "clipping_ratio": 0.0,
                "issues": ["音频内容为空"],
                "embedding": None,
            }

        abs_wav = np.abs(wav)
        clipping_ratio = float(np.mean(abs_wav >= 0.99))
        peak = float(np.max(abs_wav))

        win = max(1, int(sr * 0.025))
        hop = max(1, int(sr * 0.010))
        if len(wav) >= win:
            n_frames = 1 + (len(wav) - win) // hop
            idx = np.arange(win)[None, :] + (np.arange(n_frames) * hop)[:, None]
            frames = wav[idx]
            rms = np.sqrt(np.mean(frames ** 2, axis=1) + 1e-12)
            p90 = float(np.percentile(rms, 90))
            p10 = float(np.percentile(rms, 10))
            thr = max(p90 * 0.15, 1e-3)
            speech_ratio = float(np.mean(rms >= thr))
            snr_db = float(20.0 * np.log10((p90 + 1e-6) / (p10 + 1e-6)))
        else:
            speech_ratio = 0.0
            snr_db = 0.0

        issues: List[str] = []
        if duration < min_duration:
            issues.append(f"录音时长过短（{duration:.1f}s < {min_duration:.1f}s）")
        if peak < 1e-3 or speech_ratio < min_speech_ratio:
            issues.append(f"有效人声比例过低（{speech_ratio:.0%}）")
        if clipping_ratio > max_clipping_ratio:
            issues.append(f"音频存在严重削波失真（{clipping_ratio:.1%}）")

        embedding = None
        if not issues:
            embedding = await asyncio.to_thread(self._embed_wav, wav, sample_rate=sr)
            if embedding is None:
                issues.append("无法从音频中提取有效声纹特征")

        return {
            "ok": len(issues) == 0 and embedding is not None,
            "duration_seconds": round(duration, 2),
            "speech_ratio": round(speech_ratio, 3),
            "snr_db": round(snr_db, 1),
            "clipping_ratio": round(clipping_ratio, 4),
            "issues": issues,
            "embedding": embedding,
        }

    def _find_owner_name_unlocked(self) -> Optional[str]:
        for name, meta in self._speaker_meta.items():
            if meta.get("is_owner") or meta.get("role") == "owner":
                if name in self._speakers:
                    return name
        return None

    def has_owner(self) -> bool:
        """同步检查内存中是否已配置主人声纹（未初始化时回退读盘）。"""
        if not self._initialized:
            return get_owner_meta_from_dir(self.data_dir) is not None
        return self._find_owner_name_unlocked() is not None

    def get_owner_info(self) -> Optional[Dict[str, Any]]:
        """返回当前主人声纹元数据（未配置返回 None）。"""
        if not self._initialized:
            return get_owner_meta_from_dir(self.data_dir)
        owner_name = self._find_owner_name_unlocked()
        if not owner_name:
            return None
        return dict(self._speaker_meta[owner_name])

    async def enroll_owner(
        self,
        name: str,
        samples: List[bytes],
        *,
        replace_existing: bool = False,
        old_owner_action: str = "demote",
        min_samples: int = DEFAULT_OWNER_MIN_SAMPLES,
        min_duration: float = DEFAULT_OWNER_MIN_DURATION,
        min_speech_ratio: float = DEFAULT_OWNER_MIN_SPEECH_RATIO,
        max_clipping_ratio: float = DEFAULT_OWNER_MAX_CLIPPING_RATIO,
        min_pairwise_similarity: float = DEFAULT_OWNER_MIN_PAIRWISE_SIMILARITY,
    ) -> Dict[str, Any]:
        """手动分步录入主人声纹（多段质量检查 + 一致性校验 + 原子保存）。"""
        if not self._initialized:
            await self.initialize()

        owner_name = (name or "主人").strip() or "主人"
        if not samples or len(samples) < min_samples:
            return {
                "success": False,
                "code": "INSUFFICIENT_SAMPLES",
                "error": f"至少需要 {min_samples} 段语音样本（当前 {len(samples or [])} 段）",
            }

        async with self._lock:
            existing_owner = self._find_owner_name_unlocked()
            if existing_owner is not None and not replace_existing:
                return {
                    "success": False,
                    "code": "OWNER_ALREADY_EXISTS",
                    "error": f"已存在主人声纹 '{existing_owner}'，请确认替换",
                    "existing_owner": existing_owner,
                }

        embeddings: List[np.ndarray] = []
        durations: List[float] = []
        speech_ratios: List[float] = []
        sample_reports: List[Dict[str, Any]] = []

        for idx, audio_bytes in enumerate(samples):
            report = await self.analyze_sample_quality(
                audio_bytes,
                min_duration=min_duration,
                min_speech_ratio=min_speech_ratio,
                max_clipping_ratio=max_clipping_ratio,
            )
            sample_reports.append({k: v for k, v in report.items() if k != "embedding"})
            if not report["ok"] or report["embedding"] is None:
                return {
                    "success": False,
                    "code": "SAMPLE_QUALITY_FAILED",
                    "error": f"第 {idx + 1} 段样本质量未通过：{'; '.join(report.get('issues') or ['无效音频'])}",
                    "failed_sample_index": idx,
                    "sample_reports": sample_reports,
                }
            emb = np.asarray(report["embedding"], dtype=np.float32)
            emb = emb / (np.linalg.norm(emb) + 1e-8)
            embeddings.append(emb)
            durations.append(float(report.get("duration_seconds") or 0.0))
            speech_ratios.append(float(report.get("speech_ratio") or 0.0))

        # 两两相似度检查：确认多段样本来自同一人
        pair_sims: List[float] = []
        for i in range(len(embeddings)):
            for j in range(i + 1, len(embeddings)):
                sim = float(np.dot(embeddings[i], embeddings[j]) / (
                    np.linalg.norm(embeddings[i]) * np.linalg.norm(embeddings[j]) + 1e-8
                ))
                pair_sims.append(sim)

        min_pair_sim = min(pair_sims) if pair_sims else 1.0
        avg_pair_sim = sum(pair_sims) / len(pair_sims) if pair_sims else 1.0
        if min_pair_sim < min_pairwise_similarity:
            return {
                "success": False,
                "code": "SAMPLES_INCONSISTENT",
                "error": (
                    f"多段样本声纹一致性不足（最低相似度 {min_pair_sim:.2f} < {min_pairwise_similarity:.2f}），"
                    "请确保由同一人在安静环境下重新录制"
                ),
                "pairwise_similarity": round(avg_pair_sim, 4),
                "min_pairwise_similarity": round(min_pair_sim, 4),
                "sample_reports": sample_reports,
            }

        merged = np.mean(np.stack(embeddings, axis=0), axis=0)
        merged = (merged / (np.linalg.norm(merged) + 1e-8)).astype(np.float32)
        now_iso = datetime.datetime.now().isoformat(timespec="seconds")

        quality_summary = {
            "duration_seconds": round(sum(durations), 2),
            "speech_ratio": round(sum(speech_ratios) / len(speech_ratios), 3),
            "pairwise_similarity": round(avg_pair_sim, 4),
        }

        async with self._lock:
            existing_owner = self._find_owner_name_unlocked()
            if existing_owner is not None and not replace_existing:
                return {
                    "success": False,
                    "code": "OWNER_ALREADY_EXISTS",
                    "error": f"已存在主人声纹 '{existing_owner}'，请确认替换",
                    "existing_owner": existing_owner,
                }

            # 处理旧主人：保证全库最多只有一个 owner
            for existing_name, meta in list(self._speaker_meta.items()):
                if existing_name != owner_name and (meta.get("is_owner") or meta.get("role") == "owner"):
                    if old_owner_action == "delete":
                        self._speakers.pop(existing_name, None)
                        self._speaker_meta.pop(existing_name, None)
                    else:
                        meta["role"] = "member"
                        meta["is_owner"] = False
                        meta["updated_at"] = now_iso

            prev_created = (self._speaker_meta.get(owner_name) or {}).get("created_at") or now_iso
            self._speakers[owner_name] = merged
            self._speaker_meta[owner_name] = {
                "name": owner_name,
                "role": "owner",
                "is_owner": True,
                "created_at": prev_created,
                "updated_at": now_iso,
                "registered_at": now_iso,
                "embedding_dim": len(merged),
                "backend": self.backend,
                "enrollment": {
                    "samples": len(samples),
                    "quality": quality_summary,
                },
            }
            self._save_profiles(raise_on_error=True)

        logger.info(
            f"主人声纹录入成功: {owner_name} (samples={len(samples)}, "
            f"pairwise_sim={avg_pair_sim:.3f}, backend={self.backend})"
        )
        return {
            "success": True,
            "speaker": owner_name,
            "role": "owner",
            "is_owner": True,
            "samples": len(samples),
            "quality": quality_summary,
            "embedding_dim": len(merged),
            "updated_at": now_iso,
        }

    async def verify_owner(
        self,
        audio_bytes: bytes,
        threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    ) -> Dict[str, Any]:
        """仅比对当前主人声纹（用于主人测试与严格主人门控）。"""
        if not self._initialized:
            await self.initialize()

        async with self._lock:
            owner_name = self._find_owner_name_unlocked()
            owner_emb = self._speakers.get(owner_name) if owner_name else None
            owner_backend = str((self._speaker_meta.get(owner_name) or {}).get("backend") or "") if owner_name else ""

        if not owner_name or owner_emb is None:
            return {
                "matched": False,
                "is_owner": False,
                "speaker": None,
                "role": None,
                "similarity": 0.0,
                "threshold": threshold,
                "reason": "owner_not_configured",
                "backend": self.backend,
                "owner_backend": owner_backend,
            }

        if (
            owner_backend in _KNOWN_REAL_BACKENDS
            and self.backend in _KNOWN_REAL_BACKENDS
            and owner_backend != self.backend
        ):
            return {
                "matched": False,
                "is_owner": False,
                "speaker": None,
                "role": None,
                "similarity": 0.0,
                "threshold": threshold,
                "reason": "backend_mismatch",
                "backend": self.backend,
                "owner_backend": owner_backend,
            }

        embedding = await self.extract_embedding(audio_bytes)
        if embedding is None:
            return {
                "matched": False,
                "is_owner": False,
                "speaker": None,
                "role": None,
                "similarity": 0.0,
                "threshold": threshold,
                "reason": "extract_failed",
                "backend": self.backend,
                "owner_backend": owner_backend,
            }

        if len(owner_emb) != len(embedding):
            return {
                "matched": False,
                "is_owner": False,
                "speaker": None,
                "role": None,
                "similarity": 0.0,
                "threshold": threshold,
                "reason": "embedding_dim_mismatch",
                "backend": self.backend,
                "owner_backend": owner_backend,
            }

        sim = float(np.dot(embedding, owner_emb) / (
            np.linalg.norm(embedding) * np.linalg.norm(owner_emb) + 1e-8
        ))
        sim_rounded = round(max(0.0, sim), 4)
        matched = sim >= threshold
        return {
            "matched": matched,
            "is_owner": matched,
            "speaker": owner_name if matched else None,
            "role": "owner" if matched else None,
            "similarity": sim_rounded,
            "threshold": threshold,
            "reason": "owner_matched" if matched else "not_owner",
            "backend": self.backend,
            "owner_backend": owner_backend,
        }

    async def delete_owner(self) -> Dict[str, Any]:
        """删除当前主人声纹。"""
        if not self._initialized:
            await self.initialize()
        async with self._lock:
            owner_name = self._find_owner_name_unlocked()
            if not owner_name:
                return {"success": False, "error": "尚未配置主人声纹"}
            self._speakers.pop(owner_name, None)
            self._speaker_meta.pop(owner_name, None)
            self._save_profiles()
        logger.info(f"主人声纹已删除: {owner_name}")
        return {"success": True, "speaker": owner_name}

# @link:block FnInfraDataProcessCoreSpeakerClassifierIdentifySpeaker_e290c7 = Structure
    async def identify_speaker(
        self,
        audio_bytes: bytes,
        threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    ) -> Optional[Dict[str, Any]]:
        """识别说话人：提取声纹 → 与已注册说话人比对 → 返回最匹配结果"""
        embedding = await self.extract_embedding(audio_bytes)
        if embedding is None:
            return None

        async with self._lock:
            if not self._speakers:
                return {
                    "identified": False,
                    "speaker": None,
                    "role": None,
                    "is_owner": False,
                    "similarity": 0.0,
                    "embedding": embedding.tolist(),
                }

            best_name = None
            best_sim = -1.0
            for name, stored_emb in self._speakers.items():
                if len(stored_emb) != len(embedding):
                    continue
                stored_backend = str((self._speaker_meta.get(name) or {}).get("backend") or "")
                if (
                    stored_backend in _KNOWN_REAL_BACKENDS
                    and self.backend in _KNOWN_REAL_BACKENDS
                    and stored_backend != self.backend
                ):
                    continue
                sim = float(np.dot(embedding, stored_emb) / (
                    np.linalg.norm(embedding) * np.linalg.norm(stored_emb) + 1e-8
                ))
                if sim > best_sim:
                    best_sim = sim
                    best_name = name

            identified = best_name is not None and best_sim >= threshold
            meta = self._speaker_meta.get(best_name, {}) if (identified and best_name) else {}
            role = meta.get("role", "member") if identified else None
            is_owner = bool(meta.get("is_owner") or role == "owner") if identified else False
            return {
                "identified": identified,
                "speaker": best_name if identified else None,
                "role": role,
                "is_owner": is_owner,
                "similarity": round(max(0.0, best_sim), 4) if best_sim > -1.0 else 0.0,
                "threshold": threshold,
                "embedding": embedding.tolist(),
            }

# @link:block FnInfraDataProcessCoreSpeakerClassifierRegisterSpeaker_500716 = Structure
    async def register_speaker(self, name: str, audio_bytes: bytes) -> Dict[str, Any]:
        """注册普通说话人（role=member）：不能创建或覆盖主人声纹。"""
        embedding = await self.extract_embedding(audio_bytes)
        if embedding is None:
            return {"success": False, "error": "声纹提取失败，请检查音频质量"}

        now_iso = datetime.datetime.now().isoformat(timespec="seconds")
        async with self._lock:
            existing_meta = self._speaker_meta.get(name) or {}
            if existing_meta.get("is_owner") or existing_meta.get("role") == "owner":
                return {
                    "success": False,
                    "code": "OWNER_PROTECTED",
                    "error": f"'{name}' 是当前主人声纹，请通过主人声音向导修改",
                }
            normalized = embedding / (np.linalg.norm(embedding) + 1e-8)
            self._speakers[name] = normalized
            self._speaker_meta[name] = {
                "name": name,
                "role": "member",
                "is_owner": False,
                "created_at": existing_meta.get("created_at") or now_iso,
                "updated_at": now_iso,
                "registered_at": now_iso,
                "embedding_dim": len(embedding),
                "backend": self.backend,
            }
            self._save_profiles()

        logger.info(f"说话人注册成功: {name} (role=member, backend={self.backend}, dim={len(embedding)})")
        return {"success": True, "speaker": name, "embedding_dim": len(embedding)}

# @link:block FnInfraDataProcessCoreSpeakerClassifierRegisterSpeakerFromEmbedding_14ab = Structure
    async def register_speaker_from_embedding(self, name: str, embedding_list: List[float]) -> Dict[str, Any]:
        """从已有嵌入向量注册普通说话人（role=member）：不能创建或覆盖主人声纹。"""
        now_iso = datetime.datetime.now().isoformat(timespec="seconds")
        async with self._lock:
            existing_meta = self._speaker_meta.get(name) or {}
            if existing_meta.get("is_owner") or existing_meta.get("role") == "owner":
                return {
                    "success": False,
                    "code": "OWNER_PROTECTED",
                    "error": f"'{name}' 是当前主人声纹，不能通过普通注册覆盖",
                }
            emb = np.array(embedding_list, dtype=np.float32)
            normalized = emb / (np.linalg.norm(emb) + 1e-8)
            self._speakers[name] = normalized
            self._speaker_meta[name] = {
                "name": name,
                "role": "member",
                "is_owner": False,
                "created_at": existing_meta.get("created_at") or now_iso,
                "updated_at": now_iso,
                "registered_at": now_iso,
                "embedding_dim": len(embedding_list),
                "backend": self.backend,
            }
            self._save_profiles()

        logger.info(f"说话人注册成功 (from embedding): {name} (role=member)")
        return {"success": True, "speaker": name}

# @link:block FnInfraDataProcessCoreSpeakerClassifierListSpeakers_d6b38e = Structure
    async def list_speakers(self) -> List[Dict[str, Any]]:
        async with self._lock:
            result = []
            for name, meta in self._speaker_meta.items():
                role = meta.get("role", "owner" if meta.get("is_owner") else "member")
                result.append({
                    "name": name,
                    "role": role,
                    "is_owner": role == "owner",
                    "created_at": meta.get("created_at") or meta.get("registered_at", ""),
                    "updated_at": meta.get("updated_at") or meta.get("registered_at", ""),
                    "registered_at": meta.get("registered_at", ""),
                    "embedding_dim": meta.get("embedding_dim", DEFAULT_EMBEDDING_DIM),
                    "backend": meta.get("backend", self.backend),
                    "enrollment": meta.get("enrollment"),
                })
            return result

# @link:block FnInfraDataProcessCoreSpeakerClassifierDeleteSpeaker_f09117 = Structure
    async def delete_speaker(self, name: str) -> Dict[str, Any]:
        async with self._lock:
            if name not in self._speakers:
                return {"success": False, "error": f"说话人 '{name}' 不存在"}
            was_owner = bool((self._speaker_meta.get(name) or {}).get("is_owner"))
            del self._speakers[name]
            self._speaker_meta.pop(name, None)
            self._save_profiles()
        logger.info(f"说话人删除: {name} (was_owner={was_owner})")
        return {"success": True, "speaker": name, "was_owner": was_owner}

# @link:block FnInfraDataProcessCoreSpeakerClassifierCompareEmbeddings_a99011 = Structure
    async def compare_embeddings(
        self, emb1: List[float], emb2: List[float]
    ) -> float:
        a = np.array(emb1, dtype=np.float32)
        b = np.array(emb2, dtype=np.float32)
        sim = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-8))
        return round(sim, 4)


_default_classifier: Optional[SpeakerClassifier] = None


# @link:block FnInfraDataProcessCoreSpeakerClassifierGetDefaultClassifier_02b856 = Structure
async def get_default_classifier() -> SpeakerClassifier:
    global _default_classifier
    if _default_classifier is None:
        from config.settings import settings
        data_dir = getattr(settings, "VOICEPRINT_DATA_DIR", "data/speaker_profiles")
        _default_classifier = SpeakerClassifier(data_dir=data_dir)
        await _default_classifier.initialize()
    return _default_classifier
