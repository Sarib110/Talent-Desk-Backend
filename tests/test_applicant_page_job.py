import asyncio

from talentdesk.adapters.inbound.http import routes as cv_router
from talentdesk.adapters.inbound.http.auth import AuthenticatedUser

USER = AuthenticatedUser(user_id="u1", email="screener@example.com")

JOB = {
    "id": "job-1",
    "referenceCode": "KOC 100/200",
    "campaignTitle": "Engineers 2026 (made up)",
    "campaignTitleAr": "مهندسون 2026",
    "subtitle": "Production Engineer",
    "titleAr": "مهندس إنتاج",
    "source": "koc",
    "kocAdvertId": 100,
    "kocVacancyId": 200,
    "department": "Production Operations",
    "applicationPeriod": "4 Nov 2026 – 18 Dec 2026",
    "applicationPeriodAr": "2026-11-04 – 2026-12-18",
    "announcementImageUri": None,
    "announcementGenerated": True,
    "requirements": [
        {"id": "koc-min-gpa", "label": "Minimum GPA 2.5"},
        {"id": "koc-max-age", "label": "Age must not exceed 36 years"},
    ],
    "requiredDocuments": [{"id": "koc-civil_id", "title": "Civil ID", "required": True}],
    "applicants": [],
}


async def _no_specializations(job_id):
    return None


def _read(monkeypatch, job, app=None):
    async def get_job_summary(job_id, owner_user_id=None, viewer=None):
        return job

    async def get_applicant(job_id, applicant_id, owner_user_id=None):
        return app or {"id": applicant_id, "name": "Made-up Applicant"}

    monkeypatch.setattr(cv_router.database, "get_job_summary", get_job_summary)
    monkeypatch.setattr(cv_router.database, "get_applicant", get_applicant)
    monkeypatch.setattr(cv_router.local_hiring_store, "job_specializations", _no_specializations)
    return asyncio.run(cv_router.get_local_hiring_applicant("job-1", "app-1", USER))


def test_the_page_gets_the_breadcrumb_and_the_advert_sections(monkeypatch):
    res = _read(monkeypatch, JOB)
    job = res["job"]
    assert job["campaignTitle"] == "Engineers 2026 (made up)"
    assert job["subtitle"] == "Production Engineer" and job["titleAr"] == "مهندس إنتاج"
    assert job["source"] == "koc" and job["kocAdvertId"] == 100
    assert [r["id"] for r in job["requirements"]] == ["koc-min-gpa", "koc-max-age"]
    assert [d["id"] for d in job["requiredDocuments"]] == ["koc-civil_id"]
    assert job["hasAnnouncement"] is True
    assert "applicants" not in job and "announcementImageUri" not in job
    assert res["applicant"]["id"] == "app-1"


def test_a_job_made_in_the_app_without_lists_or_announcement(monkeypatch):
    bare = {
        "id": "job-2",
        "referenceCode": "JOB-1",
        "campaignTitle": "Local",
        "source": "local",
        "requirements": None,
        "requiredDocuments": None,
        "announcementImageUri": None,
        "announcementGenerated": False,
    }
    job = _read(monkeypatch, bare)["job"]
    assert job["requirements"] == [] and job["requiredDocuments"] == []
    assert job["hasAnnouncement"] is False
    assert job["kocAdvertId"] is None and job["source"] == "local"
