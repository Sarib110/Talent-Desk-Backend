import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

LOCK_SECONDS = 180

_ARABIC = re.compile(r"[؀-ۿݐ-ݿࢠ-ࣿﭐ-﷿ﹰ-﻿]")

UPDATE_STATUS = "UpdateStatus"
UPDATE_GPA = "UpdateGPA"
OPERATIONS = (UPDATE_STATUS, UPDATE_GPA)

SCREENER = "S"
REVIEWER = "R"
CONFIRM = "A"
SEND_BACK = "SB"
REVIEWER_ACTIONS = (CONFIRM, SEND_BACK)

ACCEPTED = "accepted"
REFUSED = "refused"
UNKNOWN = "unknown"
NOT_SENT = "not_sent"

ANSWERED = "answered"
CALL_REFUSED = "call_refused"
CALL_ERROR = "call_error"
UNAUTHORIZED = "unauthorized"
TIMEOUT = "timeout"
UNREACHABLE = "unreachable"
TRANSPORT_ERROR = "transport_error"
HTTP_ERROR = "http_error"
BAD_REPLY = "bad_reply"

Key = Tuple[int, ...]
Number = Union[int, float, Decimal]


class WritebackValidationError(ValueError):
    pass


def _number(value: Optional[Number]) -> Optional[Union[int, float]]:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def _positive_whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


@dataclass(frozen=True)
class StatusRecord:
    assignment_id: int
    vacancy_id: int
    proposed_status: str
    effective_date: date
    rec_comment: Optional[str] = None
    unsuitable_reason: Optional[str] = None
    reviewer_action: Optional[str] = None
    ai_score: Optional[Number] = None

    @property
    def key(self) -> Key:
        return (self.assignment_id, self.vacancy_id)

    def to_json(self) -> Dict[str, Any]:
        return {
            "assignmentId": self.assignment_id,
            "vacancyId": self.vacancy_id,
            "proposedStatus": self.proposed_status,
            "recComment": self.rec_comment,
            "effectiveDate": self.effective_date.isoformat(),
            "unsuitableReason": self.unsuitable_reason,
            "reviewerAction": self.reviewer_action,
            "aiScore": _number(self.ai_score),
        }


@dataclass(frozen=True)
class GpaRecord:
    person_id: int
    gpa: Number
    grad_country: str
    university: str
    graduation_date: date
    qualification_type: str
    qualification_category: str
    qualification_major: str
    rec_comment: Optional[str] = None
    reviewer_action: Optional[str] = None

    @property
    def key(self) -> Key:
        return (self.person_id,)

    def to_json(self) -> Dict[str, Any]:
        return {
            "personId": self.person_id,
            "gpa": _number(self.gpa),
            "gradCountry": self.grad_country,
            "university": self.university,
            "graduationDate": self.graduation_date.isoformat(),
            "qualificationType": self.qualification_type,
            "qualificationCategory": self.qualification_category,
            "qualificationMajor": self.qualification_major,
            "recComment": self.rec_comment,
            "reviewerAction": self.reviewer_action,
        }


WritebackRecord = Union[StatusRecord, GpaRecord]


@dataclass(frozen=True)
class RecordResult:
    key: Key
    outcome: str
    message: Optional[str] = None


@dataclass(frozen=True)
class CallResult:
    operation: str
    outcome: str
    records: Tuple[RecordResult, ...]
    http_status: Optional[int] = None
    elapsed_ms: int = 0
    message: Optional[str] = None
    error_code: Optional[str] = None
    reply_excerpt: Optional[str] = None

    @property
    def all_accepted(self) -> bool:
        return self.outcome == ANSWERED and all(r.outcome == ACCEPTED for r in self.records)

    def counts(self) -> Dict[str, int]:
        return dict(Counter(r.outcome for r in self.records))

    def result_for(self, key: Key) -> Optional[RecordResult]:
        return next((r for r in self.records if r.key == tuple(key)), None)


_GPA_TEXT_FIELDS = (
    ("grad_country", "gradCountry"),
    ("university", "university"),
    ("qualification_type", "qualificationType"),
    ("qualification_category", "qualificationCategory"),
    ("qualification_major", "qualificationMajor"),
)


def record_problems(record: WritebackRecord, flag: str) -> List[str]:
    found: List[str] = []
    if flag == SCREENER and record.reviewer_action is not None:
        found.append("a screener request carries no reviewerAction")
    if flag == REVIEWER and record.reviewer_action not in REVIEWER_ACTIONS:
        found.append("a reviewer request needs reviewerAction A (confirm) or SB (send back)")
    if record.rec_comment and _ARABIC.search(record.rec_comment):
        found.append("recComment must be in English")
    if isinstance(record, StatusRecord):
        if not (_positive_whole(record.assignment_id) and _positive_whole(record.vacancy_id)):
            found.append("assignmentId and vacancyId must be positive whole numbers")
        status = (record.proposed_status or "").strip()
        if not status:
            found.append("proposedStatus is required")
        if status.lower() == "unsuitable" and not (record.unsuitable_reason or "").strip():
            found.append("an Unsuitable status needs an unsuitableReason")
        if record.ai_score is not None and not 0 <= float(record.ai_score) <= 100:
            found.append("aiScore must be between 0 and 100")
        if not isinstance(record.effective_date, date):
            found.append("effectiveDate must be a date")
    else:
        if not _positive_whole(record.person_id):
            found.append("personId must be a positive whole number")
        try:
            gpa_ok = float(record.gpa) > 0
        except (TypeError, ValueError):
            gpa_ok = False
        if not gpa_ok:
            found.append("gpa must be a number above 0")
        for attribute, label in _GPA_TEXT_FIELDS:
            if not (getattr(record, attribute) or "").strip():
                found.append(f"{label} is required")
        if not isinstance(record.graduation_date, date):
            found.append("graduationDate must be a date")
    return found


def validate_request(
    operation: str,
    screener_id: str,
    flag: str,
    records: Sequence[WritebackRecord],
    max_records: int,
) -> None:
    if operation not in OPERATIONS:
        raise WritebackValidationError(f"Unknown operation {operation!r}")
    found: List[str] = []
    if not isinstance(screener_id, str) or not screener_id.strip():
        found.append("screenerId is required")
    if flag not in (SCREENER, REVIEWER):
        found.append("screenerReviewerFlag must be S (screener) or R (reviewer)")
    if not records:
        found.append("at least one record is required")
    if len(records) > max_records:
        found.append(f"at most {max_records} records per call")
    expected = StatusRecord if operation == UPDATE_STATUS else GpaRecord
    seen: Counter = Counter()
    for position, record in enumerate(records, 1):
        if not isinstance(record, expected):
            found.append(f"record {position}: {operation} takes {expected.__name__} records")
            continue
        seen[record.key] += 1
        found.extend(f"record {position}: {problem}" for problem in record_problems(record, flag))
    for key, count in seen.items():
        if count > 1:
            found.append(f"{key} appears {count} times; Oracle's answer could not tell them apart")
    if found:
        raise WritebackValidationError("; ".join(found))
