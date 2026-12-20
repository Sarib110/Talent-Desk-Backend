import json
from datetime import date, datetime, timezone

import pytest

from talentdesk.domain.local_hiring import mapping as m

ADVERT = {"ADVERTISEMENT_ID": 3754644, "ADVERTISEMENT_NAME": "UD-UT Advert. OCT 2024"}
VACANCY = {
    "ADVERTISEMENT_ID": 3754644,
    "VACANCY_ID": 64664,
    "VACANCY_NAME": "Production Mechanics Nov24",
    "JOB_TITLE": "ميكانيكا إنتاج - هندسة التصنيع",
    "GRADE_NAME": "12",
    "PUBLISHED_START_DATE": "2024-11-04T00:00:00",
    "PUBLISHED_END_DATE": "2024-11-18T00:00:00",
    "CANDIDATE_TYPE": "Fresher - Diploma",
    "EXAM_DISCIPLINE": "Production Mechanics Diploma",
    "BRIEF_DESCRIPTION": "Production mechanics vacancy. " * 10,
    "MINIMUM_GPA": "2.00",
    "MAXIMUM_AGE": "36",
    "NATIONALITY": "Kuwaitis",
    "MINIMUM_QUALIFICATION": "Degree",
    "REQUIRED_EDUCATION_MAJOR1": "Computer Science",
    "NUMBER_OF_YEARS_OF_EXP": "10.0",
    "RESUME": "Required",
    "COVER_LETTER": "Required",
    "PHOTO": "Optional",
    "CIVIL_ID": "Required",
    "PASSPORT": "Required",
    "BIRTH_CERTIFICATE": "Optional",
    "CERTIFICATE": "Optional",
    "TRANSCRIPT": "Required",
    "EXPERIENC_CERTIFICATE": "Required",
    "SALARY_CERTIFICATE": "Optional",
    "SOCIAL_SECURITY": "Optional",
    "MILITARY_CERTIFICATE": "Required",
    "OTHER_DOCUMENT_TYPE": "Optional",
    "LAST_UPDATE_DATE": "2026-12-03T09:00:00",
}
SYNCED = datetime(2026, 12, 3, 9, 30, tzinfo=timezone.utc)


def _applicant(**overrides):
    row = {
        "ASSIGNMENT_ID": 1001,
        "PERSON_ID": 2001,
        "VACANCY_ID": 64664,
        "ADVERTISEMENT_ID": 3754644,
        "APPLICANT_NUMBER": "A-1",
        "APPLICATION_DATE": "2024-11-04T00:00:00",
        "APPL_NAME": "Test Applicant One",
        "NATIONAL_IDENTIFIER": "301031400123",
        "APP_MOBILE": "50000000",
        "EMAIL_ADDRESS": "applicant@example.com",
        "APPLICANT_STATUS": "Active Application",
        "WF_CURRENT_STATUS": None,
        "GPA_STATUS": None,
        "APP_IREC_GPA": None,
        "LAST_UPDATE_DATE": "2026-12-03T09:17:00",
    }
    row.update(overrides)
    return row


GPA_ROW = {
    "ASSIGNMENT_ID": 1001,
    "PERSON_ID": 2001,
    "CURRENT_GPA": "3.20",
    "CURRENT_GPA_COUNTRY": "Kuwait",
    "CURRENT_GPA_UNIVERSITY": "Test University",
    "CURRENT_GRAD_DATE": "2024-06-15T00:00:00",
    "CURRENT_QUAL_TYPE": "06 - Degree",
    "CURRENT_QUAL_CATEGORY": "ENGINEERING",
    "CURRENT_QUAL_MAJOR": "Computer Science",
}
DOCUMENTS = [
    {
        "PERSON_ID": 2001,
        "FILE_NAME": "civil.pdf",
        "DOCUMENT_TYPE": "Civil ID / البطاقة المدنية",
        "MIME_TYPE": "application/pdf",
    },
    {
        "PERSON_ID": 2001,
        "FILE_NAME": "grades.pdf",
        "DOCUMENT_TYPE": "Transcript / كشف الدرجات",
        "MIME_TYPE": "application/pdf",
    },
    {
        "PERSON_ID": 2001,
        "FILE_NAME": "record.pdf",
        "DOCUMENT_TYPE": "Criminal Status Certificate",
        "MIME_TYPE": "application/pdf",
    },
]


