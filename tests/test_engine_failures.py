import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from talentdesk.application import extraction as engine


class Threads:
    def __init__(self):
        self.on_loop = []

    def mark(self):
        self.on_loop.append(threading.current_thread() is threading.main_thread())

    def all_off_loop(self):
        return bool(self.on_loop) and not any(self.on_loop)


class Model:
    def __init__(self, threads, reply=None, error=None):
        self.threads, self.reply, self.error = threads, reply, error

    def invoke(self, messages):
        self.threads.mark()
        if self.error:
            raise self.error
        return SimpleNamespace(content=json.dumps(self.reply) if isinstance(self.reply, dict) else self.reply)


@pytest.fixture
def threads(monkeypatch):
    seen = Threads()

    def upload(data, key, mime):
        seen.mark()
        return f"gs://bucket/{key}"

    def render(filename, raw, mime=""):
        seen.mark()
        return "text of the file", []

    monkeypatch.setattr(engine.storage, "upload_bytes", upload)
    monkeypatch.setattr(engine.storage, "delete_uri", lambda uri: None)
    monkeypatch.setattr(engine, "_render_file_to_vision_parts", render)
    monkeypatch.setattr(engine, "model_name", lambda pro=False: "test-model")
    return seen


def _model(monkeypatch, threads, **kwargs):
    model = Model(threads, **kwargs)
    monkeypatch.setattr(engine, "language_model", lambda: SimpleNamespace(chat_model=lambda **kw: model))
    return model


def _capture(monkeypatch, name):
    captured = {}

    async def fake(*args, **kwargs):
        captured.update(kwargs, args=args)
        return dict(kwargs, id="saved")

    monkeypatch.setattr(engine.database, name, fake)
    return captured


def _cv_steps(monkeypatch, threads):
    def to_pdf(filename, raw):
        threads.mark()
        return raw

    def layout(pdf):
        threads.mark()
        return "Jane Doe\nEngineer", [], [{"page": 1, "words": []}]

    def locate(layout_, sections):
        threads.mark()
        return sections

    async def no_boxes(uri, layout_, sections):
        return False

    monkeypatch.setattr(engine, "_to_pdf_bytes", to_pdf)
    monkeypatch.setattr(engine.pdf_reader, "extract_pdf_layout", layout)
    monkeypatch.setattr(engine.pdf_reader, "locate_cv_sections", locate)
    monkeypatch.setattr(engine, "fill_missing_field_boxes", no_boxes)


def test_a_failed_cv_extraction_is_recorded_as_failed(monkeypatch, threads):
    _cv_steps(monkeypatch, threads)
    _model(monkeypatch, threads, error=RuntimeError("quota exceeded"))
    saved = _capture(monkeypatch, "add_cv_record")
    asyncio.run(engine.process_cv_upload("b-1", "Jane_Doe.pdf", b"%PDF-1.4"))
    assert saved["status"] == "Failed" and saved["sections"] == [] and saved["extracted_fields"] == 0
    assert saved["confidence"] is None and saved["candidate"] == "Jane Doe"
    assert "title" not in saved and "skills" not in saved
    assert threads.all_off_loop()


def test_a_cv_the_model_read_keeps_its_own_confidence_or_none(monkeypatch, threads):
    _cv_steps(monkeypatch, threads)
    sections = [{"id": "personal", "fields": [{"key": "fullName", "value": "Jane Doe", "status": "ok"}]}]
    _model(monkeypatch, threads, reply={"candidate_name": "Jane Doe", "sections": sections})
    saved = _capture(monkeypatch, "add_cv_record")
    asyncio.run(engine.process_cv_upload("b-1", "cv.pdf", b"%PDF-1.4"))
    assert saved["status"] == "Completed" and saved["confidence"] is None
    _model(monkeypatch, threads, reply={"candidate_name": "Jane Doe", "confidence": 87.6, "sections": sections})
    asyncio.run(engine.process_cv_upload("b-1", "cv.pdf", b"%PDF-1.4"))
    assert saved["confidence"] == 88
    assert threads.all_off_loop()


def test_an_answer_without_sections_counts_as_a_failure(monkeypatch, threads):
    _model(monkeypatch, threads, reply="I cannot read this CV")
    assert engine._extract_with_llm("text", "cv.pdf") is None


JOB = {"id": "job-1", "requirements": [{"id": "req-1", "label": "Minimum GPA 2.0", "rule": "min_gpa: 2.0"}]}


