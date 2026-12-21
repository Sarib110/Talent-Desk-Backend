from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from talentdesk.adapters.outbound.postgres import database

SCHEMA_STATEMENTS = ("ALTER TABLE applicants ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",)


async def ensure_schema(cur: Any) -> None:
    for statement in SCHEMA_STATEMENTS:
        await cur.execute(statement)


def _cutoff(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


async def expired_batches(days: int, limit: int = 50) -> List[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            SELECT b.id, b.owner_user_id, b.batch_name, b.batch_code, COUNT(c.id)::int AS cvs
            FROM batches b
            LEFT JOIN cvs c ON c.batch_id = b.id
            GROUP BY b.id
            HAVING GREATEST(b.updated_at, COALESCE(MAX(c.updated_at), b.updated_at)) < %s
               AND COUNT(c.id) FILTER (WHERE c.status = 'Processing') = 0
            ORDER BY b.id
            LIMIT %s
            """,
            (_cutoff(days), limit),
        )
        return list(await cur.fetchall())


async def expired_applicants(days: int, limit: int = 200) -> List[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            SELECT a.id, a.job_id, a.name, j.owner_user_id
            FROM applicants a
            JOIN jobs j ON j.id = a.job_id
            WHERE COALESCE(a.source, 'local') <> 'hr'
              AND GREATEST(a.created_at, COALESCE(a.user_edited_at, a.created_at)) < %s
              AND NOT EXISTS (SELECT 1 FROM onboarding_candidates o WHERE o.applicant_id = a.id)
            ORDER BY a.id
            LIMIT %s
            """,
            (_cutoff(days), limit),
        )
        return list(await cur.fetchall())
