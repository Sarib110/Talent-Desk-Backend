from datetime import date

import pytest

from talentdesk.adapters.outbound.postgres import database as db
from talentdesk.application import onboarding
from talentdesk.domain.local_hiring import mapping


@pytest.mark.parametrize(
    "kind, document, application, expected",
    [
        ("digits", "2990 1011 2345", "299010112345", False),
        ("digits", "299010112346", "299010112345", True),
        ("date", "15/02/1999", "1999-02-15 (from the civil ID)", False),
        ("date", "1999-03-15", "1999-02-15 (from the civil ID)", True),
        ("year", "2021", "2021-06-30", False),
        ("year", "2020", "2021-06-30", True),
        ("name", "AHMAD MAJED ALMUTAIRI", "Ahmad Majed Almutairi", False),
        ("name", "Sara Ali", "Ahmad Majed Almutairi", True),
        ("words", "Petroleum Engineering", "PETROLEUM ENGINEERING", False),
        ("words", "Accounting", "Petroleum Engineering", True),
        ("digits", "", "299010112345", False),
        ("digits", "299010112345", onboarding.NOT_IN_APPLICATION, False),
    ],
)
def test_only_real_differences_are_discrepancies(kind, document, application, expected):
    assert onboarding.differs(kind, document, application) is expected


def test_a_differing_field_carries_both_values_and_the_application_field():
    spec = onboarding.FIELD_SPECS["civil_id"]
    oracle = [{"labelKey": "applicantDetail.form.civilId", "value": "299010112345"}]
    fields = onboarding._fields_with_checks(spec, {"civilId": "299010112346", "nationality": "Kuwaiti"}, oracle)
    civil = next(f for f in fields if f["key"] == "civilId")
    assert civil["discrepancy"] == {
        "oracleValue": "299010112345",
        "documentValue": "299010112346",
        "oracleLabelKey": "applicantDetail.form.civilId",
        "resolved": False,
    }
    assert next(f for f in fields if f["key"] == "nationality") == {
        "key": "nationality",
        "labelKey": "onboardingDetail.fields.nationality",
        "value": "Kuwaiti",
    }
    assert [f["value"] for f in fields if f["key"] == "dob"] == [""]


ATTACHMENTS = [
    {
        "id": "hr-civil_id",
        "docType": "civil_id",
        "title": "Civil ID",
        "titleAr": "البطاقة المدنية",
        "required": True,
        "fileName": "civil.pdf",
        "fileUri": "gs://b/civil.pdf",
        "mimeType": "application/pdf",
    },
    {"id": "hr-passport", "docType": "passport", "title": "Passport", "required": True},
    {
        "id": "hr-resume",
        "docType": "resume",
        "title": "Resume",
        "required": True,
        "fileName": "cv.pdf",
        "fileUri": "gs://b/cv.pdf",
        "mimeType": "application/pdf",
    },
    {
        "id": "hr-cover_letter",
        "docType": "cover_letter",
        "title": "Cover Letter",
        "required": False,
        "fileName": "letter.pdf",
        "fileUri": "gs://b/letter.pdf",
    },
    {
        "id": "hr-file-1",
        "docType": "civil_id",
        "title": "Civil ID",
        "extraFileOf": "hr-civil_id",
        "fileName": "back.png",
        "fileUri": "gs://b/back.png",
    },
]


def test_only_the_vacancys_required_documents_are_listed_with_the_files_that_came_in():
    docs = onboarding.required_documents(ATTACHMENTS, [])
    assert [(d["id"], d["state"]) for d in docs] == [
        ("hr-civil_id", "extracting"),
        ("hr-passport", "missing"),
        ("hr-resume", "completed"),
    ]
    assert docs[0]["fileUri"] == "gs://b/civil.pdf" and docs[0]["titleAr"] == "البطاقة المدنية"
    assert docs[1]["fileName"] == "" and docs[1]["fileUri"] == ""


def test_a_reading_counts_only_for_the_file_it_was_made_from():
    reading = {
        "id": "hr-civil_id",
        "fileUri": "gs://b/civil.pdf",
        "aiNote": "A civil ID.",
        "extractedFields": [{"key": "civilId", "labelKey": "x", "value": "1"}],
    }
    docs = onboarding.required_documents(ATTACHMENTS, [reading])
    assert docs[0]["state"] == "completed" and docs[0]["aiNote"] == "A civil ID."
    newer = [dict(ATTACHMENTS[0], fileUri="gs://b/civil-2.pdf"), *ATTACHMENTS[1:]]
    assert onboarding.required_documents(newer, [reading])[0]["state"] == "extracting"


