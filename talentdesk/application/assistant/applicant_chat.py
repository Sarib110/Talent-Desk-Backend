from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from talentdesk.application.assistant.chat import AgentChatAdapter, EditableItem, PageRow, RowColumn, TargetSpec
from talentdesk.application.assistant.search import search_pages
from talentdesk.application.errors import ApplicationError, InvalidRequest, NotFound
from talentdesk.application.ports.documents import conversion
from talentdesk.application.ports.persistence import applicant_store
from talentdesk.application.ports.storage import files as storage
from talentdesk.domain.local_hiring.mapping import applicant_oracle_state

logger = logging.getLogger("talentdesk.application.assistant.applicant_chat")

AI_SUMMARY = "ai_summary"
REQUIREMENT_RESULT = "requirement_result"
REQUIREMENT_STATUS = "requirement_status"
DOCUMENT_STATUS = "document_status"
DOCUMENT_NOTE = "document_note"
FORM_VALUE = "form_value"

IDENTITY_CHECK = "__identity_consistency__"

MET, NOT_MET, NEEDS_REVIEW = "Met", "Not met", "Needs review"
INTACT, MISSING = "Intact", "Missing"
REQUIREMENT_STATUSES = (MET, NOT_MET, NEEDS_REVIEW)
DOCUMENT_STATUSES = (INTACT, NEEDS_REVIEW)

_REQUIREMENT_WORDS = {
    "met": MET,
    "passed": MET,
    "pass": MET,
    "ok": MET,
    "satisfied": MET,
    "fulfilled": MET,
    "meets": MET,
    "مستوفى": MET,
    "مستوفي": MET,
    "مطابق": MET,
    "متحقق": MET,
    "not met": NOT_MET,
    "failed": NOT_MET,
    "fail": NOT_MET,
    "not satisfied": NOT_MET,
    "unmet": NOT_MET,
    "does not meet": NOT_MET,
    "غير مستوفى": NOT_MET,
    "غير مستوفي": NOT_MET,
    "غير مطابق": NOT_MET,
    "غير متحقق": NOT_MET,
    "needs review": NEEDS_REVIEW,
    "need review": NEEDS_REVIEW,
    "review": NEEDS_REVIEW,
    "to review": NEEDS_REVIEW,
    "warning": NEEDS_REVIEW,
    "unconfirmed": NEEDS_REVIEW,
    "يحتاج مراجعة": NEEDS_REVIEW,
    "بحاجة إلى مراجعة": NEEDS_REVIEW,
    "قيد المراجعة": NEEDS_REVIEW,
}
_DOCUMENT_WORDS = {
    "intact": INTACT,
    "ok": INTACT,
    "verified": INTACT,
    "valid": INTACT,
    "checked": INTACT,
    "سليم": INTACT,
    "سليمة": INTACT,
    "تم التحقق": INTACT,
    "needs review": NEEDS_REVIEW,
    "need review": NEEDS_REVIEW,
    "review": NEEDS_REVIEW,
    "to review": NEEDS_REVIEW,
    "يحتاج مراجعة": NEEDS_REVIEW,
    "بحاجة إلى مراجعة": NEEDS_REVIEW,
}
_SEVERITY = {MET: "ok", NEEDS_REVIEW: "warning", NOT_MET: "critical"}

APPLICANT_STATUS = {"matching": "Matching", "review": "Matching pending documents", "not_matching": "Not matching"}

FORM_LABELS = {
    "applicantDetail.form.name": "Name",
    "applicantDetail.form.fullName": "Full Name",
    "applicantDetail.form.gender": "Gender",
    "applicantDetail.form.ageOnDate": "Age on Nov 4, 2024",
    "applicantDetail.form.phone": "Phone",
    "applicantDetail.form.specialization": "Specialization",
    "applicantDetail.form.graduationDate": "Graduation date",
    "applicantDetail.form.employedByCorp": "Employed by petroleum corporation",
    "applicantDetail.form.civilId": "Civil ID",
    "applicantDetail.form.dob": "Date of birth",
    "applicantDetail.form.maritalStatus": "Marital status",
    "applicantDetail.form.email": "Email",
    "applicantDetail.form.graduatedFrom": "Graduated from",
    "applicantDetail.form.gpa": "GPA",
    "applicantDetail.form.registeredEmployer": "Registered as an employer",
    "applicantDetail.form.nationality": "Nationality",
    "applicantDetail.form.civilExpiry": "Document Expiry",
    "applicantDetail.form.institution": "Institution",
    "applicantDetail.form.graduationYear": "Graduation Year",
    "applicantDetail.form.passportNo": "Passport Number",
}
FORM_COLUMNS = {
    "applicantDetail.form.name": "name",
    "applicantDetail.form.fullName": "name",
    "applicantDetail.form.civilId": "civil_id",
    "applicantDetail.form.specialization": "specialization",
    "applicantDetail.form.graduatedFrom": "institution",
    "applicantDetail.form.institution": "institution",
    "applicantDetail.form.gpa": "gpa",
}

