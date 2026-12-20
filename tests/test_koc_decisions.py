import asyncio
import json
from datetime import date, datetime, timezone

import httpx
import pytest

from talentdesk.adapters.outbound.koc.writeback import ApigeeWriteback
from talentdesk.adapters.outbound.postgres import local_hiring_store as store
from talentdesk.application.local_hiring import decisions as d
from talentdesk.domain.local_hiring.oracle import ACCEPTED, NOT_SENT, REFUSED, UNKNOWN
from talentdesk.koc_settings import KocSettings

TODAY = date(2026, 12, 3)
NOW = datetime(2026, 12, 3, 11, 5, tzinfo=timezone.utc)

LOOKUPS = {
    "statuses": ["Correct Personal Data", "Suitable", "Unsuitable"],
    "unsuitable_reasons": [
        {"english": "Age above 60", "arabic": "العمر فوق 60", "recruitment_type": "Local"},
        {"english": "Non Kuwaiti applicant", "arabic": "غير كويتي", "recruitment_type": "Local"},
    ],
    "countries": ["Egypt", "Kuwait", "United States"],
    "universities": [
        {"country": "Kuwait", "university": "Kuwait University"},
        {"country": "United States", "university": "Missouri University of Science and Technology"},
    ],
    "qualification_categories": ["BUSINESS", "ENGINEERING"],
    "qualification_types": [" 0A - Read and Write", "06 - Degree"],
    "qualification_majors": [
        {"major": "BUSINESS ADMINISTRATION", "category": "BUSINESS"},
        {"major": "Computer Science", "category": "ENGINEERING"},
    ],
}

GPA = {
    "gpa": "3.20",
    "gradCountry": "kuwait",
    "university": "kuwait university",
    "graduationDate": "2024-06-15",
    "qualificationType": "06 - degree",
    "qualificationCategory": "engineering",
    "qualificationMajor": "computer science",
}


def _applicant(**overrides):
    app = {
        "id": "app-1",
        "source": "koc",
        "kocAssignmentId": 1001,
        "kocVacancyId": 64664,
        "kocPersonId": 2001,
        "aiMatchPercent": 67,
        "extractedDocsData": {},
        "oracleSyncStatus": "Synced",
        "kocRequest": {},
        "kocState": {
            "applicantStatus": "Active Application",
            "workflow": {
                "status": None,
                "current": True,
                "processType": None,
                "proposedValue": None,
                "currentValue": None,
                "createdAt": None,
                "reason": None,
            },
            "gpaWorkflow": {"status": None, "proposedValue": None, "currentValue": None},
            "gpa": {
                "gpa": "3.20",
                "country": "Kuwait",
                "university": "Kuwait University",
                "graduationDate": "2024-06-15T00:00:00",
                "qualificationType": "06 - Degree",
                "qualificationCategory": "ENGINEERING",
                "qualificationMajor": "Computer Science",
            },
        },
    }
    app.update(overrides)
    return app


def _read(gpa="3.45 / 4.00", institution="Kuwait University", specialization="Computer Science"):
    return {
        "__hardcodedChecks": [],
        "koc-civil_id": {"extractedFields": {"gpa": "", "fullName": "x"}},
        "koc-transcript": {
            "extractedFields": {"gpa": gpa, "institution": institution, "specialization": specialization}
        },
    }


def _history_row(operation, role, outcome, record, created="2026-12-02T09:00:00+00:00", reviewer_action=None):
    return {
        "operation": operation,
        "role": role,
        "outcome": outcome,
        "record_json": record,
        "created_at": created,
        "reviewer_action": reviewer_action,
    }


def _waiting(applicant, proposed="Suitable", by="screener@example.com", **request):
    decision = {"proposedStatus": proposed, "at": "2026-12-03T09:00:00+00:00", "by": by, "comment": "Checked"}
    stored = {
        "role": "screener",
        "proposedStatus": proposed,
        "outcome": ACCEPTED,
        "by": by,
        "parts": {"status": {"outcome": ACCEPTED}},
        "oracleBase": d.mapping.oracle_fingerprint(applicant["kocState"]),
        "decision": decision,
        **request,
    }
    return dict(applicant, oracleSyncStatus="Pending", kocRequest=stored)


