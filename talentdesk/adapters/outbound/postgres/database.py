from __future__ import annotations

import json
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, Iterable, List, Optional, Tuple
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from talentdesk.adapters.outbound import pii_cipher
from talentdesk.config import COMPANY_NAME, OWNER_ID
from talentdesk.domain.local_hiring.filters import MATCH_FILTERS, SEARCH_MAX_LENGTH, STAGE_FILTERS
from talentdesk.domain.local_hiring.team import sees_candidate

_KUWAIT = timezone(timedelta(hours=3), "Asia/Kuwait")
logger = logging.getLogger("talentdesk.adapters.outbound.postgres.database")

_SEED_PATH = Path(__file__).resolve().parent / "seed_data.json"


def get_database_url() -> str:
    return (
        os.getenv("DATABASE_URL")
        or os.getenv("LOCAL_DATABASE_URL")
        or "postgresql://postgres:password@localhost:5432/talentdesk"
    )


async def get_db_connection() -> psycopg.AsyncConnection[dict_row]:
    return await psycopg.AsyncConnection.connect(get_database_url(), row_factory=dict_row)


@asynccontextmanager
async def get_db_cursor() -> AsyncGenerator[psycopg.AsyncCursor[dict_row], None]:
    conn = await get_db_connection()
    try:
        async with conn.cursor() as cur:
            yield cur
        await conn.commit()
    except Exception:
        await conn.rollback()
        raise
    finally:
        await conn.close()


def _default_cv_sections(cv: Dict[str, Any]) -> List[Dict[str, Any]]:
    name = cv.get("candidate", "Candidate")
    email_slug = "".join(ch for ch in name.lower().replace(" ", ".") if ch.isalpha() or ch == ".")
    title = cv.get("title", "Specialist")
    exp_years = cv.get("experienceYears", cv.get("experience_years", 5))
    skills = cv.get("skills", "")
    is_needs_review = cv.get("status") == "Needs Review"

    return [
        {
            "id": "personal",
            "titleKey": "cvReview.sections.personal",
            "page_number": 1,
            "bounding_boxes": [],
            "fields": [
                {
                    "key": "fullName",
                    "labelKey": "cvReview.fields.fullName",
                    "value": name,
                    "status": "ok",
                    "bounding_boxes": [],
                },
                {
                    "key": "email",
                    "labelKey": "cvReview.fields.email",
                    "value": f"{email_slug}@mail.com",
                    "status": "ok",
                    "bounding_boxes": [],
                },
                {
                    "key": "phone",
                    "labelKey": "cvReview.fields.phone",
                    "value": "+965 9876 5432",
                    "status": "ok",
                    "bounding_boxes": [],
                },
                {
                    "key": "location",
                    "labelKey": "cvReview.fields.location",
                    "value": "Kuwait City, Kuwait",
                    "status": "ok",
                    "bounding_boxes": [],
                },
                {
                    "key": "nationality",
                    "labelKey": "cvReview.fields.nationality",
                    "value": "" if is_needs_review else "Kuwaiti",
                    "status": "missing" if is_needs_review else "ok",
                    "bounding_boxes": [],
                },
            ],
        },
        {
            "id": "experience",
            "titleKey": "cvReview.sections.experience",
            "page_number": 1,
            "bounding_boxes": [],
            "fields": [
                {
                    "key": "currentRole",
                    "labelKey": "cvReview.fields.currentRole",
                    "value": " · ".join(part for part in (title, COMPANY_NAME) if part),
                    "status": "ok",
                    "bounding_boxes": [],
                },
                {
                    "key": "dates",
                    "labelKey": "cvReview.fields.dates",
                    "value": "Mar 2021 – Present",
                    "status": "ok",
                    "bounding_boxes": [],
                },
                {
                    "key": "totalExperience",
                    "labelKey": "cvReview.fields.totalExperience",
                    "value": f"{exp_years} years",
                    "status": "ok",
                    "bounding_boxes": [],
                },
            ],
        },
        {
            "id": "education",
            "titleKey": "cvReview.sections.education",
            "page_number": 1,
            "bounding_boxes": [],
            "fields": [
                {
                    "key": "degree",
                    "labelKey": "cvReview.fields.degree",
                    "value": "B.Sc. / Technical Diploma",
                    "status": "ok",
                    "bounding_boxes": [],
                },
                {
                    "key": "university",
                    "labelKey": "cvReview.fields.university",
                    "value": "Kuwait University",
                    "status": "ok",
                    "bounding_boxes": [],
                },
                {
                    "key": "graduationYear",
                    "labelKey": "cvReview.fields.graduationYear",
                    "value": "" if is_needs_review else "2020",
                    "status": "missing" if is_needs_review else "ok",
                    "bounding_boxes": [],
                },
            ],
        },
        {
            "id": "skills",
            "titleKey": "cvReview.sections.skillsLanguages",
            "page_number": 1,
            "bounding_boxes": [],
            "fields": [
                {
                    "key": "skills",
                    "labelKey": "cvReview.fields.skills",
                    "value": skills,
                    "status": "ok",
                    "bounding_boxes": [],
                },
                {
                    "key": "languages",
                    "labelKey": "cvReview.fields.languages",
                    "value": "Arabic (Native), English (Fluent)",
                    "status": "ok",
                    "bounding_boxes": [],
                },
            ],
        },
    ]


def _build_onboarding_docs(c: Dict[str, Any]) -> List[Dict[str, Any]]:
    uploaded = set(c.get("uploadedDocIds") or [])
    passport_doc_expiry = c.get("passportDocExpiry")
    passport_oracle_expiry = c.get("passportExpiry")

    def _doc(doc_id: str, title_key: str, file_name: str, fields: List[Dict[str, Any]]) -> Dict[str, Any]:
        return {
            "id": doc_id,
            "titleKey": title_key,
            "fileName": file_name,
            "state": "completed" if doc_id in uploaded else "pending",
            "extractedFields": fields,
        }

    return [
        _doc(
            "civil-id",
            "onboardingDetail.docs.civilId",
            "civil_id.pdf",
            [
                {"labelKey": "onboardingDetail.fields.civilId", "value": c.get("civilId", "")},
                {"labelKey": "onboardingDetail.fields.nameAr", "value": c.get("nameAr", "")},
                {"labelKey": "onboardingDetail.fields.dob", "value": c.get("dob", "")},
                {"labelKey": "onboardingDetail.fields.nationality", "value": "Kuwaiti"},
                {"labelKey": "onboardingDetail.fields.civilExpiry", "value": c.get("civilExpiry", "")},
            ],
        ),
        _doc(
            "passport",
            "onboardingDetail.docs.passport",
            "passport.pdf",
            [
                {"labelKey": "onboardingDetail.fields.nameEn", "value": c.get("nameUpper", "")},
                {"labelKey": "onboardingDetail.fields.passportNo", "value": c.get("passportNo", "")},
                {
                    "labelKey": "onboardingDetail.fields.passportExpiry",
                    "value": passport_doc_expiry or passport_oracle_expiry,
                    **(
                        {
                            "discrepancy": {
                                "oracleValue": passport_oracle_expiry,
                                "documentValue": passport_doc_expiry,
                                "resolved": False,
                            }
                        }
                        if passport_doc_expiry
                        else {}
                    ),
                },
            ],
        ),
        _doc(
            "certificate",
            "onboardingDetail.docs.certificate",
            "certificate.pdf",
            [
                {"labelKey": "onboardingDetail.fields.qualification", "value": c.get("qualification", "")},
                {"labelKey": "onboardingDetail.fields.specialization", "value": c.get("specialization", "")},
                {"labelKey": "onboardingDetail.fields.graduationYear", "value": c.get("gradYear", "")},
            ],
        ),
        _doc(
            "iban",
            "onboardingDetail.docs.iban",
            "iban.pdf",
            [
                {"labelKey": "onboardingDetail.fields.bank", "value": c.get("bank", "")},
                {"labelKey": "onboardingDetail.fields.iban", "value": c.get("iban", "")},
            ],
        ),
        _doc(
            "medical",
            "onboardingDetail.docs.medical",
            "medical.pdf",
            [
                {"labelKey": "onboardingDetail.fields.medicalResult", "value": "Fit"},
                {"labelKey": "onboardingDetail.fields.medicalDate", "value": c.get("medicalDate", "")},
                {"labelKey": "onboardingDetail.fields.specConformity", "value": "Conforming"},
            ],
        ),
        _doc(
            "photo",
            "onboardingDetail.docs.photo",
            "photo.jpg",
            [
                {"labelKey": "onboardingDetail.fields.photoStatus", "value": "Verified · White background"},
            ],
        ),
    ]


def _visible_clause(visible: Any) -> Tuple[str, List[Any]]:
    from talentdesk.adapters.outbound.postgres.team_store import visible_clause

    return visible_clause(visible)


def _visible_filter(visible: Any) -> Tuple[str, List[Any]]:
    if visible is None:
        return "", []
    clause, params = _visible_clause(visible)
    return f" AND {clause}", params


