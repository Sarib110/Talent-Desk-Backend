from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from uuid import uuid4

from talentdesk.adapters.outbound.postgres import database
from talentdesk.config import OWNER_ID
from talentdesk.domain.local_hiring.team import (
    REVIEWER,
    ROLES,
    SCOPES,
    SCREENER,
    TeamError,
    advert_key,
    email_key,
    job_keys,
)

JOB_KEY_COLUMNS = "id, koc_advert_id, source, campaign_title"

SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS cv_rec_team_members (
        email TEXT PRIMARY KEY,
        name TEXT NOT NULL DEFAULT '',
        is_admin BOOLEAN NOT NULL DEFAULT FALSE,
        added_by TEXT,
        added_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cv_rec_team_assignments (
        id TEXT PRIMARY KEY,
        email TEXT NOT NULL REFERENCES cv_rec_team_members (email) ON DELETE CASCADE,
        role TEXT NOT NULL,
        scope TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        job_id TEXT,
        assigned_by TEXT,
        assigned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (email, role, scope, scope_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_cv_rec_team_assignments_scope ON cv_rec_team_assignments (scope, scope_id)",
    """
    CREATE TABLE IF NOT EXISTS cv_rec_team_vacant (
        scope TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        role TEXT NOT NULL,
        job_id TEXT,
        vacated_by TEXT,
        vacated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (scope, scope_id, role)
    )
    """,
]


async def ensure_schema(cur: Any) -> None:
    for statement in SCHEMA_STATEMENTS:
        await cur.execute(statement)


def visible_clause(visible: Any, alias: str = "a") -> Tuple[str, List[Any]]:
    sql = f"(({alias}.job_id = ANY(%s::text[]) AND NOT ({alias}.id = ANY(%s::text[]))) OR {alias}.id = ANY(%s::text[]))"
    return sql, [sorted(visible.jobs), sorted(visible.hidden), sorted(visible.applicants)]


async def member_access(
    email: str, login_name: str, read_named: bool, built_in: Iterable[str]
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    rows: List[Dict[str, Any]] = []
    named: List[Dict[str, Any]] = []
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT * FROM cv_rec_team_members WHERE email = %s", (email,))
        member = await cur.fetchone()
        if not member:
            return None, rows, named
        await cur.execute("SELECT role, scope, scope_id FROM cv_rec_team_assignments WHERE email = %s", (email,))
        rows = await cur.fetchall()
        if read_named:
            await cur.execute(
                "SELECT t.role, t.scope, t.scope_id, t.job_id FROM cv_rec_team_assignments t "
                "JOIN cv_rec_team_members m ON m.email = t.email "
                "WHERE t.scope IN ('job', 'applicant') AND NOT m.is_admin AND NOT (t.email = ANY(%s::text[])) "
                "UNION SELECT role, scope, scope_id, job_id FROM cv_rec_team_vacant",
                (sorted(built_in),),
            )
            named = await cur.fetchall()
        if login_name and not (member.get("name") or "").strip():
            await cur.execute("UPDATE cv_rec_team_members SET name = %s WHERE email = %s", (login_name, email))
    return member, rows, named


async def jobs() -> List[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(f"SELECT {JOB_KEY_COLUMNS} FROM cv_rec_jobs WHERE owner_user_id = %s", (OWNER_ID,))
        return [job_keys(r) for r in await cur.fetchall()]


async def job(job_id: str) -> Optional[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            f"SELECT {JOB_KEY_COLUMNS} FROM cv_rec_jobs WHERE id = %s AND owner_user_id = %s", (job_id, OWNER_ID)
        )
        row = await cur.fetchone()
    return job_keys(row) if row else None


async def applicant_jobs(applicant_ids: Sequence[str]) -> Set[str]:
    if not applicant_ids:
        return set()
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT job_id FROM cv_rec_applicants WHERE id = ANY(%s::text[])", (list(applicant_ids),))
        return {r["job_id"] for r in await cur.fetchall()}


async def job_of(applicant_id: str) -> Optional[str]:
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT job_id FROM cv_rec_applicants WHERE id = %s", (applicant_id,))
        row = await cur.fetchone()
    return (row or {}).get("job_id")


async def team_rows() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "SELECT email, name, is_admin, added_by, added_at FROM cv_rec_team_members "
            "ORDER BY is_admin DESC, lower(name), email"
        )
        members = await cur.fetchall()
        await cur.execute(
            "SELECT t.id, t.email, t.role, t.scope, t.scope_id, t.job_id, t.assigned_at, ap.name AS applicant_name "
            "FROM cv_rec_team_assignments t "
            "LEFT JOIN cv_rec_applicants ap ON t.scope = 'applicant' AND ap.id = t.scope_id "
            "ORDER BY t.assigned_at, t.id"
        )
        assignments = await cur.fetchall()
        await cur.execute("SELECT scope, scope_id, role, job_id FROM cv_rec_team_vacant ORDER BY scope, scope_id, role")
        vacant = await cur.fetchall()
    return members, assignments, vacant


async def _scope_job(cur: Any, scope: str, scope_id: str) -> Optional[str]:
    if scope not in SCOPES:
        raise TeamError(f"Unknown scope: {scope}")
    if scope == "applicant":
        await cur.execute("SELECT job_id FROM cv_rec_applicants WHERE id = %s", (scope_id,))
        row = await cur.fetchone()
        if not row:
            raise TeamError("This applicant no longer exists.")
        return row["job_id"]
    if scope == "job":
        await cur.execute("SELECT 1 FROM cv_rec_jobs WHERE id = %s AND owner_user_id = %s", (scope_id, OWNER_ID))
        if not await cur.fetchone():
            raise TeamError("This job no longer exists.")
        return None
    await cur.execute(f"SELECT {JOB_KEY_COLUMNS} FROM cv_rec_jobs WHERE owner_user_id = %s", (OWNER_ID,))
    if not any(advert_key(job_keys(r)) == scope_id for r in await cur.fetchall()):
        raise TeamError("This advert has no jobs in the agent.")
    return None


async def _assign(cur: Any, email: str, items: Sequence[Tuple[str, str, str]], by: str) -> None:
    for role, scope, scope_id in items:
        job_id = await _scope_job(cur, scope, scope_id)
        await cur.execute(
            "INSERT INTO cv_rec_team_assignments (id, email, role, scope, scope_id, job_id, assigned_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (email, role, scope, scope_id) DO NOTHING",
            (uuid4().hex[:12], email, role, scope, scope_id, job_id, by),
        )


async def _store_built_in(cur: Any, email: str, built_in: Iterable[str], by: str) -> None:
    if email not in set(built_in):
        return
    await cur.execute(
        "INSERT INTO cv_rec_team_members (email, name, is_admin, added_by) VALUES (%s, '', FALSE, %s) "
        "ON CONFLICT (email) DO NOTHING",
        (email, by),
    )


async def add_member(
    email: str, name: str, is_admin: bool, items: Sequence[Tuple[str, str, str]], by: str, assign: bool
) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT 1 FROM cv_rec_team_members WHERE email = %s", (email,))
        if await cur.fetchone():
            raise TeamError("This person is already on the hiring team.")
        await cur.execute(
            "INSERT INTO cv_rec_team_members (email, name, is_admin, added_by) VALUES (%s, %s, %s, %s)",
            (email, name, is_admin, by),
        )
        if assign:
            await _assign(cur, email, items, by)


async def update_member(
    email: str,
    name: Optional[str],
    is_admin: Optional[bool],
    items: Optional[Sequence[Tuple[str, str, str]]],
    by: str,
    built_in: Set[str],
) -> None:
    async with database.get_db_cursor() as cur:
        await _store_built_in(cur, email, built_in, by)
        await cur.execute("SELECT is_admin FROM cv_rec_team_members WHERE email = %s", (email,))
        row = await cur.fetchone()
        if not row:
            raise TeamError("This person is not on the hiring team.")
        if is_admin is False and row["is_admin"] and email == email_key(by):
            raise TeamError("You cannot take away your own admin role.")
        if name is not None:
            await cur.execute("UPDATE cv_rec_team_members SET name = %s WHERE email = %s", (name, email))
        if is_admin is not None and email not in built_in:
            await cur.execute("UPDATE cv_rec_team_members SET is_admin = %s WHERE email = %s", (is_admin, email))
        admin_now = bool(row["is_admin"] if is_admin is None else is_admin) or email in built_in
        if admin_now or items is not None:
            await cur.execute("DELETE FROM cv_rec_team_assignments WHERE email = %s", (email,))
        if not admin_now and items is not None:
            await _assign(cur, email, items, by)


async def remove_member(email: str) -> bool:
    async with database.get_db_cursor() as cur:
        await cur.execute("DELETE FROM cv_rec_team_members WHERE email = %s", (email,))
        return bool(cur.rowcount)


async def set_scope_team(
    scope: str, scope_id: str, wanted: Dict[str, Set[str]], vacant: Set[str], by: str, built_in: Set[str]
) -> None:
    async with database.get_db_cursor() as cur:
        job_id = await _scope_job(cur, scope, scope_id)
        await cur.execute("SELECT email FROM cv_rec_team_members WHERE is_admin")
        admins = {r["email"] for r in await cur.fetchall()} | built_in
        wanted = {role: emails - admins for role, emails in wanted.items()}
        everyone = set().union(*wanted.values())
        if everyone:
            await cur.execute(
                "SELECT email FROM cv_rec_team_members WHERE email = ANY(%s::text[])", (sorted(everyone),)
            )
            unknown = everyone - {r["email"] for r in await cur.fetchall()}
            if unknown:
                raise TeamError("Add these people to the hiring team first: " + ", ".join(sorted(unknown)))
        await cur.execute("DELETE FROM cv_rec_team_assignments WHERE scope = %s AND scope_id = %s", (scope, scope_id))
        await cur.execute("DELETE FROM cv_rec_team_vacant WHERE scope = %s AND scope_id = %s", (scope, scope_id))
        for role in (SCREENER, REVIEWER):
            for email in sorted(wanted.get(role, ())):
                await cur.execute(
                    "INSERT INTO cv_rec_team_assignments (id, email, role, scope, scope_id, job_id, assigned_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (uuid4().hex[:12], email, role, scope, scope_id, job_id, by),
                )
        if scope == "advert":
            return
        for role in sorted(vacant & set(ROLES)):
            if not wanted.get(role):
                await cur.execute(
                    "INSERT INTO cv_rec_team_vacant (scope, scope_id, role, job_id, vacated_by) VALUES (%s, %s, %s, %s, %s)",
                    (scope, scope_id, role, job_id, by),
                )
