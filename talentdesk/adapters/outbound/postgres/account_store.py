from datetime import timedelta
from typing import Any, Dict, List, Optional

from talentdesk.adapters.outbound.postgres import database

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS accounts (
        email TEXT PRIMARY KEY,
        name TEXT NOT NULL DEFAULT '',
        password_hash TEXT NOT NULL,
        password_set_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        last_sign_in_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS account_sessions (
        token_hash TEXT PRIMARY KEY,
        email TEXT NOT NULL REFERENCES accounts (email) ON DELETE CASCADE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        expires_at TIMESTAMPTZ NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_account_sessions_email ON account_sessions (email)",
    """
    CREATE TABLE IF NOT EXISTS account_links (
        email TEXT PRIMARY KEY,
        token_hash TEXT NOT NULL UNIQUE,
        created_by TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        expires_at TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sign_in_attempts (
        email TEXT NOT NULL,
        at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_sign_in_attempts_email ON sign_in_attempts (email, at)",
)


async def ensure_schema(cur: Any) -> None:
    for statement in SCHEMA_STATEMENTS:
        await cur.execute(statement)


async def take_attempt(email: str, limit: int, window: timedelta) -> bool:
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT pg_advisory_xact_lock(hashtext('talentdesk.sign_in:' || %s))", (email,))
        await cur.execute("DELETE FROM sign_in_attempts WHERE at < NOW() - %s", (window,))
        await cur.execute("SELECT COUNT(*) AS n FROM sign_in_attempts WHERE email = %s", (email,))
        if (await cur.fetchone())["n"] >= limit:
            return False
        await cur.execute("INSERT INTO sign_in_attempts (email) VALUES (%s)", (email,))
        return True


async def clear_attempts(email: str) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute("DELETE FROM sign_in_attempts WHERE email = %s", (email,))


async def account(email: str) -> Optional[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT email, name, password_hash FROM accounts WHERE email = %s", (email,))
        return await cur.fetchone()


async def open_session(token_hash: str, email: str, lasts: timedelta) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute("DELETE FROM account_sessions WHERE expires_at <= NOW()")
        await cur.execute(
            "INSERT INTO account_sessions (token_hash, email, expires_at) VALUES (%s, %s, NOW() + %s)",
            (token_hash, email, lasts),
        )
        await cur.execute("UPDATE accounts SET last_sign_in_at = NOW() WHERE email = %s", (email,))


async def session_account(token_hash: str) -> Optional[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "SELECT a.email, a.name FROM account_sessions s JOIN accounts a ON a.email = s.email "
            "WHERE s.token_hash = %s AND s.expires_at > NOW()",
            (token_hash,),
        )
        return await cur.fetchone()


async def close_session(token_hash: str) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute("DELETE FROM account_sessions WHERE token_hash = %s", (token_hash,))


async def save_link(token_hash: str, email: str, by: str, lasts: timedelta) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "INSERT INTO account_links (email, token_hash, created_by, expires_at) VALUES (%s, %s, %s, NOW() + %s) "
            "ON CONFLICT (email) DO UPDATE SET token_hash = EXCLUDED.token_hash, created_by = EXCLUDED.created_by, "
            "created_at = NOW(), expires_at = EXCLUDED.expires_at",
            (email, token_hash, by, lasts),
        )


async def link(token_hash: str) -> Optional[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "SELECT l.email, COALESCE(NULLIF(a.name, ''), m.name, '') AS name, a.email IS NOT NULL AS has_password "
            "FROM account_links l LEFT JOIN accounts a ON a.email = l.email "
            "LEFT JOIN team_members m ON m.email = l.email WHERE l.token_hash = %s AND l.expires_at > NOW()",
            (token_hash,),
        )
        return await cur.fetchone()


async def use_link(token_hash: str, name: str, password_hash: str) -> bool:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "DELETE FROM account_links WHERE token_hash = %s AND expires_at > NOW() RETURNING email", (token_hash,)
        )
        row = await cur.fetchone()
        if not row:
            return False
        email = row["email"]
        await cur.execute(
            "INSERT INTO accounts (email, name, password_hash) VALUES (%s, %s, %s) "
            "ON CONFLICT (email) DO UPDATE SET name = EXCLUDED.name, password_hash = EXCLUDED.password_hash, "
            "password_set_at = NOW()",
            (email, name, password_hash),
        )
        await cur.execute("UPDATE team_members SET name = %s WHERE email = %s AND name = ''", (name, email))
        await cur.execute("DELETE FROM account_sessions WHERE email = %s", (email,))
        await cur.execute("DELETE FROM sign_in_attempts WHERE email = %s", (email,))
        return True


async def change_password(email: str, password_hash: str, keep_session: str) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "UPDATE accounts SET password_hash = %s, password_set_at = NOW() WHERE email = %s", (password_hash, email)
        )
        await cur.execute("DELETE FROM account_sessions WHERE email = %s AND token_hash <> %s", (email, keep_session))
        await cur.execute("DELETE FROM account_links WHERE email = %s", (email,))


async def close_account(email: str) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute("DELETE FROM accounts WHERE email = %s", (email,))
        await cur.execute("DELETE FROM account_links WHERE email = %s", (email,))


async def states() -> List[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "SELECT COALESCE(a.email, l.email) AS email, a.name, a.email IS NOT NULL AS active, "
            "a.last_sign_in_at "
            "FROM accounts a FULL JOIN (SELECT email FROM account_links WHERE expires_at > NOW()) l ON l.email = a.email"
        )
        return await cur.fetchall()
