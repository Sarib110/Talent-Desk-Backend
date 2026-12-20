import asyncio
import json

import pytest

from talentdesk.application.assistant import page_chat as page_talk
from talentdesk.application.assistant.chat.engine import Turn, run_turn
from talentdesk.application.errors import InvalidRequest, NotFound
from talentdesk.application.ports.chat_store import InMemoryChatStore
from tests.fakes import ScriptedStreamLLM

APPLICANT = {
    "id": "app-1",
    "name": "Jane Doe",
    "civilId": "290010112345",
    "specialization": "Mechanical Engineering",
    "institution": "Kuwait University",
    "gpa": "3.20",
    "appliedAt": "Nov 04, 2024",
    "source": "hr",
    "oracleSyncStatus": "Pending",
    "oracleSyncTime": "Nov 05, 2024 · 10:20",
    "status": "review",
    "aiMatchStatus": "Matching pending documents",
    "aiMatchPercent": 50,
    "aiSummaryText": "Meets the GPA.",
    "attachedCount": 2,
    "totalAttachments": 3,
    "intactCount": 1,
    "reviewCount": 1,
    "missingCount": 1,
    "reviewState": {"stage": "review", "verdict": "Suitable", "screening": {"by": "sara@example.com"}},
    "requirements": [
        {"id": "hr-min-gpa", "label": "Minimum GPA 2.00", "passed": True, "severity": "ok"},
        {"id": "hr-max-age", "label": "Maximum age 36", "passed": False, "severity": "warning"},
        {"id": "hr-degree", "label": "Bachelor's degree", "passed": False, "severity": "error"},
        {"id": "__identity_consistency__", "label": "Identity check", "passed": False, "severity": "error"},
    ],
}
JOB = {
    "id": "job-1",
    "subtitle": "Production Mechanics Nov24",
    "campaignTitle": "UD-UT Advert. OCT 2024",
    "referenceCode": "Oracle 3754644/64664",
    "companyName": "Example Company",
    "status": "Active",
    "applicationPeriod": "Nov 04 – Nov 18, 2024",
    "createdAt": "2024-11-04",
    "source": "hr",
    "hrAdvertId": 3754644,
    "hrVacancyId": 64664,
    "requirements": [{"id": "hr-min-gpa", "label": "Minimum GPA 2.00"}],
    "requiredDocuments": [{"id": "civil", "title": "Civil ID"}],
    "applicants": [
        APPLICANT,
        dict(
            APPLICANT,
            id="app-2",
            name="John Roe",
            status="matching",
            aiMatchStatus="Matching",
            oracleSyncStatus="Synced",
            requirements=[],
            reviewState={
                "stage": "done",
                "verdict": "Suitable",
                "outcome": "Suitable",
                "review": {"action": "A", "by": "omar@example.com"},
            },
        ),
    ],
}
CANDIDATE = {
    "id": "cand-1",
    "nameEn": "Yousef Ahmad",
    "nameAr": "يوسف أحمد",
    "position": "Mechanical Production",
    "oracleId": "ORC-55120",
    "hiredAt": "Nov 02, 2026",
    "startDate": "Nov 23, 2026",
    "pushedAt": None,
    "status": "Overdue",
    "source": "hr",
    "oracleFields": [{"labelKey": "onboardingDetail.fields.civilId", "value": "290010112345"}],
    "documents": [
        {
            "id": "civil-id",
            "titleKey": "onboardingDetail.docs.civilId",
            "fileName": "civil_id.pdf",
            "state": "completed",
            "extractedFields": [
                {
                    "labelKey": "onboardingDetail.fields.passportExpiry",
                    "value": "2027-01-01",
                    "discrepancy": {"oracleValue": "2026-01-01", "documentValue": "2027-01-01", "resolved": False},
                }
            ],
        },
        {
            "id": "passport",
            "titleKey": "onboardingDetail.docs.passport",
            "fileName": "passport.pdf",
            "state": "missing",
            "extractedFields": [
                {
                    "labelKey": "onboardingDetail.fields.dob",
                    "value": "1999-01-01",
                    "discrepancy": {"oracleValue": "1998-01-01", "documentValue": "1999-01-01"},
                }
            ],
        },
    ],
}
BATCH = {
    "id": "batch-1",
    "batchName": "Engineers Q4",
    "batchCode": "B-12",
    "position": "Engineer",
    "status": "Needs Review",
    "successRate": 92,
    "avgConfidence": 87.5,
    "createdAt": "2026-11-20",
    "createdBy": "Sarah Admin",
    "cvsList": [
        {
            "id": "cv-1",
            "cvName": "jane.pdf",
            "candidate": "Jane Doe",
            "status": "Needs Review",
            "confidence": 71,
            "extractedFields": 9,
            "totalFields": 12,
            "foundCount": 2,
            "interviewsCount": 1,
        },
        {
            "id": "cv-2",
            "cvName": "john.pdf",
            "candidate": "John Roe",
            "status": "Confirmed",
            "confidence": 95,
            "extractedFields": 12,
            "totalFields": 12,
        },
    ],
}


