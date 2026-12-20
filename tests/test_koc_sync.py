import asyncio
import base64
from datetime import datetime, timezone

import pytest

from talentdesk.adapters.outbound.postgres import local_hiring_store as koc_store
from talentdesk.application.local_hiring.sync import (
    FILE_BATCH_PEOPLE,
    SyncError,
    SyncScope,
    run_sync,
    source_hash,
    sync_statuses,
)
from talentdesk.domain.local_hiring import mapping

from .test_koc_mapping import ADVERT, DOCUMENTS, GPA_ROW, VACANCY, _applicant

NOW = datetime(2026, 12, 3, 9, 30, tzinfo=timezone.utc)
PDF = b"%PDF-1.4\n%test\n%%EOF"


class FakeReader:
    def __init__(self, applicants=None, documents=DOCUMENTS, gpa=(GPA_ROW,), files=(), moved=()):
        self._applicants = list(applicants if applicants is not None else [_applicant()])
        self._moved = list(moved)
        self._documents, self._gpa, self._files = list(documents), list(gpa), list(files)
        self.calls = []

    async def advert_ids(self):
        self.calls.append(("advert_ids",))
        return sorted({int(a["ADVERTISEMENT_ID"]) for a in self._applicants if a["ADVERTISEMENT_ID"]})

    async def adverts(self, advert_ids=None):
        self.calls.append(("adverts", advert_ids))
        return [dict(ADVERT)] if ADVERT["ADVERTISEMENT_ID"] in (advert_ids or []) else []

    async def vacancies(self, *, advert_id=None, vacancy_ids=None):
        self.calls.append(("vacancies", advert_id, vacancy_ids))
        return [dict(VACANCY)] if advert_id == ADVERT["ADVERTISEMENT_ID"] else []

    async def applicants(self, **kwargs):
        self.calls.append(("applicants", kwargs))
        rows = [
            a for a in (*self._applicants, *self._moved) if kwargs.get("advert_id") in (None, a["ADVERTISEMENT_ID"])
        ]
        if kwargs.get("advert_id") is None and kwargs.get("without_advert"):
            rows = [a for a in rows if not a["ADVERTISEMENT_ID"]]
        if kwargs.get("vacancy_id"):
            rows = [a for a in rows if a["VACANCY_ID"] == kwargs["vacancy_id"]]
        if kwargs.get("assignment_ids"):
            wanted = set(kwargs["assignment_ids"])
            return [dict(a) for a in rows if a["ASSIGNMENT_ID"] in wanted]
        return [dict(a) for a in rows if a not in self._moved]

    async def documents(self, person_ids):
        self.calls.append(("documents", list(person_ids)))
        return [dict(d) for d in self._documents if d["PERSON_ID"] in person_ids]

    async def gpa_details(self, *, person_ids=None, assignment_ids=None):
        self.calls.append(("gpa", assignment_ids))
        return [dict(g) for g in self._gpa if g["ASSIGNMENT_ID"] in (assignment_ids or [])]

    async def document_contents(self, person_ids):
        self.calls.append(("contents", list(person_ids)))
        return [dict(f) for f in self._files if f["PERSON_ID"] in person_ids]


class FakeStore:
    def __init__(self):
        self.jobs, self.applicants, self.checked, self.saved = {}, {}, set(), []

    async def upsert_job(self, job, owner):
        existing = self.jobs.get(job["kocVacancyId"])
        stored = dict(job, id=existing["id"] if existing else f"job-{len(self.jobs) + 1}")
        self.jobs[job["kocVacancyId"]] = stored
        return stored, existing is None

    async def upsert_applicant(self, job_id, app, source_hash=None):
        key = (job_id, app["kocAssignmentId"])
        existing = self.applicants.get(key)
        if existing and existing["id"] in self.checked:
            return existing, "kept_checks"
        if existing and existing.get("_hash") == source_hash:
            return existing, "unchanged"
        stored = dict(app, id=existing["id"] if existing else f"app-{len(self.applicants) + 1}", _hash=source_hash)
        if existing:
            stored.update(attachments=existing.get("attachments"), extraAttachments=existing.get("extraAttachments"))
        self.applicants[key] = stored
        return stored, ("updated" if existing else "created")

    async def save_attachments(self, job_id, applicant_id, attachments, extras):
        self.saved.append((job_id, applicant_id, attachments, extras))
        for key, app in self.applicants.items():
            if app["id"] == applicant_id:
                self.applicants[key] = dict(app, attachments=attachments, extraAttachments=extras)
        return {"id": applicant_id, "attachments": attachments, "extraAttachments": extras}

    async def koc_assignment_ids(self, job_id):
        return sorted(assignment for (job, assignment) in self.applicants if job == job_id)