def test_a_vacancy_becomes_a_job():
    job = m.job_from_vacancy(ADVERT, VACANCY)
    assert job["titleEn"] == "Production Mechanics Nov24"
    assert job["titleAr"] == "ميكانيكا إنتاج - هندسة التصنيع"
    assert job["campaignTitle"] == "UD-UT Advert. OCT 2024"
    assert job["referenceCode"] == "KOC 3754644/64664"
    assert job["applicationPeriod"] == "Nov 04, 2024 – Nov 18, 2024"
    assert job["requirementTags"] == ["Fresher - Diploma", "Production Mechanics Diploma", "Kuwaitis", "Grade 12"]
    assert (job["kocAdvertId"], job["kocVacancyId"]) == (3754644, 64664)
    assert len(job["extractedSummary"]) <= 601


def test_requirements_come_from_the_vacancys_columns():
    reqs = {r["id"]: r for r in m.job_from_vacancy(ADVERT, VACANCY)["requirements"]}
    assert list(reqs) == [
        "koc-min-gpa",
        "koc-max-age",
        "koc-nationality",
        "koc-min-qualification",
        "koc-major",
        "koc-experience",
    ]
    assert reqs["koc-min-gpa"]["threshold"] == "2.00" and reqs["koc-min-gpa"]["category"] == "gpa"
    assert reqs["koc-max-age"]["label"] == "Age must not exceed 36 years"
    assert reqs["koc-experience"]["threshold"] == "10"
    assert all(r["source"] == "oracle" and r["required"] for r in reqs.values())


def test_document_slots_follow_the_vacancys_required_and_optional_flags():
    slots = {s["docType"]: s for s in m.job_from_vacancy(ADVERT, VACANCY)["requiredDocuments"]}
    assert len(slots) == 13
    assert slots["civil_id"]["required"] and slots["civil_id"]["id"] == "koc-civil_id"
    assert slots["civil_id"]["titleAr"] == "البطاقة المدنية"
    assert not slots["photo"]["required"]


def test_empty_columns_add_nothing():
    bare = {"ADVERTISEMENT_ID": 1, "VACANCY_ID": 2, "VACANCY_NAME": "Plain", "JOB_TITLE": "Plain English Title"}
    job = m.job_from_vacancy({"ADVERTISEMENT_ID": 1}, bare)
    assert job["requirements"] == [] and job["requiredDocuments"] == []
    assert job["titleAr"] == "Plain" and job["applicationPeriod"] == "Open"


@pytest.mark.parametrize(
    "koc_type, doc_type",
    [
        ("Civil ID / البطاقة المدنية", "civil_id"),
        ("Social security certificate /  شهاده التأمينات الاجتماعية", "social_security"),
        ("Military service certificate / شهادة الخدمة العسكرية", "military_certificate"),
        ("Other Document Type / وثائق أخرى", "other"),
        ("Cover Letter / غلاف كتاب", "cover_letter"),
        ("Criminal Status Certificate", None),
        (None, None),
    ],
)
def test_koc_document_types(koc_type, doc_type):
    assert m.koc_document_doctype(koc_type) == doc_type


def test_birth_date_and_age_from_the_civil_id():
    assert m.birth_date_from_civil_id("301031400123") == date(2001, 3, 14)
    assert m.birth_date_from_civil_id("290040200789") == date(1990, 4, 2)
    assert m.birth_date_from_civil_id("301131400123") is None
    assert m.birth_date_from_civil_id("12345") is None
    assert m.age_on(date(2001, 3, 14), date(2024, 11, 4)) == 23
    assert m.age_on(date(2001, 11, 5), date(2024, 11, 4)) == 22


def _imported(applicant=None, gpa=GPA_ROW, documents=DOCUMENTS):
    job = m.job_from_vacancy(ADVERT, VACANCY)
    return m.applicant_from_koc(applicant or _applicant(), gpa, documents, job, synced_at=SYNCED)


def test_an_application_becomes_an_applicant():
    app = _imported()
    assert (app["kocAssignmentId"], app["kocPersonId"], app["kocVacancyId"]) == (1001, 2001, 64664)
    assert app["name"] == "Test Applicant One" and app["civilId"] == "301031400123"
    assert (app["gpa"], app["institution"], app["specialization"]) == ("3.20", "Test University", "Computer Science")
    assert app["appliedAt"] == "Nov 04, 2024"
    assert app["oracleSyncStatus"] == "Synced" and app["oracleSyncTime"] == "From Oracle · Dec 03, 12:30"
    json.dumps(app)


