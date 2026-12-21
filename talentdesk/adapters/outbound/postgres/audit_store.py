import json
from typing import Any, Dict, List, Optional

from talentdesk.adapters.outbound.postgres import database

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        id BIGSERIAL PRIMARY KEY,
        at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        actor TEXT,
        actor_name TEXT,
        action TEXT NOT NULL,
        entity_type TEXT,
        entity_id TEXT,
        parent_id TEXT,
        before_json JSONB,
        after_json JSONB,
        details_json JSONB,
        method TEXT,
        path TEXT,
        status_code INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_audit_entity ON audit_log (entity_type, entity_id, id DESC)",
    "CREATE INDEX IF NOT EXISTS ix_audit_parent ON audit_log (parent_id, id DESC)",
    "CREATE INDEX IF NOT EXISTS ix_audit_actor ON audit_log (actor, id DESC)",
    """
    CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION 'audit_log is append-only';
    END
    $$ LANGUAGE plpgsql
    """,
    """
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'audit_log_no_change') THEN
            CREATE TRIGGER audit_log_no_change BEFORE UPDATE OR DELETE ON audit_log
            FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();
        END IF;
    END
    $$
    """,
)

_COLUMNS = (
    "actor",
    "actor_name",
    "action",
    "entity_type",
    "entity_id",
    "parent_id",
    "before_json",
    "after_json",
    "details_json",
    "method",
    "path",
    "status_code",
)


async def ensure_schema(cur: Any) -> None:
    for statement in SCHEMA_STATEMENTS:
        await cur.execute(statement)


def _json(value: Any) -> Optional[str]:
    return None if value is None else json.dumps(value, ensure_ascii=False, default=str)


async def record(entry: Dict[str, Any]) -> None:
    values = (
        entry.get("actor"),
        entry.get("actor_name"),
        entry["action"],
        entry.get("entity_type"),
        entry.get("entity_id"),
        entry.get("parent_id"),
        _json(entry.get("before")),
        _json(entry.get("after")),
        _json(entry.get("details")),
        entry.get("method"),
        entry.get("path"),
        entry.get("status_code"),
    )
    placeholders = ", ".join("%s::jsonb" if c.endswith("_json") else "%s" for c in _COLUMNS)
    async with database.get_db_cursor() as cur:
        await cur.execute(f"INSERT INTO audit_log ({', '.join(_COLUMNS)}) VALUES ({placeholders})", values)


def _row(r: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": r["id"],
        "at": r["at"].isoformat() if r.get("at") else None,
        "actor": r.get("actor"),
        "actorName": r.get("actor_name"),
        "action": r["action"],
        "entityType": r.get("entity_type"),
        "entityId": r.get("entity_id"),
        "parentId": r.get("parent_id"),
        "before": r.get("before_json"),
        "after": r.get("after_json"),
        "details": r.get("details_json"),
        "method": r.get("method"),
        "path": r.get("path"),
        "statusCode": r.get("status_code"),
    }


async def history(
    *,
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
    parent_id: Optional[str] = None,
    actor: Optional[str] = None,
    before_id: Optional[int] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    where, params = [], []
    for column, value in (
        ("entity_type", entity_type),
        ("entity_id", entity_id),
        ("parent_id", parent_id),
        ("actor", (actor or "").strip().lower() or None),
    ):
        if value:
            where.append(f"{column} = %s")
            params.append(value)
    if before_id:
        where.append("id < %s")
        params.append(before_id)
    sql = "SELECT * FROM audit_log"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(max(1, min(int(limit), 500)))
    async with database.get_db_cursor() as cur:
        await cur.execute(sql, params)
        return [_row(r) for r in await cur.fetchall()]
