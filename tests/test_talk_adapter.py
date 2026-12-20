import asyncio
import json
from types import SimpleNamespace

import pytest

from talentdesk.application.assistant import applicant_chat as talk
from talentdesk.application.assistant.chat.engine import Turn, run_turn
from talentdesk.application.assistant.chat.proposals import apply_proposal
from talentdesk.application.errors import InvalidRequest, NotFound
from talentdesk.application.ports.chat_store import InMemoryChatStore
from talentdesk.domain.local_hiring.mapping import oracle_fingerprint
from tests.fakes import ScriptedStreamLLM, tool_call

JOB = {
    "id": "job-1",
    "subtitle": "Production Mechanics Nov24",
    "campaignTitle": "UD-UT Advert. OCT 2024",
    "referenceCode": "KOC 3754644/64664",
    "companyName": "Kuwait Oil Company",
    "applicationPeriod": "Nov 04 – Nov 18, 2024",
    "requirements": [{"id": "koc-min-gpa", "label": "Minimum GPA 2.00", "rule": "min_gpa: 2.00"}],
}


def _applicant(**overrides):
    app = {
        "id": "app-1",
        "name": "Jane Doe",
        "civilId": "290010112345",
        "specialization": "Mechanical Engineering",
        "institution": "Kuwait University",
        "gpa": "3.20",
        "appliedAt": "Nov 04, 2024",
        "source": "local",
        "oracleSyncStatus": "Synced",
        "oracleSyncTime": "Nov 05, 2024 · 10:20",
        "status": "review",
        "aiMatchStatus": "Matching pending documents",
        "aiMatchPercent": 50,
        "aiSummaryText": "Meets the GPA.",
        "intactCount": 1,
        "reviewCount": 1,
        "missingCount": 1,
        "requirements": [
            {"id": "koc-min-gpa", "label": "Minimum GPA 2.00", "value": "GPA 3.20", "passed": True, "severity": "ok"},
            {"id": "koc-max-age", "label": "Maximum age 36", "value": "Age 23", "passed": False, "severity": "warning"},
            {
                "id": "__identity_consistency__",
                "label": "Cross-Document Identity & Consistency Check",
                "value": "All match",
                "passed": True,
                "severity": "ok",
            },
        ],
        "attachments": [
            {
                "id": "koc-civil_id",
                "title": "Civil ID",
                "status": "Intact",
                "aiNote": "Valid until 2030",
                "fileName": "civil.pdf",
                "fileUri": "gs://b/civil.pdf",
                "required": True,
            },
            {
                "id": "koc-transcript",
                "title": "Transcript",
                "status": "Needs review",
                "aiNote": "Not checked yet",
                "fileName": "grades.pdf",
                "fileUri": "gs://b/grades.pdf",
                "required": True,
            },
            {"id": "koc-passport", "title": "Passport", "status": "Missing", "aiNote": "Not listed", "required": True},
        ],
        "extraAttachments": [
            {
                "id": "koc-extra-1",
                "title": "Criminal Status Certificate",
                "status": "Needs review",
                "aiNote": "Listed",
                "fileName": "record.pdf",
                "fileUri": "gs://b/record.pdf",
            },
        ],
        "leftFormFields": [{"labelKey": "applicantDetail.form.name", "value": "Jane Doe"}],
        "rightFormFields": [{"labelKey": "applicantDetail.form.gpa", "value": "3.20"}],
        "extractedDocsData": {
            "koc-civil_id": {"fileName": "civil.pdf", "extractedFields": {"civilId": "290010112345"}}
        },
        "hardcodedChecks": [],
        "kocState": {},
        "kocRequest": {},
    }
    app.update(overrides)
    return app


PAGES = {
    "gs://b/civil.pdf": [(1, "State of Kuwait Civil ID 290010112345 Expiry 2030-05-01")],
    "gs://b/grades.pdf": [(1, "Transcript of records. Cumulative GPA 3.20 out of 4.00"), (2, "Graduated June 2024")],
    "gs://b/record.pdf": [],
}


