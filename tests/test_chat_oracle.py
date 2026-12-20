import asyncio
import threading
from types import SimpleNamespace

import pytest

from talentdesk.application.assistant import copilot as chat_engine
from talentdesk.application.assistant.models import ChatContext
from talentdesk.domain.local_hiring.mapping import oracle_fingerprint

STATE = {
    "applicantStatus": "Active Application",
    "workflow": {
        "status": "Resent",
        "note": "Sent back to the screener in Oracle and not applied: Update Status (Active Application to Suitable).",
        "processType": "Update Status",
    },
    "gpaWorkflow": {"status": None},
}


def _koc_applicant(**overrides):
    app = {
        "id": "app-1",
        "name": "Jane Doe",
        "civilId": "290010112345",
        "source": "koc",
        "aiMatchStatus": "Matching",
        "aiMatchPercent": 83,
        "oracleSyncStatus": "Failed",
        "oracleSyncTime": "From Oracle · Dec 03, 12:30",
        "attachedCount": 3,
        "totalAttachments": 5,
        "kocState": STATE,
        "kocRequest": {},
    }
    app.update(overrides)
    return app


def _local_applicant():
    return {
        "id": "app-9",
        "name": "Sam Local",
        "civilId": "280010100000",
        "source": "local",
        "aiMatchStatus": "Matching",
        "aiMatchPercent": 70,
        "oracleSyncStatus": "Synced",
        "oracleSyncTime": "Nov 05, 2024 · 10:20",
    }


def test_the_note_comes_from_whichever_is_newer():
    assert chat_engine.oracle_state(_koc_applicant())["oracleNote"].startswith("Sent back to the screener")
    ours = {
        "oracleBase": oracle_fingerprint(STATE),
        "note": "Sent to Oracle as Suitable; waiting for the reviewer.",
        "role": "screener",
        "proposedStatus": "Suitable",
        "outcome": "accepted",
        "at": "2026-12-03T11:05:00+00:00",
        "by": "user@example.com",
    }
    state = chat_engine.oracle_state(_koc_applicant(kocRequest=ours, oracleSyncStatus="Pending"))
    assert state["oracleNote"] == "Sent to Oracle as Suitable; waiting for the reviewer."
    assert state["lastOracleRequest"] == {
        "role": "screener",
        "proposedStatus": "Suitable",
        "outcome": "accepted",
        "at": "2026-12-03T11:05:00+00:00",
        "by": "user@example.com",
    }
    caught_up = chat_engine.oracle_state(_koc_applicant(kocRequest=dict(ours, oracleBase="an older copy")))
    assert caught_up["oracleNote"].startswith("Sent back to the screener")
    assert chat_engine.oracle_state(_local_applicant()) == {}


def test_replies_say_what_the_approval_actually_did():
    local = chat_engine.approve_reply(_local_applicant(), "job-1", {"approved": True})
    assert local.startswith("Approved **Sam Local** (`app-9`) in the app for job `job-1`.")
    assert "Nothing was sent to Oracle" in local and "synced" not in local.lower()
    koc = chat_engine.approve_reply(
        _koc_applicant(), "job-1", {"approved": False, "oracle": {"note": chat_engine.SCREENER_PANEL_ONLY}}
    )
    assert koc.startswith("Nothing was sent to Oracle for **Jane Doe** (`app-1`).") and "panel" in koc


def _db(monkeypatch, applicant, *, approved_locally=None):
    async def get_applicant(job_id, applicant_id, owner_user_id=None):
        return applicant if applicant and applicant["id"] == applicant_id else None

    async def approve_applicant(job_id, applicant_id, owner_user_id=None):
        if approved_locally is None:
            pytest.fail("an applicant from KOC must never be approved locally")
        return approved_locally

    monkeypatch.setattr(chat_engine.database, "get_applicant", get_applicant)
    monkeypatch.setattr(chat_engine.database, "approve_applicant", approve_applicant)


def _resolved(app):
    return {"job_id": "job-1", "applicant_id": app["id"], "applicant": app, "cv": None, "onboarding": None}


def test_the_chat_sends_nothing_to_oracle_for_a_koc_applicant(monkeypatch):
    app = _koc_applicant()
    _db(monkeypatch, app)
    reply = asyncio.run(
        chat_engine._try_deterministic_intent(
            "Approve and send to Oracle", ChatContext(), _resolved(app), requested_by="screener@example.com"
        )
    )
    assert reply.action_type == "approve_applicant" and reply.action_payload["approved"] is False
    assert reply.action_payload["oracle"] == {"badge": None, "note": chat_engine.SCREENER_PANEL_ONLY, "httpStatus": 409}
    assert "Nothing was sent to Oracle" in reply.reply and "panel" in reply.reply


def test_applicants_added_in_the_app_are_approved_in_the_app(monkeypatch):
    app = _local_applicant()
    _db(monkeypatch, app, approved_locally=dict(app, oracleSyncStatus="Synced"))
    reply = asyncio.run(chat_engine._try_deterministic_intent("approve it", ChatContext(), _resolved(app)))
    assert reply.reply.startswith("Approved **Sam Local** (`app-9`) in the app for job `job-1`.")
    assert reply.action_payload["approved"] is True


def test_the_model_path_sends_nothing_and_runs_off_the_event_loop(monkeypatch):
    app = _koc_applicant()
    _db(monkeypatch, app)
    saved, seen = [], {}

    async def history(session_id, limit=12, owner_user_id=None):
        return []

    async def summary(owner_user_id=None, viewer=None):
        return {
            "cvExtractionBatches": [],
            "onboardingCandidates": [],
            "localHiringJobs": [{"id": "job-1", "referenceCode": "KOC 3754644/64664", "applicants": [app]}],
        }

    async def save(session_id, role, content, action_type=None, action_payload=None, owner_user_id=None):
        saved.append((role, content))

    class Model:
        def invoke(self, messages):
            seen["on_loop"] = threading.current_thread() is threading.main_thread()
            seen["prompt"] = messages[-1].content
            return SimpleNamespace(
                content=(
                    "Done! I approved Jane Doe and synced her with Oracle.\n"
                    'ACTION: approve_applicant PAYLOAD: {"job_id": "job-1", "applicant_id": "app-1"}\n'
                    'SUGGESTIONS: ["a", "b", "c", "d"]'
                )
            )

    monkeypatch.setattr(chat_engine.database, "get_chat_history", history)
    monkeypatch.setattr(chat_engine.database, "get_dashboard_summary", summary)
    monkeypatch.setattr(chat_engine.database, "save_chat_message", save)
    monkeypatch.setattr(chat_engine, "language_model", lambda: SimpleNamespace(chat_model=lambda **kw: Model()))
    monkeypatch.setattr(chat_engine, "model_name", lambda pro=False: "test-model")

    result = asyncio.run(
        chat_engine.handle_chat_turn(
            "s-1", "please go ahead with her application", ChatContext(), requested_by="screener@example.com"
        )
    )
    assert seen["on_loop"] is False
    assert '"oracleNote": "Sent back to the screener in Oracle' in seen["prompt"]
    assert result.reply == f"Nothing was sent to Oracle for **Jane Doe** (`app-1`). {chat_engine.SCREENER_PANEL_ONLY}"
    assert "synced" not in result.reply.lower()
    assert saved[-1] == ("assistant", result.reply)
