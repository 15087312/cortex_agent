"""~/.cordex/ 存储管理 — 日志、编辑历史、技能、计划、TODO"""

import json
from pathlib import Path
from typing import Any, Dict, List

OPENER_DIR = Path.home() / ".cordex"
DIRS = {
    "debug": OPENER_DIR / "debug",
    "skills": OPENER_DIR / "skills",
    "plans": OPENER_DIR / "plans",
    "todos": OPENER_DIR / "todos",
    "edits": OPENER_DIR / "edits",
    "memories": OPENER_DIR / "memories",
    "projects": OPENER_DIR / "projects",
}

for d in DIRS.values():
    d.mkdir(parents=True, exist_ok=True)


# @link:block FnCliTuiServicesCordexStoreWriteEditHistory_8fdf07 = Structure
def write_edit_history(session_id: str, edits: List[Dict[str, Any]]):
    path = DIRS["edits"] / f"{session_id}.json"
    path.write_text(json.dumps(edits, ensure_ascii=False, indent=2), encoding="utf-8")


# @link:block FnCliTuiServicesCordexStoreReadEditHistory_91c91d = Structure
def read_edit_history(session_id: str) -> List[Dict[str, Any]]:
    path = DIRS["edits"] / f"{session_id}.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return []
    return []