class Page:
    COLUMN_KEYS = {
        "ai_summary_text": "aiSummaryText",
        "requirements_json": "requirements",
        "attachments_json": "attachments",
        "extra_attachments_json": "extraAttachments",
        "left_form_json": "leftFormFields",
        "right_form_json": "rightFormFields",
        "ai_match_percent": "aiMatchPercent",
        "status": "status",
        "ai_match_status": "aiMatchStatus",
        "intact_count": "intactCount",
        "review_count": "reviewCount",
        "missing_count": "missingCount",
        "gpa": "gpa",
        "name": "name",
    }

    def __init__(self, monkeypatch, app):
        self.app, self.saved = app, []
        monkeypatch.setattr(talk.applicant_store, "load_applicant", self.load)
        monkeypatch.setattr(talk.applicant_store, "update_applicant", self.update)
        monkeypatch.setattr(talk, "file_pages", lambda uri, name: (list(PAGES.get(uri, [])), uri not in PAGES))

    def load(self, applicant_id):
        return (dict(JOB), json.loads(json.dumps(self.app))) if applicant_id == self.app["id"] else None

    def update(self, applicant_id, change):
        if applicant_id != self.app["id"]:
            return False
        columns = change(json.loads(json.dumps(self.app)))
        if columns:
            self.saved.append(columns)
            for column, value in columns.items():
                if column in self.COLUMN_KEYS:
                    self.app[self.COLUMN_KEYS[column]] = value
        return True


ADAPTER = talk.ApplicantChatAdapter()
SCOPE = {"job_id": "job-1", "user_id": "u1", "actor": "Screener"}


@pytest.mark.parametrize(
    "written, word",
    [
        ("met", "Met"),
        ("Not met", "Not met"),
        ("NOT-MET", "Not met"),
        ("needs review", "Needs review"),
        ("غير مستوفى", "Not met"),
        ("passed", "Met"),
    ],
)
def test_requirement_statuses_take_the_pages_words(written, word):
    assert talk.requirement_word(written) == word


def test_statuses_the_page_cannot_show_are_refused():
    with pytest.raises(ValueError, match="Met, Not met or Needs review"):
        talk.requirement_word("maybe")
    with pytest.raises(ValueError, match="Intact or Needs review"):
        talk.document_word("Missing")
    assert talk.document_word("verified") == "Intact"


def test_what_follows_from_the_statuses():
    app = _applicant()
    assert talk.match_percent(app["requirements"], 0) == 50
    assert talk.standing(app["requirements"], app["attachments"]) == ("review", "Matching pending documents")
    failed = [dict(app["requirements"][0], passed=False, severity="critical")]
    assert talk.standing(failed, app["attachments"]) == ("not_matching", "Not matching")
    everything = [dict(r, passed=True, severity="ok") for r in app["requirements"]]
    optional_missing = [dict(a, status="Intact") for a in app["attachments"][:2]] + [
        dict(app["attachments"][2], required=False)
    ]
    assert talk.standing(everything, optional_missing) == ("matching", "Matching")
    counts = talk.document_counts(app["attachments"])
    assert counts["attachment_slots"] == ["ok", "warn", "missing"] and counts["attached_count"] == 2


def test_the_texts_the_chat_may_change(monkeypatch):
    Page(monkeypatch, _applicant())
    items = {(i.key, i.ref): i for i in ADAPTER.editable_items(SCOPE, "app-1")}
    assert items[("ai_summary", None)].text == "Meets the GPA."
    assert items[("requirement_status", "koc-max-age")].text == "Needs review"
    assert items[("requirement_status", "koc-max-age")].label == "Status of requirement 2: Maximum age 36"
    assert ("document_status", "koc-passport") not in items
    assert items[("document_note", "koc-passport")].text == "Not listed"
    assert items[("document_status", "koc-extra-1")].text == "Needs review"
    assert items[("form_value", "applicantDetail.form.gpa")].label == "Form data: GPA"


def test_an_applicant_from_koc_keeps_oracles_form_data(monkeypatch):
    page = Page(monkeypatch, _applicant(source="koc"))
    assert not [i for i in ADAPTER.editable_items(SCOPE, "app-1") if i.key == "form_value"]
    with pytest.raises(InvalidRequest) as caught:
        ADAPTER.save_text(SCOPE, "app-1", "form_value", "applicantDetail.form.gpa", "3.5")
    assert "Oracle's" in caught.value.detail
    assert page.saved == []


def test_a_requirement_status_saves_the_match_and_the_standing(monkeypatch):
    page = Page(monkeypatch, _applicant())
    ADAPTER.save_text(SCOPE, "app-1", "requirement_status", "koc-max-age", "met")
    [saved] = page.saved
    age = next(r for r in saved["requirements_json"] if r["id"] == "koc-max-age")
    assert (age["passed"], age["severity"]) == (True, "ok")
    assert saved["ai_match_percent"] == 100
    assert (saved["status"], saved["ai_match_status"]) == ("review", "Matching pending documents")
    ADAPTER.save_text(SCOPE, "app-1", "requirement_status", "koc-min-gpa", "Not met")
    assert page.app["status"] == "not_matching" and page.app["aiMatchPercent"] == 50