def _async(value):
    async def call(*args, **kwargs):
        return value

    return call


def test_a_job_lists_its_applicants_as_its_table_does():
    facts = page_talk.job_facts(JOB)
    assert facts["Job post"]["Title"] == "Production Mechanics Nov24"
    assert facts["Job post"]["Required documents"] == ["Civil ID"]
    assert "advert 3754644, vacancy 64664" in facts["Job post"]["From (not shown on the page)"]
    jane = facts["Applicants"][0]
    assert jane["Applicant"] == "Jane Doe" and jane["AI match"] == "Matching pending documents · 50%"
    assert jane["Status"] == "Waiting for review · screening verdict Suitable, sent by sara@example.com"
    assert jane["Documents"] == "2 of 3 attached: 1 intact, 1 need a check, 1 missing"
    assert "Oracle sync" not in jane
    assert jane["Requirements not met"] == ["Bachelor's degree"]
    assert jane["Requirements that need review"] == ["Maximum age 36"]
    assert facts["Applicants listed"] == 2
    assert facts["Applicants by AI match"] == {"Matching pending documents": 1, "Matching": 1}


@pytest.mark.parametrize(
    "app, status",
    [
        (
            dict(APPLICANT, reviewState={"stage": "screening", "oracleStatus": "Active Application"}),
            "Waiting for screening",
        ),
        (
            dict(APPLICANT, reviewState={"stage": "sentBack", "verdict": "Correct Personal Data"}),
            "Sent back to screening · the verdict was More information needed",
        ),
        (
            dict(APPLICANT, reviewState={"stage": "done", "outcome": "Unsuitable", "review": {"action": "A"}}),
            "Reviewed · Unsuitable",
        ),
        (dict(APPLICANT, reviewState={"stage": "done", "outcome": "Suitable"}), "Reviewed in Oracle · Suitable"),
        (
            dict(APPLICANT, reviewState={"stage": "done", "outcome": "Not Selected"}),
            "Past screening · Not Selected in Oracle",
        ),
        (
            dict(APPLICANT, reviewState={"stage": "review", "verdict": "Suitable", "problem": {"kind": "refused"}}),
            "Waiting for review · screening verdict Suitable · the last request was not accepted by Oracle",
        ),
        (dict(APPLICANT, source="local", oracleSyncStatus="Synced"), "Approved in the app (not in Oracle)"),
        (dict(APPLICANT, source="local", oracleSyncStatus="Pending"), "Added in this app (not in Oracle)"),
    ],
)
def test_the_status_column_says_where_screening_and_review_stand(app, status):
    assert page_talk.screening_status(app) == status


def test_the_job_list_counts_applicants_by_ai_match():
    [row] = page_talk.jobs_facts([JOB])["Job posts"]
    assert row["Job"] == "Production Mechanics Nov24" and row["Applicants"] == 2
    assert row["Applicants by AI match"] == {"Matching pending documents": 1, "Matching": 1}


