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


# ── TTS 音频短期签名 URL（零交互摩擦保护 /audio/*，遵循预签名 URL 行业规范） ──

import hashlib as _hashlib

_EPHEMERAL_AUDIO_KEY = secrets.token_bytes(32)


def _audio_signing_key(api_key: str = "") -> bytes:
    """基于 SIMPLE_API_KEY 派生独立 HMAC 密钥（无 key 时退回进程级随机密钥）。"""
    key = api_key
    if not key:
        try:
            from config.settings import settings as _cfg
            key = getattr(_cfg, "SIMPLE_API_KEY", "") or ""
        except Exception:
            key = ""
    if key:
        return _hashlib.sha256(f"cortex-audio-v1:{key}".encode("utf-8")).digest()
    return _EPHEMERAL_AUDIO_KEY


def sign_audio_url(url: str, *, ttl_s: float = 600.0, api_key: str = "") -> str:
    """为本地 /audio/<filename> 附加短期 HMAC-SHA256 签名（仅在启用鉴权时附加）。

    - 未配置 SIMPLE_API_KEY 且未开启 AUTH_FAIL_CLOSED 时原样返回（本机回环已受中间件保护）。
    - 已配置鉴权时返回 `/audio/<file>?exp=<unix>&sig=<hex>`，使 <audio> 标签免自定义头零摩擦播放。
    """
    if not isinstance(url, str) or not url.startswith("/audio/"):
        return url
    # 若已携带签名则不重复拼接
    if "sig=" in url and "exp=" in url:
        return url
    try:
        from config.settings import settings as _cfg
        effective_key = api_key or (getattr(_cfg, "SIMPLE_API_KEY", "") or "")
        fail_closed = bool(getattr(_cfg, "AUTH_FAIL_CLOSED", False))
    except Exception:
        effective_key = api_key
        fail_closed = True
    if not effective_key and not fail_closed:
        return url
    path_only = url.split("?", 1)[0]
    filename = path_only[len("/audio/"):]
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        return url
    exp = int(time.time() + max(30.0, float(ttl_s)))
    msg = f"{filename}:{exp}".encode("utf-8")
    sig = hmac.new(_audio_signing_key(effective_key), msg, _hashlib.sha256).hexdigest()[:32]
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}exp={exp}&sig={sig}"


def verify_audio_signature(filename: str, exp: str, sig: str, *, api_key: str = "") -> bool:
    """校验 /audio/<filename> 的短期 HMAC 签名（防路径穿越、过期及伪造）。"""
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        return False
    if not exp or not sig or not sig.isascii():
        return False
    try:
        exp_ts = int(exp)
    except ValueError:
        return False
    if exp_ts < int(time.time()):
        return False
    msg = f"{filename}:{exp_ts}".encode("utf-8")
    expected = hmac.new(_audio_signing_key(api_key), msg, _hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(sig, expected)
