"""Local UI sign-in, expiring write tickets and a screen capture interlock."""
import hmac
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path.home() / ".cortex"
_lock = threading.Lock()
_grants = {}
_LEASE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_MIN_LEASE_TTL_S = 5.0
_MAX_LEASE_TTL_S = 300.0


def proxy_secret():
    """Per-user local proxy credential. Never returned by any HTTP endpoint."""
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = ROOT / ".ui-bridge"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if path.is_symlink() or (os.name != "nt" and path.stat().st_mode & 0o077):
            raise PermissionError("本机代理凭据权限异常")
    else:
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    key = path.read_text()
    if len(key) != 64:
        raise PermissionError("本机代理凭据无效")
    return key


def trusted_proxy(headers):
    proof = headers.get("x-cortex-bridge", "")
    return bool(proof and proof.isascii() and hmac.compare_digest(proof, proxy_secret()))


def local_origin(origin):
    try:
        url = urlsplit(origin)
        return (url.scheme in ("http", "https") and url.hostname in {"127.0.0.1", "localhost", "::1"}
                and not url.username and not url.password and origin == f"{url.scheme}://{url.netloc}")
    except ValueError:
        return False


def issue(kind, binding, seconds):
    now = time.monotonic()
    with _lock:
        for key in list(_grants):
            if _grants[key][2] <= now:
                del _grants[key]
        if len(_grants) >= 4096:
            raise RuntimeError("本机会话过多")
        token = secrets.token_urlsafe(32)
        _grants[token] = (kind, binding, now + seconds)
        return token


def valid(token, kind, binding, *, consume=False):
    with _lock:
        record = _grants.get(token)
        if not record or record[:2] != (kind, binding) or record[2] <= time.monotonic():
            return False
        if consume:
            del _grants[token]
        return True


def protect_screen():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    (ROOT / ".credential-entry").touch(mode=0o600)


def entering_credentials():
    try:
        return time.time() - (ROOT / ".credential-entry").stat().st_mtime < 65
    except FileNotFoundError:
        return False
    except OSError:
        return True


# ── 多窗口跨进程屏幕保护租约（供 PyQt 私聊窗口、后端 /risk-view 凭证与截图守护进程共享） ──

def _lease_dir() -> Path:
    return ROOT / ".screen-leases"


def _sanitize_lease_id(lease_id: str) -> str:
    cleaned = _LEASE_ID_RE.sub("_", str(lease_id or "").strip()).strip("._")
    if not cleaned:
        cleaned = f"lease_{secrets.token_hex(8)}"
    return cleaned[:96]


def acquire_screen_lease(
    lease_id: str,
    *,
    ttl_s: float = 45.0,
    reason: str = "risk_private_view",
) -> str:
    """获取或续期一条按窗口/会话隔离的跨进程屏幕保护租约（原子落盘 0600）。"""
    safe_id = _sanitize_lease_id(lease_id)
    clamped_ttl = max(_MIN_LEASE_TTL_S, min(float(ttl_s), _MAX_LEASE_TTL_S))
    ldir = _lease_dir()
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    ldir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(ldir, 0o700)
    except OSError:
        pass
    now = time.time()
    payload = {
        "lease_id": safe_id,
        "reason": str(reason or "risk_private_view")[:64],
        "pid": os.getpid(),
        "updated_at": now,
        "expires_at": now + clamped_ttl,
    }
    target = ldir / f"{safe_id}.json"
    tmp = ldir / f".{safe_id}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return safe_id


def renew_screen_lease(
    lease_id: str,
    *,
    ttl_s: float = 45.0,
    reason: str = "risk_private_view",
) -> bool:
    """续期已存在的屏幕保护租约（幂等写回新到期时间）。"""
    try:
        acquire_screen_lease(lease_id, ttl_s=ttl_s, reason=reason)
        return True
    except (OSError, ValueError):
        return False


def release_screen_lease(lease_id: str) -> bool:
    """释放指定屏幕保护租约（不影响其他并发窗口的租约）。"""
    safe_id = _sanitize_lease_id(lease_id)
    target = _lease_dir() / f"{safe_id}.json"
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def active_screen_leases() -> list[dict]:
    """返回当前未过期的全部屏幕保护租约，并顺带清理过期租约文件。"""
    ldir = _lease_dir()
    if not ldir.exists():
        return []
    now = time.time()
    active: list[dict] = []
    try:
        entries = list(ldir.iterdir())
    except OSError:
        return [{"lease_id": "_error_fail_closed", "reason": "lease_dir_unreadable", "expires_at": now + 60.0}]
    for entry in entries:
        if entry.suffix != ".json" or entry.name.startswith("."):
            continue
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
            expires_at = float(data.get("expires_at") or 0.0)
            if expires_at <= now:
                try:
                    entry.unlink()
                except OSError:
                    pass
                continue
            active.append(data)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError):
            # 损坏或半写租约文件若近期修改则按 fail-closed 视为有效，过期后清理
            try:
                age = now - entry.stat().st_mtime
                if age < _MAX_LEASE_TTL_S:
                    active.append({"lease_id": entry.stem, "reason": "unreadable_fail_closed", "expires_at": now + 10.0})
                else:
                    entry.unlink()
            except OSError:
                active.append({"lease_id": entry.stem, "reason": "stat_error_fail_closed", "expires_at": now + 10.0})
    return active


def has_active_screen_lease() -> bool:
    """是否存在任一有效的屏幕保护租约（多窗口并存时仅当全部释放或过期才返回 False）。"""
    return bool(active_screen_leases())


def screen_protected() -> bool:
    """统一屏幕保护判定：凭据录入保护期 或 任一私聊观察窗口屏幕保护租约生效均返回 True。"""
    return entering_credentials() or has_active_screen_lease()