async def init_db() -> None:
    from talentdesk.adapters.outbound.postgres import local_hiring_store

    async with get_db_cursor() as cur:
        await cur.execute("SELECT pg_advisory_xact_lock(hashtext('talentdesk.schema'))")
        await cur.execute("""
            CREATE TABLE IF NOT EXISTS batches (
                id TEXT PRIMARY KEY,
                owner_user_id TEXT NOT NULL DEFAULT 'talentdesk',
                batch_code TEXT NOT NULL,
                batch_name TEXT NOT NULL,
                position TEXT NOT NULL,
                department TEXT NOT NULL,
                specialization TEXT NOT NULL,
                employment_type TEXT NOT NULL,
                location TEXT NOT NULL,
                created_at TEXT NOT NULL,
                created_by TEXT NOT NULL,
                status TEXT NOT NULL,
                success_rate INTEGER,
                avg_confidence INTEGER,
                sort_order INTEGER NOT NULL DEFAULT 0
            );
        """)
        await cur.execute("""
            CREATE TABLE IF NOT EXISTS cvs (
                id TEXT PRIMARY KEY,
                batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
                cv_name TEXT NOT NULL,
                candidate TEXT NOT NULL,
                status TEXT NOT NULL,
                confidence INTEGER,
                extracted_fields INTEGER NOT NULL DEFAULT 0,
                total_fields INTEGER NOT NULL DEFAULT 30,
                found_count INTEGER NOT NULL DEFAULT 1,
                interviews_count INTEGER NOT NULL DEFAULT 0,
                title TEXT NOT NULL DEFAULT '',
                experience_years INTEGER NOT NULL DEFAULT 0,
                skills TEXT NOT NULL DEFAULT '',
                cv_used BOOLEAN NOT NULL DEFAULT FALSE,
                pdf_uri TEXT,
                layout_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                sections_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                sort_order INTEGER NOT NULL DEFAULT 0
            );
        """)
        await cur.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                owner_user_id TEXT NOT NULL DEFAULT 'talentdesk',
                title_ar TEXT NOT NULL,
                subtitle TEXT NOT NULL,
                campaign_title TEXT NOT NULL,
                company_name TEXT NOT NULL,
                reference_code TEXT NOT NULL,
                application_period TEXT NOT NULL,
                requirement_tags JSONB NOT NULL DEFAULT '[]'::jsonb,
                requirements_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                required_documents_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                announcement_image_uri TEXT,
                announcement_mime_type TEXT,
                extracted_summary TEXT,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0
            );
        """)
        await cur.execute("""
            CREATE TABLE IF NOT EXISTS applicants (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                civil_id TEXT NOT NULL,
                specialization TEXT NOT NULL,
                institution TEXT NOT NULL,
                gpa TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                oracle_sync_status TEXT NOT NULL,
                oracle_sync_time TEXT NOT NULL,
                attachment_slots JSONB NOT NULL DEFAULT '[]'::jsonb,
                attached_count INTEGER NOT NULL DEFAULT 0,
                total_attachments INTEGER NOT NULL DEFAULT 7,
                ai_match_percent INTEGER NOT NULL DEFAULT 0,
                ai_match_status TEXT NOT NULL,
                status TEXT NOT NULL,
                intact_count INTEGER NOT NULL DEFAULT 0,
                review_count INTEGER NOT NULL DEFAULT 0,
                missing_count INTEGER NOT NULL DEFAULT 0,
                ai_summary_key TEXT NOT NULL,
                ai_summary_text TEXT,
                requirements_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                attachments_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                left_form_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                right_form_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                extracted_docs_data_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                extra_attachments_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                sort_order INTEGER NOT NULL DEFAULT 0
            );
        """)
        await cur.execute("""
            CREATE TABLE IF NOT EXISTS onboarding_candidates (
                id TEXT PRIMARY KEY,
                owner_user_id TEXT NOT NULL DEFAULT 'talentdesk',
                name_en TEXT NOT NULL,
                name_ar TEXT NOT NULL,
                position TEXT NOT NULL,
                department TEXT NOT NULL,
                oracle_id TEXT NOT NULL,
                hired_at TEXT NOT NULL,
                start_date TEXT NOT NULL,
                pushed_at TEXT,
                status TEXT NOT NULL,
                oracle_fields_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                documents_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                sort_order INTEGER NOT NULL DEFAULT 0
            );
        """)
        await cur.execute("""
            CREATE TABLE IF NOT EXISTS copilot_messages (
                id TEXT PRIMARY KEY,
                owner_user_id TEXT NOT NULL DEFAULT 'talentdesk',
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                action_type TEXT,
                action_payload JSONB,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        await cur.execute(
            "ALTER TABLE batches ADD COLUMN IF NOT EXISTS owner_user_id TEXT NOT NULL DEFAULT 'talentdesk';"
        )
        await cur.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS owner_user_id TEXT NOT NULL DEFAULT 'talentdesk';")
        await cur.execute(
            "ALTER TABLE onboarding_candidates ADD COLUMN IF NOT EXISTS owner_user_id TEXT NOT NULL DEFAULT 'talentdesk';"
        )
        await cur.execute(
            "ALTER TABLE copilot_messages ADD COLUMN IF NOT EXISTS owner_user_id TEXT NOT NULL DEFAULT 'talentdesk';"
        )
        await cur.execute(
            "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS requirements_json JSONB NOT NULL DEFAULT '[]'::jsonb;"
        )
        await cur.execute(
            "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS required_documents_json JSONB NOT NULL DEFAULT '[]'::jsonb;"
        )
        await cur.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS announcement_image_uri TEXT;")
        await cur.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS announcement_mime_type TEXT;")
        await cur.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS extracted_summary TEXT;")
        await cur.execute(
            "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS bilingual_meta_json JSONB NOT NULL DEFAULT '{}'::jsonb;"
        )
        await cur.execute("ALTER TABLE applicants ADD COLUMN IF NOT EXISTS ai_summary_text TEXT;")
        await cur.execute(
            "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS extracted_docs_data_json JSONB NOT NULL DEFAULT '{}'::jsonb;"
        )
        await cur.execute(
            "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS extra_attachments_json JSONB NOT NULL DEFAULT '[]'::jsonb;"
        )
        await cur.execute(
            "ALTER TABLE applicants ADD COLUMN IF NOT EXISTS finding_reviews_json JSONB NOT NULL DEFAULT '{}'::jsonb;"
        )
        await cur.execute("ALTER TABLE onboarding_candidates ADD COLUMN IF NOT EXISTS applicant_id TEXT;")
        await cur.execute("ALTER TABLE onboarding_candidates ADD COLUMN IF NOT EXISTS job_id TEXT;")
        await cur.execute(
            "ALTER TABLE onboarding_candidates ADD COLUMN IF NOT EXISTS dismissed BOOLEAN NOT NULL DEFAULT FALSE;"
        )
        await cur.execute("ALTER TABLE applicants ADD COLUMN IF NOT EXISTS ai_provenance_json JSONB;")
        await cur.execute("ALTER TABLE applicants ADD COLUMN IF NOT EXISTS civil_id_index TEXT;")
        await cur.execute("ALTER TABLE applicants ADD COLUMN IF NOT EXISTS pii_sealed BOOLEAN NOT NULL DEFAULT FALSE;")
        await cur.execute(
            "CREATE INDEX IF NOT EXISTS ix_applicants_civil_id_index ON applicants (civil_id_index) "
            "WHERE civil_id_index IS NOT NULL;"
        )
        await local_hiring_store.ensure_schema(cur)
        from talentdesk.adapters.outbound.postgres import general_hiring_store

        await general_hiring_store.ensure_schema(cur)
        from talentdesk.adapters.outbound.postgres import team_store

        await team_store.ensure_schema(cur)
        from talentdesk.adapters.outbound.postgres import account_store

        await account_store.ensure_schema(cur)
        from talentdesk.adapters.outbound.postgres import chat_store

        await chat_store.ensure_schema(cur)
        from talentdesk.adapters.outbound.postgres import audit_store, retention_store, task_queue_store

        await audit_store.ensure_schema(cur)
        await task_queue_store.ensure_schema(cur)
        await retention_store.ensure_schema(cur)

        await cur.execute("CREATE INDEX IF NOT EXISTS idx_batches_owner_sort ON batches (owner_user_id, sort_order);")
        await cur.execute("CREATE INDEX IF NOT EXISTS idx_cvs_batch_sort ON cvs (batch_id, sort_order);")
        await cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_owner_sort ON jobs (owner_user_id, sort_order);")
        await cur.execute("CREATE INDEX IF NOT EXISTS idx_applicants_job_sort ON applicants (job_id, sort_order);")
        await cur.execute("CREATE INDEX IF NOT EXISTS idx_applicants_job_id ON applicants (job_id, id);")
        await cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_onboarding_owner_sort ON onboarding_candidates (owner_user_id, sort_order);"
        )
        await cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_copilot_messages_owner_session_created ON copilot_messages (owner_user_id, session_id, created_at);"
        )

    filled = await local_hiring_store.backfill_review_stages()
    if filled:
        logger.info("screening stage set for %s Oracle applicants", filled)
    await seed_if_empty()
    pii_cipher.warn_if_disabled()
    sealed = await seal_stored_pii()
    if sealed:
        logger.info("encrypted the civil IDs and ID numbers of %s stored applicants", sealed)


SEAL_BATCH = 200


async def seal_stored_pii(rotate: bool = False) -> int:
    if not pii_cipher.enabled():
        return 0
    change = pii_cipher.rotate if rotate else pii_cipher.seal
    change_json = pii_cipher.rotate_json if rotate else pii_cipher.seal_json
    done, after = 0, ""
    while True:
        async with get_db_cursor() as cur:
            await cur.execute(
                "SELECT id, civil_id, left_form_json, right_form_json, extracted_docs_data_json "
                "FROM applicants WHERE id > %s" + ("" if rotate else " AND NOT pii_sealed") + " "
                "ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED",
                (after, SEAL_BATCH),
            )
            rows = await cur.fetchall()
            for r in rows:
                await cur.execute(
                    "UPDATE applicants SET civil_id = %s, civil_id_index = %s, left_form_json = %s::jsonb, "
                    "right_form_json = %s::jsonb, extracted_docs_data_json = %s::jsonb, pii_sealed = TRUE "
                    "WHERE id = %s",
                    (
                        change(r["civil_id"]),
                        pii_cipher.index(r["civil_id"]),
                        json.dumps(change_json(r["left_form_json"] or [])),
                        json.dumps(change_json(r["right_form_json"] or [])),
                        json.dumps(change_json(r["extracted_docs_data_json"] or {})),
                        r["id"],
                    ),
                )
        if not rows:
            return done
        done += len(rows)
        after = rows[-1]["id"]


async def seed_if_empty() -> None:
    if os.getenv("SEED_DEMO", "").strip().lower() not in ("1", "true", "yes", "on"):
        return
    if not _SEED_PATH.is_file():
        return
    async with get_db_cursor() as cur:
        await cur.execute("SELECT COUNT(*) AS cnt FROM batches")
        row = await cur.fetchone()
        if row and int(row["cnt"]) > 0:
            return

        payload = json.loads(_SEED_PATH.read_text(encoding="utf-8"))

        for idx, b in enumerate(payload.get("cvExtractionBatches", [])):
            await cur.execute(
                """
                INSERT INTO batches
                (id, batch_code, batch_name, position, department, specialization, employment_type, location, created_at, created_by, status, success_rate, avg_confidence, sort_order)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (id) DO NOTHING
                """,
                (
                    b["id"],
                    b["batchCode"],
                    b["batchName"],
                    b["position"],
                    b["department"],
                    b["specialization"],
                    b["employmentType"],
                    b["location"],
                    b["createdAt"],
                    b["createdBy"],
                    b["status"],
                    b.get("successRate"),
                    b.get("avgConfidence"),
                    idx,
                ),
            )
            for c_idx, cv in enumerate(b.get("cvsList", [])):
                sections = _default_cv_sections(cv)
                await cur.execute(
                    """
                    INSERT INTO cvs
                    (id, batch_id, cv_name, candidate, status, confidence, extracted_fields, total_fields, found_count, interviews_count, title, experience_years, skills, cv_used, sections_json, sort_order)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    (
                        cv["id"],
                        b["id"],
                        cv["cvName"],
                        cv["candidate"],
                        cv["status"],
                        cv.get("confidence"),
                        cv["extractedFields"],
                        cv["totalFields"],
                        cv.get("foundCount", 1),
                        cv.get("interviewsCount", 0),
                        cv.get("title", ""),
                        cv.get("experienceYears", 0),
                        cv.get("skills", ""),
                        cv.get("cvUsed", False),
                        json.dumps(sections),
                        c_idx,
                    ),
                )

        for j_idx, j in enumerate(payload.get("localHiringJobs", [])):
            await cur.execute(
                """
                INSERT INTO jobs
                (id, title_ar, subtitle, campaign_title, company_name, reference_code, application_period, requirement_tags, status, created_at, sort_order)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s)
                ON CONFLICT (id) DO NOTHING
                """,
                (
                    j["id"],
                    j["titleAr"],
                    j["subtitle"],
                    j["campaignTitle"],
                    j["companyName"],
                    j["referenceCode"],
                    j["applicationPeriod"],
                    json.dumps(j.get("requirementTags", [])),
                    j["status"],
                    j["createdAt"],
                    j_idx,
                ),
            )
            for a_idx, a in enumerate(j.get("applicants", [])):
                await cur.execute(
                    """
                    INSERT INTO applicants
                    (id, job_id, name, civil_id, specialization, institution, gpa, applied_at, oracle_sync_status, oracle_sync_time,
                     attachment_slots, attached_count, total_attachments, ai_match_percent, ai_match_status, status,
                     intact_count, review_count, missing_count, ai_summary_key, requirements_json, attachments_json, left_form_json, right_form_json, sort_order)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    (
                        a["id"],
                        j["id"],
                        a["name"],
                        a["civilId"],
                        a["specialization"],
                        a["institution"],
                        a["gpa"],
                        a["appliedAt"],
                        a["oracleSyncStatus"],
                        a["oracleSyncTime"],
                        json.dumps(a.get("attachmentSlots", [])),
                        a["attachedCount"],
                        a["totalAttachments"],
                        a["aiMatchPercent"],
                        a["aiMatchStatus"],
                        a["status"],
                        a["intactCount"],
                        a["reviewCount"],
                        a["missingCount"],
                        a["aiSummaryKey"],
                        json.dumps(a.get("requirements", [])),
                        json.dumps(a.get("attachments", [])),
                        json.dumps(a.get("leftFormFields", [])),
                        json.dumps(a.get("rightFormFields", [])),
                        a_idx,
                    ),
                )

        for o_idx, c in enumerate(payload.get("onboardingCandidates", [])):
            oracle_fields = [
                {"labelKey": "onboardingDetail.fields.civilId", "value": c["civilId"]},
                {"labelKey": "onboardingDetail.fields.nameAr", "value": c["nameAr"]},
                {"labelKey": "onboardingDetail.fields.dob", "value": c["dob"]},
                {"labelKey": "onboardingDetail.fields.nationality", "value": "Kuwaiti"},
                {"labelKey": "onboardingDetail.fields.civilExpiry", "value": c["civilExpiry"]},
                {"labelKey": "onboardingDetail.fields.nameEn", "value": c["nameUpper"]},
                {"labelKey": "onboardingDetail.fields.passportNo", "value": c["passportNo"]},
                {"labelKey": "onboardingDetail.fields.passportExpiry", "value": c["passportExpiry"]},
                {"labelKey": "onboardingDetail.fields.qualification", "value": c["qualification"]},
                {"labelKey": "onboardingDetail.fields.specialization", "value": c["specialization"]},
                {"labelKey": "onboardingDetail.fields.graduationYear", "value": c["gradYear"]},
                {"labelKey": "onboardingDetail.fields.bank", "value": c["bank"]},
                {"labelKey": "onboardingDetail.fields.iban", "value": c["iban"]},
                {"labelKey": "onboardingDetail.fields.medicalResult", "value": "Fit"},
                {"labelKey": "onboardingDetail.fields.medicalDate", "value": c["medicalDate"]},
                {"labelKey": "onboardingDetail.fields.specConformity", "value": "Conforming"},
            ]
            docs = _build_onboarding_docs(c)
            await cur.execute(
                """
                INSERT INTO onboarding_candidates
                (id, name_en, name_ar, position, department, oracle_id, hired_at, start_date, pushed_at, status, oracle_fields_json, documents_json, sort_order)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s)
                ON CONFLICT (id) DO NOTHING
                """,
                (
                    c["id"],
                    c["nameEn"],
                    c["nameAr"],
                    c["position"],
                    c["department"],
                    c["oracleId"],
                    c["hiredAt"],
                    c["startDate"],
                    c.get("pushedAt"),
                    c["status"],
                    json.dumps(oracle_fields),
                    json.dumps(docs),
                    o_idx,
                ),
            )


