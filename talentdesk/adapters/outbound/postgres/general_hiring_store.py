from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence
from uuid import uuid4

from talentdesk.adapters.outbound.postgres import database
from talentdesk.domain.general_hiring import FAILED, PROCESSING, SOURCE_WORKBOOK

STALE_MINUTES = 20

_SCHEMA = [
    "ALTER TABLE cv_rec_batches ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE cv_rec_batches ADD COLUMN IF NOT EXISTS workbook_uri TEXT",
    "ALTER TABLE cv_rec_batches ADD COLUMN IF NOT EXISTS workbook_name TEXT",
    "ALTER TABLE cv_rec_batches ADD COLUMN IF NOT EXISTS workbook_json JSONB NOT NULL DEFAULT '{}'::jsonb",
    "ALTER TABLE cv_rec_batches ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
    """
    CREATE TABLE IF NOT EXISTS cv_rec_positions (
        id TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL REFERENCES cv_rec_batches(id) ON DELETE CASCADE,
        designation TEXT NOT NULL DEFAULT '',
        code TEXT NOT NULL DEFAULT '',
        section TEXT NOT NULL DEFAULT '',
        min_degree TEXT NOT NULL DEFAULT '',
        min_experience TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT 'key',
        sort_order INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cv_rec_positions_batch ON cv_rec_positions (batch_id, sort_order)",
    "ALTER TABLE cv_rec_cvs ADD COLUMN IF NOT EXISTS position_id TEXT",
    "ALTER TABLE cv_rec_cvs ADD COLUMN IF NOT EXISTS row_number INTEGER",
    "ALTER TABLE cv_rec_cvs ADD COLUMN IF NOT EXISTS row_json JSONB NOT NULL DEFAULT '{}'::jsonb",
    "ALTER TABLE cv_rec_cvs ADD COLUMN IF NOT EXISTS filled_json JSONB NOT NULL DEFAULT '{}'::jsonb",
    "ALTER TABLE cv_rec_cvs ADD COLUMN IF NOT EXISTS facts_json JSONB NOT NULL DEFAULT '{}'::jsonb",
    "ALTER TABLE cv_rec_cvs ADD COLUMN IF NOT EXISTS check_json JSONB NOT NULL DEFAULT '{}'::jsonb",
    "ALTER TABLE cv_rec_cvs ADD COLUMN IF NOT EXISTS source_files_json JSONB NOT NULL DEFAULT '[]'::jsonb",
    "ALTER TABLE cv_rec_cvs ADD COLUMN IF NOT EXISTS error TEXT",
    "ALTER TABLE cv_rec_cvs ADD COLUMN IF NOT EXISTS processing_at TIMESTAMPTZ",
    "ALTER TABLE cv_rec_cvs ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
]


async def ensure_schema(cur: Any) -> None:
    for statement in _SCHEMA:
        await cur.execute(statement)


def _now_label() -> str:
    return datetime.now(timezone.utc).strftime("%b %d, %Y at %H:%M")


async def create_batch(
    name: str,
    source: str,
    owner_user_id: str,
    created_by: str,
    *,
    workbook_uri: Optional[str] = None,
    workbook_name: Optional[str] = None,
    workbook_layout: Optional[Dict[str, Any]] = None,
) -> str:
    now = datetime.now(timezone.utc)
    batch_id = f"b-{uuid4().hex[:8]}"
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            INSERT INTO cv_rec_batches
            (id, owner_user_id, batch_code, batch_name, position, department, specialization, employment_type,
             location, created_at, created_by, status, sort_order, source, workbook_uri, workbook_name, workbook_json)
            VALUES (%s,%s,%s,%s,'','','','','',%s,%s,'Processing',%s,%s,%s,%s,%s::jsonb)
            """,
            (
                batch_id,
                owner_user_id,
                f"GH-{1050 + int(now.timestamp()) % 9000}",
                name[:200],
                _now_label(),
                created_by,
                -int(now.timestamp()),
                source,
                workbook_uri,
                workbook_name,
                json.dumps(workbook_layout or {}),
            ),
        )
    return batch_id


async def set_workbook(batch_id: str, uri: str, name: str, layout: Dict[str, Any]) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "UPDATE cv_rec_batches SET workbook_uri = %s, workbook_name = %s, workbook_json = %s::jsonb, "
            "source = %s, updated_at = NOW() WHERE id = %s",
            (uri, name, json.dumps(layout), SOURCE_WORKBOOK, batch_id),
        )


