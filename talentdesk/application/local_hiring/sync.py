from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from talentdesk.application.local_hiring import specializations
from talentdesk.application.ports.persistence import local_hiring_store
from talentdesk.application.ports.storage import files as storage
from talentdesk.domain import file_types
from talentdesk.domain.local_hiring import mapping, wording
from talentdesk.domain.local_hiring.documents import VACANCY_DOCUMENT_COLUMNS, decode_document_clob

logger = logging.getLogger("talentdesk.application.local_hiring.sync")

FILE_BATCH_PEOPLE = 20
"""People whose files one query reads: each such query scans the whole content column, and a batch's files are held
in memory until they are stored."""

Uploader = Callable[[bytes, str, str], str]
Progress = Callable[["SyncReport"], Awaitable[None]]
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


class SyncError(Exception):
    pass


@dataclass(frozen=True)
class SyncScope:
    advert_id: Optional[int] = None
    vacancy_id: Optional[int] = None
    statuses: Tuple[str, ...] = ()


JOBS_IN_REPORT = 100
"""Jobs listed one by one in a report's JSON (the pages poll it while a sync runs); `jobsSynced` counts them all."""


@dataclass
class SyncReport:
    advert_id: Optional[int]
    vacancy_id: Optional[int]
    statuses: List[str]
    include_files: bool
    jobs: List[Dict[str, Any]] = field(default_factory=list)
    adverts_total: int = 0
    adverts_done: int = 0
    applicants_created: int = 0
    applicants_updated: int = 0
    applicants_kept_checks: int = 0
    applicants_unchanged: int = 0
    applicants_remapped: int = 0
    koc_data_as_of: Optional[str] = None
    documents_listed: int = 0
    files_received: int = 0
    warnings: List[str] = field(default_factory=list)

    def to_json(self) -> Dict[str, Any]:
        data = asdict(self)
        return {
            "advertId": data["advert_id"],
            "vacancyId": data["vacancy_id"],
            "applicantStatuses": data["statuses"],
            "includeFiles": data["include_files"],
            "advertsTotal": data["adverts_total"],
            "advertsDone": data["adverts_done"],
            "jobsSynced": len(data["jobs"]),
            "jobs": data["jobs"][:JOBS_IN_REPORT],
            "applicantsCreated": data["applicants_created"],
            "applicantsUpdated": data["applicants_updated"],
            "applicantsKeptChecks": data["applicants_kept_checks"],
            "applicantsUnchanged": data["applicants_unchanged"],
            "applicantsRemapped": data["applicants_remapped"],
            "kocDataAsOf": data["koc_data_as_of"],
            "documentsListed": data["documents_listed"],
            "filesReceived": data["files_received"],
            "warnings": data["warnings"][:50],
        }


def sync_statuses(statuses: Sequence[str]) -> List[str]:
    named = [s.strip() for s in statuses if s and s.strip()]
    if not named:
        return []
    return [*named, *(s for s in mapping.APPROVED_STATUSES if s not in named)]


def _by(rows: Sequence[Dict[str, Any]], column: str) -> Dict[int, List[Dict[str, Any]]]:
    grouped: Dict[int, List[Dict[str, Any]]] = {}
    for row in rows:
        if row.get(column) is not None:
            grouped.setdefault(int(row[column]), []).append(row)
    return grouped


def _extra_file_row(
    row: Dict[str, Any],
    doc_type: Optional[str],
    file_name: str,
    extras: Sequence[Dict[str, Any]],
    slot: Optional[Dict[str, Any]],
    has_list: bool = True,
) -> Dict[str, Any]:
    english, arabic = mapping.split_bilingual(row.get("DOCUMENT_TYPE"))
    number = 1 + sum(1 for e in extras if str(e.get("id") or "").startswith("koc-file-"))
    return {
        "id": f"koc-file-{number}",
        "title": english or (slot or {}).get("title") or file_name,
        "titleAr": arabic or english or (slot or {}).get("titleAr") or file_name,
        "subtitle": "Another file of this document"
        if slot
        else wording.NOT_REQUIRED
        if has_list
        else wording.NO_DOCUMENT_LIST,
        "subtitleAr": (
            "ملف آخر لهذا المستند" if slot else "غير مطلوب لهذه الوظيفة" if has_list else wording.NO_DOCUMENT_LIST_AR
        ),
        "docType": doc_type or "other",
        "status": "Needs review",
        "severity": "warning",
        "hasConflict": False,
        "fileName": file_name,
        "source": mapping.SOURCE,
        "oracleDocuments": [mapping._oracle_document(row)],
        **({"extraFileOf": slot.get("id")} if slot else {}),
    }


