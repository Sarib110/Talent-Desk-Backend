import asyncio
import os
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

os.environ.setdefault("JWT_SECRET_KEY", "talentdesk-tests")

from talentdesk.adapters.inbound.http import local_hiring_routes as routes
from talentdesk.adapters.inbound.http import routes as cv_router
from talentdesk.application.local_hiring import decisions
from tests.fakes import fake_request

USER = SimpleNamespace(email="screener@example.com", user_id="u-1", is_super_user=False)
NO_EMAIL = SimpleNamespace(email=None, user_id="u-2", is_super_user=False)


def _refused(coro) -> HTTPException:
    with pytest.raises(HTTPException) as caught:
        asyncio.run(coro)
    return caught.value


@pytest.mark.parametrize("comment", [None, "", "   "])
def test_a_screening_verdict_is_not_sent_without_a_comment(comment):
    body = routes.DecisionBody(proposedStatus="Suitable", comment=comment)
    refused = _refused(routes.screener_decision("job-1", "app-1", body, USER))
    assert refused.status_code == 400 and refused.detail == decisions.COMMENT_REQUIRED


@pytest.mark.parametrize("comment", [None, "", "   "])
def test_a_review_is_not_sent_without_a_comment(comment):
    body = routes.ReviewBody(action="A", comment=comment)
    refused = _refused(routes.reviewer_review("job-1", "app-1", body, USER))
    assert refused.status_code == 400 and refused.detail == decisions.REVIEW_COMMENT_REQUIRED


def test_nothing_goes_to_oracle_without_the_users_email():
    body = routes.ReviewBody(action="A", comment="Checked the transcript")
    refused = _refused(routes.reviewer_review("job-1", "app-1", body, NO_EMAIL))
    assert refused.status_code == 403 and refused.detail == decisions.EMAIL_REQUIRED


@pytest.mark.parametrize(
    "exc, status",
    [
        (decisions.NotYourReview(decisions.OWN_VERDICT), 403),
        (decisions.NotScreenable(decisions.VERDICT_WAITING), 409),
        (decisions.NothingToReview("No screening verdict is waiting for review."), 409),
        (decisions.ApplicantBusy("Another request is being sent"), 409),
        (decisions.DecisionRefused("The comment must be in English"), 400),
    ],
)
def test_each_refusal_has_its_answer(exc, status):
    assert routes._refusal(exc).status_code == status


def test_the_status_names_the_users_own_oracle_user(monkeypatch):
    async def latest_sync_run(owner):
        return None

    monkeypatch.setattr(routes.local_hiring_store, "latest_sync_run", latest_sync_run)
    status = asyncio.run(routes.hr_status(USER))
    assert status["oracleUser"] == "screener@example.com" and status["canReview"] is True


def test_the_one_click_approve_refuses_applicants_from_hr(monkeypatch):
    async def get_applicant(job_id, applicant_id, owner_user_id=None):
        return {"id": applicant_id, "source": "hr"}

    async def approve_applicant(*args, **kwargs):
        pytest.fail("an applicant from Oracle must never be approved in the app")

    monkeypatch.setattr(cv_router.database, "get_applicant", get_applicant)
    monkeypatch.setattr(cv_router.database, "approve_applicant", approve_applicant)
    refused = _refused(cv_router.approve_local_hiring_applicant("job-1", "app-1", fake_request(), USER))
    assert refused.status_code == 409 and refused.detail == decisions.SCREENER_PANEL_ONLY


def test_the_export_shows_the_status_an_approval_made_oracle_apply():
    from talentdesk.adapters.outbound.postgres import database as db
    from talentdesk.domain.local_hiring import mapping

    state = {"applicantStatus": "Active Application", "workflow": {}, "gpaWorkflow": {}}
    request = {
        "role": "reviewer",
        "reviewerAction": "A",
        "outcome": "accepted",
        "proposedStatus": "Suitable",
        "parts": {"status": {"outcome": "accepted"}},
        "oracleBase": mapping.oracle_fingerprint(state),
    }
    row = {"source": "hr", "oracle_sync_status": "Synced", "hr_state_json": state, "hr_request_json": request}
    assert db._export_oracle_status(row) == "Suitable"
    assert db._export_oracle_status({**row, "hr_request_json": {}}) == "Active Application"
    assert db._export_oracle_status({"source": "local"}) == "Not in Oracle"
