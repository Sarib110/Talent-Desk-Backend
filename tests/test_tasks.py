import asyncio
from datetime import datetime, timezone

import pytest

from talentdesk.application import general_hiring, retention, tasks
from talentdesk.application.ports import persistence
from talentdesk.domain import tasks as rules


class MemoryQueue:
    def __init__(self):
        self.rows = {}
        self.calls = []

    async def enqueue(self, kind, payload, *, dedupe_key=None, run_after=None, max_attempts=5):
        if dedupe_key and any(
            r["dedupeKey"] == dedupe_key and r["state"] in rules.LIVE_STATES for r in self.rows.values()
        ):
            return None
        task_id = f"t{len(self.rows) + 1}"
        self.rows[task_id] = {
            "id": task_id,
            "kind": kind,
            "payload": payload,
            "dedupeKey": dedupe_key,
            "state": "queued",
            "attempts": 0,
            "maxAttempts": max_attempts,
            "runAfter": run_after,
        }
        return task_id

    async def heartbeat(self, task_id, worker_id, lease):
        return True

    async def complete(self, task_id, worker_id):
        self.rows[task_id]["state"] = "done"

    async def fail(self, task_id, worker_id, error, retry_in):
        row = self.rows[task_id]
        row["lastError"] = error
        row["state"] = "dead" if retry_in is None else "queued"
        row["retryIn"] = retry_in

    async def purge_finished(self, days):
        self.calls.append(("purge_finished", days))
        return 0


@pytest.fixture
def queue():
    memory = MemoryQueue()
    persistence.task_queue.bind(memory)
    saved = tasks.kinds()
    yield memory
    tasks._KINDS.clear()
    tasks._KINDS.update(saved)


def _claimed(queue, task_id, attempts):
    row = dict(queue.rows[task_id], attempts=attempts, state="running")
    queue.rows[task_id] = row
    return row


def test_backoff_doubles_and_stops_at_the_cap():
    flat = dict(jitter=0.0)
    assert rules.backoff_seconds(1, **flat) == rules.BACKOFF_BASE_SECONDS
    assert rules.backoff_seconds(3, **flat) == rules.BACKOFF_BASE_SECONDS * 4
    assert rules.backoff_seconds(30, **flat) == rules.BACKOFF_CAP_SECONDS
    low = rules.backoff_seconds(2, rand=lambda: 0.0)
    high = rules.backoff_seconds(2, rand=lambda: 1.0)
    assert low < rules.BACKOFF_BASE_SECONDS * 2 < high


def test_an_unknown_kind_cannot_be_queued(queue):
    with pytest.raises(ValueError):
        asyncio.run(tasks.enqueue("nope", {}))


def test_a_task_that_works_is_completed(queue):
    seen = []

    async def handler(payload):
        seen.append(payload)

    tasks.register("t.ok", handler)
    task_id = asyncio.run(tasks.enqueue("t.ok", {"n": 1}))
    assert asyncio.run(tasks.run_one("w", _claimed(queue, task_id, 1))) == rules.DONE
    assert seen == [{"n": 1}] and queue.rows[task_id]["state"] == "done"


def test_a_failing_task_is_retried_then_given_up(queue):
    gave_up = []

    async def handler(payload):
        raise TimeoutError("model timed out")

    async def on_dead(payload, error):
        gave_up.append(error)

    tasks.register("t.flaky", handler, on_dead=on_dead, max_attempts=2)
    task_id = asyncio.run(tasks.enqueue("t.flaky", {}))
    assert asyncio.run(tasks.run_one("w", _claimed(queue, task_id, 1))) == rules.QUEUED
    assert queue.rows[task_id]["retryIn"] > 0 and "TimeoutError" in queue.rows[task_id]["lastError"]
    assert asyncio.run(tasks.run_one("w", _claimed(queue, task_id, 2))) == rules.DEAD
    assert gave_up == ["TimeoutError: model timed out"]


def test_a_permanent_failure_is_not_retried(queue):
    async def handler(payload):
        raise tasks.PermanentFailure("bad input")

    tasks.register("t.bad", handler, max_attempts=5)
    task_id = asyncio.run(tasks.enqueue("t.bad", {}))
    assert asyncio.run(tasks.run_one("w", _claimed(queue, task_id, 1))) == rules.DEAD