STATUS_SENT = {
    "assignmentId": 1001,
    "vacancyId": 64664,
    "proposedStatus": "Unsuitable",
    "recComment": None,
    "effectiveDate": "2026-12-01",
    "unsuitableReason": "Non Kuwaiti applicant",
    "reviewerAction": None,
    "aiScore": 40,
}
GPA_SENT = {
    "personId": 2001,
    "gpa": 3.45,
    "gradCountry": "Kuwait",
    "university": "Kuwait University",
    "graduationDate": "2024-06-15",
    "qualificationType": " 0A - Read and Write",
    "qualificationCategory": "ENGINEERING",
    "qualificationMajor": "Computer Science",
    "recComment": None,
    "reviewerAction": None,
}


def test_status_and_reason_take_kocs_own_spelling():
    assert d.check_status("suitable", None, LOOKUPS) == ("Suitable", None)
    assert d.check_status(" UNSUITABLE ", "non  kuwaiti applicant", LOOKUPS) == ("Unsuitable", "Non Kuwaiti applicant")


@pytest.mark.parametrize(
    "status, reason, problem",
    [
        ("Approved", None, "not one of KOC's statuses"),
        ("Unsuitable", None, "needs a reason"),
        ("Unsuitable", "Too tall", "needs a reason"),
        ("Suitable", "Age above 60", "only with Unsuitable"),
    ],
)
def test_status_rules(status, reason, problem):
    with pytest.raises(d.DecisionRefused, match=problem):
        d.check_status(status, reason, LOOKUPS)


def test_gpa_details_take_kocs_spelling():
    values = d.check_gpa(d.gpa_values(dict(GPA, qualificationType="0a - read and write")), LOOKUPS, today=TODAY)
    assert (values.grad_country, values.university) == ("Kuwait", "Kuwait University")
    assert values.qualification_type == " 0A - Read and Write"
    assert (values.qualification_category, values.qualification_major) == ("ENGINEERING", "Computer Science")


@pytest.mark.parametrize(
    "change, problem",
    [
        ({"university": "Missouri University of Science and Technology"}, "not in KOC's university list for Kuwait"),
        ({"gradCountry": "Egypt"}, "has no university in Egypt"),
        ({"gradCountry": "Atlantis"}, "not in KOC's country list"),
        ({"qualificationMajor": "BUSINESS ADMINISTRATION"}, "not in KOC's list for ENGINEERING"),
        ({"qualificationType": "Degree in Magic"}, "qualificationType"),
        ({"graduationDate": "2027-06-15"}, "in the future"),
    ],
)
def test_gpa_details_outside_kocs_lists_are_refused(change, problem):
    with pytest.raises(d.DecisionRefused, match=problem):
        d.check_gpa(d.gpa_values(dict(GPA, **change)), LOOKUPS, today=TODAY)


def test_gpa_values_say_what_is_missing():
    with pytest.raises(d.DecisionRefused) as caught:
        d.gpa_values({"gpa": "0", "graduationDate": "June"})
    for problem in (
        "gpa must be a number above 0",
        "graduationDate",
        "gradCountry is required",
        "qualificationMajor is required",
    ):
        assert problem in str(caught.value)


def test_the_draft_prefers_what_the_documents_say():
    draft = d.gpa_draft(_applicant(extractedDocsData=_read()), LOOKUPS)
    assert draft["values"]["gpa"] == "3.45" and draft["sources"]["gpa"] == "documents"
    assert draft["values"]["university"] == "Kuwait University" and draft["sources"]["university"] == "documents"
    assert draft["values"]["graduationDate"] == "2024-06-15" and draft["sources"]["graduationDate"] == "oracle"
    assert draft["readFromDocuments"] and draft["missing"] == []


def test_the_draft_keeps_oracles_values_where_the_documents_name_nothing_in_kocs_lists():
    draft = d.gpa_draft(
        _applicant(extractedDocsData=_read(institution="Unknown College", specialization="Poetry")), LOOKUPS
    )
    assert draft["sources"]["university"] == "oracle" and draft["sources"]["qualificationMajor"] == "oracle"
    assert d.gpa_draft(_applicant(), LOOKUPS)["readFromDocuments"] is False
    assert d.gpa_draft(_applicant(extractedDocsData=_read(gpa="85%")), LOOKUPS)["values"]["gpa"] == "85"


