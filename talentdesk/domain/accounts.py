import base64
import hashlib
import hmac
import secrets
import unicodedata
from typing import Optional

MIN_PASSWORD = 10
MAX_PASSWORD = 200

TOO_SHORT = f"Use at least {MIN_PASSWORD} characters."
TOO_LONG = f"Use at most {MAX_PASSWORD} characters."
TOO_SIMPLE = "This password is too easy to guess. Try a few unrelated words."
HOLDS_NAME = "Do not use your name or email in the password."

COMMON = (
    "password",
    "talentdesk",
    "iloveyou",
    "changeme",
    "letmein",
    "welcome",
    "qwerty",
    "abc123",
    "admin",
    "12345",
    "1234",
)

_LOG_N, _R, _P = 14, 8, 5


def _clean(password: str) -> str:
    return unicodedata.normalize("NFKC", password)


def password_problem(password: str, email: str) -> Optional[str]:
    text = _clean(password)
    if len(text) < MIN_PASSWORD:
        return TOO_SHORT
    if len(text) > MAX_PASSWORD:
        return TOO_LONG
    low = text.lower()
    name = email.split("@")[0].lower()
    if len(name) >= 4 and name in low:
        return HOLDS_NAME
    left = low
    for word in COMMON:
        left = left.replace(word, "")
    if len(set(left)) < 5:
        return TOO_SIMPLE
    return None


def _derive(password: str, salt: bytes, log_n: int, r: int, p: int) -> bytes:
    n = 1 << log_n
    return hashlib.scrypt(_clean(password).encode(), salt=salt, n=n, r=r, p=p, maxmem=256 * n * r, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    key = _derive(password, salt, _LOG_N, _R, _P)
    return "$".join(["scrypt", str(_LOG_N), str(_R), str(_P), *(base64.b64encode(v).decode() for v in (salt, key))])


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, log_n, r, p, salt, key = stored.split("$")
        if kind != "scrypt":
            return False
        found = _derive(password, base64.b64decode(salt), int(log_n), int(r), int(p))
        return hmac.compare_digest(found, base64.b64decode(key))
    except ValueError:
        return False


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
