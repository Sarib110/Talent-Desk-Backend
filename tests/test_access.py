import asyncio

import jwt
import pytest
from fastapi.testclient import TestClient

from main import app
from talentdesk.application import access_policy as policy
from talentdesk.application.local_hiring import team
from talentdesk.domain.local_hiring import team as rules

ADMIN, OWNER, MATE, WATCHER, SCREENER, VIEWER, STRANGER = (
    f"{n}@x.com" for n in ("admin", "owner", "mate", "watcher", "screener", "viewer", "stranger")
)
JOB = {"id": "job-1", "hrAdvertId": 7, "source": "hr", "campaignTitle": None}
ASSIGNED = [
    {"email": SCREENER, "role": "screener", "scope": "job", "scope_id": "job-1", "job_id": None},
    {"email": VIEWER, "role": "viewer", "scope": "advert", "scope_id": "7", "job_id": None},
]
BATCHES = {OWNER: {"b-1": "owner"}, MATE: {"b-1": "editor"}, WATCHER: {"b-1": "viewer"}}


class FakeTeamStore:
    async def member_access(self, email, login_name, read_named, built_in):
        if email in (ADMIN, STRANGER):
            return None, [], []
        named = [r for r in ASSIGNED if r["scope"] != "advert"]
        return {"email": email, "name": email}, [r for r in ASSIGNED if r["email"] == email], named

    async def jobs(self):
        return [JOB, {**JOB, "id": "job-2", "hrAdvertId": 8}]

    async def job(self, job_id):
        return next((j for j in await self.jobs() if j["id"] == job_id), None)

    async def applicant_jobs(self, ids):
        return set()

    async def job_of(self, applicant_id):
        return "job-1" if applicant_id == "a1" else None

    async def candidate_applicant(self, candidate_id):
        return {"c-1": ("job-1", "a1"), "c-seed": (None, None)}.get(candidate_id)

    async def batch_of_cv(self, cv_id):
        return "b-1" if cv_id == "cv-1" else None

    async def batch_roles(self, email):
        return dict(BATCHES.get(email, {}))


@pytest.fixture(autouse=True)
def access(monkeypatch):
    monkeypatch.setenv("TEAM_ACCESS", "true")
    monkeypatch.setenv("TEAM_ADMINS", ADMIN)
    monkeypatch.setattr(team, "team_store", FakeTeamStore())


def test_every_api_route_is_classified():
    paths = app.openapi()["paths"]
    listed = [(m.upper(), p) for p, methods in paths.items() for m in methods if p.startswith("/api")]
    assert len(listed) > 100
    assert [r for r in listed if policy.classify(*r) is None] == []


def test_a_route_nobody_classified_is_for_admins():
    assert policy.needed("GET", "/api/brand-new") == policy.ADMIN


def call(email, method, path):
    token = jwt.encode({"user_id": email, "workspace_id": "w", "email": email}, "test-secret", algorithm="HS256")
    client = TestClient(app, raise_server_exceptions=False)
    return client.request(method, "/api" + path, headers={"Authorization": f"Bearer {token}"}, json={})


