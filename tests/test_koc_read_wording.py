import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from talentdesk.adapters.outbound.koc import reader as r
from talentdesk.adapters.outbound.postgres import local_hiring_store as store
from talentdesk.domain.local_hiring import mapping as m
from talentdesk.domain.local_hiring import wording as w

OLD_SUMMARY = (
    "Imported from Oracle. 2 of 3 requirements are confirmed by Oracle's data. 1 of 4 required documents are listed "
    "in Oracle; their files are not available yet, so none has been checked."
)
NEW_SUMMARY = (
    "Imported from Oracle. 2 of 3 requirements are confirmed by Oracle's data. 1 of 4 required documents are listed "
    "in Oracle; the AI has not checked their files yet."
)


@pytest.mark.parametrize(
    "english, arabic",
    [
        ("GPA 3.25 in Oracle", "المعدل 3.25 في Oracle"),
        ("Age 24 (from the civil ID)", "العمر 24 (من الرقم المدني)"),
        ("Qualification in Oracle: Diploma", "المؤهل في Oracle: Diploma"),
        ("Received from Oracle; not checked yet.", "مستلم من Oracle؛ لم يفحصه الذكاء الاصطناعي بعد."),
        ("Not in Oracle", "غير موجود في Oracle"),
        ("2001-05-04 (from the civil ID)", "2001-05-04 (من الرقم المدني)"),
        ("23 years", "23 سنة"),
        ("Not specified", "غير محدد"),
    ],
)
def test_the_syncs_own_sentences_have_their_arabic(english, arabic):
    assert w.arabic(english) == arabic


@pytest.mark.parametrize("text", [None, "", "The transcript shows a GPA of 3.4, above the job's minimum."])
def test_text_the_sync_did_not_write_gets_no_arabic(text):
    assert w.arabic(text) is None


def test_an_older_summary_reads_in_the_current_wording():
    assert w.summary_now(OLD_SUMMARY) == NEW_SUMMARY
    assert w.summary_now(NEW_SUMMARY) == NEW_SUMMARY
    assert w.summary_ar(OLD_SUMMARY) == w.summary_ar(NEW_SUMMARY)
    assert w.summary_ar(NEW_SUMMARY).startswith("مستورد من Oracle. 2 من 3 متطلبات")
    written = "The AI checked every document; the passport has expired."
    assert w.summary_now(written) == written and w.summary_ar(written) is None


@pytest.mark.parametrize(
    "raw, parts",
    [
        ("12-34 Drilling Operations.DRL Senior Engineer", ("Drilling Operations", "Senior Engineer")),
        ("05-01  Finance . Accountant", ("Finance", "Accountant")),
        ("An advert title without codes", (None, "An advert title without codes")),
        (None, (None, None)),
    ],
)
def test_kocs_job_name_splits_into_department_and_title(raw, parts):
    assert m.job_name_parts(raw) == parts


def test_oracles_details_for_the_form_tab():
    rows = m.oracle_form_rows(
        {
            "applicantNumber": 123456,
            "applicationDate": "2026-11-02T00:00:00",
            "gpa": {"qualificationType": "05 - Diploma", "qualificationCategory": "Engineering", "country": "OUT"},
            "gpaWorkflow": {"status": "Pending", "proposedValue": "3.2"},
        }
    )
    by_key = {row["labelKey"].split(".")[-1]: row for row in rows}
    assert list(by_key) == [
        "applicantNumber",
        "applicationDate",
        "qualificationType",
        "qualificationCategory",
        "studyCountry",
        "gpaChange",
    ]
    assert by_key["applicantNumber"]["value"] == "123456"
    assert by_key["applicationDate"]["value"] == "2026-11-02"
    assert by_key["qualificationType"]["value"] == "Diploma"
    assert (by_key["studyCountry"]["value"], by_key["studyCountry"]["valueAr"]) == ("Abroad", "خارج الكويت")
    assert by_key["gpaChange"]["value"] == "A change to 3.2 waits for review in Oracle"


def test_empty_details_are_left_out_of_the_form_tab():
    assert m.oracle_form_rows({}) == []
    assert [row["value"] for row in m.oracle_form_rows({"gpa": {"country": "IN"}})] == ["Kuwait"]


def test_reading_an_applicant_adds_the_arabic_the_day_and_the_form_rows():
    app = {
        "aiSummaryText": OLD_SUMMARY,
        "requirements": [{"value": "GPA 3.25 in Oracle"}, {"value": "Meets the minimum, says the AI"}],
        "attachments": [],
        "extraAttachments": [{"aiNote": "Received from Oracle; not checked yet.", "subtitle": w.NOT_REQUIRED}],
        "leftFormFields": [{"value": "Not in Oracle"}],
        "rightFormFields": [],
        "specialization": "Not specified",
        "institution": "Kuwait University",
        "kocState": {"applicantNumber": 77, "applicationDate": "2026-10-05"},
    }
    m.as_read(app)
    assert app["aiSummaryText"] == NEW_SUMMARY and app["aiSummaryTextAr"].startswith("مستورد من Oracle")
    assert [row["valueAr"] for row in app["requirements"]] == ["المعدل 3.25 في Oracle", None]
    extra = app["extraAttachments"][0]
    assert extra["aiNoteAr"] == "مستلم من Oracle؛ لم يفحصه الذكاء الاصطناعي بعد."
    assert (extra["subtitle"], extra["subtitleAr"]) == (w.NO_DOCUMENT_LIST, w.NO_DOCUMENT_LIST_AR)
    assert app["leftFormFields"][0]["valueAr"] == "غير موجود في Oracle"
    assert app["specializationAr"] == "غير محدد" and app["institutionAr"] is None
    assert app["appliedOn"] == "2026-10-05"
    assert [row["value"] for row in app["oracleFormFields"]] == ["77", "2026-10-05"]


