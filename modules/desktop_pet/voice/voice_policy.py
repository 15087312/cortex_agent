"""桌宠/感知语音常开策略（集中计算层，核心实现位于 infra/voice_policy.py）。"""
from __future__ import annotations

# @link:block FnModulesDesktopPetVoiceVoicePolicyReexport_1c4e33 = Structure
from infra.voice_policy import evaluate_voice_policy, get_owner_status_sync  # noqa: F401

__all__ = ["evaluate_voice_policy", "get_owner_status_sync"]
