from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from talentdesk.domain.local_hiring import richtext, wording

SOURCE = "oracle"
COMPANY_EN = "Kuwait Oil Company"
COMPANY_AR = "شركة نفط الكويت"
NO_ADVERT_EN = "No advert in KOC"
NO_ADVERT_AR = "بدون إعلان في KOC"
NOT_IN_ORACLE = "Not in Oracle"

KUWAIT = timezone(timedelta(hours=3), "Asia/Kuwait")
"""KOC's users and Oracle's dates are on Kuwait time (UTC+3 all year, no daylight saving)."""


def kuwait_label(moment: datetime) -> str:
    return moment.astimezone(KUWAIT).strftime("%b %d, %H:%M")


def kuwait_today(moment: Optional[datetime] = None) -> date:
    return (moment or datetime.now(timezone.utc)).astimezone(KUWAIT).date()


DOCUMENT_TYPES: Tuple[Tuple[str, str, str, str, str], ...] = (
    ("RESUME", "resume", "Resume", "السيرة الذاتية", "resume"),
    ("COVER_LETTER", "cover_letter", "Cover Letter", "خطاب التقديم", "cover letter"),
    ("PHOTO", "photo", "Personal Photo", "صورة شخصية", "photo"),
    ("CIVIL_ID", "civil_id", "Civil ID", "البطاقة المدنية", "civil id"),
    ("PASSPORT", "passport", "Passport", "جواز السفر", "passport"),
    ("BIRTH_CERTIFICATE", "birth_certificate", "Birth Certificate", "شهادة الميلاد", "birth certificate"),
    ("CERTIFICATE", "certificate", "Certificate", "الشهادة الدراسية", "certificate"),
    ("TRANSCRIPT", "transcript", "Transcript", "كشف الدرجات", "transcript"),
    (
        "EXPERIENC_CERTIFICATE",
        "experience_certificate",
        "Experience Certificate",
        "شهادة الخبرة",
        "experience certificate",
    ),
    ("SALARY_CERTIFICATE", "salary_certificate", "Salary Certificate", "شهادة الراتب", "salary certificate"),
    (
        "SOCIAL_SECURITY",
        "social_security",
        "Social Security Certificate",
        "شهادة التأمينات الاجتماعية",
        "social security certificate",
    ),
    (
        "MILITARY_CERTIFICATE",
        "military_certificate",
        "Military Service Certificate",
        "شهادة الخدمة العسكرية",
        "military service certificate",
    ),
    ("OTHER_DOCUMENT_TYPE", "other", "Other Documents", "وثائق أخرى", "other document type"),
)
_DOCTYPE_BY_KOC_TYPE = {koc_type: doc_type for (_, doc_type, _, _, koc_type) in DOCUMENT_TYPES}

