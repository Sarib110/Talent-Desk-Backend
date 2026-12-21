import re
from typing import Any

PII_KEYS = frozenset(
    {
        "civilId",
        "civil_id",
        "CIVIL_ID",
        "passportNumber",
        "passport_number",
        "passportNo",
        "PASSPORT_NUMBER",
    }
)
PII_LABEL_HINTS = ("civilid", "passportno", "passportnumber")
_DIGIT = re.compile(r"\d")


def mask(value: Any) -> Any:
    if value is None:
        return None
    text = str(value)
    if not _DIGIT.search(text):
        return text
    if len(text) <= 4:
        return "•" * len(text)
    return "•" * (len(text) - 4) + text[-4:]


def is_pii_label(label: Any) -> bool:
    key = str(label or "").lower().replace("_", "").replace(".", "").replace(" ", "")
    return any(hint in key for hint in PII_LABEL_HINTS)


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        pii_row = is_pii_label(value.get("labelKey") or value.get("key") or value.get("label"))
        for key, item in value.items():
            if key in PII_KEYS and not isinstance(item, (dict, list)):
                out[key] = mask(item)
            elif pii_row and key == "value" and not isinstance(item, (dict, list)):
                out[key] = mask(item)
            else:
                out[key] = redact(item)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value
