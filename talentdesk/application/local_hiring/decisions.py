from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from uuid import uuid4

from talentdesk.application.ports.hr import hr
from talentdesk.domain.local_hiring import mapping
from talentdesk.domain.local_hiring.oracle import (
    ACCEPTED,
    CONFIRM,
    NOT_SENT,
    REFUSED,
    REVIEWER,
    REVIEWER_ACTIONS,
    SCREENER,
    SEND_BACK,
    UNKNOWN,
    UPDATE_GPA,
    UPDATE_STATUS,
    GpaRecord,
    RecordResult,
    StatusRecord,
    WritebackRecord,
    WritebackValidationError,
    record_problems,
)
from talentdesk.hr_settings import HrSettings

logger = logging.getLogger("talentdesk.application.local_hiring.decisions")

STATUS_PART = "status"
GPA_PART = "gpa"
PARTS = (STATUS_PART, GPA_PART)
OPERATION_OF_PART = {STATUS_PART: UPDATE_STATUS, GPA_PART: UPDATE_GPA}
ROLE_NAMES = {SCREENER: "screener", REVIEWER: "reviewer"}

SENDING = "sending"
SKIPPED = "skipped"
PARTLY_ACCEPTED = "partly_accepted"

COMMENT_LIMIT = 2000

COMMENT_REQUIRED = "Write a comment before sending the screening verdict."
REVIEW_COMMENT_REQUIRED = "Write a comment before sending your review."
EMAIL_REQUIRED = (
    "Your login has no email address, so Oracle cannot be told who sent this. Sign in with your Oracle account."
)
OWN_VERDICT = "You sent this screening verdict, so another person has to review it."
VERDICT_WAITING = "A screening verdict is already waiting for review; a new one can be sent once it is reviewed."
SCREENER_PANEL_ONLY = (
    "This applicant is in Oracle's Oracle. Use the panel on the applicant's page: a screener sends the screening "
    "verdict (Suitable, Unsuitable or More information needed) with a comment, and another person reviews it."
)

DECISION_STATUS: Dict[str, Tuple[str, str]] = {
    "suitable": ("matching", "Matching"),
    "unsuitable": ("not_matching", "Not matching"),
    "correct personal data": ("review", "Matching pending documents"),
}

GPA_FIELDS = (
    "gpa",
    "gradCountry",
    "university",
    "graduationDate",
    "qualificationType",
    "qualificationCategory",
    "qualificationMajor",
)


class DecisionRefused(ValueError):
    pass


class NothingToReview(DecisionRefused):
    pass


class NotYourReview(DecisionRefused):
    pass


class NotScreenable(DecisionRefused):
    pass


class ApplicantBusy(RuntimeError):
    pass