def _batch_status(cvs: int, needing_review: int, processing: int = 0) -> str:
    if not cvs or processing:
        return "Processing"
    return "Needs Review" if needing_review else "Completed"


_PROCESSING, _NO_CV = "Processing", "No CV"


def _percent(part: int, whole: int) -> Optional[int]:
    return round(100 * part / whole) if whole else None


def _average(values: List[Optional[int]]) -> Optional[int]:
    known = [v for v in values if v is not None]
    return round(sum(known) / len(known)) if known else None


async def list_batches(
    owner_user_id: str = OWNER_ID, batch_ids: Optional[Iterable[str]] = None
) -> List[Dict[str, Any]]:
    only = None if batch_ids is None else list(batch_ids)
    async with get_db_cursor() as cur:
        await cur.execute(
            """
            SELECT b.*, COUNT(c.id)::int AS cvs_count,
                   COUNT(c.id) FILTER (WHERE c.status IN ('Needs Review', 'No CV'))::int AS review_count,
                   COUNT(c.id) FILTER (WHERE c.status = 'Failed')::int AS failed_count,
                   COUNT(c.id) FILTER (WHERE c.status = 'Processing')::int AS processing_count,
                   COUNT(c.id) FILTER (WHERE c.status = 'No CV')::int AS no_cv_count,
                   ROUND(100.0 * COUNT(c.id) FILTER (WHERE c.status NOT IN ('Failed', 'Processing', 'No CV'))
                         / NULLIF(COUNT(c.id) FILTER (WHERE c.status NOT IN ('Processing', 'No CV')), 0))::int AS live_success_rate,
                   ROUND(AVG(c.confidence) FILTER (WHERE c.status NOT IN ('Failed', 'Processing', 'No CV')))::int AS live_avg_confidence
            FROM batches b
            LEFT JOIN cvs c ON c.batch_id = b.id
            WHERE b.owner_user_id = %s AND (%s::text[] IS NULL OR b.id = ANY(%s::text[]))
            GROUP BY b.id
            ORDER BY b.sort_order ASC, b.id ASC
            """,
            (owner_user_id, only, only),
        )
        rows = await cur.fetchall()
    from talentdesk.adapters.outbound.postgres import general_hiring_store

    names = await general_hiring_store.position_names([r["id"] for r in rows if r.get("source")])
    return [
        {
            "id": r["id"],
            "batchCode": r["batch_code"],
            "batchName": r["batch_name"],
            "position": r["position"] or ", ".join(names.get(r["id"], [])[:3]),
            "department": r["department"],
            "specialization": r["specialization"],
            "employmentType": r["employment_type"],
            "location": r["location"],
            "createdAt": r["created_at"],
            "createdBy": r["created_by"],
            "status": _batch_status(r["cvs_count"], r["review_count"], r["processing_count"]),
            "successRate": r["live_success_rate"],
            "avgConfidence": r["live_avg_confidence"],
            "cvs": r["cvs_count"],
            "source": r.get("source") or "",
            "workbookName": r.get("workbook_name") or "",
            "positionNames": names.get(r["id"], []),
            "processing": r["processing_count"],
            "noCv": r["no_cv_count"],
            "failed": r["failed_count"],
        }
        for r in rows
    ]


async def get_batch_detail(batch_id: str, owner_user_id: str = OWNER_ID) -> Optional[Dict[str, Any]]:
    async with get_db_cursor() as cur:
        await cur.execute("SELECT * FROM batches WHERE id = %s AND owner_user_id = %s", (batch_id, owner_user_id))
        b = await cur.fetchone()
        if not b:
            return None
        from talentdesk.adapters.outbound.postgres import general_hiring_store

        general = bool(b.get("source"))
        if general:
            await general_hiring_store.mark_stale(cur, batch_id)
        await cur.execute(
            """
            SELECT id, cv_name, candidate, status, confidence, extracted_fields, total_fields, interviews_count, title,
                   experience_years, skills, cv_used, position_id, row_number, row_json, filled_json, check_json,
                   source_files_json, error, pdf_uri
            FROM cvs WHERE batch_id = %s ORDER BY sort_order ASC, id ASC
            """,
            (batch_id,),
        )
        cvs = await cur.fetchall()
        positions = await general_hiring_store.list_positions(batch_id, cur) if general else []
        await cur.execute(
            "SELECT c.candidate, c.batch_id FROM cvs c JOIN batches b ON b.id = c.batch_id WHERE b.owner_user_id = %s",
            (owner_user_id,),
        )
        batches_of: Dict[str, set] = {}
        for r in await cur.fetchall():
            if _person_key(r["candidate"]):
                batches_of.setdefault(_person_key(r["candidate"]), set()).add(r["batch_id"])
        return {
            "id": b["id"],
            "batchCode": b["batch_code"],
            "batchName": b["batch_name"],
            "position": b["position"],
            "department": b["department"],
            "specialization": b["specialization"],
            "employmentType": b["employment_type"],
            "location": b["location"],
            "createdAt": b["created_at"],
            "createdBy": b["created_by"],
            "status": _batch_status(
                len(cvs),
                sum(1 for c in cvs if c["status"] in ("Needs Review", _NO_CV)),
                sum(1 for c in cvs if c["status"] == _PROCESSING),
            ),
            "successRate": _percent(
                sum(1 for c in cvs if c["status"] not in ("Failed", _PROCESSING, _NO_CV)),
                sum(1 for c in cvs if c["status"] not in (_PROCESSING, _NO_CV)),
            ),
            "avgConfidence": _average(
                [c["confidence"] for c in cvs if c["status"] not in ("Failed", _PROCESSING, _NO_CV)]
            ),
            "cvsList": [
                {
                    "id": c["id"],
                    "cvName": c["cv_name"],
                    "candidate": c["candidate"],
                    "status": c["status"],
                    "confidence": c["confidence"],
                    "extractedFields": c["extracted_fields"],
                    "totalFields": c["total_fields"],
                    "foundCount": max(1, len(batches_of.get(_person_key(c["candidate"]), ()))),
                    "interviewsCount": c["interviews_count"],
                    "title": c["title"],
                    "experienceYears": c["experience_years"],
                    "skills": c["skills"],
                    "cvUsed": c["cv_used"],
                    **(_general_cv(c) if general else {}),
                }
                for c in cvs
            ],
            **(_general_batch(b, positions, cvs) if general else {"source": ""}),
        }


def _general_cv(c: Dict[str, Any]) -> Dict[str, Any]:
    filled = c.get("filled_json") or {}
    check = c.get("check_json") or {}
    return {
        "positionId": c.get("position_id"),
        "rowNumber": c.get("row_number"),
        "rowValues": c.get("row_json") or {},
        "values": {k: (v or {}).get("value", "") if isinstance(v, dict) else str(v or "") for k, v in filled.items()},
        "fieldStatus": {k: (v or {}).get("status", "ok") for k, v in filled.items() if isinstance(v, dict)},
        "requirement": check.get("overall") or "",
        "degreeCheck": (check.get("degree") or {}).get("verdict") or "",
        "experienceCheck": (check.get("experience") or {}).get("verdict") or "",
        "remarks": ((filled.get("remarks") or {}).get("value") if isinstance(filled.get("remarks"), dict) else "")
        or "",
        "error": c.get("error") or "",
        "hasCv": bool(c.get("source_files_json")) or bool(c.get("pdf_uri")),
        "sourceFiles": [
            {"name": f.get("name") or "", "embedded": bool(f.get("embedded"))}
            for f in (c.get("source_files_json") or [])
        ],
    }


def _general_batch(b: Dict[str, Any], positions: List[Dict[str, Any]], cvs: List[Dict[str, Any]]) -> Dict[str, Any]:
    from talentdesk.domain import workbook

    layout = b.get("workbook_json") or {}
    columns = [
        {
            "key": c["key"],
            "header": c.get("header") or "",
            "role": c.get("role") or "custom",
            "letter": c.get("letter") or "",
        }
        for c in layout.get("columns") or []
    ] or [{"key": k, "header": h, "role": k, "letter": ""} for k, h in workbook.DEFAULT_COLUMNS if k != "remarks"]
    for extra in layout.get("extraSheets") or []:
        have = {c["key"] for c in columns}
        columns += [
            {
                "key": c["key"],
                "header": c.get("header") or "",
                "role": c.get("role") or "custom",
                "letter": c.get("letter") or "",
            }
            for c in extra.get("columns") or []
            if c["key"] not in have
        ]
    counts: Dict[str, Dict[str, int]] = {}
    for c in cvs:
        entry = counts.setdefault(c.get("position_id") or "", {"total": 0, "met": 0, "notMet": 0, "check": 0})
        entry["total"] += 1
        verdict = (c.get("check_json") or {}).get("overall")
        if verdict in ("met", "notMet", "check"):
            entry[verdict] += 1
    return {
        "source": b.get("source") or "",
        "workbookName": b.get("workbook_name") or "",
        "hasWorkbook": bool(b.get("workbook_uri")),
        "sheetName": ", ".join(
            n
            for n in [layout.get("sheetName") or ""]
            + [x.get("sheetName") or "" for x in layout.get("extraSheets") or []]
            if n
        ),
        "columns": columns,
        "warnings": layout.get("warnings") or [],
        "positions": [
            dict(p, counts=counts.get(p["id"], {"total": 0, "met": 0, "notMet": 0, "check": 0})) for p in positions
        ],
        "unplacedCount": counts.get("", {}).get("total", 0),
        "processing": sum(1 for c in cvs if c["status"] == _PROCESSING),
        "noCv": sum(1 for c in cvs if c["status"] == _NO_CV),
        "failed": sum(1 for c in cvs if c["status"] == "Failed"),
    }