def test_listed_documents_fill_their_slots_and_wait_for_their_files():
    app = _imported()
    slots = {a["docType"]: a for a in app["attachments"]}
    assert slots["civil_id"]["status"] == "Needs review" and slots["civil_id"]["fileName"] == "civil.pdf"
    assert "not available yet" in slots["civil_id"]["aiNote"]
    assert slots["passport"]["status"] == "Missing" and slots["passport"]["severity"] == "warning"
    assert slots["photo"]["status"] == "Missing" and slots["photo"]["severity"] == "ok"
    assert [e["title"] for e in app["extraAttachments"]] == ["Criminal Status Certificate"]
    assert app["reviewCount"] == 2 and app["missingCount"] == 11 and app["attachedCount"] == 2
    assert app["attachmentSlots"].count("warn") == 2


def test_requirements_oracles_data_can_confirm():
    reqs = {r["id"]: r for r in _imported()["requirements"]}
    assert reqs["koc-min-gpa"]["passed"] and reqs["koc-min-gpa"]["severity"] == "ok"
    assert reqs["koc-max-age"]["passed"] and reqs["koc-max-age"]["value"].startswith("Age 23")
    assert reqs["koc-min-qualification"]["passed"]
    assert reqs["koc-major"]["passed"]
    assert reqs["koc-nationality"]["severity"] == "warning" and not reqs["koc-nationality"]["passed"]
    assert reqs["koc-experience"]["severity"] == "warning"


def test_unconfirmed_requirements_and_unchecked_documents_mean_review():
    app = _imported()
    assert app["status"] == "review" and app["aiMatchStatus"] == "Matching pending documents"
    assert app["aiMatchPercent"] == 67


def test_oracles_data_can_rule_an_applicant_out():
    low = dict(GPA_ROW, CURRENT_GPA="1.50")
    app = _imported(gpa=low)
    assert app["status"] == "not_matching" and app["aiMatchStatus"] == "Not matching"
    assert {r["id"]: r for r in app["requirements"]}["koc-min-gpa"]["severity"] == "critical"
    too_old = _imported(applicant=_applicant(NATIONAL_IDENTIFIER="280010100123"))
    assert too_old["status"] == "not_matching"


def test_a_job_without_requirements_gives_no_verdict():
    bare = {"ADVERTISEMENT_ID": 1, "VACANCY_ID": 2, "VACANCY_NAME": "Plain", "JOB_TITLE": "Plain English Title"}
    job = m.job_from_vacancy({"ADVERTISEMENT_ID": 1}, bare)
    app = m.applicant_from_koc(_applicant(VACANCY_ID=2), GPA_ROW, [], job, synced_at=SYNCED)
    assert app["status"] == "not_evaluated" and app["aiMatchStatus"] == "Not evaluated"
    assert app["aiMatchPercent"] == 0 and "no requirements" in app["aiSummaryText"]


def test_missing_oracle_data_is_said_plainly():
    app = _imported(gpa=None, documents=[])
    reqs = {r["id"]: r for r in app["requirements"]}
    assert reqs["koc-min-gpa"]["value"].startswith("No GPA in Oracle yet")
    assert app["gpa"] == "N/A" and app["institution"] == "Not specified"
    form = {f["labelKey"]: f["value"] for f in app["rightFormFields"]}
    assert form["applicantDetail.form.graduatedFrom"] == m.NOT_IN_ORACLE


def test_the_oracle_form_tab():
    app = _imported()
    left = {f["labelKey"]: f["value"] for f in app["leftFormFields"]}
    right = {f["labelKey"]: f["value"] for f in app["rightFormFields"]}
    assert left["applicantDetail.form.dob"] == "2001-03-14 (from the civil ID)"
    assert left["applicantDetail.form.ageOnDate"] == "23 years"
    assert left["applicantDetail.form.phone"] == "50000000"
    assert right["applicantDetail.form.graduationDate"] == "2024-06-15"
    assert right["applicantDetail.form.gpa"] == "3.20"


@pytest.mark.parametrize(
    "state, badge",
    [("Pending", "Pending"), ("Error", "Failed"), ("Resent", "Failed"), ("Approved", "Synced"), (None, "Synced")],
)
def test_the_oracle_badge_shows_oracles_workflow(state, badge):
    assert m.oracle_badge({"WF_CURRENT_STATUS": state}) == badge