def test_a_vacancy_with_a_document_list_keeps_not_required():
    app = {
        "attachments": [{"aiNote": "Not listed in Oracle for this applicant."}],
        "extraAttachments": [{"aiNote": "", "subtitle": w.NOT_REQUIRED}],
    }
    m.as_read(app)
    assert app["extraAttachments"][0]["subtitle"] == w.NOT_REQUIRED
    assert app["attachments"][0]["aiNoteAr"] == "غير مدرج في Oracle لهذا المتقدم."


DECIDED_IN_ORACLE = {
    "status": "Approved",
    "current": True,
    "processType": "Update Status",
    "proposedValue": "Unsuitable",
    "requestedBy": "TNAJAR",
    "createdAt": "2026-11-20T09:00:00",
    "recruiterComment": "Under the age limit",
    "approverComment": "Agreed",
    "reason": "Age",
}


def _koc_app(status, workflow):
    return {
        "source": "koc",
        "oracleSyncStatus": "Synced",
        "kocRequest": {},
        "kocState": {"applicantStatus": status, "workflow": workflow, "gpaWorkflow": {}},
    }


def test_a_status_decided_in_oracle_itself_names_its_steps_and_reason():
    state = m.review_state(_koc_app("Unsuitable", DECIDED_IN_ORACLE))
    assert state["stage"] == "done" and state["outcome"] == "Unsuitable" and state["verdict"] == "Unsuitable"
    assert state["screening"] == {
        "by": "TNAJAR",
        "at": "2026-11-20T09:00:00",
        "comment": "Under the age limit",
        "inOracle": True,
    }
    assert state["review"] == {"by": None, "at": None, "comment": "Agreed", "inOracle": True, "action": "A"}
    assert state["reason"] == "Age"


def test_a_status_the_last_request_did_not_set_names_no_steps():
    state = m.review_state(_koc_app("Interview Passed", dict(DECIDED_IN_ORACLE, proposedValue="Suitable")))
    assert state["stage"] == "done" and state["outcome"] == "Interview Passed"
    assert state["review"] is None and state["screening"] is None and state["reason"] is None


class _StubBigQuery:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def table(self, name):
        return f"`p.HRSilver.{name}`"

    async def query(self, sql, params=None, **_):
        self.calls.append(sql)
        return [dict(row) for row in self.rows]


@pytest.mark.parametrize(
    "rows, day",
    [
        ([{"COPIED": "03-Dec-2026"}], "2026-12-03"),
        ([{"COPIED": "2026-12-03"}], "2026-12-03"),
        ([{"COPIED": None}], None),
        ([], None),
    ],
)
def test_the_day_of_kocs_copy(rows, day):
    bq = _StubBigQuery(rows)
    assert asyncio.run(r.KocReader(bq).copy_date()) == day
    assert "MAX(CURR_SYS_DATE)" in bq.calls[0] and r.APPLICANTS in bq.calls[0]


def test_a_kocs_job_keeps_its_department_title_and_period_days(monkeypatch):
    calls = []

    class _Cursor:
        rows = [{"id": "job-1"}, {"id": "job-1"}]

        async def execute(self, sql, params=None):
            calls.append((sql, params))

        async def fetchone(self):
            return self.rows.pop(0)

    @asynccontextmanager
    async def cursor():
        yield _Cursor()

    monkeypatch.setattr(store, "_cursor", cursor)
    monkeypatch.setattr(store.database, "_format_job", lambda row, applicants: row)
    spec = m.job_from_vacancy(
        {"ADVERTISEMENT_ID": 1},
        {
            "VACANCY_ID": 2,
            "JOB_NAME": "11-20 Production Operations.PRD Production Engineer",
            "PUBLISHED_START_DATE": "2026-11-04T00:00:00",
            "PUBLISHED_END_DATE": "2026-12-18T00:00:00",
        },
    )
    _, created = asyncio.run(store.upsert_job(spec, "owner"))
    assert created is False
    meta = json.loads(calls[1][1][10])
    assert (meta["kocDepartment"], meta["kocJobTitle"]) == ("Production Operations", "Production Engineer")
    assert (meta["kocOpensOn"], meta["kocClosesOn"]) == ("2026-11-04", "2026-12-18")


def test_a_vacancy_that_requires_no_documents_says_so_instead_of_0_of_0():
    old = (
        "Imported from Oracle. 1 of 1 requirements are confirmed by Oracle's data. 0 of 0 required documents are "
        "listed in Oracle; their files are not available yet, so none has been checked."
    )
    now = w.summary_now(old)
    assert now == (
        "Imported from Oracle. 1 of 1 requirements are confirmed by Oracle's data. "
        "KOC's data requires no documents for this vacancy."
    )
    assert w.summary_now(now) == now
    assert w.summary_ar(now) == w.summary_ar(old)
    assert w.summary_ar(now).endswith("لا تطلب بيانات KOC مستندات لهذه الوظيفة.")
