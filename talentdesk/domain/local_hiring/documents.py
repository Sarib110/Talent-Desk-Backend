import base64
import binascii
import re
from typing import Optional, Tuple

from talentdesk.domain import file_types

VACANCY_DOCUMENT_COLUMNS: Tuple[str, ...] = (
    "RESUME",
    "COVER_LETTER",
    "PHOTO",
    "CIVIL_ID",
    "PASSPORT",
    "BIRTH_CERTIFICATE",
    "CERTIFICATE",
    "TRANSCRIPT",
    "EXPERIENC_CERTIFICATE",
    "SALARY_CERTIFICATE",
    "SOCIAL_SECURITY",
    "MILITARY_CERTIFICATE",
    "OTHER_DOCUMENT_TYPE",
)

_WHITESPACE = re.compile(r"\s+")
_DATA_URI = re.compile(r"^data:[^,]*;base64,", re.IGNORECASE)


def decode_document_clob(text: Optional[str]) -> Optional[Tuple[bytes, str]]:
    if not text or not text.strip():
        return None
    cleaned = _DATA_URI.sub("", _WHITESPACE.sub("", text))
    cleaned += "=" * (-len(cleaned) % 4)
    data: Optional[bytes] = None
    for altchars in (None, b"-_"):
        try:
            data = base64.b64decode(cleaned, altchars=altchars, validate=True)
            break
        except (binascii.Error, ValueError):
            continue
    if not data:
        return None
    return data, file_types.sniff(data).mime
