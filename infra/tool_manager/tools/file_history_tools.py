"""
file_history 工具集 — 文件修改历史记录与回滚

参考 opencode 设计：每次文件修改前记录 initial，修改后记录新版本。
支持按版本回滚。
"""
import os
import stat
import sys
from pathlib import Path
from typing import Dict, Any, Optional, Tuple

from infra.tool_manager.tool_registry import ToolRegistry
from infra.tool_manager.service_registry import get_capability

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024  # 2 MiB
_SENSITIVE_NAMES = frozenset({
    ".env",
    ".webui_secret_key",
    ".ui-bridge",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "settings.json",
    "user_config.json",
    "sensitive_setup_state.json",
})
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".db", ".sqlite", ".sqlite3")
_SENSITIVE_DIRS = frozenset({".ssh", ".aws", ".gnupg", ".kube"})


def _is_broad_root(path: Path) -> bool:
    """判断路径是否为系统根目录或用户主目录（禁止作为工作区白名单根）。"""
    if path.parent == path:
        return True
    try:
        if path == Path.home().resolve():
            return True
    except (OSError, RuntimeError):
        pass
    return False


def _allowed_workspace_roots() -> Tuple[Path, ...]:
    roots = []
    candidates = [_PROJECT_ROOT]
    if not getattr(sys, "frozen", False):
        try:
            cwd = Path.cwd().resolve()
            if not _is_broad_root(cwd):
                candidates.append(cwd)
        except OSError:
            pass
    for cand in candidates:
        try:
            r = cand.resolve()
            if r not in roots and not _is_broad_root(r):
                roots.append(r)
        except OSError:
            continue
    return tuple(roots)


def _is_sensitive_file(path: Path) -> bool:
    name = path.name.lower()
    parts_lower = [p.lower() for p in path.parts]
    if any(part in _SENSITIVE_DIRS for part in parts_lower[:-1]):
        return True
    if ".git" in parts_lower[:-1] and name == "config":
        return True
    if name in _SENSITIVE_NAMES:
        return True
    if name.startswith(".env.") or name.startswith("id_rsa"):
        return True
    if name.endswith(_SENSITIVE_SUFFIXES):
        return True
    return False


def _validate_workspace_path(file_path: str) -> Tuple[Optional[Path], Optional[str]]:
    """校验路径必须位于允许的工作区目录内，且禁止访问敏感凭据/密钥文件与受保护私聊目录。"""
    if not file_path or not isinstance(file_path, str):
        return None, "file_path 不能为空"
    from infra.private_isolation import is_protected_private_path

    if is_protected_private_path(file_path):
        return None, "[私聊隔离拦截] 禁止访问受保护私聊存储或本机凭据"
    try:
        resolved = Path(file_path).resolve()
    except (OSError, ValueError) as exc:
        return None, f"无效文件路径: {exc}"
    if is_protected_private_path(resolved):
        return None, "[私聊隔离拦截] 禁止访问受保护私聊存储或本机凭据"
    if not any(resolved.is_relative_to(root) for root in _allowed_workspace_roots()):
        return None, f"禁止访问工作区外的文件: {file_path}"
    if _is_sensitive_file(resolved):
        return None, f"禁止访问敏感配置文件或密钥: {resolved.name}"
    return resolved, None


# @link:block FnInfraToolManagerToolsFileHistoryToolsGetHistory_5cb86c = Structure
def _get_history() -> Any:
    """从能力端口获取 file_history 服务；未注册返回 None"""
    factory = get_capability("file_history")
    return factory() if factory is not None else None


# @link:block FnInfraToolManagerToolsFileHistoryToolsGetSessionId_c7bb60 = Structure
def _get_session_id(**kwargs) -> str:
    """从工具参数中获取 session_id"""
    return kwargs.get("_session_id", "default")