async def create_batch(
    data: Dict[str, Any],
    owner_user_id: str = OWNER_ID,
    created_by_name: str = "",
    created_by_email: Optional[str] = None,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    batch_id = f"b-{uuid4().hex[:8]}"
    batch_code = data.get("batch_code") or f"EXT-{1050 + int(now.timestamp()) % 900}"
    created_at = now.strftime("%b %d, %Y at %H:%M")

    async with get_db_cursor() as cur:
        await cur.execute(
            """
            INSERT INTO batches
            (id, owner_user_id, batch_code, batch_name, position, department, specialization, employment_type, location, created_at, created_by, status, sort_order, created_by_email)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                batch_id,
                owner_user_id,
                batch_code,
                data["batch_name"],
                data["position"],
                data.get("department", "General Operations"),
                data.get("specialization") or data["position"],
                data.get("employment_type", "Full-time"),
                data.get("location", "Kuwait City"),
                created_at,
                created_by_name,
                "Processing",
                -int(now.timestamp()),
                created_by_email,
            ),
        )
    return (await get_batch_detail(batch_id, owner_user_id)) or {"id": batch_id}


async def add_cv_record(
    batch_id: str,
    cv_name: str,
    pdf_uri: str,
    candidate: str = "Processing...",
    title: str = "",
    skills: str = "",
    confidence: Optional[int] = None,
    extracted_fields: int = 0,
    status: str = "Needs Review",
    layout: Optional[List[Dict[str, Any]]] = None,
    sections: Optional[List[Dict[str, Any]]] = None,
    total_fields: Optional[int] = None,
) -> Dict[str, Any]:
    cv_id = f"cv-{uuid4().hex[:8]}"
    if total_fields is None:
        total_fields = sum(len(s.get("fields") or []) for s in sections or [])
    async with get_db_cursor() as cur:
        await cur.execute(
            "SELECT COALESCE(MIN(sort_order), 0) - 1 AS next_sort FROM cvs WHERE batch_id = %s", (batch_id,)
        )
        next_sort = (await cur.fetchone())["next_sort"]
        await cur.execute(
            """
            INSERT INTO cvs
            (id, batch_id, cv_name, candidate, status, confidence, extracted_fields, total_fields, title, skills, pdf_uri, layout_json, sections_json, sort_order)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s)
            """,
            (
                cv_id,
                batch_id,
                cv_name,
                candidate,
                status,
                confidence,
                extracted_fields,
                total_fields,
                title,
                skills,
                pdf_uri,
                json.dumps(layout or []),
                json.dumps(sections or []),
                next_sort,
            ),
        )
    return {"id": cv_id, "cvName": cv_name, "candidate": candidate, "status": status}


async def list_failed_cvs(batch_id: str, owner_user_id: str) -> List[Dict[str, Any]]:
    async with get_db_cursor() as cur:
        await cur.execute(
            """
            SELECT c.id, c.cv_name, c.pdf_uri FROM cvs c JOIN batches b ON b.id = c.batch_id
            WHERE c.batch_id = %s AND b.owner_user_id = %s AND c.status = 'Failed'
            """,
            (batch_id, owner_user_id),
        )
        return list(await cur.fetchall())


async def update_cv_extraction(batch_id: str, cv_id: str, result: Dict[str, Any]) -> None:
    async with get_db_cursor() as cur:
        await cur.execute(
            """
            UPDATE cvs SET candidate = %s, title = %s, skills = %s, confidence = %s, extracted_fields = %s,
                   total_fields = %s, status = %s, layout_json = %s::jsonb, sections_json = %s::jsonb, updated_at = NOW()
            WHERE id = %s AND batch_id = %s
            """,
            (
                result["candidate"],
                result.get("title", ""),
                result.get("skills", ""),
                result["confidence"],
                result["extracted_fields"],
                result["total_fields"],
                result["status"],
                json.dumps(result.get("layout") or []),
                json.dumps(result.get("sections") or []),
                cv_id,
                batch_id,
            ),
        )


async def get_cv_review(
    batch_id: str, cv_id: Optional[str] = None, owner_user_id: str = OWNER_ID
) -> Optional[Dict[str, Any]]:
    async with get_db_cursor() as cur:
        if cv_id:
            await cur.execute(
                """
                SELECT c.* FROM cvs c
                JOIN batches b ON b.id = c.batch_id
                WHERE c.id = %s AND c.batch_id = %s AND b.owner_user_id = %s
                """,
                (cv_id, batch_id, owner_user_id),
            )
        else:
            await cur.execute(
                """
                SELECT c.* FROM cvs c
                JOIN batches b ON b.id = c.batch_id
                WHERE c.batch_id = %s AND b.owner_user_id = %s
                ORDER BY (c.status = 'Needs Review') DESC, c.sort_order ASC LIMIT 1
                """,
                (batch_id, owner_user_id),
            )
        c = await cur.fetchone()
        if not c:
            return None
        return {
            "id": c["id"],
            "batchId": c["batch_id"],
            "cvName": c["cv_name"],
            "candidate": c["candidate"],
            "status": c["status"],
            "confidence": c["confidence"],
            "extractedFields": c["extracted_fields"],
            "totalFields": c["total_fields"],
            "foundCount": c["found_count"],
            "interviewsCount": c["interviews_count"],
            "cvUsed": c["cv_used"],
            "title": c["title"],
            "experienceYears": c["experience_years"],
            "skills": c["skills"],
            "pdfUri": c["pdf_uri"],
            "layout": c["layout_json"] or [],
            "sections": c["sections_json"] or [],
            **await _cv_history(cur, owner_user_id, c),
            **(
                await _general_review(cur, c)
                if c.get("position_id") or c.get("row_number") or c.get("source_files_json")
                else {}
            ),
        }


async def _general_review(cur: Any, c: Dict[str, Any]) -> Dict[str, Any]:
    from talentdesk.adapters.outbound.postgres import general_hiring_store

    position = None
    if c.get("position_id"):
        await cur.execute("SELECT * FROM positions WHERE id = %s", (c["position_id"],))
        row = await cur.fetchone()
        position = general_hiring_store._position(row) if row else None
    facts = c.get("facts_json") or {}
    return {
        "general": True,
        "positionId": c.get("position_id"),
        "position": position,
        "rowNumber": c.get("row_number"),
        "rowValues": c.get("row_json") or {},
        "filled": c.get("filled_json") or {},
        "check": c.get("check_json") or {},
        "experience": facts.get("experience") or None,
        "facts": {k: v for k, v in facts.items() if k != "experience"},
        "error": c.get("error") or "",
        "sourceFiles": [
            {"name": f.get("name") or "", "embedded": bool(f.get("embedded"))}
            for f in (c.get("source_files_json") or [])
        ],
    }


def _person_key(name: Optional[str]) -> str:
    words = sorted(w for w in re.findall(r"[^\W\d_]+", (name or "").lower()) if len(w) > 1)
    return " ".join(words) if len(words) >= 2 else ""


def _cv_email(sections: Optional[List[Dict[str, Any]]]) -> str:
    for sec in sections or []:
        for f in sec.get("fields") or []:
            if f.get("key") == "email" and "@" in str(f.get("value") or ""):
                return str(f["value"]).strip().lower()
    return ""


async def _cv_history(cur: Any, owner_user_id: str, cv: Dict[str, Any]) -> Dict[str, Any]:
    key, email = _person_key(cv.get("candidate")), _cv_email(cv.get("sections_json"))
    if not key and not email:
        return {"activityHistory": [], "foundCount": 1, "applicationsCount": 0, "interviewsCount": 0, "cvUsed": False}
    await cur.execute(
        """
        SELECT c.id, c.candidate, c.status, c.sections_json, b.id AS batch_id, b.batch_name, b.created_at, b.sort_order
        FROM cvs c JOIN batches b ON b.id = c.batch_id
        WHERE b.owner_user_id = %s
        """,
        (owner_user_id,),
    )
    found = [
        r
        for r in await cur.fetchall()
        if (key and _person_key(r["candidate"]) == key) or (email and _cv_email(r["sections_json"]) == email)
    ]
    await cur.execute(
        """
        SELECT a.id, a.name, a.status, a.ai_match_status, a.oracle_sync_status, a.applied_at, j.id AS job_id,
               j.campaign_title, j.subtitle, j.sort_order
        FROM applicants a JOIN jobs j ON j.id = a.job_id
        WHERE j.owner_user_id = %s
        """,
        (owner_user_id,),
    )
    applied = [r for r in await cur.fetchall() if key and _person_key(r["name"]) == key]
    items: List[Dict[str, Any]] = []
    for r in sorted(found, key=lambda r: r["sort_order"]):
        items.append(
            {
                "id": f"batch-{r['id']}",
                "type": "batch",
                "text": f"Found in batch {r['batch_name']}" + (" (this CV)" if r["id"] == cv["id"] else ""),
                "date": str(r["created_at"] or "").split(" at ")[0],
                "batchId": r["batch_id"],
                "cvId": r["id"],
            }
        )
    for r in sorted(applied, key=lambda r: r["sort_order"]):
        title = r["subtitle"] or r["campaign_title"]
        items.append(
            {
                "id": f"applicant-{r['id']}",
                "type": "application",
                "text": f"Applied to {title} · {r['ai_match_status']}",
                "date": r["applied_at"],
                "jobId": r["job_id"],
                "applicantId": r["id"],
            }
        )
    used = any(r["status"] == "matching" and r["oracle_sync_status"] in ("Synced", "Approved") for r in applied)
    return {
        "activityHistory": items,
        "foundCount": max(1, len({r["batch_id"] for r in found})),
        "applicationsCount": len(applied),
        "interviewsCount": 0,
        "cvUsed": used,
    }


async def save_cv_sections(batch_id: str, cv_id: str, sections: List[Dict[str, Any]]) -> None:
    async with get_db_cursor() as cur:
        await cur.execute(
            "UPDATE cvs SET sections_json = %s::jsonb WHERE id = %s AND batch_id = %s",
            (json.dumps(sections), cv_id, batch_id),
        )


async def update_cv_field(
    batch_id: str, cv_id: str, section_id: str, field_key: str, value: str, owner_user_id: str = OWNER_ID
) -> Optional[Dict[str, Any]]:
    cv = await get_cv_review(batch_id, cv_id, owner_user_id)
    if not cv:
        return None
    sections = cv["sections"]
    for sec in sections:
        if sec.get("id") == section_id:
            for f in sec.get("fields", []):
                if f.get("key") == field_key:
                    f["value"] = value
                    f["status"] = "ok" if value.strip() else "missing"
                    if section_id == "hiring":
                        f["note"], f["edited"] = "Edited on the review page.", True
    filled = cv.get("filled")
    if section_id == "hiring" and isinstance(filled, dict):
        filled[field_key] = {
            **(filled.get(field_key) or {}),
            "value": value,
            "status": "ok" if value.strip() else "missing",
            "note": "Edited on the review page.",
            "edited": True,
        }
    async with get_db_cursor() as cur:
        await cur.execute(
            "UPDATE cvs SET sections_json = %s::jsonb, filled_json = COALESCE(%s::jsonb, filled_json), "
            "updated_at = NOW() WHERE id = %s AND batch_id = %s",
            (
                json.dumps(sections),
                json.dumps(filled) if section_id == "hiring" and isinstance(filled, dict) else None,
                cv_id,
                batch_id,
            ),
        )
    return await get_cv_review(batch_id, cv_id, owner_user_id)


async def confirm_cv_profile(batch_id: str, cv_id: str, owner_user_id: str = OWNER_ID) -> Optional[Dict[str, Any]]:
    if not await get_cv_review(batch_id, cv_id, owner_user_id):
        return None
    async with get_db_cursor() as cur:
        await cur.execute(
            "UPDATE cvs SET status = 'Completed', extracted_fields = total_fields, updated_at = NOW() "
            "WHERE id = %s AND batch_id = %s",
            (cv_id, batch_id),
        )
        await cur.execute(
            "SELECT COUNT(*) AS cnt FROM cvs WHERE batch_id = %s AND status = 'Needs Review'",
            (batch_id,),
        )
        rem = await cur.fetchone()
        if rem and int(rem["cnt"]) == 0:
            await cur.execute(
                "UPDATE batches SET status = 'Completed' WHERE id = %s AND owner_user_id = %s",
                (batch_id, owner_user_id),
            )
    return await get_cv_review(batch_id, cv_id, owner_user_id)


def _stats(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    row = row or {}
    return {
        "total": int(row.get("total") or 0),
        "matching": int(row.get("matching") or 0),
        "review": int(row.get("review") or 0),
        "notMatching": int(row.get("not_matching") or 0),
        "notEvaluated": int(row.get("not_evaluated") or 0),
        "pending": int(row.get("pending") or 0),
        "failed": int(row.get("failed") or 0),
        "averageMatch": round(float(row.get("average_match") or 0)),
        "lastReadAt": row["last_read"].isoformat() if hasattr(row.get("last_read"), "isoformat") else None,
        "toScreen": int(row.get("to_screen") or 0),
        "toReview": int(row.get("to_review") or 0),
        "waitingReview": int(row.get("waiting_review") or 0),
        "sentBack": int(row.get("sent_back") or 0),
        "reviewed": int(row.get("reviewed") or 0),
        "withDocuments": int(row.get("with_documents") or 0),
        "complete": int(row.get("complete") or 0),
    }


def data_rank(stats: Dict[str, Any]) -> Tuple[int, int, int]:
    level = 3 if stats["complete"] else 2 if stats["withDocuments"] else 1 if stats["total"] else 0
    return level, stats["complete"], stats["withDocuments"]


def viewer_keys(email: Optional[str]) -> Tuple[str, str]:
    mine = " ".join(str(email or "").split()).lower()
    return mine, (mine.split("@", 1)[0] if mine else "")


_NOT_MINE_SQL = "(a.screened_by IS NULL OR a.screened_by NOT IN (%s, %s))"

_STATS_SQL = f"""
    SELECT a.job_id,
           COUNT(*) AS total,
           COUNT(*) FILTER (WHERE a.ai_match_status = 'Matching') AS matching,
           COUNT(*) FILTER (WHERE a.ai_match_status = 'Matching pending documents') AS review,
           COUNT(*) FILTER (WHERE a.ai_match_status = 'Not matching') AS not_matching,
           COUNT(*) FILTER (WHERE a.ai_match_status = 'Not evaluated') AS not_evaluated,
           COUNT(*) FILTER (WHERE a.oracle_sync_status = 'Pending' AND a.source = 'hr') AS pending,
           COUNT(*) FILTER (WHERE a.oracle_sync_status = 'Failed' AND a.source = 'hr') AS failed,
           AVG(a.ai_match_percent) FILTER (WHERE a.ai_match_status <> 'Not evaluated') AS average_match,
           MAX(a.hr_synced_at) AS last_read,
           COUNT(*) FILTER (WHERE a.review_stage = 'screening') AS to_screen,
           COUNT(*) FILTER (WHERE a.review_stage = 'review') AS waiting_review,
           COUNT(*) FILTER (WHERE a.review_stage = 'review' AND {_NOT_MINE_SQL}) AS to_review,
           COUNT(*) FILTER (WHERE a.review_stage = 'sentBack') AS sent_back,
           COUNT(*) FILTER (WHERE a.review_stage = 'done') AS reviewed,
           COUNT(*) FILTER (WHERE a.attached_count > 0) AS with_documents,
           COUNT(*) FILTER (WHERE a.attached_count > 0 AND a.missing_count = 0) AS complete
    FROM applicants a JOIN jobs j ON j.id = a.job_id
    WHERE j.owner_user_id = %s {{where}}
    GROUP BY a.job_id
"""

_SPREAD_SQL = """
    SELECT a.ai_match_percent AS percent, a.ai_match_status AS status, COUNT(*) AS people
    FROM applicants a
    WHERE a.job_id = %s AND a.ai_match_status <> 'Not evaluated' {where}
    GROUP BY 1, 2
    ORDER BY 1, 2
"""

_MISSED_SQL = """
    SELECT MAX(r->>'label') AS label, MAX(r->>'labelAr') AS label_ar, COUNT(DISTINCT a.id) AS people
    FROM applicants a
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(a.requirements_json) = 'array' THEN a.requirements_json ELSE '[]'::jsonb END
    ) AS r
    WHERE a.job_id = %s AND a.ai_match_status <> 'Not evaluated'
      AND r->>'passed' = 'false' AND COALESCE(r->>'severity', '') <> 'warning' {where}
    GROUP BY COALESCE(NULLIF(r->>'id', ''), r->>'label')
    ORDER BY people DESC, label
    LIMIT 4