async def _receive_files(
    job_id: str,
    applicant: Dict[str, Any],
    files: Sequence[Dict[str, Any]],
    upload: Uploader,
    report: SyncReport,
) -> Optional[Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]]:
    attachments = [dict(a) for a in applicant.get("attachments") or []]
    extras = [dict(e) for e in applicant.get("extraAttachments") or []]
    changed = False
    for row in files:
        decoded = await asyncio.to_thread(decode_document_clob, row.get("DOCUMENT_CLOB"))
        listed_name = str(row.get("FILE_NAME") or "document")
        if decoded is None:
            report.warnings.append(f"A file of applicant {applicant['id']} could not be read as a document")
            continue
        data, mime = decoded
        file_name = listed_name if Path(listed_name).suffix else listed_name + file_types.extension_for(mime)
        doc_type = mapping.koc_document_doctype(row.get("DOCUMENT_TYPE"))
        if any(
            r.get("fileUri")
            and r.get("fileName") in (listed_name, file_name)
            and r.get("docType") == (doc_type or "other")
            for r in (*attachments, *extras)
        ):
            continue
        target = next(
            (a for a in attachments if doc_type and a.get("docType") == doc_type and not a.get("fileUri")), None
        ) or next((e for e in extras if e.get("fileName") == listed_name and not e.get("fileUri")), None)
        if target is None:
            slot = next((a for a in attachments if doc_type and a.get("docType") == doc_type), None)
            target = _extra_file_row(row, doc_type, listed_name, extras, slot, has_list=bool(attachments))
            extras.append(target)
        key = f"applicants/{job_id}/{applicant['id']}/oracle_{target['id']}_{_UNSAFE.sub('_', file_name)[:80]}"
        target["fileUri"] = await asyncio.to_thread(upload, data, key, mime)
        target["fileName"] = file_name
        target["mimeType"] = mime
        target["status"] = "Needs review"
        target["severity"] = "warning"
        target["aiNote"] = "Received from Oracle; not checked yet."
        target["oracleFile"] = True
        report.files_received += 1
        changed = True
    return (attachments, extras) if changed else None


def _has_file(rows: Sequence[Dict[str, Any]], listed_name: str, doc_type: Optional[str]) -> bool:
    for row in rows:
        if not row.get("fileUri") or row.get("docType") != (doc_type or "other"):
            continue
        name = str(row.get("fileName") or "")
        if name == listed_name or (not Path(listed_name).suffix and Path(name).stem == listed_name):
            return True
    return False


def files_missing(applicant: Dict[str, Any], documents: Sequence[Dict[str, Any]]) -> bool:
    rows = [*(applicant.get("attachments") or []), *(applicant.get("extraAttachments") or [])]
    return any(
        not _has_file(rows, str(d.get("FILE_NAME") or "document"), mapping.koc_document_doctype(d.get("DOCUMENT_TYPE")))
        for d in documents
    )


