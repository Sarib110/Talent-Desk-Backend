from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

from talentdesk.domain import pii

APPLICANT_KEYS = (
    "id",
    "name",
    "civilId",
    "source",
    "status",
    "aiMatchPercent",
    "aiMatchStatus",
    "aiProvenance",
    "oracleSyncStatus",
    "oracleSyncTime",
    "requirements",
    "hrAssignmentId",
    "hrPersonId",
)
JOB_KEYS = ("id", "titleAr", "title", "subtitle", "campaignTitle", "referenceCode", "status", "source", "hrVacancyId")
BATCH_KEYS = (
    "id",
    "name",
    "code",
    "batchCode",
    "batchName",
    "position",
    "department",
    "status",
    "createdBy",
    "createdAt",
)
CV_KEYS = ("id", "name", "cvName", "candidate", "status", "confidence", "title", "positionId", "rowNumber")
CANDIDATE_KEYS = ("id", "nameEn", "nameAr", "position", "department", "oracleId", "status", "startDate", "hiredAt")

MAX_TEXT = 4000


def compact(record: Optional[Mapping[str, Any]], keys: Iterable[str]) -> Optional[Dict[str, Any]]:
    if record is None:
        return None
    return {key: record[key] for key in keys if key in record}


def changes(
    before: Optional[Mapping[str, Any]], after: Optional[Mapping[str, Any]]
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if before is None or after is None:
        return (dict(before) if before is not None else None, dict(after) if after is not None else None)
    keys = [k for k in dict.fromkeys([*before.keys(), *after.keys()]) if before.get(k) != after.get(k)]
    return {k: before.get(k) for k in keys}, {k: after.get(k) for k in keys}


def _clip(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_TEXT:
        return value[:MAX_TEXT] + "…"
    if isinstance(value, dict):
        return {k: _clip(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clip(v) for v in value]
    return value


def entry(
    action: str,
    *,
    actor: Optional[str],
    actor_name: Optional[str] = None,
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
    parent_id: Optional[str] = None,
    before: Any = None,
    after: Any = None,
    details: Any = None,
    method: Optional[str] = None,
    path: Optional[str] = None,
    status_code: Optional[int] = None,
) -> Dict[str, Any]:
    if not action:
        raise ValueError("an audit entry needs an action")
    return {
        "actor": (actor or "").strip().lower() or None,
        "actor_name": actor_name,
        "action": action,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "parent_id": parent_id,
        "before": _clip(pii.redact(before)),
        "after": _clip(pii.redact(after)),
        "details": _clip(pii.redact(details)),
        "method": method,
        "path": path,
        "status_code": status_code,
    }


def section_field(sections: Any, section_id: str, field_key: str) -> Any:
    for section in sections or []:
        if section.get("id") == section_id:
            for field in section.get("fields") or []:
                if field.get("key") == field_key:
                    return field.get("value")
    return None