def test_the_list_marks_a_document_that_needs_a_look():
    docs = onboarding.required_documents(ATTACHMENTS, [])
    assert [m["state"] for m in onboarding.document_marks(docs)] == ["extracting", "missing", "completed"]
    docs[0].update(state="completed", extractedFields=[{"discrepancy": {"resolved": False}}])
    docs[2]["aiCheckFailed"] = True
    marks = onboarding.document_marks(docs)
    assert [m["state"] for m in marks] == ["check", "missing", "check"]
    assert marks[0]["titleAr"] == "البطاقة المدنية"
    docs[0]["extractedFields"][0]["discrepancy"]["resolved"] = True
    assert onboarding.document_marks(docs)[0]["state"] == "completed"


def test_a_candidate_is_complete_once_every_document_is_in_and_nothing_differs():
    docs = onboarding.required_documents(ATTACHMENTS, [])
    assert onboarding._status(docs) == "In Progress"
    for d in docs:
        d["state"] = "completed"
    assert onboarding._status(docs) == "Completed"
    docs[0]["extractedFields"] = [{"discrepancy": {"resolved": False}}]
    assert onboarding._status(docs) == "In Progress"
    assert onboarding._status([]) == "In Progress"


def test_batch_figures_come_from_its_cvs():
    assert db._batch_status(0, 0) == "Processing"
    assert db._batch_status(4, 1) == "Needs Review"
    assert db._batch_status(4, 0) == "Completed"
    assert db._percent(3, 4) == 75 and db._percent(0, 0) is None
    assert db._average([90, None, 80]) == 85 and db._average([]) is None


def test_the_same_person_is_found_whatever_the_word_order_or_case():
    assert db._person_key("Ahmad Majed Al-Mutairi") == db._person_key("AL MUTAIRI, ahmad majed")
    assert db._person_key("Processing...") == ""


_STATE = {
    "applicantStatus": "Technical Test Passed",
    "workflow": {"status": None, "processType": None, "proposedValue": None, "currentValue": None, "current": True},
}


def _hr(state=None, request=None):
    return {"source": "hr", "hrState": state or _STATE, "hrRequest": request or {}}


def test_an_approval_made_in_oracle_itself_onboards_the_applicant():
    for status in mapping.APPROVED_STATUSES:
        assert onboarding.approval_stands(_hr(dict(_STATE, applicantStatus=status)))
    for status in ("Unsuitable", "Not Selected", "Offer Rejected/Declined", "Active Application"):
        assert not onboarding.approval_stands(_hr(dict(_STATE, applicantStatus=status)))
    pending = dict(
        _STATE,
        applicantStatus="Active Application",
        workflow={
            "status": "Pending",
            "processType": "Update Status",
            "proposedValue": "Suitable",
            "currentValue": "Active Application",
            "current": True,
        },
    )
    assert not onboarding.approval_stands(_hr(pending))
    sent_back = dict(pending, workflow=dict(pending["workflow"], status="Resent"))
    assert not onboarding.approval_stands(_hr(sent_back))
    assert onboarding.approval_stands(_hr(dict(pending, applicantStatus="Suitable")))


def test_only_a_suitable_verdict_a_reviewer_approved_onboards():
    active = dict(_STATE, applicantStatus="Active Application")
    base = mapping.oracle_fingerprint(active)
    screened = {"proposedStatus": "Suitable", "by": "sara@example.com", "at": "2026-12-07T08:00:00+00:00"}
    accepted = {
        "oracleBase": base,
        "outcome": "accepted",
        "proposedStatus": "Suitable",
        "parts": {"status": {"outcome": "accepted"}},
    }
    waiting = dict(accepted, role="screener", decision=screened)
    assert not onboarding.approval_stands(_hr(active, waiting))
    review = {"action": "A", "proposedStatus": "Suitable", "by": "omar@example.com", "at": "2026-12-07T09:00:00+00:00"}
    approved = dict(accepted, role="reviewer", reviewerAction="A", decision=screened, review=review)
    assert onboarding.approval_stands(_hr(active, approved))
    assert onboarding.approved_on(_hr(active, approved)) == "Dec 07, 2026"
    rejected = dict(approved, proposedStatus="Unsuitable", decision=dict(screened, proposedStatus="Unsuitable"))
    assert not onboarding.approval_stands(_hr(active, rejected))
    sent_back = dict(
        accepted, role="reviewer", reviewerAction="SB", decision=None, sentBack=dict(screened, screening=screened)
    )
    assert not onboarding.approval_stands(_hr(active, sent_back))
    assert onboarding.approval_stands(_hr(dict(active, applicantStatus="Suitable"), sent_back))


def test_an_applicant_of_the_agents_own_is_onboarded_once_approved_here():
    assert onboarding.approval_stands({"source": "local", "oracleSyncStatus": "Synced"})
    assert not onboarding.approval_stands({"source": "local", "oracleSyncStatus": "Pending"})


def test_a_candidate_is_overdue_once_the_start_date_passes_with_documents_open():
    docs = onboarding.required_documents(ATTACHMENTS, [])
    today = date(2026, 12, 6)
    assert onboarding._status(docs, "2026-12-05", today) == "Overdue"
    assert onboarding._status(docs, "2026-12-06", today) == "In Progress"
    assert onboarding._status(docs, "", today) == "In Progress"
