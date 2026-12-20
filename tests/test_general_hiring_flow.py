from __future__ import annotations

import asyncio
import io
from datetime import date

import pytest

from talentdesk.adapters.outbound.documents import pdf as ocr
from talentdesk.application import extraction as engine
from talentdesk.application import general_hiring as gh
from talentdesk.domain import general_hiring as candidate_states
from talentdesk.domain import workbook

TODAY = date(2026, 12, 12)
COLUMNS = [
    {"key": k, "role": k, "header": h}
    for k, h in [
        ("gender", "Gender"),
        ("nationality", "Nationality"),
        ("age", "Age"),
        ("degree", "Bachelor Degree"),
        ("awardedYear", "Awarded Year"),
        ("totalExperience", "Total Experience"),
        ("currentEmployer", "Current Employer"),
        ("currentCountry", "Current Country"),
        ("currentCity", "Current City"),
        ("agent", "Agent"),
    ]
]
POSITION = {
    "id": "pos-1",
    "designation": "Mechanical Engineer",
    "code": "M01",
    "minDegree": "Bachelor in Mechanical Engineering",
    "minExperience": "15 Years",
    "source": "key",
}


def _facts(**changes):
    facts = {
        "gender": {"value": "Male", "quote": "Gender: Male"},
        "nationality": {"value": "Testland", "quote": "Nationality: Testland"},
        "age": {"value": ""},
        "date_of_birth": {"value": ""},
        "bachelor_degree": {
            "value": "B.Sc. Mechanical Engineering",
            "awarded": "2008-06",
            "quote": "B.Sc. Mechanical Engineering 2008",
            "sure": True,
        },
        "work_history": [
            {"employer": "Made Up Drilling", "start": "2008-09", "end": "2015-03", "quote": "Made Up Drilling"},
            {"employer": "Sample Oil", "start": "2015-04", "end": "Present", "quote": "Sample Oil 2015 - Present"},
            {"employer": "Trainee Works", "start": "2007-06", "end": "2007-08", "internship": True},
        ],
        "current_employer": {"value": "Sample Oil", "quote": "Sample Oil"},
        "current_country": {"value": ""},
        "current_city": {"value": "Sample City", "quote": "Sample City"},
        "agent": {"value": ""},
        "passport": {"found": False},
        "extra": {},
    }
    facts.update(changes)
    return facts


def _met():
    return {"degree": {"verdict": "met", "reason": "B.Sc. Mechanical Engineering"}}


def test_empty_columns_are_filled_by_the_rules_and_not_stated_when_the_cv_does_not_say():
    filled, check, exp = gh.build_fields(
        _facts(), COLUMNS, {"name": "Test Person"}, POSITION, _met(), candidate_name="Test Person", today=TODAY
    )
    assert filled["gender"]["value"] == "Male" and filled["currentEmployer"]["value"] == "Sample Oil"
    assert filled["currentCountry"] == {**filled["currentCountry"], "value": "Not Stated", "status": "missing"}
    assert filled["agent"]["value"] == "Not Stated"
    assert filled["age"]["value"] == "Not Stated"
    assert filled["awardedYear"]["value"] == "2008"
    assert filled["totalExperience"]["value"] == exp.text == "18 years"
    assert filled["totalExperience"]["source"] == "computed" and "internship" in filled["totalExperience"]["note"]
    assert check["overall"] == "met" and check["experience"]["verdict"] == "met"
    assert filled["remarks"]["value"].startswith("Meets the minimum degree")
    assert gh.candidate_status(filled, check) == "Completed"


def test_age_is_filled_only_when_the_documents_state_it():
    stated = gh.build_fields(
        _facts(age={"value": "39", "quote": "Age: 39"}), COLUMNS, {}, POSITION, _met(), candidate_name="A", today=TODAY
    )[0]
    assert stated["age"]["value"] == "39"
    for born in ("1985-04-10", "1985"):
        filled = gh.build_fields(
            _facts(date_of_birth={"value": born}), COLUMNS, {}, POSITION, _met(), candidate_name="A", today=TODAY
        )[0]
        assert filled["age"]["value"] == "Not Stated" and filled["age"]["status"] == "missing"
    passport = _facts(passport={"found": True, "name": "A", "date_of_birth": "1985-04-10", "quote": "P<TST"})
    assert (
        gh.build_fields(passport, COLUMNS, {}, POSITION, _met(), candidate_name="A", today=TODAY)[0]["age"]["value"]
        == "Not Stated"
    )


