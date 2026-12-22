from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set

from langchain_core.messages import HumanMessage, SystemMessage

from talentdesk.application.ports.llm import language_model, model_name, response_text
from talentdesk.application.ports.persistence import onboarding_store
from talentdesk.application.ports.storage import files as storage
from talentdesk.domain.local_hiring import mapping

logger = logging.getLogger("talentdesk.application.onboarding")

ORACLE_PUSH_NOTE = (
    "Oracle has no onboarding service the agent can call yet, so the profile cannot be sent to Oracle from here."
)
NOT_IN_APPLICATION = "Not in the application"

FIELD_SPECS: Dict[str, Dict[str, Any]] = {
    "civil_id": {
        "what": "Kuwaiti civil ID card",
        "fields": (
            {
                "key": "civilId",
                "labelKey": "onboardingDetail.fields.civilId",
                "oracle": "applicantDetail.form.civilId",
                "compare": "digits",
            },
            {"key": "nameAr", "labelKey": "onboardingDetail.fields.nameAr"},
            {
                "key": "dob",
                "labelKey": "onboardingDetail.fields.dob",
                "oracle": "applicantDetail.form.dob",
                "compare": "date",
                "hint": "YYYY-MM-DD",
            },
            {"key": "nationality", "labelKey": "onboardingDetail.fields.nationality"},
            {"key": "civilExpiry", "labelKey": "onboardingDetail.fields.civilExpiry", "hint": "YYYY-MM-DD"},
        ),
    },
    "passport": {
        "what": "passport (the photo page)",
        "fields": (
            {
                "key": "nameEn",
                "labelKey": "onboardingDetail.fields.nameEn",
                "oracle": "applicantDetail.form.name",
                "compare": "name",
            },
            {"key": "passportNo", "labelKey": "onboardingDetail.fields.passportNo"},
            {"key": "passportExpiry", "labelKey": "onboardingDetail.fields.passportExpiry", "hint": "YYYY-MM-DD"},
        ),
    },
    "certificate": {
        "what": "academic certificate (degree or diploma)",
        "fields": (
            {"key": "qualification", "labelKey": "onboardingDetail.fields.qualification"},
            {
                "key": "specialization",
                "labelKey": "onboardingDetail.fields.specialization",
                "oracle": "applicantDetail.form.specialization",
                "compare": "words",
            },
            {
                "key": "graduationYear",
                "labelKey": "onboardingDetail.fields.graduationYear",
                "oracle": "applicantDetail.form.graduationDate",
                "compare": "year",
                "hint": "YYYY",
            },
        ),
    },
    "photo": {
        "what": "personal photo for the employee file",
        "fields": (
            {
                "key": "photoStatus",
                "labelKey": "onboardingDetail.fields.photoStatus",
                "hint": "whether it is a clear, front-facing passport-style photo, and its background",
            },
        ),
    },
}

_PROMPT = """You read one onboarding document of a new employee.
The document should be a {what}. Today is {today}.
Read these fields from it, exactly as the document shows them:
{fields}
Answer with one JSON object:
{{"isExpectedDocument": true or false, "note": "one short sentence on what the document is and anything wrong with it (expired, unreadable, a different document)", "fields": {{"<key>": "<value, or empty when the document does not show it>"}}}}
Never guess a value the document does not show."""

_reading: Set[tuple] = set()


class OnboardingError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _day(moment: Optional[str]) -> str:
    if not moment:
        return ""
    try:
        return datetime.fromisoformat(str(moment).replace("Z", "+00:00")).strftime("%b %d, %Y")
    except ValueError:
        return str(moment)


def _oracle_fields(app: Dict[str, Any]) -> List[Dict[str, Any]]:
    fields = [*(app.get("leftFormFields") or []), *(app.get("rightFormFields") or [])]
    return [
        {"labelKey": f.get("labelKey"), "value": f.get("value") or NOT_IN_APPLICATION}
        for f in fields
        if f.get("labelKey")
    ]


