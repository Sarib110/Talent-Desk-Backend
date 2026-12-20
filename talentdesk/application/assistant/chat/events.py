from __future__ import annotations

import json
from typing import Any


def sse(event_type: str, **data: Any) -> str:
    payload = {"type": event_type, **data}
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"
