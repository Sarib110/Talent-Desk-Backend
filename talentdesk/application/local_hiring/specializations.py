from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Mapping, Optional

from talentdesk.domain.local_hiring import richtext

logger = logging.getLogger(__name__)

MAX_ITEMS = 40
"""The most entries kept of one list (KOC's longest lists have about 15)."""

NO_MATCH = -1
"""A major the model compared with the list and found in none of its entries."""

_MENTION = re.compile(r"تخصص|speciali[sz]|\bmajors?\b|disciplines?", re.IGNORECASE)

EXTRACT_SYSTEM = (
    "You read a job vacancy advert of Kuwait Oil Company. List the academic specializations (fields of study, "
    "majors) the advert accepts for this vacancy, each exactly as the advert writes it, in its order. Leave out "
    "everything else: degrees, grades, ages, experience, documents, duties. If the advert lists no specializations, "
    'give an empty list. Answer with JSON only: {"specializations": ["...", "..."]}'
)

MATCH_SYSTEM = (
    "You compare applicants' academic majors with the specializations a job vacancy accepts. For each major, give "
    "the number of the accepted specialization it is the same field of study as (the wording or language may differ), "
    'or null when it is none of them. Answer with JSON only: {"matches": {"<major as given>": <number or null>}}'
)


def mentions(description: Optional[str]) -> bool:
    return bool(_MENTION.search(richtext.plain_text(description)))


def description_hash(description: Optional[str]) -> str:
    return hashlib.sha1(richtext.plain_text(description).encode("utf-8")).hexdigest()


def _norm(text: Any) -> str:
    value = unicodedata.normalize("NFKC", str(text or "")).lower()
    value = re.sub(r"[ً-ْـ]", "", value)
    value = re.sub(r"[إأآ]", "ا", value).replace("ى", "ي").replace("ة", "ه")
    return " ".join(re.findall(r"\w+", value))


def clean_items(raw: Iterable[Any]) -> List[str]:
    out: List[str] = []
    seen = set()
    for item in raw or []:
        text = " ".join(str(item or "").split()).strip(" -•·,.;:")
        key = _norm(text)
        if text and key and key not in seen:
            seen.add(key)
            out.append(text)
    return out[:MAX_ITEMS]


def local_match(items: List[str], major: str) -> Optional[int]:
    target = _norm(major)
    if not target:
        return None
    normalized = [_norm(item) for item in items]
    for i, entry in enumerate(normalized):
        if entry == target:
            return i
    for i, entry in enumerate(normalized):
        if len(entry) >= 4 and len(target) >= 4 and (entry in target or target in entry):
            return i
    return None


def _model_json(system: str, user: str) -> Optional[Dict[str, Any]]:
    from langchain_core.messages import HumanMessage, SystemMessage

    from talentdesk.application.extraction import _parse_json_object
    from talentdesk.application.ports.llm import language_model, model_name, response_text

    try:
        model = language_model().chat_model(model=model_name(), temperature=0, response_format={"type": "json_object"})
        resp = model.invoke([SystemMessage(content=system), HumanMessage(content=user)])
        return _parse_json_object(response_text(resp))
    except Exception as exc:  # noqa: BLE001
        logger.warning("model call failed: %s", exc)
        return None


def extract(description: Optional[str]) -> Optional[List[str]]:
    text = richtext.plain_text(description)
    if not text or not mentions(description):
        return []
    answer = _model_json(EXTRACT_SYSTEM, text[:12000])
    if answer is None or not isinstance(answer.get("specializations"), list):
        return None
    return clean_items(answer["specializations"])


def match(items: List[str], majors: Iterable[str]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    ask: List[str] = []
    for major in sorted({" ".join(str(m or "").split()) for m in majors if str(m or "").strip()}):
        found = local_match(items, major)
        if found is None:
            ask.append(major)
        else:
            out[major] = found
    if not items or not ask:
        return {**out, **({m: NO_MATCH for m in ask} if not items else {})}
    listed = "\n".join(f"{n}. {item}" for n, item in enumerate(items, 1))
    answer = _model_json(MATCH_SYSTEM, f"Accepted specializations:\n{listed}\n\nApplicants' majors:\n" + "\n".join(ask))
    matches = (answer or {}).get("matches")
    if not isinstance(matches, dict):
        return out
    for major in ask:
        number = matches.get(major)
        if isinstance(number, int) and 1 <= number <= len(items):
            out[major] = number - 1
        elif major in matches:
            out[major] = NO_MATCH
    return out


def for_applicant(stored: Optional[Mapping[str, Any]], major: Optional[str]) -> Optional[Dict[str, Any]]:
    items = list((stored or {}).get("items") or [])
    if not items:
        return None
    key = " ".join(str(major or "").split())
    found = ((stored or {}).get("matches") or {}).get(key) if key else None
    return {"items": items, "major": key or None, "match": found if isinstance(found, int) else None}
