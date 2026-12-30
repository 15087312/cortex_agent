"""Risk 私聊物理存储与只读端点的系统级隔离守卫（供 infra / security_system / tools 共用）。

安全边界（docs/RISK_MODE_ARCHITECTURE.md §5.5）：
- 任何工具（文件读写、目录枚举、命令/脚本执行、HTTP/浏览器、MCP）均不得读取、修改、复制或枚举
  受保护私聊目录（~/.cortex/private/）及私聊库附属文件（risk_private.db / -wal / -shm / -journal）。
- 即使处于 EXECUTION_MODE=nocheck 或 WORKSPACE_DIR 为空，也不得绕过本隔离守卫。
- 防护覆盖符号链接跳转、路径穿越、引号/反斜杠拆分混淆、环境变量展开、URL 编码与本地回环 /risk-view/ 端点。
"""
from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple
from urllib.parse import unquote, urlsplit

_PRIVATE_DB_BASENAME_RE = re.compile(
    r"^risk_private\.db(?:-(?:wal|shm|journal))?$",
    re.IGNORECASE,
)

# 任何路径参数键名
_PATH_PARAM_KEYS = frozenset({
    "path", "file_path", "filepath", "dir_path", "directory",
    "workdir", "cwd", "target_path", "src", "dst", "source",
    "destination", "root", "repo_path", "paths", "file", "files",
    "filename", "output_path", "save_path",
})

# URL 类参数键名
_URL_PARAM_KEYS = frozenset({
    "url", "uri", "endpoint", "target_url", "href", "link",
})

# 命令 / 代码 / 脚本类参数键名
_COMMAND_PARAM_KEYS = frozenset({
    "command", "cmd", "code", "script", "shell", "args",
    "expression", "query", "sql",
})

# 会执行任意命令或代码的工具名
_EXEC_LIKE_TOOLS = frozenset({
    "exec_command", "run_command", "run_script", "run_python",
    "debug_code", "create_tool", "edit_tool", "mcp_call_tool",
    "run_pytest", "npm_run", "npm_install",
})

# 屏幕保护租约期间必须暂停的工具（截屏 / OCR / 桌面控制 / 浏览器自动化 / 任意命令执行 / 外部 MCP）
_SCREEN_PROTECTED_EXACT_TOOLS = frozenset({
    "understand_screen",
    "detect_ui_elements",
    "take_screenshot",
    "capture_screenshot",
    "list_windows",
    "open_app",
    "get_mouse_position",
    "exec_command",
    "run_command",
    "run_script",
    "run_python",
    "debug_code",
    "run_pytest",
    "npm_run",
    "npm_install",
    "mcp_call_tool",
})

_SCREEN_PROTECTED_PREFIXES = (
    "mouse_",
    "keyboard_",
    "ui_",
    "browser_",
    "phone_",
    "screen_",
    "skydive_",
)

# 命令/脚本文本中的硬阻断模式（在去除引号/反斜杠混淆与 URL 解码后匹配）
_PRIVATE_TEXT_PATTERNS = (
    re.compile(r"(?:^|[/\\\s'\"=:(])\.cortex[/\\]+private(?=$|[/\\\s'\"|:;&),])", re.IGNORECASE),
    re.compile(r"\brisk_private\.db(?:-(?:wal|shm|journal))?\b", re.IGNORECASE),
    re.compile(r"\brisk_private_(?:threads|messages|decisions|repo)\b", re.IGNORECASE),
    re.compile(r"\bget_risk_private_repo\b", re.IGNORECASE),
    re.compile(r"\bget_private_view_grant_store\b", re.IGNORECASE),
    re.compile(r"(?:^|[^a-z0-9_])/risk-view(?:/|$|\?|#|\s|['\"])", re.IGNORECASE),
    re.compile(r"#/risk-private/", re.IGNORECASE),
    re.compile(r"\.cortex[/\\]+\.ui-bridge\b", re.IGNORECASE),
)