def test_a_request_the_applicant_moved_on_from_is_history():
    row = {
        "WF_CURRENT_STATUS": "Error",
        "WF_PROCESS_TYPE": "Update Status",
        "CURRENT_VALUE": "Active Application",
        "PROPOSED_VALUE": "Suitable",
    }
    assert m.oracle_badge(dict(row, APPLICANT_STATUS="Active Application")) == "Failed"
    assert m.oracle_badge(dict(row, APPLICANT_STATUS="Not Selected")) == "Synced"
    assert m.oracle_note(dict(row, APPLICANT_STATUS="Not Selected")) is None
    vacancy_move = {
        "WF_CURRENT_STATUS": "Pending",
        "WF_PROCESS_TYPE": "Update Vacancy",
        "CURRENT_VALUE": "Vacancy A",
        "APPLICANT_STATUS": "Active Application",
    }
    assert m.oracle_badge(vacancy_move) == "Pending"


def test_the_badge_note_says_what_is_open_in_oracle():
    row = _applicant(
        WF_CURRENT_STATUS="Resent",
        WF_PROCESS_TYPE="Update Status",
        CURRENT_VALUE="Active Application",
        PROPOSED_VALUE="Unsuitable",
    )
    app = _imported(row)
    assert app["oracleSyncStatus"] == "Failed"
    assert app["kocState"]["workflow"]["note"] == (
        "Sent back to the screener in Oracle and not applied: Update Status (Active Application to Unsuitable)."
    )
    pending = m.oracle_note(dict(row, WF_CURRENT_STATUS="Pending"))
    assert pending == "Waiting for the reviewer in Oracle: Update Status (Active Application to Unsuitable)."
    assert m.oracle_note({"WF_CURRENT_STATUS": "Error"}) == "Oracle could not apply the latest request."


def test_the_fingerprint_changes_only_with_oracles_workflow():
    pending = {"WF_CURRENT_STATUS": "Pending", "PROPOSED_VALUE": "Suitable", "CREATION_DATE": "2026-12-03T10:00:00"}
    base = _imported(_applicant(**pending))
    again = _imported(_applicant(**pending, APP_MOBILE="51111111"))
    fingerprint = m.oracle_fingerprint(base["kocState"])
    assert fingerprint == m.oracle_fingerprint(again["kocState"])
    for change in (
        {"WF_CURRENT_STATUS": "Approved"},
        {"CREATION_DATE": "2026-12-04T08:00:00"},
        {"APPLICANT_STATUS": "Suitable"},
        {"GPA_STATUS": "Pending"},
    ):
        changed = _imported(_applicant(**{**pending, **change}))
        assert m.oracle_fingerprint(changed["kocState"]) != fingerprint, change
    assert m.oracle_fingerprint(json.loads(json.dumps(base["kocState"]))) == fingerprint


def test_oracle_state_is_kept_for_the_write_back():
    state = _imported(_applicant(WF_CURRENT_STATUS="Pending", PROPOSED_VALUE="Suitable"))["kocState"]
    assert state["workflow"]["status"] == "Pending" and state["workflow"]["proposedValue"] == "Suitable"
    assert state["gpa"]["gpa"] == "3.20" and state["gpa"]["qualificationType"] == "06 - Degree"
    assert [d["fileName"] for d in state["documents"]] == ["civil.pdf", "grades.pdf", "record.pdf"]


def _decided(badge="Synced", workflow=None, request=None, source="koc"):
    state = {"applicantStatus": "Active Application", "workflow": workflow or {}, "gpaWorkflow": {}}
    app = {"source": source, "oracleSyncStatus": badge, "kocState": state, "kocRequest": request or {}}
    if request is not None:
        request.setdefault("oracleBase", m.oracle_fingerprint(state))
    return app