def _sync(reader, store, scope=SyncScope(3754644, 64664, ("Active Application",)), **kwargs):
    kwargs.setdefault("now", NOW)
    return asyncio.run(run_sync(reader, scope, "owner", store=store, **kwargs))


def test_first_sync_creates_the_job_and_its_applicants():
    reader, store = FakeReader(applicants=[_applicant(), _applicant(ASSIGNMENT_ID=1002, PERSON_ID=2002)]), FakeStore()
    report = _sync(reader, store)
    assert report.jobs == [{"jobId": "job-1", "kocVacancyId": 64664, "created": True, "applicants": 2}]
    assert report.applicants_created == 2 and report.documents_listed == 3
    assert ("vacancies", 3754644, [64664]) in reader.calls
    applicant_call = next(c for c in reader.calls if c[0] == "applicants")[1]
    assert applicant_call == {
        "advert_id": 3754644,
        "vacancy_id": 64664,
        "statuses": ["Active Application", *mapping.APPROVED_STATUSES],
    }
    assert ("gpa", [1001, 1002]) in reader.calls
    assert not any(c[0] == "contents" for c in reader.calls)
    json_report = report.to_json()
    assert json_report["applicantsCreated"] == 2 and json_report["includeFiles"] is False


def test_a_second_sync_updates_instead_of_adding_and_leaves_unchanged_data_alone():
    store = FakeStore()
    _sync(FakeReader(), store)
    report = _sync(FakeReader(), store, now=datetime(2026, 12, 4, 9, 30, tzinfo=timezone.utc))
    assert report.jobs[0]["created"] is False
    assert report.applicants_created == 0 and report.applicants_unchanged == 1 and report.applicants_updated == 0
    report = _sync(FakeReader(applicants=[_applicant(APPLICANT_STATUS="Technical Test Passed")]), store)
    assert report.applicants_updated == 1
    assert len(store.jobs) == 1 and len(store.applicants) == 1


def test_only_kocs_own_data_decides_whether_an_applicant_is_new():
    row = _applicant()
    base = source_hash(row, GPA_ROW, DOCUMENTS, VACANCY)
    assert (
        source_hash(
            dict(row, LAST_UPDATE_DATE="2026-12-09T00:00:00"),
            GPA_ROW,
            list(reversed(DOCUMENTS)),
            dict(VACANCY, VACANCY_NAME="Renamed", BRIEF_DESCRIPTION="<p>New</p>"),
        )
        == base
    )
    assert source_hash(dict(row, APPLICANT_STATUS="Unsuitable"), GPA_ROW, DOCUMENTS, VACANCY) != base
    assert source_hash(row, dict(GPA_ROW, CURRENT_GPA="3.90"), DOCUMENTS, VACANCY) != base
    assert source_hash(row, GPA_ROW, DOCUMENTS[:-1], VACANCY) != base
    assert source_hash(row, GPA_ROW, DOCUMENTS, dict(VACANCY, MINIMUM_GPA="3.5")) != base


def _stored(**columns):
    return {
        "koc_source_hash": None,
        "koc_state_json": {"applicantStatus": "Active Application", "syncedAt": "x"},
        **columns,
    }