ADVERT_JOBS = [
    dict(
        JOB,
        applicants=[],
        department="Production Operations",
        open=True,
        opensOn="2026-11-04",
        closesOn="2026-12-18",
        applicantStats={"total": 8, "toScreen": 3, "waitingReview": 1, "sentBack": 1},
    ),
    dict(
        JOB,
        id="job-2",
        subtitle="Accountant",
        hrVacancyId=63607,
        referenceCode="Oracle 3754644/63607",
        applicants=[],
        open=False,
        opensOn="2026-10-01",
        closesOn="2026-11-30",
        applicantStats={"total": 2, "toScreen": 1},
    ),
    dict(
        JOB,
        id="job-3",
        subtitle="Driller",
        hrAdvertId=None,
        hrVacancyId=70001,
        referenceCode="Oracle 70001",
        campaignTitle="No advert in Oracle",
        applicants=[],
        applicantStats={"total": 1},
    ),
    dict(
        JOB,
        id="job-4",
        subtitle="Nurse",
        source="local",
        hrAdvertId=None,
        hrVacancyId=None,
        campaignTitle="  Medical Staff / 2026 ",
        referenceCode="REF-1",
        applicationPeriod="1 Dec to 9 Dec",
        applicants=[],
        status="In Progress",
        applicantStats={"total": 4},
    ),
]


@pytest.mark.parametrize(
    "job, key",
    [
        ({"hrAdvertId": 3754644, "source": "hr"}, "3754644"),
        ({"hrAdvertId": None, "source": "hr", "campaignTitle": "No advert in Oracle"}, "hr-none"),
        ({"source": "local", "campaignTitle": "  Medical Staff / 2026 "}, "local-medical%20staff%20%2F%202026"),
        ({"campaignTitle": "it's (fine)!"}, "local-it's%20(fine)!"),
        ({"source": "local", "campaignTitle": " "}, "local-untitled"),
    ],
)
def test_an_adverts_key_is_the_frontends(job, key):
    assert page_talk.advert_key(job) == key
    assert page_talk.ADVERT_KEY.fullmatch(key)


def test_the_local_hiring_page_lists_its_adverts_then_their_jobs():
    facts = page_talk.jobs_facts(ADVERT_JOBS)
    hr, none, local = facts["Adverts"]
    assert facts["Adverts listed"] == 3 and facts["Job posts listed"] == 4
    assert hr["Advert"] == "UD-UT Advert. OCT 2024 (Oracle advert 3754644)"
    assert hr["Jobs"] == 2 and hr["Applicants"] == 10
    assert hr["Waiting for screening"] == 4 and hr["Waiting for review"] == 1 and hr["Sent back"] == 1
    assert hr["Application period"] == "2026-10-01 to 2026-12-18"
    assert hr["Jobs open for applications"] == "1 of 2"
    assert none["Advert"] == "No advert in Oracle" and none["Jobs"] == 1
    assert local["Advert"] == "Medical Staff / 2026" and local["Application period"] == "1 Dec to 9 Dec"
    assert "made in this app" in local["From (not shown on the page)"]
    first = facts["Job posts"][0]
    assert first["Advert"] == "UD-UT Advert. OCT 2024 (Oracle advert 3754644)"
    assert first["Department"] == "Production Operations" and first["Status"] == "Open"
    assert facts["Job posts"][1]["Status"] == "Closed"
    assert facts["Job posts"][3]["Status"] == "In Progress"


