from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from talentdesk.application import tasks
from talentdesk.application.ports.audit import audit_log
from talentdesk.application.ports.persistence import database, retention_store, task_queue
from talentdesk.application.ports.storage import files as storage
from talentdesk.domain import audit

logger = logging.getLogger("talentdesk.retention")

TASK = "retention.purge"
ACTOR = "system:retention"
EVERY = timedelta(hours=24)
FINISHED_TASK_DAYS = 14


def retention_days() -> int:
    try:
        return max(0, int(os.getenv("RETENTION_DAYS", "0") or 0))
    except ValueError:
        return 0


async def _note(action: str, entity_type: str, entity_id: str, parent_id: Any, before: Dict[str, Any]) -> None:
    try:
        await audit_log.record(
            audit.entry(
                action, actor=ACTOR, entity_type=entity_type, entity_id=entity_id, parent_id=parent_id, before=before
            )
        )
    except Exception:  # noqa: BLE001
        logger.exception("retention audit entry not written for %s %s", entity_type, entity_id)


async def purge(days: int) -> Dict[str, int]:
    removed = {"batches": 0, "applicants": 0}
    if days <= 0:
        return removed
    while True:
        batches = await retention_store.expired_batches(days)
        before = removed["batches"]
        for b in batches:
            if await database.delete_batch(b["id"], owner_user_id=b["owner_user_id"]):
                await asyncio.to_thread(storage.delete_prefix, f"batches/{b['id']}")
                removed["batches"] += 1
                await _note(
                    "retention.batch_purged",
                    "batch",
                    b["id"],
                    None,
                    {"name": b.get("batch_name"), "code": b.get("batch_code"), "cvCount": b.get("cvs"), "days": days},
                )
        if removed["batches"] == before:
            break
    while True:
        applicants = await retention_store.expired_applicants(days)
        before = removed["applicants"]
        for a in applicants:
            if await database.delete_applicant(a["job_id"], a["id"], owner_user_id=a["owner_user_id"]):
                await asyncio.to_thread(storage.delete_prefix, f"applicants/{a['job_id']}/{a['id']}")
                removed["applicants"] += 1
                await _note(
                    "retention.applicant_purged",
                    "applicant",
                    a["id"],
                    a["job_id"],
                    {"name": a.get("name"), "days": days},
                )
        if removed["applicants"] == before:
            break
    return removed


async def run(payload: Dict[str, Any]) -> None:
    days = retention_days()
    try:
        if days:
            removed = await purge(days)
            if removed["batches"] or removed["applicants"]:
                logger.info(
                    "retention removed %s batches and %s applicants older than %s days",
                    removed["batches"],
                    removed["applicants"],
                    days,
                )
        await task_queue.purge_finished(FINISHED_TASK_DAYS)
    finally:
        await schedule(datetime.now(timezone.utc) + EVERY)


async def schedule(at: Optional[datetime] = None) -> None:
    when = at or datetime.now(timezone.utc)
    await tasks.enqueue(TASK, {}, dedupe_key=f"{TASK}:{when.date().isoformat()}", run_after=at)
