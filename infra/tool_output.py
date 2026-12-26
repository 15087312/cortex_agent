"""工具、MCP 与模型共用的正文预算。元数据和换行转义不占正文额度。"""

from __future__ import annotations

from pathlib import Path

MAX_TOOL_RESULT_CHARS = 4096
ARTIFACT_ROOT = Path(__file__).resolve().parents[1] / "data" / "tool_artifacts"


def tool_result_budget() -> int:
    from config.settings import settings

    return max(512, int(settings.OBSERVATION_MASKING_THRESHOLD_CHARS))


def read_budget(requested: int = 0) -> int:
    ceiling = tool_result_budget()
    try:
        value = int(requested or 0)
    except (TypeError, ValueError):
        return ceiling
    return value if 0 < value < ceiling else ceiling


def is_artifact(path: str | Path | None, root: Path = ARTIFACT_ROOT) -> bool:
    if not path:
        return False
    try:
        target = Path(path).expanduser().resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return False
    if target.is_relative_to(root.resolve()) or target.is_relative_to(ARTIFACT_ROOT.resolve()):
        return True
    # 先前会话可能使用另一个工作区，回读其归档路径时同样按页返回。
    return any(parent.name == "tool_artifacts" and parent.parent.name == "data" for parent in target.parents)


def stream_budgets(stdout: str, stderr: str, budget: int) -> tuple[int, int]:
    """短流完整保留，两条长流平分额度。"""
    first = min(len(stdout), max(budget // 2, budget - len(stderr)))
    return first, min(len(stderr), budget - first)


# @link:block FnInfraMcpCombinedProviderTruncateText_0a01ec = Structure
def truncate_text(text: str, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[已截断，返回 {limit}/{len(text)} 字符]"