def test_an_advert_chat_reads_only_that_adverts_jobs(monkeypatch):
    monkeypatch.setattr(page_talk.database, "list_jobs", _async(ADVERT_JOBS))
    adapter = page_talk.AdvertChatAdapter()
    facts = adapter.facts("3754644")
    assert facts["Advert"]["Jobs"] == 2
    assert [row["Job"] for row in facts["Job posts"]] == ["Production Mechanics Nov24", "Accountant"]
    assert [row["Job"] for row in adapter.facts("hr-none")["Job posts"]] == ["Driller"]
    key = page_talk.advert_key(ADVERT_JOBS[3])
    assert adapter.normalize_record_id(key) == key
    assert [row["Job"] for row in adapter.facts(key)["Job posts"]] == ["Nurse"]
    with pytest.raises(NotFound):
        adapter.facts("999")
    for bad in ("../x", "local-a/b", "advert 1", ""):
        with pytest.raises(InvalidRequest):
            adapter.normalize_record_id(bad)
    assert "It is one Local Hiring advert" in adapter.prompt_intro


def test_an_onboarding_row_counts_received_documents():
    row = page_talk.onboarding_row(CANDIDATE)
    assert row["Documents"] == "1 of 2 documents received"
    assert row["New hire"] == "Yousef Ahmad" and row["Approved on"] == "Nov 02, 2026" and row["Status"] == "Overdue"
    assert "Pushed to Oracle" not in row and row["Oracle"] == "ORC-55120"
    assert page_talk.onboarding_row(dict(CANDIDATE, documents=[]))["Documents"] == "No documents listed for the vacancy"


def test_a_candidate_shows_oracle_data_documents_and_discrepancies_of_received_ones():
    facts = page_talk.candidate_facts(CANDIDATE)
    assert facts["Data from Oracle"] == {"Civil ID": "290010112345"}
    civil, passport = facts["Documents"]
    assert civil["Status"] == "Received" and civil["What the AI read"] == {"Passport expiry": "2027-01-01"}
    assert passport["Status"] == "Not received from Oracle yet" and "What the AI read" not in passport
    assert facts["Differences between Oracle and the documents"] == [
        {
            "Document": "Civil ID",
            "Field": "Passport expiry",
            "In Oracle": "2026-01-01",
            "In the document": "2027-01-01",
            "Resolved": "no",
        }
    ]


def test_a_batch_and_its_cvs_read_as_the_tables_do():
    facts = page_talk.batch_facts(BATCH)
    assert facts["Batch"]["Success Rate"] == "92%" and facts["Batch"]["Avg Confidence"] == "87.5%"
    assert facts["Batch"]["CVs"] == 2
    jane = facts["CVs"][0]
    assert jane["Extracted Fields"] == "9 of 12" and jane["History"] == "Found 2x · 1 interviews"
    assert facts["CVs by status"] == {"Needs Review": 1, "Confirmed": 1}
    assert page_talk.batches_facts([BATCH])["Batches that need review"] == 1


def test_a_cv_review_names_its_sections_and_field_checks():
    cv = dict(
        BATCH["cvsList"][0],
        sections=[
            {
                "id": "personal",
                "titleKey": "cvReview.sections.personal",
                "fields": [
                    {"key": "fullName", "labelKey": "cvReview.fields.fullName", "value": "Jane Doe", "status": "ok"},
                    {"key": "phone", "labelKey": "cvReview.fields.phone", "value": "", "status": "missing"},
                ],
            }
        ],
    )
    [section] = page_talk.cv_review_facts(BATCH, cv)["Extracted profile"]
    assert section["Section"] == "Personal"
    assert section["Fields"] == [
        {"Field": "Full name", "Value": "Jane Doe", "Check": "Extracted"},
        {"Field": "Phone", "Check": "Not found in the CV"},
    ]