def test_the_same_cv_is_queued_once_while_waiting(queue):
    general_hiring.register_tasks()
    asyncio.run(general_hiring.start("b-1", ["cv-1", "cv-2"]))
    asyncio.run(general_hiring.start("b-1", ["cv-1"]))
    rows = list(queue.rows.values())
    assert [r["payload"] for r in rows] == [{"batchId": "b-1", "cvId": "cv-1"}, {"batchId": "b-1", "cvId": "cv-2"}]
    assert rows[0]["dedupeKey"] == "cv.read:cv-1" and rows[0]["maxAttempts"] == 3


def test_a_cv_read_that_gives_up_is_marked_failed(queue, monkeypatch):
    failed = []

    async def fail(batch_id, cv_id, message):
        failed.append((batch_id, cv_id, message))

    monkeypatch.setattr(general_hiring.general_hiring_store, "fail", fail)
    asyncio.run(general_hiring.read_task_gave_up({"batchId": "b", "cvId": "c"}, "TimeoutError: slow"))
    assert failed == [("b", "c", "The reading stopped on an unexpected error (TimeoutError) after several tries.")]


class Stores:
    def __init__(self):
        self.batches = [{"id": "b-old", "owner_user_id": "o", "batch_name": "Old", "batch_code": "B1", "cvs": 2}]
        self.applicants = [{"id": "a-old", "job_id": "j-1", "name": "Made-up", "owner_user_id": "o"}]
        self.deleted = []

    async def expired_batches(self, days, limit=50):
        return [b for b in self.batches if b["id"] not in self.deleted]

    async def expired_applicants(self, days, limit=200):
        return [a for a in self.applicants if a["id"] not in self.deleted]

    async def delete_batch(self, batch_id, owner_user_id=None):
        self.deleted.append(batch_id)
        return True

    async def delete_applicant(self, job_id, applicant_id, owner_user_id=None):
        self.deleted.append(applicant_id)
        return True


def test_retention_removes_old_data_and_notes_it(queue, monkeypatch):
    from tests.fakes import MemoryAuditLog

    stores, log, prefixes = Stores(), MemoryAuditLog(), []
    persistence.retention_store.bind(stores)
    monkeypatch.setattr(retention, "database", stores)
    monkeypatch.setattr(retention, "audit_log", log)
    monkeypatch.setattr(retention.storage, "delete_prefix", prefixes.append)
    removed = asyncio.run(retention.purge(365))
    assert removed == {"batches": 1, "applicants": 1}
    assert prefixes == ["batches/b-old", "applicants/j-1/a-old"]
    assert [e["action"] for e in log.entries] == ["retention.batch_purged", "retention.applicant_purged"]
    assert all(e["actor"] == "system:retention" for e in log.entries)


def test_retention_is_off_by_default_and_schedules_tomorrow(queue, monkeypatch):
    monkeypatch.delenv("RETENTION_DAYS", raising=False)
    tasks.register(retention.TASK, retention.run)
    asyncio.run(retention.schedule())
    today_key = next(iter(queue.rows.values()))["dedupeKey"]
    assert today_key == f"retention.purge:{datetime.now(timezone.utc).date().isoformat()}"
    asyncio.run(retention.run({}))
    keys = [r["dedupeKey"] for r in queue.rows.values()]
    assert len(keys) == 2 and keys[1] != today_key
    assert ("purge_finished", retention.FINISHED_TASK_DAYS) in queue.calls


def test_a_task_that_hangs_is_timed_out_and_retried(queue):
    async def handler(payload):
        await asyncio.sleep(5)

    tasks.register("t.hang", handler, max_attempts=3, timeout_seconds=0.05)
    task_id = asyncio.run(tasks.enqueue("t.hang", {}))
    assert asyncio.run(tasks.run_one("w", _claimed(queue, task_id, 1))) == rules.QUEUED
    assert "TimeoutError" in queue.rows[task_id]["lastError"]


def test_gemini_calls_have_a_timeout_and_retries(monkeypatch):
    from talentdesk.adapters.outbound.llm import gemini

    monkeypatch.setattr(gemini, "vertex_credentials", lambda: None)
    monkeypatch.setattr(gemini, "resolve_gcp_project", lambda: "made-up-project")
    captured = {}
    monkeypatch.setattr(gemini, "ChatGoogleGenerativeAI", lambda **params: captured.update(params))
    gemini.GCPLLMProvider().chat_model("gemini-2.5-flash", temperature=0.1)
    assert captured["timeout"] == gemini.GEMINI_TIMEOUT_SECONDS and captured["max_retries"] == gemini.GEMINI_MAX_RETRIES