def required_documents(
    attachments: Sequence[Dict[str, Any]], readings: Sequence[Dict[str, Any]], candidate_id: str = ""
) -> List[Dict[str, Any]]:
    by_id = {r.get("id"): r for r in readings or [] if isinstance(r, dict)}
    out = []
    for index, att in enumerate(attachments or []):
        if not isinstance(att, dict) or att.get("required") is False or att.get("extraFileOf"):
            continue
        doc_id = str(att.get("id") or f"doc-{index + 1}")
        doc_type = str(att.get("docType") or "other")
        uri = att.get("fileUri") or ""
        doc: Dict[str, Any] = {
            "id": doc_id,
            "docType": doc_type,
            "title": att.get("title") or doc_type.replace("_", " ").title(),
            "titleAr": att.get("titleAr") or "",
            "fileName": att.get("fileName") or "" if uri else "",
            "fileUri": uri,
            "mimeType": att.get("mimeType") or "",
            "extractedFields": [],
        }
        reading = by_id.get(doc_id)
        if not uri:
            doc["state"] = "missing"
        elif doc_type not in FIELD_SPECS:
            doc["state"] = "completed"
        elif reading and reading.get("fileUri") == uri:
            doc["state"] = "completed"
            for k in ("extractedFields", "aiNote", "aiCheckFailed", "wrongDocument"):
                if k in reading:
                    doc[k] = reading[k]
        else:
            doc["state"] = "extracting"
        out.append(doc)
    return out


def _start_day(text: Optional[str]) -> Optional[date]:
    day = _date_part(text or "")
    try:
        return date.fromisoformat(day) if day else None
    except ValueError:
        return None


def _status(documents: Sequence[Dict[str, Any]], start_date: str = "", today: Optional[date] = None) -> str:
    done = bool(documents) and all(d.get("state") == "completed" for d in documents)
    open_discrepancy = any(_open_difference(d) for d in documents)
    if done and not open_discrepancy:
        return "Completed"
    start = _start_day(start_date)
    if start and start < (today or mapping.kuwait_today()):
        return "Overdue"
    return "In Progress"


def _norm(value: Any) -> str:
    return " ".join(str(value or "").split()).lower()


_APPROVED = frozenset(_norm(s) for s in mapping.APPROVED_STATUSES)


def approval_stands(app: Mapping[str, Any]) -> bool:
    if (app.get("source") or "local") != "hr":
        return app.get("oracleSyncStatus") in ("Synced", "Approved")
    state = mapping.review_state(app) or {}
    if state.get("stage") == mapping.STAGE_DONE:
        return _norm(state.get("outcome")) in _APPROVED
    return _norm((app.get("hrState") or {}).get("applicantStatus")) in _APPROVED


def approved_on(app: Mapping[str, Any]) -> str:
    review = (app.get("hrRequest") or {}).get("review") or {}
    approved = review.get("at") if review.get("action") == "A" else None
    state = app.get("hrState") or {}
    workflow = state.get("workflow") or {}
    proposed = workflow.get("createdAt") if _norm(workflow.get("proposedValue")) == "suitable" else None
    return _day(approved or proposed or state.get("lastUpdateDate")) or _now().strftime("%b %d, %Y")


def _approved_as(r: Mapping[str, Any]) -> str:
    if (r.get("app_source") or "local") != "hr":
        return "Approved"
    status = " ".join(str(r.get("app_oracle_status") or "").split())
    return status if status.lower() in {s.lower() for s in mapping.APPROVED_STATUSES} else "Suitable"


def _as_app(row: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "source": row.get("source") or "local",
        "oracleSyncStatus": row.get("oracle_sync_status"),
        "hrState": row.get("hr_state") or {},
        "hrRequest": row.get("hr_request") or {},
    }