def test_the_first_decision_sends_the_status_and_the_gpa():
    plan = d.plan_decision(_applicant(extractedDocsData=_read()), d.Decision("suitable"), LOOKUPS, [], today=TODAY)
    assert [(c.part, c.operation, c.flag) for c in plan.calls] == [
        ("status", "UpdateStatus", "S"),
        ("gpa", "UpdateGPA", "S"),
    ]
    status, gpa = (c.record.to_json() for c in plan.calls)
    assert status == {
        "assignmentId": 1001,
        "vacancyId": 64664,
        "proposedStatus": "Suitable",
        "recComment": None,
        "effectiveDate": "2026-12-03",
        "unsuitableReason": None,
        "reviewerAction": None,
        "aiScore": 67.0,
    }
    assert gpa["personId"] == 2001 and gpa["gpa"] == 3.45 and gpa["reviewerAction"] is None
    assert plan.skipped == ()


@pytest.mark.parametrize(
    "applicant, decision, history, why",
    [
        (_applicant(), d.Decision("Suitable"), [], "No GPA has been read"),
        (
            _applicant(extractedDocsData=_read()),
            d.Decision("Suitable"),
            [_history_row("UpdateGPA", "S", ACCEPTED, {})],
            "waiting for the reviewer",
        ),
        (
            _applicant(extractedDocsData=_read()),
            d.Decision("Suitable"),
            [_history_row("UpdateGPA", "R", ACCEPTED, {}, reviewer_action="A")],
            "reviewer approved the GPA",
        ),
        (
            _applicant(
                extractedDocsData=_read(), kocState={**_applicant()["kocState"], "gpaWorkflow": {"status": "Pending"}}
            ),
            d.Decision("Suitable"),
            [],
            "already has a GPA request",
        ),
        (_applicant(extractedDocsData=_read()), d.Decision("Suitable", send_gpa=False), [], "Not asked for"),
        (
            _applicant(extractedDocsData=_read(institution="Missouri University of Science and Technology")),
            d.Decision("Suitable"),
            [],
            None,
        ),
    ],
)
def test_when_the_gpa_stays_behind(applicant, decision, history, why):
    plan = d.plan_decision(applicant, decision, LOOKUPS, history, today=TODAY)
    if why is None:
        assert [c.part for c in plan.calls] == ["status", "gpa"]
        assert plan.calls[1].record.grad_country == "United States"
        return
    assert [c.part for c in plan.calls] == ["status"]
    [(part, reason)] = plan.skipped
    assert part == "gpa" and why in reason


def test_a_gpa_the_reviewer_sent_back_goes_again_with_the_new_verdict():
    history = [
        _history_row("UpdateGPA", "S", REFUSED, {}, created="2026-12-02T11:00:00+00:00"),
        _history_row("UpdateGPA", "R", ACCEPTED, {}, created="2026-12-02T10:00:00+00:00", reviewer_action="SB"),
        _history_row(
            "UpdateStatus", "R", ACCEPTED, STATUS_SENT, created="2026-12-02T10:00:00+00:00", reviewer_action="SB"
        ),
        _history_row("UpdateGPA", "S", ACCEPTED, {}),
        _history_row("UpdateStatus", "S", ACCEPTED, STATUS_SENT),
    ]
    plan = d.plan_decision(_applicant(extractedDocsData=_read()), d.Decision("Suitable"), LOOKUPS, history, today=TODAY)
    assert [c.part for c in plan.calls] == ["status", "gpa"] and plan.skipped == ()
    only_status = [
        _history_row("UpdateStatus", "R", ACCEPTED, STATUS_SENT, reviewer_action="SB"),
        _history_row("UpdateStatus", "S", ACCEPTED, STATUS_SENT),
    ]
    plan = d.plan_decision(
        _applicant(extractedDocsData=_read()), d.Decision("Suitable"), LOOKUPS, only_status, today=TODAY
    )
    assert [c.part for c in plan.calls] == ["status", "gpa"]