def test_a_stored_applicant_has_new_data_only_when_koc_changed_it():
    app = {"kocState": {"applicantStatus": "Active Application", "syncedAt": "y"}}
    assert koc_store.koc_data_changed(_stored(koc_source_hash="h1"), app, "h1") is False
    assert koc_store.koc_data_changed(_stored(koc_source_hash="h1"), app, "h2") is True
    assert koc_store.koc_data_changed(_stored(), app, "h1") is False
    assert koc_store.koc_data_changed(_stored(), {"kocState": {"applicantStatus": "Unsuitable"}}, "h1") is True
    assert koc_store.koc_data_changed(_stored(koc_source_hash="h1"), app, None) is True


def test_applicants_the_ai_already_checked_keep_their_checks():
    reader, store = FakeReader(), FakeStore()
    _sync(reader, store)
    store.checked.add("app-1")
    report = _sync(reader, store)
    assert report.applicants_kept_checks == 1 and report.applicants_updated == 0


def test_applicants_already_in_the_agent_are_refreshed_whatever_their_status_now():
    first, second = _applicant(), _applicant(ASSIGNMENT_ID=1002, PERSON_ID=2002)
    store = FakeStore()
    _sync(FakeReader(applicants=[first, second]), store)
    reader = FakeReader(applicants=[first], moved=[dict(second, APPLICANT_STATUS="Unsuitable")])
    report = _sync(reader, store)
    by_ids = [c[1] for c in reader.calls if c[0] == "applicants" and c[1].get("assignment_ids")]
    assert by_ids == [{"advert_id": 3754644, "vacancy_id": 64664, "assignment_ids": [1002]}]
    assert report.applicants_updated == 1 and report.applicants_unchanged == 1 and report.jobs[0]["applicants"] == 2
    assert store.applicants[("job-1", 1002)]["kocState"]["applicantStatus"] == "Unsuitable"


def test_files_reach_applicants_whose_documents_were_checked_without_replacing_any():
    files = [
        {
            "PERSON_ID": 2001,
            "FILE_NAME": "civil.pdf",
            "DOCUMENT_TYPE": "Civil ID / البطاقة المدنية",
            "DOCUMENT_CLOB": _clob(PDF),
        }
    ]
    store = FakeStore()
    _sync(FakeReader(), store)
    store.checked.add("app-1")
    report = _sync(
        FakeReader(files=files), store, include_files=True, upload=lambda data, key, mime: f"gs://bucket/{key}"
    )
    assert report.applicants_kept_checks == 1 and report.files_received == 1
    _, _, attachments, _ = store.saved[-1]
    assert next(a for a in attachments if a["docType"] == "civil_id")["fileName"] == "civil.pdf"
    again = _sync(FakeReader(files=files), store, include_files=True, upload=lambda *a: pytest.fail("stored twice"))
    assert again.files_received == 0


def test_files_from_oracle_land_in_their_slots():
    clob = "\n".join(base64.b64encode(PDF).decode()[i : i + 16] for i in range(0, len(base64.b64encode(PDF)), 16))
    files = [
        {
            "PERSON_ID": 2001,
            "FILE_NAME": "civil.pdf",
            "DOCUMENT_TYPE": "Civil ID / البطاقة المدنية",
            "DOCUMENT_CLOB": clob,
        }
    ]
    uploads = []

    def upload(data, key, mime):
        uploads.append((data, key, mime))
        return f"gs://bucket/{key}"

    reader, store = FakeReader(files=files), FakeStore()
    report = _sync(reader, store, include_files=True, upload=upload)
    assert report.files_received == 1
    [(data, key, mime)] = uploads
    assert data == PDF and mime == "application/pdf"
    assert key.startswith("applicants/job-1/app-1/oracle_koc-civil_id_")
    _, _, attachments, _ = store.saved[0]
    civil = next(a for a in attachments if a["docType"] == "civil_id")
    assert civil["fileUri"] == f"gs://bucket/{key}" and civil["oracleFile"] is True
    assert civil["aiNote"] == "Received from Oracle; not checked yet."


def _clob(data: bytes) -> str:
    return base64.b64encode(data).decode()


