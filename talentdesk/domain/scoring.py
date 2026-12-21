from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional, Sequence

IDENTITY_CHECK = "__identity_consistency__"

SCORING_VERSION = 1

LLM = "llm"
ORACLE_RULES = "oracle_rules"
MANUAL = "manual"
SOURCES = frozenset({LLM, ORACLE_RULES, MANUAL})


def scored_requirements(requirements: Sequence[Mapping[str, Any]]) -> list:
    return [r for r in requirements if r.get("id") != IDENTITY_CHECK]


def match_percent(requirements: Sequence[Mapping[str, Any]], default: int = 0) -> int:
    rows = scored_requirements(requirements)
    if not rows:
        return default
    return round(100 * sum(1 for r in rows if r.get("passed")) / len(rows))


def provenance(
    source: str,
    *,
    model: Optional[str] = None,
    prompt: Optional[str] = None,
    prompt_version: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    if source not in SOURCES:
        raise ValueError(f"unknown score source {source!r}")
    return {
        "source": source,
        "model": model,
        "prompt": prompt,
        "promptVersion": prompt_version,
        "scoringVersion": SCORING_VERSION,
        "scoredAt": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
    }