def test_no_ai_score_goes_for_an_applicant_the_ai_did_not_evaluate():
    plan = d.plan_decision(
        _applicant(aiMatchStatus="Not evaluated", aiMatchPercent=0),
        d.Decision("Suitable", send_gpa=False),
        LOOKUPS,
        [],
        today=TODAY,
    )
    assert plan.calls[0].record.to_json()["aiScore"] is None


def test_the_screener_can_send_the_gpa_they_confirmed():
    plan = d.plan_decision(_applicant(), d.Decision("Suitable", gpa=d.gpa_values(GPA)), LOOKUPS, [], today=TODAY)
    assert plan.calls[1].record.university == "Kuwait University"
    with pytest.raises(d.DecisionRefused, match="university"):
        d.plan_decision(
            _applicant(),
            d.Decision("Suitable", gpa=d.gpa_values(dict(GPA, university="Nowhere"))),
            LOOKUPS,
            [],
            today=TODAY,
        )
    asked = d.plan_decision(_applicant(), d.Decision("Suitable", send_gpa=True), LOOKUPS, [], today=TODAY)
    assert str(asked.calls[1].record.gpa) == "3.20"


@pytest.mark.parametrize(
    "applicant, decision, problem",
    [
        (_applicant(source="local"), d.Decision("Suitable"), "Only applicants brought in from KOC"),
        (_applicant(kocPersonId=None), d.Decision("Suitable"), "no KOC assignment"),
        (_applicant(), d.Decision("Suitable", comment="ممتاز"), "English"),
        (_applicant(), d.Decision("Suitable", comment="x" * 2001), "longer than"),
    ],
)
def test_a_decision_that_cannot_be_sent_is_refused(applicant, decision, problem):
    with pytest.raises(d.DecisionRefused, match=problem):
        d.plan_decision(applicant, decision, LOOKUPS, [], today=TODAY)


def test_the_review_answers_what_the_screener_sent_from_this_app():
    history = [
        _history_row("UpdateGPA", "S", ACCEPTED, GPA_SENT),
        _history_row("UpdateStatus", "S", ACCEPTED, STATUS_SENT),
    ]
    plan = d.plan_review(_waiting(_applicant(), "Unsuitable"), d.Review("A", "checked"), history, today=TODAY)
    status, gpa = (c.record.to_json() for c in plan.calls)
    assert [c.flag for c in plan.calls] == ["R", "R"]
    assert status["proposedStatus"] == "Unsuitable" and status["unsuitableReason"] == "Non Kuwaiti applicant"
    assert status["effectiveDate"] == "2026-12-01" and status["reviewerAction"] == "A" and status["aiScore"] is None
    assert status["recComment"] == "checked"
    assert gpa["qualificationType"] == " 0A - Read and Write" and gpa["gpa"] == 3.45 and gpa["reviewerAction"] == "A"


def test_a_review_without_a_gpa_request_says_nothing_of_the_gpa():
    history = [_history_row("UpdateStatus", "S", ACCEPTED, STATUS_SENT)]
    plan = d.plan_review(_waiting(_applicant(), "Unsuitable"), d.Review("A", "checked"), history, today=TODAY)
    assert [c.part for c in plan.calls] == ["status"] and plan.skipped == ()


def test_the_review_of_a_request_made_in_oracle_itself():
    state = _applicant()["kocState"]
    applicant = _applicant(
        kocState={
            **state,
            "workflow": {
                **state["workflow"],
                "status": "Pending",
                "processType": "Update Status",
                "proposedValue": "Suitable",
            },
            "gpaWorkflow": {"status": "Pending"},
        }
    )
    plan = d.plan_review(applicant, d.Review("SB"), [], today=TODAY)
    assert [c.part for c in plan.calls] == ["status"]
    assert plan.calls[0].record.proposed_status == "Suitable" and plan.calls[0].record.reviewer_action == "SB"
    assert "review it in Oracle" in dict(plan.skipped)["gpa"]