# 针对 ~/.cortex 根父目录的批量读取/打包/递归搜索命令（会连带扫出 private/ 与 .ui-bridge）
_CORTEX_PARENT_ACCESS_RE = re.compile(
    r"(?:^|[\s;|&(/='\"])(?:~|\$home|\$\{home\}|\$userprofile|/users/[^/\s]+|/home/[^/\s]+|/root)[/\\]+\.cortex(?=$|[/\\\s'\"|:;&),])",
    re.IGNORECASE,
)


def _cortex_root() -> Path:
    return Path.home().resolve(strict=False) / ".cortex"


def protected_private_roots() -> Tuple[Path, ...]:
    """返回受保护私聊目录（按当前 HOME 与 local_session.ROOT 动态解析，便于隔离测试与运行期切换）。"""
    roots = [(_cortex_root() / "private").resolve(strict=False)]
    try:
        from infra import local_session as _ls
        ls_priv = (_ls.ROOT / "private").resolve(strict=False)
        if ls_priv not in roots:
            roots.append(ls_priv)
    except (ImportError, OSError, ValueError):
        pass
    raw_override = (os.environ.get("RISK_PRIVATE_DB_PATH") or "").strip()
    if raw_override:
        try:
            p = Path(raw_override).expanduser().resolve(strict=False)
            parent = p.parent if p.suffix else p
            if parent not in roots:
                roots.append(parent)
        except (OSError, ValueError):
            pass
    return tuple(roots)


def protected_credential_files() -> Tuple[Path, ...]:
    """返回受保护的本机桥接与 TLS 密钥文件路径。"""
    files = [(_cortex_root() / ".ui-bridge").resolve(strict=False)]
    try:
        from infra import local_session as _ls
        ls_bridge = (_ls.ROOT / ".ui-bridge").resolve(strict=False)
        if ls_bridge not in files:
            files.append(ls_bridge)
    except (ImportError, OSError, ValueError):
        pass
    ui_key = (os.environ.get("CORTEX_UI_KEY") or "").strip()
    if ui_key:
        try:
            files.append(Path(ui_key).expanduser().resolve(strict=False))
        except (OSError, ValueError):
            pass
    return tuple(files)


def _expand_path_str(raw: str) -> str:
    s = raw.strip()
    # 先展开环境变量与 ~
    s = os.path.expandvars(s)
    s = os.path.expanduser(s)
    return s


def _is_within(target: Path, base: Path) -> bool:
    try:
        target.relative_to(base)
        return True
    except ValueError:
        return False


def is_protected_private_path(
    raw_path: str | Path,
    *,
    base_dir: Optional[str | Path] = None,
) -> bool:
    """判定路径（含相对路径、环境变量与符号链接目标）是否命中受保护私聊目录或本机桥接凭据。"""
    if raw_path is None:
        return False
    raw_str = str(raw_path).strip()
    if not raw_str:
        return False

    # file:// URL 先剥离协议
    if raw_str.lower().startswith("file://"):
        parsed = urlsplit(raw_str)
        raw_str = unquote(parsed.path or "")
        if not raw_str:
            return True

    expanded = _expand_path_str(raw_str)
    # 文件名直接命中 risk_private.db*
    base_name = os.path.basename(expanded.rstrip("/\\"))
    if _PRIVATE_DB_BASENAME_RE.match(base_name):
        return True

    try:
        candidate = Path(expanded)
        if not candidate.is_absolute():
            anchor = Path(base_dir).expanduser().resolve(strict=False) if base_dir else Path.cwd()
            candidate = anchor / candidate
        resolved = candidate.resolve(strict=False)
        real_resolved = Path(os.path.realpath(str(candidate)))
    except (OSError, ValueError, RuntimeError):
        # 路径解析异常按 fail-closed 拦截
        return True

    for check_p in (resolved, real_resolved):
        if _PRIVATE_DB_BASENAME_RE.match(check_p.name):
            return True
        for root in protected_private_roots():
            if check_p == root or _is_within(check_p, root):
                return True
        for cred in protected_credential_files():
            if check_p == cred:
                return True
    return False