REFUSED = [
    (STRANGER, "GET", "/batches/b-1"),
    (STRANGER, "POST", "/batches"),
    (STRANGER, "GET", "/jobs/job-1"),
    (STRANGER, "POST", "/talk/speech-to-text"),
    (STRANGER, "GET", "/talk/home/all/conversations"),
    (SCREENER, "GET", "/batches/b-1"),
    (SCREENER, "GET", "/talk/batches/b-1/conversations"),
    (SCREENER, "GET", "/talk/cvs/cv-1/conversations"),
    (SCREENER, "GET", "/jobs/job-2"),
    (SCREENER, "DELETE", "/jobs/job-1"),
    (SCREENER, "POST", "/jobs"),
    (SCREENER, "GET", "/onboarding/candidates/c-seed"),
    (SCREENER, "DELETE", "/onboarding/candidates/c-1"),
    (SCREENER, "POST", "/chat"),
    (SCREENER, "GET", "/audit"),
    (SCREENER, "PUT", "/team/scope"),
    (WATCHER, "PATCH", "/batches/b-1"),
    (WATCHER, "PATCH", "/batches/b-1/cvs/cv-1/fields"),
    (WATCHER, "DELETE", "/batches/b-1/cvs/cv-1"),
    (MATE, "DELETE", "/batches/b-1"),
    (MATE, "PUT", "/batches/b-1/shares/a@x.com"),
    (VIEWER, "POST", "/jobs/job-1/applicants/a1/approve"),
    (VIEWER, "POST", "/jobs/job-1/applicants/a1/review"),
    (VIEWER, "PUT", "/onboarding/candidates/c-1/start-date"),
    (VIEWER, "POST", "/batches"),
    (VIEWER, "POST", "/oracle/sync"),
    (VIEWER, "POST", "/talk/applicants/a1/proposals/6f1c0a3e-0000-4000-8000-000000000000/apply"),
    (VIEWER, "POST", "/talk/applicants/a1/versions/v/restore"),
]


@pytest.mark.parametrize("email,method,path", REFUSED)
def test_refused_over_http(email, method, path):
    response = call(email, method, path)
    assert response.status_code == 403, response.text


ALLOWED = [
    (ADMIN, policy.ADMIN, {}, None),
    (ADMIN, policy.BATCH_MANAGE, {"batch_id": "b-1"}, None),
    (OWNER, policy.BATCH_MANAGE, {"batch_id": "b-1"}, None),
    (MATE, policy.BATCH_EDIT, {"batch_id": "b-1"}, None),
    (WATCHER, policy.BATCH_VIEW, {"batch_id": "b-1"}, None),
    (WATCHER, policy.TALK_VIEW, {"record_id": "cv-1"}, "cvs"),
    (SCREENER, policy.JOB_EDIT, {"job_id": "job-1", "applicant_id": "a1"}, None),
    (SCREENER, policy.JOB_EDIT, {"job_id": "job-1"}, None),
    (SCREENER, policy.CANDIDATE_EDIT, {"candidate_id": "c-1"}, None),
    (SCREENER, policy.CONTRIBUTOR, {}, None),
    (VIEWER, policy.JOB_VIEW, {"job_id": "job-1", "applicant_id": "a1"}, None),
    (VIEWER, policy.CANDIDATE_VIEW, {"candidate_id": "c-1"}, None),
    (VIEWER, policy.TALK_VIEW, {"record_id": "a1"}, "applicants"),
    (STRANGER, policy.PUBLIC, {}, None),
]


def user(email):
    return team.AuthenticatedUser(user_id=email, workspace_id="w", email=email)


@pytest.mark.parametrize("email,need,params,scope", ALLOWED)
def test_allowed(email, need, params, scope):
    asyncio.run(team.authorize(user(email), need, params, scope))


def test_lists_are_limited_to_what_the_person_may_see():
    limits = asyncio.run(team.limits_for(user(SCREENER)))
    assert limits.batches == {} and limits.jobs.sees_job("job-1") and not limits.jobs.sees_job("job-2")
    assert rules.sees_candidate(limits.jobs, {"jobId": "job-1", "applicantId": "a1"})
    assert not rules.sees_candidate(limits.jobs, {"jobId": None, "applicantId": None})
    assert asyncio.run(team.limits_for(user(ADMIN))) == team.Limits()


def test_access_is_on_unless_turned_off(monkeypatch):
    monkeypatch.delenv("TEAM_ACCESS")
    assert team.access_on()
    monkeypatch.setenv("TEAM_ACCESS", "false")
    assert not team.access_on()


def test_production_does_not_start_without_an_admin(monkeypatch):
    monkeypatch.setenv("ENV", "production")
    team.check_setup()
    monkeypatch.delenv("TEAM_ADMINS")
    monkeypatch.delenv("SUPER_USER_EMAILS", raising=False)
    with pytest.raises(RuntimeError, match="TEAM_ADMINS"):
        team.check_setup()
    monkeypatch.setenv("ENV", "development")
    team.check_setup()
