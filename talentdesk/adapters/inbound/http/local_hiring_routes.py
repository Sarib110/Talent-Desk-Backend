from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from talentdesk.adapters.inbound.http import audit as audit_trail
from talentdesk.adapters.inbound.http.auth import AuthenticatedUser, get_current_user
from talentdesk.application import accounts
from talentdesk.application.local_hiring import decisions, team
from talentdesk.application.local_hiring.sync import SyncError, SyncScope, run_sync
from talentdesk.application.ports.hr import hr
from talentdesk.application.ports.persistence import database, local_hiring_store
from talentdesk.config import OWNER_ID
from talentdesk.domain.local_hiring import mapping
from talentdesk.domain.local_hiring.oracle import LOCK_SECONDS
from talentdesk.domain.local_hiring.sync import SYNC_DONE, SYNC_FAILED
from talentdesk.hr_settings import HrSettings

logger = logging.getLogger("talentdesk.adapters.inbound.http.local_hiring_routes")

router = APIRouter(tags=["local-hiring"])


_LOOKUPS_TTL_SECONDS = 600
_lookups_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _source_settings() -> HrSettings:
    settings = HrSettings.from_env()
    if not settings.source_enabled:
        raise HTTPException(status_code=503, detail="Reading Oracle data is switched off (HR_SOURCE_ENABLED)")
    if not settings.source_ready:
        raise HTTPException(status_code=503, detail="; ".join(settings.problems()) or "Oracle data is not configured")
    return settings


def _writeback_settings() -> HrSettings:
    settings = HrSettings.from_env()
    if not settings.writeback_enabled:
        raise HTTPException(
            status_code=503, detail="Sending decisions to Oracle is switched off (HR_WRITEBACK_ENABLED)"
        )
    if not settings.writeback_ready:
        raise HTTPException(
            status_code=503, detail="; ".join(settings.problems()) or "Sending decisions to Oracle is not configured"
        )
    return settings


def _reader(settings: HrSettings) -> Any:
    return hr.reader_for(settings)


def _writeback_client(settings: HrSettings) -> Any:
    return hr.writeback_for(settings)


async def _lookups(settings: HrSettings) -> Dict[str, Any]:
    cache_key = f"{settings.bq_project}.{settings.bq_dataset}"
    cached = _lookups_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < _LOOKUPS_TTL_SECONDS:
        return cached[1]
    try:
        lookups = await _reader(settings).lookups()
    except hr.SourceError as exc:
        raise HTTPException(status_code=502, detail=f"Oracle's lists could not be read: {exc}") from exc
    _lookups_cache[cache_key] = (time.monotonic(), lookups)
    return lookups