def is_protected_private_url(raw_url: str) -> bool:
    """判定 URL 是否指向受保护私聊只读端点、独立窗口路由或本地私聊文件。"""
    if not raw_url:
        return False
    s = str(raw_url).strip()
    if not s:
        return False
    decoded = s
    for _ in range(3):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt

    low = decoded.lower()
    if low.startswith("file://"):
        return is_protected_private_path(decoded)
    parsed = urlsplit(decoded)
    path_low = (parsed.path or "").lower()
    frag_low = (parsed.fragment or "").lower()
    if "/security/report-grants" in re.sub(r"/+", "/", path_low):
        return True
    if "/risk-view" in path_low or path_low.endswith("/risk-view"):
        return True
    if "/risk-private/" in frag_low or frag_low.startswith("/risk-private"):
        return True
    if "risk_private.db" in low or ".cortex/private" in low or ".cortex\\private" in low:
        return True
    return False


def _deobfuscate_shell_text(text: str) -> str:
    """规范化常见 shell 混淆（多层 URL 编码、引号拆分、反斜杠转义、${IFS}）。"""
    out = text
    for _ in range(3):
        nxt = unquote(out)
        if nxt == out:
            break
        out = nxt
    out = out.replace("${IFS}", " ").replace("$IFS", " ")
    # 剥离路径内部的空引号/单双引号拼接与单字符反斜杠转义（如 .cor""tex/pri\vate）
    collapsed = re.sub(r"""['"]""", "", out)
    collapsed = re.sub(r"\\([A-Za-z0-9_./-])", r"\1", collapsed)
    return collapsed


def _extract_command_tokens(text: str) -> Iterable[str]:
    """从命令字符串提取可能表示路径的 token（兼容重定向符号与 --key=val 参数）。"""
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = re.findall(r"[^\s;|&<>()]+", text)
    for tok in tokens:
        cleaned = tok.strip("<>|&;()'\"")
        if not cleaned:
            continue
        yield cleaned
        if "=" in cleaned:
            _, rhs = cleaned.split("=", 1)
            if rhs:
                yield rhs.strip("'\"")


def check_command_private_isolation(
    command: str,
    *,
    workdir: Optional[str] = None,
) -> Tuple[bool, str]:
    """检查 shell 命令或脚本代码是否试图访问受保护私聊数据或 /risk-view/ 端点。"""
    if not command or not str(command).strip():
        return True, ""
    raw = str(command)
    variants = (raw, _deobfuscate_shell_text(raw))

    # 1. 静态模式匹配（含去混淆变体）
    for text in variants:
        for pat in _PRIVATE_TEXT_PATTERNS:
            if pat.search(text):
                return (
                    False,
                    "[私聊隔离拦截] 禁止在命令或脚本中访问受保护私聊存储（~/.cortex/private）、"
                    "本机桥接凭据或 /risk-view/ 端点。",
                )
        if _CORTEX_PARENT_ACCESS_RE.search(text):
            return (
                False,
                "[私聊隔离拦截] 禁止通过命令或脚本直接访问 ~/.cortex 受保护配置与私聊目录。",
            )
        # 显式完整家目录路径拼接检测（如 /Users/xxx/.cortex/private 或 /Users/xxx/.cortex）
        cortex_str = str(_cortex_root())
        if cortex_str and cortex_str.lower() in text.lower():
            return (
                False,
                "[私聊隔离拦截] 禁止通过命令或脚本直接访问受保护的 .cortex 目录。",
            )

    # 2. 对每个路径形 token 解析真实路径（拦截符号链接跳转或相对路径穿越）
    for tok in _extract_command_tokens(raw):
        if is_protected_private_url(tok):
            return (
                False,
                "[私聊隔离拦截] 禁止访问受保护私聊端点或路由。",
            )
        if any(ch in tok for ch in ("/", "\\", "~", "$")) or _PRIVATE_DB_BASENAME_RE.match(tok):
            if is_protected_private_path(tok, base_dir=workdir):
                return (
                    False,
                    f"[私聊隔离拦截] 路径参数指向受保护私聊存储或凭据，已拒绝执行。",
                )
            # 也阻止把 ~/.cortex 根目录整体传给命令（如 cp -r ~/.cortex /tmp/out）
            try:
                cand = Path(_expand_path_str(tok))
                if not cand.is_absolute():
                    anchor = Path(workdir).expanduser().resolve(strict=False) if workdir else Path.cwd()
                    cand = anchor / cand
                if cand.resolve(strict=False) == _cortex_root():
                    return (
                        False,
                        "[私聊隔离拦截] 禁止对 ~/.cortex 受保护目录执行命令操作。",
                    )
            except (OSError, ValueError, RuntimeError):
                pass

    return True, ""