async def batch_row(batch_id: str, owner_user_id: str) -> Optional[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "SELECT * FROM cv_rec_batches WHERE id = %s AND owner_user_id = %s", (batch_id, owner_user_id)
        )
        return await cur.fetchone()


async def batch_row_any(batch_id: str) -> Optional[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT * FROM cv_rec_batches WHERE id = %s", (batch_id,))
        return await cur.fetchone()


async def rename_batch(batch_id: str, name: str, owner_user_id: str) -> bool:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "UPDATE cv_rec_batches SET batch_name = %s, updated_at = NOW() WHERE id = %s AND owner_user_id = %s "
            "RETURNING id",
            (name[:200], batch_id, owner_user_id),
        )
        return await cur.fetchone() is not None


async def touch_batch(batch_id: str) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "UPDATE cv_rec_cvs SET processing_at = NOW() WHERE batch_id = %s AND status = %s", (batch_id, PROCESSING)
        )


async def mark_stale(cur: Any, batch_id: str) -> None:
    await cur.execute(
        f"""
        UPDATE cv_rec_cvs SET status = %s, error = 'The reading stopped before it finished (the server restarted).',
               updated_at = NOW()
        WHERE batch_id = %s AND status = %s AND COALESCE(processing_at, updated_at) < NOW() - INTERVAL '{STALE_MINUTES} minutes'
        """,
        (FAILED, batch_id, PROCESSING),
    )


def _position(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "designation": row["designation"],
        "code": row["code"],
        "section": row["section"],
        "minDegree": row["min_degree"],
        "minExperience": row["min_experience"],
        "source": row["source"],
        "sortOrder": row["sort_order"],
    }


async def list_positions(batch_id: str, cur: Any = None) -> List[Dict[str, Any]]:
    async def read(c: Any) -> List[Dict[str, Any]]:
        await c.execute(
            "SELECT * FROM cv_rec_positions WHERE batch_id = %s ORDER BY sort_order, created_at, id", (batch_id,)
        )
        return [_position(r) for r in await c.fetchall()]

    if cur is not None:
        return await read(cur)
    async with database.get_db_cursor() as c:
        return await read(c)


async def position_names(batch_ids: Sequence[str]) -> Dict[str, List[str]]:
    if not batch_ids:
        return {}
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "SELECT batch_id, designation FROM cv_rec_positions WHERE batch_id = ANY(%s) ORDER BY sort_order, created_at",
            (list(batch_ids),),
        )
        out: Dict[str, List[str]] = {}
        for r in await cur.fetchall():
            out.setdefault(r["batch_id"], []).append(r["designation"])
        return out


async def add_positions(batch_id: str, positions: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    added = []
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 AS nxt FROM cv_rec_positions WHERE batch_id = %s", (batch_id,)
        )
        order = (await cur.fetchone())["nxt"]
        for p in positions:
            pid = f"pos-{uuid4().hex[:8]}"
            await cur.execute(
                """
                INSERT INTO cv_rec_positions (id, batch_id, designation, code, section, min_degree, min_experience, source, sort_order)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
                """,
                (
                    pid,
                    batch_id,
                    str(p.get("designation") or "")[:300],
                    str(p.get("code") or "")[:60],
                    str(p.get("section") or "")[:200],
                    str(p.get("minDegree") or ""),
                    str(p.get("minExperience") or ""),
                    p.get("source") or "key",
                    order,
                ),
            )
            added.append(_position(await cur.fetchone()))
            order += 1
        await cur.execute("UPDATE cv_rec_batches SET updated_at = NOW() WHERE id = %s", (batch_id,))
    return added