def test_an_extra_column_the_cv_does_not_answer_is_not_stated_never_blank():
    columns = COLUMNS + [
        {"key": "col_Q", "role": "custom", "header": "Languages"},
        {"key": "col_R", "role": "custom", "header": "Visa"},
    ]
    facts = _facts(extra={"Languages": {"value": "Arabic, English", "quote": "Arabic, English"}})
    filled = gh.build_fields(facts, columns, {}, POSITION, _met(), candidate_name="A", today=TODAY)[0]
    assert filled["col_Q"]["value"] == "Arabic, English"
    assert filled["col_R"]["value"] == "Not Stated" and filled["col_R"]["status"] == "missing"


DOCUMENT = "\n".join(
    [
        "Test Person",
        "Gender: Male",
        "Nationality: Testland",
        "B.Sc. Mechanical Engineering 2008",
        "Made Up Drilling 2008 - 2015",
        "Sample Oil 2015 - Present",
        "Sample City",
    ]
)


def test_values_whose_quoted_words_are_in_the_documents_stay_as_read():
    filled, check, _ = gh.build_fields(
        _facts(),
        COLUMNS,
        {"name": "Test Person"},
        POSITION,
        _met(),
        candidate_name="Test Person",
        today=TODAY,
        document_text=DOCUMENT,
    )
    assert all(v["status"] != "warning" for v in filled.values())
    assert gh.candidate_status(filled, check) == "Completed" and check["readingFlags"] == []


def test_a_value_whose_quote_is_not_in_the_documents_is_marked_to_check():
    facts = _facts(
        nationality={"value": "Otherland", "quote": "Nationality: Otherland"}, current_employer={"value": "Ghost Corp"}
    )
    filled, check, _ = gh.build_fields(
        facts,
        COLUMNS,
        {"name": "Test Person"},
        POSITION,
        _met(),
        candidate_name="Test Person",
        today=TODAY,
        document_text=DOCUMENT,
    )
    assert (
        filled["nationality"]["status"] == "warning" and "not found in the documents" in filled["nationality"]["note"]
    )
    assert filled["currentEmployer"]["status"] == "warning"
    assert filled["gender"]["status"] == "ok"
    assert any("Nationality" in f and "Current Employer" in f for f in check["flags"])
    assert "Not found in the documents" in filled["remarks"]["value"]
    assert gh.candidate_status(filled, check) == "Needs Review"


def test_ocr_noise_and_line_breaks_do_not_make_a_quote_unfound():
    words = gh.DocumentWords("Made  Up\nDrilling, 2008 -\n2015\nB.Sc Mechanical Engineering (2008)")
    assert words.has("Made Up Drilling 2008 - 2015") and words.has("B.Sc. Mechanical Engineering 2008")
    assert not words.has("Sample Oil 2015 - Present") and not words.has("")


def test_what_the_reading_could_not_see_is_flagged_and_kept_for_a_later_check(monkeypatch):
    monkeypatch.setattr(gh, "TEXT_LIMIT", 40)
    text = "[PAGE 1]\nTest Person\n\n[PAGE 2]\nMore text that runs past the limit\n\n[PAGE 3]\nPassport"
    flags = gh.reading_flags(text, 3, [3])
    assert any("Scanned page 3 could not be read" in f for f in flags)
    assert any("read pages 1 to 2 of 3" in f for f in flags)
    filled, check, _ = gh.build_fields(
        _facts(), COLUMNS, {}, POSITION, _met(), candidate_name="A", today=TODAY, read_flags=flags
    )
    assert check["readingFlags"] == flags and gh.candidate_status(filled, check) == "Needs Review"
    again = gh.build_fields(
        _facts(reading_flags=flags), COLUMNS, {}, POSITION, _met(), candidate_name="A", today=TODAY
    )[1]
    assert all(f in again["flags"] for f in flags)


def test_the_passport_decides_gender_and_nationality_and_a_difference_is_flagged():
    facts = _facts(
        passport={"found": True, "name": "Test Person", "gender": "F", "nationality": "Otherland", "quote": "P<OTH"}
    )
    filled, check, _ = gh.build_fields(
        facts, COLUMNS, {"name": "Test Person"}, POSITION, _met(), candidate_name="Test Person", today=TODAY
    )
    assert filled["gender"]["value"] == "Female" and filled["gender"]["source"] == "passport"
    assert filled["nationality"]["value"] == "Otherland" and filled["nationality"]["status"] == "warning"
    assert any("nationality" in flag for flag in check["flags"])
    assert gh.candidate_status(filled, check) == "Needs Review"


