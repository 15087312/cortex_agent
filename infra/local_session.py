"""Local UI sign-in, expiring write tickets and a screen capture interlock."""
import hmac
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path.home() / ".cortex"
_lock = threading.Lock()
_grants = {}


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