def _applicant(**overrides):
    app = {
        "id": "app-1",
        "name": "Jane Doe",
        "civilId": "290010112345",
        "specialization": "CS",
        "institution": "KU",
        "gpa": "3.1",
        "aiMatchPercent": 40,
        "aiSummaryText": "Earlier summary.",
        "requirements": [{"id": "req-1", "label": "Minimum GPA 2.0", "passed": True, "severity": "ok"}],
        "attachments": [{"id": "doc-1", "title": "Transcript", "docType": "transcript", "status": "Missing"}],
        "extractedDocsData": {
            "doc-1": {"fileName": "old.pdf", "docType": "transcript", "extractedFields": {"gpa": "3.0"}}
        },
    }
    app.update(overrides)
    return app


def test_a_failed_document_check_records_nothing_as_read(monkeypatch, threads):
    _model(monkeypatch, threads, error=TimeoutError("model timed out"))
    saved = _capture(monkeypatch, "update_applicant_after_doc_scan")
    asyncio.run(
        engine.scan_and_evaluate_applicant_document(
            JOB, _applicant(), "doc-1", "new.pdf", b"%PDF-1.4", "application/pdf"
        )
    )
    assert "doc-1" not in saved["extracted_docs_data"]
    [doc] = saved["attachments"]
    assert (
        doc["status"] == "Needs review" and doc["aiCheckFailed"] is True and doc["fileUri"].startswith("gs://bucket/")
    )
    assert "failed (TimeoutError)" in doc["aiNote"]
    assert saved["requirements"][0]["passed"] is True
    assert saved["ai_match_percent"] == 100
    assert saved["ai_provenance"] is None
    assert (
        saved["ai_summary_text"].startswith("The AI check of new.pdf failed")
        and "Earlier summary." in saved["ai_summary_text"]
    )
    assert saved["status"] == "review"
    assert threads.all_off_loop()


def test_a_successful_check_clears_an_earlier_failure(monkeypatch, threads):
    reply = {
        "extractedFields": {"gpa": "3.4"},
        "documentCheck": {"status": "Intact", "aiNote": "Transcript read"},
        "evaluatedRequirements": [{"id": "req-1", "label": "Minimum GPA 2.0", "passed": True}],
        "aiMatchPercent": 90,
    }
    _model(monkeypatch, threads, reply=reply)
    saved = _capture(monkeypatch, "update_applicant_after_doc_scan")
    failed_before = [
        {"id": "doc-1", "title": "Transcript", "docType": "transcript", "status": "Needs review", "aiCheckFailed": True}
    ]
    asyncio.run(
        engine.scan_and_evaluate_applicant_document(
            JOB, _applicant(attachments=failed_before), "doc-1", "new.pdf", b"%PDF-1.4", "application/pdf"
        )
    )
    [doc] = saved["attachments"]
    assert "aiCheckFailed" not in doc and doc["status"] == "Intact"
    assert saved["extracted_docs_data"]["doc-1"]["extractedFields"]["gpa"] == "3.4"


BATCH_JOB = {
    "id": "job-1",
    "requirements": [{"id": "req-1", "label": "Minimum GPA 2.0"}],
    "requiredDocuments": [{"id": "doc-1", "title": "Civil ID", "docType": "civil_id", "required": True}],
}
FILES = [("civil.pdf", b"%PDF-1.4", "application/pdf"), ("transcript.pdf", b"%PDF-1.4", "application/pdf")]


def test_files_the_ai_could_not_read_stay_unchecked(monkeypatch, threads):
    _model(monkeypatch, threads, error=RuntimeError("model unavailable"))
    saved = _capture(monkeypatch, "insert_full_applicant")
    asyncio.run(engine.create_applicant_from_files(BATCH_JOB, FILES))
    assert [e["status"] for e in saved["extra_attachments"]] == ["Needs review", "Needs review"]
    assert all(
        e["aiCheckFailed"] and "could not read the uploaded files (RuntimeError)" in e["aiNote"]
        for e in saved["extra_attachments"]
    )
    assert set(saved["extracted_docs_data"]) == {"__hardcodedChecks"}
    identity = next(r for r in saved["requirements"] if r["id"] == "__identity_consistency__")
    assert identity["passed"] is False and identity["severity"] == "warning"
    assert "could not read the uploaded files" in saved["ai_summary_text"]
    assert saved["status"] == "review" and saved["attachments"][0]["status"] == "Missing"
    names = next(c for c in saved["extracted_docs_data"]["__hardcodedChecks"] if c["id"] == "hc_name_consistency")
    assert names["status"] == "warning"
    assert threads.all_off_loop()