def test_experience_under_the_minimum_is_not_met_and_the_reason_says_by_how_much():
    facts = _facts(work_history=[{"employer": "Sample Oil", "start": "2019-01", "end": "Present"}])
    filled, check, _ = gh.build_fields(facts, COLUMNS, {}, POSITION, _met(), candidate_name="A", today=TODAY)
    assert check["experience"]["verdict"] == "notMet" and check["overall"] == "notMet"
    assert "under the 15 years asked" in check["experience"]["reason"]
    assert "Does not meet the minimum experience" in filled["remarks"]["value"]
    assert gh.candidate_status(filled, check) == "Completed"


def test_what_a_requirement_asks_beyond_its_years_is_the_models_judgement():
    position = dict(POSITION, minExperience="5 years in drilling after the master degree")
    opinion = {"degree": {"verdict": "met"}, "experience_conditions": {"verdict": "unclear", "reason": ""}}
    _filled, check, _ = gh.build_fields(_facts(), COLUMNS, {}, position, opinion, candidate_name="A", today=TODAY)
    assert check["experience"]["verdict"] == "check" and check["overall"] == "check"


def test_a_position_without_minimums_is_not_evaluated():
    position = dict(POSITION, minDegree="", minExperience="")
    filled, check, _ = gh.build_fields(_facts(), COLUMNS, {}, position, {}, candidate_name="A", today=TODAY)
    assert check["overall"] == "notEvaluated"
    assert filled["remarks"]["value"].startswith("No minimum requirements")


def test_a_cv_naming_someone_else_than_its_row_is_flagged():
    filled, check, _ = gh.build_fields(
        _facts(), COLUMNS, {"name": "Row Person"}, POSITION, _met(), candidate_name="Different Human", today=TODAY
    )
    assert any("does not match" in flag for flag in check["flags"])
    assert gh.candidate_status(filled, check) == "Needs Review"


def test_a_cv_file_finds_its_row_by_the_file_name_written_in_it_then_by_the_candidates_name():
    rows = [
        {"id": "a", "name": "Alpha Beta Gamma", "cv": ""},
        {"id": "b", "name": "Delta Epsilon", "cv": "delta_cv.pdf"},
    ]
    assert gh.match_file_to_row("Delta_CV.pdf", rows)["id"] == "b"
    assert gh.match_file_to_row("Alpha Beta Gamma CV.docx", rows)["id"] == "a"
    assert gh.match_file_to_row("unrelated.pdf", rows) is None
    assert gh.match_name_to_row(["Alpha Beta Gamma"], rows)["id"] == "a"


def test_an_upload_is_split_into_the_workbook_and_the_cvs():
    book = workbook.new_workbook([("name", "Name"), ("designation", "Position")], [{"name": "A", "designation": "B"}])
    found, cvs = gh.split_files([("list.xlsx", book), ("cv.pdf", b"%PDF-1.4 made up")])
    assert found[0] == "list.xlsx" and [n for n, _ in cvs] == ["cv.pdf"]
    with pytest.raises(gh.UploadError):
        gh.split_files([("one.xlsx", book), ("two.xlsx", book)])
    with pytest.raises(gh.UploadError):
        gh.split_files([("notes.zip", b"PK\x03\x04 nothing")])
    with pytest.raises(gh.UploadError):
        gh.split_files([])


def test_a_word_cv_becomes_text_when_libreoffice_is_missing(monkeypatch):
    import docx
    import fitz

    document = docx.Document()
    document.add_paragraph("Made Up Person, Engineer")
    out = io.BytesIO()
    document.save(out)
    monkeypatch.setattr(ocr, "convert_office_to_pdf", lambda data, ext: None)
    pdf = gh.candidate_pdf([("cv.docx", out.getvalue()), ("passport.pdf", _pdf(["Passport of a made up person"]))])
    with fitz.open(stream=pdf, filetype="pdf") as merged:
        assert merged.page_count == 2 and "Made Up Person" in merged[0].get_text()


def _pdf(lines):
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    for n, line in enumerate(lines):
        page.insert_text((50, 60 + 18 * n), line, fontsize=11)
    data = doc.tobytes()
    doc.close()
    return data


CV_LINES = [
    "Test Person",
    "Mechanical Engineer with experience in drilling and maintenance work",
    "B.Sc. Mechanical Engineering 2008",
    "Made Up Drilling 2008 - 2015",
    "Sample Oil 2015 - Present",
    "Gender: Male",
    "Nationality: Testland",
    "Sample City",
]