_ARABIC = re.compile(r"[؀-ۿ]")
_NON_DIGITS = re.compile(r"\D")


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _decimal(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _plain(number: Optional[Decimal]) -> str:
    if number is None:
        return ""
    if number == number.to_integral_value() and "." in str(number) and str(number).endswith(".0"):
        return str(number.to_integral_value())
    return str(number)


def _day(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _text(value)
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _show_day(day: Optional[date]) -> str:
    return day.strftime("%b %d, %Y") if day else ""


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return f"{cut}…"


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return _plain(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def split_bilingual(document_type: Optional[str]) -> Tuple[str, str]:
    text = _text(document_type)
    if "/" not in text:
        return (text, "") if not _ARABIC.search(text) else ("", text)
    english, arabic = text.split("/", 1)
    return " ".join(english.split()), " ".join(arabic.split())


def koc_document_doctype(document_type: Optional[str]) -> Optional[str]:
    english, _ = split_bilingual(document_type)
    return _DOCTYPE_BY_KOC_TYPE.get(" ".join(english.lower().split()))


def birth_date_from_civil_id(civil_id: Any) -> Optional[date]:
    digits = _NON_DIGITS.sub("", _text(civil_id))
    if len(digits) != 12:
        return None
    century = {"1": 1800, "2": 1900, "3": 2000}.get(digits[0])
    if century is None:
        return None
    try:
        return date(century + int(digits[1:3]), int(digits[3:5]), int(digits[5:7]))
    except ValueError:
        return None


def age_on(born: date, on: date) -> int:
    return on.year - born.year - ((on.month, on.day) < (born.month, born.day))


def _requirement(req_id: str, category: str, label: str, label_ar: str, threshold: str) -> Dict[str, Any]:
    return {
        "id": req_id,
        "label": label,
        "labelAr": label_ar,
        "category": category,
        "rule": f"{req_id.replace('koc-', '').replace('-', '_')}: {threshold}",
        "ruleAr": label_ar,
        "threshold": threshold,
        "required": True,
        "source": SOURCE,
    }


def requirements_from_vacancy(vacancy: Mapping[str, Any]) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    min_gpa = _decimal(vacancy.get("MINIMUM_GPA"))
    if min_gpa is not None and min_gpa > 0:
        g = _plain(min_gpa)
        found.append(_requirement("koc-min-gpa", "gpa", f"Minimum GPA {g}", f"الحد الأدنى للمعدل التراكمي {g}", g))
    max_age = _decimal(vacancy.get("MAXIMUM_AGE"))
    if max_age is not None and max_age > 0:
        a = _plain(max_age)
        found.append(
            _requirement("koc-max-age", "age", f"Age must not exceed {a} years", f"ألا يزيد العمر عن {a} سنة", a)
        )
    nationality = _text(vacancy.get("NATIONALITY"))
    if nationality:
        found.append(
            _requirement(
                "koc-nationality", "nationality", f"Nationality: {nationality}", f"الجنسية: {nationality}", nationality
            )
        )
    qualification = _text(vacancy.get("MINIMUM_QUALIFICATION"))
    if qualification:
        found.append(
            _requirement(
                "koc-min-qualification",
                "education",
                f"Minimum qualification: {qualification}",
                f"الحد الأدنى للمؤهل: {qualification}",
                qualification,
            )
        )
    major = _text(vacancy.get("REQUIRED_EDUCATION_MAJOR1"))
    if major:
        found.append(
            _requirement("koc-major", "education", f"Required major: {major}", f"التخصص المطلوب: {major}", major)
        )
    years = _decimal(vacancy.get("NUMBER_OF_YEARS_OF_EXP"))
    if years is not None and years > 0:
        y = _plain(years)
        found.append(
            _requirement(
                "koc-experience",
                "experience",
                f"At least {y} years of experience",
                f"خبرة لا تقل عن {y} سنوات",
                y,
            )
        )
    return found


def documents_from_vacancy(vacancy: Mapping[str, Any]) -> List[Dict[str, Any]]:
    slots: List[Dict[str, Any]] = []
    for column, doc_type, title, title_ar, _ in DOCUMENT_TYPES:
        flag = _text(vacancy.get(column)).lower()
        if flag not in ("required", "optional"):
            continue
        required = flag == "required"
        slots.append(
            {
                "id": f"koc-{doc_type}",
                "title": title,
                "titleAr": title_ar,
                "docType": doc_type,
                "description": "Required for this vacancy in Oracle"
                if required
                else "Optional for this vacancy in Oracle",
                "descriptionAr": "مطلوب لهذه الوظيفة" if required else "اختياري لهذه الوظيفة",
                "required": required,
                "source": SOURCE,
            }
        )
    return slots


_JOB_NAME = re.compile(r"^\d+(?:-\d+)*\s+(?P<department>[^.]+?)\s*\.\s*(?:[A-Z0-9]{3,6}\s+)?(?P<job>.+?)$")

CANDIDATE_TYPES_AR = {
    "experienced": "ذو خبرة",
    "experienced - graduate": "ذو خبرة - جامعي",
    "experienced - diploma": "ذو خبرة - دبلوم",
    "fresher - graduate": "حديث التخرج - جامعي",
    "fresher - diploma": "حديث التخرج - دبلوم",
    "fresher - high school": "حديث التخرج - ثانوية عامة",
}


def job_name_parts(raw: Any) -> Tuple[Optional[str], Optional[str]]:
    text = " ".join(_text(raw).split())
    m = _JOB_NAME.match(text)
    if not m:
        return None, text or None
    return m["department"].strip(" -") or None, m["job"].strip() or None


def _real_discipline(value: str) -> str:
    return "" if value.lower().startswith("dummy") else value


def job_from_vacancy(advert: Mapping[str, Any], vacancy: Mapping[str, Any]) -> Dict[str, Any]:
    raw_advert = vacancy.get("ADVERTISEMENT_ID") or advert.get("ADVERTISEMENT_ID")
    advert_id = int(raw_advert) if raw_advert else None
    vacancy_id = int(vacancy["VACANCY_ID"])
    vacancy_name = _text(vacancy.get("VACANCY_NAME")) or f"Vacancy {vacancy_id}"
    job_title = _text(vacancy.get("JOB_TITLE"))
    title_ar = job_title if _ARABIC.search(job_title) else vacancy_name
    advert_name = _text(advert.get("ADVERTISEMENT_NAME")) or (f"Advert {advert_id}" if advert_id else NO_ADVERT_EN)
    advert_name_ar = _text(advert.get("ADVERTISEMENT_NAME")) or (f"Advert {advert_id}" if advert_id else NO_ADVERT_AR)

    start = _day(vacancy.get("PUBLISHED_START_DATE")) or _day(vacancy.get("VACANCY_START_DATE"))
    end = (
        _day(vacancy.get("PUBLISHED_END_DATE"))
        or _day(vacancy.get("VACANCY_END_DATE"))
        or _day(vacancy.get("VACANCY_CLOSING_DATE"))
    )
    if start and end:
        period, period_ar = f"{_show_day(start)} – {_show_day(end)}", f"{start.isoformat()} – {end.isoformat()}"
    elif start:
        period, period_ar = f"From {_show_day(start)}", f"من {start.isoformat()}"
    else:
        period, period_ar = "Open", "مفتوح"

    grade = _text(vacancy.get("GRADE_NAME"))
    candidate_type = _text(vacancy.get("CANDIDATE_TYPE"))
    discipline = _real_discipline(_text(vacancy.get("EXAM_DISCIPLINE")))
    nationality = _text(vacancy.get("NATIONALITY"))
    pairs = [
        (candidate_type, CANDIDATE_TYPES_AR.get(candidate_type.lower(), candidate_type)),
        (discipline, discipline),
        (nationality, nationality),
        (f"Grade {grade}" if grade else "", f"الدرجة {grade}" if grade else ""),
    ]
    tags = [en for en, _ in pairs if en]
    tags_ar = [ar for en, ar in pairs if en]
    department, oracle_job = job_name_parts(vacancy.get("JOB_NAME"))
    description = _text(vacancy.get("BRIEF_DESCRIPTION"))
    summary = _short(richtext.plain_text(description), 600) or None
    return {
        "titleEn": vacancy_name,
        "titleAr": title_ar,
        "campaignTitle": advert_name,
        "campaignTitleAr": advert_name_ar,
        "companyName": COMPANY_EN,
        "companyNameAr": COMPANY_AR,
        "referenceCode": f"KOC {advert_id}/{vacancy_id}" if advert_id else f"KOC {vacancy_id}",
        "applicationPeriod": period,
        "applicationPeriodAr": period_ar,
        "requirementTags": tags,
        "requirementTagsAr": tags_ar,
        "requirements": requirements_from_vacancy(vacancy),
        "requiredDocuments": documents_from_vacancy(vacancy),
        "extractedSummary": summary,
        "extractedSummaryAr": summary,
        "kocAdvertId": advert_id,
        "kocVacancyId": vacancy_id,
        "kocLastUpdate": _text(vacancy.get("LAST_UPDATE_DATE")) or None,
        "kocDescription": description or None,
        "kocDepartment": department,
        "kocJobTitle": oracle_job,
        "kocOpensOn": start.isoformat() if start else None,
        "kocClosesOn": end.isoformat() if end else None,
        "kocFacts": {
            "grade": grade or None,
            "candidateType": candidate_type or None,
            "candidateTypeAr": CANDIDATE_TYPES_AR.get(candidate_type.lower(), candidate_type) or None,
            "discipline": discipline or None,
            "nationality": nationality or None,
        },
    }


NOT_EVALUATED = "Not evaluated"

APPLICANT_MAPPING_VERSION = 1
NOT_EVALUATED_STATUS = "not_evaluated"

_OPEN_REQUEST_BADGES = {"pending": "Pending", "error": "Failed", "resent": "Failed"}


def workflow_is_current(applicant: Mapping[str, Any]) -> bool:
    if _text(applicant.get("WF_PROCESS_TYPE")).lower() != "update status":
        return True
    start, now = _text(applicant.get("CURRENT_VALUE")).lower(), _text(applicant.get("APPLICANT_STATUS")).lower()
    return not start or not now or start == now


def oracle_badge(applicant: Mapping[str, Any]) -> str:
    badge = _OPEN_REQUEST_BADGES.get(_text(applicant.get("WF_CURRENT_STATUS")).lower())
    if badge is None or not workflow_is_current(applicant):
        return "Synced"
    return badge


def oracle_note(applicant: Mapping[str, Any]) -> Optional[str]:
    if oracle_badge(applicant) == "Synced":
        return None
    process = _text(applicant.get("WF_PROCESS_TYPE")) or "the latest request"
    start, proposed = _text(applicant.get("CURRENT_VALUE")), _text(applicant.get("PROPOSED_VALUE"))
    change = f"{process} ({start} to {proposed})" if start and proposed else process
    state = _text(applicant.get("WF_CURRENT_STATUS")).lower()
    if state == "pending":
        return f"Waiting for the reviewer in Oracle: {change}."
    if state == "error":
        return f"Oracle could not apply {change}."
    return f"Sent back to the screener in Oracle and not applied: {change}."


APPROVED_STATUSES = ("Suitable", "Rec Suitable On Interview", "Interview Passed", "Rec Medical Fit", "Accepted")
"""Oracle's applicant statuses of an application the screener found Suitable that is still going ahead: Suitable
itself, the interview and medical results after it, and the accepted offer. KOC's other statuses come before the
screener's decision (Active Application, the English and technical tests) or end the application (Unsuitable, Not
Selected, Offer Rejected/Declined, Withdrawn, Terminate Application, Blacklisted Applicant, ...)."""

_APPROVED = frozenset(s.lower() for s in APPROVED_STATUSES)


def applicant_oracle_state(app: Mapping[str, Any]) -> Dict[str, Any]:
    if app.get("source") != "koc":
        return {}
    state = app.get("kocState") or {}
    request = app.get("kocRequest") or {}
    note = request.get("note") if agent_request_is_current(app) else ((state.get("workflow") or {}).get("note"))
    out: Dict[str, Any] = {
        "source": "koc",
        "oracleSyncTime": app.get("oracleSyncTime"),
        "oracleNote": note,
        "oracleApplicantStatus": state.get("applicantStatus"),
        "oracleDecision": oracle_decision(app),
    }
    review = review_state(app) or {}
    out["reviewStage"] = review.get("stage")
    for key, name in (
        ("verdict", "screeningVerdict"),
        ("screening", "screeningStep"),
        ("review", "reviewStep"),
        ("outcome", "outcome"),
        ("problem", "requestProblem"),
    ):
        if review.get(key):
            out[name] = review[key]
    if request.get("role"):
        out["lastOracleRequest"] = {
            k: request.get(k)
            for k in ("role", "proposedStatus", "reviewerAction", "outcome", "at", "by")
            if request.get(k)
        }
    return out


def agent_request_is_current(app: Mapping[str, Any]) -> bool:
    request = app.get("kocRequest") or {}
    base = request.get("oracleBase")
    return bool(base) and base == oracle_fingerprint(app.get("kocState") or {})


DECISION_NONE = "none"
DECISION_WAITING = "waiting"
DECISION_APPROVED = "approved"
DECISION_SENT_BACK = "sentBack"
DECISION_REFUSED = "refused"
DECISION_NOT_SENT = "notSent"
DECISION_NO_ANSWER = "noAnswer"

_REQUEST_DECISIONS = {"refused": DECISION_REFUSED, "unknown": DECISION_NO_ANSWER, "not_sent": DECISION_NOT_SENT}


def oracle_decision(app: Mapping[str, Any]) -> Optional[str]:
    if app.get("source") != "koc":
        return None
    if agent_request_is_current(app):
        request = app.get("kocRequest") or {}
        if app.get("oracleSyncStatus") == "Pending":
            return DECISION_WAITING
        parts = request.get("parts") or {}
        status_taken = (parts.get("status") or {}).get("outcome") == "accepted"
        if request.get("role") == "reviewer" and (request.get("outcome") == "accepted" or status_taken):
            return DECISION_APPROVED if request.get("reviewerAction") == "A" else DECISION_SENT_BACK
        if status_taken:
            return DECISION_WAITING
        for part in ("status", "gpa"):
            outcome = (parts.get(part) or {}).get("outcome")
            if outcome in _REQUEST_DECISIONS:
                return _REQUEST_DECISIONS[outcome]
        return _REQUEST_DECISIONS.get(request.get("outcome") or "", DECISION_NONE)
    workflow = (app.get("kocState") or {}).get("workflow") or {}
    if workflow.get("current") is False:
        return DECISION_NONE
    status = _text(workflow.get("status")).lower()
    if status == "pending":
        return DECISION_WAITING
    if status == "resent":
        return DECISION_SENT_BACK
    if status == "error":
        return DECISION_REFUSED
    if status == "approved" and _text(workflow.get("processType")).lower() == "update status":
        return DECISION_APPROVED
    return DECISION_NONE


STAGE_SCREENING = "screening"
STAGE_REVIEW = "review"
STAGE_SENT_BACK = "sentBack"
STAGE_DONE = "done"
STAGE_VERSION = 1

SCREENING_STATUSES = ("active application", "awaiting department response")
"""Oracle's applicant statuses still waiting for screening. KOC's data (7 Dec 2026) has about 530 of its 47,600
applications at Active Application; every other status comes after screening (Suitable and the tests, interview,
medical and offer after it) or ends the application (Unsuitable, Not Selected, Withdrawn, ...)."""

RESCREEN_STATUSES = ("correct personal data",)
"""Statuses after review that a screener can still answer with a new screening verdict."""

_PROBLEMS = {"refused": "refused", "unknown": "noAnswer", "not_sent": "notSent"}


def same_person(email: Optional[str], who: Optional[str]) -> bool:
    mine, theirs = _text(email).lower(), _text(who).lower()
    if not mine or not theirs:
        return False
    return theirs == mine or theirs == mine.split("@", 1)[0]


def _step(entry: Mapping[str, Any], *, in_oracle: bool = False) -> Dict[str, Any]:
    return {
        "by": entry.get("by") or None,
        "at": entry.get("at") or None,
        "comment": entry.get("comment") or None,
        "inOracle": in_oracle,
    }


def _matches(entry: Mapping[str, Any], status: Any) -> bool:
    return bool(entry) and _text(entry.get("proposedStatus")).lower() == _text(status).lower()


def _part_problem(request: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    for part in ("status", "gpa"):
        result = (request.get("parts") or {}).get(part) or {}
        kind = _PROBLEMS.get(result.get("outcome") or "")
        if kind:
            message = result.get("message")
            return {"kind": kind, "part": part, "message": message}
    return None


def review_state(app: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    if app.get("source") != "koc":
        return None
    koc = app.get("kocState") or {}
    workflow = koc.get("workflow") or {}
    request = app.get("kocRequest") or {}
    decision = request.get("decision") or {}
    review = request.get("review") or {}
    sent_back = request.get("sentBack") or {}
    oracle_status = _text(koc.get("applicantStatus"))
    out: Dict[str, Any] = {
        "stage": STAGE_SCREENING,
        "verdict": None,
        "screening": None,
        "review": None,
        "outcome": None,
        "oracleStatus": oracle_status or None,
        "problem": None,
        "screenedBy": None,
        "reason": None,
    }

    def finish(stage: str, **fields: Any) -> Dict[str, Any]:
        out.update(stage=stage, **fields)
        out["screenedBy"] = (out.get("screening") or {}).get("by")
        out["canScreen"] = stage in (STAGE_SCREENING, STAGE_SENT_BACK) or (
            stage == STAGE_DONE and _text(out.get("outcome")).lower() in RESCREEN_STATUSES
        )
        return out

    if agent_request_is_current(app):
        role = request.get("role")
        status_outcome = ((request.get("parts") or {}).get("status") or {}).get("outcome") or request.get("outcome")
        out["problem"] = _part_problem(request)
        if role == "screener" and (status_outcome == "accepted" or app.get("oracleSyncStatus") == "Pending"):
            step = decision if _matches(decision, request.get("proposedStatus")) else request
            return finish(STAGE_REVIEW, verdict=request.get("proposedStatus"), screening=_step(step))
        if role == "reviewer" and status_outcome == "accepted":
            if request.get("reviewerAction") == "A":
                return finish(
                    STAGE_DONE,
                    verdict=request.get("proposedStatus"),
                    outcome=request.get("proposedStatus"),
                    oracleStatus=request.get("proposedStatus") or out["oracleStatus"],
                    screening=_step(decision) if decision else None,
                    review=dict(_step(review or request), action="A"),
                )
            answered = sent_back.get("screening") or {}
            return finish(
                STAGE_SENT_BACK,
                verdict=sent_back.get("proposedStatus") or request.get("proposedStatus"),
                screening=_step(answered) if answered else None,
                review=dict(_step(sent_back or request), action="SB"),
            )
        if role == "reviewer" and decision:
            return finish(STAGE_REVIEW, verdict=decision.get("proposedStatus"), screening=_step(decision))

    current = workflow.get("current") is not False
    state = _text(workflow.get("status")).lower()
    status_request = _text(workflow.get("processType")).lower() == "update status"
    proposed = workflow.get("proposedValue")
    oracle_screening = {
        "by": _text(workflow.get("requestedBy")) or None,
        "at": workflow.get("createdAt") or None,
        "comment": _text(workflow.get("recruiterComment")) or None,
        "inOracle": True,
    }
    if current and status_request and state == "pending":
        screening = _step(decision) if _matches(decision, proposed) else oracle_screening
        return finish(STAGE_REVIEW, verdict=proposed, screening=screening)
    if current and status_request and state == "resent":
        ours = _matches(sent_back, proposed)
        answered = sent_back.get("screening") or {}
        screening = _step(answered) if ours and answered else oracle_screening
        reviewer = (
            _step(sent_back)
            if ours
            else {"by": None, "at": None, "comment": _text(workflow.get("approverComment")) or None, "inOracle": True}
        )
        return finish(STAGE_SENT_BACK, verdict=proposed, screening=screening, review=dict(reviewer, action="SB"))
    if current and state == "error" and out["problem"] is None:
        out["problem"] = {"kind": "refused", "part": "status", "message": workflow.get("note")}
    if not oracle_status or oracle_status.lower() in SCREENING_STATUSES:
        return finish(STAGE_SCREENING)
    approved_here = _matches(review, oracle_status) and review.get("action") == "A"
    if (
        not approved_here
        and status_request
        and state == "approved"
        and _text(proposed).lower() == oracle_status.lower()
    ):
        approver = _text(workflow.get("approverComment")) or None
        return finish(
            STAGE_DONE,
            verdict=oracle_status,
            outcome=oracle_status,
            screening=oracle_screening,
            review={"by": None, "at": None, "comment": approver, "inOracle": True, "action": "A"},
            reason=_text(workflow.get("reason")) or None,
        )
    return finish(
        STAGE_DONE,
        verdict=oracle_status if approved_here else None,
        outcome=oracle_status,
        screening=_step(decision) if approved_here and decision else None,
        review=dict(_step(review), action="A") if approved_here else None,
    )


def stage_columns(app: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    state = review_state(app)
    if state is None:
        return None, None
    screener = state.get("screenedBy") if state["stage"] == STAGE_REVIEW else None
    return state["stage"], (_text(screener).lower() or None)


def oracle_fingerprint(koc_state: Mapping[str, Any]) -> str:
    workflow = koc_state.get("workflow") or {}
    gpa = koc_state.get("gpaWorkflow") or {}
    parts = {
        "applicantStatus": koc_state.get("applicantStatus"),
        "status": workflow.get("status"),
        "processType": workflow.get("processType"),
        "proposedValue": workflow.get("proposedValue"),
        "currentValue": workflow.get("currentValue"),
        "createdAt": workflow.get("createdAt"),
        "gpaStatus": gpa.get("status"),
        "gpaProposedValue": gpa.get("proposedValue"),
        "gpaCurrentValue": gpa.get("currentValue"),
    }
    return json.dumps(_jsonable(parts), sort_keys=True)


def _oracle_document(doc: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "fileName": _text(doc.get("FILE_NAME")) or None,
        "documentType": _text(doc.get("DOCUMENT_TYPE")) or None,
        "mimeType": _text(doc.get("MIME_TYPE")) or None,
        "description": _text(doc.get("DESCRIPTION")) or None,
        "lastUpdate": _text(doc.get("LAST_UPDATE_DATE")) or None,
    }


def place_documents(
    documents: Sequence[Mapping[str, Any]], slots: Sequence[Mapping[str, Any]]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    slot_types = {s.get("docType") for s in slots}
    by_type: Dict[str, List[Dict[str, Any]]] = {}
    unplaced: List[Tuple[Optional[str], Dict[str, Any]]] = []
    for doc in documents:
        entry = _oracle_document(doc)
        doc_type = koc_document_doctype(entry["documentType"])
        if doc_type and doc_type in slot_types:
            by_type.setdefault(doc_type, []).append(entry)
        else:
            unplaced.append((doc_type, entry))

    attachments: List[Dict[str, Any]] = []
    for slot in slots:
        listed = by_type.get(slot.get("docType") or "", [])
        required = bool(slot.get("required", True))
        row: Dict[str, Any] = {
            "id": slot["id"],
            "title": slot.get("title") or "Required Document",
            "titleAr": slot.get("titleAr") or slot.get("title") or "مستند مطلوب",
            "subtitle": slot.get("description") or "",
            "subtitleAr": slot.get("descriptionAr") or slot.get("description") or "",
            "docType": slot.get("docType") or "other",
            "required": required,
            "source": SOURCE,
            "oracleDocuments": listed,
            "hasConflict": False,
        }
        if listed:
            names = ", ".join(dict.fromkeys(e["fileName"] for e in listed if e["fileName"])) or "a document"
            row.update(
                status="Needs review",
                severity="warning",
                fileName=listed[0]["fileName"],
                mimeType=listed[0]["mimeType"],
                aiNote=f"Listed in Oracle ({names}); the file is not available yet, so it has not been checked.",
            )
        else:
            row.update(
                status="Missing",
                severity="warning" if required else "ok",
                aiNote="Not listed in Oracle for this applicant." + ("" if required else " Optional for this vacancy."),
            )
        attachments.append(row)

    extras: List[Dict[str, Any]] = []
    for number, (doc_type, entry) in enumerate(unplaced, 1):
        english, arabic = split_bilingual(entry["documentType"])
        extras.append(
            {
                "id": f"koc-extra-{number}",
                "title": english or entry["fileName"] or "Document",
                "titleAr": arabic or english or entry["fileName"] or "مستند",
                "subtitle": wording.NOT_REQUIRED if slots else wording.NO_DOCUMENT_LIST,
                "subtitleAr": "غير مطلوب لهذه الوظيفة" if slots else wording.NO_DOCUMENT_LIST_AR,
                "docType": doc_type or "other",
                "status": "Needs review",
                "severity": "warning",
                "hasConflict": False,
                "fileName": entry["fileName"],
                "mimeType": entry["mimeType"],
                "aiNote": "Listed in Oracle; the file is not available yet.",
                "source": SOURCE,
                "oracleDocuments": [entry],
            }
        )
    return attachments, extras


def _evaluate_requirement(
    requirement: Mapping[str, Any],
    *,
    gpa: Optional[Decimal],
    age: Optional[int],
    applied: Optional[date],
    qualification_type: str,
    major: str,
) -> Dict[str, Any]:
    req_id = _text(requirement.get("id"))
    threshold = _text(requirement.get("threshold"))
    value, passed, severity = "Not in Oracle's data; to be checked against the documents", False, "warning"
    if req_id == "koc-min-gpa":
        minimum = _decimal(threshold)
        if gpa is None or minimum is None:
            value = "No GPA in Oracle yet; to be checked against the transcript"
        else:
            passed = gpa >= minimum
            value, severity = f"GPA {_plain(gpa)} in Oracle", ("ok" if passed else "critical")
    elif req_id == "koc-max-age":
        maximum = _decimal(threshold)
        if age is None or maximum is None:
            value = "Age unknown: no birth date could be read from the civil ID"
        else:
            passed = Decimal(age) <= maximum
            on = f" on {_show_day(applied)}" if applied else ""
            value, severity = f"Age {age}{on} (from the civil ID)", ("ok" if passed else "critical")
    elif req_id == "koc-min-qualification":
        if qualification_type:
            passed = threshold.lower() in qualification_type.lower()
            value, severity = f"Qualification in Oracle: {qualification_type}", ("ok" if passed else "warning")
        else:
            value = "No qualification in Oracle yet; to be checked against the certificate"
    elif req_id == "koc-major":
        if major:
            passed = " ".join(threshold.lower().split()) == " ".join(major.lower().split())
            value, severity = f"Major in Oracle: {major}", ("ok" if passed else "warning")
        else:
            value = "No major in Oracle yet; to be checked against the certificate"
    return {
        "id": req_id,
        "label": requirement.get("label") or req_id,
        "labelAr": requirement.get("labelAr") or requirement.get("label") or req_id,
        "value": value,
        "passed": passed,
        "severity": severity,
        "source": SOURCE,
    }


_QUALIFICATION_CODE = re.compile(r"^\s*\w{1,3}\s*-\s*")
_STUDY_PLACES = {"in": ("Kuwait", "الكويت"), "out": ("Abroad", "خارج الكويت")}


def oracle_form_rows(koc_state: Mapping[str, Any]) -> List[Dict[str, Any]]:
    gpa = koc_state.get("gpa") or {}
    rows: List[Dict[str, Any]] = []

    def add(key: str, value: str, value_ar: Optional[str] = None) -> None:
        if value:
            rows.append({"labelKey": f"applicantDetail.form.{key}", "value": value, "valueAr": value_ar or value})

    add("applicantNumber", _text(koc_state.get("applicantNumber")))
    applied = _day(koc_state.get("applicationDate"))
    add("applicationDate", applied.isoformat() if applied else "")
    add("qualificationType", _QUALIFICATION_CODE.sub("", _text(gpa.get("qualificationType"))))
    add("qualificationCategory", _text(gpa.get("qualificationCategory")))
    place = _text(gpa.get("country"))
    english, arabic = _STUDY_PLACES.get(place.lower(), (place, place))
    add("studyCountry", english, arabic)
    change = koc_state.get("gpaWorkflow") or {}
    state, proposed = _text(change.get("status")).lower(), _text(change.get("proposedValue"))
    to, to_ar = (f" to {proposed}", f" إلى {proposed}") if proposed else ("", "")
    if state == "pending":
        add("gpaChange", f"A change{to} waits for review in Oracle", f"تغيير{to_ar} بانتظار المراجعة في Oracle")
    elif state == "resent":
        add("gpaChange", f"A change{to} was sent back in Oracle", f"أُعيد تغيير{to_ar} في Oracle")
    return rows


def as_read(app: Dict[str, Any]) -> None:
    app["aiSummaryText"] = wording.summary_now(app.get("aiSummaryText")) or ""
    app["aiSummaryTextAr"] = wording.summary_ar(app.get("aiSummaryText"))
    for row in app.get("requirements") or []:
        row["valueAr"] = wording.arabic(row.get("value"))
    no_list = not (app.get("attachments") or [])
    for row in [*(app.get("attachments") or []), *(app.get("extraAttachments") or [])]:
        row["aiNoteAr"] = wording.arabic(row.get("aiNote"))
        if no_list and row.get("subtitle") == wording.NOT_REQUIRED:
            row["subtitle"], row["subtitleAr"] = wording.NO_DOCUMENT_LIST, wording.NO_DOCUMENT_LIST_AR
    for row in [*(app.get("leftFormFields") or []), *(app.get("rightFormFields") or [])]:
        row["valueAr"] = wording.arabic(row.get("value"))
    for key in ("specialization", "institution", "gpa", "civilId"):
        app[f"{key}Ar"] = wording.arabic(app.get(key))
    koc = app.get("kocState") or {}
    applied = _day(koc.get("applicationDate"))
    app["appliedOn"] = applied.isoformat() if applied else None
    app["oracleFormFields"] = oracle_form_rows(koc)


def applicant_from_koc(
    applicant: Mapping[str, Any],
    gpa_row: Optional[Mapping[str, Any]],
    documents: Sequence[Mapping[str, Any]],
    job: Mapping[str, Any],
    *,
    synced_at: datetime,
) -> Dict[str, Any]:
    gpa_row = gpa_row or {}
    assignment_id = int(applicant["ASSIGNMENT_ID"])
    name = (
        _text(applicant.get("APPL_NAME"))
        or " ".join(p for p in (_text(applicant.get("FIRST_NAME")), _text(applicant.get("LAST_NAME"))) if p)
        or f"Applicant {_text(applicant.get('APPLICANT_NUMBER')) or assignment_id}"
    )
    civil_id = _text(applicant.get("NATIONAL_IDENTIFIER"))
    applied = _day(applicant.get("APPLICATION_DATE"))
    gpa = _decimal(gpa_row.get("CURRENT_GPA"))
    if gpa is None:
        gpa = _decimal(applicant.get("APP_IREC_GPA"))
    major = _text(gpa_row.get("CURRENT_QUAL_MAJOR"))
    university = _text(gpa_row.get("CURRENT_GPA_UNIVERSITY"))
    qualification_type = _text(gpa_row.get("CURRENT_QUAL_TYPE"))
    graduated = _day(gpa_row.get("CURRENT_GRAD_DATE"))
    born = birth_date_from_civil_id(civil_id)
    age = age_on(born, applied) if (born and applied) else None

    attachments, extras = place_documents(documents, job.get("requiredDocuments") or [])
    requirements = [
        _evaluate_requirement(r, gpa=gpa, age=age, applied=applied, qualification_type=qualification_type, major=major)
        for r in (job.get("requirements") or [])
    ]

    intact = sum(1 for a in attachments if a["status"] == "Intact")
    review = sum(1 for a in attachments if a["status"] == "Needs review")
    missing = sum(1 for a in attachments if a["status"] == "Missing")
    slots = [
        "ok" if a["status"] == "Intact" else ("warn" if a["status"] == "Needs review" else "missing")
        for a in attachments
    ]

    contradicted = any(r["severity"] == "critical" for r in requirements)
    unconfirmed = any(r["severity"] == "warning" for r in requirements)
    documents_pending = any(a["status"] != "Intact" and a.get("required") for a in attachments)
    if not requirements:
        status, match = NOT_EVALUATED_STATUS, NOT_EVALUATED
    elif contradicted:
        status, match = "not_matching", "Not matching"
    elif unconfirmed or documents_pending:
        status, match = "review", "Matching pending documents"
    else:
        status, match = "matching", "Matching"
    confirmed = sum(1 for r in requirements if r["passed"])
    percent = round(100 * confirmed / len(requirements)) if requirements else 0

    required_slots = [a for a in attachments if a.get("required")]
    listed_required = sum(1 for a in required_slots if a["status"] != "Missing")
    checked_text = (
        f"{confirmed} of {len(requirements)} requirements are confirmed by Oracle's data."
        if requirements
        else "The job lists no requirements, so the AI has not evaluated this applicant."
    )
    summary = (
        f"Imported from Oracle. {checked_text} "
        f"{listed_required} of {len(required_slots)} required documents are listed in Oracle; "
        "the AI has not checked their files yet."
    )

    left_form = [
        {"labelKey": "applicantDetail.form.name", "value": name},
        {"labelKey": "applicantDetail.form.civilId", "value": civil_id or NOT_IN_ORACLE},
        {
            "labelKey": "applicantDetail.form.dob",
            "value": f"{born.isoformat()} (from the civil ID)" if born else NOT_IN_ORACLE,
        },
        {"labelKey": "applicantDetail.form.ageOnDate", "value": f"{age} years" if age is not None else NOT_IN_ORACLE},
        {"labelKey": "applicantDetail.form.phone", "value": _text(applicant.get("APP_MOBILE")) or NOT_IN_ORACLE},
        {"labelKey": "applicantDetail.form.email", "value": _text(applicant.get("EMAIL_ADDRESS")) or NOT_IN_ORACLE},
    ]
    right_form = [
        {"labelKey": "applicantDetail.form.specialization", "value": major or NOT_IN_ORACLE},
        {"labelKey": "applicantDetail.form.graduatedFrom", "value": university or NOT_IN_ORACLE},
        {
            "labelKey": "applicantDetail.form.graduationDate",
            "value": graduated.isoformat() if graduated else NOT_IN_ORACLE,
        },
        {"labelKey": "applicantDetail.form.gpa", "value": _plain(gpa) if gpa is not None else NOT_IN_ORACLE},
    ]

    koc_state = _jsonable(
        {
            "advertId": applicant.get("ADVERTISEMENT_ID"),
            "vacancyId": applicant.get("VACANCY_ID"),
            "assignmentId": assignment_id,
            "personId": applicant.get("PERSON_ID"),
            "applicantNumber": applicant.get("APPLICANT_NUMBER"),
            "applicationDate": applicant.get("APPLICATION_DATE"),
            "applicantStatus": applicant.get("APPLICANT_STATUS"),
            "workflow": {
                "status": applicant.get("WF_CURRENT_STATUS"),
                "note": oracle_note(applicant),
                "current": workflow_is_current(applicant),
                "processType": applicant.get("WF_PROCESS_TYPE"),
                "proposedValue": applicant.get("PROPOSED_VALUE"),
                "currentValue": applicant.get("CURRENT_VALUE"),
                "createdAt": applicant.get("CREATION_DATE"),
                "reason": applicant.get("REASON"),
                "recruiterComment": applicant.get("RECRUITER_COMMENT"),
                "approverComment": applicant.get("APPROVER_COMMENT"),
                "requestedBy": applicant.get("REQUESTED_BY"),
            },
            "gpaWorkflow": {
                "status": applicant.get("GPA_STATUS"),
                "proposedValue": applicant.get("GPA_PROPOSE_VALUE"),
                "currentValue": applicant.get("GPA_CURRENT_VALUE"),
            },
            "gpa": {
                "gpa": gpa,
                "country": gpa_row.get("CURRENT_GPA_COUNTRY"),
                "university": university or None,
                "graduationDate": gpa_row.get("CURRENT_GRAD_DATE"),
                "qualificationType": qualification_type or None,
                "qualificationCategory": gpa_row.get("CURRENT_QUAL_CATEGORY"),
                "qualificationMajor": major or None,
            },
            "documents": [_oracle_document(d) for d in documents],
            "lastUpdateDate": applicant.get("LAST_UPDATE_DATE"),
            "syncedAt": synced_at,
        }
    )

    return {
        "kocAssignmentId": assignment_id,
        "kocPersonId": int(applicant["PERSON_ID"]),
        "kocVacancyId": int(applicant["VACANCY_ID"]),
        "name": name,
        "civilId": civil_id or NOT_IN_ORACLE,
        "specialization": major or "Not specified",
        "institution": university or "Not specified",
        "gpa": _plain(gpa) if gpa is not None else "N/A",
        "appliedAt": _show_day(applied),
        "oracleSyncStatus": oracle_badge(applicant),
        "oracleSyncTime": f"From Oracle · {kuwait_label(synced_at)}",
        "attachmentSlots": slots,
        "attachedCount": intact + review,
        "totalAttachments": len(attachments),
        "intactCount": intact,
        "reviewCount": review,
        "missingCount": missing,
        "aiMatchPercent": percent,
        "aiMatchStatus": match,
        "status": status,
        "aiSummaryText": summary,
        "requirements": requirements,
        "attachments": attachments,
        "extraAttachments": extras,
        "leftFormFields": left_form,
        "rightFormFields": right_form,
        "kocState": koc_state,
    }