def test_a_decision_sent_to_oracle_keeps_the_applicants_status(monkeypatch):
    page = Page(monkeypatch, _applicant(kocRequest={"decision": {"proposedStatus": "Suitable"}}))
    ADAPTER.save_text(SCOPE, "app-1", "requirement_status", "koc-min-gpa", "Not met")
    [saved] = page.saved
    assert "status" not in saved and saved["ai_match_percent"] == 0


def test_a_document_status_saves_the_counts(monkeypatch):
    page = Page(monkeypatch, _applicant())
    ADAPTER.save_text(SCOPE, "app-1", "document_status", "koc-transcript", "Intact")
    [saved] = page.saved
    assert (saved["intact_count"], saved["review_count"], saved["missing_count"]) == (2, 0, 1)
    transcript = next(a for a in saved["attachments_json"] if a["id"] == "koc-transcript")
    assert (transcript["status"], transcript["severity"], transcript["hasConflict"]) == ("Intact", "ok", False)
    with pytest.raises(InvalidRequest) as caught:
        ADAPTER.save_text(SCOPE, "app-1", "document_status", "koc-passport", "Intact")
    assert "uploaded" in caught.value.detail


def test_notes_summary_and_form_values_go_where_the_page_reads_them(monkeypatch):
    page = Page(monkeypatch, _applicant())
    ADAPTER.save_text(SCOPE, "app-1", "document_note", "koc-extra-1", "Clean record, checked by hand.")
    assert page.saved[-1].keys() == {"extra_attachments_json"}
    ADAPTER.save_text(SCOPE, "app-1", "ai_summary", None, "Meets every requirement.")
    assert page.saved[-1] == {"ai_summary_text": "Meets every requirement."}
    ADAPTER.save_text(SCOPE, "app-1", "form_value", "applicantDetail.form.gpa", "3.5")
    assert page.saved[-1]["gpa"] == "3.5"
    assert ADAPTER.load_text(SCOPE, "app-1", "form_value", "applicantDetail.form.gpa") == "3.5"
    with pytest.raises(NotFound):
        ADAPTER.save_text(SCOPE, "app-1", "document_note", "nope", "x")


def test_a_row_is_its_requirement_or_its_document(monkeypatch):
    Page(monkeypatch, _applicant())
    items = ADAPTER.editable_items(SCOPE, "app-1")
    row = ADAPTER.row_of(items, "requirement_result", "koc-max-age")
    assert row.name == "requirement 2 of Job requirements"
    assert [(c.title, c.reads) for c in row.columns] == [
        ("Requirement", "Maximum age 36"),
        ("Result", "Age 23"),
        ("Status", "Needs review"),
    ]
    missing = ADAPTER.row_of(items, "document_note", "koc-passport")
    assert [(c.title, c.reads, len(c.cells)) for c in missing.columns][1] == ("Status", "Missing", 0)


def test_rows_without_ids_go_by_position_as_the_page_names_them(monkeypatch):
    plain = _applicant()
    for row in plain["requirements"] + plain["attachments"] + plain["extraAttachments"]:
        row.pop("id")
    page = Page(monkeypatch, plain)
    refs = {(i.key, i.ref) for i in ADAPTER.editable_items(SCOPE, "app-1")}
    assert {("requirement_status", "req-2"), ("document_status", "doc-2"), ("document_note", "extra-1")} <= refs
    assert [d["document_id"] for d in ADAPTER.documents(SCOPE, "app-1")] == ["doc-1", "doc-2", "extra-1"]
    ADAPTER.save_text(SCOPE, "app-1", "document_status", "doc-2", "Intact")
    assert [a["id"] for a in page.saved[-1]["attachments_json"]] == ["doc-1", "doc-2", "doc-3"]
    ADAPTER.save_text(SCOPE, "app-1", "requirement_result", "req-2", "Age 23 on the application date")
    assert [r["id"] for r in page.saved[-1]["requirements_json"]] == ["req-1", "req-2", "req-3"]


def test_access_and_ids(monkeypatch):
    Page(monkeypatch, _applicant())
    user = SimpleNamespace(user_id="u2", name=None, email="screener@example.com")
    assert ADAPTER.check_access(user, "app-1")["actor"] == "screener@example.com"
    with pytest.raises(NotFound):
        ADAPTER.check_access(user, "app-404")
    with pytest.raises(InvalidRequest):
        ADAPTER.normalize_record_id("../app-1")


