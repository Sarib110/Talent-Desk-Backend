from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Tuple

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from talentdesk.adapters.outbound.postgres import database
from talentdesk.adapters.outbound.postgres.connection import get_base_connection
from talentdesk.config import OWNER_ID

JSON_COLUMNS = frozenset(
    {
        "requirements_json",
        "attachments_json",
        "extra_attachments_json",
        "left_form_json",
        "right_form_json",
        "attachment_slots",
    }
)


def _connect() -> Any:
    conn = get_base_connection()
    conn.row_factory = dict_row
    return conn


def load_applicant(applicant_id: str) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT a.* FROM cv_rec_applicants a JOIN cv_rec_jobs j ON j.id = a.job_id "
            "WHERE a.id = %s AND j.owner_user_id = %s",
            (applicant_id, OWNER_ID),
        ).fetchone()
        if row is None:
            return None
        job = conn.execute("SELECT * FROM cv_rec_jobs WHERE id = %s", (row["job_id"],)).fetchone()
    return database._format_job(job, []), database._format_applicant(row)


def update_applicant(applicant_id: str, change: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]) -> bool:
    with _connect() as conn:
        with conn.transaction():
            row = conn.execute(
                "SELECT a.* FROM cv_rec_applicants a JOIN cv_rec_jobs j ON j.id = a.job_id "
                "WHERE a.id = %s AND j.owner_user_id = %s FOR UPDATE OF a",
                (applicant_id, OWNER_ID),
            ).fetchone()
            if row is None:
                return False
            columns = change(database._format_applicant(row))
            if columns:
                columns = dict(columns, user_edited_at=datetime.now(timezone.utc))
                sets = ", ".join(f"{name} = %({name})s" for name in columns)
                params = {name: Jsonb(value) if name in JSON_COLUMNS else value for name, value in columns.items()}
                conn.execute(
                    f"UPDATE cv_rec_applicants SET {sets} WHERE id = %(applicant_id)s",
                    {**params, "applicant_id": applicant_id},
                )
    return True
