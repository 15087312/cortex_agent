"""在新进程检查启动期依赖，避免 pytest 收集阶段的模块缓存影响结果。"""
import os
from pathlib import Path
import subprocess
import sys


def test_startup_defers_desktop_dependencies(tmp_path):
    script = """
import sys
import utils.port_discovery
assert "config.settings" not in sys.modules

from infra.tool_manager.tools import mouse_keyboard
import modules.output_system.api
import modules.desktop_pet.skydive_api

assert mouse_keyboard._controller is None
assert "pyautogui" not in sys.modules
assert "modules.desktop_pet.skydive_runtime.orchestrator" not in sys.modules
"""
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
             "LOGGING_ENABLED": "false"},
        check=True,
        timeout=30,
    )