def test_every_file_of_a_type_can_be_opened_not_only_the_first():
    civil = "Civil ID / البطاقة المدنية"
    files = [
        {"PERSON_ID": 2001, "FILE_NAME": "civil-front.pdf", "DOCUMENT_TYPE": civil, "DOCUMENT_CLOB": _clob(PDF)},
        {"PERSON_ID": 2001, "FILE_NAME": "civil-back.pdf", "DOCUMENT_TYPE": civil, "DOCUMENT_CLOB": _clob(PDF + b" ")},
        {"PERSON_ID": 2001, "FILE_NAME": "civil-back.pdf", "DOCUMENT_TYPE": civil, "DOCUMENT_CLOB": _clob(PDF + b" ")},
    ]
    reader, store = FakeReader(files=files), FakeStore()
    report = _sync(reader, store, include_files=True, upload=lambda data, key, mime: f"gs://bucket/{key}")
    assert report.files_received == 2
    _, _, attachments, extras = store.saved[0]
    slot = next(a for a in attachments if a["docType"] == "civil_id")
    assert slot["fileName"] == "civil-front.pdf" and slot["fileUri"]
    [back] = [e for e in extras if e.get("extraFileOf")]
    assert back["extraFileOf"] == slot["id"] and back["id"] == "koc-file-1"
    assert back["fileName"] == "civil-back.pdf" and back["fileUri"] and back["docType"] == "civil_id"
    assert back["subtitle"] == "Another file of this document" and back["oracleFile"] is True


def test_a_file_oracle_keeps_without_an_extension_gets_one_and_any_type_is_kept():
    gif = b"GIF89a" + bytes(40)
    files = [
        {
            "PERSON_ID": 2001,
            "FILE_NAME": "civil",
            "DOCUMENT_TYPE": "Civil ID / البطاقة المدنية",
            "DOCUMENT_CLOB": _clob(PDF),
        },
        {"PERSON_ID": 2001, "FILE_NAME": "photo", "DOCUMENT_TYPE": "Photo", "DOCUMENT_CLOB": _clob(gif)},
    ]
    uploads = []

    def upload(data, key, mime):
        uploads.append((key, mime))
        return f"gs://bucket/{key}"

    reader, store = FakeReader(files=files), FakeStore()
    report = _sync(reader, store, include_files=True, upload=upload)
    assert report.files_received == 2 and not report.warnings
    _, _, attachments, extras = store.saved[0]
    rows = {r["fileName"]: r for r in (*attachments, *extras) if r.get("fileUri")}
    assert rows["civil.pdf"]["mimeType"] == "application/pdf"
    assert rows["photo.gif"]["mimeType"] == "image/gif"
    assert sorted(m for _, m in uploads) == ["application/pdf", "image/gif"]


def test_an_unreadable_file_is_reported_not_stored():
    files = [{"PERSON_ID": 2001, "FILE_NAME": "x.pdf", "DOCUMENT_TYPE": "Civil ID", "DOCUMENT_CLOB": "not base64 !!"}]
    reader, store = FakeReader(files=files), FakeStore()
    report = _sync(reader, store, include_files=True, upload=lambda *a: pytest.fail("nothing should be uploaded"))
    assert report.files_received == 0 and report.warnings and store.saved == []


def test_a_vacancy_of_thousands_of_applicants_is_synced_whole():
    many = [_applicant(ASSIGNMENT_ID=i, PERSON_ID=i) for i in range(1, 1201)]
    reader, store = FakeReader(applicants=many), FakeStore()
    report = _sync(reader, store, scope=SyncScope(3754644, 64664))
    assert report.applicants_created == 1200 and len(store.applicants) == 1200
    assert sum(1 for c in reader.calls if c[0] == "documents") == 1
    assert sum(1 for c in reader.calls if c[0] == "gpa") == 1


def test_an_unlimited_sync_reads_every_status_and_a_limited_one_adds_the_approved_ones():
    assert sync_statuses(()) == [] and sync_statuses(["", " "]) == []
    assert sync_statuses(["Active Application", "Suitable"]) == [
        "Active Application",
        "Suitable",
        *(s for s in mapping.APPROVED_STATUSES if s != "Suitable"),
    ]