def test_the_home_page_lists_the_required_actions_by_the_pages_rules():
    candidates = [
        CANDIDATE,
        dict(CANDIDATE, id="c2", pushedAt="Nov 15, 2026"),
        dict(CANDIDATE, id="c3", status="Completed"),
    ]
    facts = page_talk.home_facts([BATCH], [JOB], candidates)
    actions = facts["Required actions"]
    shown = " (the page lists the first 3, then View all)"
    assert actions["Pending documents" + shown] == ["Jane Doe (Oracle 3754644/64664)"]
    assert actions["Waiting for your review" + shown] == [
        "Jane Doe (Oracle 3754644/64664): screening verdict Suitable, sent by sara@example.com"
    ]
    assert actions["CVs to check" + shown] == ["Jane Doe: 9 of 12 fields extracted"]
    assert actions["Complete employee profiles" + shown] == ["Yousef Ahmad: 1 of 2 documents received · Overdue"]
    assert actions["Pending actions"] == 4
    mine = page_talk.home_facts([BATCH], [JOB], candidates, viewer="Sara@example.com")["Required actions"]
    assert mine["Waiting for your review"] == 0 and mine["Pending actions"] == 3
    assert facts["Local Hiring"]["Applicants"] == 2
    assert facts["Onboarding"]["New hires by status"] == {"Overdue": 2, "Completed": 1}
    assert facts["General Hiring"]["Batch list"][0]["CVs in it"][0]["Candidate"] == "Jane Doe"


def test_the_home_page_reads_the_dashboards_lists():
    actions = {
        "review": {"total": 0, "rows": []},
        "toScreen": {"total": 120, "rows": [{"name": "Ali", "referenceCode": "Oracle 1/2"}]},
        "toReview": {
            "total": 1,
            "rows": [
                {
                    "name": "Mona",
                    "referenceCode": "Oracle 1/2",
                    "verdict": "Correct Personal Data",
                    "screenedBy": "sara@example.com",
                }
            ],
        },
        "sentBack": {"total": 1, "rows": [{"name": "Huda", "referenceCode": "Oracle 1/2", "verdict": "Unsuitable"}]},
        "problems": {
            "total": 1,
            "rows": [
                {
                    "name": "Nasser",
                    "referenceCode": "Oracle 1/2",
                    "problem": {"kind": "refused", "message": "Invalid assignment"},
                }
            ],
        },
    }
    required = page_talk.home_facts([], [], [], actions)["Required actions"]
    shown = " (the page lists the first 3, then View all)"
    listed = " (the first ones; the total is above)"
    assert required["Applicants to screen"] == 120 and required["Applicants to screen" + shown + listed] == [
        "Ali (Oracle 1/2)"
    ]
    assert required["Waiting for your review" + shown] == [
        "Mona (Oracle 1/2): screening verdict More information needed, sent by sara@example.com"
    ]
    assert required["Sent back" + shown] == ["Huda (Oracle 1/2): the screening verdict was Unsuitable"]
    assert required["Not accepted by Oracle" + shown] == ["Nasser (Oracle 1/2): Invalid assignment"]
    assert required["Pending actions"] == 123


def test_rows_past_the_budget_are_counted_not_sent():
    rows = [{"Name": "x" * 40} for _ in range(10)]
    facts = page_talk._listed("Rows", rows, budget=200)
    assert len(facts["Rows"]) < 10 and facts["Rows listed"] == 10
    assert facts["Rows not shown here (too many to read)"] == 10 - len(facts["Rows"])


def test_a_list_page_takes_only_all_and_a_detail_page_a_plain_id():
    assert page_talk.JobsChatAdapter().normalize_record_id(" all ") == "all"
    with pytest.raises(NotFound):
        page_talk.JobsChatAdapter().normalize_record_id("job-1")
    assert page_talk.JobChatAdapter().normalize_record_id("job-1") == "job-1"
    with pytest.raises(InvalidRequest):
        page_talk.JobChatAdapter().normalize_record_id("../job")


def test_a_missing_item_is_not_found_and_nothing_changes(monkeypatch):
    monkeypatch.setattr(page_talk.database, "get_job", _async(None))
    adapter = page_talk.JobChatAdapter()
    user = type("User", (), {"user_id": "u1"})()
    with pytest.raises(NotFound):
        adapter.check_access(user, "job-9")
    assert adapter.targets() == []
    for change in (
        lambda: adapter.load_text({}, "job-1", "x", None),
        lambda: adapter.save_text({}, "job-1", "x", None, "y"),
    ):
        with pytest.raises(NotFound):
            change()


