import asyncio
import os
import sys
from datetime import timedelta

import psycopg
import pytest
from cryptography.fernet import Fernet

DB_URL = os.getenv("TALENTDESK_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="set TALENTDESK_TEST_DATABASE_URL to a throwaway Postgres")

from talentdesk.adapters.outbound import pii_cipher  # noqa: E402
from talentdesk.adapters.outbound.postgres import (  # noqa: E402
    account_store,
    audit_store,
    database,
    general_hiring_store,
    retention_store,
    task_queue_store,
    team_store,
)
from talentdesk.domain import audit  # noqa: E402

KEY = Fernet.generate_key().decode()


def run(coro):
    if sys.platform == "win32":
        loop = asyncio.SelectorEventLoop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def db():
    os.environ["DATABASE_URL"] = DB_URL
    with psycopg.connect(DB_URL, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    os.environ["PII_ENCRYPTION_KEYS"] = KEY
    os.environ.pop("SEED_DEMO", None)
    pii_cipher.reset()
    run(database.init_db())
    run(database.init_db())
    yield
    os.environ.pop("PII_ENCRYPTION_KEYS", None)
    pii_cipher.reset()


def sql(statement, params=()):
    with psycopg.connect(DB_URL, autocommit=True) as conn:
        cur = conn.execute(statement, params)
        return cur.fetchall() if cur.description else None


def _job(job_id="job-int"):
    sql(
        "INSERT INTO jobs (id, owner_user_id, title_ar, subtitle, campaign_title, company_name, reference_code, "
        "application_period, status, created_at) VALUES (%s, %s, '', '', 'Campaign', 'Co', 'REF-1', '', 'open', '') "
        "ON CONFLICT DO NOTHING",
        (job_id, database.OWNER_ID),
    )
    return job_id


def test_the_audit_log_records_reads_and_refuses_changes(db):
    run(
        audit_store.record(
            audit.entry(
                "applicant.deleted",
                actor="a@b.com",
                entity_type="applicant",
                entity_id="x1",
                before={"civilId": "290010112345"},
            )
        )
    )
    [row] = run(audit_store.history(entity_type="applicant", entity_id="x1"))
    assert row["action"] == "applicant.deleted" and row["before"]["civilId"] == "••••••••2345"
    with pytest.raises(psycopg.errors.RaiseException):
        sql("UPDATE audit_log SET actor = 'someone else'")
    with pytest.raises(psycopg.errors.RaiseException):
        sql("DELETE FROM audit_log")


def test_a_new_applicant_is_stored_encrypted_and_found_by_civil_id(db):
    job_id = _job()
    run(
        database.insert_full_applicant(
            job_id,
            app_id="app-int-1",
            name="Made-up Person",
            civil_id="290010112345",
            specialization="CS",
            institution="KU",
            gpa="3.1",
            attachment_slots=[],
            attached_count=0,
            total_attachments=0,
            intact_count=0,
            review_count=0,
            missing_count=0,
            ai_match_percent=50,
            ai_match_status="Matching",
            status="matching",
            ai_summary_text="",
            requirements=[
                {"id": "gpa", "label": "GPA", "labelAr": "المعدل", "passed": False, "severity": "critical"},
                {"id": "age", "label": "Age", "passed": False, "severity": "warning"},
                {"id": "degree", "label": "Degree", "passed": True, "severity": "ok"},
            ],
            attachments=[],
            left_form_fields=[{"labelKey": "applicantDetail.form.civilId", "value": "290010112345"}],
            right_form_fields=[],
            extracted_docs_data={"d": {"extractedFields": {"passportNumber": "P1234567"}}},
            ai_provenance={"source": "llm", "model": "m"},
        )
    )
    [raw] = sql(
        "SELECT civil_id, civil_id_index, left_form_json::text AS lf, extracted_docs_data_json::text AS dd, "
        "pii_sealed, ai_provenance_json FROM applicants WHERE id = 'app-int-1'"
    )
    assert raw[0].startswith("enc:v1:") and "290010112345" not in raw[2] and "P1234567" not in raw[3]
    assert raw[1] == pii_cipher.index("290010112345") and raw[4] is True and raw[5]["model"] == "m"
    app = run(database.get_applicant(job_id, "app-int-1"))
    assert app["civilId"] == "290010112345" and app["leftFormFields"][0]["value"] == "290010112345"
    assert app["aiProvenance"]["source"] == "llm"
    found = run(database.get_job(job_id, q="290010112345"))
    assert [a["id"] for a in found["applicants"]] == ["app-int-1"]
    by_name = run(database.get_job(job_id, q="Made-up"))
    assert [a["id"] for a in by_name["applicants"]] == ["app-int-1"]
    counted = run(database.get_job(job_id, limit=1, insights=True))
    assert counted["matchSpread"] == [{"percent": 50, "status": "Matching", "people": 1}]
    assert counted["missedRequirements"] == [{"label": "GPA", "labelAr": "المعدل", "people": 1}]
    assert "matchSpread" not in by_name


def test_old_plain_rows_are_encrypted_by_the_backfill(db):
    job_id = _job()
    sql(
        "INSERT INTO applicants (id, job_id, name, civil_id, specialization, institution, gpa, applied_at, "
        "oracle_sync_status, oracle_sync_time, ai_match_status, status, ai_summary_key, left_form_json) VALUES "
        "('app-plain', %s, 'Old Person', '280020254321', '', '', '', '', '', '', '', '', '', %s::jsonb)",
        (job_id, '[{"labelKey": "applicantDetail.form.civilId", "value": "280020254321"}]'),
    )
    assert run(database.seal_stored_pii()) >= 1
    [raw] = sql("SELECT civil_id, left_form_json::text, pii_sealed FROM applicants WHERE id = 'app-plain'")
    assert raw[0].startswith("enc:v1:") and "280020254321" not in raw[1] and raw[2] is True
    assert run(database.seal_stored_pii()) == 0
    assert run(database.get_applicant(job_id, "app-plain"))["civilId"] == "280020254321"


def test_the_queue_dedupes_retries_and_gives_up(db):
    first = run(task_queue_store.enqueue("t.int", {"n": 1}, dedupe_key="k1", max_attempts=2))
    assert first and run(task_queue_store.enqueue("t.int", {"n": 2}, dedupe_key="k1")) is None
    task = run(task_queue_store.claim("w1", ["t.int"], 60))
    assert task["id"] == first and task["attempts"] == 1 and task["payload"] == {"n": 1}
    assert run(task_queue_store.claim("w2", ["t.int"], 60)) is None
    assert run(task_queue_store.heartbeat(first, "w1", 60)) and not run(task_queue_store.heartbeat(first, "w2", 60))
    run(task_queue_store.fail(first, "w1", "boom", 3600))
    assert run(task_queue_store.claim("w1", ["t.int"], 60)) is None
    sql("UPDATE task_queue SET run_after = NOW() WHERE id = %s", (first,))
    again = run(task_queue_store.claim("w1", ["t.int"], 60))
    assert again["attempts"] == 2 and again["lastError"] == "boom"
    run(task_queue_store.fail(first, "w1", "boom again", None))
    assert run(task_queue_store.enqueue("t.int", {"n": 3}, dedupe_key="k1"))
    assert run(task_queue_store.counts())["t.int"] == {"dead": 1, "queued": 1}


def test_a_task_whose_worker_died_is_claimed_again(db):
    task_id = run(task_queue_store.enqueue("t.lease", {}))
    run(task_queue_store.claim("dead-worker", ["t.lease"], 60))
    sql("UPDATE task_queue SET locked_until = NOW() - INTERVAL '1 second' WHERE id = %s", (task_id,))
    task = run(task_queue_store.claim("w2", ["t.lease"], 60))
    assert task["id"] == task_id and task["attempts"] == 2
    run(task_queue_store.complete(task_id, "w2"))
    sql("UPDATE task_queue SET finished_at = NOW() - INTERVAL '30 days' WHERE id = %s", (task_id,))
    assert run(task_queue_store.purge_finished(14)) >= 1


def test_a_cv_still_in_the_queue_is_not_marked_stale(db):
    batch_id = run(general_hiring_store.create_batch("Int batch", "files", database.OWNER_ID, "a@b.com"))
    waiting = run(general_hiring_store.add_candidate(batch_id, cv_name="w.pdf", candidate="W", status="Processing"))
    lost = run(general_hiring_store.add_candidate(batch_id, cv_name="l.pdf", candidate="L", status="Processing"))
    sql("UPDATE cvs SET processing_at = NOW() - INTERVAL '2 hours' WHERE batch_id = %s", (batch_id,))
    run(task_queue_store.enqueue("cv.read", {"batchId": batch_id, "cvId": waiting}, dedupe_key=f"cv.read:{waiting}"))

    async def stale():
        async with database.get_db_cursor() as cur:
            await general_hiring_store.mark_stale(cur, batch_id)

    run(stale())
    states = dict(sql("SELECT id, status FROM cvs WHERE batch_id = %s", (batch_id,)))
    assert states[waiting] == "Processing" and states[lost] == "Failed"


def test_retention_finds_only_old_unhired_local_data(db):
    job_id = _job("job-ret")
    base = (
        "INSERT INTO applicants (id, job_id, name, civil_id, specialization, institution, gpa, applied_at, "
        "oracle_sync_status, oracle_sync_time, ai_match_status, status, ai_summary_key, source, created_at) VALUES "
        "(%s, %s, %s, '', '', '', '', '', '', '', '', '', '', %s, NOW() - make_interval(days => %s))"
    )
    sql(base, ("ret-old", job_id, "Old", "local", 400))
    sql(base, ("ret-new", job_id, "New", "local", 10))
    sql(base, ("ret-hr", job_id, "Hr", "hr", 400))
    sql(base, ("ret-hired", job_id, "Hired", "local", 400))
    sql(
        "INSERT INTO onboarding_candidates (id, owner_user_id, name_en, name_ar, position, department, oracle_id, "
        "hired_at, start_date, status, applicant_id) VALUES ('on-1', %s, 'H', 'H', '', '', '', '', '', 'new', 'ret-hired')",
        (database.OWNER_ID,),
    )
    expired = {a["id"] for a in run(retention_store.expired_applicants(365))}
    assert "ret-old" in expired and not expired & {"ret-new", "ret-hr", "ret-hired"}
    old_batch = run(general_hiring_store.create_batch("Old batch", "files", database.OWNER_ID, "a@b.com"))
    sql("UPDATE batches SET updated_at = NOW() - INTERVAL '400 days' WHERE id = %s", (old_batch,))
    assert old_batch in {b["id"] for b in run(retention_store.expired_batches(365))}


def test_batch_owner_and_shares_decide_which_batches_are_listed(db):
    for email, admin in (("owner@x.com", False), ("mate@x.com", False), ("boss@x.com", True)):
        run(team_store.add_member(email, "", admin, [], "boss@x.com", False))
    mine = run(
        general_hiring_store.create_batch("Mine", "files", database.OWNER_ID, "Owner", created_by_email="owner@x.com")
    )
    plain = run(database.create_batch({"batch_name": "Plain", "position": "P"}, created_by_email="owner@x.com"))["id"]
    old = run(general_hiring_store.create_batch("Old owner", "files", database.OWNER_ID, "Someone"))
    before = run(database.dashboard_stamp())
    run(team_store.share_batch(mine, "mate@x.com", "viewer", "owner@x.com"))
    assert run(database.dashboard_stamp()) != before
    run(team_store.share_batch(mine, "mate@x.com", "editor", "owner@x.com"))
    assert run(team_store.batch_roles("owner@x.com")) == {mine: "owner", plain: "owner"}
    assert run(team_store.batch_roles("mate@x.com")) == {mine: "editor"}
    assert [s["role"] for s in run(team_store.batch_shares(mine))] == ["editor"]
    held = run(team_store.batch_roles("mate@x.com"))
    assert [b["id"] for b in run(database.list_batches(batch_ids=held))] == [mine]
    assert run(database.list_batches(batch_ids={})) == []
    assert old in {b["id"] for b in run(database.list_batches())}
    summary = run(database.get_dashboard_summary(batch_ids=held))
    assert [b["id"] for b in summary["cvExtractionBatches"]] == [mine]
    for email, reason in (("nobody@x.com", "first"), ("boss@x.com", "Admins"), ("owner@x.com", "owns")):
        with pytest.raises(team_store.TeamError, match=reason):
            run(team_store.share_batch(mine, email, "viewer", "owner@x.com"))
    run(team_store.remove_member("mate@x.com"))
    assert run(team_store.batch_shares(mine)) == []


def test_viewers_are_stored_with_the_scope_team(db):
    job_id = _job("job-view")
    run(team_store.add_member("look@x.com", "", False, [], "boss@x.com", False))
    run(team_store.set_scope_team("job", job_id, {"viewer": {"look@x.com"}}, set(), "boss@x.com", set()))
    _, rows, _ = run(team_store.member_access("look@x.com", "", True, []))
    assert [(r["role"], r["scope_id"]) for r in rows] == [("viewer", job_id)]


def test_accounts_links_and_sessions(db):
    hour = timedelta(hours=1)
    run(team_store.add_member("new@x.com", "", False, [], "boss@x.com", False))
    run(account_store.save_link("l-old", "new@x.com", "boss@x.com", hour))
    run(account_store.save_link("l-late", "new@x.com", "boss@x.com", -hour))
    assert run(account_store.link("l-old")) is None and run(account_store.link("l-late")) is None
    assert run(account_store.use_link("l-late", "New", "h")) is False
    run(account_store.save_link("l-1", "new@x.com", "boss@x.com", hour))
    assert run(account_store.link("l-1")) == {"email": "new@x.com", "name": "", "has_password": False}
    assert {s["email"]: s["active"] for s in run(account_store.states())}["new@x.com"] is False
    assert run(account_store.use_link("l-1", "New Person", "h1")) is True
    assert run(account_store.use_link("l-1", "New Person", "h1")) is False
    assert sql("SELECT name FROM team_members WHERE email = 'new@x.com'") == [("New Person",)]
    run(account_store.open_session("s-over", "new@x.com", -hour))
    assert run(account_store.session_account("s-over")) is None
    run(account_store.open_session("s-1", "new@x.com", hour))
    run(account_store.open_session("s-2", "new@x.com", hour))
    assert run(account_store.session_account("s-1"))["name"] == "New Person"
    run(account_store.change_password("new@x.com", "h2", "s-1"))
    assert run(account_store.session_account("s-2")) is None
    state = {s["email"]: s for s in run(account_store.states())}["new@x.com"]
    assert state["active"] and state["last_sign_in_at"]
    run(account_store.close_account("new@x.com"))
    assert run(account_store.session_account("s-1")) is None and run(account_store.account("new@x.com")) is None


def test_sign_in_attempts_are_limited_and_forgotten(db):
    window = timedelta(minutes=15)
    assert [run(account_store.take_attempt("a@x.com", 2, window)) for _ in range(3)] == [True, True, False]
    assert run(account_store.take_attempt("b@x.com", 2, window)) is True
    sql("UPDATE sign_in_attempts SET at = NOW() - INTERVAL '16 minutes' WHERE email = 'a@x.com'")
    assert run(account_store.take_attempt("a@x.com", 2, window)) is True
    run(account_store.clear_attempts("a@x.com"))
    assert sql("SELECT COUNT(*) FROM sign_in_attempts WHERE email = 'a@x.com'") == [(0,)]


def test_waiting_is_to_screen_and_sent_back_together(db):
    job_id = _job("job-wait")
    for app_id, stage in (("w-1", "screening"), ("w-2", "sentBack"), ("w-3", "review")):
        sql(
            "INSERT INTO applicants (id, job_id, name, civil_id, specialization, institution, gpa, applied_at, "
            "oracle_sync_status, oracle_sync_time, ai_match_status, status, ai_summary_key, review_stage) VALUES "
            "(%s, %s, 'Person', '', '', '', '', '', '', '', '', '', '', %s)",
            (app_id, job_id, stage),
        )
    found = run(database.get_job(job_id, limit=1, stage="waiting"))
    assert found["applicantsTotal"] == 2
    every = run(database.get_job(job_id, stage="waiting"))
    assert [a["id"] for a in every["applicants"]] == ["w-1", "w-2"]