def test_everything_takes_every_advert_and_builds_the_jobs_koc_views_leave_out():
    other = _applicant(
        ASSIGNMENT_ID=5001,
        PERSON_ID=6001,
        VACANCY_ID=70001,
        ADVERTISEMENT_ID=4000001,
        IREC_ADV_NAME="Old Advert 2019",
        IREC_VACANCY_NAME="Drilling Engineers 2019",
    )
    reader, store = FakeReader(applicants=[_applicant(), other]), FakeStore()
    seen = []

    async def progress(report):
        seen.append(report.adverts_done)

    report = _sync(reader, store, scope=SyncScope(), progress=progress)
    assert ("advert_ids",) in reader.calls
    assert report.adverts_total == 2 and report.adverts_done == 2 and report.applicants_created == 2
    built = store.jobs[70001]
    assert built["titleEn"] == "Drilling Engineers 2019" and built["kocAdvertId"] == 4000001
    assert "Old Advert 2019" in built["campaignTitle"]
    assert seen and seen[-1] == 2
    json_report = report.to_json()
    assert json_report["advertsTotal"] == 2 and json_report["jobsSynced"] == 2


def _without_advert(**overrides):
    return _applicant(
        **{
            "ASSIGNMENT_ID": 7001,
            "PERSON_ID": 8001,
            "VACANCY_ID": 90001,
            "ADVERTISEMENT_ID": None,
            "IREC_ADV_NAME": None,
            "IREC_VACANCY_NAME": "Direct Hire Technicians",
            **overrides,
        }
    )


def test_everything_also_takes_the_applications_that_name_no_advert():
    reader, store = FakeReader(applicants=[_applicant(), _without_advert()]), FakeStore()
    report = _sync(reader, store, scope=SyncScope())
    assert report.adverts_total == 1 and report.adverts_done == 1 and report.applicants_created == 2
    assert any(c[0] == "applicants" and c[1].get("without_advert") for c in reader.calls)
    built = store.jobs[90001]
    assert built["kocAdvertId"] is None and built["titleEn"] == "Direct Hire Technicians"
    assert built["referenceCode"] == "KOC 90001" and built["campaignTitle"] == mapping.NO_ADVERT_EN
    assert built["campaignTitleAr"] == mapping.NO_ADVERT_AR
    assert ("job-2", 7001) in store.applicants and len(store.applicants) == 2


def test_a_vacancy_without_an_advert_syncs_alone():
    reader, store = FakeReader(applicants=[_applicant(), _without_advert()]), FakeStore()
    report = _sync(reader, store, scope=SyncScope(vacancy_id=90001))
    assert report.adverts_total == 0 and report.applicants_created == 1 and list(store.jobs) == [90001]
    assert not any(c[0] == "advert_ids" for c in reader.calls)


def test_a_vacancy_of_an_advert_needs_its_advert():
    with pytest.raises(SyncError, match="give its advert"):
        _sync(FakeReader(), FakeStore(), scope=SyncScope(vacancy_id=64664))


def test_files_are_read_only_for_people_with_a_listed_file_the_agent_lacks():
    files = [
        {"PERSON_ID": 2001, "FILE_NAME": name, "DOCUMENT_TYPE": kind, "DOCUMENT_CLOB": _clob(PDF + name.encode())}
        for name, kind in (
            ("civil.pdf", "Civil ID / البطاقة المدنية"),
            ("grades.pdf", "Transcript / كشف الدرجات"),
            ("record.pdf", "Criminal Status Certificate"),
        )
    ]
    store = FakeStore()
    first = _sync(FakeReader(files=files), store, include_files=True, upload=lambda data, key, mime: f"gs://b/{key}")
    assert first.files_received == 3
    reader = FakeReader(files=files)
    again = _sync(
        reader,
        store,
        include_files=True,
        upload=lambda *a: pytest.fail("stored twice"),
        now=datetime(2026, 12, 4, tzinfo=timezone.utc),
    )
    assert again.files_received == 0
    assert not any(c[0] == "contents" for c in reader.calls)