async def sync_from_approvals(owner_user_id: str) -> None:
    rows = await onboarding_store.approval_rows(owner_user_id, mapping.APPROVED_STATUSES)
    approved_ids = {r["id"] for r in rows if approval_stands(_as_app(r))}
    existing = await onboarding_store.candidate_rows(owner_user_id)
    have = {r["applicant_id"] for r in existing if r.get("applicant_id")}
    await onboarding_store.delete_candidates(
        [
            row["id"]
            for row in existing
            if row.get("applicant_id")
            and row["applicant_id"] not in approved_ids
            and not row.get("dismissed")
            and not _settled(row.get("documents_json") or [])
        ]
    )
    new_ids = sorted(approved_ids - have)
    if not new_ids:
        return
    candidates = []
    for row, app in await onboarding_store.applicants(owner_user_id, new_ids):
        hr = app.get("hrState") or {}
        candidates.append(
            {
                "id": f"onb-{row['id']}",
                "owner_user_id": owner_user_id,
                "name_en": app["name"],
                "name_ar": "",
                "position": row.get("job_subtitle") or row.get("job_title") or "",
                "department": row.get("job_department") or row.get("job_company") or "",
                "oracle_id": str(hr.get("applicantNumber") or hr.get("personId") or ""),
                "hired_at": approved_on(app),
                "oracle_fields": _oracle_fields(app),
                "sort_order": -int(_now().timestamp()),
                "applicant_id": row["id"],
                "job_id": row["job_id"],
            }
        )
    await onboarding_store.add_candidates(candidates)


def _settled(documents: Sequence[Dict[str, Any]]) -> bool:
    return any((f.get("discrepancy") or {}).get("resolved") for d in documents for f in d.get("extractedFields") or [])


def _open_difference(document: Dict[str, Any]) -> bool:
    return any((f.get("discrepancy") or {}).get("resolved") is False for f in document.get("extractedFields") or [])