def test_nothing_waiting_means_nothing_to_review():
    answered = [
        _history_row("UpdateStatus", "R", ACCEPTED, STATUS_SENT, "2026-12-03T08:00:00+00:00"),
        _history_row("UpdateStatus", "S", ACCEPTED, STATUS_SENT),
    ]
    for history in ([], answered, [_history_row("UpdateStatus", "S", REFUSED, STATUS_SENT)]):
        with pytest.raises(d.NothingToReview):
            d.plan_review(_applicant(), d.Review("A"), history, today=TODAY)
    with pytest.raises(d.DecisionRefused, match="A \\(approve\\) or SB"):
        d.plan_review(_applicant(), d.Review("X"), [], today=TODAY)


def _plan(role="S", action=None, comment=None):
    return d.Plan(role, "Suitable", action, comment, (), ())


@pytest.mark.parametrize(
    "plan, status, gpa, badge, words",
    [
        (_plan(), d.PartResult("status", ACCEPTED), None, "Pending", "waiting for review"),
        (
            _plan(),
            d.PartResult("status", REFUSED, "Another request already exists and is currently pending"),
            None,
            "Pending",
            "already has a request",
        ),
        (
            _plan(),
            d.PartResult("status", REFUSED, "Applicant Status is Unsuitable"),
            None,
            "Failed",
            "Applicant Status is Unsuitable",
        ),
        (_plan(), d.PartResult("status", UNKNOWN, "No answer in time"), None, "Failed", "Sending it again is safe"),
        (_plan(), d.PartResult("status", NOT_SENT, "The gateway refused the API key"), None, "Failed", "Not sent"),
        (
            _plan(),
            d.PartResult("status", ACCEPTED),
            d.PartResult("gpa", REFUSED, "Invalid university"),
            "Failed",
            "Oracle did not accept the GPA request: Invalid university",
        ),
        (
            _plan("R", "A"),
            d.PartResult("status", ACCEPTED),
            d.PartResult("gpa", ACCEPTED),
            "Synced",
            "Oracle now has Suitable",
        ),
        (
            _plan("R", "SB", "Transcript unreadable"),
            d.PartResult("status", ACCEPTED),
            None,
            "Failed",
            "Transcript unreadable",
        ),
        (_plan("R", "A"), None, d.PartResult("gpa", ACCEPTED), None, "approved the GPA request"),
    ],
)
def test_the_badge_says_where_the_request_stands(plan, status, gpa, badge, words):
    results = {r.part: r for r in (status, gpa) if r is not None}
    got, _, note = d.outcome_badge(plan, results)
    assert got == badge and words in note


SETTINGS = KocSettings(
    writeback_enabled=True,
    apigee_api_key="test-key",
    screener_id="screener@example.com",
    source_enabled=True,
    bq_project="test-project",
)


class FakeStore:
    def __init__(self, applicant, history=()):
        self.applicant, self.history = applicant, list(history)
        self.claimed, self.rows, self.saved = False, [], None

    async def claim_applicant(self, job_id, applicant_id):
        if self.claimed:
            return False
        self.claimed = True
        return True

    async def release_applicant(self, job_id, applicant_id):
        self.claimed = False

    async def get_applicant(self, job_id, applicant_id, owner_user_id):
        return dict(self.applicant)

    async def request_history(self, applicant_id, limit=50):
        return list(self.history)

    async def record_sending(self, **row):
        request_id = f"orq-{len(self.rows) + 1}"
        self.rows.append(dict(row, id=request_id, outcome="sending"))
        return request_id

    async def record_answer(self, request_id, **answer):
        next(r for r in self.rows if r["id"] == request_id).update(answer)

    async def save_request_state(self, job_id, applicant_id, *, badge, time_label, state, status_fields=None):
        self.saved = {"badge": badge, "time_label": time_label, "state": state, "status_fields": status_fields}
        updated = dict(self.applicant, kocRequest=state)
        if badge:
            updated.update(oracleSyncStatus=badge, oracleSyncTime=time_label)
        return updated


