"""测试 Skydive 浮动标注工具条权限持久化与虚拟屏悬浮预览小窗占位/纯逻辑。"""
from __future__ import annotations

from pathlib import Path

from frontend.skydive_toolbar import SkydivePermissionPrefs


def test_permission_prefs_roundtrip_and_sanitization(tmp_path: Path):
    prefs_file = tmp_path / "skydive_prefs.json"
    prefs = SkydivePermissionPrefs(
        allow_screen_read=True,
        allow_voice_live=False,
        allow_annotations=True,
        allow_watch_alert=True,
        allow_self_window=False,
        pointer_mode="speed_first",
    )
    prefs.save(prefs_file)
    loaded = SkydivePermissionPrefs.load(prefs_file)
    assert loaded.to_dict() == prefs.to_dict()

    # 非法 pointer_mode 自动回落为安全的 smooth_first
    bad = SkydivePermissionPrefs.from_dict({"pointer_mode": "unknown"})
    assert bad.pointer_mode == "smooth_first"

    # 不存在的文件返回默认配置
    missing = SkydivePermissionPrefs.load(tmp_path / "missing.json")
    assert missing.allow_screen_read is True
    assert missing.allow_self_window is False
