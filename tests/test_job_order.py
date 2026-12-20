import asyncio
from contextlib import asynccontextmanager

from talentdesk.adapters.outbound.postgres import database as db


def _job(job_id, sort_order):
    return {
        "id": job_id,
        "owner_user_id": "u1",
        "title_ar": "",
        "subtitle": job_id,
        "campaign_title": "Advert",
        "company_name": "Kuwait Oil Company",
        "reference_code": job_id,
        "application_period": "",
        "requirement_tags": [],
        "announcement_image_uri": None,
        "announcement_mime_type": None,
        "bilingual_meta_json": {},
        "status": "In Progress",
        "created_at": "2026-12-01",
        "sort_order": sort_order,
        "source": "local",
        "koc_advert_id": None,
        "koc_vacancy_id": None,
        "koc_synced_at": None,
    }


def _stats(job_id, total, with_documents=0, complete=0):
    return {"job_id": job_id, "total": total, "with_documents": with_documents, "complete": complete}


def _cursor(jobs, stats):
    @asynccontextmanager
    async def cursor():
        class _Cur:
            def __init__(self):
                self.reads = [jobs, stats]

            async def execute(self, sql, params=None):
                pass

            async def fetchall(self):
                return self.reads.pop(0)

        yield _Cur()

    return cursor


def test_jobs_with_complete_data_come_first_then_some_documents_then_any_applicants(monkeypatch):
    jobs = [_job("empty", 1), _job("names-only", 2), _job("some-files", 3), _job("complete", 4), _job("more-files", 5)]
    stats = [
        _stats("names-only", 40),
        _stats("some-files", 9, with_documents=2),
        _stats("complete", 3, with_documents=3, complete=1),
        _stats("more-files", 5, with_documents=4),
    ]
    monkeypatch.setattr(db, "get_db_cursor", _cursor(jobs, stats))
    listed = asyncio.run(db.list_jobs("u1"))
    assert [j["id"] for j in listed] == ["complete", "more-files", "some-files", "names-only", "empty"]
    assert listed[0]["applicantStats"]["complete"] == 1 and listed[1]["applicantStats"]["withDocuments"] == 4