async def update_position(batch_id: str, position_id: str, changes: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    columns = {
        "designation": "designation",
        "code": "code",
        "section": "section",
        "minDegree": "min_degree",
        "minExperience": "min_experience",
    }
    sets = [(columns[k], str(v or "").strip()) for k, v in changes.items() if k in columns and v is not None]
    async with database.get_db_cursor() as cur:
        if sets:
            assignments = ", ".join(f"{col} = %s" for col, _ in sets)
            await cur.execute(
                f"UPDATE cv_rec_positions SET {assignments} WHERE id = %s AND batch_id = %s RETURNING *",
                (*[v for _, v in sets], position_id, batch_id),
            )
        else:
            await cur.execute("SELECT * FROM cv_rec_positions WHERE id = %s AND batch_id = %s", (position_id, batch_id))
        row = await cur.fetchone()
        if row:
            await cur.execute("UPDATE cv_rec_batches SET updated_at = NOW() WHERE id = %s", (batch_id,))
        return _position(row) if row else None


async def delete_position(batch_id: str, position_id: str) -> Optional[bool]:
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT 1 FROM cv_rec_positions WHERE id = %s AND batch_id = %s", (position_id, batch_id))
        if not await cur.fetchone():
            return None
        await cur.execute(
            "SELECT 1 FROM cv_rec_cvs WHERE batch_id = %s AND position_id = %s LIMIT 1", (batch_id, position_id)
        )
        if await cur.fetchone():
            return False
        await cur.execute("DELETE FROM cv_rec_positions WHERE id = %s AND batch_id = %s", (position_id, batch_id))
        await cur.execute("UPDATE cv_rec_batches SET updated_at = NOW() WHERE id = %s", (batch_id,))
        return True


async def position(batch_id: str, position_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not position_id:
        return None
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT * FROM cv_rec_positions WHERE id = %s AND batch_id = %s", (position_id, batch_id))
        row = await cur.fetchone()
        return _position(row) if row else None


async def add_candidate(
    batch_id: str,
    *,
    cv_name: str,
    candidate: str,
    status: str,
    position_id: Optional[str] = None,
    row_number: Optional[int] = None,
    row_values: Optional[Dict[str, str]] = None,
    source_files: Optional[List[Dict[str, Any]]] = None,
    error: Optional[str] = None,
) -> str:
    cv_id = f"cv-{uuid4().hex[:8]}"
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "SELECT COALESCE(MAX(sort_order), 0) + 1 AS nxt FROM cv_rec_cvs WHERE batch_id = %s", (batch_id,)
        )
        order = row_number if row_number is not None else 100000 + (await cur.fetchone())["nxt"]
        await cur.execute(
            """
            INSERT INTO cv_rec_cvs
            (id, batch_id, cv_name, candidate, status, confidence, extracted_fields, total_fields, title, skills,
             pdf_uri, layout_json, sections_json, sort_order, position_id, row_number, row_json, source_files_json,
             error, processing_at)
            VALUES (%s,%s,%s,%s,%s,NULL,0,0,'','',NULL,'[]'::jsonb,'[]'::jsonb,%s,%s,%s,%s::jsonb,%s::jsonb,%s,
                    CASE WHEN %s = 'Processing' THEN NOW() ELSE NULL END)
            """,
            (
                cv_id,
                batch_id,
                cv_name[:300],
                candidate[:300] or "Candidate",
                status,
                order,
                position_id,
                row_number,
                json.dumps(row_values or {}),
                json.dumps(source_files or []),
                error,
                status,
            ),
        )
    return cv_id


async def candidate(batch_id: str, cv_id: str) -> Optional[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT * FROM cv_rec_cvs WHERE id = %s AND batch_id = %s", (cv_id, batch_id))
        return await cur.fetchone()


async def candidates(batch_id: str) -> List[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            SELECT id, cv_name, candidate, status, confidence, position_id, row_number, row_json, filled_json,
                   facts_json, check_json, source_files_json, error, pdf_uri, title, experience_years
            FROM cv_rec_cvs WHERE batch_id = %s ORDER BY sort_order, id
            """,
            (batch_id,),
        )
        return list(await cur.fetchall())


async def set_sources(batch_id: str, cv_id: str, files: List[Dict[str, Any]], *, cv_name: Optional[str] = None) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            UPDATE cv_rec_cvs SET source_files_json = %s::jsonb, status = %s, error = NULL, processing_at = NOW(),
                   cv_name = COALESCE(%s, cv_name), updated_at = NOW()
            WHERE id = %s AND batch_id = %s
            """,
            (json.dumps(files), PROCESSING, cv_name, cv_id, batch_id),
        )


async def mark_processing(batch_id: str, cv_ids: Sequence[str]) -> None:
    if not cv_ids:
        return
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "UPDATE cv_rec_cvs SET status = %s, error = NULL, processing_at = NOW(), updated_at = NOW() "
            "WHERE batch_id = %s AND id = ANY(%s)",
            (PROCESSING, batch_id, list(cv_ids)),
        )


async def save_result(batch_id: str, cv_id: str, result: Dict[str, Any]) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            UPDATE cv_rec_cvs SET candidate = %s, title = %s, skills = %s, confidence = %s, extracted_fields = %s,
                   total_fields = %s, status = %s, pdf_uri = COALESCE(%s, pdf_uri), layout_json = %s::jsonb,
                   sections_json = %s::jsonb, filled_json = %s::jsonb, facts_json = %s::jsonb, check_json = %s::jsonb,
                   position_id = COALESCE(%s, position_id), experience_years = %s, error = %s, updated_at = NOW()
            WHERE id = %s AND batch_id = %s
            """,
            (
                str(result.get("candidate") or "Candidate")[:300],
                result.get("title") or "",
                result.get("skills") or "",
                result.get("confidence"),
                int(result.get("extracted_fields") or 0),
                int(result.get("total_fields") or 0),
                result["status"],
                result.get("pdf_uri"),
                json.dumps(result.get("layout") or []),
                json.dumps(result.get("sections") or []),
                json.dumps(result.get("filled") or {}),
                json.dumps(result.get("facts") or {}),
                json.dumps(result.get("check") or {}),
                result.get("position_id"),
                int(result.get("experience_years") or 0),
                result.get("error"),
                cv_id,
                batch_id,
            ),
        )


async def save_check(
    batch_id: str,
    cv_id: str,
    filled: Dict[str, Any],
    check: Dict[str, Any],
    sections: Optional[List[Dict[str, Any]]] = None,
    status: Optional[str] = None,
    position_id: Optional[str] = None,
) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            UPDATE cv_rec_cvs SET filled_json = %s::jsonb, check_json = %s::jsonb,
                   sections_json = COALESCE(%s::jsonb, sections_json), status = COALESCE(%s, status),
                   position_id = COALESCE(%s, position_id), updated_at = NOW()
            WHERE id = %s AND batch_id = %s
            """,
            (
                json.dumps(filled),
                json.dumps(check),
                json.dumps(sections) if sections is not None else None,
                status,
                position_id,
                cv_id,
                batch_id,
            ),
        )