"""

_MATCH_COUNT = {
    "Matching": "matching",
    "Matching pending documents": "review",
    "Not matching": "notMatching",
    "Not evaluated": "notEvaluated",
}

_STAGE_COUNT = {"screening": "toScreen", "review": "toReview", "sentBack": "sentBack", "done": "reviewed"}

APPLICANT_SEARCH_SQL = (
    "(concat_ws(' ', name, civil_id, specialization, institution, id, hr_assignment_id::text, hr_person_id::text, "
    "hr_state_json->>'applicantNumber') ILIKE %s ESCAPE '\\' OR civil_id_index = %s)"
)


def like_pattern(q: Optional[str]) -> Optional[str]:
    text = " ".join((q or "").split())[:SEARCH_MAX_LENGTH]
    if not text:
        return None
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _format_job(
    j: Dict[str, Any],
    applicants: List[Dict[str, Any]],
    stats: Optional[Dict[str, Any]] = None,
    *,
    brief: bool = False,
) -> Dict[str, Any]:
    meta = j.get("bilingual_meta_json") or {}
    out = {
        "id": j["id"],
        "titleAr": j["title_ar"],
        "subtitle": j["subtitle"],
        "campaignTitle": j["campaign_title"],
        "campaignTitleAr": meta.get("campaignTitleAr") or j["title_ar"],
        "companyName": j["company_name"],
        "companyNameAr": meta.get("companyNameAr") or j["company_name"],
        "referenceCode": j["reference_code"],
        "applicationPeriod": j["application_period"],
        "applicationPeriodAr": meta.get("applicationPeriodAr") or j["application_period"],
        "requirementTags": j["requirement_tags"] or [],
        "requirementTagsAr": meta.get("requirementTagsAr") or (j["requirement_tags"] or []),
        "requirements": j.get("requirements_json") or [],
        "requiredDocuments": j.get("required_documents_json") or [],
        "announcementImageUri": j.get("announcement_image_uri"),
        "announcementMimeType": j.get("announcement_mime_type"),
        "announcementGenerated": (j.get("source") or "local") == "hr" and not j.get("announcement_image_uri"),
        "extractedSummary": j.get("extracted_summary"),
        "extractedSummaryAr": meta.get("extractedSummaryAr") or j.get("extracted_summary"),
        "status": j["status"],
        "createdAt": j["created_at"],
        "applicants": applicants,
        "source": j.get("source") or "local",
        "hrAdvertId": j.get("hr_advert_id"),
        "hrVacancyId": j.get("hr_vacancy_id"),
        "hrSyncedAt": j["hr_synced_at"].isoformat() if hasattr(j.get("hr_synced_at"), "isoformat") else None,
        "applicantStats": _stats(stats),
    }
    if out["source"] == "hr":
        from talentdesk.domain.local_hiring import mapping

        closes = meta.get("hrClosesOn")
        out.update(
            department=meta.get("hrDepartment"),
            oracleJobTitle=meta.get("hrJobTitle"),
            opensOn=meta.get("hrOpensOn"),
            closesOn=closes,
            open=(closes >= mapping.kuwait_today().isoformat()) if closes else None,
            facts=meta.get("hrFacts") or None,
        )
    if brief:
        for key in ("requirements", "requiredDocuments", "extractedSummary", "extractedSummaryAr"):
            out.pop(key, None)
    return out


_BRIEF_JOB_COLUMNS = (
    "id, owner_user_id, title_ar, subtitle, campaign_title, company_name, reference_code, application_period, "
    "requirement_tags, announcement_image_uri, announcement_mime_type, "
    "bilingual_meta_json - 'extractedSummaryAr' - 'hrDescription' AS bilingual_meta_json, status, created_at, sort_order, source, hr_advert_id, hr_vacancy_id, hr_synced_at"
)


async def list_jobs(
    owner_user_id: str = OWNER_ID,
    viewer: Optional[str] = None,
    visible: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    where, extra = ("", [])
    if visible is not None:
        clause, extra = _visible_clause(visible)
        where = f"AND {clause}"
    async with get_db_cursor() as cur:
        await cur.execute(
            f"SELECT {_BRIEF_JOB_COLUMNS} FROM jobs WHERE owner_user_id = %s ORDER BY sort_order ASC, id ASC",
            (owner_user_id,),
        )
        jobs = await cur.fetchall()
        await cur.execute(_STATS_SQL.format(where=where), (*viewer_keys(viewer), owner_user_id, *extra))
        stats = {r["job_id"]: r for r in await cur.fetchall()}
    if visible is not None:
        jobs = [j for j in jobs if visible.sees_job(j["id"])]
    out = [_format_job(j, [], stats.get(j["id"]), brief=True) for j in jobs]
    return sorted(out, key=lambda job: tuple(-n for n in data_rank(job["applicantStats"])))


async def get_job_summary(
    job_id: str,
    owner_user_id: str = OWNER_ID,
    viewer: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    async with get_db_cursor() as cur:
        await cur.execute("SELECT * FROM jobs WHERE id = %s AND owner_user_id = %s", (job_id, owner_user_id))
        job = await cur.fetchone()
        if not job:
            return None
        await cur.execute(_STATS_SQL.format(where="AND a.job_id = %s"), (*viewer_keys(viewer), owner_user_id, job_id))
        stats = await cur.fetchone()
    return _format_job(job, [], stats)


async def get_job(
    job_id: str,
    owner_user_id: str = OWNER_ID,
    *,
    offset: int = 0,
    limit: Optional[int] = None,
    match: Optional[str] = None,
    q: Optional[str] = None,
    stage: Optional[str] = None,
    viewer: Optional[str] = None,
    visible: Optional[Any] = None,
    insights: bool = False,
) -> Optional[Dict[str, Any]]:
    if match and match not in MATCH_FILTERS:
        raise ValueError(f"Unknown AI match: {match}")
    if stage and stage not in STAGE_FILTERS:
        raise ValueError(f"Unknown stage: {stage}")
    pattern = like_pattern(q)
    keys = viewer_keys(viewer)
    async with get_db_cursor() as cur:
        await cur.execute("SELECT * FROM jobs WHERE id = %s AND owner_user_id = %s", (job_id, owner_user_id))
        job = await cur.fetchone()
        if not job:
            return None
        seen_sql, seen_params = _visible_filter(visible)
        await cur.execute(
            _STATS_SQL.format(where="AND a.job_id = %s" + seen_sql), (*keys, owner_user_id, job_id, *seen_params)
        )
        stats = await cur.fetchone()
        spread, missed = [], []
        if insights:
            await cur.execute(_SPREAD_SQL.format(where=seen_sql), (job_id, *seen_params))
            spread = await cur.fetchall()
            await cur.execute(_MISSED_SQL.format(where=seen_sql), (job_id, *seen_params))
            missed = await cur.fetchall()
        where = "WHERE a.job_id = %s" + seen_sql
        params: List[Any] = [job_id, *seen_params]
        if match:
            where += " AND a.ai_match_status = %s"
            params.append(match)
        if stage == "waiting":
            where += " AND a.review_stage IN ('screening', 'sentBack')"
        elif stage:
            where += " AND a.review_stage = %s"
            params.append(stage)
            if stage == "review":
                where += f" AND {_NOT_MINE_SQL}"
                params.extend(keys)
        if pattern:
            where += f" AND {APPLICANT_SEARCH_SQL}"
            params.extend([pattern, pii_cipher.index(q) or ""])
        counted: Optional[int] = None
        if pattern or (match and stage):
            await cur.execute(f"SELECT COUNT(*) AS n FROM applicants a {where}", params)
            counted = int((await cur.fetchone())["n"])
        sql = f"SELECT a.* FROM applicants a {where} ORDER BY a.sort_order ASC, a.id ASC"
        if limit is not None:
            sql += " LIMIT %s OFFSET %s"
            params = [*params, max(0, int(limit)), max(0, int(offset))]
        await cur.execute(sql, params)
        apps = await cur.fetchall()
    out = _format_job(job, [_format_applicant(a) for a in apps], stats)
    if insights:
        out["matchSpread"] = [
            {"percent": int(r["percent"] or 0), "status": r["status"], "people": int(r["people"])} for r in spread
        ]
        out["missedRequirements"] = [
            {"label": r["label"] or "", "labelAr": r["label_ar"] or r["label"] or "", "people": int(r["people"])}
            for r in missed
        ]
    counts = out["applicantStats"]
    if counted is not None:
        out["applicantsTotal"] = counted
    elif stage == "waiting":
        out["applicantsTotal"] = counts["toScreen"] + counts["sentBack"]
    elif stage:
        out["applicantsTotal"] = counts[_STAGE_COUNT[stage]]
    else:
        out["applicantsTotal"] = counts[_MATCH_COUNT[match]] if match else counts["total"]
    out["applicantsOffset"] = max(0, int(offset)) if limit is not None else 0
    return out


ACTION_ROWS = 50
"""Rows of each of the home page's required-action lists sent with the dashboard; each list also has its total."""


