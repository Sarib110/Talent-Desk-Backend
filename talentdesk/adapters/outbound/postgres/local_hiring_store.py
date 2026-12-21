from __future__ import annotations

import json
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

from talentdesk.adapters.outbound import pii_cipher
from talentdesk.adapters.outbound.postgres import database
from talentdesk.domain import scoring
from talentdesk.domain.local_hiring import mapping
from talentdesk.domain.local_hiring.oracle import LOCK_SECONDS
from talentdesk.domain.local_hiring.sync import SYNC_FAILED, SYNC_RUNNING

"""How long one applicant stays claimed while its requests are sent: two calls of at most 55 seconds, with room.
A claim left by a stopped app ends on its own after this."""

SCHEMA_STATEMENTS: Tuple[str, ...] = (
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'local'",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS hr_advert_id BIGINT",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS hr_vacancy_id BIGINT",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS hr_synced_at TIMESTAMPTZ",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'local'",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS hr_assignment_id BIGINT",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS hr_person_id BIGINT",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS hr_vacancy_id BIGINT",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS hr_state_json JSONB NOT NULL DEFAULT '{}'::jsonb",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS hr_synced_at TIMESTAMPTZ",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_jobs_owner_hr_vacancy "
    "ON jobs (owner_user_id, hr_vacancy_id) WHERE hr_vacancy_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_applicants_job_hr_assignment "
    "ON applicants (job_id, hr_assignment_id) WHERE hr_assignment_id IS NOT NULL",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS hr_request_json JSONB NOT NULL DEFAULT '{}'::jsonb",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS hr_request_lock_until TIMESTAMPTZ",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS user_edited_at TIMESTAMPTZ",
    """
    CREATE TABLE IF NOT EXISTS oracle_requests (
        id TEXT PRIMARY KEY,
        seq BIGSERIAL,
        action_id TEXT NOT NULL,
        job_id TEXT NOT NULL,
        applicant_id TEXT NOT NULL,
        part TEXT NOT NULL,
        operation TEXT NOT NULL,
        role TEXT NOT NULL,
        reviewer_action TEXT,
        screener_id TEXT NOT NULL,
        assignment_id BIGINT,
        vacancy_id BIGINT,
        person_id BIGINT,
        proposed_status TEXT,
        record_json JSONB NOT NULL,
        outcome TEXT NOT NULL,
        call_outcome TEXT,
        message TEXT,
        error_code TEXT,
        http_status INTEGER,
        elapsed_ms INTEGER,
        reply_excerpt TEXT,
        requested_by TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        answered_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_oracle_requests_applicant ON oracle_requests (applicant_id, seq DESC)",
    """
    CREATE TABLE IF NOT EXISTS hr_syncs (
        id TEXT PRIMARY KEY,
        owner_user_id TEXT NOT NULL,
        state TEXT NOT NULL,
        scope_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        report_json JSONB,
        error TEXT,
        requested_by TEXT,
        started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        finished_at TIMESTAMPTZ
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_hr_syncs_running ON hr_syncs (owner_user_id) WHERE state = 'running'",
    "CREATE INDEX IF NOT EXISTS ix_hr_syncs_owner ON hr_syncs (owner_user_id, started_at DESC)",
    "ALTER TABLE hr_syncs ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS hr_payload_hash TEXT",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS hr_source_hash TEXT",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS hr_mapping_version INTEGER",
    "CREATE INDEX IF NOT EXISTS ix_applicants_job_sort ON applicants (job_id, sort_order, id)",
    "CREATE INDEX IF NOT EXISTS ix_applicants_job_stats_src "
    "ON applicants (job_id, ai_match_status, oracle_sync_status, source, hr_synced_at)",
    "DROP INDEX IF EXISTS ix_applicants_job_stats",
    "UPDATE applicants SET ai_match_status = 'Not evaluated', status = 'not_evaluated', "
    "ai_summary_text = replace(ai_summary_text, '0 of 0 requirements are confirmed by Oracle''s data.', "
    "'The job lists no requirements, so the AI has not evaluated this applicant.') "
    "WHERE source = 'hr' AND ai_match_status <> 'Not evaluated' "
    "AND COALESCE(requirements_json, '[]'::jsonb) = '[]'::jsonb "
    "AND COALESCE(extracted_docs_data_json::text, '') IN ('', '{}', '[]', 'null') AND user_edited_at IS NULL",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS review_stage TEXT",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS screened_by TEXT",
    "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS review_stage_version INTEGER",
    "CREATE INDEX IF NOT EXISTS ix_applicants_job_stage ON applicants (job_id, review_stage, screened_by)",
)

SYNC_STALE_MINUTES = 30
"""A sync marked running that has written no progress for this long stopped with its instance (a running sync
writes its progress after every vacancy)."""

_shared: "ContextVar[Any]" = ContextVar("hr_store_connection", default=None)


@asynccontextmanager
async def connection() -> AsyncIterator[None]:
    conn = await database.get_db_connection()
    await conn.set_autocommit(True)
    token = _shared.set(conn)
    try:
        yield
    finally:
        _shared.reset(token)
        await conn.close()


@asynccontextmanager
async def _cursor() -> AsyncIterator[Any]:
    conn = _shared.get()
    if conn is None:
        async with database.get_db_cursor() as cur:
            yield cur
        return
    async with conn.transaction():
        async with conn.cursor() as cur:
            yield cur


def _without_time(state: Any) -> Dict[str, Any]:
    return {k: v for k, v in (state or {}).items() if k != "syncedAt"}


def hr_data_changed(existing: Dict[str, Any], app: Dict[str, Any], source: Optional[str]) -> bool:
    if not source:
        return True
    if existing.get("hr_source_hash"):
        return existing["hr_source_hash"] != source
    fresh = json.loads(json.dumps(app.get("hrState") or {}, default=str))
    return _without_time(existing.get("hr_state_json")) != _without_time(fresh)


async def ensure_schema(cur: Any) -> None:
    for statement in SCHEMA_STATEMENTS:
        await cur.execute(statement)


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%b %d, %Y")


async def job_description(job_id: str) -> Optional[str]:
    async with _cursor() as cur:
        await cur.execute(
            "SELECT bilingual_meta_json->>'hrDescription' AS description FROM jobs WHERE id = %s", (job_id,)
        )
        row = await cur.fetchone()
    return (row or {}).get("description") or None


async def job_specializations(job_id: str) -> Optional[Dict[str, Any]]:
    async with _cursor() as cur:
        await cur.execute("SELECT bilingual_meta_json->'hrSpecializations' AS value FROM jobs WHERE id = %s", (job_id,))
        row = await cur.fetchone()
    value = (row or {}).get("value")
    return value if isinstance(value, dict) else None


async def save_job_specializations(job_id: str, value: Dict[str, Any]) -> None:
    async with _cursor() as cur:
        await cur.execute(
            "UPDATE jobs SET bilingual_meta_json = jsonb_set(COALESCE(bilingual_meta_json, '{}'::jsonb), "
            "'{hrSpecializations}', %s::jsonb) WHERE id = %s",
            (json.dumps(value, ensure_ascii=False), job_id),
        )


async def upsert_job(job: Dict[str, Any], owner_user_id: str) -> Tuple[Dict[str, Any], bool]:
    meta = {
        "campaignTitleAr": job.get("campaignTitleAr") or job["titleAr"],
        "companyNameAr": job.get("companyNameAr") or job["companyName"],
        "applicationPeriodAr": job.get("applicationPeriodAr") or job["applicationPeriod"],
        "requirementTagsAr": job.get("requirementTagsAr") or job.get("requirementTags") or [],
        "extractedSummaryAr": job.get("extractedSummaryAr") or job.get("extractedSummary"),
        "hrDescription": job.get("hrDescription"),
        "hrDepartment": job.get("hrDepartment"),
        "hrJobTitle": job.get("hrJobTitle"),
        "hrOpensOn": job.get("hrOpensOn"),
        "hrClosesOn": job.get("hrClosesOn"),
        "hrFacts": job.get("hrFacts"),
    }
    common = (
        job["titleAr"],
        job["titleEn"],
        job["campaignTitle"],
        job["companyName"],
        job["referenceCode"],
        job["applicationPeriod"],
        json.dumps(job.get("requirementTags") or []),
        json.dumps(job.get("requirements") or []),
        json.dumps(job.get("requiredDocuments") or []),
        job.get("extractedSummary"),
        json.dumps(meta),
        job["hrAdvertId"],
    )
    async with _cursor() as cur:
        await cur.execute(
            "SELECT id FROM jobs WHERE owner_user_id = %s AND hr_vacancy_id = %s",
            (owner_user_id, job["hrVacancyId"]),
        )
        existing = await cur.fetchone()
        if existing:
            await cur.execute(
                """
                UPDATE jobs
                SET title_ar = %s, subtitle = %s, campaign_title = %s, company_name = %s, reference_code = %s,
                    application_period = %s, requirement_tags = %s::jsonb, requirements_json = %s::jsonb,
                    required_documents_json = %s::jsonb, extracted_summary = %s,
                    -- The specializations read from the description stay: they are read again only when it changes.
                    bilingual_meta_json = %s::jsonb || COALESCE(jsonb_strip_nulls(jsonb_build_object(
                        'hrSpecializations', jobs.bilingual_meta_json->'hrSpecializations')), '{}'::jsonb),
                    source = 'hr', hr_advert_id = %s, hr_synced_at = NOW()
                WHERE id = %s
                RETURNING *
                """,
                (*common, existing["id"]),
            )
            return database._format_job(await cur.fetchone(), []), False
        await cur.execute("SELECT COALESCE(MIN(sort_order), 0) - 1 AS next_sort FROM jobs")
        row = await cur.fetchone()
        next_sort = int(row["next_sort"]) if row else 0
        await cur.execute(
            """
            INSERT INTO jobs
            (title_ar, subtitle, campaign_title, company_name, reference_code, application_period,
             requirement_tags, requirements_json, required_documents_json, extracted_summary, bilingual_meta_json,
             hr_advert_id, id, owner_user_id, status, created_at, sort_order, source, hr_vacancy_id, hr_synced_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,'hr',%s,NOW())
            RETURNING *
            """,
            (*common, f"job-{uuid4().hex[:8]}", owner_user_id, "In Progress", _today(), next_sort, job["hrVacancyId"]),
        )
        return database._format_job(await cur.fetchone(), []), True


_ORACLE_FIELDS_SQL = """
    name = %(name)s, civil_id = %(civil_id)s, specialization = %(specialization)s, institution = %(institution)s,
    gpa = %(gpa)s, left_form_json = %(left_form)s::jsonb, right_form_json = %(right_form)s::jsonb,
    civil_id_index = %(civil_id_index)s, pii_sealed = %(pii_sealed)s,
    hr_person_id = %(hr_person_id)s, hr_vacancy_id = %(hr_vacancy_id)s, hr_state_json = %(hr_state)s::jsonb,
    hr_synced_at = NOW(), hr_source_hash = %(source_hash)s, hr_mapping_version = %(mapping_version)s
"""

_BADGE_SQL = "oracle_sync_status = %(oracle_sync_status)s, oracle_sync_time = %(oracle_sync_time)s"

_CHECK_FIELDS_SQL = """
    attachment_slots = %(slots)s::jsonb, attached_count = %(attached_count)s, total_attachments = %(total_attachments)s,
    intact_count = %(intact_count)s, review_count = %(review_count)s, missing_count = %(missing_count)s,
    ai_match_percent = %(ai_match_percent)s, ai_summary_text = %(ai_summary_text)s,
    requirements_json = %(requirements)s::jsonb, attachments_json = %(attachments)s::jsonb,
    extra_attachments_json = %(extra_attachments)s::jsonb, ai_provenance_json = %(ai_provenance)s::jsonb
"""

_DECISION_FIELDS_SQL = "ai_match_status = %(ai_match_status)s, status = %(status)s"

_STAGE_SQL = (
    "review_stage = %(review_stage)s, screened_by = %(screened_by)s, review_stage_version = %(review_stage_version)s"
)


def stage_params(app: Dict[str, Any]) -> Dict[str, Any]:
    stage, screened_by = mapping.stage_columns(app)
    return {"review_stage": stage, "screened_by": screened_by, "review_stage_version": mapping.STAGE_VERSION}


def sync_fields(checked: bool, request: Dict[str, Any], hr_state: Dict[str, Any]) -> List[str]:
    fields = [_ORACLE_FIELDS_SQL, _STAGE_SQL]
    base = (request or {}).get("oracleBase")
    if not (base and base == mapping.oracle_fingerprint(hr_state)):
        fields.append(_BADGE_SQL)
    if not checked:
        fields.append(_CHECK_FIELDS_SQL)
        if not (request or {}).get("decision"):
            fields.append(_DECISION_FIELDS_SQL)
    return fields


def _params(job_id: str, app: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "job_id": job_id,
        "name": app["name"],
        "civil_id": pii_cipher.seal(app["civilId"]),
        "civil_id_index": pii_cipher.index(app["civilId"]),
        "pii_sealed": pii_cipher.enabled(),
        "specialization": app["specialization"],
        "institution": app["institution"],
        "gpa": app["gpa"],
        "applied_at": app["appliedAt"] or _today(),
        "oracle_sync_status": app["oracleSyncStatus"],
        "oracle_sync_time": app["oracleSyncTime"],
        "slots": json.dumps(app["attachmentSlots"]),
        "attached_count": app["attachedCount"],
        "total_attachments": app["totalAttachments"],
        "intact_count": app["intactCount"],
        "review_count": app["reviewCount"],
        "missing_count": app["missingCount"],
        "ai_match_percent": app["aiMatchPercent"],
        "ai_match_status": app["aiMatchStatus"],
        "status": app["status"],
        "ai_summary_text": app["aiSummaryText"],
        "requirements": json.dumps(app["requirements"]),
        "attachments": json.dumps(app["attachments"]),
        "extra_attachments": json.dumps(app["extraAttachments"]),
        "ai_provenance": json.dumps(scoring.provenance(scoring.ORACLE_RULES)),
        "left_form": json.dumps(pii_cipher.seal_json(app["leftFormFields"])),
        "right_form": json.dumps(pii_cipher.seal_json(app["rightFormFields"])),
        "hr_assignment_id": app["hrAssignmentId"],
        "hr_person_id": app["hrPersonId"],
        "hr_vacancy_id": app["hrVacancyId"],
        "hr_state": json.dumps(app["hrState"]),
        "synced_at": str((app.get("hrState") or {}).get("syncedAt") or ""),
        "mapping_version": mapping.APPLICANT_MAPPING_VERSION,
    }


async def upsert_applicant(
    job_id: str, app: Dict[str, Any], source_hash: Optional[str] = None
) -> Tuple[Dict[str, Any], str]:
    params = _params(job_id, app)
    params["source_hash"] = source_hash
    async with _cursor() as cur:
        await cur.execute(
            "SELECT id, extracted_docs_data_json, hr_request_json, user_edited_at, hr_source_hash, "
            "hr_mapping_version, hr_state_json, attachments_json, extra_attachments_json, oracle_sync_status, "
            "COALESCE(hr_request_lock_until > NOW(), FALSE) AS sending FROM applicants "
            "WHERE job_id = %s AND hr_assignment_id = %s FOR UPDATE",
            (job_id, app["hrAssignmentId"]),
        )
        existing = await cur.fetchone()
        if existing:
            params["id"] = existing["id"]
            if existing.get("sending"):
                await cur.execute("SELECT * FROM applicants WHERE id = %(id)s", params)
                return database._format_applicant(await cur.fetchone()), "kept_checks"
            new_data = hr_data_changed(existing, app, source_hash)
            mapped = (existing.get("hr_mapping_version") or 1) >= mapping.APPLICANT_MAPPING_VERSION
            if not new_data and mapped:
                await cur.execute(
                    "UPDATE applicants SET hr_synced_at = NOW(), hr_source_hash = %(source_hash)s, "
                    "hr_state_json = jsonb_set(hr_state_json, '{syncedAt}', to_jsonb(%(synced_at)s::text)) "
                    "WHERE id = %(id)s RETURNING id, attachments_json, extra_attachments_json",
                    params,
                )
                row = await cur.fetchone()
                return {
                    "id": row["id"],
                    "attachments": row.get("attachments_json") or [],
                    "extraAttachments": row.get("extra_attachments_json") or [],
                }, "unchanged"
            checked = bool(existing.get("extracted_docs_data_json")) or existing.get("user_edited_at") is not None
            if not checked:
                _carry_received(params, app, existing)
            request = existing.get("hr_request_json") or {}
            base = request.get("oracleBase")
            ours = bool(base) and base == mapping.oracle_fingerprint(app["hrState"])
            params.update(
                stage_params(
                    {
                        "source": "hr",
                        "hrState": app["hrState"],
                        "hrRequest": request,
                        "oracleSyncStatus": existing.get("oracle_sync_status") if ours else app["oracleSyncStatus"],
                    }
                )
            )
            fields = ", ".join(sync_fields(checked, request, app["hrState"]))
            await cur.execute(f"UPDATE applicants SET {fields} WHERE id = %(id)s RETURNING *", params)
            outcome = "remapped" if not new_data else "kept_checks" if checked else "updated"
            return database._format_applicant(await cur.fetchone()), outcome
        await cur.execute(
            "SELECT COALESCE(MIN(sort_order), 0) - 1 AS next_sort FROM applicants WHERE job_id = %s", (job_id,)
        )
        row = await cur.fetchone()
        params["sort_order"] = int(row["next_sort"]) if row else 0
        params["id"] = f"app-{uuid4().hex[:8]}"
        params.update(
            stage_params(
                {
                    "source": "hr",
                    "hrState": app["hrState"],
                    "hrRequest": {},
                    "oracleSyncStatus": app["oracleSyncStatus"],
                }
            )
        )
        await cur.execute(
            """
            INSERT INTO applicants
            (id, job_id, name, civil_id, specialization, institution, gpa, applied_at,
             oracle_sync_status, oracle_sync_time, attachment_slots, attached_count, total_attachments,
             ai_match_percent, ai_match_status, status, intact_count, review_count, missing_count,
             ai_summary_key, ai_summary_text, requirements_json, attachments_json,
             left_form_json, right_form_json, extracted_docs_data_json, extra_attachments_json, sort_order,
             source, hr_assignment_id, hr_person_id, hr_vacancy_id, hr_state_json, hr_synced_at,
             hr_source_hash, hr_mapping_version, review_stage, screened_by, review_stage_version,
             ai_provenance_json, civil_id_index, pii_sealed)
            VALUES
            (%(id)s, %(job_id)s, %(name)s, %(civil_id)s, %(specialization)s, %(institution)s, %(gpa)s, %(applied_at)s,
             %(oracle_sync_status)s, %(oracle_sync_time)s, %(slots)s::jsonb, %(attached_count)s, %(total_attachments)s,
             %(ai_match_percent)s, %(ai_match_status)s, %(status)s, %(intact_count)s, %(review_count)s,
             %(missing_count)s, '', %(ai_summary_text)s, %(requirements)s::jsonb, %(attachments)s::jsonb,
             %(left_form)s::jsonb, %(right_form)s::jsonb, '{}'::jsonb, %(extra_attachments)s::jsonb, %(sort_order)s,
             'hr', %(hr_assignment_id)s, %(hr_person_id)s, %(hr_vacancy_id)s, %(hr_state)s::jsonb, NOW(),
             %(source_hash)s, %(mapping_version)s, %(review_stage)s, %(screened_by)s, %(review_stage_version)s,
             %(ai_provenance)s::jsonb, %(civil_id_index)s, %(pii_sealed)s)
            RETURNING *
            """,
            params,
        )
        return database._format_applicant(await cur.fetchone()), "created"


async def save_attachments(
    job_id: str,
    applicant_id: str,
    attachments: List[Dict[str, Any]],
    extra_attachments: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    async with _cursor() as cur:
        await cur.execute(
            "SELECT attachments_json, extra_attachments_json FROM applicants WHERE job_id = %s AND id = %s FOR UPDATE",
            (job_id, applicant_id),
        )
        current = await cur.fetchone()
        if not current:
            return None
        attachments = merge_received(current.get("attachments_json") or [], attachments)
        extra_attachments = merge_received(current.get("extra_attachments_json") or [], extra_attachments)
        counts = slot_counts(attachments)
        await cur.execute(
            """
            UPDATE applicants
            SET attachments_json = %s::jsonb, extra_attachments_json = %s::jsonb, attachment_slots = %s::jsonb,
                attached_count = %s, intact_count = %s, review_count = %s, missing_count = %s
            WHERE job_id = %s AND id = %s
            RETURNING *
            """,
            (
                json.dumps(attachments),
                json.dumps(extra_attachments),
                counts["slots"],
                counts["attached_count"],
                counts["intact_count"],
                counts["review_count"],
                counts["missing_count"],
                job_id,
                applicant_id,
            ),
        )
        row = await cur.fetchone()
        return database._format_applicant(row) if row else None


def slot_counts(attachments: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    intact = sum(1 for a in attachments if a.get("status") == "Intact")
    review = sum(1 for a in attachments if a.get("status") == "Needs review")
    missing = sum(1 for a in attachments if a.get("status") == "Missing")
    slots = [
        "ok" if a.get("status") == "Intact" else ("warn" if a.get("status") == "Needs review" else "missing")
        for a in attachments
    ]
    return {
        "slots": json.dumps(slots),
        "attached_count": intact + review,
        "intact_count": intact,
        "review_count": review,
        "missing_count": missing,
    }


_FILE_KEYS = ("fileUri", "fileName", "mimeType", "status", "severity", "aiNote", "oracleFile")


def keep_received(
    synced: Sequence[Dict[str, Any]], current: Sequence[Dict[str, Any]], *, keep_unlisted: bool
) -> Tuple[List[Dict[str, Any]], bool]:
    held = {str(r["id"]): r for r in current or [] if isinstance(r, dict) and r.get("id") and r.get("fileUri")}
    kept = False
    out: List[Dict[str, Any]] = []
    for row in synced or []:
        had = held.pop(str(row.get("id")), None) if isinstance(row, dict) and row.get("id") else None
        if had and not row.get("fileUri"):
            row = {**row, **{k: had[k] for k in _FILE_KEYS if k in had}}
            kept = True
        out.append(row)
    if keep_unlisted and held:
        out.extend(held.values())
        kept = True
    return out, kept


def _carry_received(params: Dict[str, Any], app: Dict[str, Any], existing: Dict[str, Any]) -> None:
    attachments, kept_slots = keep_received(
        app["attachments"], existing.get("attachments_json") or [], keep_unlisted=False
    )
    extras, kept_extras = keep_received(
        app["extraAttachments"], existing.get("extra_attachments_json") or [], keep_unlisted=True
    )
    if not (kept_slots or kept_extras):
        return
    params["attachments"] = json.dumps(attachments)
    params["extra_attachments"] = json.dumps(extras)
    if kept_slots:
        params.update(slot_counts(attachments))


def merge_received(current: List[Dict[str, Any]], synced: List[Dict[str, Any]]) -> List[Dict[str, Any]]:

    def key(row: Dict[str, Any], index: int) -> str:
        return str(row.get("id") or f"#{index}")

    received = {key(r, i): r for i, r in enumerate(synced) if isinstance(r, dict)}
    merged: List[Dict[str, Any]] = []
    for i, row in enumerate(current):
        new = received.pop(key(row, i), None)
        took = new is not None and new.get("oracleFile") and new.get("fileUri") and not row.get("fileUri")
        merged.append(new if took else row)
    merged.extend(received.values())
    return merged


async def hr_assignment_ids(job_id: str) -> List[int]:
    async with _cursor() as cur:
        await cur.execute(
            "SELECT hr_assignment_id FROM applicants WHERE job_id = %s AND hr_assignment_id IS NOT NULL",
            (job_id,),
        )
        return sorted({int(r["hr_assignment_id"]) for r in await cur.fetchall()})


def _sync_run(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    finished = row.get("finished_at")
    return {
        "id": row["id"],
        "state": row["state"],
        "scope": row.get("scope_json") or {},
        "report": row.get("report_json"),
        "error": row.get("error"),
        "startedAt": row["started_at"].isoformat() if row.get("started_at") else None,
        "finishedAt": finished.isoformat() if finished else None,
    }


_STALE_SYNCS_SQL = f"""
    UPDATE hr_syncs
    SET state = '{SYNC_FAILED}', finished_at = NOW(), error = 'The sync stopped before it finished; start it again'
    WHERE owner_user_id = %s AND state = '{SYNC_RUNNING}'
      AND COALESCE(heartbeat_at, started_at) < NOW() - INTERVAL '{SYNC_STALE_MINUTES} minutes'
"""


async def start_sync_run(
    owner_user_id: str, scope: Dict[str, Any], requested_by: Optional[str]
) -> Tuple[Dict[str, Any], bool]:
    async with database.get_db_cursor() as cur:
        await cur.execute(_STALE_SYNCS_SQL, (owner_user_id,))
        await cur.execute(
            f"""
            INSERT INTO hr_syncs (id, owner_user_id, state, scope_json, requested_by)
            VALUES (%s, %s, '{SYNC_RUNNING}', %s::jsonb, %s)
            ON CONFLICT (owner_user_id) WHERE state = '{SYNC_RUNNING}' DO NOTHING
            RETURNING *
            """,
            (f"sync-{uuid4().hex[:12]}", owner_user_id, json.dumps(scope), requested_by),
        )
        row = await cur.fetchone()
        if row:
            return _sync_run(row), True  # type: ignore[return-value]
        await cur.execute(
            f"SELECT * FROM hr_syncs WHERE owner_user_id = %s AND state = '{SYNC_RUNNING}'", (owner_user_id,)
        )
        return _sync_run(await cur.fetchone()) or {}, False


async def finish_sync_run(
    run_id: str, state: str, *, report: Optional[Dict[str, Any]] = None, error: Optional[str] = None
) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "UPDATE hr_syncs SET state = %s, report_json = %s::jsonb, error = %s, finished_at = NOW() WHERE id = %s",
            (state, json.dumps(report) if report is not None else None, error, run_id),
        )


async def sync_progress(run_id: str, report: Dict[str, Any]) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            f"UPDATE hr_syncs SET report_json = %s::jsonb, heartbeat_at = NOW() "
            f"WHERE id = %s AND state = '{SYNC_RUNNING}'",
            (json.dumps(report), run_id),
        )


async def latest_sync_run(owner_user_id: str) -> Optional[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(_STALE_SYNCS_SQL, (owner_user_id,))
        await cur.execute(
            "SELECT * FROM hr_syncs WHERE owner_user_id = %s ORDER BY started_at DESC LIMIT 1",
            (owner_user_id,),
        )
        return _sync_run(await cur.fetchone())


async def get_applicant(job_id: str, applicant_id: str, owner_user_id: str) -> Optional[Dict[str, Any]]:
    return await database.get_applicant(job_id, applicant_id, owner_user_id=owner_user_id)


async def claim_applicant(job_id: str, applicant_id: str) -> bool:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            UPDATE applicants SET hr_request_lock_until = NOW() + make_interval(secs => %s)
            WHERE job_id = %s AND id = %s AND (hr_request_lock_until IS NULL OR hr_request_lock_until < NOW())
            RETURNING id
            """,
            (LOCK_SECONDS, job_id, applicant_id),
        )
        return await cur.fetchone() is not None


async def release_applicant(job_id: str, applicant_id: str) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "UPDATE applicants SET hr_request_lock_until = NULL WHERE job_id = %s AND id = %s",
            (job_id, applicant_id),
        )


async def request_history(applicant_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            "SELECT * FROM oracle_requests WHERE applicant_id = %s ORDER BY seq DESC LIMIT %s",
            (applicant_id, limit),
        )
        return [dict(row) for row in await cur.fetchall()]


async def record_sending(
    *,
    action_id: str,
    job_id: str,
    applicant_id: str,
    part: str,
    operation: str,
    role: str,
    reviewer_action: Optional[str],
    screener_id: str,
    assignment_id: int,
    vacancy_id: int,
    person_id: int,
    proposed_status: Optional[str],
    record: Dict[str, Any],
    requested_by: Optional[str],
) -> str:
    request_id = f"orq-{uuid4().hex[:12]}"
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            INSERT INTO oracle_requests
            (id, action_id, job_id, applicant_id, part, operation, role, reviewer_action, screener_id,
             assignment_id, vacancy_id, person_id, proposed_status, record_json, outcome, requested_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, 'sending', %s)
            """,
            (
                request_id,
                action_id,
                job_id,
                applicant_id,
                part,
                operation,
                role,
                reviewer_action,
                screener_id,
                assignment_id,
                vacancy_id,
                person_id,
                proposed_status,
                json.dumps(record),
                requested_by,
            ),
        )
    return request_id


async def record_answer(
    request_id: str,
    *,
    outcome: str,
    call_outcome: Optional[str] = None,
    message: Optional[str] = None,
    error_code: Optional[str] = None,
    http_status: Optional[int] = None,
    elapsed_ms: Optional[int] = None,
    reply_excerpt: Optional[str] = None,
) -> None:
    async with database.get_db_cursor() as cur:
        await cur.execute(
            """
            UPDATE oracle_requests
            SET outcome = %s, call_outcome = %s, message = %s, error_code = %s, http_status = %s, elapsed_ms = %s,
                reply_excerpt = %s, answered_at = NOW()
            WHERE id = %s
            """,
            (outcome, call_outcome, message, error_code, http_status, elapsed_ms, reply_excerpt, request_id),
        )


async def save_request_state(
    job_id: str,
    applicant_id: str,
    *,
    badge: Optional[str],
    time_label: Optional[str],
    state: Dict[str, Any],
    status_fields: Optional[Tuple[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    sets = ["hr_request_json = %(state)s::jsonb"]
    params: Dict[str, Any] = {"state": json.dumps(state), "job_id": job_id, "id": applicant_id}
    if badge:
        sets.append("oracle_sync_status = %(badge)s, oracle_sync_time = %(time_label)s")
        params.update(badge=badge, time_label=time_label or "")
    if status_fields:
        sets.append("status = %(status)s, ai_match_status = %(ai_match_status)s")
        params.update(status=status_fields[0], ai_match_status=status_fields[1])
    async with database.get_db_cursor() as cur:
        await cur.execute(
            f"UPDATE applicants SET {', '.join(sets)} WHERE job_id = %(job_id)s AND id = %(id)s RETURNING *",
            params,
        )
        row = await cur.fetchone()
        if not row:
            return None
        return await _store_stage(cur, row)


async def _store_stage(cur: Any, row: Dict[str, Any]) -> Dict[str, Any]:
    app = database._format_applicant(row)
    stage = stage_params(app)
    if (row.get("review_stage"), row.get("screened_by"), row.get("review_stage_version")) != (
        stage["review_stage"],
        stage["screened_by"],
        stage["review_stage_version"],
    ):
        await cur.execute(
            f"UPDATE applicants SET {_STAGE_SQL} WHERE id = %(id)s RETURNING *", {**stage, "id": row["id"]}
        )
        app = database._format_applicant(await cur.fetchone())
    return app


_BACKFILL_SQL = """
    SELECT id, source, oracle_sync_status,
           jsonb_build_object(
               'applicantStatus', hr_state_json -> 'applicantStatus',
               'workflow', hr_state_json -> 'workflow',
               'gpaWorkflow', hr_state_json -> 'gpaWorkflow'
           ) AS hr_state,
           hr_request_json AS hr_request
    FROM applicants
    WHERE source = 'hr' AND review_stage_version IS DISTINCT FROM %s
"""


async def backfill_review_stages() -> int:
    async with database.get_db_cursor() as cur:
        await cur.execute("SELECT pg_advisory_xact_lock(hashtext('talentdesk.review_stages'))")
        await cur.execute(_BACKFILL_SQL, (mapping.STAGE_VERSION,))
        groups: Dict[Tuple[Optional[str], Optional[str]], List[str]] = {}
        for r in await cur.fetchall():
            app = {
                "source": r["source"],
                "oracleSyncStatus": r["oracle_sync_status"],
                "hrState": r["hr_state"] or {},
                "hrRequest": r["hr_request"] or {},
            }
            groups.setdefault(mapping.stage_columns(app), []).append(r["id"])
        for (stage, screened_by), ids in groups.items():
            await cur.execute(
                "UPDATE applicants SET review_stage = %s, screened_by = %s, review_stage_version = %s "
                "WHERE id = ANY(%s)",
                (stage, screened_by, mapping.STAGE_VERSION, ids),
            )
        return sum(len(ids) for ids in groups.values())