# @link:block FnInfraToolManagerToolsFileHistoryToolsRecordFileChange_ee5c89 = Structure
@ToolRegistry.register(
    "record_file_change",
    description="记录文件修改。在编辑/写入文件前后调用：先 record_file_change(action='before') 记录原始内容，"
                "修改文件后调用 record_file_change(action='after') 记录新内容。",
    params={
        "action": "操作类型: before（记录修改前）/ after（记录修改后）",
        "file_path": "文件绝对路径",
        "content": "文件内容（after 时必填）",
    },
    risk_level="LOW",
    category="admin",
)
def record_file_change(action: str, file_path: str, content: str = "", **kwargs) -> Dict[str, Any]:
    """记录文件修改历史"""
    session_id = _get_session_id(**kwargs)
    history = _get_history()
    if history is None:
        return {"success": False, "error": "file_history 服务未注册"}
    resolved, err = _validate_workspace_path(file_path)
    if err or resolved is None:
        return {"success": False, "error": err or "非法路径"}
    abs_path = str(resolved)

    if action == "before":
        # 读取当前文件内容并记录为 initial
        try:
            current_content = ""
            if resolved.exists():
                st = resolved.stat()
                if not stat.S_ISREG(st.st_mode):
                    return {"success": False, "error": f"目标不是普通文件，拒绝读取: {resolved.name}"}
                file_size = st.st_size
                if file_size > _MAX_SNAPSHOT_BYTES:
                    return {
                        "success": False,
                        "error": f"文件过大 ({file_size} bytes)，超过快照上限 {_MAX_SNAPSHOT_BYTES} bytes",
                    }
                with open(resolved, "r", encoding="utf-8") as f:
                    current_content = f.read()
            vid = history.record_initial(session_id, abs_path, current_content)
            return {"success": True, "version_id": vid, "action": "recorded_initial",
                    "path": abs_path, "content_length": len(current_content)}
        except Exception as e:
            return {"success": False, "error": str(e)}

    elif action == "after":
        if not content:
            return {"success": False, "error": "after 操作需要提供 content 参数"}
        vid = history.record_version(session_id, abs_path, content)
        return {"success": True, "version_id": vid, "action": "recorded_version",
                "path": abs_path, "content_length": len(content)}

    return {"success": False, "error": f"未知操作: {action}，支持 before/after"}


# @link:block FnInfraToolManagerToolsFileHistoryToolsRollbackFile_5bd85f = Structure
@ToolRegistry.register(
    "rollback_file",
    description="将文件回滚到 AI 修改前的状态（initial 版本）",
    params={
        "file_path": "要回滚的文件路径",
    },
    risk_level="HIGH",
    category="admin",
    tags=["mutation"],
)
def rollback_file(file_path: str, **kwargs) -> Dict[str, Any]:
    """回滚单个文件"""
    session_id = _get_session_id(**kwargs)
    history = _get_history()
    if history is None:
        return {"success": False, "error": "file_history 服务未注册"}
    resolved, err = _validate_workspace_path(file_path)
    if err or resolved is None:
        return {"success": False, "error": err or "非法路径"}
    abs_path = str(resolved)

    initial = history.get_initial(session_id, abs_path)
    if not initial:
        return {"success": False, "error": f"文件 {file_path} 没有初始版本记录"}

    content = initial["content"]
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        with open(resolved, "w", encoding="utf-8") as f:
            f.write(content)
        return {"success": True, "action": "restored", "path": abs_path,
                "content_length": len(content)}
    except (OSError, UnicodeError, ValueError, TypeError) as e:
        return {"success": False, "error": str(e)}


# @link:block FnInfraToolManagerToolsFileHistoryToolsRollbackSessionFiles_a1f92f = Structure
@ToolRegistry.register(
    "rollback_session_files",
    description="回滚当前会话中所有被 AI 修改过的文件到初始状态",
    params={},
    risk_level="HIGH",
    category="admin",
    tags=["mutation"],
)
def rollback_session_files(**kwargs) -> Dict[str, Any]:
    """回滚会话所有文件"""
    session_id = _get_session_id(**kwargs)
    history = _get_history()
    if history is None:
        return {"success": False, "error": "file_history 服务未注册"}
    results = history.rollback_session(session_id)
    restored = sum(1 for v in results.values() if v == "restored")
    return {"success": True, "restored": restored, "total": len(results), "details": results}


# @link:block FnInfraToolManagerToolsFileHistoryToolsListFileVersions_0b1358 = Structure
@ToolRegistry.register(
    "list_file_versions",
    description="列出文件的历史版本",
    params={
        "file_path": "文件路径（可选，不填则列出会话所有文件）",
    },
    risk_level="LOW",
    category="query",
)
def list_file_versions(file_path: str = "", **kwargs) -> Dict[str, Any]:
    """列出文件版本"""
    session_id = _get_session_id(**kwargs)
    history = _get_history()
    if history is None:
        return {"success": False, "error": "file_history 服务未注册"}

    if file_path:
        resolved, err = _validate_workspace_path(file_path)
        if err or resolved is None:
            return {"success": False, "error": err or "非法路径"}
        abs_path = str(resolved)
        versions = history.list_versions(session_id, abs_path)
        return {
            "success": True,
            "path": abs_path,
            "versions": [{"id": v["id"], "version": v["version"],
                          "content_length": len(v["content"]),
                          "created_at": v["created_at"]} for v in versions],
        }
    else:
        files = history.list_session_files(session_id)
        return {
            "success": True,
            "files": [{"path": f["path"], "version": f["version"],
                       "content_length": len(f["content"]),
                       "created_at": f["created_at"]} for f in files],
        }