@router.get("/oracle/status")
async def hr_status(user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    s = HrSettings.from_env()
    return {
        "sourceEnabled": s.source_enabled,
        "sourceReady": s.source_ready,
        "dataset": f"{s.bq_project}.{s.bq_dataset}" if s.bq_project else None,
        "location": s.bq_location,
        "writebackEnabled": s.writeback_enabled,
        "writebackReady": s.writeback_ready,
        "gateway": s.apigee_base_url,
        "screenerConfigured": bool(s.screener_id),
        "oracleUser": _email(user) or None,
        "problems": s.problems(),
        "canSync": not team.access_on() or (await team.access_for(user)).can_contribute,
        "canReview": True,
        "lastSync": await local_hiring_store.latest_sync_run(OWNER_ID),
    }


@router.get("/oracle/lookups")
async def hr_lookups(user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    return await _lookups(_source_settings())


class SyncRequest(BaseModel):
    advertId: Optional[int] = Field(default=None, gt=0)
    vacancyId: Optional[int] = Field(default=None, gt=0)
    applicantStatuses: Optional[List[str]] = None
    includeFiles: bool = False
    background: bool = False


_sync_tasks: Set["asyncio.Task[None]"] = set()


async def _sync_in_background(run_id: str, settings: HrSettings, scope: SyncScope, include_files: bool) -> None:
    async def progress(report: Any) -> None:
        await local_hiring_store.sync_progress(run_id, report.to_json())

    try:
        report = await run_sync(_reader(settings), scope, OWNER_ID, include_files=include_files, progress=progress)
    except (SyncError, hr.SourceError) as exc:
        await local_hiring_store.finish_sync_run(run_id, SYNC_FAILED, error=str(exc))
        return
    except Exception:  # noqa: BLE001 - the page shows the sync failed; the log has the cause
        logger.exception("hr.sync background run %s failed", run_id)
        await local_hiring_store.finish_sync_run(run_id, SYNC_FAILED, error="The sync stopped on an unexpected error")
        return
    try:
        from talentdesk.application import onboarding

        await onboarding.sync_from_approvals(OWNER_ID)
    except Exception:  # noqa: BLE001 - the lists do it again on their next load
        logger.exception("hr.sync onboarding refresh after %s failed", run_id)
    await local_hiring_store.finish_sync_run(run_id, SYNC_DONE, report=report.to_json())


@router.post("/oracle/sync")
async def hr_sync(
    req: Optional[SyncRequest] = None,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    settings = _source_settings()
    req = req or SyncRequest()
    if not req.advertId and not req.vacancyId and not req.background:
        raise HTTPException(status_code=400, detail="Syncing everything runs in the background: send background: true")
    statuses = tuple(s.strip() for s in req.applicantStatuses or [] if s and s.strip())
    scope = SyncScope(advert_id=req.advertId, vacancy_id=req.vacancyId, statuses=statuses)
    if req.background:
        described = {
            "everything": scope.advert_id is None and scope.vacancy_id is None,
            "advertId": scope.advert_id,
            "vacancyId": scope.vacancy_id,
            "applicantStatuses": list(statuses),
            "includeFiles": req.includeFiles,
        }
        run, started = await local_hiring_store.start_sync_run(OWNER_ID, described, _requested_by(user))
        if started:
            task = asyncio.create_task(_sync_in_background(run["id"], settings, scope, req.includeFiles))
            _sync_tasks.add(task)
            task.add_done_callback(_sync_tasks.discard)
        return {"sync": run, "started": started}
    try:
        report = await run_sync(_reader(settings), scope, OWNER_ID, include_files=req.includeFiles)
    except SyncError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except hr.SourceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return report.to_json()


@router.get("/oracle/sync/latest")
async def hr_latest_sync(user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    return {"sync": await local_hiring_store.latest_sync_run(OWNER_ID)}


@router.post("/jobs/{job_id}/applicants/{applicant_id}/check-documents")
async def check_oracle_documents(
    job_id: str,
    applicant_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    job = await database.get_job_summary(job_id, owner_user_id=OWNER_ID)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    applicant = await database.get_applicant(job_id, applicant_id, owner_user_id=OWNER_ID)
    if not applicant:
        raise HTTPException(status_code=404, detail="Applicant not found")
    checked_ids = set((applicant.get("extractedDocsData") or {}).keys())
    pending = [
        a
        for a in (applicant.get("attachments") or []) + (applicant.get("extraAttachments") or [])
        if a.get("oracleFile") and a.get("fileUri") and a.get("id") not in checked_ids
    ]
    if not pending:
        return {"checked": [], "applicant": applicant, "message": "No unchecked files from Oracle"}

    from talentdesk.application import extraction
    from talentdesk.application.ports.storage import files as storage

    checked: List[str] = []
    for attachment in pending:
        raw = await asyncio.to_thread(storage.download_bytes, attachment["fileUri"])
        if not raw:
            logger.warning(
                "hr.check_documents file unavailable job=%s applicant=%s doc=%s",
                job_id,
                applicant_id,
                attachment["id"],
            )
            continue
        applicant = await extraction.scan_and_evaluate_applicant_document(
            job,
            applicant,
            attachment["id"],
            attachment.get("fileName") or "document.pdf",
            raw,
            attachment.get("mimeType") or "",
            owner_user_id=OWNER_ID,
        )
        checked.append(attachment["id"])
    return {"checked": checked, "applicant": applicant}


async def _applicant(job_id: str, applicant_id: str) -> Dict[str, Any]:
    applicant = await database.get_applicant(job_id, applicant_id, owner_user_id=OWNER_ID)
    if not applicant:
        raise HTTPException(status_code=404, detail="Applicant not found")
    return applicant


def _refusal(exc: Exception) -> HTTPException:
    if isinstance(exc, decisions.NotYourReview):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, (decisions.NothingToReview, decisions.NotScreenable, decisions.ApplicantBusy)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, decisions.DecisionRefused):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=404, detail="Applicant not found")


def _plan(build: decisions.PlanBuilder, applicant: Dict[str, Any], history: List[Dict[str, Any]]) -> decisions.Plan:
    try:
        return build(applicant, history)
    except decisions.DecisionRefused as exc:
        raise _refusal(exc) from exc


def _requested_by(user: AuthenticatedUser) -> Optional[str]:
    return user.email or user.user_id


def _email(user: AuthenticatedUser) -> str:
    return " ".join(str(user.email or "").split())


def _oracle_user(user: AuthenticatedUser) -> str:
    email = _email(user)
    if not email:
        raise HTTPException(status_code=403, detail=decisions.EMAIL_REQUIRED)
    return email


async def _submit(
    job_id: str,
    applicant_id: str,
    build: decisions.PlanBuilder,
    user: AuthenticatedUser,
) -> Dict[str, Any]:
    sender = _oracle_user(user)
    settings = _writeback_settings()
    await _applicant(job_id, applicant_id)
    try:
        return await decisions.submit(
            job_id,
            applicant_id,
            OWNER_ID,
            build,
            settings=settings,
            client=_writeback_client(settings),
            local_hiring_store=local_hiring_store,
            requested_by=_requested_by(user),
            oracle_user=sender,
        )
    except (decisions.DecisionRefused, decisions.ApplicantBusy, LookupError) as exc:
        raise _refusal(exc) from exc


class GpaBody(BaseModel):
    gpa: Decimal = Field(gt=0)
    gradCountry: str = Field(min_length=1, max_length=200)
    university: str = Field(min_length=1, max_length=300)
    graduationDate: date
    qualificationType: str = Field(min_length=1, max_length=200)
    qualificationCategory: str = Field(min_length=1, max_length=200)
    qualificationMajor: str = Field(min_length=1, max_length=300)


class DecisionBody(BaseModel):
    proposedStatus: str = Field(min_length=1, max_length=100)
    unsuitableReason: Optional[str] = Field(default=None, max_length=500)
    comment: Optional[str] = Field(default=None, max_length=decisions.COMMENT_LIMIT)
    effectiveDate: Optional[date] = None
    gpa: Optional[GpaBody] = None
    sendGpa: Optional[bool] = None
    preview: bool = False


class ReviewBody(BaseModel):
    action: str = Field(min_length=1, max_length=2)
    comment: Optional[str] = Field(default=None, max_length=decisions.COMMENT_LIMIT)
    parts: Optional[List[str]] = None
    preview: bool = False


@router.post("/jobs/{job_id}/applicants/{applicant_id}/decision")
async def screener_decision(
    job_id: str,
    applicant_id: str,
    body: DecisionBody,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    await team.require_role(user, job_id, applicant_id, team.SCREENER)
    if not body.preview and not (body.comment or "").strip():
        raise HTTPException(status_code=400, detail=decisions.COMMENT_REQUIRED)
    source = _source_settings()
    lookups = await _lookups(source)
    try:
        gpa = decisions.gpa_values(body.gpa.model_dump()) if body.gpa else None
    except decisions.DecisionRefused as exc:
        raise _refusal(exc) from exc
    decision = decisions.Decision(
        proposed_status=body.proposedStatus,
        unsuitable_reason=body.unsuitableReason,
        comment=body.comment,
        effective_date=body.effectiveDate,
        gpa=gpa,
        send_gpa=body.sendGpa,
    )
    today = mapping.kuwait_today()

    def build(applicant: Dict[str, Any], history: List[Dict[str, Any]]) -> decisions.Plan:
        return decisions.plan_decision(applicant, decision, lookups, history, today=today)

    if body.preview:
        applicant = await _applicant(job_id, applicant_id)
        plan = _plan(build, applicant, await local_hiring_store.request_history(applicant_id))
        return decisions.preview(plan, source, _email(user))
    return await _submit(job_id, applicant_id, build, user)


@router.post("/jobs/{job_id}/applicants/{applicant_id}/review")
async def reviewer_review(
    job_id: str,
    applicant_id: str,
    body: ReviewBody,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    await team.require_role(user, job_id, applicant_id, team.REVIEWER)
    if not body.preview and not (body.comment or "").strip():
        raise HTTPException(status_code=400, detail=decisions.REVIEW_COMMENT_REQUIRED)
    review = decisions.Review(body.action, body.comment, tuple(body.parts or decisions.PARTS))
    today = mapping.kuwait_today()
    reviewer = _email(user) or None

    def build(applicant: Dict[str, Any], history: List[Dict[str, Any]]) -> decisions.Plan:
        return decisions.plan_review(applicant, review, history, today=today, reviewer=reviewer)

    if body.preview:
        applicant = await _applicant(job_id, applicant_id)
        plan = _plan(build, applicant, await local_hiring_store.request_history(applicant_id))
        return decisions.preview(plan, HrSettings.from_env(), reviewer)
    return await _submit(job_id, applicant_id, build, user)


@router.get("/jobs/{job_id}/applicants/{applicant_id}/oracle-preview")
async def oracle_preview(
    job_id: str,
    applicant_id: str,
    proposedStatus: str = "Suitable",
    unsuitableReason: Optional[str] = None,
    comment: Optional[str] = None,
    reviewerAction: Optional[str] = None,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    settings = _source_settings()
    applicant = await _applicant(job_id, applicant_id)
    history = await local_hiring_store.request_history(applicant_id)
    today = mapping.kuwait_today()
    email = _email(user) or None
    if reviewerAction:
        review = decisions.Review(reviewerAction, comment)
        plan = _plan(lambda a, h: decisions.plan_review(a, review, h, today=today, reviewer=email), applicant, history)
        return decisions.preview(plan, settings, email)
    lookups = await _lookups(settings)
    decision = decisions.Decision(proposedStatus, unsuitableReason, comment)
    plan = _plan(lambda a, h: decisions.plan_decision(a, decision, lookups, h, today=today), applicant, history)
    result = decisions.preview(plan, settings, email)
    result["gpaDraft"] = decisions.gpa_draft(applicant, lookups)
    return result


@router.get("/jobs/{job_id}/applicants/{applicant_id}/oracle-requests")
async def oracle_requests(
    job_id: str,
    applicant_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    applicant = await _applicant(job_id, applicant_id)
    rows = await local_hiring_store.request_history(applicant_id, limit=100)
    now = datetime.now(timezone.utc)
    return {
        "applicantId": applicant_id,
        "badge": applicant.get("oracleSyncStatus"),
        "latest": applicant.get("hrRequest") or None,
        "requests": [decisions.history_entry(r, now=now, stale_after_seconds=LOCK_SECONDS) for r in rows],
    }


class AssignmentBody(BaseModel):
    role: str = Field(..., max_length=20)
    scope: str = Field(..., max_length=20)
    scopeId: str = Field(..., min_length=1, max_length=300)


class MemberBody(BaseModel):
    email: str = Field(..., max_length=254)
    name: str = Field("", max_length=120)
    isAdmin: bool = False
    assignments: List[AssignmentBody] = Field(default_factory=list, max_length=500)


class MemberChange(BaseModel):
    name: Optional[str] = Field(None, max_length=120)
    isAdmin: Optional[bool] = None
    assignments: Optional[List[AssignmentBody]] = Field(None, max_length=500)


class ScopeTeamBody(BaseModel):
    scope: str = Field(..., max_length=20)
    scopeId: str = Field(..., min_length=1, max_length=300)
    screeners: List[str] = Field(default_factory=list, max_length=200)
    reviewers: List[str] = Field(default_factory=list, max_length=200)
    viewers: List[str] = Field(default_factory=list, max_length=200)
    vacant: List[str] = Field(default_factory=list, max_length=3)


async def _team_admin(user: AuthenticatedUser) -> team.Access:
    access = await team.access_for(user)
    if not access.is_admin:
        raise HTTPException(status_code=403, detail=team.ADMINS_ONLY)
    return access


async def _team_view(access: team.Access) -> Dict[str, Any]:
    return await team.client_view(access, await team.visible(access))


def _team_refusal(exc: team.TeamError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@router.get("/team")
async def hiring_team(user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    return await _team_view(await team.access_for(user))


@router.post("/team/members")
async def add_team_member(
    body: MemberBody, request: Request, user: AuthenticatedUser = Depends(get_current_user)
) -> Dict[str, Any]:
    access = await _team_admin(user)
    try:
        await team.add_member(
            body.email,
            body.name,
            body.isAdmin,
            [a.model_dump() for a in body.assignments],
            access.email or _email(user),
        )
    except team.TeamError as exc:
        raise _team_refusal(exc) from exc
    await audit_trail.record(
        request, user, "team.member_added", entity_type="team_member", entity_id=body.email, after=body.model_dump()
    )
    return await _team_view(access)


@router.patch("/team/members/{email}")
async def change_team_member(
    email: str,
    body: MemberChange,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    access = await _team_admin(user)
    try:
        await team.update_member(
            email,
            name=body.name,
            is_admin=body.isAdmin,
            assignments=[a.model_dump() for a in body.assignments] if body.assignments is not None else None,
            by=access.email or _email(user),
        )
    except team.TeamError as exc:
        raise _team_refusal(exc) from exc
    await audit_trail.record(
        request,
        user,
        "team.member_changed",
        entity_type="team_member",
        entity_id=email,
        after=body.model_dump(exclude_none=True),
    )
    return await _team_view(access)


@router.delete("/team/members/{email}")
async def remove_team_member(
    email: str, request: Request, user: AuthenticatedUser = Depends(get_current_user)
) -> Dict[str, Any]:
    access = await _team_admin(user)
    try:
        await team.remove_member(email, access.email or _email(user))
    except team.TeamError as exc:
        raise _team_refusal(exc) from exc
    await audit_trail.record(request, user, "team.member_removed", entity_type="team_member", entity_id=email)
    return await _team_view(access)


@router.post("/team/members/{email}/sign-in-link")
async def create_sign_in_link(
    email: str, request: Request, user: AuthenticatedUser = Depends(get_current_user)
) -> Dict[str, Any]:
    access = await _team_admin(user)
    token, reset = await accounts.create_link(email, access.email or _email(user))
    await audit_trail.record(
        request,
        user,
        "auth.reset_link_created" if reset else "auth.invite_created",
        entity_type="account",
        entity_id=email,
    )
    return {"token": token, "reset": reset}


@router.put("/team/scope")
async def set_scope_team(
    body: ScopeTeamBody, request: Request, user: AuthenticatedUser = Depends(get_current_user)
) -> Dict[str, Any]:
    access = await _team_admin(user)
    try:
        await team.set_scope_team(
            body.scope,
            body.scopeId,
            body.screeners,
            body.reviewers,
            access.email or _email(user),
            vacant=body.vacant,
            viewers=body.viewers,
        )
    except team.TeamError as exc:
        raise _team_refusal(exc) from exc
    await audit_trail.record(
        request,
        user,
        "team.scope_set",
        entity_type=str(body.scope),
        entity_id=str(body.scopeId),
        after=body.model_dump(),
    )
    return await _team_view(access)