def _gateway(*answers):
    queue, seen = list(answers), []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content), request.headers["x-api-key"]))
        status, body = queue.pop(0)
        return httpx.Response(status, json=body)

    return ApigeeWriteback(SETTINGS, client=httpx.AsyncClient(transport=httpx.MockTransport(handler))), seen


def _status_reply(status="S", message=None):
    return {
        "UpdateStatusOutput": json.dumps(
            {"applicants": [{"assignmentId": 1001, "vacancyId": 64664, "status": status, "errorMessage": message}]}
        )
    }


def _gpa_reply(status="S", message=None):
    return {
        "UpdateGPAOutput": json.dumps({"applicants": [{"personId": 2001, "status": status, "errorMessage": message}]})
    }


SENDER = "anna@example.com"


def _decide(fake_store, client, decision=d.Decision("Suitable"), sender=SENDER):
    def build(applicant, history):
        return d.plan_decision(applicant, decision, LOOKUPS, history, today=TODAY)

    return asyncio.run(
        d.submit(
            "job-1",
            "app-1",
            "owner",
            build,
            settings=SETTINGS,
            client=client,
            store=fake_store,
            requested_by=sender,
            oracle_user=sender,
            now=lambda: NOW,
        )
    )


def test_an_accepted_decision_waits_for_the_reviewer():
    fake = FakeStore(_applicant(extractedDocsData=_read()))
    client, seen = _gateway((200, _status_reply()), (200, _gpa_reply()))
    result = _decide(fake, client)
    assert result["outcome"] == ACCEPTED and result["badge"] == "Pending"
    assert [(r["part"], r["outcome"]) for r in fake.rows] == [("status", ACCEPTED), ("gpa", ACCEPTED)]
    assert all(r["requested_by"] == SENDER and r["screener_id"] == SENDER for r in fake.rows)
    assert fake.saved["time_label"] == "Sent to Oracle · Dec 03, 14:05"
    assert fake.saved["status_fields"] is None
    assert fake.saved["state"]["decision"]["proposedStatus"] == "Suitable"
    assert fake.saved["state"]["oracleBase"]
    [(op1, body1, key), (op2, body2, _)] = seen
    assert (op1, op2) == ("UpdateStatus", "UpdateGPA") and key == "test-key"
    inner = json.loads(body1["UpdateStatusInput"])
    assert inner["screenerId"] == SENDER and inner["screenerReviewerFlag"] == "S"
    assert json.loads(body2["UpdateGPAInput"])["screenerId"] == SENDER
    assert json.loads(body2["UpdateGPAInput"])["applicants"][0]["personId"] == 2001
    assert fake.saved["state"]["decision"]["by"] == SENDER
    assert not fake.claimed


def test_nothing_is_sent_without_the_email_of_the_person_logged_in():
    fake = FakeStore(_applicant())
    client, seen = _gateway()
    for sender in (None, "", "  "):
        with pytest.raises(d.DecisionRefused, match="no email address"):
            _decide(fake, client, sender=sender)
    assert seen == [] and fake.rows == [] and not fake.claimed


def test_a_refused_status_keeps_the_gpa_back():
    fake = FakeStore(_applicant(extractedDocsData=_read()))
    client, seen = _gateway(
        (200, _status_reply("E", "Applicant Status is Unsuitable, cannot process update status request"))
    )
    result = _decide(fake, client)
    assert len(seen) == 1 and result["outcome"] == REFUSED and result["badge"] == "Failed"
    gpa = next(p for p in result["parts"] if p["part"] == "gpa")
    assert gpa["outcome"] == "skipped" and "did not accept the status request" in gpa["message"]
    assert fake.saved["status_fields"] is None and fake.saved["state"]["decision"] is None


def test_no_answer_in_time_is_unknown_and_says_resending_is_safe():
    fake = FakeStore(_applicant())
    fault = {
        "fault": {
            "faultstring": "Gateway Timeout",
            "detail": {"errorcode": "messaging.adaptors.http.flow.GatewayTimeout"},
        }
    }
    result = _decide(fake, _gateway((504, fault))[0])
    assert result["outcome"] == UNKNOWN and result["badge"] == "Failed" and "safe" in result["note"]
    assert fake.rows[0]["outcome"] == UNKNOWN and fake.rows[0]["http_status"] == 504


