"""声纹识别统一门控 (Voiceprint Gate)

将 `config/settings.py` 中的 `VOICEPRINT_ENABLED` / `VOICEPRINT_THRESHOLD` /
`VOICEPRINT_AUTO_REGISTER` 与 `infra.data_process.core.speaker_classifier` 接入语音输入链路
（BackendMicListener / RealtimeVoicePipeline / VoiceDetector / HotkeyVoiceDetector / 手动录音端点）：

核心策略（fail-closed）：
- `mode="always_on"`（常开模式，默认 `owner_required=True`）：
  1. 未开启 `VOICEPRINT_ENABLED` → 拒绝（`voiceprint_disabled`），绝不允许无验证常开；
  2. 未配置 `role=owner` → 拒绝（`owner_not_configured`）；
  3. 音频为空 / 声纹提取失败 / 异常 → 全部拒绝（fail-closed）；
  4. 非主人 / 普通 member / 相似度不足 → 全部拒绝（`not_owner`），永不自动注册；
  5. 仅当命中 `role=owner` 且相似度 >= 阈值 → 放行（`owner_matched`）。
- `mode="manual"`（手动录音模式）：
  1. 未配置 `role=owner` → 放行（`no_owner_configured`），走普通 ASR；
  2. 已配置 `role=owner` → 必须命中主人，否则拒绝（fail-closed）。
- 丢弃的非主人语音仅累计无内容计数指标，绝不记录非主人语音文本。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import io
import threading
import wave
from typing import Any, Dict, Optional

from utils.logger import setup_logger

logger = setup_logger("perception_voiceprint_gate")

_metrics_lock = threading.Lock()
_dropped_non_owner_segments = 0


def record_dropped_segment() -> int:
    """记录一段被门控丢弃的非主人音频（仅无内容计数，不记录任何文本）。"""
    global _dropped_non_owner_segments
    with _metrics_lock:
        _dropped_non_owner_segments += 1
        return _dropped_non_owner_segments


def get_dropped_segments_count() -> int:
    with _metrics_lock:
        return _dropped_non_owner_segments


def pcm_to_wav(pcm_data: bytes, sample_rate: int = 16000, sample_width: int = 2, channels: int = 1) -> bytes:
    """将原始 PCM 字节流封装为标准 WAV 字节流，供声纹编码器读取。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_data)
    return buf.getvalue()


def _next_auto_speaker_name(existing_speakers: list) -> str:
    existing_names = {
        str(item.get("name") if isinstance(item, dict) else item)
        for item in (existing_speakers or [])
    }
    idx = len(existing_names) + 1
    while f"speaker_{idx}" in existing_names:
        idx += 1
    return f"speaker_{idx}"


def _make_result(
    *,
    enabled: bool,
    allowed: bool,
    identified: bool = False,
    is_owner: bool = False,
    speaker: Optional[str] = None,
    role: Optional[str] = None,
    similarity: float = 0.0,
    auto_registered: bool = False,
    reason: str = "",
) -> Dict[str, Any]:
    return {
        "enabled": enabled,
        "allowed": allowed,
        "identified": identified,
        "is_owner": is_owner,
        "speaker": speaker,
        "role": role,
        "similarity": round(float(similarity or 0.0), 4),
        "auto_registered": auto_registered,
        "reason": reason,
    }


async def _has_owner_in_classifier(classifier: Any) -> bool:
    if hasattr(classifier, "has_owner"):
        try:
            res = classifier.has_owner()
            if isinstance(res, bool):
                return res
        except (AttributeError, RuntimeError, OSError) as _exc:
            logger.warning("[_has_owner_in_classifier] classifier.has_owner 调用失败，回退文件探测: %s", _exc)
    try:
        speakers = await classifier.list_speakers()
        return any(
            isinstance(item, dict) and (item.get("is_owner") or item.get("role") == "owner")
            for item in (speakers or [])
        )
    except Exception:
        return False