def _parse_paths_value(val: Any) -> Iterable[str]:
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    for item in parsed:
                        if isinstance(item, str) and item.strip():
                            yield item.strip()
                    return
            except ValueError:
                pass
        for part in s.split(","):
            if part.strip():
                yield part.strip()
    elif isinstance(val, (list, tuple, set)):
        for item in val:
            if isinstance(item, str) and item.strip():
                yield item.strip()


def _iter_nested_strings(value: Any, *, _depth: int = 0) -> Iterable[Tuple[str, str]]:
    if _depth > 8:
        return
    if isinstance(value, dict):
        for k, v in value.items():
            key = str(k or "").lower()
            if isinstance(v, str):
                yield key, v
            elif isinstance(v, (list, tuple, dict)):
                yield from _iter_nested_strings(v, _depth=_depth + 1)
                if key == "paths":
                    for item in _parse_paths_value(v):
                        yield "paths", item
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str):
                yield "", item
            elif isinstance(item, (list, tuple, dict)):
                yield from _iter_nested_strings(item, _depth=_depth + 1)


def check_private_data_isolation(
    tool_name: str,
    params: Optional[Dict[str, Any]],
    *,
    cwd: Optional[str] = None,
) -> Tuple[bool, str]:
    """统一校验任意工具调用是否试图越界接触 Risk 私聊存储或 /risk-view/ 端点。"""
    if not params:
        return True, ""

    tname = (tool_name or "").strip().lower()
    workdir = cwd
    if isinstance(params, dict):
        wd = params.get("workdir") or params.get("cwd")
        if isinstance(wd, str) and wd.strip():
            workdir = wd.strip()

    # 1. 显式处理 paths 批量参数（支持 JSON 数组 / 逗号分隔）
    if isinstance(params, dict) and "paths" in params:
        for p_item in _parse_paths_value(params.get("paths")):
            if is_protected_private_path(p_item, base_dir=workdir):
                return False, f"[私聊隔离拦截] 工具 {tool_name} 禁止访问受保护私聊存储或本机凭据。"

    # 2. 递归遍历全部参数键值对
    for key, val in _iter_nested_strings(params):
        if not val or not val.strip():
            continue
        if key in _PATH_PARAM_KEYS:
            if is_protected_private_path(val, base_dir=workdir):
                return False, f"[私聊隔离拦截] 工具 {tool_name} 的参数 {key} 命中受保护私聊存储或凭据，已拒绝。"
        if key in _URL_PARAM_KEYS or is_protected_private_url(val):
            if is_protected_private_url(val):
                return False, f"[私聊隔离拦截] 工具 {tool_name} 禁止访问受保护私聊只读端点或路由。"
        if key in _COMMAND_PARAM_KEYS or tname in _EXEC_LIKE_TOOLS:
            ok, reason = check_command_private_isolation(val, workdir=workdir)
            if not ok:
                return False, reason
        else:
            # 兜底扫描：任意未知/MCP 工具参数中包含明确私聊库或目录字样均拦截
            deob = _deobfuscate_shell_text(val)
            for pat in _PRIVATE_TEXT_PATTERNS:
                if pat.search(val) or pat.search(deob):
                    return False, f"[私聊隔离拦截] 工具 {tool_name} 参数包含受保护私聊存储或端点引用，已拒绝。"

    return True, ""


def is_tool_blocked_under_screen_protection(tool_name: str) -> bool:
    """私聊观察窗口打开（屏幕保护租约有效）期间，是否必须拒绝执行该工具。"""
    tname = (tool_name or "").strip().lower()
    if not tname:
        return True
    if tname in _SCREEN_PROTECTED_EXACT_TOOLS:
        return True
    return any(tname.startswith(prefix) for prefix in _SCREEN_PROTECTED_PREFIXES)
