import asyncio
import inspect

import pytest
from fastapi import HTTPException

from talentdesk.adapters.inbound.http import routes as cv_router
from talentdesk.adapters.inbound.http.auth import AuthenticatedUser
from talentdesk.adapters.outbound.postgres import database as db
from talentdesk.adapters.outbound.postgres import local_hiring_store as hr_store
from tests.fakes import fake_request

USER = AuthenticatedUser(user_id="u1", email="reviewer@example.com", name="Made-up Reviewer")

JOB = {
    "id": "job-1",
    "source": "hr",
    "requirements": [{"id": "hr-min-gpa", "label": "Minimum GPA 2.5"}],
    "requiredDocuments": [{"id": "hr-civil_id", "title": "Civil ID", "required": True}],
}
APP = {
    "id": "app-1",
    "name": "Made-up Applicant",
    "requirements": [{"id": "hr-min-gpa", "passed": True}],
    "attachments": [{"id": "hr-civil_id", "status": "Intact"}],
    "extraAttachments": [{"id": "extra-1", "status": "Needs review"}],
    "findingReviews": {},
}


@pytest.fixture
def stored(monkeypatch):
    state = {"reviews": {}, "calls": 0}

    async def get_job_summary(job_id, owner_user_id=None, viewer=None):
        return JOB

    async def get_applicant(job_id, applicant_id, owner_user_id=None):
        return dict(APP, findingReviews=state["reviews"])

    async def update_finding_review(job_id, applicant_id, key, change, owner_user_id=None):
        state["calls"] += 1
        state["reviews"] = dict(state["reviews"], **{key: change(db.empty_finding_review(state["reviews"].get(key)))})
        return dict(APP, findingReviews=state["reviews"])

    monkeypatch.setattr(cv_router.database, "get_job_summary", get_job_summary)
    monkeypatch.setattr(cv_router.database, "get_applicant", get_applicant)
    monkeypatch.setattr(cv_router.database, "update_finding_review", update_finding_review)
    return state


def _comment(key, text):
    return asyncio.run(
        cv_router.comment_on_finding(
            "job-1", "app-1", key, cv_router.FindingCommentRequest(text=text), fake_request(), USER
        )
    )


def _verify(key, verified):
    return asyncio.run(
        cv_router.verify_finding(
            "job-1", "app-1", key, cv_router.FindingVerifyRequest(verified=verified), fake_request(), USER
        )
    )


def test_a_comment_is_stored_under_its_finding_with_the_logged_in_author(stored):
    res = _comment("hr-min-gpa", "  Original document reviewed and matched.  ")
    review = res["applicant"]["findingReviews"]["hr-min-gpa"]
    assert review["verified"] is None
    [comment] = review["comments"]
    assert comment["text"] == "Original document reviewed and matched."
    assert comment["by"] == "Made-up Reviewer"
    assert comment["email"] == "reviewer@example.com"
    assert comment["id"] and comment["at"]


def test_comments_are_kept_in_order(stored):
    _comment("hr-civil_id", "First")
    res = _comment("hr-civil_id", "Second")
    assert [c["text"] for c in res["applicant"]["findingReviews"]["hr-civil_id"]["comments"]] == ["First", "Second"]


def test_an_empty_or_long_comment_is_refused(stored):
    with pytest.raises(HTTPException) as empty:
        _comment("hr-min-gpa", "   ")
    assert empty.value.status_code == 400
    with pytest.raises(HTTPException) as long:
        _comment("hr-min-gpa", "x" * (cv_router.FINDING_COMMENT_MAX + 1))
    assert long.value.status_code == 400
    assert stored["calls"] == 0


def test_an_unknown_finding_is_not_found(stored):
    with pytest.raises(HTTPException) as err:
        _comment("not-a-finding", "Hello")
    assert err.value.status_code == 404
    with pytest.raises(HTTPException) as err2:
        _verify("not-a-finding", True)
    assert err2.value.status_code == 404


def test_extra_documents_and_job_items_are_findings():
    keys = cv_router._finding_keys(JOB, APP)
    assert {"hr-min-gpa", "hr-civil_id", "extra-1"} <= keys


def test_verify_marks_and_unmarks_the_finding_keeping_its_comments(stored):
    _comment("hr-civil_id", "Clear copy")
    marked = _verify("hr-civil_id", True)["applicant"]["findingReviews"]["hr-civil_id"]
    assert marked["verified"]["by"] == "Made-up Reviewer"
    assert marked["verified"]["email"] == "reviewer@example.com"
    assert marked["verified"]["at"]
    assert [c["text"] for c in marked["comments"]] == ["Clear copy"]
    cleared = _verify("hr-civil_id", False)["applicant"]["findingReviews"]["hr-civil_id"]
    assert cleared["verified"] is None
    assert len(cleared["comments"]) == 1


def test_the_author_falls_back_to_the_email():
    author = cv_router._finding_author(AuthenticatedUser(user_id="u2", email="someone@example.com"))
    assert author["by"] == "someone@example.com"


def test_a_stored_review_of_another_shape_reads_as_empty():
    assert db.empty_finding_review(None) == {"verified": None, "comments": []}
    assert db.empty_finding_review({"comments": "oops"}) == {"verified": None, "comments": []}


def test_the_column_is_added_idempotently_and_read_back():
    assert "ADD COLUMN IF NOT EXISTS finding_reviews_json" in inspect.getsource(db.init_db)
    assert '"findingReviews"' in inspect.getsource(db._format_applicant)


@pytest.mark.parametrize("checked", [False, True])
@pytest.mark.parametrize("request_", [{}, {"decision": {"status": "Suitable"}, "oracleBase": "x"}])
def test_a_hr_sync_never_writes_the_reviews(checked, request_):
    fields = " ".join(hr_store.sync_fields(checked, request_, {}))
    assert "finding_reviews" not in fields