async def fail(batch_id: str, cv_id: str, error: str, pdf_uri: Optional[str] = None) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "UPDATE cv_rec_cvs SET status = %s, error = %s, pdf_uri = COALESCE(%s, pdf_uri), updated_at = NOW() "
            "WHERE id = %s AND batch_id = %s",
            (FAILED, error[:500], pdf_uri, cv_id, batch_id),
        )


async def move_into_row(batch_id: str, row_cv_id: str, loose_cv_id: str) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            UPDATE cv_rec_cvs AS r SET cv_name = l.cv_name, candidate = l.candidate, title = l.title, skills = l.skills,
                   confidence = l.confidence, extracted_fields = l.extracted_fields, total_fields = l.total_fields,
                   status = l.status, pdf_uri = l.pdf_uri, layout_json = l.layout_json, sections_json = l.sections_json,
                   filled_json = l.filled_json, facts_json = l.facts_json, check_json = l.check_json,
                   source_files_json = l.source_files_json, experience_years = l.experience_years, error = l.error,
                   updated_at = NOW()
            FROM cv_rec_cvs AS l
            WHERE r.id = %s AND r.batch_id = %s AND l.id = %s AND l.batch_id = %s
            """,
            (row_cv_id, batch_id, loose_cv_id, batch_id),
        )
        await cur.execute("DELETE FROM cv_rec_cvs WHERE id = %s AND batch_id = %s", (loose_cv_id, batch_id))


async def move_candidate(batch_id: str, cv_id: str, position_id: str) -> bool:
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT 1 FROM cv_rec_positions WHERE id = %s AND batch_id = %s", (position_id, batch_id))
        if not await cur.fetchone():
            return False
        await cur.execute(
            "UPDATE cv_rec_cvs SET position_id = %s, updated_at = NOW() WHERE id = %s AND batch_id = %s RETURNING id",
            (position_id, cv_id, batch_id),
        )
        return await cur.fetchone() is not None


async def failed_for_rerun(batch_id: str) -> List[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await mark_stale(cur, batch_id)
        await cur.execute(
            "SELECT id, cv_name, source_files_json, pdf_uri FROM cv_rec_cvs WHERE batch_id = %s AND status = %s",
            (batch_id, FAILED),
        )
        return list(await cur.fetchall())