def document_marks(documents: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Each document in a few words for the list: received, being read, not received, or to look at."""
    return [
        {
            "id": d["id"],
            "title": d["title"],
            "titleAr": d["titleAr"],
            "state": "check"
            if d["state"] == "completed" and (_open_difference(d) or d.get("aiCheckFailed") or d.get("wrongDocument"))
            else d["state"],
        }
        for d in documents
    ]


def _format(r: Dict[str, Any], *, brief: bool = False) -> Dict[str, Any]:
    documents = required_documents(r.get("app_attachments") or [], r["documents_json"] or [], r["id"])
    out: Dict[str, Any] = {
        "id": r["id"],
        "nameEn": r["name_en"],
        "nameAr": r["name_ar"],
        "position": r["position"],
        "department": r.get("job_department") or r["department"],
        "oracleId": r["oracle_id"],
        "hiredAt": r["hired_at"],
        "approvedAs": _approved_as(r),
        "startDate": r["start_date"],
        "pushedAt": r["pushed_at"],
        "status": _status(documents, r.get("start_date") or "") if not r["pushed_at"] else r["status"],
        "docsReceived": sum(1 for d in documents if d["state"] != "missing"),
        "docsTotal": len(documents),
        "docMarks": document_marks(documents),
        "jobId": r.get("job_id"),
        "applicantId": r.get("applicant_id"),
        "source": r.get("app_source") or "local",
        "oraclePush": {"available": False, "note": ORACLE_PUSH_NOTE},
    }
    if not brief:
        out["oracleFields"] = r["oracle_fields_json"] or []
        out["documents"] = documents
    return out


async def list_candidates(owner_user_id: str, *, brief: bool = False) -> List[Dict[str, Any]]:
    await sync_from_approvals(owner_user_id)
    return [_format(r, brief=brief) for r in await onboarding_store.list_candidates(owner_user_id, brief)]


async def set_start_date(candidate_id: str, owner_user_id: str, value: Optional[str]) -> Optional[Dict[str, Any]]:
    text = (value or "").strip()
    if text:
        try:
            text = date.fromisoformat(text).isoformat()
        except ValueError as exc:
            raise OnboardingError("The start date must be a date (YYYY-MM-DD).") from exc
    row = await _load(candidate_id, owner_user_id)
    if not row:
        return None
    if row.get("pushed_at"):
        raise OnboardingError("This profile was already completed; it can no longer change.")
    await onboarding_store.set_start_date(candidate_id, owner_user_id, text)
    return await get_candidate(candidate_id, owner_user_id, read=False)


async def _load(candidate_id: str, owner_user_id: str) -> Optional[Dict[str, Any]]:
    return await onboarding_store.candidate(candidate_id, owner_user_id)


async def get_candidate(candidate_id: str, owner_user_id: str, *, read: bool = True) -> Optional[Dict[str, Any]]:
    row = await _load(candidate_id, owner_user_id)
    if not row:
        return None
    cand = _format(row)
    if read and not cand["pushedAt"]:
        todo = [
            d
            for d in cand["documents"]
            if d["state"] == "extracting" and (candidate_id, d["id"], d["fileUri"]) not in _reading
        ]
        if todo:
            for d in todo:
                _reading.add((candidate_id, d["id"], d["fileUri"]))
            asyncio.create_task(_read_and_store(candidate_id, owner_user_id, todo, cand["oracleFields"]))
    return cand


async def _read_one(doc: Dict[str, Any], oracle_fields: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    spec = FIELD_SPECS[doc["docType"]]
    raw = await asyncio.to_thread(storage.download_bytes, doc["fileUri"])
    reading = (
        await _read_document(spec, doc["fileName"] or doc["id"], raw, doc["mimeType"])
        if raw
        else {"failed": "the file could not be fetched from storage"}
    )
    stored: Dict[str, Any] = {"id": doc["id"], "fileUri": doc["fileUri"], "readAt": _now().isoformat()}
    if "failed" in reading:
        stored.update(
            extractedFields=[{"key": f["key"], "labelKey": f["labelKey"], "value": ""} for f in spec["fields"]],
            aiCheckFailed=True,
            aiNote=f"The AI could not read this file ({reading['failed']}). Read it again or check it by hand.",
        )
    else:
        stored.update(
            extractedFields=_fields_with_checks(spec, reading["fields"], oracle_fields),
            aiNote=reading["note"] or ("" if reading["expected"] else "This does not look like the expected document."),
            wrongDocument=not reading["expected"],
        )
    return stored


async def _read_and_store(
    candidate_id: str, owner_user_id: str, docs: List[Dict[str, Any]], oracle_fields: Sequence[Dict[str, Any]]
) -> None:
    try:
        results = await asyncio.gather(*(_read_one(d, oracle_fields) for d in docs), return_exceptions=True)
        fresh = {r["id"]: r for r in results if isinstance(r, dict)}
        for r in results:
            if isinstance(r, BaseException):
                logger.warning("reading for %s failed: %s", candidate_id, r)
        if not fresh:
            return
        await onboarding_store.merge_readings(candidate_id, owner_user_id, fresh)
    finally:
        for d in docs:
            _reading.discard((candidate_id, d["id"], d["fileUri"]))


async def read_again(candidate_id: str, doc_id: str, owner_user_id: str) -> Optional[Dict[str, Any]]:
    row = await _load(candidate_id, owner_user_id)
    if not row:
        return None
    if row.get("pushed_at"):
        raise OnboardingError("This profile was already completed; its documents can no longer change.")
    readings = [r for r in row["documents_json"] or [] if r.get("id") != doc_id]
    await onboarding_store.save_documents(candidate_id, readings)
    return await get_candidate(candidate_id, owner_user_id)


def _digits(v: str) -> str:
    return re.sub(r"\D", "", v or "")


def _words(v: str) -> List[str]:
    return re.findall(r"[^\W_]+", (v or "").lower())


def _date_part(v: str) -> str:
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", v or "")
    if m:
        return m.group(0)
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%b %d, %Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime((v or "").strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def differs(kind: str, document_value: str, application_value: str) -> bool:
    if not document_value or not application_value or application_value == NOT_IN_APPLICATION:
        return False
    if kind == "digits":
        a, b = _digits(document_value), _digits(application_value)
        return bool(a and b) and a != b
    if kind == "date":
        a, b = _date_part(document_value), _date_part(application_value)
        return bool(a and b) and a != b
    if kind == "year":
        a, b = re.search(r"(19|20)\d{2}", document_value), re.search(r"(19|20)\d{2}", application_value)
        return bool(a and b) and a.group(0) != b.group(0)
    if kind == "name":
        a, b = set(_words(document_value)), set(_words(application_value))
        if not a or not b:
            return False
        return len(a & b) / min(len(a), len(b)) < 0.6
    if kind == "words":
        a, b = set(_words(document_value)), set(_words(application_value))
        return bool(a and b) and not (a & b)
    return False


def _fields_with_checks(
    spec: Dict[str, Any], read: Dict[str, Any], oracle_fields: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    by_label = {f.get("labelKey"): str(f.get("value") or "") for f in oracle_fields}
    out = []
    for f in spec["fields"]:
        value = str(read.get(f["key"]) or "").strip()
        row: Dict[str, Any] = {"key": f["key"], "labelKey": f["labelKey"], "value": value}
        if f.get("oracle"):
            application_value = by_label.get(f["oracle"], "")
            if differs(f.get("compare", ""), value, application_value):
                row["discrepancy"] = {
                    "oracleValue": application_value,
                    "documentValue": value,
                    "oracleLabelKey": f["oracle"],
                    "resolved": False,
                }
        out.append(row)
    return out


async def _read_document(spec: Dict[str, Any], filename: str, raw: bytes, mime: str) -> Dict[str, Any]:
    from talentdesk.application import extraction

    mime = extraction._guess_mime_type(filename, mime, raw)
    text, parts = await asyncio.to_thread(extraction._render_file_to_vision_parts, filename, raw, mime)
    if not text and not parts:
        return {"failed": "the file could not be read as a document or a picture"}
    fields = "\n".join(
        f'- "{f["key"]}": {f["labelKey"].rsplit(".", 1)[-1]}' + (f" ({f['hint']})" if f.get("hint") else "")
        for f in spec["fields"]
    )
    prompt = _PROMPT.format(what=spec["what"], today=_now().date().isoformat(), fields=fields)
    try:
        model = language_model().chat_model(
            model=model_name(), temperature=0.1, response_format={"type": "json_object"}
        )
        content = [
            {"type": "text", "text": f"File: {filename}\n" + (f"Text on it:\n{text[:8000]}" if text else "")},
            *parts,
        ]
        resp = await asyncio.to_thread(model.invoke, [SystemMessage(content=prompt), HumanMessage(content=content)])
        parsed = extraction._parse_json_object(response_text(resp))
    except Exception as exc:
        logger.warning("AI reading of %s failed: %s", filename, exc)
        return {"failed": exc.__class__.__name__}
    if not parsed:
        return {"failed": "its answer could not be read"}
    return {
        "fields": parsed.get("fields") or {},
        "note": str(parsed.get("note") or ""),
        "expected": parsed.get("isExpectedDocument") is not False,
    }


async def resolve_discrepancy(
    candidate_id: str, doc_id: str, field_key: str, choice: str, owner_user_id: str
) -> Optional[Dict[str, Any]]:
    row = await _load(candidate_id, owner_user_id)
    if not row:
        return None
    readings = row["documents_json"] or []
    oracle_fields = row["oracle_fields_json"] or []
    for d in readings:
        if d.get("id") != doc_id:
            continue
        for f in d.get("extractedFields") or []:
            disc = f.get("discrepancy")
            if not disc or field_key not in (f.get("labelKey"), f.get("key")):
                continue
            chosen = disc["oracleValue"] if choice == "oracle" else disc["documentValue"]
            f["value"] = chosen
            disc["resolved"] = True
            disc["choice"] = choice
            if choice == "document":
                for of in oracle_fields:
                    if of.get("labelKey") == disc.get("oracleLabelKey"):
                        of["value"] = chosen
    await onboarding_store.save_documents(candidate_id, readings, oracle_fields)
    return await get_candidate(candidate_id, owner_user_id)


async def document_file(candidate_id: str, doc_id: str, owner_user_id: str) -> Optional[Dict[str, Any]]:
    cand = await get_candidate(candidate_id, owner_user_id, read=False)
    if not cand:
        return None
    return next((d for d in cand["documents"] if d["id"] == doc_id), None)