def test_the_files_in_the_pages_order_with_their_pages(monkeypatch):
    Page(monkeypatch, _applicant())
    assert ADAPTER.documents(SCOPE, "app-1") == [
        {"document_id": "koc-civil_id", "filename": "civil.pdf", "document_type": "Civil ID"},
        {"document_id": "koc-transcript", "filename": "grades.pdf", "document_type": "Transcript"},
        {"document_id": "koc-extra-1", "filename": "record.pdf", "document_type": "Criminal Status Certificate"},
    ]
    whole = ADAPTER.documents_text(SCOPE, "app-1")
    assert whole.startswith("FILES:\nDOC1: Civil ID, civil.pdf\nDOC2: Transcript, grades.pdf\nDOC3: Criminal Status")
    assert "no text to read" in whole.splitlines()[3]
    assert "[DOC2 | page 1] Transcript of records. Cumulative GPA 3.20" in whole
    assert ADAPTER.page_text(SCOPE, "app-1", "DOC2", [2]) == "[DOC2 | page 2] Graduated June 2024"
    assert "[DOC2 | page 1]" in ADAPTER.search(SCOPE, "app-1", "3.20")


def test_the_page_data_names_what_the_page_does_not_show(monkeypatch):
    state = {
        "applicantStatus": "Active Application",
        "workflow": {"status": "Pending", "note": "Waiting for the reviewer in Oracle: Update Status."},
    }
    Page(
        monkeypatch,
        _applicant(
            source="koc",
            kocState=state,
            kocRequest={"oracleBase": oracle_fingerprint(state), "note": "Sent to Oracle as Suitable."},
        ),
    )
    facts = json.loads(ADAPTER.context(SCOPE, "app-1", "GPA", passages=False))
    assert facts["Applicant"]["AI match"].startswith("Matching pending documents · ")
    assert facts["Applicant"]["Status"] == "Waiting for screening"
    assert facts["Job requirements"][0]["Rule (not shown on the page)"] == "min_gpa: 2.00"
    assert facts["Documents"][0]["File"] == "civil.pdf (DOC1)" and facts["Documents"][2]["File"] == "none"
    assert facts["Oracle (KOC)"]["Oracle's note on the latest request"] == "Sent to Oracle as Suitable."
    assert facts["What the document check read from each file (not shown on the page)"] == {
        "Civil ID": {"civilId": "290010112345"}
    }
    with_passages = ADAPTER.context(SCOPE, "app-1", "Cumulative GPA")
    assert "FILES:\nDOC1: Civil ID" in with_passages and "DOCUMENT PASSAGES:\n[DOC2 | page 1]" in with_passages


def _run(store, turn, llm):
    async def collect():
        return [event async for event in run_turn(ADAPTER, store, SCOPE, turn, llm)]

    return [json.loads(event[len("data: ") :]) for event in asyncio.run(collect())]


def test_an_answer_cites_the_attachment_and_page(monkeypatch):
    Page(monkeypatch, _applicant())
    store = InMemoryChatStore()
    llm = ScriptedStreamLLM(['The transcript states "Cumulative GPA 3.20 out of 4.00" (DOC2 | page 1).'])
    done = _run(
        store, Turn(record_id="app-1", message="Where does the GPA come from?", user_id="u1", workspace_id=None), llm
    )[-1]
    [citation] = done["citations"]
    assert (citation["document_id"], citation["filename"], citation["page"]) == ("koc-transcript", "grades.pdf", 1)
    assert citation["quote"] == "Cumulative GPA 3.20 out of 4.00"
    system, user = llm.messages[0]["content"], llm.messages[1]["content"]
    assert "the recruitment assistant" in system and "Met, Not met or" in system
    assert "THE DOCUMENTS:\nFILES:\nDOC1: Civil ID, civil.pdf" in user


def test_a_suggested_status_change_applies_with_what_follows(monkeypatch):
    page = Page(monkeypatch, _applicant())
    store = InMemoryChatStore()
    llm = ScriptedStreamLLM(
        [],
        tool_calls=[
            tool_call(
                "Marks the age requirement met.",
                [{"target": "requirement_status", "ref": "koc-max-age", "text": "Met"}],
            )
        ],
    )
    turn = Turn(
        record_id="app-1",
        message="The age is fine, mark it met",
        user_id="u1",
        workspace_id=None,
        target_key="requirement_status",
        target_ref="koc-max-age",
    )
    proposal = _run(store, turn, llm)[-1]["proposal"]
    [change] = proposal["changes"]
    assert (change["before"], change["after"]) == ("Needs review", "Met")
    assert page.saved == []
    applied = apply_proposal(ADAPTER, store, SCOPE, "app-1", "u1", proposal["id"], None, False)
    assert applied["status"] == "applied"
    assert page.app["aiMatchPercent"] == 100
    assert next(r for r in page.app["requirements"] if r["id"] == "koc-max-age")["passed"] is True