_NOT_FAILED_SQL = "a.oracle_sync_status IS DISTINCT FROM 'Failed'"
_ACTION_LISTS = {
    "toScreen": f"a.review_stage = 'screening' AND {_NOT_FAILED_SQL}",
    "toReview": f"a.review_stage = 'review' AND {_NOT_MINE_SQL} AND {_NOT_FAILED_SQL}",
    "sentBack": "a.review_stage = 'sentBack'",
    "problems": "a.source = 'hr' AND a.oracle_sync_status = 'Failed' AND a.review_stage IS DISTINCT FROM 'sentBack'",
}


_PENDING_DOCUMENTS_SQL = (
    "a.ai_match_status = 'Matching pending documents' "
    "AND (COALESCE(a.source, 'local') <> 'hr' OR a.review_stage IN ('screening', 'sentBack'))"
)


def _iso_day(value: Any) -> Optional[str]:
    text = str(value or "")[:10]
    return text if len(text) == 10 and text[4] == "-" and text[7] == "-" else None


def _action_row(row: Dict[str, Any]) -> Dict[str, Any]:
    app = _format_applicant(row)
    state = app.get("reviewState") or {}
    return {
        "id": app["id"],
        "jobId": row["job_id"],
        "name": app["name"],
        "referenceCode": row.get("job_reference"),
        "jobTitle": row.get("job_title"),
        "jobTitleAr": row.get("job_title_ar"),
        "appliedAt": app.get("appliedAt"),
        "appliedOn": app.get("appliedOn"),
        "stage": state.get("stage"),
        "verdict": state.get("verdict"),
        "screenedBy": (state.get("screening") or {}).get("by"),
        "screenedAt": (state.get("screening") or {}).get("at"),
        "problem": state.get("problem"),
        "oracleNote": app.get("oracleNote"),
        "matchPercent": app.get("aiMatchPercent"),
        "matchStatus": app.get("aiMatchStatus"),
    }


async def local_hiring_actions(
    owner_user_id: str = OWNER_ID,
    limit: int = ACTION_ROWS,
    viewer: Optional[str] = None,
    visible: Optional[Any] = None,
) -> Dict[str, Any]:
    keys = viewer_keys(viewer)
    out: Dict[str, Any] = {}
    seen_sql, seen_params = _visible_filter(visible)
    async with get_db_cursor() as cur:
        for name, condition in _ACTION_LISTS.items():
            args = (*(keys if "%s" in condition else ()), *seen_params)
            condition = condition + seen_sql
            await cur.execute(
                f"SELECT COUNT(*) AS n FROM applicants a JOIN jobs j ON j.id = a.job_id "
                f"WHERE j.owner_user_id = %s AND {condition}",
                (owner_user_id, *args),
            )
            total = int((await cur.fetchone() or {}).get("n") or 0)
            await cur.execute(
                f"SELECT a.*, j.reference_code AS job_reference, j.subtitle AS job_title, j.title_ar AS job_title_ar "
                f"FROM applicants a "
                f"JOIN jobs j ON j.id = a.job_id WHERE j.owner_user_id = %s AND {condition} "
                f"ORDER BY j.sort_order ASC, a.sort_order ASC, a.id ASC LIMIT %s",
                (owner_user_id, *args, limit),
            )
            out[name] = {"total": total, "rows": [_action_row(r) for r in await cur.fetchall()]}
        await cur.execute(
            f"""
            SELECT COUNT(*) AS review
            FROM applicants a JOIN jobs j ON j.id = a.job_id
            WHERE j.owner_user_id = %s AND {_PENDING_DOCUMENTS_SQL}{seen_sql}
            """,
            (owner_user_id, *seen_params),
        )
        totals = await cur.fetchone() or {}
        await cur.execute(
            f"""
            SELECT a.id, a.job_id, a.name, a.missing_count, a.review_count, a.applied_at, a.hr_state_json,
                   j.reference_code, j.subtitle AS job_title, j.title_ar AS job_title_ar
            FROM applicants a JOIN jobs j ON j.id = a.job_id
            WHERE j.owner_user_id = %s AND {_PENDING_DOCUMENTS_SQL}{seen_sql}
            ORDER BY j.sort_order ASC, a.sort_order ASC, a.id ASC
            LIMIT %s
            """,
            (owner_user_id, *seen_params, limit),
        )
        review = [
            {
                "id": r["id"],
                "jobId": r["job_id"],
                "name": r["name"],
                "referenceCode": r["reference_code"],
                "jobTitle": r.get("job_title"),
                "jobTitleAr": r.get("job_title_ar"),
                "appliedAt": r.get("applied_at"),
                "appliedOn": _iso_day((r.get("hr_state_json") or {}).get("applicationDate")),
                "missingCount": r["missing_count"] or 0,
                "reviewCount": r["review_count"] or 0,
            }
            for r in await cur.fetchall()
        ]
    return {"review": {"total": int(totals.get("review") or 0), "rows": review}, **out}


EXPORT_BATCH = 2000


_EXPORT_STAGES = {
    "screening": "Waiting for screening",
    "review": "Waiting for review",
    "sentBack": "Sent back to screening",
    "done": "Screening finished",
}


def _export_status(row: Dict[str, Any]) -> str:
    if row.get("source") != "hr":
        return "Approved in the app" if row.get("oracle_sync_status") in ("Synced", "Approved") else "Added in this app"
    return _EXPORT_STAGES.get(row.get("review_stage") or "", "Waiting for screening")


def _export_oracle_status(row: Dict[str, Any]) -> Optional[str]:
    if row.get("source") != "hr":
        return "Not in Oracle"
    from talentdesk.domain.local_hiring import mapping

    state = (
        mapping.review_state(
            {
                "source": "hr",
                "hrState": row.get("hr_state_json") or {},
                "hrRequest": row.get("hr_request_json") or {},
                "oracleSyncStatus": row.get("oracle_sync_status"),
            }
        )
        or {}
    )
    return state.get("oracleStatus")


async def export_applicant_rows(owner_user_id: str = OWNER_ID, visible: Optional[Any] = None):
    after: Optional[tuple] = None
    while True:
        params: List[Any] = [owner_user_id]
        where = ""
        if visible is not None:
            clause, extra = _visible_clause(visible)
            where = f"AND {clause} "
            params += extra
        if after is not None:
            where += "AND (j.sort_order, a.sort_order, a.id) > (%s, %s, %s)"
            params += list(after)
        params.append(EXPORT_BATCH)
        async with get_db_cursor() as cur:
            await cur.execute(
                f"""
                SELECT a.id, a.name, a.civil_id, a.specialization, a.institution, a.gpa, a.applied_at,
                       a.ai_match_status, a.ai_match_percent, a.source, a.oracle_sync_status, a.review_stage,
                       a.hr_state_json, a.hr_request_json,
                       j.reference_code, j.campaign_title, j.sort_order AS job_sort, a.sort_order AS app_sort
                FROM applicants a JOIN jobs j ON j.id = a.job_id
                WHERE j.owner_user_id = %s {where}
                ORDER BY j.sort_order ASC, a.sort_order ASC, a.id ASC
                LIMIT %s
                """,
                params,
            )
            rows = await cur.fetchall()
        if not rows:
            return
        for r in rows:
            yield [
                r["reference_code"],
                r["campaign_title"],
                r["name"],
                pii_cipher.unseal(r["civil_id"]),
                r["specialization"],
                r["institution"],
                r["gpa"],
                r["applied_at"],
                r["ai_match_status"],
                r["ai_match_percent"],
                _export_status(r),
                _export_oracle_status(r),
            ]
        last = rows[-1]
        after = (last["job_sort"], last["app_sort"], last["id"])
        if len(rows) < EXPORT_BATCH:
            return


async def create_job(data: Dict[str, Any], owner_user_id: str = OWNER_ID) -> Dict[str, Any]:
    job_id = f"job-{uuid4().hex[:8]}"
    now_str = datetime.now(timezone.utc).strftime("%b %d, %Y")
    title_en = (data.get("titleEn") or "New Job Announcement").strip()
    title_ar = (data.get("titleAr") or title_en).strip()
    campaign = (data.get("campaignTitle") or title_en).strip()
    company = (data.get("companyName") or COMPANY_NAME).strip()
    ref_code = (data.get("referenceCode") or f"JOB-{uuid4().hex[:5].upper()}").strip()
    period = (data.get("applicationPeriod") or "Open").strip()
    tags = data.get("requirementTags") or []
    reqs = data.get("requirements") or []
    docs = data.get("requiredDocuments") or []

    for idx, r in enumerate(reqs):
        if not r.get("id"):
            r["id"] = f"req-{idx + 1}"
    for idx, d in enumerate(docs):
        if not d.get("id"):
            d["id"] = f"doc-{idx + 1}"

    bilingual_meta = {
        "campaignTitleAr": (data.get("campaignTitleAr") or title_ar).strip(),
        "companyNameAr": (data.get("companyNameAr") or company).strip(),
        "applicationPeriodAr": (data.get("applicationPeriodAr") or period).strip(),
        "requirementTagsAr": data.get("requirementTagsAr") or tags,
        "extractedSummaryAr": data.get("extractedSummaryAr") or data.get("extractedSummary"),
    }

    async with get_db_cursor() as cur:
        await cur.execute("SELECT COALESCE(MIN(sort_order), 0) - 1 AS next_sort FROM jobs")
        row = await cur.fetchone()
        next_sort = int(row["next_sort"]) if row else 0
        await cur.execute(
            """
            INSERT INTO jobs
            (id, owner_user_id, title_ar, subtitle, campaign_title, company_name, reference_code,
             application_period, requirement_tags, requirements_json, required_documents_json,
             announcement_image_uri, announcement_mime_type, extracted_summary, bilingual_meta_json, status, created_at, sort_order)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s,%s,%s::jsonb,%s,%s,%s)
            RETURNING *
            """,
            (
                job_id,
                owner_user_id,
                title_ar,
                title_en,
                campaign,
                company,
                ref_code,
                period,
                json.dumps(tags),
                json.dumps(reqs),
                json.dumps(docs),
                data.get("announcementImageUri"),
                data.get("announcementMimeType"),
                data.get("extractedSummary"),
                json.dumps(bilingual_meta),
                "In Progress",
                now_str,
                next_sort,
            ),
        )
        created = await cur.fetchone()
    return _format_job(created, [])


def _format_applicant(a: Dict[str, Any]) -> Dict[str, Any]:
    attachments = a["attachments_json"] or []
    extra_docs = pii_cipher.unseal_json(a.get("extracted_docs_data_json") or {})
    out = {
        "id": a["id"],
        "name": a["name"],
        "civilId": pii_cipher.unseal(a["civil_id"]),
        "specialization": a["specialization"],
        "institution": a["institution"],
        "gpa": a["gpa"],
        "appliedAt": a["applied_at"],
        "oracleSyncStatus": a["oracle_sync_status"],
        "oracleSyncTime": a["oracle_sync_time"],
        "attachmentSlots": a["attachment_slots"] or [],
        "attachedCount": a["attached_count"],
        "totalAttachments": len(attachments) if attachments else a["total_attachments"],
        "aiMatchPercent": a["ai_match_percent"],
        "aiMatchStatus": a["ai_match_status"],
        "status": a["status"],
        "intactCount": a["intact_count"],
        "reviewCount": a["review_count"],
        "missingCount": a["missing_count"],
        "aiSummaryKey": a["ai_summary_key"],
        "aiSummaryText": a.get("ai_summary_text") or "",
        "requirements": a["requirements_json"] or [],
        "attachments": attachments,
        "leftFormFields": pii_cipher.unseal_json(a["left_form_json"] or []),
        "rightFormFields": pii_cipher.unseal_json(a["right_form_json"] or []),
        "extractedDocsData": extra_docs,
        "hardcodedChecks": extra_docs.get("__hardcodedChecks") or [],
        "extraAttachments": a.get("extra_attachments_json") or [],
        "source": a.get("source") or "local",
        "hrAssignmentId": a.get("hr_assignment_id"),
        "hrPersonId": a.get("hr_person_id"),
        "hrVacancyId": a.get("hr_vacancy_id"),
        "hrState": a.get("hr_state_json") or {},
        "hrRequest": a.get("hr_request_json") or {},
        "findingReviews": a.get("finding_reviews_json") or {},
        "aiProvenance": a.get("ai_provenance_json"),
    }
    if out["source"] == "hr":
        from talentdesk.domain.local_hiring import mapping

        out["oracleNote"] = mapping.applicant_oracle_state(out).get("oracleNote")
        out["oracleNoteFrom"] = "agent" if mapping.agent_request_is_current(out) else "oracle"
        out["oracleDecision"] = mapping.oracle_decision(out)
        out["reviewState"] = mapping.review_state(out)
        mapping.as_read(out)
    return out