async def evaluate_voiceprint_async(
    audio_bytes: bytes,
    *,
    mode: str = "always_on",
    owner_required: bool = True,
    sample_rate: int = 16000,
    is_raw_pcm: bool = True,
    classifier: Optional[Any] = None,
) -> Dict[str, Any]:
    """异步声纹判定：返回统一结构 {enabled, allowed, identified, is_owner, speaker, role, similarity, auto_registered, reason}。"""
    from config.settings import settings

    mode_norm = (mode or "always_on").strip().lower()
    if mode_norm not in ("always_on", "manual"):
        mode_norm = "always_on"

    vp_enabled = bool(getattr(settings, "VOICEPRINT_ENABLED", False))
    raw_thr = getattr(settings, "VOICEPRINT_THRESHOLD", 0.75)
    threshold = 0.75 if raw_thr is None or raw_thr == "" else max(0.0, float(raw_thr))

    # 常开模式：声纹开关未开启时，fail-closed 拒绝（绝不允许无验证常开）
    if mode_norm == "always_on" and owner_required and not vp_enabled:
        record_dropped_segment()
        return _make_result(
            enabled=False,
            allowed=False,
            reason="voiceprint_disabled",
        )

    # 非主人模式（普通测试）且声纹关闭时直通
    if not owner_required and not vp_enabled:
        return _make_result(
            enabled=False,
            allowed=True,
            reason="disabled",
        )

    try:
        if classifier is None:
            from infra.data_process.core.speaker_classifier import get_default_classifier
            classifier = await get_default_classifier()

        # ── 主人严格模式（always_on / manual）──
        if owner_required:
            owner_exists = await _has_owner_in_classifier(classifier)
            if not owner_exists:
                if mode_norm == "manual":
                    # 手动录音在无主人时允许走普通 ASR
                    return _make_result(
                        enabled=vp_enabled,
                        allowed=True,
                        reason="no_owner_configured",
                    )
                record_dropped_segment()
                return _make_result(
                    enabled=vp_enabled,
                    allowed=False,
                    reason="owner_not_configured",
                )

            if not audio_bytes:
                record_dropped_segment()
                return _make_result(
                    enabled=True,
                    allowed=False,
                    reason="empty_audio",
                )

            if threshold <= 0.0:
                owner_info = classifier.get_owner_info() if hasattr(classifier, "get_owner_info") else None
                speaker = (owner_info or {}).get("name") or "主人"
                logger.info(f"[VoiceprintGate] 阈值为 0，直通放行: {speaker} (mode={mode_norm})")
                return _make_result(
                    enabled=True,
                    allowed=True,
                    identified=True,
                    is_owner=True,
                    speaker=speaker,
                    role="owner",
                    similarity=1.0,
                    reason="owner_matched",
                )

            wav_bytes = pcm_to_wav(audio_bytes, sample_rate=sample_rate) if is_raw_pcm else audio_bytes

            if hasattr(classifier, "verify_owner"):
                res = await classifier.verify_owner(wav_bytes, threshold=threshold)
            else:
                # 兼容仅实现 identify_speaker 的测试桩
                ident = await classifier.identify_speaker(wav_bytes, threshold=threshold)
                if ident is None:
                    res = {"matched": False, "is_owner": False, "similarity": 0.0, "reason": "extract_failed"}
                else:
                    is_own = bool(ident.get("identified") and (ident.get("is_owner") or ident.get("role") == "owner"))
                    res = {
                        "matched": is_own,
                        "is_owner": is_own,
                        "speaker": ident.get("speaker") if is_own else None,
                        "role": "owner" if is_own else None,
                        "similarity": float(ident.get("similarity") or 0.0),
                        "reason": "owner_matched" if is_own else "not_owner",
                    }

            if res.get("matched") and res.get("is_owner"):
                speaker = res.get("speaker") or "主人"
                sim = float(res.get("similarity") or 0.0)
                logger.info(f"[VoiceprintGate] 主人验证通过: {speaker} (mode={mode_norm}, sim={sim:.3f} >= {threshold:.2f})")
                return _make_result(
                    enabled=True,
                    allowed=True,
                    identified=True,
                    is_owner=True,
                    speaker=speaker,
                    role="owner",
                    similarity=sim,
                    reason="owner_matched",
                )

            reason = str(res.get("reason") or "not_owner")
            sim = float(res.get("similarity") or 0.0)
            record_dropped_segment()
            logger.debug(
                f"[VoiceprintGate] 拦截非主人音频 (mode={mode_norm}, reason={reason}, sim={sim:.3f} < {threshold:.2f})"
            )
            return _make_result(
                enabled=True,
                allowed=False,
                identified=False,
                is_owner=False,
                speaker=None,
                role=None,
                similarity=sim,
                reason=reason,
            )

        # ── 非主人模式（仅限普通说话人识别/测试，永不创建 owner）──
        if not audio_bytes:
            return _make_result(enabled=True, allowed=False, reason="empty_audio")

        auto_register = bool(getattr(settings, "VOICEPRINT_AUTO_REGISTER", False))
        wav_bytes = pcm_to_wav(audio_bytes, sample_rate=sample_rate) if is_raw_pcm else audio_bytes
        existing = await classifier.list_speakers()
        result = await classifier.identify_speaker(wav_bytes, threshold=threshold)
        if result is None:
            return _make_result(enabled=True, allowed=False, reason="extract_failed")

        similarity = float(result.get("similarity") or 0.0)
        if result.get("identified"):
            speaker = result.get("speaker")
            role = result.get("role") or ("owner" if result.get("is_owner") else "member")
            return _make_result(
                enabled=True,
                allowed=True,
                identified=True,
                is_owner=(role == "owner"),
                speaker=speaker,
                role=role,
                similarity=similarity,
                reason="owner_matched" if role == "owner" else "matched",
            )

        if auto_register and result.get("embedding"):
            new_name = _next_auto_speaker_name(existing)
            await classifier.register_speaker_from_embedding(new_name, result["embedding"])
            return _make_result(
                enabled=True,
                allowed=True,
                identified=True,
                is_owner=False,
                speaker=new_name,
                role="member",
                similarity=1.0,
                auto_registered=True,
                reason="auto_registered",
            )

        return _make_result(
            enabled=True,
            allowed=False,
            identified=False,
            is_owner=False,
            similarity=similarity,
            reason="no_profiles_registered" if not existing else "unknown_speaker",
        )
    except Exception as e:
        record_dropped_segment()
        logger.warning(f"[VoiceprintGate] 声纹判定异常，fail-closed 拒绝 (mode={mode_norm}): {e}")
        return _make_result(
            enabled=True,
            allowed=False,
            reason=f"error:{type(e).__name__}",
        )


def evaluate_voiceprint(
    audio_bytes: bytes,
    *,
    mode: str = "always_on",
    owner_required: bool = True,
    sample_rate: int = 16000,
    is_raw_pcm: bool = True,
    classifier: Optional[Any] = None,
) -> Dict[str, Any]:
    """同步声纹判定入口（兼容同步后台线程与运行中事件循环内调用）。"""
    coro = evaluate_voiceprint_async(
        audio_bytes,
        mode=mode,
        owner_required=owner_required,
        sample_rate=sample_rate,
        is_raw_pcm=is_raw_pcm,
        classifier=classifier,
    )
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result(timeout=15)
