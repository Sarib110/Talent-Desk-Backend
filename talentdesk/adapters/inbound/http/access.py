from __future__ import annotations

import os
from functools import lru_cache
from typing import Optional


@lru_cache
def _super_user_emails() -> frozenset[str]:
    raw = os.getenv("SUPER_USER_EMAILS", "")
    return frozenset(email.strip().lower() for email in raw.split(",") if email.strip())


def resolve_is_super_user(email: Optional[str]) -> bool:
    if not email:
        return False
    return email.strip().lower() in _super_user_emails()