VALUE_RULES = """- Write a value the way its line in EDITABLE TEXTS says: a requirement's status as Met, Not met or
  Needs review; a document's status as Intact or Needs review; a form value as the documents or the user write it.
- A requirement's status decides the AI match (the share of the posting's requirements met) and, with the
  documents' statuses, the applicant's status: Not matching while a requirement is not met, Matching pending
  documents while one needs review or a required document is not Intact, otherwise Matching. A document's status
  decides the Intact, Review and Missing counts. When you change a status, say in your reply what changes with it.
  Once a screener's decision was sent to Oracle, the applicant's status stays as decided.
- A document without a file is Missing until a file is uploaded: its status cannot change here.
- Screening verdicts and reviews are not edits: for an applicant from KOC's Oracle, a screener sends the screening
  verdict and another person approves it or sends it back, from the panel on the page; an applicant added in the
  app is approved with the page's Approve button. Never use ProposeEdits for them: asked to approve, reject, screen
  or review the applicant, say so in one sentence.
- For an applicant from KOC's Oracle, the form data and the header's name, GPA, specialization and institution are
  Oracle's and cannot change here: say so in one sentence; a GPA correction goes to Oracle as a GPA request."""

PAGE_LABELS = {
    "aiMatchPercent": "AI match",
    "aiMatchStatus": "status",
    "aiSummaryText": "AI summary",
    "aiNote": "note",
    "requirements": "Job requirements",
    "attachments": "Documents",
    "extraAttachments": "Additional documents",
    "leftFormFields": "Form data",
    "rightFormFields": "Form data",
    "oracleSyncStatus": "status",
    "oracleSyncTime": "status",
    "reviewState": "status",
    "kocState": "Oracle",
    "kocRequest": "request to Oracle",
    "civilId": "Civil ID",
    "extractedDocsData": "what the document check read",
    "hardcodedChecks": "identity checks",
}

MAX_TEXT_CHARS = 10_000
MAX_VALUE_CHARS = 300
DOCUMENTS_BUDGET_CHARS = 1_000_000
AZURE_CONTEXT_BUDGET_CHARS = 200_000
CONTEXT_PASSAGES = 6
EXTRACTED_FIELD_CHARS = 300
FILE_CACHE_SECONDS = 3600
RETRY_SECONDS = 60
CACHE_FILES = 64


def _is_azure() -> bool:
    from talentdesk.cloud import is_azure

    return is_azure()


def _words(text: Any) -> str:
    return " ".join(str(text or "").replace("_", " ").replace("-", " ").split()).strip(" .").lower()


def requirement_status(requirement: Dict[str, Any]) -> str:
    if requirement.get("passed"):
        return MET
    return NEEDS_REVIEW if requirement.get("severity") == "warning" else NOT_MET


def requirement_word(text: Any) -> str:
    words = _words(text)
    status = _REQUIREMENT_WORDS.get(words) or next((s for s in REQUIREMENT_STATUSES if s.lower() == words), None)
    if not status:
        raise ValueError("write Met, Not met or Needs review")
    return status


def document_word(text: Any) -> str:
    words = _words(text)
    status = _DOCUMENT_WORDS.get(words) or next((s for s in DOCUMENT_STATUSES if s.lower() == words), None)
    if not status:
        raise ValueError("write Intact or Needs review")
    return status