async def get_applicant(job_id: str, applicant_id: str, owner_user_id: str = OWNER_ID) -> Optional[Dict[str, Any]]:
    async with get_db_cursor() as cur:
        await cur.execute(
            """
            SELECT a.* FROM applicants a
            JOIN jobs j ON j.id = a.job_id
            WHERE a.job_id = %s AND a.id = %s AND j.owner_user_id = %s
            """,
            (job_id, applicant_id, owner_user_id),
        )
        row = await cur.fetchone()
        return _format_applicant(row) if row else None


def empty_finding_review(review: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    review = review if isinstance(review, dict) else {}
    comments = review.get("comments") if isinstance(review.get("comments"), list) else []
    return {"verified": review.get("verified") or None, "comments": list(comments)}


async def update_finding_review(
    job_id: str,
    applicant_id: str,
    key: str,
    change: Any,
    owner_user_id: str = OWNER_ID,
) -> Optional[Dict[str, Any]]:
    async with get_db_cursor() as cur:
        await cur.execute(
            """
            SELECT a.finding_reviews_json FROM applicants a
            JOIN jobs j ON j.id = a.job_id
            WHERE a.job_id = %s AND a.id = %s AND j.owner_user_id = %s
            FOR UPDATE OF a
            """,
            (job_id, applicant_id, owner_user_id),
        )
        row = await cur.fetchone()
        if not row:
            return None
        reviews = dict(row.get("finding_reviews_json") or {})
        reviews[key] = change(empty_finding_review(reviews.get(key)))
        await cur.execute(
            "UPDATE applicants SET finding_reviews_json = %s::jsonb WHERE job_id = %s AND id = %s RETURNING *",
            (json.dumps(reviews), job_id, applicant_id),
        )
        return _format_applicant(await cur.fetchone())


async def create_applicant(
    job_id: str, data: Dict[str, Any], owner_user_id: str = OWNER_ID
) -> Optional[Dict[str, Any]]:
    job = await get_job_summary(job_id, owner_user_id=owner_user_id)
    if not job:
        return None

    app_id = f"app-{uuid4().hex[:8]}"
    now_str = datetime.now(timezone.utc).strftime("%b %d, %Y")
    name = (data.get("name") or "New Applicant").strip()
    civil_id = (data.get("civilId") or "").strip() or "Pending Civil ID"
    spec = (data.get("specialization") or "Not specified").strip()
    inst = (data.get("institution") or "Not specified").strip()
    gpa = (data.get("gpa") or "N/A").strip()

    job_reqs = job.get("requirements") or []
    job_docs = job.get("requiredDocuments") or []

    if not job_docs:
        job_docs = [
            {
                "id": "doc-1",
                "title": "Civil ID",
                "docType": "civil_id",
                "description": "Valid Civil ID (not expired)",
                "required": True,
            },
            {
                "id": "doc-2",
                "title": "Passport",
                "docType": "passport",
                "description": "Valid Passport",
                "required": True,
            },
            {
                "id": "doc-3",
                "title": "Qualification Certificate",
                "docType": "certificate",
                "description": "Academic degree certificate",
                "required": True,
            },
        ]

    init_reqs = [
        {
            "id": r.get("id") or f"req-{i + 1}",
            "label": r.get("label") or r.get("rule") or "Requirement",
            "labelAr": r.get("labelAr") or r.get("label") or r.get("ruleAr") or "شرط",
            "value": "Pending document verification",
            "passed": False,
            "severity": "warning",
        }
        for i, r in enumerate(job_reqs)
    ]

    init_attachments = [
        {
            "id": d.get("id") or f"doc-{i + 1}",
            "title": d.get("title") or "Required Document",
            "titleAr": d.get("titleAr") or d.get("title") or "مستند مطلوب",
            "subtitle": d.get("description") or "",
            "subtitleAr": d.get("descriptionAr") or d.get("description") or "",
            "docType": d.get("docType") or "other",
            "aiNote": "Awaiting document upload",
            "status": "Missing",
        }
        for i, d in enumerate(job_docs)
    ]

    slots = ["missing"] * len(init_attachments)
    left_form = [
        {"labelKey": "applicantDetail.form.fullName", "value": name},
        {"labelKey": "applicantDetail.form.civilId", "value": civil_id},
        {"labelKey": "applicantDetail.form.nationality", "value": data.get("nationality") or "Pending"},
        {"labelKey": "applicantDetail.form.dob", "value": data.get("dateOfBirth") or "Pending"},
    ]
    right_form = [
        {"labelKey": "applicantDetail.form.specialization", "value": spec},
        {"labelKey": "applicantDetail.form.institution", "value": inst},
        {"labelKey": "applicantDetail.form.gpa", "value": gpa},
        {"labelKey": "applicantDetail.form.gender", "value": data.get("gender") or "Pending"},
    ]

    async with get_db_cursor() as cur:
        await cur.execute(
            "SELECT COALESCE(MIN(sort_order), 0) - 1 AS next_sort FROM applicants WHERE job_id = %s", (job_id,)
        )
        row = await cur.fetchone()
        next_sort = int(row["next_sort"]) if row else 0
        await cur.execute(
            """
            INSERT INTO applicants
            (id, job_id, name, civil_id, specialization, institution, gpa, applied_at,
             oracle_sync_status, oracle_sync_time, attachment_slots, attached_count, total_attachments,
             ai_match_percent, ai_match_status, status, intact_count, review_count, missing_count,
             ai_summary_key, ai_summary_text, requirements_json, attachments_json,
             left_form_json, right_form_json, extracted_docs_data_json, sort_order, civil_id_index, pii_sealed)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s,%s)
            RETURNING *
            """,
            (
                app_id,
                job_id,
                name,
                pii_cipher.seal(civil_id),
                spec,
                inst,
                gpa,
                now_str,
                "Pending",
                "Not synced yet",
                json.dumps(slots),
                0,
                len(init_attachments),
                0,
                "Matching pending documents",
                "review",
                0,
                0,
                len(init_attachments),
                "",
                "Awaiting required document uploads for automated eligibility and expiry verification.",
                json.dumps(init_reqs),
                json.dumps(init_attachments),
                json.dumps(pii_cipher.seal_json(left_form)),
                json.dumps(pii_cipher.seal_json(right_form)),
                json.dumps({}),
                next_sort,
                pii_cipher.index(civil_id),
                pii_cipher.enabled(),
            ),
        )
        created = await cur.fetchone()
    return _format_applicant(created)


async def insert_full_applicant(
    job_id: str,
    *,
    app_id: str,
    name: str,
    civil_id: str,
    specialization: str,
    institution: str,
    gpa: str,
    attachment_slots: List[str],
    attached_count: int,
    total_attachments: int,
    intact_count: int,
    review_count: int,
    missing_count: int,
    ai_match_percent: int,
    ai_match_status: str,
    status: str,
    ai_summary_text: str,
    requirements: List[Dict[str, Any]],
    attachments: List[Dict[str, Any]],
    left_form_fields: List[Dict[str, Any]],
    right_form_fields: List[Dict[str, Any]],
    extracted_docs_data: Dict[str, Any],
    extra_attachments: Optional[List[Dict[str, Any]]] = None,
    ai_provenance: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    now_str = datetime.now(timezone.utc).strftime("%b %d, %Y")
    async with get_db_cursor() as cur:
        await cur.execute(
            "SELECT COALESCE(MIN(sort_order), 0) - 1 AS next_sort FROM applicants WHERE job_id = %s", (job_id,)
        )
        row = await cur.fetchone()
        next_sort = int(row["next_sort"]) if row else 0
        await cur.execute(
            """
            INSERT INTO applicants
            (id, job_id, name, civil_id, specialization, institution, gpa, applied_at,
             oracle_sync_status, oracle_sync_time, attachment_slots, attached_count, total_attachments,
             ai_match_percent, ai_match_status, status, intact_count, review_count, missing_count,
             ai_summary_key, ai_summary_text, requirements_json, attachments_json,
             left_form_json, right_form_json, extracted_docs_data_json, extra_attachments_json, sort_order,
             ai_provenance_json, civil_id_index, pii_sealed)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s::jsonb,%s,%s)
            RETURNING *
            """,
            (
                app_id,
                job_id,
                name,
                pii_cipher.seal(civil_id),
                specialization,
                institution,
                gpa,
                now_str,
                "Pending",
                "Not synced yet",
                json.dumps(attachment_slots),
                attached_count,
                total_attachments,
                ai_match_percent,
                ai_match_status,
                status,
                intact_count,
                review_count,
                missing_count,
                "",
                ai_summary_text,
                json.dumps(requirements),
                json.dumps(attachments),
                json.dumps(pii_cipher.seal_json(left_form_fields)),
                json.dumps(pii_cipher.seal_json(right_form_fields)),
                json.dumps(pii_cipher.seal_json(extracted_docs_data)),
                json.dumps(extra_attachments or []),
                next_sort,
                json.dumps(ai_provenance) if ai_provenance else None,
                pii_cipher.index(civil_id),
                pii_cipher.enabled(),
            ),
        )
        created = await cur.fetchone()
    return _format_applicant(created) if created else None


async def update_applicant_after_doc_scan(
    job_id: str,
    applicant_id: str,
    *,
    name: str,
    civil_id: str,
    specialization: str,
    institution: str,
    gpa: str,
    attachment_slots: List[str],
    attached_count: int,
    total_attachments: int,
    intact_count: int,
    review_count: int,
    missing_count: int,
    ai_match_percent: int,
    ai_match_status: str,
    status: str,
    ai_summary_text: str,
    requirements: List[Dict[str, Any]],
    attachments: List[Dict[str, Any]],
    left_form_fields: List[Dict[str, Any]],
    right_form_fields: List[Dict[str, Any]],
    extracted_docs_data: Dict[str, Any],
    ai_provenance: Optional[Dict[str, Any]] = None,
    owner_user_id: str = OWNER_ID,
) -> Optional[Dict[str, Any]]:
    async with get_db_cursor() as cur:
        await cur.execute(
            """
            UPDATE applicants a
            SET name = %s,
                civil_id = %s,
                specialization = %s,
                institution = %s,
                gpa = %s,
                attachment_slots = %s::jsonb,
                attached_count = %s,
                total_attachments = %s,
                intact_count = %s,
                review_count = %s,
                missing_count = %s,
                ai_match_percent = %s,
                ai_match_status = %s,
                status = %s,
                ai_summary_text = %s,
                requirements_json = %s::jsonb,
                attachments_json = %s::jsonb,
                left_form_json = %s::jsonb,
                right_form_json = %s::jsonb,
                extracted_docs_data_json = %s::jsonb,
                ai_provenance_json = %s::jsonb,
                civil_id_index = %s,
                pii_sealed = %s
            FROM jobs j
            WHERE a.job_id = j.id AND a.job_id = %s AND a.id = %s AND j.owner_user_id = %s
            RETURNING a.*
            """,
            (
                name,
                pii_cipher.seal(civil_id),
                specialization,
                institution,
                gpa,
                json.dumps(attachment_slots),
                attached_count,
                total_attachments,
                intact_count,
                review_count,
                missing_count,
                ai_match_percent,
                ai_match_status,
                status,
                ai_summary_text,
                json.dumps(requirements),
                json.dumps(attachments),
                json.dumps(pii_cipher.seal_json(left_form_fields)),
                json.dumps(pii_cipher.seal_json(right_form_fields)),
                json.dumps(pii_cipher.seal_json(extracted_docs_data)),
                json.dumps(ai_provenance) if ai_provenance else None,
                pii_cipher.index(civil_id),
                pii_cipher.enabled(),
                job_id,
                applicant_id,
                owner_user_id,
            ),
        )
        row = await cur.fetchone()
        return _format_applicant(row) if row else None


async def delete_job(job_id: str, owner_user_id: str = OWNER_ID) -> Optional[Dict[str, Any]]:
    async with get_db_cursor() as cur:
        await cur.execute(
            "DELETE FROM jobs WHERE id = %s AND owner_user_id = %s RETURNING announcement_image_uri",
            (job_id, owner_user_id),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        await cur.execute(
            "DELETE FROM copilot_messages WHERE owner_user_id = %s AND action_payload->>'job_id' = %s",
            (owner_user_id, job_id),
        )
        return {"announcementImageUri": row["announcement_image_uri"]}


async def delete_applicant(job_id: str, applicant_id: str, owner_user_id: str = OWNER_ID) -> bool:
    async with get_db_cursor() as cur:
        await cur.execute(
            """
            DELETE FROM applicants a
            USING jobs j
            WHERE a.job_id = j.id AND a.job_id = %s AND a.id = %s AND j.owner_user_id = %s
            RETURNING a.id
            """,
            (job_id, applicant_id, owner_user_id),
        )
        row = await cur.fetchone()
        if row is None:
            return False
        await cur.execute(
            "DELETE FROM copilot_messages WHERE owner_user_id = %s AND action_payload->>'job_id' = %s AND action_payload->>'applicant_id' = %s",
            (owner_user_id, job_id, applicant_id),
        )
        return True


async def delete_batch(batch_id: str, owner_user_id: str = OWNER_ID) -> bool:
    async with get_db_cursor() as cur:
        await cur.execute(
            "DELETE FROM batches WHERE id = %s AND owner_user_id = %s RETURNING id",
            (batch_id, owner_user_id),
        )
        if await cur.fetchone() is None:
            return False
        await cur.execute(
            "DELETE FROM copilot_messages WHERE owner_user_id = %s AND action_payload->>'batch_id' = %s",
            (owner_user_id, batch_id),
        )
        return True


async def delete_cv(batch_id: str, cv_id: str, owner_user_id: str = OWNER_ID) -> Optional[Dict[str, Any]]:
    async with get_db_cursor() as cur:
        await cur.execute(
            """
            DELETE FROM cvs c
            USING batches b
            WHERE c.batch_id = b.id AND c.batch_id = %s AND c.id = %s AND b.owner_user_id = %s
            RETURNING c.pdf_uri
            """,
            (batch_id, cv_id, owner_user_id),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        pdf_uri = row["pdf_uri"]
        if pdf_uri:
            await cur.execute("SELECT 1 FROM cvs WHERE pdf_uri = %s LIMIT 1", (pdf_uri,))
            if await cur.fetchone():
                pdf_uri = None
        await cur.execute(
            "DELETE FROM copilot_messages WHERE owner_user_id = %s AND action_payload->>'batch_id' = %s AND action_payload->>'cv_id' = %s",
            (owner_user_id, batch_id, cv_id),
        )
        return {"pdfUri": pdf_uri}


async def delete_onboarding_candidate(candidate_id: str, owner_user_id: str = OWNER_ID) -> bool:
    async with get_db_cursor() as cur:
        await cur.execute(
            """
            UPDATE onboarding_candidates SET dismissed = TRUE
            WHERE id = %s AND owner_user_id = %s AND applicant_id IS NOT NULL AND NOT dismissed RETURNING id
            """,
            (candidate_id, owner_user_id),
        )
        found = await cur.fetchone() is not None
        if not found:
            await cur.execute(
                "DELETE FROM onboarding_candidates WHERE id = %s AND owner_user_id = %s AND applicant_id IS NULL RETURNING id",
                (candidate_id, owner_user_id),
            )
            found = await cur.fetchone() is not None
        if not found:
            return False
        await cur.execute(
            "DELETE FROM copilot_messages WHERE owner_user_id = %s AND action_payload->>'candidate_id' = %s",
            (owner_user_id, candidate_id),
        )
        return True


async def approve_applicant(job_id: str, applicant_id: str, owner_user_id: str = OWNER_ID) -> Optional[Dict[str, Any]]:
    async with get_db_cursor() as cur:
        await cur.execute(
            """
            UPDATE applicants a
            SET oracle_sync_status = 'Synced',
                oracle_sync_time = %s,
                ai_match_status = 'Matching',
                status = 'matching'
            FROM jobs j
            WHERE a.job_id = j.id AND a.id = %s AND a.job_id = %s AND j.owner_user_id = %s
              AND COALESCE(a.source, 'local') <> 'hr'
            RETURNING a.*
            """,
            (
                f"Approved · {datetime.now(timezone.utc).astimezone(_KUWAIT).strftime('%b %d, %H:%M')}",
                applicant_id,
                job_id,
                owner_user_id,
            ),
        )
        row = await cur.fetchone()
        return _format_applicant(row) if row else None


async def list_onboarding_candidates(owner_user_id: str = OWNER_ID, *, brief: bool = False) -> List[Dict[str, Any]]:
    from talentdesk.application import onboarding

    return await onboarding.list_candidates(owner_user_id, brief=brief)


async def get_onboarding_candidate(candidate_id: str, owner_user_id: str = OWNER_ID) -> Optional[Dict[str, Any]]:
    from talentdesk.application import onboarding

    return await onboarding.get_candidate(candidate_id, owner_user_id)


async def save_chat_message(
    session_id: str,
    role: str,
    content: str,
    action_type: Optional[str] = None,
    action_payload: Optional[Dict[str, Any]] = None,
    owner_user_id: str = OWNER_ID,
) -> None:
    async with get_db_cursor() as cur:
        await cur.execute(
            """
            INSERT INTO copilot_messages (id, owner_user_id, session_id, role, content, action_type, action_payload)
            VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb)
            """,
            (
                uuid4().hex,
                owner_user_id,
                session_id,
                role,
                content,
                action_type,
                json.dumps(action_payload) if action_payload else None,
            ),
        )


async def get_chat_history(session_id: str, limit: int = 30, owner_user_id: str = OWNER_ID) -> List[Dict[str, Any]]:
    async with get_db_cursor() as cur:
        await cur.execute(
            "SELECT id, role, content, action_type, action_payload, created_at FROM copilot_messages WHERE session_id = %s AND owner_user_id = %s ORDER BY created_at ASC LIMIT %s",
            (session_id, owner_user_id, limit),
        )
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def list_batches_with_cvs(
    owner_user_id: str = OWNER_ID, batch_ids: Optional[Iterable[str]] = None
) -> List[Dict[str, Any]]:
    batches = await list_batches(owner_user_id, batch_ids)
    if not batches:
        return []
    batch_ids = [b["id"] for b in batches]
    async with get_db_cursor() as cur:
        await cur.execute(
            """
            SELECT id, batch_id, cv_name, candidate, status, confidence, extracted_fields, total_fields,
                   found_count, interviews_count, title, experience_years, skills, cv_used, position_id,
                   check_json->>'overall' AS requirement
            FROM cvs
            WHERE batch_id = ANY(%s)
            ORDER BY sort_order ASC, id ASC
            """,
            (batch_ids,),
        )
        cv_rows = await cur.fetchall()

    cvs_by_batch: Dict[str, List[Dict[str, Any]]] = {}
    for c in cv_rows:
        cvs_by_batch.setdefault(c["batch_id"], []).append(
            {
                "id": c["id"],
                "cvName": c["cv_name"],
                "candidate": c["candidate"],
                "status": c["status"],
                "confidence": c["confidence"],
                "extractedFields": c["extracted_fields"],
                "totalFields": c["total_fields"],
                "foundCount": c["found_count"],
                "interviewsCount": c["interviews_count"],
                "title": c["title"],
                "experienceYears": c["experience_years"],
                "skills": c["skills"],
                "cvUsed": c["cv_used"],
                "positionId": c["position_id"],
                "requirement": c["requirement"] or "",
            }
        )

    batches_of: Dict[str, set] = {}
    for c in cv_rows:
        if _person_key(c["candidate"]):
            batches_of.setdefault(_person_key(c["candidate"]), set()).add(c["batch_id"])
    for b in batches:
        b["cvsList"] = cvs_by_batch.get(b["id"], [])
        for c in b["cvsList"]:
            c["foundCount"] = max(1, len(batches_of.get(_person_key(c["candidate"]), ())))
    return batches


_STAMP_SQL = """
SELECT
    (SELECT count(*) FROM batches WHERE owner_user_id = %(owner)s) AS batches,
    (SELECT count(*) FROM cvs c JOIN batches b ON b.id = c.batch_id WHERE b.owner_user_id = %(owner)s) AS cvs,
    (SELECT count(*) FROM jobs WHERE owner_user_id = %(owner)s) AS jobs,
    (SELECT count(*) FROM applicants a JOIN jobs j ON j.id = a.job_id
      WHERE j.owner_user_id = %(owner)s) AS applicants,
    (SELECT count(*) FROM onboarding_candidates WHERE owner_user_id = %(owner)s) AS onboarding,
    (SELECT max(seq) FROM oracle_requests) AS requests,
    (SELECT max(coalesce(answered_at, created_at)) FROM oracle_requests) AS answered,
    (SELECT max(coalesce(finished_at, heartbeat_at, started_at)) FROM hr_syncs
      WHERE owner_user_id = %(owner)s) AS synced,
    (SELECT max(c.updated_at) FROM cvs c JOIN batches b ON b.id = c.batch_id
      WHERE b.owner_user_id = %(owner)s) AS cv_changed,
    (SELECT max(updated_at) FROM batches WHERE owner_user_id = %(owner)s) AS batch_changed,
    (SELECT count(*) || ':' || coalesce(max(assigned_at)::text, '') FROM team_assignments)
      || '/' || (SELECT count(*) || ':' || coalesce(max(vacated_at)::text, '') FROM team_vacant)
      || '/' || (SELECT count(*) || ':' || coalesce(max(shared_at)::text, '') FROM batch_shares) AS team,
    (SELECT count(*) || ':' || count(*) FILTER (WHERE is_admin) FROM team_members) AS team_members
"""


async def dashboard_stamp(owner_user_id: str = OWNER_ID) -> str:
    async with get_db_cursor() as cur:
        await cur.execute(_STAMP_SQL, {"owner": owner_user_id})
        row = await cur.fetchone() or {}
    return "|".join(
        str(row.get(k))
        for k in (
            "batches",
            "cvs",
            "jobs",
            "applicants",
            "onboarding",
            "requests",
            "answered",
            "synced",
            "cv_changed",
            "batch_changed",
            "team",
            "team_members",
        )
    )


async def get_dashboard_summary(
    owner_user_id: str = OWNER_ID,
    viewer: Optional[str] = None,
    visible: Optional[Any] = None,
    batch_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    stamp = await dashboard_stamp(owner_user_id)
    batches = await list_batches_with_cvs(owner_user_id, batch_ids)
    jobs = await list_jobs(owner_user_id, viewer, visible=visible)
    actions = await local_hiring_actions(owner_user_id, viewer=viewer, visible=visible)
    candidates = await list_onboarding_candidates(owner_user_id, brief=True)
    onboarding = [c for c in candidates if sees_candidate(visible, c)]
    return {
        "cvExtractionBatches": batches,
        "localHiringJobs": jobs,
        "localHiringActions": actions,
        "onboardingCandidates": onboarding,
        "stamp": stamp,
    }


async def batch_id_of_cv(cv_id: str) -> Optional[str]:
    async with get_db_cursor() as cur:
        await cur.execute("SELECT batch_id FROM cvs WHERE id = %s", (cv_id,))
        row = await cur.fetchone()
    return row["batch_id"] if row else None
