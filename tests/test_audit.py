import asyncio

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient

from talentdesk.adapters.inbound.http import audit as audit_trail
from talentdesk.adapters.inbound.http import audit_routes
from talentdesk.adapters.inbound.http import routes as cv_router
from talentdesk.adapters.inbound.http.auth import AuthenticatedUser
from talentdesk.application.ports.audit import audit_log
from talentdesk.domain import audit, pii
from tests.fakes import MemoryAuditLog, fake_request

USER = AuthenticatedUser(user_id="u1", email="Reviewer@Example.com", name="Made-up Reviewer")


@pytest.fixture
def log():
    memory = MemoryAuditLog()
    audit_log.bind(memory)
    yield memory
    audit_log.bind(MemoryAuditLog())


def test_mask_keeps_the_last_four_digits_and_leaves_words_alone():
    assert pii.mask("290010112345") == "••••••••2345"
    assert pii.mask("Pending Civil ID") == "Pending Civil ID"
    assert pii.mask("123") == "•••"
    assert pii.mask(None) is None


def test_redact_masks_id_keys_and_id_form_rows_at_any_depth():
    record = {
        "civilId": "290010112345",
        "name": "Made-up Person",
        "leftFormFields": [
            {"labelKey": "applicantDetail.form.civilId", "value": "290010112345"},
            {"labelKey": "applicantDetail.form.fullName", "value": "Made-up Person"},
        ],
        "docs": {"d1": {"extractedFields": {"passportNumber": "P1234567"}}},
    }
    out = pii.redact(record)
    assert out["civilId"] == "••••••••2345" and out["name"] == "Made-up Person"
    assert out["leftFormFields"][0]["value"] == "••••••••2345"
    assert out["leftFormFields"][1]["value"] == "Made-up Person"
    assert out["docs"]["d1"]["extractedFields"]["passportNumber"] == "••••4567"
    assert record["civilId"] == "290010112345"


def test_changes_keeps_only_what_changed():
    before, after = audit.changes({"a": 1, "b": 2}, {"a": 1, "b": 3, "c": 4})
    assert before == {"b": 2, "c": None} and after == {"b": 3, "c": 4}


def test_an_entry_is_redacted_clipped_and_needs_an_action():
    entry = audit.entry("x", actor=" A@B.com ", before={"civilId": "290010112345"}, details={"t": "z" * 5000})
    assert entry["actor"] == "a@b.com" and entry["before"]["civilId"].endswith("2345")
    assert len(entry["details"]["t"]) == audit.MAX_TEXT + 1
    with pytest.raises(ValueError):
        audit.entry("", actor=None)


def test_a_failing_audit_store_never_breaks_the_action(caplog):
    class Broken:
        async def record(self, entry):
            raise RuntimeError("db down")

    audit_log.bind(Broken())
    try:
        asyncio.run(audit_trail.write(audit.entry("x", actor="a@b.com")))
    finally:
        audit_log.bind(MemoryAuditLog())
    assert "audit entry not written" in caplog.text


def test_deleting_an_applicant_keeps_a_masked_snapshot_with_the_actor(monkeypatch, log):
    async def get_applicant(job_id, applicant_id, owner_user_id=None):
        return {"id": applicant_id, "name": "Made-up Applicant", "civilId": "290010112345", "aiMatchPercent": 50}

    async def delete_applicant(job_id, applicant_id, owner_user_id=None):
        return True

    monkeypatch.setattr(cv_router.database, "get_applicant", get_applicant)
    monkeypatch.setattr(cv_router.database, "delete_applicant", delete_applicant)
    monkeypatch.setattr(cv_router.storage, "delete_prefix", lambda prefix: None)
    asyncio.run(cv_router.delete_local_hiring_applicant("job-1", "app-1", fake_request("DELETE"), USER))
    [entry] = log.entries
    assert entry["action"] == "applicant.deleted" and entry["actor"] == "reviewer@example.com"
    assert entry["entity_type"] == "applicant" and entry["entity_id"] == "app-1" and entry["parent_id"] == "job-1"
    assert entry["before"]["civilId"] == "••••••••2345" and entry["before"]["aiMatchPercent"] == 50


def test_a_cv_field_edit_records_the_old_and_new_value(monkeypatch, log):
    sections = [{"id": "hiring", "fields": [{"key": "phone", "value": "old"}]}]

    async def get_cv_review(batch_id, cv_id, owner_user_id=None):
        return {"id": cv_id, "sections": sections}

    async def update_cv_field(*args, **kwargs):
        return {"id": "cv-1"}

    monkeypatch.setattr(cv_router.database, "get_cv_review", get_cv_review)
    monkeypatch.setattr(cv_router.database, "update_cv_field", update_cv_field)
    body = cv_router.UpdateCvFieldRequest(section_id="hiring", field_key="phone", value="new")
    asyncio.run(cv_router.update_cv_field("b-1", "cv-1", body, fake_request("PATCH"), USER))
    [entry] = log.entries
    assert entry["before"]["value"] == "old" and entry["after"]["value"] == "new"


def _app():
    app = FastAPI()
    app.middleware("http")(audit_trail.audit_requests)

    async def who(request: Request):
        request.state.user = USER
        return USER

    @app.post("/api/jobs/{job_id}/applicants/{applicant_id}/decision")
    async def send_decision(job_id: str, applicant_id: str, user=Depends(who)):
        return {"ok": True}

    @app.delete("/api/jobs/{job_id}")
    async def explicit(job_id: str, request: Request, user=Depends(who)):
        await audit_trail.record(request, user, "job.deleted", entity_type="job", entity_id=job_id)
        return {"ok": True}

    @app.get("/api/jobs/{job_id}")
    async def read(job_id: str, user=Depends(who)):
        return {"ok": True}

    return app


def test_the_middleware_records_every_change_once_and_no_reads(log):
    client = TestClient(_app())
    client.post("/api/jobs/j1/applicants/a1/decision")
    client.delete("/api/jobs/j2")
    client.get("/api/jobs/j3")
    first, second = log.entries
    assert first["action"] == "send_decision" and first["status_code"] == 200
    assert first["entity_type"] == "applicant" and first["entity_id"] == "a1" and first["parent_id"] == "j1"
    assert first["actor"] == "reviewer@example.com" and first["method"] == "POST"
    assert second["action"] == "job.deleted" and second["entity_id"] == "j2"


def test_only_admins_read_the_audit_trail(monkeypatch, log):
    async def not_admin(user):
        from types import SimpleNamespace

        return SimpleNamespace(is_admin=False)

    monkeypatch.setattr(audit_routes.team, "access_for", not_admin)
    with pytest.raises(Exception) as refused:
        asyncio.run(audit_routes.audit_trail(None, None, None, None, None, 100, USER))
    assert getattr(refused.value, "status_code", None) == 403


def test_an_admin_reads_entries_newest_first(monkeypatch, log):
    async def admin(user):
        from types import SimpleNamespace

        return SimpleNamespace(is_admin=True)

    monkeypatch.setattr(audit_routes.team, "access_for", admin)
    for n in range(3):
        asyncio.run(audit_trail.write(audit.entry(f"a{n}", actor="x@y.z", entity_type="job", entity_id="j1")))
    page = asyncio.run(audit_routes.audit_trail("job", "j1", None, None, None, 2, USER))
    assert [e["action"] for e in page["entries"]] == ["a2", "a1"] and page["nextBeforeId"] == 2
