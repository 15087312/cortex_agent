"""Risk 模式独立配置原子持久化与乐观锁版本管理。"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, Tuple

from modules.thinking.risk.contracts import RiskSettingsModel
from utils.logger import setup_logger

logger = setup_logger("risk_config_store")

_LOCK = threading.RLock()


class ConfigVersionConflictError(RuntimeError):
    """配置版本冲突（对应 HTTP 409）。"""


class RiskConfigStore:
    """将 Risk 设置原子保存到 ~/.cortex/risk_settings.json。"""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or (Path.home() / ".cortex" / "risk_settings.json")
        self._version = 0
        self._settings = RiskSettingsModel()
        self._loaded = False

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with _LOCK:
            if self._loaded:
                return
            if self._path.exists():
                try:
                    raw = json.loads(self._path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        ver = raw.get("version", 0)
                        if isinstance(ver, int) and not isinstance(ver, bool) and ver >= 0:
                            self._version = ver
                        cfg = raw.get("settings")
                        if isinstance(cfg, dict):
                            self._settings = RiskSettingsModel.model_validate(cfg)
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    logger.warning("[RiskConfigStore] 读取配置失败，使用默认值: %s", exc)
            self._loaded = True

    def get(self) -> Tuple[int, RiskSettingsModel]:
        self._ensure_loaded()
        with _LOCK:
            return self._version, self._settings.model_copy(deep=True)

    def save(
        self,
        new_settings: RiskSettingsModel | Dict[str, Any],
        *,
        expected_version: int | None = None,
    ) -> Tuple[int, RiskSettingsModel]:
        """校验后原子落盘，成功后切换内存版本；过期版本抛 ConfigVersionConflictError。"""
        self._ensure_loaded()
        validated = (
            new_settings
            if isinstance(new_settings, RiskSettingsModel)
            else RiskSettingsModel.model_validate(new_settings)
        )
        with _LOCK:
            if expected_version is not None and expected_version != self._version:
                raise ConfigVersionConflictError(
                    f"配置版本冲突：期望 {expected_version}，当前 {self._version}"
                )
            next_version = self._version + 1
            payload = {
                "version": next_version,
                "settings": validated.model_dump(mode="json"),
            }
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            try:
                tmp.write_text(
                    json.dumps(payload, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                os.replace(tmp, self._path)
            except Exception:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            # 落盘成功后再切换内存状态
            self._version = next_version
            self._settings = validated.model_copy(deep=True)
            return self._version, self._settings.model_copy(deep=True)


_default_store: RiskConfigStore | None = None
_default_store_lock = threading.Lock()


def get_risk_config_store() -> RiskConfigStore:
    global _default_store
    if _default_store is None:
        with _default_store_lock:
            if _default_store is None:
                _default_store = RiskConfigStore()
    return _default_store
