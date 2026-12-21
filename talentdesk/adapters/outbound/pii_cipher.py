import hashlib
import hmac
import logging
import os
import re
from functools import lru_cache
from typing import Any, List, Optional

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from talentdesk.domain import pii

logger = logging.getLogger("talentdesk.pii")

PREFIX = "enc:v1:"
UNREADABLE = "[encrypted: key not available]"
_NON_DIGITS = re.compile(r"\D")


@lru_cache
def _keys() -> tuple:
    raw = os.getenv("PII_ENCRYPTION_KEYS", "") or os.getenv("PII_ENCRYPTION_KEY", "")
    return tuple(k.strip() for k in raw.split(",") if k.strip())


@lru_cache
def _fernet() -> Optional[MultiFernet]:
    keys = _keys()
    if not keys:
        return None
    return MultiFernet([Fernet(k.encode()) for k in keys])


@lru_cache
def _index_key() -> Optional[bytes]:
    explicit = os.getenv("PII_INDEX_KEY", "").strip()
    if explicit:
        return explicit.encode()
    keys = _keys()
    if not keys:
        return None
    return hashlib.sha256(b"talentdesk-pii-index:" + keys[0].encode()).digest()


def reset() -> None:
    _keys.cache_clear()
    _fernet.cache_clear()
    _index_key.cache_clear()


def enabled() -> bool:
    return _fernet() is not None


def warn_if_disabled() -> None:
    if not enabled():
        logger.warning("PII_ENCRYPTION_KEYS is not set: civil IDs and passport numbers are stored in plain text")


def is_sealed(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def seal(value: Any) -> Any:
    if value is None or is_sealed(value) or not isinstance(value, (str, int)):
        return value
    text = str(value)
    fernet = _fernet()
    if fernet is None or not re.search(r"\d", text):
        return value
    return PREFIX + fernet.encrypt(text.encode("utf-8")).decode("ascii")


def unseal(value: Any) -> Any:
    if not is_sealed(value):
        return value
    fernet = _fernet()
    if fernet is None:
        return UNREADABLE
    try:
        return fernet.decrypt(value[len(PREFIX) :].encode("ascii")).decode("utf-8")
    except InvalidToken:
        logger.error("a sealed PII value could not be decrypted with the configured keys")
        return UNREADABLE


def rotate(value: Any) -> Any:
    if not is_sealed(value):
        return seal(value)
    fernet = _fernet()
    if fernet is None:
        return value
    try:
        return PREFIX + fernet.rotate(value[len(PREFIX) :].encode("ascii")).decode("ascii")
    except InvalidToken:
        return value


def index(value: Any) -> Optional[str]:
    key = _index_key()
    if key is None or value is None:
        return None
    digits = _NON_DIGITS.sub("", str(unseal(value)))
    if not digits:
        return None
    return hmac.new(key, digits.encode("ascii"), hashlib.sha256).hexdigest()


def _walk(value: Any, change) -> Any:
    if isinstance(value, dict):
        pii_row = pii.is_pii_label(value.get("labelKey") or value.get("key") or value.get("label"))
        out = {}
        for key, item in value.items():
            if (key in pii.PII_KEYS or (pii_row and key == "value")) and not isinstance(item, (dict, list)):
                out[key] = change(item)
            else:
                out[key] = _walk(item, change)
        return out
    if isinstance(value, list):
        return [_walk(item, change) for item in value]
    return value


def seal_json(value: Any) -> Any:
    return _walk(value, seal)


def unseal_json(value: Any) -> Any:
    return _walk(value, unseal)


def rotate_json(value: Any) -> Any:
    return _walk(value, rotate)


def search_terms(q: Optional[str]) -> List[str]:
    found = index(q) if q else None
    return [found] if found else []
