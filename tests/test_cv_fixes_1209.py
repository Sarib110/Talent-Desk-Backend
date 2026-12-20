import asyncio
from contextlib import asynccontextmanager

from talentdesk.adapters.inbound.http import local_hiring_routes as routes
from talentdesk.adapters.inbound.http import routes as cv_router
from talentdesk.adapters.inbound.http.auth import AuthenticatedUser
from talentdesk.adapters.outbound.postgres import database as db

USER = AuthenticatedUser(user_id="u1", email="reviewer@example.com")


class _Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.closed = False

    async def execute(self, sql, params=None):
        assert not self.closed, "the cursor is closed"

    async def fetchall(self):
        assert not self.closed, "the cursor is closed"
        return list(self.rows)

    async def fetchone(self):
        assert not self.closed, "the cursor is closed"
        return self.rows[0] if self.rows else None


def _cursors(rows):
    @asynccontextmanager
    async def cursor():
        cur = _Cursor(rows)
        try:
            yield cur
        finally:
            cur.closed = True

    return cursor


def test_the_export_reads_its_rows_while_the_cursor_is_open(monkeypatch):
    monkeypatch.setattr(db, "get_db_cursor", _cursors([]))

    async def read_all():
        return [row async for row in db.export_applicant_rows("owner")]

    assert asyncio.run(read_all()) == []


def test_the_dashboard_stamp_joins_its_counts(monkeypatch):
    row = {
        "batches": 1,
        "cvs": 2,
        "jobs": 3,
        "applicants": 4,
        "onboarding": 5,
        "requests": 6,
        "answered": "2026-12-09 15:00:00+00",
        "synced": None,
        "cv_changed": "2026-12-12 09:00:00+00",
        "batch_changed": None,
        "team": "3:2026-12-14 10:00:00+00",
        "team_members": "2:1",
    }
    monkeypatch.setattr(db, "get_db_cursor", _cursors([row]))
    assert asyncio.run(db.dashboard_stamp("owner")) == (
        "1|2|3|4|5|6|2026-12-09 15:00:00+00|None|2026-12-12 09:00:00+00|None|3:2026-12-14 10:00:00+00|2:1"
    )

    async def stamp(owner_user_id):
        return "s-1"

    monkeypatch.setattr(db, "dashboard_stamp", stamp)
    assert asyncio.run(cv_router.get_dashboard_stamp(USER)) == {"stamp": "s-1"}


def test_a_review_preview_reads_none_of_hrs_lists(monkeypatch):
    async def no_lookups(settings):
        raise AssertionError("a review repeats what the screener sent: it needs none of Oracle's lists")

    async def applicant(job_id, applicant_id):
        return {"id": applicant_id}

    async def history(applicant_id):
        return []

    monkeypatch.setattr(routes, "_lookups", no_lookups)
    monkeypatch.setattr(routes, "_source_settings", lambda: "settings")
    monkeypatch.setattr(routes, "_applicant", applicant)
    monkeypatch.setattr(routes.local_hiring_store, "request_history", history)
    monkeypatch.setattr(routes, "_plan", lambda build, a, h: build(a, h))
    monkeypatch.setattr(
        routes.decisions, "plan_review", lambda a, review, h, today, reviewer: ("plan", review.action, reviewer)
    )
    monkeypatch.setattr(routes.decisions, "preview", lambda plan, settings, email: {"plan": plan, "settings": settings})
    result = asyncio.run(
        routes.oracle_preview(
            "job-1",
            "app-1",
            proposedStatus="Suitable",
            unsuitableReason=None,
            comment=None,
            reviewerAction="A",
            user=USER,
        )
    )
    assert result == {"plan": ("plan", "A", "reviewer@example.com"), "settings": "settings"}
    assert "gpaDraft" not in result
