from __future__ import annotations

import asyncio
import json
import re
import sys
from collections import Counter
from typing import Any, Awaitable, Dict, List, Optional, Sequence, Tuple, TypeVar
from urllib.parse import quote

from talentdesk.application.assistant.applicant_chat import (
    APPLICANT_STATUS,
    IDENTITY_CHECK,
    NEEDS_REVIEW,
    NOT_MET,
    ApplicantChatAdapter,
    _requirement_label,
    _short,
    _verdict,
    requirement_status,
    screening_status,
)
from talentdesk.application.assistant.chat import AgentChatAdapter, TargetSpec
from talentdesk.application.errors import InvalidRequest, NotFound
from talentdesk.application.local_hiring import team
from talentdesk.application.ports.persistence import database
from talentdesk.config import OWNER_ID
from talentdesk.domain.local_hiring.mapping import same_person
from talentdesk.domain.local_hiring.team import sees_candidate

T = TypeVar("T")

ALL = "all"
BUDGET_CHARS = 300_000
TEXT_CHARS = 400
SUMMARY_CHARS = 600

LABEL_WORDS = {
    "civilId": "Civil ID",
    "dob": "Date of birth",
    "gpa": "GPA",
    "nameAr": "Name (Arabic)",
    "nameEn": "Name (English)",
    "oracleId": "Oracle number",
    "cv": "CV",
    "id": "ID",
}
CV_FIELD_CHECKS = {
    "ok": "Extracted",
    "missing": "Not found in the CV",
    "review": "Needs review",
    "warn": "Needs review",
}
HOME_ROWS_SHOWN = 3

NOTHING_CHANGES = "Nothing on this page can be changed from the chat."


def _run(call: Awaitable[T]) -> T:
    loop = asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
    try:
        return loop.run_until_complete(call)
    finally:
        loop.close()


def _clean(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in entry.items() if value not in (None, "", [], {})}


def _label(key: Any) -> str:
    last = str(key or "").rsplit(".", 1)[-1]
    if last in LABEL_WORDS:
        return LABEL_WORDS[last]
    words = re.sub(r"(?<!^)(?=[A-Z])", " ", last).replace("_", " ").replace("-", " ").strip()
    return (words[:1].upper() + words[1:].lower()) if words else "Field"


def _percent(value: Any) -> Any:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:g}%"
    return value


def _of(done: Any, total: Any) -> Optional[str]:
    if done is None and total is None:
        return None
    return f"{done if done is not None else 0} of {total if total is not None else 0}"


def _within(rows: Sequence[Dict[str, Any]], budget: int) -> Tuple[List[Dict[str, Any]], int]:
    shown, used = [], 0
    for row in rows:
        size = len(json.dumps(row, ensure_ascii=False, default=str))
        if used + size > budget:
            break
        shown.append(row)
        used += size
    return shown, len(rows) - len(shown)


def _listed(name: str, rows: Sequence[Dict[str, Any]], budget: int = BUDGET_CHARS) -> Dict[str, Any]:
    shown, hidden = _within(rows, budget)
    facts: Dict[str, Any] = {name: shown, f"{name} listed": len(rows)}
    if hidden:
        facts[f"{name} not shown here (too many to read)"] = hidden
    return facts


def batch_row(batch: Dict[str, Any]) -> Dict[str, Any]:
    cvs = batch.get("cvs")
    return _clean(
        {
            "Batch Name": batch.get("batchName"),
            "Batch code": batch.get("batchCode"),
            "Position": batch.get("position"),
            "Department": batch.get("department"),
            "Specialization": batch.get("specialization"),
            "Employment type": batch.get("employmentType"),
            "Location": batch.get("location"),
            "CVs": cvs if cvs is not None else len(batch.get("cvsList") or []),
            "Status": batch.get("status"),
            "Success Rate": _percent(batch.get("successRate")),
            "Avg Confidence": _percent(batch.get("avgConfidence")),
            "Created": batch.get("createdAt"),
            "Created by": batch.get("createdBy"),
            "Made from": (
                f"the workbook {batch.get('workbookName')}"
                if batch.get("workbookName")
                else "CV files"
                if batch.get("source") == "files"
                else None
            ),
            "Positions": ", ".join(batch.get("positionNames") or []) or None,
            "Still being read": batch.get("processing") or None,
            "Rows without a CV": batch.get("noCv") or None,
        }
    )


def cv_row(cv: Dict[str, Any]) -> Dict[str, Any]:
    found, interviews = cv.get("foundCount"), cv.get("interviewsCount")
    history = None
    if found is not None or interviews is not None:
        history = f"Found {found or 0}x · {interviews or 0} interviews"
    return _clean(
        {
            "CV Name": cv.get("cvName"),
            "Candidate": cv.get("candidate"),
            "Status": cv.get("status"),
            "Confidence": _percent(cv.get("confidence")),
            "Extracted Fields": _of(cv.get("extractedFields"), cv.get("totalFields")),
            "History": history,
            "Title": cv.get("title"),
            "Experience (years)": cv.get("experienceYears"),
            "Skills": _short(cv.get("skills"), TEXT_CHARS) or None,
        }
    )


