"""工作区目录解析、默认路径锚定与边界访问校验。

语义：
- WORKSPACE_DIR 为空（""）：不限制工作区，工具保持默认行为（全盘可访问，相对路径按进程 cwd 解析）。
- WORKSPACE_DIR 非空（绝对路径）：
  1. check_workspace_boundary(): 拦截指向工作区之外的绝对/越界相对路径（如 `../../etc/passwd`）；
  2. apply_workspace_defaults(): 将相对路径自动锚定到工作区目录，并为命令/开发类工具自动注入默认 workdir/cwd。
"""
from __future__ import annotations

import contextvars
import inspect
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

# 工具参数中常见的路径字段名
_PATH_PARAM_KEYS = frozenset({
    "path",
    "file_path",
    "filepath",
    "dir_path",
    "directory",
    "workdir",
    "cwd",
    "target_path",
    "src",
    "dst",
    "source",
    "destination",
    "root",
    "repo_path",
    "paths",
})

# 忽略工作区路径校验的纯网络/非文件系统工具
_NON_FS_TOOLS = frozenset({
    "web_search",
    "web_fetch",
    "calc",
    "calc_advanced",
    "calc_sum",
    "calc_avg",
    "event_query",
    "knowledge_search",
    "todo",
    "open_app",
    "mouse_click",
    "keyboard_type",
    "take_screenshot",
    "understand_screen",
})


# 每轮委托 / 每个 runner 的工作区上下文（优先于全局 settings.WORKSPACE_DIR）
_current_workdir: contextvars.ContextVar = contextvars.ContextVar(
    "current_workdir", default=""
)


# @link:block FnInfraWorkspaceSetCurrentWorkdir_94b4da = Structure
def set_current_workdir(path: str):
    """设置当前执行上下文的工作区（返回 token，供 reset_current_workdir）。"""
    return _current_workdir.set((path or "").strip())


# @link:block FnInfraWorkspaceResetCurrentWorkdir_8e9081 = Structure
def reset_current_workdir(token) -> None:
    """恢复上一个工作区上下文。"""
    try:
        _current_workdir.reset(token)
    except (ValueError, LookupError) as _exc:
        import logging as _logging; _logging.getLogger(__name__).debug("[reset_current_workdir] ContextVar token 重置跳过: %s", _exc)


# @link:block FnInfraWorkspaceGetCurrentWorkdir_cdaf52 = Structure
def get_current_workdir() -> str:
    """读取当前执行上下文的工作区（未设置返回空串）。"""
    return _current_workdir.get() or ""


# @link:block FnInfraWorkspaceGetWorkspaceDir_731509 = Structure
def get_workspace_dir() -> str:
    """读取当前生效的工作区绝对路径：优先 per-runner 上下文，其次全局设置；未限制时返回空字符串 ''。"""
    ctx = _current_workdir.get()
    if ctx:
        return ctx
    try:
        from config.settings import settings
        return settings.effective_workspace_dir
    except ImportError:
        return ""


# @link:block FnInfraWorkspaceIsUrl_e6b850 = Structure
def _is_url(value: str) -> bool:
    low = value.strip().lower()
    return low.startswith(("http://", "https://", "ftp://", "ws://", "wss://", "data:"))


# @link:block FnInfraWorkspaceIterPathValues_8d76fc = Structure
def _iter_path_values(params: Dict[str, Any]) -> Iterable[Tuple[str, str]]:
    for key, val in (params or {}).items():
        if key not in _PATH_PARAM_KEYS:
            continue
        if isinstance(val, str) and val.strip():
            yield key, val.strip()
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    yield key, item.strip()


# @link:block FnInfraWorkspaceResolveUnder_50634d = Structure
def _resolve_under(raw_path: str, base: Path) -> Path:
    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        p = base / p
    return p.resolve(strict=False)


# @link:block FnInfraWorkspaceIsWithin_2ffcb4 = Structure
def _is_within(target: Path, base: Path) -> bool:
    try:
        target.relative_to(base)
        return True
    except ValueError:
        return False


# @link:block FnInfraWorkspaceCheckWorkspaceBoundary_0bde08 = Structure
def check_workspace_boundary(
    tool_name: str,
    params: Optional[Dict[str, Any]],
    workspace_dir: Optional[str] = None,
) -> Tuple[bool, str]:
    """校验工具调用的路径参数是否落在当前工作区内。

    Returns:
        (allowed, reason)
    """
    ws = get_workspace_dir() if workspace_dir is None else (workspace_dir or "").strip()
    if not ws:
        return True, ""

    if tool_name in _NON_FS_TOOLS or not params:
        return True, ""

    base = Path(ws).expanduser().resolve(strict=False)

    for key, raw in _iter_path_values(params):
        if _is_url(raw):
            continue
        resolved = _resolve_under(raw, base)
        if not _is_within(resolved, base):
            return (
                False,
                f"[工作区拦截] 工具 {tool_name} 的参数 {key}=「{raw}」（解析为 {resolved}）"
                f"超出当前工作区「{base}」范围。如需访问其他目录，请切换工作区或将工作区设为「不限制」。",
            )

    return True, ""


# @link:block FnInfraWorkspaceApplyWorkspaceDefaults_2c5d71 = Structure
def apply_workspace_defaults(
    tool_name: str,
    params: Optional[Dict[str, Any]],
    func: Any = None,
    workspace_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """当工作区非空时：
    1. 为支持 workdir / cwd 参数但未传值的工具自动填充工作区目录；
    2. 将文件/目录类工具中的相对路径锚定到工作区目录（绝对路径与 URL 原样保留）。
    """
    out = dict(params or {})
    ws = get_workspace_dir() if workspace_dir is None else (workspace_dir or "").strip()
    if not ws or tool_name in _NON_FS_TOOLS:
        return out

    base = Path(ws).expanduser().resolve(strict=False)
    base_str = str(base)

    # 1. 若函数签名接收 workdir / cwd 且调用方未传，自动注入工作区目录
    if func is not None:
        try:
            sig = inspect.signature(func)
            for wd_key in ("workdir", "cwd"):
                if wd_key in sig.parameters and not out.get(wd_key):
                    out[wd_key] = base_str
                    break
        except (TypeError, ValueError) as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[apply_workspace_defaults] 忽略 (TypeError, ValueError): %s", _exc)

    # 2. 相对路径锚定到工作区目录
    for key in list(out.keys()):
        if key not in _PATH_PARAM_KEYS:
            continue
        val = out[key]
        if isinstance(val, str) and val.strip() and not _is_url(val):
            p = Path(val.strip()).expanduser()
            if not p.is_absolute():
                out[key] = str((base / p).resolve(strict=False))
        elif isinstance(val, list):
            new_list = []
            for item in val:
                if isinstance(item, str) and item.strip() and not _is_url(item):
                    p = Path(item.strip()).expanduser()
                    new_list.append(str((base / p).resolve(strict=False)) if not p.is_absolute() else item)
                else:
                    new_list.append(item)
            out[key] = new_list

    return out