def _advert_from_applications(advert_id: Optional[int], applications: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    name = next((a.get("IREC_ADV_NAME") for a in applications if a.get("IREC_ADV_NAME")), None)
    return {"ADVERTISEMENT_ID": advert_id, "ADVERTISEMENT_NAME": name}


_NOT_DATA = frozenset({"LAST_UPDATE_DATE", "DOCUMENT_CLOB"})
_VACANCY_FOR_APPLICANT: Tuple[str, ...] = (
    "MINIMUM_GPA",
    "MAXIMUM_AGE",
    "NATIONALITY",
    "MINIMUM_QUALIFICATION",
    "REQUIRED_EDUCATION_MAJOR1",
    "NUMBER_OF_YEARS_OF_EXP",
    *VACANCY_DOCUMENT_COLUMNS,
)


def _values(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return {k: v for k, v in (row or {}).items() if k not in _NOT_DATA}


def source_hash(
    application: Dict[str, Any],
    gpa_row: Optional[Dict[str, Any]],
    documents: Sequence[Dict[str, Any]],
    vacancy: Optional[Dict[str, Any]],
) -> str:
    data = {
        "application": _values(application),
        "gpa": _values(gpa_row),
        "documents": sorted(
            (_values(d) for d in documents or []), key=lambda d: json.dumps(d, sort_keys=True, default=str)
        ),
        "vacancy": {k: (vacancy or {}).get(k) for k in _VACANCY_FOR_APPLICANT},
    }
    return hashlib.sha1(json.dumps(data, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _vacancy_from_applications(
    advert_id: Optional[int], vacancy_id: int, applications: Sequence[Dict[str, Any]]
) -> Dict[str, Any]:
    first = applications[0] if applications else {}
    return {
        "ADVERTISEMENT_ID": advert_id,
        "VACANCY_ID": vacancy_id,
        "VACANCY_NAME": next((a.get("IREC_VACANCY_NAME") for a in applications if a.get("IREC_VACANCY_NAME")), None),
        "VACANCY_START_DATE": first.get("VACANCY_SDATE"),
        "VACANCY_END_DATE": first.get("VACANCY_EDATE"),
    }


async def run_sync(
    reader: Any,
    scope: SyncScope,
    owner_user_id: str,
    *,
    include_files: bool = False,
    store: Any = None,
    upload: Optional[Uploader] = None,
    now: Optional[datetime] = None,
    progress: Optional[Progress] = None,
) -> SyncReport:
    store = store or local_hiring_store
    upload = upload or storage.upload_bytes
    synced_at = now or datetime.now(timezone.utc)
    statuses = sync_statuses(scope.statuses)
    report = SyncReport(scope.advert_id, scope.vacancy_id, statuses, include_files)
    copy_date = getattr(reader, "copy_date", None)
    if copy_date is not None:
        try:
            report.koc_data_as_of = await copy_date()
        except Exception as exc:  # noqa: BLE001 - the date is a label: the sync goes on without it
            logger.warning("koc.sync copy date not read: %s", exc)

    advert_ids: List[Optional[int]]
    if scope.advert_id is not None:
        advert_ids = [int(scope.advert_id)]
    elif scope.vacancy_id is not None:
        advert_ids = [None]
    else:
        advert_ids = [*await reader.advert_ids(), None]
    named = [a for a in advert_ids if a is not None]
    known_adverts = {int(a["ADVERTISEMENT_ID"]): a for a in await reader.adverts(named)} if named else {}
    report.adverts_total = len(named)

    for advert_id in advert_ids:
        session = getattr(store, "connection", None)
        async with session() if session else contextlib.nullcontext():
            await _sync_advert(
                reader,
                store,
                upload,
                advert_id,
                known_adverts.get(advert_id) if advert_id else None,
                scope,
                statuses,
                owner_user_id,
                include_files,
                synced_at,
                report,
                progress,
            )
        if advert_id is not None:
            report.adverts_done += 1
        if progress is not None:
            await progress(report)

    logger.info(
        "koc.sync advert=%s vacancy=%s adverts=%d jobs=%d created=%d updated=%d kept=%d unchanged=%d remapped=%d "
        "documents=%d files=%d",
        scope.advert_id,
        scope.vacancy_id,
        report.adverts_done,
        len(report.jobs),
        report.applicants_created,
        report.applicants_updated,
        report.applicants_kept_checks,
        report.applicants_unchanged,
        report.applicants_remapped,
        report.documents_listed,
        report.files_received,
    )
    return report


async def _sync_specializations(store: Any, job: Dict[str, Any], vacancy: Dict[str, Any], majors: List[Any]) -> None:
    if not hasattr(store, "save_job_specializations"):
        return
    description = vacancy.get("BRIEF_DESCRIPTION")
    stored = await store.job_specializations(job["id"]) or {}
    source = specializations.description_hash(description)
    if stored.get("sourceHash") != source:
        items = await asyncio.to_thread(specializations.extract, description)
        if items is None:
            return
        stored = {"items": items, "sourceHash": source, "matches": {}}
        await store.save_job_specializations(job["id"], stored)
    items = stored.get("items") or []
    if not items:
        return
    known = stored.get("matches") or {}
    new = [m for m in {" ".join(str(m or "").split()) for m in majors} if m and m not in known]
    if not new:
        return
    found = await asyncio.to_thread(specializations.match, items, new)
    if found:
        await store.save_job_specializations(job["id"], {**stored, "matches": {**known, **found}})


async def _sync_advert(
    reader: Any,
    store: Any,
    upload: Uploader,
    advert_id: Optional[int],
    advert: Optional[Dict[str, Any]],
    scope: SyncScope,
    statuses: List[str],
    owner_user_id: str,
    include_files: bool,
    synced_at: datetime,
    report: SyncReport,
    progress: Optional[Progress],
) -> None:
    vacancy_ids = [scope.vacancy_id] if scope.vacancy_id else None
    if advert_id is not None:
        vacancies = {
            int(v["VACANCY_ID"]): v for v in await reader.vacancies(advert_id=advert_id, vacancy_ids=vacancy_ids)
        }
        applications = await reader.applicants(
            advert_id=advert_id, vacancy_id=scope.vacancy_id, statuses=statuses or None
        )
    else:
        applications = await reader.applicants(
            without_advert=True, vacancy_id=scope.vacancy_id, statuses=statuses or None
        )
        ids = sorted({int(a["VACANCY_ID"]) for a in applications})
        vacancies = {int(v["VACANCY_ID"]): v for v in await reader.vacancies(vacancy_ids=ids)} if ids else {}
    by_vacancy = _by(applications, "VACANCY_ID")
    if advert is None:
        if scope.advert_id is not None and not applications:
            raise SyncError(f"Advert {advert_id} is not in KOC's data")
        advert = _advert_from_applications(advert_id, applications)
    if scope.vacancy_id and scope.vacancy_id not in vacancies and scope.vacancy_id not in by_vacancy:
        if advert_id is None:
            raise SyncError(
                f"Vacancy {scope.vacancy_id} has no applications without an advert in KOC's data: give its advert"
            )
        raise SyncError(f"No vacancy of advert {advert_id} matches")
    for vacancy_id in sorted(set(by_vacancy) - set(vacancies)):
        vacancies[vacancy_id] = _vacancy_from_applications(advert_id, vacancy_id, by_vacancy[vacancy_id])

    plan: List[Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]] = []
    for vacancy_id in sorted(vacancies):
        rows = by_vacancy.get(vacancy_id, [])
        job, created = await store.upsert_job(mapping.job_from_vacancy(advert, vacancies[vacancy_id]), owner_user_id)
        if statuses:
            seen = {int(a["ASSIGNMENT_ID"]) for a in rows}
            known = [i for i in await store.koc_assignment_ids(job["id"]) if i not in seen]
            if known:
                wanted = set(known)
                moved = await reader.applicants(advert_id=advert_id, vacancy_id=vacancy_id, assignment_ids=known)
                rows = [*rows, *(a for a in moved if int(a["ASSIGNMENT_ID"]) in wanted)]
        report.jobs.append(
            {"jobId": job["id"], "kocVacancyId": vacancy_id, "created": created, "applicants": len(rows)}
        )
        plan.append((job, rows, vacancies[vacancy_id]))

    every = [row for _, rows, _ in plan for row in rows]
    if not every:
        for job, _, vacancy in plan:
            await _sync_specializations(store, job, vacancy, [])
        return
    documents = _by(await reader.documents(sorted({int(a["PERSON_ID"]) for a in every})), "PERSON_ID")
    gpa_rows = {
        aid: rows[0]
        for aid, rows in _by(
            await reader.gpa_details(assignment_ids=sorted({int(a["ASSIGNMENT_ID"]) for a in every})), "ASSIGNMENT_ID"
        ).items()
    }
    for job, rows, vacancy in plan:
        majors = [(gpa_rows.get(int(row["ASSIGNMENT_ID"])) or {}).get("CURRENT_QUAL_MAJOR") for row in rows]
        await _sync_specializations(store, job, vacancy, majors)

    holders: Dict[int, List[Tuple[str, Dict[str, Any]]]] = {}
    for job, rows, vacancy in plan:
        for row in rows:
            person_id, assignment_id = int(row["PERSON_ID"]), int(row["ASSIGNMENT_ID"])
            person_documents = documents.get(person_id, [])
            report.documents_listed += len(person_documents)
            gpa_row = gpa_rows.get(assignment_id)
            payload = mapping.applicant_from_koc(row, gpa_row, person_documents, job, synced_at=synced_at)
            source = source_hash(row, gpa_row, person_documents, vacancy)
            stored, outcome = await store.upsert_applicant(job["id"], payload, source_hash=source)
            if outcome == "created":
                report.applicants_created += 1
            elif outcome == "kept_checks":
                report.applicants_kept_checks += 1
            elif outcome == "unchanged":
                report.applicants_unchanged += 1
            elif outcome == "remapped":
                report.applicants_remapped += 1
            else:
                report.applicants_updated += 1
            if include_files and person_documents and files_missing(stored, person_documents):
                holders.setdefault(person_id, []).append((job["id"], stored))
        if progress is not None:
            await progress(report)

    people = sorted(holders)
    for start in range(0, len(people), FILE_BATCH_PEOPLE):
        batch = people[start : start + FILE_BATCH_PEOPLE]
        files = _by(await reader.document_contents(batch), "PERSON_ID")
        for person_id in batch:
            for job_id, stored in holders[person_id]:
                if not files.get(person_id):
                    continue
                received = await _receive_files(job_id, stored, files[person_id], upload, report)
                if received:
                    await store.save_attachments(job_id, stored["id"], *received)
        del files
        if progress is not None:
            await progress(report)