class FakeStore:
    PROCESSING, NO_CV, FAILED = candidate_states.PROCESSING, candidate_states.NO_CV, candidate_states.FAILED
    SOURCE_WORKBOOK, SOURCE_FILES = candidate_states.SOURCE_WORKBOOK, candidate_states.SOURCE_FILES

    def __init__(self, layout=None, source="workbook"):
        self.batch = {
            "id": "b-1",
            "workbook_json": layout or {},
            "source": source,
            "batch_name": "Made up",
            "workbook_uri": None,
            "workbook_name": None,
        }
        self.positions, self.cvs, self.moved, self.saved = [], {}, [], {}

    async def batch_row_any(self, batch_id):
        return self.batch

    async def batch_row(self, batch_id, owner):
        return self.batch

    async def list_positions(self, batch_id, cur=None):
        return list(self.positions)

    async def add_positions(self, batch_id, items):
        added = []
        for p in items:
            added.append(
                {
                    "id": f"pos-{len(self.positions) + 1}",
                    "designation": p.get("designation") or "",
                    "code": p.get("code") or "",
                    "section": "",
                    "minDegree": p.get("minDegree") or "",
                    "minExperience": p.get("minExperience") or "",
                    "source": p.get("source") or "key",
                }
            )
            self.positions.append(added[-1])
        return added

    async def position(self, batch_id, position_id):
        return next((p for p in self.positions if p["id"] == position_id), None)

    async def candidate(self, batch_id, cv_id):
        return self.cvs.get(cv_id)

    async def candidates(self, batch_id):
        return list(self.cvs.values())

    async def save_result(self, batch_id, cv_id, result):
        self.saved[cv_id] = result
        self.cvs[cv_id].update(
            status=result["status"],
            filled_json=result["filled"],
            check_json=result["check"],
            position_id=result["position_id"],
            candidate=result["candidate"],
        )

    async def fail(self, batch_id, cv_id, error, pdf_uri=None):
        self.cvs[cv_id].update(status="Failed", error=error)

    async def move_into_row(self, batch_id, row_id, loose_id):
        self.moved.append((row_id, loose_id))

    async def touch_batch(self, batch_id):
        return None


@pytest.fixture
def stubs(monkeypatch):
    files = {}
    monkeypatch.setattr(
        gh.storage, "upload_bytes", lambda data, key, mime: files.setdefault(f"gs://b/{key}", data) and f"gs://b/{key}"
    )
    monkeypatch.setattr(gh.storage, "download_bytes", lambda uri: files.get(uri))

    async def no_boxes(uri, layout, sections):
        return False

    monkeypatch.setattr(engine, "fill_missing_field_boxes", no_boxes)
    return files


def _reply(**changes):
    reply = {
        "candidate_name": "Test Person",
        "applied_position": "",
        "title": "Mechanical Engineer",
        "confidence": 90,
        "skills_summary": "Drilling",
        "sections": [],
        "facts": _facts(),
        "requirements": _met(),
    }
    reply.update(changes)
    return reply


def test_a_workbook_rows_cv_is_read_into_its_columns(monkeypatch, stubs):
    store = FakeStore(
        layout={
            "columns": [
                {"key": c["key"], "role": c["role"], "header": c["header"], "index": n}
                for n, c in enumerate(COLUMNS, start=5)
            ],
            "remarksColumn": {"index": 20, "header": "Remarks"},
        }
    )
    store.positions.append(POSITION)
    stubs["gs://b/src/cv.pdf"] = _pdf(CV_LINES)
    store.cvs["cv-1"] = {
        "id": "cv-1",
        "status": "Processing",
        "row_number": 4,
        "position_id": "pos-1",
        "row_json": {"name": "Test Person", "code": "M01", "gender": "Male"},
        "source_files_json": [{"name": "cv.pdf", "uri": "gs://b/src/cv.pdf"}],
    }
    monkeypatch.setattr(gh, "general_hiring_store", store)
    monkeypatch.setattr(gh, "_model_json", lambda system, user: _reply())
    asyncio.run(gh.process_candidate("b-1", "cv-1", today=TODAY))
    result = store.saved["cv-1"]
    assert result["status"] == "Completed" and result["position_id"] == "pos-1"
    assert "gender" not in result["filled"]
    assert result["filled"]["totalExperience"]["value"] == "18 years"
    hiring = result["sections"][0]
    assert hiring["id"] == "hiring" and hiring["fields"][-1]["key"] == "remarks"
    degree = next(f for f in hiring["fields"] if f["key"] == "degree")
    assert degree["label"] == "Bachelor Degree" and degree["bounding_boxes"]