def document_counts(attachments: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    statuses = [a.get("status") for a in attachments]
    intact, review, missing = statuses.count(INTACT), statuses.count(NEEDS_REVIEW), statuses.count(MISSING)
    return {
        "attachment_slots": ["ok" if s == INTACT else ("warn" if s == NEEDS_REVIEW else "missing") for s in statuses],
        "attached_count": intact + review,
        "total_attachments": len(attachments),
        "intact_count": intact,
        "review_count": review,
        "missing_count": missing,
    }


def match_percent(requirements: Sequence[Dict[str, Any]], current: int) -> int:
    rows = [r for r in requirements if r.get("id") != IDENTITY_CHECK]
    if not rows:
        return current
    return round(100 * sum(1 for r in rows if r.get("passed")) / len(rows))


def standing(
    requirements: Sequence[Dict[str, Any]],
    attachments: Sequence[Dict[str, Any]],
    extras: Sequence[Dict[str, Any]] = (),
) -> Tuple[str, str]:
    posting = [r for r in requirements if r.get("id") != IDENTITY_CHECK]
    if any(requirement_status(r) == NOT_MET for r in posting):
        return "not_matching", APPLICANT_STATUS["not_matching"]
    identity = next((r for r in requirements if r.get("id") == IDENTITY_CHECK), None)
    if (
        any(requirement_status(r) == NEEDS_REVIEW for r in posting)
        or (identity is not None and not identity.get("passed"))
        or any(a.get("required", True) and a.get("status") != INTACT for a in attachments)
        or any(a.get("hasConflict") for a in list(attachments) + list(extras))
    ):
        return "review", APPLICANT_STATUS["review"]
    return "matching", APPLICANT_STATUS["matching"]


def _short(text: Any, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit].rstrip() + "..."


def _readable(text: str) -> str:
    lines = [line.rstrip() for line in (text or "").replace("\r", "").splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _tagged(passage: Dict[str, Any]) -> str:
    return f"[{passage['document']} | page {passage['page']}] {passage['text']}"


def _requirement_label(requirement: Dict[str, Any]) -> str:
    return str(requirement.get("label") or requirement.get("rule") or requirement.get("id") or "requirement")


def _form_fields(app: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        f for f in list(app.get("leftFormFields") or []) + list(app.get("rightFormFields") or []) if f.get("labelKey")
    ]


def _form_label(label_key: str) -> str:
    return FORM_LABELS.get(label_key) or re.sub(r"(?<!^)(?=[A-Z])", " ", label_key.rsplit(".", 1)[-1]).capitalize()


def _from_koc(app: Dict[str, Any]) -> bool:
    return app.get("source") == "koc"


VERDICT_WORDS = {"correct personal data": "More information needed"}
VERDICT_STATUSES = ("suitable", "unsuitable", "correct personal data")


def _verdict(status: Any) -> str:
    text = " ".join(str(status or "").split())
    return VERDICT_WORDS.get(text.lower(), text)


def screening_status(app: Dict[str, Any]) -> str:
    if not _from_koc(app):
        approved = app.get("oracleSyncStatus") in ("Synced", "Approved")
        return "Approved in the app (not in Oracle)" if approved else "Added in this app (not in Oracle)"
    state = app.get("reviewState") or {}
    stage, verdict = state.get("stage"), _verdict(state.get("verdict"))
    by = (state.get("screening") or {}).get("by")
    trouble = " · the last request was not accepted by Oracle" if state.get("problem") else ""
    if stage == "review":
        return f"Waiting for review · screening verdict {verdict}" + (f", sent by {by}" if by else "") + trouble
    if stage == "sentBack":
        return f"Sent back to screening · the verdict was {verdict}" + trouble
    if stage == "done":
        outcome = state.get("outcome")
        if str(outcome or "").lower() in VERDICT_STATUSES:
            where = "Reviewed" if state.get("review") else "Reviewed in Oracle"
            return f"{where} · {_verdict(outcome)}" + trouble
        return f"Past screening · {outcome} in Oracle" + trouble
    held = state.get("oracleStatus")
    if held and str(held).lower() != "active application":
        return f"Waiting for screening · {held} in Oracle" + trouble
    return "Waiting for screening" + trouble


def requirement_ref(requirement: Dict[str, Any], number: int) -> str:
    return str(requirement.get("id") or f"req-{number}")


def _with_ids(rows: Sequence[Dict[str, Any]], prefix: str) -> List[Dict[str, Any]]:
    return [dict(row, id=str(row.get("id") or f"{prefix}-{number}")) for number, row in enumerate(rows, start=1)]


def _all_documents(app: Dict[str, Any]) -> List[Dict[str, Any]]:
    return _with_ids(app.get("attachments") or [], "doc") + _with_ids(app.get("extraAttachments") or [], "extra")


def _read_file(uri: str, name: str) -> Optional[List[Tuple[int, str]]]:
    from talentdesk.application.extraction import _to_pdf_bytes
    from talentdesk.application.ports.documents import pdf_reader
    from talentdesk.application.ports.storage import files as storage

    raw = storage.download_bytes(uri)
    if not raw:
        return None
    _, pages, _ = pdf_reader.extract_pdf_layout(_to_pdf_bytes(name or "document.pdf", raw))
    return [(int(number), _readable(text)) for number, text in pages]


_FILES: Dict[str, Tuple[float, Optional[List[Tuple[int, str]]]]] = {}
_FILES_LOCK = threading.Lock()


def file_pages(uri: str, name: str) -> Tuple[List[Tuple[int, str]], bool]:
    now = time.monotonic()
    with _FILES_LOCK:
        hit = _FILES.get(uri)
    if hit is not None:
        at, pages = hit
        if (pages is not None and now - at < FILE_CACHE_SECONDS) or (pages is None and now - at < RETRY_SECONDS):
            return pages or [], pages is None
    try:
        pages = _read_file(uri, name)
    except Exception as exc:  # noqa: BLE001 - the chat answers from the page data and the other files
        logger.warning("%s not read: %s", name, exc)
        pages = None
    with _FILES_LOCK:
        for stale in [key for key, (at, _) in _FILES.items() if now - at >= FILE_CACHE_SECONDS]:
            _FILES.pop(stale, None)
        while len(_FILES) >= CACHE_FILES:
            _FILES.pop(min(_FILES, key=lambda key: _FILES[key][0]), None)
        _FILES[uri] = (now, pages)
    return pages or [], pages is None


def applicant_files(app: Dict[str, Any]) -> List[Dict[str, Any]]:
    files = []
    for document in _all_documents(app):
        uri = str(document.get("fileUri") or "")
        if not uri:
            continue
        name = str(document.get("fileName") or document.get("title") or "document")
        pages, unread = file_pages(uri, name)
        files.append(
            {
                "id": str(document.get("id") or ""),
                "name": name,
                "title": str(document.get("title") or name),
                "uri": uri,
                "pages": [(number, text) for number, text in pages if text],
                "unread": unread,
            }
        )
    return files


def _view_pages(uri: str, name: str, pages: Sequence[int]) -> Optional[Tuple[str, bytes]]:
    from talentdesk.application.extraction import _to_pdf_bytes

    raw = storage.download_bytes(uri)
    if not raw:
        return None
    selected = conversion.pdf_pages(_to_pdf_bytes(name or "document.pdf", raw), pages)
    return ("application/pdf", selected) if selected else None


def page_facts(job: Dict[str, Any], app: Dict[str, Any], files: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    numbers = {file["id"]: number for number, file in enumerate(files, start=1)}
    rules = {str(r.get("id")): r for r in job.get("requirements") or [] if r.get("id")}
    attachments = _with_ids(app.get("attachments") or [], "doc")
    extras = _with_ids(app.get("extraAttachments") or [], "extra")

    def document_entry(document: Dict[str, Any], required: Optional[bool]) -> Dict[str, Any]:
        number = numbers.get(str(document.get("id") or ""))
        entry = {
            "Document": document.get("title"),
            "Required": None if required is None else ("yes" if required else "no (optional for this posting)"),
            "Status": document.get("status"),
            "Note": document.get("aiNote") or None,
            "File": f"{document.get('fileName')} (DOC{number})" if number else (document.get("fileName") or "none"),
            "In conflict with other documents": "; ".join(
                str(c.get("message") or "") for c in document.get("conflicts") or [] if isinstance(c, dict)
            )
            or None,
            "The AI check of this file failed (not shown on the page)": "yes"
            if document.get("aiCheckFailed")
            else None,
        }
        return {key: value for key, value in entry.items() if value not in (None, "")}

    requirements = []
    for number, requirement in enumerate(app.get("requirements") or [], start=1):
        rule = rules.get(str(requirement.get("id")))
        entry = {
            "#": number,
            "Requirement": _requirement_label(requirement),
            "Result": requirement.get("value") or None,
            "Status": requirement_status(requirement),
            "Rule (not shown on the page)": (rule or {}).get("rule") or requirement.get("rule") or None,
        }
        requirements.append({key: value for key, value in entry.items() if value not in (None, "")})

    extracted = {}
    titles = {str(d.get("id") or ""): d.get("title") for d in _all_documents(app)}
    for doc_id, data in (app.get("extractedDocsData") or {}).items():
        if str(doc_id).startswith("__") or not isinstance(data, dict):
            continue
        fields = {
            key: _short(value, EXTRACTED_FIELD_CHARS)
            for key, value in (data.get("extractedFields") or {}).items()
            if value not in (None, "", [], {})
        }
        if fields:
            extracted[str(titles.get(str(doc_id)) or data.get("fileName") or doc_id)] = fields

    facts: Dict[str, Any] = {
        "Applicant": {
            "Name": app.get("name"),
            "AI match": f"{APPLICANT_STATUS.get(str(app.get('status')), app.get('aiMatchStatus'))} · "
            f"{app.get('aiMatchPercent')}%",
            "Status": screening_status(app),
            "Specialization": app.get("specialization"),
            "Institution": app.get("institution"),
            "GPA": app.get("gpa"),
            "Applied": app.get("appliedAt"),
            "Documents": (
                f"{app.get('intactCount')} intact, {app.get('reviewCount')} need a check, "
                f"{app.get('missingCount')} missing"
            ),
            "Where the applicant comes from (not shown on the page)": (
                "KOC's Oracle, brought in by the sync" if _from_koc(app) else "uploaded in this workspace"
            ),
        },
        "Job posting": {
            "Title": job.get("subtitle"),
            "Campaign": job.get("campaignTitle"),
            "Reference": job.get("referenceCode"),
            "Company": job.get("companyName"),
            "Application period": job.get("applicationPeriod"),
        },
        "AI summary": app.get("aiSummaryText") or None,
        "Job requirements": requirements,
        "Documents": [document_entry(d, bool(d.get("required", True))) for d in attachments],
        "Additional / Not Required Documents": [document_entry(d, None) for d in extras],
        "Form data submitted": {_form_label(str(f.get("labelKey"))): f.get("value") for f in _form_fields(app)},
        "Identity checks (not shown on the page)": [
            {
                key: value
                for key, value in {
                    "Check": c.get("label"),
                    "Status": c.get("status"),
                    "Value": c.get("value"),
                }.items()
                if value not in (None, "")
            }
            for c in app.get("hardcodedChecks") or []
            if isinstance(c, dict)
        ]
        or None,
        "What the document check read from each file (not shown on the page)": extracted or None,
    }
    if _from_koc(app):
        oracle = applicant_oracle_state(app)
        state = app.get("kocState") or {}
        review = app.get("reviewState") or {}
        facts["Oracle (KOC)"] = {
            key: value
            for key, value in {
                "Status in Oracle": oracle.get("oracleApplicantStatus"),
                "Screening verdict": _verdict(review.get("verdict")) if review.get("verdict") else None,
                "Screening (who, when, comment; inOracle: done in Oracle itself)": review.get("screening"),
                "Review (who, when, action A = approved or SB = sent back, comment)": review.get("review"),
                "Last request Oracle did not accept": review.get("problem"),
                "Oracle's note on the latest request": oracle.get("oracleNote"),
                "Latest request sent from this workspace (not shown on the page)": oracle.get("lastOracleRequest"),
                "Oracle's GPA details (not shown on the page)": state.get("gpa") or None,
                "Form data": "Oracle's: read-only here; a GPA correction goes to Oracle as a GPA request",
            }.items()
            if value not in (None, "", {})
        }
    return {key: value for key, value in facts.items() if value not in (None, "", [], {})}


class ApplicantChatAdapter(AgentChatAdapter):
    agent = "cv_recruitment"
    record_label = (
        "job applicant: one applicant to a Local Hiring job posting, whose documents were checked against the "
        "posting's requirements"
    )
    assistant_name = "the recruitment assistant"
    page_labels = PAGE_LABELS
    searchable = True
    value_rules = VALUE_RULES

    @property
    def model(self) -> str:
        return os.getenv("CV_REC_TALK_MODEL", "").strip() or "gemini-3-flash-preview"

    @property
    def thinking_level(self) -> str:
        return os.getenv("CV_REC_TALK_THINKING", "").strip() or "low"

    @property
    def viewable(self) -> bool:
        return not _is_azure()

    def normalize_record_id(self, record_id: str) -> str:
        text = str(record_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", text):
            raise InvalidRequest("Malformed applicant id.")
        return text

    def check_access(self, user: Any, record_id: str) -> Dict[str, Any]:
        loaded = applicant_store.load_applicant(record_id)
        if loaded is None:
            raise NotFound("Applicant not found")
        job, _ = loaded
        actor = (getattr(user, "name", None) or getattr(user, "email", None) or user.user_id or "").strip()
        return {"job_id": job["id"], "user_id": user.user_id, "actor": actor}

    def targets(self) -> List[TargetSpec]:
        return [
            TargetSpec(AI_SUMMARY, "AI summary"),
            TargetSpec(
                REQUIREMENT_RESULT,
                "Requirement result",
                needs_ref=True,
                hint="what the check found for the requirement, as the page shows it",
            ),
            TargetSpec(
                REQUIREMENT_STATUS,
                "Requirement status",
                needs_ref=True,
                value=True,
                hint="a status: write Met, Not met or Needs review",
            ),
            TargetSpec(
                DOCUMENT_STATUS,
                "Document status",
                needs_ref=True,
                value=True,
                hint="a document's status: write Intact or Needs review",
            ),
            TargetSpec(DOCUMENT_NOTE, "Document note", needs_ref=True),
            TargetSpec(
                FORM_VALUE,
                "Form value",
                needs_ref=True,
                value=True,
                hint="the value as the documents or the user write it",
            ),
        ]

    def _load(self, record_id: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        loaded = applicant_store.load_applicant(record_id)
        if loaded is None:
            raise NotFound("Applicant not found")
        return loaded

    def editable_items(self, scope: Dict[str, Any], record_id: str) -> List[EditableItem]:
        _, app = self._load(record_id)
        items = [EditableItem(AI_SUMMARY, None, "AI summary", str(app.get("aiSummaryText") or ""))]
        for number, requirement in enumerate(app.get("requirements") or [], start=1):
            ref = requirement_ref(requirement, number)
            name = _short(_requirement_label(requirement), 90)
            items.append(
                EditableItem(
                    REQUIREMENT_RESULT,
                    ref,
                    f"Result of requirement {number}: {name}",
                    str(requirement.get("value") or ""),
                )
            )
            items.append(
                EditableItem(
                    REQUIREMENT_STATUS, ref, f"Status of requirement {number}: {name}", requirement_status(requirement)
                )
            )
        for number, document in enumerate(_all_documents(app), start=1):
            ref = str(document["id"])
            name = _short(document.get("title") or document.get("fileName") or "document", 90)
            if document.get("fileUri") or document.get("fileName"):
                items.append(
                    EditableItem(
                        DOCUMENT_STATUS, ref, f"Status of document {number}: {name}", str(document.get("status") or "")
                    )
                )
            items.append(
                EditableItem(
                    DOCUMENT_NOTE, ref, f"Note of document {number}: {name}", str(document.get("aiNote") or "")
                )
            )
        if not _from_koc(app):
            for field in _form_fields(app):
                key = str(field["labelKey"])
                items.append(
                    EditableItem(FORM_VALUE, key, f"Form data: {_form_label(key)}", str(field.get("value") or ""))
                )
        return items

    def load_text(self, scope: Dict[str, Any], record_id: str, key: str, ref: Optional[str]) -> str:
        spec = self.target(key)
        if spec is None:
            raise NotFound(f"Unknown target '{key}'.")
        ref = ref if spec.needs_ref else None
        item = next((i for i in self.editable_items(scope, record_id) if i.key == key and i.ref == ref), None)
        if item is None:
            raise NotFound("That text was not found for this applicant.")
        return item.text

    def normal_text(self, key: str, text: str) -> str:
        if key == REQUIREMENT_STATUS:
            return requirement_word(text)
        if key == DOCUMENT_STATUS:
            return document_word(text)
        if key == FORM_VALUE:
            value = " ".join(str(text or "").split())
            if len(value) > MAX_VALUE_CHARS:
                raise ValueError(f"keep it under {MAX_VALUE_CHARS} characters")
            return value
        if len(text or "") > MAX_TEXT_CHARS:
            raise ValueError(f"keep it under {MAX_TEXT_CHARS:,} characters")
        return text

    def save_text(self, scope: Dict[str, Any], record_id: str, key: str, ref: Optional[str], text: str) -> None:
        if key == REQUIREMENT_STATUS:
            try:
                text = requirement_word(text)
            except ValueError as exc:
                raise InvalidRequest(f"Status: {exc}") from exc
        elif key == DOCUMENT_STATUS:
            try:
                text = document_word(text)
            except ValueError as exc:
                raise InvalidRequest(f"Status: {exc}") from exc
        problem: List[str] = []

        def change(app: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            columns = _changed_columns(app, key, ref, text)
            if columns is None:
                problem.append("missing")
            elif isinstance(columns, str):
                problem.append(columns)
                return None
            return columns or None

        if not applicant_store.update_applicant(record_id, change) or "missing" in problem:
            raise NotFound("That text was not found for this applicant.")
        if problem:
            raise InvalidRequest(problem[0])

    def row_of(self, items: List[EditableItem], key: str, ref: Optional[str]) -> Optional[PageRow]:
        if not ref:
            return None
        if key in (REQUIREMENT_RESULT, REQUIREMENT_STATUS):
            result = next((i for i in items if i.key == REQUIREMENT_RESULT and i.ref == ref), None)
            status = next((i for i in items if i.key == REQUIREMENT_STATUS and i.ref == ref), None)
            if not result or not status:
                return None
            number, _, name = status.label.removeprefix("Status of requirement ").partition(": ")
            return PageRow(
                f"requirement {number} of Job requirements",
                (
                    RowColumn("Requirement", name, ()),
                    RowColumn("Result", result.text, (result,)),
                    RowColumn("Status", status.text, (status,)),
                ),
            )
        if key in (DOCUMENT_STATUS, DOCUMENT_NOTE):
            note = next((i for i in items if i.key == DOCUMENT_NOTE and i.ref == ref), None)
            if not note:
                return None
            status = next((i for i in items if i.key == DOCUMENT_STATUS and i.ref == ref), None)
            number, _, name = note.label.removeprefix("Note of document ").partition(": ")
            columns = [RowColumn("Document", name, ())]
            columns.append(RowColumn("Status", status.text, (status,)) if status else RowColumn("Status", MISSING, ()))
            columns.append(RowColumn("Note", note.text, (note,)))
            return PageRow(f"document {number} of Documents", tuple(columns))
        return None

    def _files(self, record_id: str) -> List[Dict[str, Any]]:
        _, app = self._load(record_id)
        return applicant_files(app)

    def documents(self, scope: Dict[str, Any], record_id: str) -> List[Dict[str, Any]]:
        return [
            {"document_id": file["id"], "filename": file["name"], "document_type": file["title"]}
            for file in self._files(record_id)
        ]

    @staticmethod
    def _pages_of(files: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {"document": f"DOC{number}", "page": page, "text": text}
            for number, file in enumerate(files, start=1)
            for page, text in file["pages"]
        ]

    def _listing(self, files: Sequence[Dict[str, Any]]) -> str:
        def note(file: Dict[str, Any]) -> str:
            if file["pages"]:
                return ""
            if file["unread"]:
                return ", could not be read just now"
            return ", no text to read: view its pages" if self.viewable else ", no text to read"

        return "\n".join(
            f"DOC{number}: {file['title']}, {file['name']}{note(file)}" for number, file in enumerate(files, start=1)
        )

    def _documents_budget(self, scope: Dict[str, Any], record_id: str) -> int:
        raw = os.getenv("CV_REC_TALK_DOCUMENTS_CHARS", "").strip()
        if raw.isdigit():
            return int(raw)
        if not _is_azure():
            return DOCUMENTS_BUDGET_CHARS
        return AZURE_CONTEXT_BUDGET_CHARS - len(self.context(scope, record_id, "", passages=False))

    def documents_text(self, scope: Dict[str, Any], record_id: str) -> str:
        try:
            files = self._files(record_id)
        except ApplicationError:
            raise
        except Exception as exc:  # noqa: BLE001 - the chat answers from the page data and search instead
            logger.warning("files unavailable for %s: %s", record_id, exc)
            return ""
        pages = self._pages_of(files)
        if not pages or sum(len(page["text"]) for page in pages) > self._documents_budget(scope, record_id):
            return ""
        return f"FILES:\n{self._listing(files)}\n\n" + "\n\n".join(_tagged(page) for page in pages)

    def search(self, scope: Dict[str, Any], record_id: str, query: str) -> str:
        found, stating = search_pages(self._pages_of(self._files(record_id)), query)
        if not found:
            return ""
        head = f"{stating} passages state it; the first {len(found)} are below.\n\n" if stating > len(found) else ""
        return head + "\n\n".join(_tagged(passage) for passage in found)

    def page_text(self, scope: Dict[str, Any], record_id: str, document: str, pages: List[int]) -> str:
        wanted = set(pages or [])
        return "\n\n".join(
            _tagged(page)
            for page in self._pages_of(self._files(record_id))
            if page["document"] == document and page["page"] in wanted
        )

    def page_view(
        self, scope: Dict[str, Any], record_id: str, document: str, pages: List[int]
    ) -> Optional[Tuple[str, bytes]]:
        match = re.fullmatch(r"DOC(\d+)", document or "")
        files = self._files(record_id) if match else []
        number = int(match.group(1)) if match else 0
        if not 1 <= number <= len(files) or not pages:
            return None
        file = files[number - 1]
        try:
            return _view_pages(file["uri"], file["name"], pages)
        except Exception as exc:  # noqa: BLE001 - the model reads the pages' text instead
            logger.warning("pages of %s not shown for %s: %s", document, record_id, exc)
            return None

    def context(self, scope: Dict[str, Any], record_id: str, query: str, passages: bool = True) -> str:
        job, app = self._load(record_id)
        try:
            files = applicant_files(app)
        except Exception as exc:  # noqa: BLE001 - the page data alone still answers most questions
            logger.warning("files unavailable for %s: %s", record_id, exc)
            files = []
        text = json.dumps(page_facts(job, app, files), ensure_ascii=False, default=str)
        if not passages:
            return text
        listing = self._listing(files)
        if listing:
            text += f"\n\nFILES:\n{listing}"
        found, _ = search_pages(self._pages_of(files), query, k=CONTEXT_PASSAGES) if files else ([], 0)
        if found:
            text += "\n\nDOCUMENT PASSAGES:\n" + "\n\n".join(_tagged(passage) for passage in found)
        return text


def _changed_columns(app: Dict[str, Any], key: str, ref: Optional[str], text: str) -> Any:
    if key == AI_SUMMARY:
        return {"ai_summary_text": text}
    decided = bool((app.get("kocRequest") or {}).get("decision"))
    if key in (REQUIREMENT_RESULT, REQUIREMENT_STATUS):
        requirements = _with_ids(app.get("requirements") or [], "req")
        target = next((r for r in requirements if r["id"] == ref), None)
        if target is None:
            return None
        if key == REQUIREMENT_RESULT:
            target["value"] = text
            return {"requirements_json": requirements}
        target["passed"] = text == MET
        target["severity"] = _SEVERITY[text]
        columns: Dict[str, Any] = {
            "requirements_json": requirements,
            "ai_match_percent": match_percent(requirements, int(app.get("aiMatchPercent") or 0)),
        }
        if not decided:
            status, word = standing(requirements, app.get("attachments") or [], app.get("extraAttachments") or [])
            columns.update(status=status, ai_match_status=word)
        return columns
    if key in (DOCUMENT_STATUS, DOCUMENT_NOTE):
        attachments = _with_ids(app.get("attachments") or [], "doc")
        extras = _with_ids(app.get("extraAttachments") or [], "extra")
        target = next((d for d in attachments + extras if d["id"] == ref), None)
        if target is None:
            return None
        column = "attachments_json" if any(d is target for d in attachments) else "extra_attachments_json"
        if key == DOCUMENT_NOTE:
            target["aiNote"] = text
            return {column: attachments if column == "attachments_json" else extras}
        if not (target.get("fileUri") or target.get("fileName")):
            return "A document without a file stays Missing until a file is uploaded."
        target["status"] = text
        target["severity"] = "ok" if text == INTACT else "warning"
        if text == INTACT:
            target["hasConflict"] = False
        columns = {"attachments_json": attachments, "extra_attachments_json": extras, **document_counts(attachments)}
        if not decided:
            status, word = standing(app.get("requirements") or [], attachments, extras)
            columns.update(status=status, ai_match_status=word)
        return columns
    if key == FORM_VALUE:
        if _from_koc(app):
            return "The form data of an applicant from KOC is Oracle's and cannot change here."
        left = [dict(f) for f in app.get("leftFormFields") or []]
        right = [dict(f) for f in app.get("rightFormFields") or []]
        target = next((f for f in left + right if str(f.get("labelKey") or "") == ref), None)
        if target is None:
            return None
        target["value"] = text
        columns = {"left_form_json": left, "right_form_json": right}
        column = FORM_COLUMNS.get(str(ref))
        if column:
            columns[column] = text
        return columns
    return None