@pytest.mark.parametrize(
    "app, decision",
    [
        (_decided(), "none"),
        (_decided(workflow={"status": "Pending", "current": True}, badge="Pending"), "waiting"),
        (_decided(workflow={"status": "Approved", "processType": "Update Status", "current": True}), "approved"),
        (_decided(workflow={"status": "Approved", "processType": "Update Status", "current": False}), "none"),
        (_decided(workflow={"status": "Resent", "current": True}, badge="Failed"), "sentBack"),
        (_decided(workflow={"status": "Error", "current": True}, badge="Failed"), "refused"),
        (
            _decided(
                badge="Pending",
                request={"role": "screener", "outcome": "accepted", "parts": {"status": {"outcome": "accepted"}}},
            ),
            "waiting",
        ),
        (
            _decided(
                badge="Failed",
                request={"role": "screener", "outcome": "refused", "parts": {"status": {"outcome": "refused"}}},
            ),
            "refused",
        ),
        (
            _decided(
                badge="Failed",
                request={"role": "screener", "outcome": "unknown", "parts": {"status": {"outcome": "unknown"}}},
            ),
            "noAnswer",
        ),
        (
            _decided(
                badge="Failed",
                request={"role": "screener", "outcome": "not_sent", "parts": {"status": {"outcome": "not_sent"}}},
            ),
            "notSent",
        ),
        (
            _decided(
                badge="Failed",
                request={
                    "role": "screener",
                    "outcome": "partly_accepted",
                    "parts": {"status": {"outcome": "accepted"}, "gpa": {"outcome": "refused"}},
                },
            ),
            "waiting",
        ),
        (
            _decided(
                badge="Failed",
                request={
                    "role": "reviewer",
                    "reviewerAction": "A",
                    "outcome": "partly_accepted",
                    "parts": {"status": {"outcome": "accepted"}, "gpa": {"outcome": "refused"}},
                },
            ),
            "approved",
        ),
        (
            _decided(
                badge="Failed",
                request={
                    "role": "screener",
                    "outcome": "refused",
                    "parts": {"status": {"outcome": "skipped"}, "gpa": {"outcome": "refused"}},
                },
            ),
            "refused",
        ),
        (_decided(source="local"), None),
    ],
)
def test_where_the_screeners_decision_stands(app, decision):
    assert m.oracle_decision(app) == decision


def test_a_request_koc_has_caught_up_with_gives_way_to_oracles_workflow():
    app = _decided(
        workflow={"status": "Approved", "processType": "Update Status", "current": True},
        request={"role": "screener", "outcome": "accepted", "oracleBase": "an older copy"},
    )
    assert m.oracle_decision(app) == "approved"


def _staged(status="Active Application", workflow=None, request=None, badge="Synced"):
    state = {"applicantStatus": status, "workflow": workflow or {}, "gpaWorkflow": {}}
    app = {"source": "koc", "oracleSyncStatus": badge, "kocState": state, "kocRequest": request or {}}
    if request is not None:
        request.setdefault("oracleBase", m.oracle_fingerprint(state))
    return app


SCREENED = {
    "proposedStatus": "Unsuitable",
    "at": "2026-12-07T08:00:00+00:00",
    "by": "sara@example.com",
    "comment": "Not Kuwaiti",
}
REVIEWED = {
    "action": "A",
    "proposedStatus": "Unsuitable",
    "at": "2026-12-07T09:00:00+00:00",
    "by": "omar@example.com",
    "comment": "Agreed",
}
PENDING_IN_ORACLE = {
    "status": "Pending",
    "current": True,
    "processType": "Update Status",
    "proposedValue": "Suitable",
    "requestedBy": "TNAJAR",
    "createdAt": "2026-12-06T10:00:00",
    "recruiterComment": "Fine",
}


def test_an_active_application_waits_for_screening():
    state = m.review_state(_staged())
    assert state["stage"] == "screening" and state["canScreen"] and state["verdict"] is None
    assert m.review_state(_staged(status=None))["stage"] == "screening"
    assert m.review_state({"source": "local"}) is None and m.stage_columns({"source": "local"}) == (None, None)


def test_a_verdict_sent_from_the_app_waits_for_review():
    app = _staged(
        badge="Pending",
        request={
            "role": "screener",
            "outcome": "accepted",
            "proposedStatus": "Unsuitable",
            "parts": {"status": {"outcome": "accepted"}},
            "decision": SCREENED,
        },
    )
    state = m.review_state(app)
    assert state["stage"] == "review" and state["verdict"] == "Unsuitable" and not state["canScreen"]
    assert state["oracleStatus"] == "Active Application"
    assert state["screening"] == {
        "by": "sara@example.com",
        "at": SCREENED["at"],
        "comment": "Not Kuwaiti",
        "inOracle": False,
    }
    assert m.stage_columns(app) == ("review", "sara@example.com")