def test_a_candidate_whose_scanned_pages_could_not_be_read_is_to_check(monkeypatch, stubs):
    store = FakeStore(
        layout={
            "columns": [
                {"key": c["key"], "role": c["role"], "header": c["header"], "index": n}
                for n, c in enumerate(COLUMNS, start=5)
            ]
        }
    )
    store.positions.append(POSITION)
    stubs["gs://b/src/cv.pdf"] = _pdf(CV_LINES)
    store.cvs["cv-1"] = {
        "id": "cv-1",
        "status": "Processing",
        "row_number": 4,
        "position_id": "pos-1",
        "row_json": {"name": "Test Person", "code": "M01"},
        "source_files_json": [{"name": "cv.pdf", "uri": "gs://b/src/cv.pdf"}],
    }
    real = ocr.extract_pdf_layout_checked

    def failing_scan(pdf):
        text, pages, layout, _failed = real(pdf)
        return text, pages, layout, [2]

    monkeypatch.setattr(gh.pdf_reader, "extract_pdf_layout_checked", failing_scan)
    monkeypatch.setattr(gh, "general_hiring_store", store)
    monkeypatch.setattr(gh, "_model_json", lambda system, user: _reply())
    asyncio.run(gh.process_candidate("b-1", "cv-1", today=TODAY))
    result = store.saved["cv-1"]
    assert result["status"] == "Needs Review"
    assert any("Scanned page 2" in f for f in result["check"]["flags"])
    assert result["facts"]["reading_flags"] == result["check"]["readingFlags"]


def test_loose_cvs_go_to_the_position_they_apply_for_else_to_one_position_to_rename(monkeypatch, stubs):
    store = FakeStore(source="files")
    for n in (1, 2):
        stubs[f"gs://b/src/{n}.pdf"] = _pdf(CV_LINES)
        store.cvs[f"cv-{n}"] = {
            "id": f"cv-{n}",
            "status": "Processing",
            "row_number": None,
            "position_id": None,
            "row_json": {},
            "source_files_json": [{"name": f"{n}.pdf", "uri": f"gs://b/src/{n}.pdf"}],
        }
    monkeypatch.setattr(gh, "general_hiring_store", store)
    replies = iter([_reply(applied_position="Lab Technician"), _reply(applied_position="")])
    monkeypatch.setattr(gh, "_model_json", lambda system, user: next(replies))
    asyncio.run(gh.process_candidate("b-1", "cv-1", today=TODAY))
    asyncio.run(gh.process_candidate("b-1", "cv-2", today=TODAY))
    assert [(p["designation"], p["source"]) for p in store.positions] == [
        ("Lab Technician", "cv"),
        (gh.DEFAULT_POSITION, "default"),
    ]
    assert store.saved["cv-1"]["check"]["overall"] == "notEvaluated"


def test_a_loose_cv_in_a_workbook_batch_fills_the_row_that_names_its_candidate(monkeypatch, stubs):
    store = FakeStore(layout={"columns": [{"key": "name", "role": "name", "header": "Name", "index": 2}]})
    store.positions.append(dict(POSITION, minDegree="", minExperience=""))
    stubs["gs://b/src/x.pdf"] = _pdf(CV_LINES)
    store.cvs["row-1"] = {
        "id": "row-1",
        "status": "No CV",
        "row_number": 4,
        "position_id": "pos-1",
        "row_json": {"name": "Test Person"},
        "source_files_json": [],
    }
    store.cvs["cv-9"] = {
        "id": "cv-9",
        "status": "Processing",
        "row_number": None,
        "position_id": None,
        "row_json": {},
        "source_files_json": [{"name": "x.pdf", "uri": "gs://b/src/x.pdf"}],
    }
    monkeypatch.setattr(gh, "general_hiring_store", store)
    monkeypatch.setattr(gh, "_model_json", lambda system, user: _reply())
    asyncio.run(gh.process_candidate("b-1", "cv-9", today=TODAY))
    assert store.moved == [("row-1", "cv-9")]
    assert store.saved["cv-9"]["position_id"] == "pos-1"


