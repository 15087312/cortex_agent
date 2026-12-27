"""System credential vault. Only opaque, field-specific references go to disk."""
import ctypes as ct
import logging
import secrets
import sys
from contextlib import contextmanager
from functools import lru_cache

SERVICE = "ai_backend.cortex"
PREFIX = "cortex-vault:v1:"
FIELDS = frozenset({
    "LARGE_MODEL_API_KEY", "MEDIUM_MODEL_API_KEY", "SMALL_MODEL_API_KEY",
    "MEMORY_MODEL_API_KEY", "MENTAL_MODEL_API_KEY", "VISION_API_KEY",
    "OUTPUT_TTS_API_KEY", "PERCEPTION_VOICE_API_KEY", "SIMPLE_API_KEY", "pet.api_key",
    "EMAIL_SMTP_PASSWORD", "CORTEXFLOW_PASSWORD", "CORTEXFLOW_TOKEN",
})


class VaultError(RuntimeError):
    def __init__(self):
        super().__init__("系统凭据库不可用或未解锁，无法安全读写 API Key")


class MacKeychain:
    """macOS Security.framework generic passwords. Never use command-line arguments."""
    def __init__(self):
        self.sec = ct.CDLL("/System/Library/Frameworks/Security.framework/Security")
        self.cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.cf.CFRelease.argtypes = [ct.c_void_p]
        self.cf.CFRelease.restype = None
        prefix = [ct.c_void_p, ct.c_uint32, ct.c_char_p, ct.c_uint32, ct.c_char_p]
        ptr = ct.POINTER(ct.c_void_p)
        self.sec.SecKeychainAddGenericPassword.argtypes = prefix + [ct.c_uint32, ct.c_char_p, ptr]
        self.sec.SecKeychainFindGenericPassword.argtypes = prefix + [ct.POINTER(ct.c_uint32), ptr, ptr]
        self.sec.SecKeychainItemFreeContent.argtypes = [ct.c_void_p, ct.c_void_p]
        self.sec.SecKeychainItemDelete.argtypes = [ct.c_void_p]

    @staticmethod
    def args(service, account):
        s, a = service.encode(), account.encode()
        return None, len(s), s, len(a), a

    def set_password(self, service, account, password):
        data = password.encode()
        if self.sec.SecKeychainAddGenericPassword(*self.args(service, account), len(data), data, None):
            raise VaultError()

    def get_password(self, service, account):
        size, data = ct.c_uint32(), ct.c_void_p()
        if self.sec.SecKeychainFindGenericPassword(*self.args(service, account), ct.byref(size), ct.byref(data), None):
            raise VaultError()
        try:
            return ct.string_at(data, size.value).decode()
        finally:
            self.sec.SecKeychainItemFreeContent(None, data)

    def delete_password(self, service, account):
        item = ct.c_void_p()
        if self.sec.SecKeychainFindGenericPassword(*self.args(service, account), None, None, ct.byref(item)):
            raise VaultError()
        try:
            if self.sec.SecKeychainItemDelete(item):
                raise VaultError()
        finally:
            self.cf.CFRelease(item)


@lru_cache(maxsize=1)
def backend():
    if sys.platform == "darwin":
        return MacKeychain()
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring
        return WinVaultKeyring()
    from keyring.backends.SecretService import Keyring
    return Keyring()


def resolve(field, value):
    if field not in FIELDS or not isinstance(value, str) or not value.startswith(PREFIX):
        return value
    try:
        if not value.startswith(f"{PREFIX}{field}:"):
            raise VaultError()
        result = backend().get_password(SERVICE, value)
        if not result:
            raise VaultError()
        return result
    except Exception:
        raise VaultError() from None


def _discard(refs):
    for ref in refs:
        try:
            backend().delete_password(SERVICE, ref)
        except Exception:
            logging.getLogger(__name__).warning("凭据库旧引用清理失败")


@contextmanager
def stage(updates, previous):
    """Write new entries before persisting references. Retire old ones only on commit."""
    stored, created, retired = dict(updates), [], []
    try:
        for field in FIELDS.intersection(updates):
            old = previous.get(field) or ""
            value = updates[field] or ""
            if old.startswith(f"{PREFIX}{field}:"):
                retired.append(old)
            stored[field] = ""
            if value:
                ref = f"{PREFIX}{field}:{secrets.token_hex(16)}"
                try:
                    backend().set_password(SERVICE, ref, value)
                    created.append(ref)
                    if resolve(field, ref) != value:
                        raise VaultError()
                except Exception:
                    raise VaultError() from None
                stored[field] = ref
        yield stored
    except BaseException:
        _discard(created)
        raise
    else:
        _discard(retired)