def test_an_approved_verdict_is_reviewed():
    app = _staged(
        badge="Synced",
        request={
            "role": "reviewer",
            "reviewerAction": "A",
            "outcome": "accepted",
            "proposedStatus": "Unsuitable",
            "parts": {"status": {"outcome": "accepted"}},
            "decision": SCREENED,
            "review": REVIEWED,
        },
    )
    state = m.review_state(app)
    assert state["stage"] == "done" and state["outcome"] == "Unsuitable" and state["review"]["action"] == "A"
    assert state["screening"]["by"] == "sara@example.com" and state["review"]["by"] == "omar@example.com"
    assert m.stage_columns(app) == ("done", None)
    assert app["kocState"]["applicantStatus"] == "Active Application" and state["oracleStatus"] == "Unsuitable"
    synced = _staged(
        status="Unsuitable",
        request={
            "role": "reviewer",
            "reviewerAction": "A",
            "outcome": "accepted",
            "proposedStatus": "Unsuitable",
            "decision": SCREENED,
            "review": REVIEWED,
            "oracleBase": "an older copy",
        },
    )
    state = m.review_state(synced)
    assert state["stage"] == "done" and state["outcome"] == "Unsuitable" and state["review"]["by"] == "omar@example.com"


def test_a_verdict_sent_back_returns_to_screening():
    app = _staged(
        badge="Failed",
        request={
            "role": "reviewer",
            "reviewerAction": "SB",
            "outcome": "accepted",
            "proposedStatus": "Unsuitable",
            "parts": {"status": {"outcome": "accepted"}},
            "decision": None,
            "sentBack": dict(REVIEWED, action="SB", comment="Check the passport", screening=SCREENED),
        },
    )
    state = m.review_state(app)
    assert state["stage"] == "sentBack" and state["canScreen"] and state["verdict"] == "Unsuitable"
    assert state["review"]["action"] == "SB" and state["review"]["comment"] == "Check the passport"
    assert state["screening"]["by"] == "sara@example.com"


def test_a_review_oracle_did_not_accept_keeps_the_verdict_waiting():
    app = _staged(
        badge="Failed",
        request={
            "role": "reviewer",
            "reviewerAction": "A",
            "outcome": "refused",
            "proposedStatus": "Unsuitable",
            "parts": {"status": {"outcome": "refused", "message": "No pending request"}},
            "decision": SCREENED,
        },
    )
    state = m.review_state(app)
    assert state["stage"] == "review" and state["problem"]["kind"] == "refused"
    assert state["problem"]["message"] == "No pending request"


def test_steps_done_in_oracle_itself():
    waiting = m.review_state(_staged(workflow=PENDING_IN_ORACLE, badge="Pending"))
    assert waiting["stage"] == "review" and waiting["verdict"] == "Suitable"
    assert waiting["screening"] == {"by": "TNAJAR", "at": "2026-12-06T10:00:00", "comment": "Fine", "inOracle": True}
    assert m.stage_columns(_staged(workflow=PENDING_IN_ORACLE)) == ("review", "tnajar")
    resent = m.review_state(_staged(workflow=dict(PENDING_IN_ORACLE, status="Resent", approverComment="Redo")))
    assert resent["stage"] == "sentBack" and resent["review"]["comment"] == "Redo" and resent["review"]["inOracle"]
    refused = m.review_state(
        _staged(workflow={"status": "Error", "current": True, "note": "Oracle could not apply it."})
    )
    assert refused["stage"] == "screening" and refused["problem"]["message"] == "Oracle could not apply it."


@pytest.mark.parametrize(
    "status, can_screen",
    [("Not Selected", False), ("Suitable", False), ("Interview Passed", False), ("Correct Personal Data", True)],
)
def test_past_screening_in_oracle(status, can_screen):
    state = m.review_state(_staged(status=status))
    assert state["stage"] == "done" and state["outcome"] == status and state["review"] is None
    assert state["canScreen"] is can_screen


@pytest.mark.parametrize(
    "email, who, same",
    [
        ("sara@example.com", "sara@example.com", True),
        ("Sara@Example.com", " sara@example.com ", True),
        ("sara@example.com", "SARA", True),
        ("sara@example.com", "omar@example.com", False),
        ("sara@example.com", None, False),
        (None, "sara@example.com", False),
    ],
)
def test_who_sent_a_verdict(email, who, same):
    assert m.same_person(email, who) is same