def test_a_failed_model_call_is_a_failure_with_its_reason_never_a_made_up_reading(monkeypatch, stubs):
    store = FakeStore()
    stubs["gs://b/src/cv.pdf"] = _pdf(CV_LINES)
    store.cvs["cv-1"] = {
        "id": "cv-1",
        "status": "Processing",
        "row_number": None,
        "position_id": None,
        "row_json": {},
        "source_files_json": [{"name": "cv.pdf", "uri": "gs://b/src/cv.pdf"}],
    }
    monkeypatch.setattr(gh, "general_hiring_store", store)
    monkeypatch.setattr(gh, "_model_json", lambda system, user: None)
    asyncio.run(gh.process_candidate("b-1", "cv-1", today=TODAY))
    assert store.cvs["cv-1"]["status"] == "Failed" and "Re-run failed" in store.cvs["cv-1"]["error"]
    assert "cv-1" not in store.saved


def test_the_download_is_the_uploaded_workbook_with_its_empty_cells_filled(monkeypatch, stubs):
    import openpyxl
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "CVs"
    for c, text in enumerate(["#", "Name", "Code", "Gender", "Total Experience", "CV"], start=1):
        sheet.cell(row=1, column=c, value=text)
    sheet.append([1, "Test Person", "M01", None, None, None])
    sheet.append([2, "Other Person", "M01", "Female", None, None])
    out = io.BytesIO()
    book.save(out)
    raw = out.getvalue()
    read = workbook.read_workbook(raw, "list.xlsx")
    store = FakeStore(layout=read.layout_json())
    store.batch.update(workbook_uri="gs://b/workbook/list.xlsx", workbook_name="list.xlsx")
    stubs["gs://b/workbook/list.xlsx"] = raw
    store.positions.append(POSITION)
    store.cvs = {
        "cv-1": {
            "id": "cv-1",
            "status": "Completed",
            "row_number": 2,
            "position_id": "pos-1",
            "candidate": "Test Person",
            "row_json": {"number": "1", "name": "Test Person"},
            "source_files_json": [{"name": "cv.pdf"}],
            "filled_json": {
                "gender": {"value": "Male"},
                "totalExperience": {"value": "18 years"},
                "remarks": {"value": "Meets the minimums."},
            },
            "check_json": {"overall": "met"},
        },
        "cv-2": {
            "id": "cv-2",
            "status": "No CV",
            "row_number": 3,
            "position_id": "pos-1",
            "candidate": "Other Person",
            "row_json": {"number": "2", "name": "Other Person"},
            "source_files_json": [],
            "filled_json": {},
            "check_json": {},
        },
    }
    monkeypatch.setattr(gh, "general_hiring_store", store)
    data, name = asyncio.run(gh.download("b-1", "owner"))
    assert name == "list - filled.xlsx"
    sheet = openpyxl.load_workbook(io.BytesIO(data))["CVs"]
    assert (
        sheet["D2"].value == "Male" and sheet["E2"].value == "18 years" and sheet["G2"].value == "Meets the minimums."
    )
    assert sheet["G1"].value == "Remarks" and sheet["D3"].value == "Female"
    assert sheet["G3"].value == "No CV was found for this row."


def test_cvs_without_a_workbook_download_as_a_new_workbook_with_the_same_columns(monkeypatch, stubs):
    import openpyxl

    store = FakeStore(source="files")
    store.positions.append(dict(POSITION, id="pos-1"))
    store.cvs = {
        "cv-1": {
            "id": "cv-1",
            "status": "Completed",
            "row_number": None,
            "position_id": "pos-1",
            "candidate": "Test Person",
            "row_json": {},
            "source_files_json": [{"name": "cv.pdf"}],
            "filled_json": {"gender": {"value": "Male"}, "remarks": {"value": "To check."}},
            "check_json": {"overall": "check"},
        }
    }
    monkeypatch.setattr(gh, "general_hiring_store", store)
    data, name = asyncio.run(gh.download("b-1", "owner"))
    book = openpyxl.load_workbook(io.BytesIO(data))
    head = [c.value for c in book["Candidates"][1]]
    assert head[:3] == ["#", "Name", "Position"] and head[-2:] == ["Requirement check", "Remarks"]
    row = dict(zip(head, [c.value for c in book["Candidates"][2]]))
    assert row["Name"] == "Test Person" and row["Position"] == "Mechanical Engineer" and row["Gender"] == "Male"
    assert row["Requirement check"] == "To check" and row["CV"] == "cv.pdf"
    assert book["Positions"]["C2"].value == "M01"