REQUIREMENT_WORDS = {
    "met": "Meets the minimums",
    "notMet": "Does not meet the minimums",
    "check": "To check",
    "notEvaluated": "Not evaluated (the position gives no minimums)",
}


def _row_words(number: Any) -> Any:
    if not number:
        return number
    from talentdesk.domain.workbook import row_label, split_row_number

    return number if not split_row_number(number)[0] else row_label(number)


def candidate_row(
    cv: Dict[str, Any], columns: Sequence[Dict[str, Any]], positions: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    given, filled = cv.get("rowValues") or {}, cv.get("values") or {}
    row: Dict[str, Any] = {}
    for column in columns:
        key = column.get("key")
        if column.get("role") in ("cv", "number") or not key:
            continue
        value = given.get(key) or filled.get(key)
        if value:
            row[column.get("header") or _label(key)] = _short(value, TEXT_CHARS)
    position = positions.get(cv.get("positionId") or "") or {}
    return _clean(
        {
            "Candidate": cv.get("candidate"),
            "Row in the workbook": _row_words(cv.get("rowNumber")),
            "Position": position.get("designation"),
            "Status": cv.get("status"),
            **row,
            "Requirement check": REQUIREMENT_WORDS.get(cv.get("requirement") or ""),
            "Remarks": _short(cv.get("remarks"), TEXT_CHARS) or None,
            "Why it failed": cv.get("error") or None,
            "CV files": ", ".join(f.get("name") or "" for f in cv.get("sourceFiles") or []) or None,
        }
    )


def batches_facts(batches: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    rows = [batch_row(b) for b in batches]
    facts = _listed("Batches", rows)
    facts["Batches that need review"] = sum(1 for b in batches if b.get("status") == "Needs Review")
    return facts


def batch_facts(batch: Dict[str, Any]) -> Dict[str, Any]:
    cvs = batch.get("cvsList") or []
    facts: Dict[str, Any] = {"Batch": batch_row(batch)}
    if batch.get("source"):
        positions = {p["id"]: p for p in batch.get("positions") or []}
        facts["Positions"] = [
            _clean(
                {
                    "Designation": p.get("designation"),
                    "Code": p.get("code"),
                    "Section": p.get("section"),
                    "Minimum degree": p.get("minDegree"),
                    "Minimum experience": p.get("minExperience"),
                    "Candidates": (p.get("counts") or {}).get("total"),
                    "Meet the minimums": (p.get("counts") or {}).get("met"),
                    "Do not meet them": (p.get("counts") or {}).get("notMet"),
                    "To check": (p.get("counts") or {}).get("check"),
                }
            )
            for p in positions.values()
        ]
        facts.update(_listed("Candidates", [candidate_row(c, batch.get("columns") or [], positions) for c in cvs]))
        facts["Candidates by status"] = dict(Counter(str(c.get("status") or "Unknown") for c in cvs)) or None
        return _clean(facts)
    facts.update(_listed("CVs", [cv_row(c) for c in cvs]))
    facts["CVs by status"] = dict(Counter(str(c.get("status") or "Unknown") for c in cvs)) or None
    return _clean(facts)


def cv_review_facts(batch: Optional[Dict[str, Any]], cv: Dict[str, Any]) -> Dict[str, Any]:
    sections = []
    for section in cv.get("sections") or []:
        fields = []
        for field in section.get("fields") or []:
            check = CV_FIELD_CHECKS.get(str(field.get("status") or "").lower(), field.get("status"))
            fields.append(
                _clean(
                    {
                        "Field": field.get("label") or _label(field.get("labelKey") or field.get("key")),
                        "Value": _short(field.get("value"), TEXT_CHARS) or None,
                        "Check": check,
                        "Note": _short(field.get("note"), TEXT_CHARS) or None,
                    }
                )
            )
        sections.append(
            _clean(
                {
                    "Section": section.get("title") or _label(section.get("titleKey") or section.get("id")),
                    "Fields": fields,
                }
            )
        )
    facts = {
        "CV": cv_row(cv),
        "Batch": _clean({"Batch Name": (batch or {}).get("batchName"), "Position": (batch or {}).get("position")}),
        "Extracted profile": sections,
    }
    if cv.get("general"):
        position, check, exp = cv.get("position") or {}, cv.get("check") or {}, cv.get("experience") or {}
        facts["Position"] = _clean(
            {
                "Designation": position.get("designation"),
                "Code": position.get("code"),
                "Minimum degree": position.get("minDegree"),
                "Minimum experience": position.get("minExperience"),
            }
        )
        facts["Requirement check"] = _clean(
            {
                "Overall": REQUIREMENT_WORDS.get(check.get("overall") or ""),
                "Degree": _clean(
                    {
                        "Verdict": (check.get("degree") or {}).get("verdict"),
                        "Why": (check.get("degree") or {}).get("reason"),
                    }
                ),
                "Experience": _clean(
                    {
                        "Verdict": (check.get("experience") or {}).get("verdict"),
                        "Why": (check.get("experience") or {}).get("reason"),
                    }
                ),
            }
        )
        facts["Total experience as counted"] = _clean(
            {
                "Total": exp.get("text"),
                "Counted from": exp.get("floor"),
                "Notes": exp.get("notes") or None,
                "Jobs": [
                    _clean(
                        {
                            "Employer": p.get("employer"),
                            "From": p.get("start"),
                            "To": p.get("end"),
                            "Left out": p.get("excluded"),
                        }
                    )
                    for p in exp.get("periods") or []
                ]
                or None,
            }
        )
        facts["Why it failed"] = cv.get("error") or None
    return _clean(facts)


def _applicant_status(app: Dict[str, Any]) -> Optional[str]:
    return APPLICANT_STATUS.get(str(app.get("status"))) or app.get("aiMatchStatus")


def _from_hr(item: Dict[str, Any]) -> bool:
    return item.get("source") == "hr"


def applicant_row(app: Dict[str, Any]) -> Dict[str, Any]:
    posting = [r for r in app.get("requirements") or [] if r.get("id") != IDENTITY_CHECK]
    attachments = None
    if app.get("totalAttachments") is not None:
        attachments = (
            f"{_of(app.get('attachedCount'), app.get('totalAttachments'))} attached: {app.get('intactCount') or 0} "
            f"intact, {app.get('reviewCount') or 0} need a check, {app.get('missingCount') or 0} missing"
        )
    percent = app.get("aiMatchPercent")
    match = _applicant_status(app)
    evaluated = match != "Not evaluated" and percent is not None
    return _clean(
        {
            "Applicant": app.get("name"),
            "Civil ID": app.get("civilId"),
            "Specialization": app.get("specialization"),
            "Institution": app.get("institution"),
            "GPA": app.get("gpa"),
            "Applied": app.get("appliedAt"),
            "Documents": attachments,
            "AI match": f"{match} · {percent}%" if evaluated else match,
            "Status": screening_status(app),
            "Requirements not met": [_requirement_label(r) for r in posting if requirement_status(r) == NOT_MET],
            "Requirements that need review": [
                _requirement_label(r) for r in posting if requirement_status(r) == NEEDS_REVIEW
            ],
            "AI summary (on the applicant's page)": _short(app.get("aiSummaryText"), SUMMARY_CHARS) or None,
            "From (not shown on the page)": "Oracle's Oracle, brought in by the sync" if _from_hr(app) else None,
        }
    )


JOB_APPLICANTS_READ = 300
"""Applicants of one job its page's chat reads, in the page's order (the counts cover them all)."""


def _job_total(job: Dict[str, Any]) -> int:
    stats = job.get("applicantStats")
    return int(stats.get("total") or 0) if stats else len(job.get("applicants") or [])


def _job_by_status(job: Dict[str, Any]) -> Optional[Dict[str, int]]:
    stats = job.get("applicantStats")
    if stats:
        counts = {
            APPLICANT_STATUS["matching"]: int(stats.get("matching") or 0),
            APPLICANT_STATUS["review"]: int(stats.get("review") or 0),
            APPLICANT_STATUS["not_matching"]: int(stats.get("notMatching") or 0),
        }
        return {k: v for k, v in counts.items() if v} or None
    apps = job.get("applicants") or []
    return dict(Counter(str(_applicant_status(a) or "Unknown") for a in apps)) or None


def advert_key(job: Dict[str, Any]) -> str:
    if job.get("hrAdvertId") is not None:
        return str(job["hrAdvertId"])
    if (job.get("source") or "local") == "hr":
        return "hr-none"
    return "local-" + quote((job.get("campaignTitle") or "").strip().lower() or "untitled", safe="-_.!~*'()")


def _advert_name(job: Dict[str, Any]) -> Optional[str]:
    name = (job.get("campaignTitle") or "").strip()
    number = job.get("hrAdvertId")
    if number is not None:
        return f"{name} (Oracle advert {number})" if name else f"Oracle advert {number}"
    return name or None


def _stat(jobs: Sequence[Dict[str, Any]], key: str) -> int:
    return sum(int((j.get("applicantStats") or {}).get(key) or 0) for j in jobs)


def advert_row(jobs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    first = jobs[0]
    opens = sorted(j["opensOn"] for j in jobs if j.get("opensOn"))
    closes = sorted(j["closesOn"] for j in jobs if j.get("closesOn"))
    known = [j.get("open") for j in jobs if j.get("open") is not None]
    if opens and closes:
        period = f"{opens[0]} to {closes[-1]}"
    elif closes:
        period = f"until {closes[-1]}"
    else:
        periods = {j.get("applicationPeriod") for j in jobs if j.get("applicationPeriod")}
        period = periods.pop() if len(periods) == 1 else None
    return _clean(
        {
            "Advert": _advert_name(first),
            "From (not shown on the page)": (
                "Oracle's Oracle" if _from_hr(first) else "made in this app from an uploaded job announcement"
            ),
            "Jobs": len(jobs),
            "Applicants": sum(_job_total(j) for j in jobs),
            "Waiting for screening": _stat(jobs, "toScreen") or None,
            "Waiting for review": _stat(jobs, "waitingReview") or None,
            "Sent back": _stat(jobs, "sentBack") or None,
            "Application period": period,
            "Jobs open for applications": f"{sum(1 for o in known if o)} of {len(jobs)}" if known else None,
        }
    )


def adverts_of(jobs: Sequence[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for job in jobs:
        groups.setdefault(advert_key(job), []).append(job)
    return list(groups.values())


def job_row(job: Dict[str, Any]) -> Dict[str, Any]:
    return _clean(
        {
            "Job": job.get("subtitle"),
            "Advert": _advert_name(job),
            "Department": job.get("department"),
            "Reference": job.get("referenceCode"),
            "Company": job.get("companyName"),
            "Application period": job.get("applicationPeriod"),
            "Applicants": _job_total(job),
            "Applicants by AI match": _job_by_status(job),
            "Waiting for screening": (job.get("applicantStats") or {}).get("toScreen") or None,
            "Waiting for review": (job.get("applicantStats") or {}).get("waitingReview") or None,
            "Status": (
                ("Open" if job["open"] else "Closed")
                if _from_hr(job) and job.get("open") is not None
                else job.get("status")
            ),
            "Created": job.get("createdAt"),
            "From (not shown on the page)": (
                f"Oracle's Oracle (vacancy {job.get('hrVacancyId')})" if _from_hr(job) else None
            ),
        }
    )


def jobs_facts(jobs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    facts = _listed("Adverts", [advert_row(group) for group in adverts_of(jobs)], BUDGET_CHARS // 4)
    facts.update(_listed("Job posts", [job_row(j) for j in jobs], BUDGET_CHARS - BUDGET_CHARS // 4))
    return facts


def advert_facts(jobs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    facts: Dict[str, Any] = {"Advert": advert_row(jobs)}
    facts.update(_listed("Job posts", [job_row(j) for j in jobs]))
    return facts


def job_facts(job: Dict[str, Any]) -> Dict[str, Any]:
    documents = [
        d.get("title") or d.get("name") or _label(d.get("titleKey") or d.get("id"))
        for d in job.get("requiredDocuments") or []
        if isinstance(d, dict)
    ]
    post = _clean(
        {
            "Title": job.get("subtitle"),
            "Campaign": job.get("campaignTitle"),
            "Reference": job.get("referenceCode"),
            "Company": job.get("companyName"),
            "Application period": job.get("applicationPeriod"),
            "Status": job.get("status"),
            "Created": job.get("createdAt"),
            "Requirement tags": job.get("requirementTags") or None,
            "Requirements": [
                _short(r.get("label") or r.get("rule"), TEXT_CHARS)
                for r in job.get("requirements") or []
                if isinstance(r, dict) and (r.get("label") or r.get("rule"))
            ],
            "Required documents": documents,
            "Announcement summary": _short(job.get("extractedSummary"), 2_000) or None,
            "From (not shown on the page)": (
                (
                    f"Oracle's Oracle (advert {job.get('hrAdvertId')}, vacancy {job.get('hrVacancyId')})"
                    if job.get("hrAdvertId")
                    else f"Oracle's Oracle (vacancy {job.get('hrVacancyId')}, whose applications name no advert)"
                )
                if _from_hr(job)
                else None
            ),
        }
    )
    apps = job.get("applicants") or []
    total = _job_total(job)
    facts: Dict[str, Any] = {"Job post": post, "Applicants in all": total}
    facts.update(_listed("Applicants", [applicant_row(a) for a in apps]))
    if total > len(apps):
        facts["Applicants read for this chat"] = f"the first {len(apps)} of {total}, in the page's order"
    facts["Applicants by AI match"] = _job_by_status(job)
    facts["Applicants by screening stage"] = _clean(
        {
            "Waiting for screening": (job.get("applicantStats") or {}).get("toScreen"),
            "Waiting for review": (job.get("applicantStats") or {}).get("waitingReview"),
            "Sent back": (job.get("applicantStats") or {}).get("sentBack"),
            "Reviewed or past screening": (job.get("applicantStats") or {}).get("reviewed"),
        }
    )
    return _clean(facts)


def _documents_done(candidate: Dict[str, Any]) -> Tuple[int, int]:
    if "documents" not in candidate and "docsTotal" in candidate:
        return int(candidate.get("docsReceived") or 0), int(candidate.get("docsTotal") or 0)
    docs = candidate.get("documents") or []
    return sum(1 for d in docs if d.get("state") != "missing"), len(docs)


def _documents_line(candidate: Dict[str, Any]) -> str:
    done, total = _documents_done(candidate)
    return f"{done} of {total} documents received" if total else "No documents listed for the vacancy"


def onboarding_row(candidate: Dict[str, Any]) -> Dict[str, Any]:
    return _clean(
        {
            "New hire": candidate.get("nameEn"),
            "Name (Arabic)": candidate.get("nameAr"),
            "Position": candidate.get("position"),
            "Department": candidate.get("department"),
            "Oracle": candidate.get("oracleId"),
            "Approved on": candidate.get("hiredAt"),
            "Documents": _documents_line(candidate),
            "Start Date": candidate.get("startDate"),
            "Status": candidate.get("status"),
        }
    )


def onboarding_facts(candidates: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    facts = _listed("New hires", [onboarding_row(c) for c in candidates])
    facts["New hires by status"] = dict(Counter(str(c.get("status") or "Unknown") for c in candidates)) or None
    return _clean(facts)


def candidate_facts(candidate: Dict[str, Any]) -> Dict[str, Any]:
    oracle = {
        _label(f.get("labelKey")): f.get("value")
        for f in candidate.get("oracleFields") or []
        if isinstance(f, dict) and f.get("labelKey")
    }
    documents, discrepancies = [], []
    for doc in candidate.get("documents") or []:
        name = doc.get("title") or _label(doc.get("titleKey") or doc.get("id"))
        uploaded = doc.get("state") == "completed"
        fields = {}
        for field in doc.get("extractedFields") or []:
            label = _label(field.get("labelKey"))
            fields[label] = field.get("value")
            gap = field.get("discrepancy")
            if uploaded and isinstance(gap, dict):
                discrepancies.append(
                    _clean(
                        {
                            "Document": name,
                            "Field": label,
                            "In Oracle": gap.get("oracleValue"),
                            "In the document": gap.get("documentValue"),
                            "Resolved": "yes" if gap.get("resolved") else "no",
                        }
                    )
                )
        state = doc.get("state")
        documents.append(
            _clean(
                {
                    "Document": name,
                    "File": doc.get("fileName"),
                    "Status": (
                        "Not received from Oracle yet"
                        if candidate.get("source") == "hr"
                        else "Not uploaded with the application"
                    )
                    if state == "missing"
                    else ("Received; the AI is reading it" if state == "extracting" else "Received"),
                    "What the AI read": fields if uploaded and fields else None,
                    "AI note": doc.get("aiNote") or None,
                }
            )
        )
    return _clean(
        {
            "New hire": onboarding_row(candidate),
            "Data from Oracle": oracle,
            "Documents": documents,
            "Differences between Oracle and the documents": discrepancies,
        }
    )


SCREENING_LISTS = (
    ("toScreen", "Applicants to screen"),
    ("toReview", "Waiting for your review"),
    ("sentBack", "Sent back"),
    ("problems", "Not accepted by Oracle"),
)


def _screening_line(kind: str, row: Dict[str, Any]) -> str:
    who = f"{row.get('name')} ({row.get('referenceCode')})"
    verdict = _verdict(row.get("verdict")) if row.get("verdict") else ""
    if kind == "toReview":
        by = row.get("screenedBy")
        return f"{who}: screening verdict {verdict}" + (f", sent by {by}" if by else "")
    if kind == "sentBack":
        return f"{who}: the screening verdict was {verdict}" if verdict else who
    if kind == "problems":
        note = " ".join(str((row.get("problem") or {}).get("message") or row.get("oracleNote") or "").split())
        return f"{who}: {note}" if note else f"{who}: Oracle did not accept the last request"
    return who


def _screening_lists(jobs: Sequence[Dict[str, Any]], viewer: Optional[str]) -> Dict[str, Dict[str, Any]]:
    lists: Dict[str, List[Dict[str, Any]]] = {kind: [] for kind, _ in SCREENING_LISTS}
    for job in jobs:
        for app in job.get("applicants") or []:
            state = app.get("reviewState")
            if not state:
                continue
            by = (state.get("screening") or {}).get("by")
            row = {
                "name": app.get("name"),
                "referenceCode": job.get("referenceCode"),
                "verdict": state.get("verdict"),
                "screenedBy": by,
                "problem": state.get("problem"),
                "oracleNote": app.get("oracleNote"),
            }
            stage = state.get("stage")
            if stage == "screening":
                lists["toScreen"].append(row)
            elif stage == "review" and not (viewer and same_person(viewer, by)):
                lists["toReview"].append(row)
            elif stage == "sentBack":
                lists["sentBack"].append(row)
            if app.get("oracleSyncStatus") == "Failed" and stage != "sentBack":
                lists["problems"].append(row)
    return {kind: {"total": len(rows), "rows": rows} for kind, rows in lists.items()}


def home_facts(
    batches: Sequence[Dict[str, Any]],
    jobs: Sequence[Dict[str, Any]],
    candidates: Sequence[Dict[str, Any]],
    actions: Optional[Dict[str, Any]] = None,
    viewer: Optional[str] = None,
) -> Dict[str, Any]:
    if actions is None:
        pending = [
            {"name": app.get("name"), "referenceCode": job.get("referenceCode")}
            for job in jobs
            for app in job.get("applicants") or []
            if app.get("aiMatchStatus") == APPLICANT_STATUS["review"]
        ]
        actions = {"review": {"total": len(pending), "rows": pending}, **_screening_lists(jobs, viewer)}
    pending_docs = actions.get("review") or {}
    documents = [f"{r.get('name')} ({r.get('referenceCode')})" for r in pending_docs.get("rows") or []]
    documents_total = int(pending_docs.get("total") or 0)
    cvs = [
        f"{cv.get('candidate')}: {_of(cv.get('extractedFields'), cv.get('totalFields'))} fields extracted"
        for batch in batches
        for cv in batch.get("cvsList") or []
        if cv.get("status") == "Needs Review"
    ]
    profiles = []
    for candidate in candidates:
        if candidate.get("pushedAt") or candidate.get("status") == "Completed":
            continue
        overdue = " · Overdue" if candidate.get("status") == "Overdue" else ""
        profiles.append(f"{candidate.get('nameEn')}: {_documents_line(candidate)}{overdue}")
    by_match: Counter = Counter()
    for job in jobs:
        by_match.update(_job_by_status(job) or {})

    cv_extraction = _clean(
        {
            "Batches": len(batches),
            "Batches with CVs to check": sum(1 for b in batches if b.get("status") == "Needs Review"),
        }
    )
    cv_extraction.update(
        _listed(
            "Batch list",
            [dict(batch_row(b), **{"CVs in it": [cv_row(c) for c in b.get("cvsList") or []]}) for b in batches],
            BUDGET_CHARS // 3,
        )
    )
    local_hiring = _clean(
        {
            "Jobs": len(jobs),
            "Applicants": sum(_job_total(j) for j in jobs),
            "Applicants by AI match": dict(by_match) or None,
        }
    )
    local_hiring.update(_listed("Job list", [job_row(j) for j in jobs], BUDGET_CHARS // 3))
    onboarding = _clean(
        {
            "New hires": len(candidates),
            "New hires by status": dict(Counter(str(c.get("status") or "Unknown") for c in candidates)) or None,
        }
    )
    onboarding.update(_listed("New hire list", [onboarding_row(c) for c in candidates], BUDGET_CHARS // 4))
    shown = f" (the page lists the first {HOME_ROWS_SHOWN}, then View all)"
    listed = " (the first ones; the total is above)"
    required: Dict[str, Any] = {}
    totals = 0
    for kind, title in SCREENING_LISTS:
        part = actions.get(kind) or {}
        total = int(part.get("total") or 0)
        lines = [_screening_line(kind, r) for r in part.get("rows") or []]
        totals += total
        required[title] = total
        required[title + shown + (listed if total > len(lines) else "")] = lines
    required["Pending documents"] = documents_total
    required["Pending documents" + shown + (listed if documents_total > len(documents) else "")] = documents
    required["CVs to check" + shown] = cvs
    required["Complete employee profiles" + shown] = profiles
    return _clean(
        {
            "Required actions": _clean(
                {
                    "Pending actions": totals + documents_total + len(cvs) + len(profiles),
                    **required,
                }
            ),
            "General Hiring": cv_extraction,
            "Local Hiring": local_hiring,
            "Onboarding": onboarding,
        }
    )


INTRO = """You are {assistant}, helping a user on a page of TalentDesk (Oracle's recruitment: General
Hiring, Local Hiring and Onboarding). THE PAGE below is what the page shows, in its own words, with a few
details marked "not shown on the page". {page} There are no documents in this chat: answer from THE PAGE, the
attachments and the conversation, and name the item each answer is about. Nothing can be changed from this chat:
to change something, the user opens the item or uses the page's own buttons; say so in one sentence when asked."""

PAGES = {
    "home": "It is the home page: each agent's card with its counts, and the required actions (applicants to "
    "screen, screening verdicts waiting for the user's review, applicants sent back to screening, requests "
    "Oracle did not accept, pending documents, CVs to check, employee profiles to complete), followed by the "
    "batches, jobs and new hires behind them. A screening verdict (Suitable, Unsuitable or More information "
    "needed) is sent by one person and approved or sent back by another; the status in Oracle changes only "
    "after that review.",
    "batches": "It is General Hiring: the batches of candidates the agent read, each made from a dropped workbook "
    "of candidates or from CV files, with its positions, status, success rate and confidence.",
    "batch": "It is one General Hiring batch: its positions (designation, code, minimum degree and experience) and "
    "their candidates, each with the workbook's columns the AI filled from the CV (Not Stated when the CV "
    "does not say; Total Experience counted from the work history after the bachelor degree, internships "
    "left out, overlaps counted once), the check against the position's minimums (met, not met or to "
    "check) and the Remarks. Older batches list their CVs with status, confidence and fields extracted.",
    "cv": "It is one CV's review: what the agent read from the CV (for General Hiring, the workbook's columns, the "
    "requirement check and how the experience was counted), section by section, with each field's check, "
    "which the user confirms on the page.",
    "jobs": "It is Local Hiring: the adverts, each with its jobs, applicants, those waiting for screening and review, "
    "whether it is open and the application period its jobs span; then every job under them, with its "
    "applicants by AI match and its status. The user opens an advert to see its jobs, and a job to see its "
    "applicants.",
    "advert": "It is one Local Hiring advert: the advert with its counts and application period, and its jobs, each "
    "with its applicants by AI match, those waiting for screening and review, and its status. The user "
    "opens a job to see its applicants.",
    "job": "It is one Local Hiring job: its requirements and required documents, and its applicants, each with the "
    "AI match, documents and status (waiting for screening, waiting for review, sent back, reviewed, or past "
    "screening in Oracle); the applicant's own page has the detail. A screening verdict is sent by one "
    "person and approved or sent back by another; the status in Oracle changes only after that review.",
    "onboarding": "It is Onboarding: the new hires, applicants whose Suitable verdict a reviewer approved, each "
    "with their documents, start date and status.",
    "candidate": "It is one new hire: the data from Oracle, each document with what the AI read from it, and the "
    "differences between Oracle and the documents.",
}


class PageChatAdapter(AgentChatAdapter):
    assistant_name = "the recruitment assistant"
    value_rules = """- Nothing on this page changes from the chat. Asked to change, approve, confirm, upload or push
  something, say in one sentence where the page does it (the item's own page, or the page's buttons)."""
    page = ""
    title = ""
    lists = False

    @property
    def prompt_intro(self) -> str:
        return INTRO.replace("{page}", PAGES[self.page])

    @property
    def model(self) -> str:
        return ApplicantChatAdapter.model.fget(self)

    @property
    def thinking_level(self) -> str:
        return ApplicantChatAdapter.thinking_level.fget(self)

    def normalize_record_id(self, record_id: str) -> str:
        text = str(record_id or "").strip()
        if self.lists:
            if text != ALL:
                raise NotFound("Not found.")
            return ALL
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", text):
            raise InvalidRequest("Malformed id.")
        return text

    def facts(
        self, record_id: str, viewer: Optional[str] = None, limits: team.Limits = team.Limits()
    ) -> Dict[str, Any]:
        raise NotImplementedError

    def check_access(self, user: Any, record_id: str) -> Dict[str, Any]:
        email = getattr(user, "email", None) or None
        limits = _run(team.limits_for(user))
        if not self.lists:
            self.facts(record_id, email, limits)
        return {"user_id": user.user_id, "email": email, "limits": limits}

    def targets(self) -> List[TargetSpec]:
        return []

    def load_text(self, scope: Any, record_id: str, key: str, ref: Optional[str]) -> str:
        raise NotFound(NOTHING_CHANGES)

    def save_text(self, scope: Any, record_id: str, key: str, ref: Optional[str], text: str) -> None:
        raise NotFound(NOTHING_CHANGES)

    def context(self, scope: Any, record_id: str, query: str, passages: bool = True) -> str:
        scope = scope if isinstance(scope, dict) else {}
        facts = self.facts(record_id, scope.get("email"), scope.get("limits") or team.Limits())
        return json.dumps({self.title: facts}, ensure_ascii=False, default=str)


def _found(item: Optional[T], what: str) -> T:
    if not item:
        raise NotFound(f"{what} not found")
    return item


class HomeChatAdapter(PageChatAdapter):
    agent = "home"
    record_label = "TalentDesk home page: the three agents' counts, required actions and items"
    page, title, lists = "home", "Home page", True

    def facts(
        self, record_id: str, viewer: Optional[str] = None, limits: team.Limits = team.Limits()
    ) -> Dict[str, Any]:
        summary = _run(
            database.get_dashboard_summary(
                owner_user_id=OWNER_ID, viewer=viewer, visible=limits.jobs, batch_ids=limits.batches
            )
        )
        return home_facts(
            summary.get("cvExtractionBatches") or [],
            summary.get("localHiringJobs") or [],
            summary.get("onboardingCandidates") or [],
            summary.get("localHiringActions"),
            viewer,
        )


class BatchesChatAdapter(PageChatAdapter):
    agent = "batches"
    record_label = "General Hiring: every batch of candidates"
    page, title, lists = "batches", "General Hiring", True

    def facts(
        self, record_id: str, viewer: Optional[str] = None, limits: team.Limits = team.Limits()
    ) -> Dict[str, Any]:
        return batches_facts(_run(database.list_batches(owner_user_id=OWNER_ID, batch_ids=limits.batches)))


class BatchChatAdapter(PageChatAdapter):
    agent = "batch"
    record_label = "General Hiring batch: one batch, its positions and candidates"
    page, title = "batch", "General Hiring batch"

    def facts(
        self, record_id: str, viewer: Optional[str] = None, limits: team.Limits = team.Limits()
    ) -> Dict[str, Any]:
        return batch_facts(_found(_run(database.get_batch_detail(record_id, owner_user_id=OWNER_ID)), "Batch"))


async def _cv_with_batch(cv_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    batch_id = await database.batch_id_of_cv(cv_id)
    if not batch_id:
        return None, None
    batch = await database.get_batch_detail(batch_id, owner_user_id=OWNER_ID)
    cv = await database.get_cv_review(batch_id, cv_id, owner_user_id=OWNER_ID) if batch else None
    return batch, cv


class CvReviewChatAdapter(PageChatAdapter):
    agent = "cv"
    record_label = "CV review: the profile extracted from one CV"
    page, title = "cv", "CV review"

    def facts(
        self, record_id: str, viewer: Optional[str] = None, limits: team.Limits = team.Limits()
    ) -> Dict[str, Any]:
        batch, cv = _run(_cv_with_batch(record_id))
        return cv_review_facts(batch, _found(cv, "CV"))


class JobsChatAdapter(PageChatAdapter):
    agent = "jobs"
    record_label = "Local Hiring: every advert and its job posts"
    page, title, lists = "jobs", "Local Hiring", True

    def facts(
        self, record_id: str, viewer: Optional[str] = None, limits: team.Limits = team.Limits()
    ) -> Dict[str, Any]:
        return jobs_facts(_run(database.list_jobs(owner_user_id=OWNER_ID, viewer=viewer, visible=limits.jobs)))


ADVERT_KEY = re.compile(r"\d{1,18}|hr-none|local-[A-Za-z0-9_.!~*'()%-]{1,1000}")


class AdvertChatAdapter(PageChatAdapter):
    agent = "advert"
    record_label = "Local Hiring advert: one advert and its job posts"
    page, title = "advert", "Local Hiring advert"

    def normalize_record_id(self, record_id: str) -> str:
        text = str(record_id or "").strip()
        if not ADVERT_KEY.fullmatch(text):
            raise InvalidRequest("Malformed advert key.")
        return text

    def facts(
        self, record_id: str, viewer: Optional[str] = None, limits: team.Limits = team.Limits()
    ) -> Dict[str, Any]:
        jobs = _run(database.list_jobs(owner_user_id=OWNER_ID, viewer=viewer, visible=limits.jobs))
        return advert_facts(_found([j for j in jobs if advert_key(j) == record_id], "Advert"))


class JobChatAdapter(PageChatAdapter):
    agent = "job"
    record_label = "Local Hiring job post: one job and its applicants"
    page, title = "job", "Local Hiring job post"

    def facts(
        self, record_id: str, viewer: Optional[str] = None, limits: team.Limits = team.Limits()
    ) -> Dict[str, Any]:
        return job_facts(
            _found(
                _run(
                    database.get_job(
                        record_id, owner_user_id=OWNER_ID, limit=JOB_APPLICANTS_READ, viewer=viewer, visible=limits.jobs
                    )
                ),
                "Job",
            )
        )


class OnboardingChatAdapter(PageChatAdapter):
    agent = "onboarding"
    record_label = "Onboarding: every new hire"
    page, title, lists = "onboarding", "Onboarding", True

    def facts(
        self, record_id: str, viewer: Optional[str] = None, limits: team.Limits = team.Limits()
    ) -> Dict[str, Any]:
        candidates = _run(database.list_onboarding_candidates(owner_user_id=OWNER_ID, brief=True))
        return onboarding_facts([c for c in candidates if sees_candidate(limits.jobs, c)])


class CandidateChatAdapter(PageChatAdapter):
    agent = "candidate"
    record_label = "Onboarding new hire: one new hire's Oracle data and documents"
    page, title = "candidate", "Onboarding candidate"

    def facts(
        self, record_id: str, viewer: Optional[str] = None, limits: team.Limits = team.Limits()
    ) -> Dict[str, Any]:
        return candidate_facts(
            _found(_run(database.get_onboarding_candidate(record_id, owner_user_id=OWNER_ID)), "Candidate")
        )


PAGE_CHATS: List[Tuple[PageChatAdapter, str]] = [
    (HomeChatAdapter(), "home"),
    (BatchesChatAdapter(), "cv-extraction"),
    (BatchChatAdapter(), "batches"),
    (CvReviewChatAdapter(), "cvs"),
    (JobsChatAdapter(), "local-hiring"),
    (AdvertChatAdapter(), "adverts"),
    (JobChatAdapter(), "jobs"),
    (OnboardingChatAdapter(), "onboarding"),
    (CandidateChatAdapter(), "candidates"),
]