def test_a_file_the_model_left_unclassified_is_not_marked_intact(monkeypatch, threads):
    reply = {
        "profile": {"name": "Jane Doe", "civilId": "290010112345"},
        "slotResults": [
            {"docId": "doc-1", "uploadedFileIndex": 0, "status": "Intact", "extractedFields": {"fullName": "Jane Doe"}}
        ],
        "extraDocuments": [],
        "evaluatedRequirements": [{"id": "req-1", "label": "Minimum GPA 2.0", "passed": True}],
        "aiMatchPercent": 80,
    }
    _model(monkeypatch, threads, reply=reply)
    saved = _capture(monkeypatch, "insert_full_applicant")
    asyncio.run(engine.create_applicant_from_files(BATCH_JOB, FILES))
    [extra] = saved["extra_attachments"]
    assert extra["status"] == "Needs review" and extra["aiCheckFailed"] is True
    assert "did not classify this file" in extra["aiNote"]
    assert "doc-1" in saved["extracted_docs_data"] and extra["id"] not in saved["extracted_docs_data"]
    assert saved["attachments"][0]["status"] == "Intact"


def test_an_announcement_the_ai_could_not_read_is_flagged(monkeypatch, threads):
    _model(monkeypatch, threads, error=RuntimeError("model unavailable"))
    draft = asyncio.run(engine.extract_job_announcement_from_file("vacancy.png", b"\x89PNG", "image/png"))
    assert draft["extractionFailed"] is True and "could not read this announcement" in draft["extractedSummary"]
    assert draft["announcementImageUri"].startswith("gs://bucket/")
    assert threads.all_off_loop()


TWO_REQ_JOB = {
    "id": "job-1",
    "requirements": [
        {"id": "req-1", "label": "Minimum GPA 2.0"},
        {"id": "req-2", "label": "Engineering degree"},
    ],
    "requiredDocuments": [{"id": "doc-1", "title": "Civil ID", "docType": "civil_id", "required": True}],
}
SPLIT_RESULT = [
    {"id": "req-1", "label": "Minimum GPA 2.0", "value": "GPA 3.1 on transcript", "passed": True},
    {"id": "req-2", "label": "Engineering degree", "value": "Degree is in Business", "passed": False},
]


def test_a_document_check_scores_from_requirements_not_the_model_number(monkeypatch, threads):
    reply = {
        "extractedFields": {"gpa": "3.1"},
        "documentCheck": {"status": "Intact", "aiNote": "Transcript read"},
        "evaluatedRequirements": SPLIT_RESULT,
        "aiMatchPercent": 99,
    }
    _model(monkeypatch, threads, reply=reply)
    saved = _capture(monkeypatch, "update_applicant_after_doc_scan")
    asyncio.run(
        engine.scan_and_evaluate_applicant_document(
            TWO_REQ_JOB, _applicant(), "doc-1", "new.pdf", b"%PDF-1.4", "application/pdf"
        )
    )
    assert saved["ai_match_percent"] == 50
    provenance = saved["ai_provenance"]
    assert provenance["source"] == "llm" and provenance["model"] == "test-model"
    assert provenance["prompt"] == "applicant_document_check" and len(provenance["promptVersion"]) == 12


def test_files_are_scored_from_requirements_not_the_model_number(monkeypatch, threads):
    reply = {
        "profile": {"name": "Jane Doe", "civilId": "290010112345"},
        "slotResults": [
            {"docId": "doc-1", "uploadedFileIndex": 0, "status": "Intact", "extractedFields": {"fullName": "Jane Doe"}}
        ],
        "extraDocuments": [],
        "evaluatedRequirements": SPLIT_RESULT,
        "aiMatchPercent": 95,
    }
    _model(monkeypatch, threads, reply=reply)
    saved = _capture(monkeypatch, "insert_full_applicant")
    asyncio.run(engine.create_applicant_from_files(TWO_REQ_JOB, FILES))
    assert saved["ai_match_percent"] == 50
    assert saved["ai_provenance"]["source"] == "llm"
    assert saved["ai_provenance"]["prompt"] == "applicant_batch_extraction"


def test_files_the_ai_could_not_read_carry_no_model_provenance(monkeypatch, threads):
    _model(monkeypatch, threads, error=RuntimeError("model unavailable"))
    saved = _capture(monkeypatch, "insert_full_applicant")
    asyncio.run(engine.create_applicant_from_files(TWO_REQ_JOB, FILES))
    assert saved["ai_provenance"] is None and saved["ai_match_percent"] == 0