def test_one_request_at_a_time_per_applicant():
    fake = FakeStore(_applicant())
    fake.claimed = True
    client, seen = _gateway()
    with pytest.raises(d.ApplicantBusy):
        _decide(fake, client)
    assert seen == [] and fake.rows == []


def test_a_refused_plan_sends_nothing_and_frees_the_applicant():
    fake = FakeStore(_applicant())
    client, seen = _gateway()
    with pytest.raises(d.DecisionRefused):
        _decide(fake, client, d.Decision("Unsuitable"))
    assert seen == [] and not fake.claimed


def _review(fake_store, client, action, reviewer="reviewer@example.com", comment="Looked at the documents"):
    def build(applicant, rows):
        return d.plan_review(applicant, d.Review(action, comment), rows, today=TODAY, reviewer=reviewer)

    return asyncio.run(
        d.submit(
            "job-1",
            "app-1",
            "owner",
            build,
            settings=SETTINGS,
            client=client,
            store=fake_store,
            requested_by=reviewer,
            oracle_user=reviewer,
            now=lambda: NOW,
        )
    )


def test_a_confirmed_review_is_synced():
    history = [
        _history_row("UpdateStatus", "S", ACCEPTED, dict(STATUS_SENT, proposedStatus="Suitable", unsuitableReason=None))
    ]
    applicant = _waiting(_applicant())
    fake = FakeStore(applicant, history)
    client, seen = _gateway((200, _status_reply()))
    result = _review(fake, client, "A")
    assert result["badge"] == "Synced" and fake.saved["time_label"] == "Approved in Oracle · Dec 03, 14:05"
    inner = json.loads(seen[0][1]["UpdateStatusInput"])
    assert inner["screenerReviewerFlag"] == "R" and inner["screenerId"] == "reviewer@example.com"
    assert fake.saved["state"]["decision"] == applicant["kocRequest"]["decision"]
    assert (
        fake.saved["state"]["review"]["action"] == "A" and fake.saved["state"]["review"]["by"] == "reviewer@example.com"
    )
    assert fake.saved["status_fields"] is None


def test_the_screener_cannot_review_their_own_verdict():
    history = [
        dict(
            _history_row("UpdateStatus", "S", ACCEPTED, dict(STATUS_SENT, proposedStatus="Suitable")),
            requested_by="screener@example.com",
            screener_id="screener@example.com",
        )
    ]
    for me in ("screener@example.com", " Screener@Example.com "):
        fake = FakeStore(_waiting(_applicant()), history)
        client, seen = _gateway()
        with pytest.raises(d.NotYourReview):
            _review(fake, client, "A", reviewer=me)
        assert seen == [] and not fake.claimed
    state = _applicant()["kocState"]
    in_oracle = _applicant(
        kocState={
            **state,
            "workflow": {
                **state["workflow"],
                "status": "Pending",
                "processType": "Update Status",
                "proposedValue": "Suitable",
                "requestedBy": "SCREENER",
            },
        }
    )
    with pytest.raises(d.NotYourReview):
        d.plan_review(in_oracle, d.Review("A"), [], today=TODAY, reviewer="screener@example.com")
    assert d.plan_review(in_oracle, d.Review("A"), [], today=TODAY, reviewer="reviewer@example.com").calls


def test_the_first_review_counts():
    history = [
        _history_row("UpdateStatus", "S", ACCEPTED, dict(STATUS_SENT, proposedStatus="Suitable", unsuitableReason=None))
    ]
    fake = FakeStore(_waiting(_applicant()), history)
    _review(fake, _gateway((200, _status_reply()))[0], "A")
    state = _applicant()["kocState"]
    second = dict(
        fake.applicant,
        kocRequest=fake.saved["state"],
        kocState={
            **state,
            "workflow": {
                **state["workflow"],
                "status": "Pending",
                "processType": "Update Status",
                "proposedValue": "Suitable",
            },
        },
    )
    second["kocRequest"]["oracleBase"] = d.mapping.oracle_fingerprint(second["kocState"])
    with pytest.raises(d.NothingToReview, match="already approved by reviewer@example.com"):
        d.plan_review(second, d.Review("SB"), [], today=TODAY, reviewer="third@example.com")


