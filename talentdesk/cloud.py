from __future__ import annotations

import os
from functools import lru_cache
from typing import Literal

CloudProvider = Literal["gcp", "azure"]


@lru_cache(maxsize=1)
def cloud_provider() -> CloudProvider:
    raw = (os.getenv("CLOUD_PROVIDER") or "gcp").strip().lower()
    if raw in {"azure", "az"}:
        return "azure"
    return "gcp"


def is_azure() -> bool:
    return cloud_provider() == "azure"