def _norm(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def pick(value: Any, options: Sequence[Any]) -> Optional[str]:
    wanted = _norm(value)
    if not wanted:
        return None
    return next((option for option in options if option and _norm(option) == wanted), None)


def _positive_decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and number > 0 else None


def _date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _moment(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _when(row: Mapping[str, Any]) -> str:
    moment = _moment(row.get("created_at"))
    return mapping.kuwait_label(moment) if moment else "an earlier date"


def _comment(text: Optional[str]) -> Optional[str]:
    value = str(text or "").strip()
    if len(value) > COMMENT_LIMIT:
        raise DecisionRefused(f"The comment is longer than {COMMENT_LIMIT} characters")
    return value or None


@dataclass(frozen=True)
class GpaValues:
    gpa: Decimal
    grad_country: str
    university: str
    graduation_date: date
    qualification_type: str
    qualification_category: str
    qualification_major: str

    def record(
        self, person_id: int, *, comment: Optional[str] = None, reviewer_action: Optional[str] = None
    ) -> GpaRecord:
        return GpaRecord(
            person_id,
            self.gpa,
            self.grad_country,
            self.university,
            self.graduation_date,
            self.qualification_type,
            self.qualification_category,
            self.qualification_major,
            comment,
            reviewer_action,
        )


def gpa_values(data: Mapping[str, Any]) -> GpaValues:
    problems: List[str] = []
    gpa = _positive_decimal(data.get("gpa"))
    if gpa is None:
        problems.append("gpa must be a number above 0")
    graduated = _date(data.get("graduationDate"))
    if graduated is None:
        problems.append("graduationDate must be a date (YYYY-MM-DD)")
    texts: Dict[str, str] = {}
    for name in ("gradCountry", "university", "qualificationType", "qualificationCategory", "qualificationMajor"):
        value = data.get(name)
        if not str(value or "").strip():
            problems.append(f"{name} is required")
        texts[name] = str(value or "")
    if problems:
        raise DecisionRefused("; ".join(problems))
    return GpaValues(
        gpa,
        texts["gradCountry"],
        texts["university"],
        graduated,  # type: ignore[arg-type]
        texts["qualificationType"],
        texts["qualificationCategory"],
        texts["qualificationMajor"],
    )


def hr_keys(applicant: Mapping[str, Any]) -> Tuple[int, int, int]:
    if applicant.get("source") != "hr":
        raise DecisionRefused("Only applicants brought in from Oracle's Oracle can be sent to Oracle")
    keys = (applicant.get("hrAssignmentId"), applicant.get("hrVacancyId"), applicant.get("hrPersonId"))
    if not all(isinstance(k, int) and not isinstance(k, bool) and k > 0 for k in keys):
        raise DecisionRefused(
            "The applicant has no Oracle assignment, vacancy and person IDs; sync it from Oracle again"
        )
    return keys  # type: ignore[return-value]


def check_status(proposed: str, reason: Optional[str], lookups: Mapping[str, Any]) -> Tuple[str, Optional[str]]:
    statuses = [s for s in lookups.get("statuses") or [] if s]
    status = pick(proposed, statuses)
    if status is None:
        raise DecisionRefused(
            f"{proposed!r} is not one of Oracle's statuses ({', '.join(statuses) or 'the list is empty'})"
        )
    reasons = [r.get("english") for r in lookups.get("unsuitable_reasons") or [] if r.get("english")]
    if _norm(status) == "unsuitable":
        chosen = pick(reason, reasons)
        if chosen is None:
            raise DecisionRefused(
                "Unsuitable needs a reason from Oracle's list of unsuitable reasons (GET /hr/lookups)"
            )
        return status, chosen
    if str(reason or "").strip():
        raise DecisionRefused("A reason goes only with Unsuitable")
    return status, None


def check_gpa(values: GpaValues, lookups: Mapping[str, Any], *, today: date) -> GpaValues:
    problems: List[str] = []
    country = pick(values.grad_country, lookups.get("countries") or [])
    if country is None:
        problems.append(f"gradCountry {values.grad_country!r} is not in Oracle's country list")
    university: Optional[str] = None
    if country is not None:
        in_country = [
            u.get("university")
            for u in lookups.get("universities") or []
            if u.get("university") and _norm(u.get("country")) == _norm(country)
        ]
        university = pick(values.university, in_country)
        if university is None:
            problems.append(
                f"university {values.university!r} is not in Oracle's university list for {country}"
                if in_country
                else f"Oracle's university list has no university in {country}"
            )
    qualification_type = pick(values.qualification_type, lookups.get("qualification_types") or [])
    if qualification_type is None:
        problems.append(f"qualificationType {values.qualification_type!r} is not in Oracle's list")
    category = pick(values.qualification_category, lookups.get("qualification_categories") or [])
    if category is None:
        problems.append(f"qualificationCategory {values.qualification_category!r} is not in Oracle's list")
    major: Optional[str] = None
    if category is not None:
        in_category = [
            m.get("major")
            for m in lookups.get("qualification_majors") or []
            if m.get("major") and _norm(m.get("category")) == _norm(category)
        ]
        major = pick(values.qualification_major, in_category)
        if major is None:
            problems.append(f"qualificationMajor {values.qualification_major!r} is not in Oracle's list for {category}")
    if values.graduation_date > today:
        problems.append("graduationDate is in the future")
    if problems:
        raise DecisionRefused("; ".join(problems))
    return replace(
        values,
        grad_country=country,
        university=university,
        qualification_type=qualification_type,
        qualification_category=category,
        qualification_major=major,
    )


_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


def _read_gpa(text: Any) -> Optional[Decimal]:
    match = _NUMBER.search(str(text or ""))
    if not match:
        return None
    number = _positive_decimal(match.group(0).replace(",", "."))
    return number if number is not None and number <= 100 else None


def read_from_documents(applicant: Mapping[str, Any]) -> Dict[str, Any]:
    documents = applicant.get("extractedDocsData") or {}

    def rank(doc_id: str) -> int:
        low = doc_id.lower()
        return 0 if "transcript" in low else (1 if "certificate" in low else 2)

    found: Dict[str, Any] = {}
    for doc_id in sorted((str(k) for k in documents if not str(k).startswith("__")), key=rank):
        entry = documents.get(doc_id)
        fields = entry.get("extractedFields") if isinstance(entry, dict) else None
        if not isinstance(fields, dict):
            continue
        if "gpa" not in found:
            number = _read_gpa(fields.get("gpa"))
            if number is not None:
                found["gpa"] = number
        for name in ("institution", "specialization"):
            value = str(fields.get(name) or "").strip()
            if value and name not in found:
                found[name] = value
    return found


def gpa_draft(applicant: Mapping[str, Any], lookups: Mapping[str, Any]) -> Dict[str, Any]:
    oracle = ((applicant.get("hrState") or {}).get("gpa")) or {}
    values: Dict[str, Any] = {
        "gpa": oracle.get("gpa"),
        "gradCountry": oracle.get("country"),
        "university": oracle.get("university"),
        "graduationDate": str(oracle.get("graduationDate") or "")[:10] or None,
        "qualificationType": oracle.get("qualificationType"),
        "qualificationCategory": oracle.get("qualificationCategory"),
        "qualificationMajor": oracle.get("qualificationMajor"),
    }
    sources = {name: "oracle" for name, value in values.items() if value not in (None, "")}
    read = read_from_documents(applicant)
    if "gpa" in read:
        values["gpa"], sources["gpa"] = str(read["gpa"]), "documents"
    universities = [u for u in lookups.get("universities") or [] if u.get("university")]
    listed = pick(read.get("institution"), [u["university"] for u in universities])
    if listed:
        entry = next(u for u in universities if u["university"] == listed)
        values["university"], sources["university"] = listed, "documents"
        if entry.get("country"):
            values["gradCountry"], sources["gradCountry"] = entry["country"], "documents"
    majors = [m for m in lookups.get("qualification_majors") or [] if m.get("major")]
    listed = pick(read.get("specialization"), [m["major"] for m in majors])
    if listed:
        entry = next(m for m in majors if m["major"] == listed)
        values["qualificationMajor"], sources["qualificationMajor"] = listed, "documents"
        if entry.get("category"):
            values["qualificationCategory"], sources["qualificationCategory"] = entry["category"], "documents"
    return {
        "values": values,
        "sources": sources,
        "missing": [name for name in GPA_FIELDS if values.get(name) in (None, "")],
        "readFromDocuments": "documents" in sources.values(),
    }


@dataclass(frozen=True)
class Decision:
    proposed_status: str
    unsuitable_reason: Optional[str] = None
    comment: Optional[str] = None
    effective_date: Optional[date] = None
    gpa: Optional[GpaValues] = None
    send_gpa: Optional[bool] = None


@dataclass(frozen=True)
class Review:
    action: str
    comment: Optional[str] = None
    parts: Tuple[str, ...] = PARTS


@dataclass(frozen=True)
class PlannedCall:
    part: str
    operation: str
    flag: str
    record: WritebackRecord


@dataclass(frozen=True)
class Plan:
    role: str
    proposed_status: str
    reviewer_action: Optional[str]
    comment: Optional[str]
    calls: Tuple[PlannedCall, ...]
    skipped: Tuple[Tuple[str, str], ...]


def _ai_score(applicant: Mapping[str, Any]) -> Optional[float]:
    if applicant.get("aiMatchStatus") == mapping.NOT_EVALUATED:
        return None
    value = applicant.get("aiMatchPercent")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0 <= value <= 100 else None


def _waiting_from_app(history: Sequence[Mapping[str, Any]], operation: str) -> Optional[Mapping[str, Any]]:
    newest = next((r for r in history if r.get("operation") == operation and r.get("outcome") == ACCEPTED), None)
    return newest if newest is not None and newest.get("role") == SCREENER else None


def _check_records(calls: Sequence[PlannedCall]) -> None:
    problems = [f"{call.part}: {problem}" for call in calls for problem in record_problems(call.record, call.flag)]
    if problems:
        raise DecisionRefused("; ".join(problems))


def _decision_gpa(
    applicant: Mapping[str, Any],
    decision: Decision,
    lookups: Mapping[str, Any],
    history: Sequence[Mapping[str, Any]],
    today: date,
) -> Tuple[Optional[GpaValues], str]:
    if decision.send_gpa is False:
        return None, "Not asked for"
    if decision.gpa is not None:
        return check_gpa(decision.gpa, lookups, today=today), ""
    asked = decision.send_gpa is True
    if not asked:
        newest = next((r for r in history if r.get("operation") == UPDATE_GPA and r.get("outcome") == ACCEPTED), None)
        if newest is not None and newest.get("role") == SCREENER:
            return None, f"Oracle already has the GPA request sent on {_when(newest)}, waiting for the reviewer"
        if newest is not None and newest.get("reviewer_action") == CONFIRM:
            return None, f"The reviewer approved the GPA request on {_when(newest)}"
        gpa_state = (((applicant.get("hrState") or {}).get("gpaWorkflow")) or {}).get("status")
        if _norm(gpa_state) == "pending":
            return None, "Oracle already has a GPA request for this applicant waiting for the reviewer"
    draft = gpa_draft(applicant, lookups)
    if not asked and not draft["readFromDocuments"]:
        return None, "No GPA has been read from the applicant's documents yet"
    if draft["missing"]:
        problem = f"The GPA details are incomplete ({', '.join(draft['missing'])} missing)"
        if asked:
            raise DecisionRefused(problem)
        return None, problem
    try:
        return check_gpa(gpa_values(draft["values"]), lookups, today=today), ""
    except DecisionRefused as exc:
        if asked:
            raise
        return None, f"The GPA details do not match Oracle's lists: {exc}"


def plan_decision(
    applicant: Mapping[str, Any],
    decision: Decision,
    lookups: Mapping[str, Any],
    history: Sequence[Mapping[str, Any]],
    *,
    today: date,
) -> Plan:
    assignment_id, vacancy_id, person_id = hr_keys(applicant)
    state = mapping.review_state(applicant) or {}
    if state.get("stage") == mapping.STAGE_REVIEW:
        raise NotScreenable(VERDICT_WAITING)
    if state and not state.get("canScreen"):
        raise NotScreenable(
            f"Screening is finished for this applicant: their status in Oracle is {state.get('outcome') or 'past screening'}."
        )
    status, reason = check_status(decision.proposed_status, decision.unsuitable_reason, lookups)
    comment = _comment(decision.comment)
    record = StatusRecord(
        assignment_id, vacancy_id, status, decision.effective_date or today, comment, reason, None, _ai_score(applicant)
    )
    calls = [PlannedCall(STATUS_PART, UPDATE_STATUS, SCREENER, record)]
    skipped: List[Tuple[str, str]] = []
    gpa, why_not = _decision_gpa(applicant, decision, lookups, history, today)
    if gpa is not None:
        calls.append(PlannedCall(GPA_PART, UPDATE_GPA, SCREENER, gpa.record(person_id, comment=comment)))
    else:
        skipped.append((GPA_PART, why_not))
    _check_records(calls)
    return Plan(SCREENER, status, None, comment, tuple(calls), tuple(skipped))


def _status_to_review(
    applicant: Mapping[str, Any],
    history: Sequence[Mapping[str, Any]],
    assignment_id: int,
    vacancy_id: int,
    action: str,
    comment: Optional[str],
    today: date,
) -> Tuple[Optional[StatusRecord], str]:
    row = _waiting_from_app(history, UPDATE_STATUS)
    if row is not None:
        sent = row.get("record_json") or {}
        return StatusRecord(
            assignment_id,
            vacancy_id,
            str(sent.get("proposedStatus") or ""),
            _date(sent.get("effectiveDate")) or today,
            comment,
            sent.get("unsuitableReason"),
            action,
            None,
        ), ""
    workflow = ((applicant.get("hrState") or {}).get("workflow")) or {}
    if (
        _norm(workflow.get("status")) == "pending"
        and workflow.get("current", True)
        and _norm(workflow.get("processType")) == "update status"
        and workflow.get("proposedValue")
    ):
        proposed = str(workflow["proposedValue"])
        reason = workflow.get("reason") if _norm(proposed) == "unsuitable" else None
        return StatusRecord(assignment_id, vacancy_id, proposed, today, comment, reason, action, None), ""
    return None, "No status request is waiting for the reviewer"


NO_GPA_WAITING = "No GPA request is waiting for the reviewer"


def _gpa_to_review(
    applicant: Mapping[str, Any],
    history: Sequence[Mapping[str, Any]],
    person_id: int,
    action: str,
    comment: Optional[str],
) -> Tuple[Optional[GpaRecord], str]:
    row = _waiting_from_app(history, UPDATE_GPA)
    if row is not None:
        return gpa_values(row.get("record_json") or {}).record(person_id, comment=comment, reviewer_action=action), ""
    gpa_state = (((applicant.get("hrState") or {}).get("gpaWorkflow")) or {}).get("status")
    if _norm(gpa_state) == "pending":
        return (
            None,
            "Oracle's GPA request for this applicant was not sent from this app, so its details are not known here; review it in Oracle",
        )
    return None, NO_GPA_WAITING


def screener_of_waiting(applicant: Mapping[str, Any], history: Sequence[Mapping[str, Any]]) -> Optional[str]:
    row = _waiting_from_app(history, UPDATE_STATUS)
    if row is not None:
        return row.get("requested_by") or row.get("screener_id")
    return (mapping.review_state(applicant) or {}).get("screenedBy")


def _nothing_waiting(state: Mapping[str, Any]) -> str:
    by = (state.get("review") or {}).get("by")
    who = f" by {by}" if by else ""
    if state.get("stage") == mapping.STAGE_SENT_BACK:
        return f"This screening verdict was already sent back to screening{who}."
    if state.get("stage") == mapping.STAGE_DONE and state.get("review"):
        return f"This screening verdict was already approved{who}."
    return "No screening verdict is waiting for review."


def plan_review(
    applicant: Mapping[str, Any],
    review: Review,
    history: Sequence[Mapping[str, Any]],
    *,
    today: date,
    reviewer: Optional[str] = None,
) -> Plan:
    assignment_id, vacancy_id, person_id = hr_keys(applicant)
    if review.action not in REVIEWER_ACTIONS:
        raise DecisionRefused("The review action must be A (approve) or SB (send back to screening)")
    state = mapping.review_state(applicant)
    if state is not None and state.get("stage") != mapping.STAGE_REVIEW:
        raise NothingToReview(_nothing_waiting(state))
    if reviewer is not None and mapping.same_person(reviewer, screener_of_waiting(applicant, history)):
        raise NotYourReview(OWN_VERDICT)
    parts = tuple(dict.fromkeys(review.parts or PARTS))
    if not parts or any(part not in PARTS for part in parts):
        raise DecisionRefused(f"parts must be taken from: {', '.join(PARTS)}")
    comment = _comment(review.comment)
    calls: List[PlannedCall] = []
    skipped: List[Tuple[str, str]] = []
    proposed = ""
    if STATUS_PART in parts:
        status_record, why_not = _status_to_review(
            applicant, history, assignment_id, vacancy_id, review.action, comment, today
        )
        if status_record is not None:
            calls.append(PlannedCall(STATUS_PART, UPDATE_STATUS, REVIEWER, status_record))
            proposed = status_record.proposed_status
        else:
            skipped.append((STATUS_PART, why_not))
    if GPA_PART in parts:
        gpa_record, why_not = _gpa_to_review(applicant, history, person_id, review.action, comment)
        if gpa_record is not None:
            calls.append(PlannedCall(GPA_PART, UPDATE_GPA, REVIEWER, gpa_record))
        elif why_not != NO_GPA_WAITING or not calls:
            skipped.append((GPA_PART, why_not))
    if not calls:
        raise NothingToReview("; ".join(why for _, why in skipped))
    _check_records(calls)
    return Plan(REVIEWER, proposed, review.action, comment, tuple(calls), tuple(skipped))


def preview(plan: Plan, settings: HrSettings, oracle_user: Optional[str] = None) -> Dict[str, Any]:
    sender = (oracle_user or "").strip() or "(your email)"
    return {
        "role": ROLE_NAMES[plan.role],
        "proposedStatus": plan.proposed_status or None,
        "reviewerAction": plan.reviewer_action,
        "oracleUser": oracle_user or None,
        "requests": [
            {"part": call.part, **hr.preview_request(settings, call.operation, sender, call.flag, [call.record])}
            for call in plan.calls
        ],
        "skipped": [{"part": part, "reason": why} for part, why in plan.skipped],
        "sendingEnabled": settings.writeback_ready,
    }


@dataclass(frozen=True)
class PartResult:
    part: str
    outcome: str
    message: Optional[str] = None
    request_id: Optional[str] = None


def _already_waiting(message: Optional[str]) -> bool:
    text = _norm(message)
    return "currently pending" in text or "already exists" in text


def _status_badge(plan: Plan, result: PartResult) -> Tuple[str, str, str]:
    status, message = plan.proposed_status, result.message or "no reason given"
    if plan.role == SCREENER:
        if result.outcome == ACCEPTED:
            return "Pending", "Sent to Oracle", f"Screening verdict {status} sent to Oracle; waiting for review."
        if result.outcome == REFUSED and _already_waiting(message):
            return (
                "Pending",
                "Already in Oracle",
                f"Oracle already has a request for this applicant waiting for the reviewer, so this one was not added ({message}).",
            )
        if result.outcome == REFUSED:
            return "Failed", "Not accepted by Oracle", f"Oracle did not accept the screening verdict: {message}"
        if result.outcome == UNKNOWN:
            return (
                "Failed",
                "No answer from Oracle",
                f"No clear answer from Oracle ({message}). The next sync shows whether it arrived. Sending it again "
                "is safe: Oracle refuses a second request while one is waiting.",
            )
        return "Failed", "Not sent", f"Not sent to Oracle: {message}"
    if result.outcome == ACCEPTED and plan.reviewer_action == CONFIRM:
        return "Synced", "Approved in Oracle", f"The reviewer approved the screening verdict; Oracle now has {status}."
    if result.outcome == ACCEPTED:
        return (
            "Failed",
            "Sent back to screening",
            "The reviewer sent the screening verdict back to screening"
            + (f": {plan.comment}" if plan.comment else "."),
        )
    if result.outcome == REFUSED:
        return "Failed", "Not accepted by Oracle", f"Oracle did not accept the review: {message}"
    if result.outcome == UNKNOWN:
        return (
            "Failed",
            "No answer from Oracle",
            f"No clear answer from Oracle ({message}). The next sync shows whether the review arrived.",
        )
    return "Failed", "Not sent", f"Not sent to Oracle: {message}"


def _gpa_effect(plan: Plan, result: PartResult) -> Tuple[bool, str, str]:
    message = result.message or "no reason given"
    if result.outcome == ACCEPTED:
        if plan.role == SCREENER:
            return False, "Sent to Oracle", "The GPA details went with it."
        if plan.reviewer_action == CONFIRM:
            return False, "Approved in Oracle", "The reviewer approved the GPA request."
        return True, "Sent back to screening", "The reviewer sent the GPA request back to screening."
    if result.outcome == REFUSED:
        return True, "Not accepted by Oracle", f"Oracle did not accept the GPA request: {message}"
    if result.outcome == UNKNOWN:
        return True, "No answer from Oracle", f"No clear answer from Oracle for the GPA request ({message})."
    return True, "Not sent", f"The GPA request was not sent: {message}"


def outcome_badge(plan: Plan, results: Mapping[str, PartResult]) -> Tuple[Optional[str], str, str]:
    status = results.get(STATUS_PART)
    gpa = results.get(GPA_PART)
    badge: Optional[str] = None
    verb, notes = "", []
    if status is not None and status.outcome != SKIPPED:
        badge, verb, note = _status_badge(plan, status)
        notes.append(note)
    if gpa is not None and gpa.outcome != SKIPPED:
        attention, gpa_verb, note = _gpa_effect(plan, gpa)
        notes.append(note)
        verb = verb or gpa_verb
        if attention:
            badge = "Failed"
    return badge, verb, " ".join(notes)


def ai_verdict(applicant: Mapping[str, Any], previous: Mapping[str, Any]) -> Dict[str, Any]:
    fields = {"status": applicant.get("status"), "aiMatchStatus": applicant.get("aiMatchStatus")}
    kept = previous.get("aiVerdict")
    decided = DECISION_STATUS.get(_norm((previous.get("decision") or {}).get("proposedStatus")))
    if kept and decided and (fields["status"], fields["aiMatchStatus"]) == decided:
        return dict(kept)
    return fields


def overall_outcome(results: Mapping[str, PartResult]) -> str:
    sent = [r for r in results.values() if r.outcome != SKIPPED]
    if not sent:
        return SKIPPED
    if all(r.outcome == ACCEPTED for r in sent):
        return ACCEPTED
    main = results.get(STATUS_PART)
    main = main if main is not None and main.outcome != SKIPPED else sent[0]
    return PARTLY_ACCEPTED if main.outcome == ACCEPTED else main.outcome


PlanBuilder = Callable[[Dict[str, Any], List[Dict[str, Any]]], Plan]


async def submit(
    job_id: str,
    applicant_id: str,
    owner_user_id: str,
    build_plan: PlanBuilder,
    *,
    settings: HrSettings,
    client: Any,
    store: Any,
    requested_by: Optional[str],
    oracle_user: Optional[str] = None,
    now: Optional[Callable[[], datetime]] = None,
) -> Dict[str, Any]:
    clock = now or (lambda: datetime.now(timezone.utc))
    sender = (oracle_user or "").strip()
    if not sender:
        raise DecisionRefused(EMAIL_REQUIRED)
    if not await store.claim_applicant(job_id, applicant_id):
        raise ApplicantBusy("Another request for this applicant is being sent to Oracle; try again in a minute")
    try:
        applicant = await store.get_applicant(job_id, applicant_id, owner_user_id)
        if applicant is None:
            raise LookupError("Applicant not found")
        history = await store.request_history(applicant_id)
        plan = build_plan(applicant, history)
        assignment_id, vacancy_id, person_id = hr_keys(applicant)
        action_id = f"act-{uuid4().hex[:12]}"
        results: Dict[str, PartResult] = {part: PartResult(part, SKIPPED, why) for part, why in plan.skipped}
        for call in plan.calls:
            status = results.get(STATUS_PART)
            if call.part == GPA_PART and plan.role == SCREENER and status is not None and status.outcome != ACCEPTED:
                results[GPA_PART] = PartResult(
                    GPA_PART, SKIPPED, "Not sent, because Oracle did not accept the status request"
                )
                continue
            request_id = await store.record_sending(
                action_id=action_id,
                job_id=job_id,
                applicant_id=applicant_id,
                part=call.part,
                operation=call.operation,
                role=call.flag,
                reviewer_action=call.record.reviewer_action,
                screener_id=sender,
                assignment_id=assignment_id,
                vacancy_id=vacancy_id,
                person_id=person_id,
                proposed_status=getattr(call.record, "proposed_status", None),
                record=call.record.to_json(),
                requested_by=requested_by,
            )
            try:
                if call.operation == UPDATE_STATUS:
                    answer = await client.update_status(sender, call.flag, [call.record])  # type: ignore[list-item]
                else:
                    answer = await client.update_gpa(sender, call.flag, [call.record])  # type: ignore[list-item]
            except WritebackValidationError as exc:
                await store.record_answer(request_id, outcome=NOT_SENT, message=str(exc))
                raise DecisionRefused(str(exc)) from exc
            record_result = answer.result_for(call.record.key) or RecordResult(
                call.record.key, UNKNOWN, answer.message or "Oracle's answer did not mention this applicant"
            )
            message = record_result.message or (answer.message if record_result.outcome != ACCEPTED else None)
            await store.record_answer(
                request_id,
                outcome=record_result.outcome,
                call_outcome=answer.outcome,
                message=message,
                error_code=answer.error_code,
                http_status=answer.http_status,
                elapsed_ms=answer.elapsed_ms,
                reply_excerpt=answer.reply_excerpt,
            )
            results[call.part] = PartResult(call.part, record_result.outcome, message, request_id)

        badge, verb, note = outcome_badge(plan, results)
        at = clock()
        status = results.get(STATUS_PART)
        new_decision = plan.role == SCREENER and status is not None and status.outcome == ACCEPTED
        sent_back = (
            plan.role == REVIEWER
            and plan.reviewer_action == SEND_BACK
            and status is not None
            and status.outcome == ACCEPTED
        )
        previous = applicant.get("hrRequest") or {}
        verdict = ai_verdict(applicant, previous) if (new_decision or sent_back) else previous.get("aiVerdict")
        reviewed = plan.role == REVIEWER and status is not None and status.outcome == ACCEPTED
        step = {"at": at.isoformat(), "by": requested_by, "comment": plan.comment}
        state = {
            "actionId": action_id,
            "role": ROLE_NAMES[plan.role],
            "proposedStatus": plan.proposed_status or None,
            "reviewerAction": plan.reviewer_action,
            "comment": plan.comment,
            "outcome": overall_outcome(results),
            "parts": {
                part: {"outcome": r.outcome, "message": r.message, "requestId": r.request_id}
                for part, r in results.items()
            },
            "badge": badge,
            "note": note,
            "at": at.isoformat(),
            "by": requested_by,
            "oracleBase": mapping.oracle_fingerprint(applicant.get("hrState") or {}),
            "decision": (
                {"proposedStatus": plan.proposed_status, **step}
                if new_decision
                else None
                if sent_back
                else previous.get("decision")
            ),
            "sentBack": (
                {
                    "proposedStatus": (previous.get("decision") or {}).get("proposedStatus") or plan.proposed_status,
                    **step,
                    "screening": previous.get("decision"),
                }
                if sent_back
                else None
                if new_decision
                else previous.get("sentBack")
            ),
            "review": (
                {"action": plan.reviewer_action, "proposedStatus": plan.proposed_status, **step}
                if reviewed
                else None
                if new_decision
                else previous.get("review")
            ),
            "aiVerdict": verdict,
        }
        status_fields: Optional[Tuple[str, str]] = None
        if sent_back and verdict and verdict.get("status") and verdict.get("aiMatchStatus"):
            status_fields = (verdict["status"], verdict["aiMatchStatus"])
        updated = await store.save_request_state(
            job_id,
            applicant_id,
            badge=badge,
            time_label=f"{verb} · {mapping.kuwait_label(at)}" if badge else None,
            state=state,
            status_fields=status_fields,
        )
        logger.info(
            "hr.decision applicant=%s role=%s outcome=%s parts=%s",
            applicant_id,
            state["role"],
            state["outcome"],
            {p: r.outcome for p, r in results.items()},
        )
        return {
            "applicant": updated,
            "actionId": action_id,
            "outcome": state["outcome"],
            "badge": (updated or {}).get("oracleSyncStatus"),
            "note": note,
            "parts": [
                {
                    "part": part,
                    "operation": OPERATION_OF_PART[part],
                    "outcome": r.outcome,
                    "message": r.message,
                    "requestId": r.request_id,
                }
                for part, r in results.items()
            ],
        }
    finally:
        await store.release_applicant(job_id, applicant_id)


def history_entry(row: Mapping[str, Any], *, now: datetime, stale_after_seconds: int) -> Dict[str, Any]:
    outcome, message = row.get("outcome"), row.get("message")
    started = _moment(row.get("created_at"))
    if outcome == SENDING and started is not None and (now - started).total_seconds() > stale_after_seconds:
        outcome, message = UNKNOWN, "The app stopped before Oracle's answer was recorded"
    answered = _moment(row.get("answered_at"))
    return {
        "id": row.get("id"),
        "actionId": row.get("action_id"),
        "part": row.get("part"),
        "operation": row.get("operation"),
        "role": ROLE_NAMES.get(row.get("role") or "", row.get("role")),
        "reviewerAction": row.get("reviewer_action"),
        "proposedStatus": row.get("proposed_status"),
        "outcome": outcome,
        "message": message,
        "httpStatus": row.get("http_status"),
        "elapsedMs": row.get("elapsed_ms"),
        "oracleUser": row.get("screener_id"),
        "requestedBy": row.get("requested_by"),
        "createdAt": started.isoformat() if started else None,
        "answeredAt": answered.isoformat() if answered else None,
        "record": row.get("record_json"),
        "reply": row.get("reply_excerpt"),
    }
