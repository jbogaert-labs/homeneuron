"""Password hashing (scrypt), session tokens and TOTP (RFC 6238), standard library only."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import struct
import threading
import time

_R, _P = 8, 1
# Each scrypt hash needs 128*N*r bytes (128 MiB at N=2^17, the OWASP floor). Limit how many run at once,
# so a burst of login attempts cannot push the service over its memory limit.
_HASH_SLOTS = threading.BoundedSemaphore(2)
# Running + waiting hashes. Every waiting hash holds a server thread, so more than this is refused at once:
# otherwise a burst of logins uses up all threads and the whole app stops answering.
_HASH_QUEUE = threading.BoundedSemaphore(8)


class Busy(Exception):
    """Too many password hashes at the same time: try again in a moment (HTTP 503)."""


def _n() -> int:
    """scrypt cost. LAI_SCRYPT_LOG2N exists for the test suite; it can only lower the cost down to 2^14."""
    try:
        return 2 ** max(14, min(17, int(os.environ.get("LAI_SCRYPT_LOG2N", "17"))))
    except ValueError:
        return 2**17


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    if not _HASH_QUEUE.acquire(blocking=False):
        raise Busy
    try:
        with _HASH_SLOTS:
            return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32, maxmem=256 * 1024 * 1024)
    finally:
        _HASH_QUEUE.release()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n = _n()
    dk = _scrypt(password, salt, n, _R, _P)
    return f"scrypt${n}${_R}${_P}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def needs_rehash(stored: str) -> bool:
    """True for hashes made with a lower cost than today's (rehashed at the next successful login)."""
    try:
        algo, n, r, p, *_ = stored.split("$")
        return algo != "scrypt" or int(n) < _n() or int(r) < _R
    except ValueError:
        return True


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_b64, dk_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        dk = _scrypt(password, base64.b64decode(salt_b64), int(n), int(r), int(p))
        return hmac.compare_digest(dk, base64.b64decode(dk_b64))
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------- secrets at rest --
# TOTP seeds are sealed with a key from the settings file (LAI_SECRET_KEY), so a copy of the database or a
# backup alone does not give working MFA codes. Construction: HMAC-SHA256 in counter mode as the keystream
# (encrypt) and HMAC-SHA256 over nonce + ciphertext (authenticate), with separate derived keys.
_SEAL = "enc1:"


def _keys(key: str) -> tuple[bytes, bytes]:
    k = key.encode()
    return hmac.new(k, b"lokale-ai enc", hashlib.sha256).digest(), hmac.new(k, b"lokale-ai mac", hashlib.sha256).digest()


def _stream(ek: bytes, nonce: bytes, n: int) -> bytes:
    out = b"".join(hmac.new(ek, nonce + struct.pack(">I", i), hashlib.sha256).digest() for i in range(n // 32 + 1))
    return out[:n]


def seal(value: str, key: str) -> str:
    if not key or not value or value.startswith(_SEAL):
        return value
    ek, mk = _keys(key)
    nonce = secrets.token_bytes(16)
    data = value.encode()
    ct = bytes(a ^ b for a, b in zip(data, _stream(ek, nonce, len(data)), strict=True))
    tag = hmac.new(mk, b"enc1" + nonce + ct, hashlib.sha256).digest()
    return _SEAL + base64.urlsafe_b64encode(nonce + ct + tag).decode()


def unseal(value: str | None, key: str) -> str | None:
    """Plain values (older versions, or no key set) come back as they are. A wrong key raises ValueError."""
    if not value or not value.startswith(_SEAL):
        return value
    if not key:
        raise ValueError("LAI_SECRET_KEY missing")
    raw = base64.urlsafe_b64decode(value[len(_SEAL) :])
    nonce, ct, tag = raw[:16], raw[16:-32], raw[-32:]
    ek, mk = _keys(key)
    if not hmac.compare_digest(tag, hmac.new(mk, b"enc1" + nonce + ct, hashlib.sha256).digest()):
        raise ValueError("sealed value does not match LAI_SECRET_KEY")
    return bytes(a ^ b for a, b in zip(ct, _stream(ek, nonce, len(ct)), strict=True)).decode()


def same_text(a: str, b: str) -> bool:
    """Constant-time comparison that also accepts text outside ASCII (compare_digest on str does not)."""
    return hmac.compare_digest(a.encode("utf-8", "surrogatepass"), b.encode("utf-8", "surrogatepass"))


def token_hash(token: str) -> str:
    """Sessions are stored by hash: a copy of the database does not hand out live sessions."""
    return hashlib.sha256(token.encode()).hexdigest()


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _hotp(secret: str, counter: int, digits: int = 6) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code).zfill(digits)


def totp_now(secret: str, at: float | None = None) -> str:
    return _hotp(secret, int((at or time.time()) // 30))


def totp_counter(secret: str, code: str, window: int = 1, after: int = 0) -> int | None:
    """The time step a code belongs to, or None. Steps at or before `after` are refused (replay)."""
    code = (code or "").strip().replace(" ", "")
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        return None
    now = int(time.time() // 30)
    for step in range(now - window, now + window + 1):
        if step > after and hmac.compare_digest(_hotp(secret, step), code):
            return step
    return None


def verify_totp(secret: str, code: str, window: int = 1) -> bool:
    return totp_counter(secret, code, window) is not None


def totp_uri(secret: str, username: str, issuer: str = "HomeNeuron") -> str:
    from urllib.parse import quote

    return f"otpauth://totp/{quote(issuer)}:{quote(username)}?secret={secret}&issuer={quote(issuer)}"