def test_a_new_verdict_waits_until_the_last_one_is_reviewed():
    with pytest.raises(d.NotScreenable, match="already waiting for review"):
        d.plan_decision(
            _waiting(_applicant()), d.Decision("Unsuitable", "Non Kuwaiti applicant"), LOOKUPS, [], today=TODAY
        )
    past = _applicant(kocState={**_applicant()["kocState"], "applicantStatus": "Not Selected"})
    with pytest.raises(d.NotScreenable, match="Not Selected"):
        d.plan_decision(past, d.Decision("Suitable"), LOOKUPS, [], today=TODAY)
    more_info = _applicant(kocState={**_applicant()["kocState"], "applicantStatus": "Correct Personal Data"})
    assert d.plan_decision(more_info, d.Decision("Suitable"), LOOKUPS, [], today=TODAY).calls


def test_a_send_back_withdraws_the_screeners_decision_and_restores_the_ai_verdict():
    history = [
        _history_row("UpdateStatus", "S", ACCEPTED, dict(STATUS_SENT, proposedStatus="Suitable", unsuitableReason=None))
    ]
    ai = {"status": "review", "aiMatchStatus": "Matching pending documents"}
    applicant = _waiting(_applicant(status="matching", aiMatchStatus="Matching"), aiVerdict=ai)
    fake = FakeStore(applicant, history)
    client, seen = _gateway((200, _status_reply()))
    _review(fake, client, "SB", comment="Transcript unreadable")
    state = fake.saved["state"]
    assert state["decision"] is None and state["review"]["action"] == "SB"
    assert state["sentBack"]["proposedStatus"] == "Suitable" and state["sentBack"]["by"] == "reviewer@example.com"
    assert state["sentBack"]["screening"]["by"] == "screener@example.com"
    assert fake.saved["status_fields"] == ("review", "Matching pending documents")
    assert fake.saved["time_label"] == "Sent back to screening · Dec 03, 14:05"


def test_the_history_shows_a_call_that_never_got_its_answer_as_unknown():
    row = {
        "id": "orq-1",
        "outcome": "sending",
        "role": "S",
        "created_at": datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc),
    }
    entry = d.history_entry(row, now=NOW, stale_after_seconds=180)
    assert entry["outcome"] == UNKNOWN and entry["role"] == "screener"
    fresh = d.history_entry(dict(row, created_at=NOW), now=NOW, stale_after_seconds=180)
    assert fresh["outcome"] == "sending"


def test_a_sync_keeps_the_badge_until_kocs_copy_moves_on():
    state = _applicant()["kocState"]
    fingerprint = d.mapping.oracle_fingerprint(state)
    waiting = store.sync_fields(False, {"oracleBase": fingerprint}, state)
    assert store._BADGE_SQL not in waiting and store._DECISION_FIELDS_SQL in waiting
    moved = dict(state, applicantStatus="Suitable")
    assert store._BADGE_SQL in store.sync_fields(False, {"oracleBase": fingerprint}, moved)
    decided = store.sync_fields(False, {"oracleBase": fingerprint, "decision": {"proposedStatus": "Suitable"}}, moved)
    assert store._DECISION_FIELDS_SQL not in decided and store._CHECK_FIELDS_SQL in decided
    checked = store.sync_fields(True, {}, state)
    assert checked == [store._ORACLE_FIELDS_SQL, store._STAGE_SQL, store._BADGE_SQL]


def test_the_ai_verdict_is_kept_when_a_decision_overwrites_the_list_status():
    ai = {"status": "not_matching", "aiMatchStatus": "Not matching"}
    assert d.ai_verdict(dict(ai), {}) == ai
    after_suitable = {"status": "matching", "aiMatchStatus": "Matching"}
    previous = {"decision": {"proposedStatus": "Suitable"}, "aiVerdict": ai}
    assert d.ai_verdict(after_suitable, previous) == ai
    rechecked = {"status": "review", "aiMatchStatus": "Matching pending documents"}
    assert d.ai_verdict(rechecked, previous) == rechecked