def test_files_are_read_in_batches_of_people():
    people = FILE_BATCH_PEOPLE + 5
    applicants = [_applicant(ASSIGNMENT_ID=i, PERSON_ID=i) for i in range(1, people + 1)]
    documents = [
        {
            "PERSON_ID": i,
            "FILE_NAME": "civil.pdf",
            "DOCUMENT_TYPE": "Civil ID / البطاقة المدنية",
            "MIME_TYPE": "application/pdf",
        }
        for i in range(1, people + 1)
    ]
    reader = FakeReader(applicants=applicants, documents=documents, gpa=())
    _sync(reader, FakeStore(), include_files=True, upload=lambda *a: "gs://b/x")
    batches = [c[1] for c in reader.calls if c[0] == "contents"]
    assert [len(b) for b in batches] == [FILE_BATCH_PEOPLE, 5]


def test_an_unknown_advert_is_refused():
    with pytest.raises(SyncError, match="not in KOC's data"):
        _sync(FakeReader(), FakeStore(), scope=SyncScope(999))


def test_a_vacancy_without_matching_applicants_still_syncs_the_job():
    report = _sync(FakeReader(applicants=[]), FakeStore())
    assert report.jobs[0]["applicants"] == 0 and report.applicants_created == 0


def test_a_file_received_by_a_sync_never_replaces_one_added_while_it_ran():
    from talentdesk.adapters.outbound.postgres.local_hiring_store import merge_received

    current = [
        {"id": "koc-civil_id", "docType": "civil_id"},
        {"id": "koc-passport", "docType": "passport", "fileUri": "gs://bucket/uploaded-by-hr.pdf"},
    ]
    synced = [
        {"id": "koc-civil_id", "docType": "civil_id", "fileUri": "gs://bucket/oracle_civil.pdf", "oracleFile": True},
        {"id": "koc-passport", "docType": "passport", "fileUri": "gs://bucket/oracle_passport.pdf", "oracleFile": True},
        {"id": "koc-file-1", "docType": "other", "fileUri": "gs://bucket/oracle_other.pdf", "oracleFile": True},
    ]
    merged = merge_received(current, synced)
    assert [r["fileUri"] for r in merged] == [
        "gs://bucket/oracle_civil.pdf",
        "gs://bucket/uploaded-by-hr.pdf",
        "gs://bucket/oracle_other.pdf",
    ]


def test_a_changed_applicant_keeps_the_files_already_received_when_kocs_rows_replace_theirs():
    from talentdesk.adapters.outbound.postgres.local_hiring_store import _carry_received, keep_received

    current_slots = [
        {
            "id": "koc-civil_id",
            "docType": "civil_id",
            "fileUri": "gs://b/civil.pdf",
            "fileName": "civil.pdf",
            "status": "Needs review",
            "oracleFile": True,
        },
        {"id": "koc-passport", "docType": "passport", "status": "Missing"},
    ]
    current_extras = [{"id": "koc-file-1", "docType": "other", "fileUri": "gs://b/other.pdf", "fileName": "other.pdf"}]
    synced_slots = [
        {"id": "koc-civil_id", "docType": "civil_id", "fileName": "civil.pdf", "status": "Missing"},
        {"id": "koc-passport", "docType": "passport", "status": "Missing"},
    ]

    rows, kept = keep_received(synced_slots, current_slots, keep_unlisted=False)
    assert kept and rows[0]["fileUri"] == "gs://b/civil.pdf" and rows[0]["status"] == "Needs review"
    assert "fileUri" not in rows[1]

    params = {"attachments": "[]", "extra_attachments": "[]", "missing_count": 2}
    app = {"attachments": synced_slots, "extraAttachments": []}
    _carry_received(params, app, {"attachments_json": current_slots, "extra_attachments_json": current_extras})
    assert '"gs://b/civil.pdf"' in params["attachments"] and '"gs://b/other.pdf"' in params["extra_attachments"]
    assert params["missing_count"] == 1 and params["review_count"] == 1 and params["attached_count"] == 1

    untouched = {"attachments": "[]", "extra_attachments": "[]", "missing_count": 2}
    _carry_received(untouched, app, {"attachments_json": [], "extra_attachments_json": []})
    assert untouched == {"attachments": "[]", "extra_attachments": "[]", "missing_count": 2}
