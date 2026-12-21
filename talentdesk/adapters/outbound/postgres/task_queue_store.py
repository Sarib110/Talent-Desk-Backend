import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence
from uuid import uuid4

from talentdesk.adapters.outbound.postgres import database
from talentdesk.domain import tasks

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS task_queue (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        dedupe_key TEXT,
        state TEXT NOT NULL DEFAULT 'queued',
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 5,
        run_after TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        locked_until TIMESTAMPTZ,
        locked_by TEXT,
        last_error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        finished_at TIMESTAMPTZ
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_task_queue_live ON task_queue (dedupe_key) "
    "WHERE dedupe_key IS NOT NULL AND state IN ('queued', 'running')",
    "CREATE INDEX IF NOT EXISTS ix_task_queue_due ON task_queue (state, run_after)",
    "CREATE INDEX IF NOT EXISTS ix_task_queue_finished ON task_queue (finished_at) WHERE finished_at IS NOT NULL",
)


async def ensure_schema(cur: Any) -> None:
    for statement in SCHEMA_STATEMENTS:
        await cur.execute(statement)


def _task(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    return {
        "id": row["id"],
        "kind": row["kind"],
        "payload": row["payload_json"] or {},
        "dedupeKey": row.get("dedupe_key"),
        "state": row["state"],
        "attempts": row["attempts"],
        "maxAttempts": row["max_attempts"],
        "lastError": row.get("last_error"),
    }


async def enqueue(
    kind: str,
    payload: Dict[str, Any],
    *,
    dedupe_key: Optional[str] = None,
    run_after: Optional[datetime] = None,
    max_attempts: int = tasks.DEFAULT_MAX_ATTEMPTS,
) -> Optional[str]:
    task_id = f"task-{uuid4().hex[:16]}"
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            INSERT INTO task_queue (id, kind, payload_json, dedupe_key, run_after, max_attempts)
            VALUES (%s, %s, %s::jsonb, %s, COALESCE(%s, NOW()), %s)
            ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL AND state IN ('queued', 'running') DO NOTHING
            RETURNING id
            """,
            (task_id, kind, json.dumps(payload), dedupe_key, run_after, max_attempts),
        )
        row = await cur.fetchone()
    return row["id"] if row else None


async def claim(worker_id: str, kinds: Sequence[str], lease_seconds: int) -> Optional[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            UPDATE task_queue t
            SET state = 'running', attempts = t.attempts + 1, locked_by = %s,
                locked_until = NOW() + make_interval(secs => %s), updated_at = NOW()
            WHERE t.id = (
                SELECT id FROM task_queue
                WHERE kind = ANY(%s)
                  AND ((state = 'queued' AND run_after <= NOW()) OR (state = 'running' AND locked_until < NOW()))
                ORDER BY run_after, created_at
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            )
            RETURNING t.*
            """,
            (worker_id, lease_seconds, list(kinds)),
        )
        return _task(await cur.fetchone())


async def heartbeat(task_id: str, worker_id: str, lease_seconds: int) -> bool:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "UPDATE task_queue SET locked_until = NOW() + make_interval(secs => %s), updated_at = NOW() "
            "WHERE id = %s AND locked_by = %s AND state = 'running'",
            (lease_seconds, task_id, worker_id),
        )
        return cur.rowcount == 1


async def complete(task_id: str, worker_id: str) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "UPDATE task_queue SET state = 'done', locked_until = NULL, last_error = NULL, "
            "finished_at = NOW(), updated_at = NOW() WHERE id = %s AND locked_by = %s",
            (task_id, worker_id),
        )


async def fail(task_id: str, worker_id: str, error: str, retry_in_seconds: Optional[float]) -> None:
    async with database.get_db_cursor() as cur:
        if retry_in_seconds is None:
            await cur.execute(
                "UPDATE task_queue SET state = 'dead', locked_until = NULL, last_error = %s, "
                "finished_at = NOW(), updated_at = NOW() WHERE id = %s AND locked_by = %s",
                (error, task_id, worker_id),
            )
        else:
            await cur.execute(
                "UPDATE task_queue SET state = 'queued', locked_until = NULL, locked_by = NULL, "
                "last_error = %s, run_after = NOW() + make_interval(secs => %s), updated_at = NOW() "
                "WHERE id = %s AND locked_by = %s",
                (error, retry_in_seconds, task_id, worker_id),
            )


async def counts() -> Dict[str, Dict[str, int]]:
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT kind, state, COUNT(*)::int AS n FROM task_queue GROUP BY kind, state")
        rows = await cur.fetchall()
    out: Dict[str, Dict[str, int]] = {}
    for r in rows:
        out.setdefault(r["kind"], {})[r["state"]] = r["n"]
    return out


async def dead(limit: int = 50) -> List[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT * FROM task_queue WHERE state = 'dead' ORDER BY finished_at DESC LIMIT %s", (limit,))
        return [_task(r) for r in await cur.fetchall()]


async def purge_finished(older_than_days: int) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "DELETE FROM task_queue WHERE state = 'done' AND finished_at < %s",
            (cutoff,),
        )
        return cur.rowcount