def test_every_page_chat_has_its_own_agent_and_path():
    agents = [adapter.agent for adapter, _ in page_talk.PAGE_CHATS]
    scopes = [scope for _, scope in page_talk.PAGE_CHATS]
    assert len(set(agents)) == len(agents) == 9 and "talentdesk" not in agents
    assert len(set(scopes)) == 9 and all("/" not in scope for scope in scopes)
    for adapter, _ in page_talk.PAGE_CHATS:
        intro = adapter.prompt_intro.format(assistant="A", record="R", search_intro="S")
        assert "Nothing can be changed from this chat" in intro and "{" not in intro


def test_one_turn_on_the_local_hiring_page_answers_from_the_page(monkeypatch):
    monkeypatch.setattr(page_talk.database, "list_jobs", _async([JOB]))
    adapter = page_talk.JobsChatAdapter()
    store = InMemoryChatStore()
    llm = ScriptedStreamLLM(["Production Mechanics Nov24 has 2 applicants; Jane Doe waits for review."])
    turn = Turn(record_id="all", message="Which job has applicants to review?", user_id="u1", workspace_id=None)

    async def collect():
        return [event async for event in run_turn(adapter, store, {"user_id": "u1"}, turn, llm)]

    events = [json.loads(event[len("data: ") :]) for event in asyncio.run(collect())]
    assert events[-1]["type"] == "done"
    system, user = llm.messages[0]["content"], llm.messages[1]["content"]
    assert "It is Local Hiring" in system and "Nothing on this page changes from the chat" in system
    assert '"Job": "Production Mechanics Nov24"' in user and '"Applicants": 2' in user


GENERAL_BATCH = {
    "id": "b-9",
    "batchName": "Engineers (made up)",
    "source": "workbook",
    "workbookName": "engineers.xlsx",
    "status": "Processing",
    "positionNames": ["Mechanical Engineer"],
    "processing": 1,
    "noCv": 1,
    "columns": [
        {"key": "name", "header": "Name", "role": "name"},
        {"key": "gender", "header": "Gender", "role": "gender"},
        {"key": "cv", "header": "CV", "role": "cv"},
    ],
    "positions": [
        {
            "id": "p1",
            "designation": "Mechanical Engineer",
            "code": "M01",
            "minDegree": "Bachelor",
            "minExperience": "15 Years",
            "counts": {"total": 2, "met": 1, "notMet": 0, "check": 0},
        }
    ],
    "cvsList": [
        {
            "id": "c1",
            "candidate": "Made Up One",
            "status": "Completed",
            "positionId": "p1",
            "rowNumber": 2,
            "rowValues": {"name": "Made Up One"},
            "values": {"gender": "Male"},
            "requirement": "met",
            "remarks": "Meets the minimum degree.",
            "sourceFiles": [{"name": "CV row 2.pdf", "embedded": True}],
        },
        {
            "id": "c2",
            "candidate": "Made Up Two",
            "status": "No CV",
            "positionId": "p1",
            "rowNumber": 3,
            "rowValues": {"name": "Made Up Two"},
            "values": {},
        },
    ],
}


def test_a_general_hiring_batch_lists_its_positions_and_candidates_with_the_workbooks_columns():
    facts = page_talk.batch_facts(GENERAL_BATCH)
    assert facts["Batch"]["Made from"] == "the workbook engineers.xlsx"
    assert facts["Batch"]["Rows without a CV"] == 1
    [position] = facts["Positions"]
    assert (
        position["Code"] == "M01"
        and position["Minimum experience"] == "15 Years"
        and position["Meet the minimums"] == 1
    )
    one, two = facts["Candidates"]
    assert one["Gender"] == "Male" and one["Position"] == "Mechanical Engineer"
    assert one["Requirement check"] == "Meets the minimums" and "CV" not in one
    assert two["Status"] == "No CV" and "Requirement check" not in two
    assert facts["Candidates by status"] == {"Completed": 1, "No CV": 1}
