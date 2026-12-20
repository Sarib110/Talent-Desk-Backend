import json
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from talentdesk.adapters.outbound.postgres import database

_MAYBE_APPROVED_SQL = """
    SELECT a.id, a.source, a.oracle_sync_status,
           jsonb_build_object(
               'applicantStatus', a.koc_state_json -> 'applicantStatus',
               'lastUpdateDate', a.koc_state_json -> 'lastUpdateDate',
               'workflow', a.koc_state_json -> 'workflow',
               'gpaWorkflow', a.koc_state_json -> 'gpaWorkflow'
           ) AS koc_state,
           a.koc_request_json AS koc_request
    FROM cv_rec_applicants a JOIN cv_rec_jobs j ON j.id = a.job_id
    WHERE j.owner_user_id = %s AND (
        (a.source = 'koc' AND (
            a.koc_request_json <> '{}'::jsonb
            OR LOWER(a.koc_state_json ->> 'applicantStatus') = ANY(%s)))
        OR (COALESCE(a.source, 'local') <> 'koc' AND a.oracle_sync_status IN ('Synced', 'Approved'))
    )
"""

_APPLICANTS_SQL = """
    SELECT a.*, j.campaign_title AS job_title, j.subtitle AS job_subtitle, j.company_name AS job_company,
           j.reference_code AS job_reference, j.bilingual_meta_json ->> 'kocDepartment' AS job_department
    FROM cv_rec_applicants a JOIN cv_rec_jobs j ON j.id = a.job_id
    WHERE j.owner_user_id = %s AND a.id = ANY(%s)
"""

_CANDIDATE_SQL = """
    SELECT c.*, a.attachments_json AS app_attachments, a.source AS app_source,
           a.koc_state_json ->> 'applicantStatus' AS app_oracle_status,
           j.bilingual_meta_json ->> 'kocDepartment' AS job_department
    FROM cv_rec_onboarding_candidates c LEFT JOIN cv_rec_applicants a ON a.id = c.applicant_id
    LEFT JOIN cv_rec_jobs j ON j.id = c.job_id
    WHERE c.owner_user_id = %s AND NOT c.dismissed
"""

_BRIEF_SQL = """
    SELECT c.id, c.name_en, c.name_ar, c.position, c.department, c.oracle_id, c.hired_at, c.start_date, c.pushed_at,
           c.status, c.documents_json, c.job_id, c.applicant_id, c.sort_order,
           a.source AS app_source, a.koc_state_json ->> 'applicantStatus' AS app_oracle_status,
           (SELECT jsonb_agg(jsonb_build_object(
                       'id', e -> 'id', 'docType', e -> 'docType', 'required', e -> 'required',
                       'extraFileOf', e -> 'extraFileOf', 'fileUri', e -> 'fileUri'))
              FROM jsonb_array_elements(
                  CASE WHEN jsonb_typeof(a.attachments_json) = 'array' THEN a.attachments_json ELSE '[]'::jsonb END
              ) e) AS app_attachments,
           j.bilingual_meta_json ->> 'kocDepartment' AS job_department
    FROM cv_rec_onboarding_candidates c LEFT JOIN cv_rec_applicants a ON a.id = c.applicant_id
    LEFT JOIN cv_rec_jobs j ON j.id = c.job_id
    WHERE c.owner_user_id = %s AND NOT c.dismissed
"""


async def approval_rows(owner_user_id: str, approved_statuses: Iterable[str]) -> List[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(_MAYBE_APPROVED_SQL, (owner_user_id, [s.lower() for s in approved_statuses]))
        return await cur.fetchall()


async def candidate_rows(owner_user_id: str) -> List[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "SELECT id, applicant_id, documents_json, dismissed FROM cv_rec_onboarding_candidates WHERE owner_user_id = %s",
            (owner_user_id,),
        )
        return await cur.fetchall()


async def delete_candidates(candidate_ids: Sequence[str]) -> None:
    if not candidate_ids:
        return
    async with database.get_db_cursor() as cur:
        await cur.execute("DELETE FROM cv_rec_onboarding_candidates WHERE id = ANY(%s)", (list(candidate_ids),))


async def applicants(owner_user_id: str, applicant_ids: Sequence[str]) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(_APPLICANTS_SQL, (owner_user_id, list(applicant_ids)))
        return [(row, database._format_applicant(row)) for row in await cur.fetchall()]


async def add_candidates(candidates: Sequence[Dict[str, Any]]) -> None:
    async with database.get_db_cursor() as cur:
        for c in candidates:
            await cur.execute(
                """
                INSERT INTO cv_rec_onboarding_candidates
                    (id, owner_user_id, name_en, name_ar, position, department, oracle_id, hired_at, start_date,
                     pushed_at, status, oracle_fields_json, documents_json, sort_order, applicant_id, job_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, '', NULL, 'In Progress', %s::jsonb, '[]'::jsonb, %s, %s, %s)
                ON CONFLICT (id) DO NOTHING
                """,
                (
                    c["id"],
                    c["owner_user_id"],
                    c["name_en"],
                    c["name_ar"],
                    c["position"],
                    c["department"],
                    c["oracle_id"],
                    c["hired_at"],
                    json.dumps(c["oracle_fields"]),
                    c["sort_order"],
                    c["applicant_id"],
                    c["job_id"],
                ),
            )


async def list_candidates(owner_user_id: str, brief: bool) -> List[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            (_BRIEF_SQL if brief else _CANDIDATE_SQL) + " ORDER BY c.sort_order ASC, c.id ASC", (owner_user_id,)
        )
        return await cur.fetchall()


async def candidate(candidate_id: str, owner_user_id: str) -> Optional[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(_CANDIDATE_SQL + " AND c.id = %s", (owner_user_id, candidate_id))
        return await cur.fetchone()


async def set_start_date(candidate_id: str, owner_user_id: str, value: str) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "UPDATE cv_rec_onboarding_candidates SET start_date = %s WHERE id = %s AND owner_user_id = %s",
            (value, candidate_id, owner_user_id),
        )


async def merge_readings(candidate_id: str, owner_user_id: str, fresh: Dict[str, Dict[str, Any]]) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "SELECT documents_json FROM cv_rec_onboarding_candidates WHERE id = %s AND owner_user_id = %s FOR UPDATE",
            (candidate_id, owner_user_id),
        )
        row = await cur.fetchone()
        if not row:
            return
        readings = [r for r in row["documents_json"] or [] if r.get("id") not in fresh] + list(fresh.values())
        await cur.execute(
            "UPDATE cv_rec_onboarding_candidates SET documents_json = %s::jsonb WHERE id = %s",
            (json.dumps(readings), candidate_id),
        )


async def save_documents(
    candidate_id: str, readings: List[Dict[str, Any]], oracle_fields: Optional[List[Dict[str, Any]]] = None
) -> None:
    async with database.get_db_cursor() as cur:
        if oracle_fields is None:
            await cur.execute(
                "UPDATE cv_rec_onboarding_candidates SET documents_json = %s::jsonb WHERE id = %s",
                (json.dumps(readings), candidate_id),
            )
        else:
            await cur.execute(
                "UPDATE cv_rec_onboarding_candidates SET documents_json = %s::jsonb, oracle_fields_json = %s::jsonb "
                "WHERE id = %s",
                (json.dumps(readings), json.dumps(oracle_fields), candidate_id),
            )
