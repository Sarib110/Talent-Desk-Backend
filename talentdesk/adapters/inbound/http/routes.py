from __future__ import annotations

import asyncio
import io
import logging
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Literal, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from talentdesk.adapters.inbound.http import audit as audit_trail
from talentdesk.adapters.inbound.http.audit_routes import router as audit_router
from talentdesk.adapters.inbound.http.auth import AuthenticatedUser, get_current_user
from talentdesk.adapters.inbound.http.chat import build_talk_router
from talentdesk.adapters.inbound.http.dependencies import team_guard
from talentdesk.adapters.inbound.http.local_hiring_routes import router as local_hiring_router
from talentdesk.adapters.inbound.http.schemas import (
    CompareCvsRequest,
    CreateApplicantRequest,
    CreateBatchRequest,
    CreateJobAnnouncementRequest,
    HighlightRequest,
    HighlightResponse,
    MoveCandidateRequest,
    PositionRequest,
    RenameBatchRequest,
    ResolveDiscrepancyRequest,
    UpdateCvFieldRequest,
)
from talentdesk.application import extraction, general_hiring, onboarding
from talentdesk.application.assistant import copilot
from talentdesk.application.assistant.applicant_chat import ApplicantChatAdapter
from talentdesk.application.assistant.models import ChatRequest, ChatResponse
from talentdesk.application.assistant.page_chat import PAGE_CHATS
from talentdesk.application.local_hiring import specializations, team
from talentdesk.application.local_hiring.decisions import SCREENER_PANEL_ONLY
from talentdesk.application.ports.documents import advert, conversion
from talentdesk.application.ports.persistence import database, general_hiring_store, local_hiring_store, team_store
from talentdesk.application.ports.storage import files as storage
from talentdesk.config import OWNER_ID, SUPPORTED_EXTENSIONS
from talentdesk.domain import audit, file_types
from talentdesk.domain.local_hiring.filters import MATCH_FILTERS, SEARCH_MAX_LENGTH, STAGE_FILTERS
from talentdesk.domain.local_hiring.team import email_key, iso_time, sees_candidate

router = APIRouter(prefix="/api", tags=["talentdesk"], dependencies=[Depends(team_guard)])
logger = logging.getLogger("talentdesk.adapters.inbound.http.routes")


def _uid(user: AuthenticatedUser) -> str:
    return OWNER_ID


def _viewer(user: AuthenticatedUser) -> Optional[str]:
    return user.email or None


@router.get("/dashboard")
async def get_dashboard(user: AuthenticatedUser = Depends(get_current_user)):
    access = await team.access_for(user)
    seen = await team.visible(access)
    held = await team.batch_roles(access)
    summary = await database.get_dashboard_summary(
        owner_user_id=_uid(user), viewer=_viewer(user), visible=seen, batch_ids=held
    )
    for batch in summary["cvExtractionBatches"]:
        batch["myRole"] = access.batch_role(batch["id"], held or {})
    summary["hiringTeam"] = await team.client_view(access, seen)
    return summary


@router.get("/dashboard/stamp")
async def get_dashboard_stamp(user: AuthenticatedUser = Depends(get_current_user)):
    return {"stamp": await database.dashboard_stamp(owner_user_id=_uid(user))}


@router.get("/batches")
async def list_batches(user: AuthenticatedUser = Depends(get_current_user)):
    access = await team.access_for(user)
    held = await team.batch_roles(access)
    batches = await database.list_batches(owner_user_id=_uid(user), batch_ids=held)
    return {"batches": [{**b, "myRole": access.batch_role(b["id"], held or {})} for b in batches]}


async def _batch_view(batch_id: str, user: AuthenticatedUser) -> Optional[dict]:
    batch = await database.get_batch_detail(batch_id, owner_user_id=_uid(user))
    if not batch:
        return None
    access = await team.access_for(user)
    held = await team.batch_roles(access)
    return {**batch, "myRole": access.batch_role(batch_id, held or {})}


@router.post("/batches")
async def create_batch(
    req: CreateBatchRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    created = await database.create_batch(
        req.model_dump(),
        owner_user_id=_uid(user),
        created_by_name=user.name or user.email or "",
        created_by_email=email_key(user.email) or None,
    )
    return await _batch_view(created["id"], user)


_GENERAL_UPLOAD_LIMIT = 200 * 1024 * 1024


async def _read_uploads(files: List[UploadFile]) -> List[tuple]:
    out, total = [], 0
    for f in files:
        raw = await f.read()
        total += len(raw)
        if total > _GENERAL_UPLOAD_LIMIT:
            raise HTTPException(
                status_code=413, detail="The files are larger than 200 MB together; upload them in parts."
            )
        out.append((f.filename or "file", raw))
    return out


@router.post("/batches/upload")
async def upload_general_batch(
    files: List[UploadFile] = File(...),
    user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        batch_id = await general_hiring.create_from_upload(
            await _read_uploads(files),
            _uid(user),
            user.name or user.email or "",
            email_key(user.email) or None,
        )
    except general_hiring.UploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _batch_view(batch_id, user)


_STAGED_PREFIX = "talentdesk/uploads"


class _UploadSlot(BaseModel):
    name: str
    size: int = 0
    contentType: str = ""


class _UploadSlotsRequest(BaseModel):
    files: List[_UploadSlot]


class _StagedFile(BaseModel):
    name: str
    uri: str


class _StagedFilesRequest(BaseModel):
    files: List[_StagedFile]


def _staging_prefix(user: AuthenticatedUser) -> str:
    import hashlib

    who = (user.user_id or user.email or "anonymous").strip().lower()
    return f"{_STAGED_PREFIX}/{hashlib.sha256(who.encode('utf-8')).hexdigest()[:24]}/"


@router.post("/batches/upload-slots")
async def general_upload_slots(req: _UploadSlotsRequest, user: AuthenticatedUser = Depends(get_current_user)):
    if not req.files or len(req.files) > 500:
        raise HTTPException(status_code=400, detail="Send between 1 and 500 files.")
    if sum(max(0, f.size) for f in req.files) > _GENERAL_UPLOAD_LIMIT:
        raise HTTPException(status_code=413, detail="The files are larger than 200 MB together; upload them in parts.")
    folder = f"{_staging_prefix(user)}{uuid4().hex}/"
    slots = []
    for n, f in enumerate(req.files):
        safe = (
            "".join(ch if ch.isalnum() or ch in "._- " else "_" for ch in Path(f.name or "file").name)[:120] or "file"
        )
        content_type = (f.contentType or "").strip() or "application/octet-stream"
        signed = await asyncio.to_thread(storage.signed_put_url, f"{folder}{n:03d}_{safe}", content_type)
        if not signed:
            return {"direct": False, "files": []}
        url, uri = signed
        slots.append({"name": f.name, "url": url, "uri": uri, "contentType": content_type})
    return {"direct": True, "files": slots}


async def _read_staged(files: List[_StagedFile], user: AuthenticatedUser) -> List[tuple]:
    bucket = storage.get_default_bucket()
    prefix = _staging_prefix(user)
    out, total = [], 0
    for f in files:
        key = storage.blob_key_from_uri(f.uri, bucket)
        if not key or not key.startswith(prefix) or ".." in key:
            raise HTTPException(status_code=400, detail=f"{f.name} was not uploaded through this page.")
        raw = await asyncio.to_thread(storage.download_bytes, f.uri)
        if not raw:
            raise HTTPException(status_code=400, detail=f"{f.name} did not reach storage; upload it again.")
        total += len(raw)
        if total > _GENERAL_UPLOAD_LIMIT:
            raise HTTPException(
                status_code=413, detail="The files are larger than 200 MB together; upload them in parts."
            )
        out.append((f.name or "file", raw))
    return out


async def _drop_staged(files: List[_StagedFile]) -> None:
    for f in files:
        try:
            await asyncio.to_thread(storage.delete_uri, f.uri)
        except Exception:  # noqa: BLE001 - a staged copy left behind is harmless
            logger.info("staged upload %s not deleted", f.name)


@router.post("/batches/from-uploads")
async def general_batch_from_uploads(req: _StagedFilesRequest, user: AuthenticatedUser = Depends(get_current_user)):
    if not req.files:
        raise HTTPException(status_code=400, detail="No workbook or CV file was received.")
    try:
        batch_id = await general_hiring.create_from_upload(
            await _read_staged(req.files, user),
            _uid(user),
            user.name or user.email or "",
            email_key(user.email) or None,
        )
    except general_hiring.UploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _drop_staged(req.files)
    return await _batch_view(batch_id, user)


@router.post("/batches/{batch_id}/files/from-uploads")
async def add_general_batch_uploads(
    batch_id: str,
    req: _StagedFilesRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    if not req.files:
        raise HTTPException(status_code=400, detail="No workbook or CV file was received.")
    try:
        result = await general_hiring.add_to_batch(batch_id, await _read_staged(req.files, user), _uid(user))
    except general_hiring.UploadError as exc:
        raise HTTPException(status_code=404 if str(exc) == "Batch not found" else 400, detail=str(exc)) from exc
    await _drop_staged(req.files)
    return {**result, "batch": await _batch_view(batch_id, user)}


@router.post("/batches/{batch_id}/files")
async def add_general_batch_files(
    batch_id: str,
    files: List[UploadFile] = File(...),
    user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        result = await general_hiring.add_to_batch(batch_id, await _read_uploads(files), _uid(user))
    except general_hiring.UploadError as exc:
        raise HTTPException(status_code=404 if str(exc) == "Batch not found" else 400, detail=str(exc)) from exc
    return {**result, "batch": await _batch_view(batch_id, user)}


@router.patch("/batches/{batch_id}")
async def rename_batch(
    batch_id: str,
    req: RenameBatchRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    name = " ".join(req.name.split())
    if not name or not await general_hiring_store.rename_batch(batch_id, name, _uid(user)):
        raise HTTPException(status_code=404, detail="Batch not found")
    return await _batch_view(batch_id, user)


async def _general_batch_or_404(batch_id: str, user: AuthenticatedUser) -> dict:
    batch = await general_hiring_store.batch_row(batch_id, _uid(user))
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    return batch


def _position_changes(req: PositionRequest) -> dict:
    return {
        k: v
        for k, v in {
            "designation": req.designation,
            "code": req.code,
            "section": req.section,
            "minDegree": req.min_degree,
            "minExperience": req.min_experience,
        }.items()
        if v is not None
    }


@router.post("/batches/{batch_id}/positions")
async def add_batch_position(
    batch_id: str,
    req: PositionRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    await _general_batch_or_404(batch_id, user)
    changes = _position_changes(req)
    if not (changes.get("designation") or "").strip():
        raise HTTPException(status_code=400, detail="A position needs a designation.")
    await general_hiring_store.add_positions(batch_id, [dict(changes, source="user")])
    return await _batch_view(batch_id, user)


@router.patch("/batches/{batch_id}/positions/{position_id}")
async def update_batch_position(
    batch_id: str,
    position_id: str,
    req: PositionRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    await _general_batch_or_404(batch_id, user)
    before = await general_hiring_store.position(batch_id, position_id)
    if not before:
        raise HTTPException(status_code=404, detail="Position not found")
    changes = _position_changes(req)
    if "designation" in changes and not changes["designation"].strip():
        raise HTTPException(status_code=400, detail="A position needs a designation.")
    after = await general_hiring_store.update_position(batch_id, position_id, changes)
    if after and (
        after["minDegree"] != before["minDegree"]
        or after["minExperience"] != before["minExperience"]
        or after["designation"] != before["designation"]
    ):
        await general_hiring.start_recheck(batch_id, position_id=position_id)
    return await _batch_view(batch_id, user)


@router.delete("/batches/{batch_id}/positions/{position_id}")
async def delete_batch_position(
    batch_id: str,
    position_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    await _general_batch_or_404(batch_id, user)
    deleted = await general_hiring_store.delete_position(batch_id, position_id)
    if deleted is None:
        raise HTTPException(status_code=404, detail="Position not found")
    if deleted is False:
        raise HTTPException(status_code=409, detail="Move this position's candidates to another position first.")
    return await _batch_view(batch_id, user)


@router.patch("/batches/{batch_id}/cvs/{cv_id}/position")
async def move_batch_candidate(
    batch_id: str,
    cv_id: str,
    req: MoveCandidateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    await _general_batch_or_404(batch_id, user)
    if not await general_hiring_store.move_candidate(batch_id, cv_id, req.position_id):
        raise HTTPException(status_code=404, detail="Candidate or position not found")
    await general_hiring.start_recheck(batch_id, cv_ids=[cv_id])
    return await _batch_view(batch_id, user)


@router.get("/batches/{batch_id}/workbook")
async def download_batch_workbook(
    batch_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        data, name = await general_hiring.download(batch_id, _uid(user))
    except general_hiring.UploadError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    mime = (
        "application/vnd.ms-excel.sheet.macroEnabled.12"
        if name.endswith(".xlsm")
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return Response(content=data, media_type=mime, headers={"Content-Disposition": _attachment_header(name)})


@router.get("/batches/{batch_id}")
async def get_batch_detail(
    batch_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    batch = await _batch_view(batch_id, user)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    return batch


class ShareBody(BaseModel):
    role: Literal["editor", "viewer"]


async def _share_list(batch_id: str, user: AuthenticatedUser) -> dict:
    batch = await _general_batch_or_404(batch_id, user)
    return {
        "owner": {"email": batch.get("created_by_email") or "", "name": batch.get("created_by") or ""},
        "shares": [
            {"email": s["email"], "name": s["name"] or "", "role": s["role"], "sharedAt": iso_time(s["shared_at"])}
            for s in await team_store.batch_shares(batch_id)
        ],
    }


@router.get("/batches/{batch_id}/shares")
async def list_batch_shares(batch_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    return await _share_list(batch_id, user)


@router.put("/batches/{batch_id}/shares/{email}")
async def share_batch(
    batch_id: str,
    email: str,
    body: ShareBody,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    await _general_batch_or_404(batch_id, user)
    try:
        await team.share_batch(batch_id, email, body.role, email_key(user.email))
    except team.TeamError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await audit_trail.record(
        request,
        user,
        "batch.shared",
        entity_type="batch",
        entity_id=batch_id,
        after={"email": email_key(email), "role": body.role},
    )
    return await _share_list(batch_id, user)


@router.delete("/batches/{batch_id}/shares/{email}")
async def unshare_batch(
    batch_id: str, email: str, request: Request, user: AuthenticatedUser = Depends(get_current_user)
):
    await _general_batch_or_404(batch_id, user)
    try:
        await team.unshare_batch(batch_id, email)
    except team.TeamError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await audit_trail.record(
        request, user, "batch.unshared", entity_type="batch", entity_id=batch_id, before={"email": email_key(email)}
    )
    return await _share_list(batch_id, user)


@router.post("/batches/{batch_id}/cvs")
async def upload_batch_cvs(
    batch_id: str,
    files: List[UploadFile] = File(...),
    user: AuthenticatedUser = Depends(get_current_user),
):
    batch = await database.get_batch_detail(batch_id, owner_user_id=_uid(user))
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    results = []
    for f in files:
        filename = f.filename or "cv.pdf"
        ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in SUPPORTED_EXTENSIONS:
            raise HTTPException(status_code=400, detail=f"Unsupported file type: {filename}")
        raw = await f.read()
        created = await extraction.process_cv_upload(batch_id, filename, raw)
        results.append(created)
    return {"uploaded": results}


@router.post("/batches/{batch_id}/rerun-failed")
async def rerun_failed_cvs(
    batch_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    batch = await database.get_batch_detail(batch_id, owner_user_id=_uid(user))
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    if batch.get("source"):
        result = await general_hiring.rerun_failed(batch_id)
    else:
        result = await extraction.rerun_failed_cvs(batch_id, _uid(user))
    return {**result, "batch": await _batch_view(batch_id, user)}


@router.get("/batches/{batch_id}/cvs/{cv_id}/review")
async def get_cv_review(
    batch_id: str,
    cv_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    cv = await database.get_cv_review(batch_id, cv_id, owner_user_id=_uid(user))
    if not cv:
        raise HTTPException(status_code=404, detail="CV not found")
    if cv.get("pdfUri") and await extraction.fill_missing_field_boxes(
        cv["pdfUri"], cv.get("layout") or [], cv["sections"]
    ):
        await database.save_cv_sections(batch_id, cv_id, cv["sections"])
    cv.pop("layout", None)
    return cv


@router.get("/batches/{batch_id}/cvs/{cv_id}/document")
async def stream_cv_document(
    batch_id: str,
    cv_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    cv = await database.get_cv_review(batch_id, cv_id, owner_user_id=_uid(user))
    if not cv or not cv.get("pdfUri"):
        raise HTTPException(status_code=404, detail="CV PDF not found")
    data = storage.download_bytes(cv["pdfUri"])
    if not data:
        raise HTTPException(status_code=404, detail="CV file bytes unavailable")
    return Response(content=data, media_type="application/pdf")


@router.patch("/batches/{batch_id}/cvs/{cv_id}/fields")
async def update_cv_field(
    batch_id: str,
    cv_id: str,
    req: UpdateCvFieldRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    current = await database.get_cv_review(batch_id, cv_id, _uid(user))
    updated = await database.update_cv_field(
        batch_id, cv_id, req.section_id, req.field_key, req.value, owner_user_id=_uid(user)
    )
    if not updated:
        raise HTTPException(status_code=404, detail="CV not found")
    field = {"section": req.section_id, "field": req.field_key}
    await audit_trail.record(
        request,
        user,
        "cv.field_edited",
        entity_type="cv",
        entity_id=cv_id,
        parent_id=batch_id,
        before={**field, "value": audit.section_field((current or {}).get("sections"), req.section_id, req.field_key)},
        after={**field, "value": req.value},
    )
    return updated


@router.post("/batches/{batch_id}/cvs/{cv_id}/confirm")
async def confirm_cv_profile(
    batch_id: str,
    cv_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    updated = await database.confirm_cv_profile(batch_id, cv_id, owner_user_id=_uid(user))
    if not updated:
        raise HTTPException(status_code=404, detail="CV not found")
    return updated


@router.post("/batches/{batch_id}/cvs/{cv_id}/highlight", response_model=HighlightResponse)
async def highlight_cv_section(
    batch_id: str,
    cv_id: str,
    req: HighlightRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    res = await extraction.highlight_cv_target(
        batch_id=batch_id,
        cv_id=cv_id,
        section_id=req.section_id,
        field_key=req.field_key,
        query=req.query,
        page_hint=req.page_hint,
        owner_user_id=_uid(user),
    )
    return HighlightResponse(**res)


@router.delete("/batches/{batch_id}")
async def delete_batch(
    batch_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    current = await database.get_batch_detail(batch_id, _uid(user))
    if not await database.delete_batch(batch_id, owner_user_id=_uid(user)):
        raise HTTPException(status_code=404, detail="Batch not found")
    snapshot = audit.compact(current, audit.BATCH_KEYS) or {"id": batch_id}
    snapshot["cvCount"] = len((current or {}).get("cvs") or [])
    await audit_trail.record(request, user, "batch.deleted", entity_type="batch", entity_id=batch_id, before=snapshot)
    await asyncio.to_thread(storage.delete_prefix, f"batches/{batch_id}")
    return {"deleted": True, "id": batch_id}


@router.delete("/batches/{batch_id}/cvs/{cv_id}")
async def delete_batch_cv(
    batch_id: str,
    cv_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    current = await database.get_cv_review(batch_id, cv_id, _uid(user))
    deleted = await database.delete_cv(batch_id, cv_id, owner_user_id=_uid(user))
    if deleted is None:
        raise HTTPException(status_code=404, detail="CV not found")
    await audit_trail.record(
        request,
        user,
        "cv.deleted",
        entity_type="cv",
        entity_id=cv_id,
        parent_id=batch_id,
        before=audit.compact(current, audit.CV_KEYS) or {"id": cv_id},
    )
    await asyncio.to_thread(storage.delete_uri, deleted.get("pdfUri"))
    return {"deleted": True, "id": cv_id}


@router.post("/batches/{batch_id}/compare")
async def compare_candidates(
    batch_id: str,
    req: CompareCvsRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    batch = await database.get_batch_detail(batch_id, owner_user_id=_uid(user))
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    selected = set(req.cv_ids)
    candidates = [c for c in batch["cvsList"] if not selected or c["id"] in selected]
    return {"batchId": batch_id, "candidates": candidates}


_ANNOUNCEMENT_EXTS = file_types.PREVIEWABLE_EXTENSIONS
_DOCUMENT_EXTS = file_types.DOCUMENT_EXTENSIONS


def _attachment_header(name: str) -> str:
    from urllib.parse import quote

    plain = "".join(ch if 32 <= ord(ch) < 127 and ch not in '"\\' else "_" for ch in name) or "document"
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name)}"


@router.get("/jobs")
async def list_local_hiring_jobs(user: AuthenticatedUser = Depends(get_current_user)):
    seen = await team.visible(await team.access_for(user))
    return {"jobs": await database.list_jobs(owner_user_id=_uid(user), viewer=_viewer(user), visible=seen)}


@router.post("/announcements/extract")
async def extract_local_hiring_announcement(
    file: UploadFile = File(...),
    user: AuthenticatedUser = Depends(get_current_user),
):
    filename = file.filename or "announcement.png"
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in _ANNOUNCEMENT_EXTS:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {filename}")
    raw = await file.read()
    extracted = await extraction.extract_job_announcement_from_file(filename, raw, file.content_type or "")
    return extracted


@router.get("/announcements/preview")
async def preview_announcement_file(
    uri: str = Query(...),
    mime: str = Query("image/png"),
    as_image: bool = Query(True),
    user: AuthenticatedUser = Depends(get_current_user),
):
    if not uri or "announcements/" not in uri:
        raise HTTPException(status_code=400, detail="Invalid announcement uri")
    raw = storage.download_bytes(uri)
    if not raw:
        raise HTTPException(status_code=404, detail="Announcement file not found")
    if as_image and (mime == "application/pdf" or uri.lower().endswith(".pdf")):
        import fitz

        doc = fitz.open(stream=raw, filetype="pdf")
        try:
            if len(doc) > 0:
                pix = doc[0].get_pixmap(matrix=fitz.Matrix(2.0, 2.0))
                return Response(content=pix.tobytes("png"), media_type="image/png")
        finally:
            doc.close()
    return Response(content=raw, media_type=mime)


@router.post("/jobs")
async def create_local_hiring_job(
    req: CreateJobAnnouncementRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    bilingual = await extraction.bilingualize_job_payload(req.model_dump())
    return await database.create_job(bilingual, owner_user_id=_uid(user))


@router.get("/jobs/export")
async def export_local_hiring_applicants(user: AuthenticatedUser = Depends(get_current_user)):
    import csv

    header = [
        "Reference",
        "Job",
        "Applicant",
        "Civil ID",
        "Specialization",
        "Institution",
        "GPA",
        "Applied",
        "AI match",
        "Match %",
        "Status",
        "Status in Oracle",
    ]

    seen = await team.visible(await team.access_for(user))

    async def rows():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(header)
        yield "\ufeff" + buffer.getvalue()
        async for row in database.export_applicant_rows(_uid(user), visible=seen):
            buffer.seek(0)
            buffer.truncate(0)
            writer.writerow(["" if v is None else v for v in row])
            yield buffer.getvalue()

    return StreamingResponse(
        rows(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="local-hiring-applicants.csv"'},
    )


@router.get("/jobs/{job_id}")
async def get_local_hiring_job(
    job_id: str,
    page: int = Query(1, ge=1),
    size: int = Query(10, ge=1, le=200),
    match: str = Query(""),
    q: str = Query("", max_length=SEARCH_MAX_LENGTH),
    stage: str = Query(""),
    user: AuthenticatedUser = Depends(get_current_user),
):
    if match and match not in MATCH_FILTERS:
        raise HTTPException(status_code=400, detail=f"Unknown AI match: {match}")
    if stage and stage not in STAGE_FILTERS:
        raise HTTPException(status_code=400, detail=f"Unknown stage: {stage}")
    seen = await team.visible(await team.access_for(user))
    job = await database.get_job(
        job_id,
        owner_user_id=_uid(user),
        offset=(page - 1) * size,
        limit=size,
        match=match or None,
        q=q or None,
        stage=stage or None,
        viewer=_viewer(user),
        visible=seen,
        insights=True,
    )
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@router.delete("/jobs/{job_id}")
async def delete_local_hiring_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    current = await database.get_job_summary(job_id, owner_user_id=_uid(user))
    deleted = await database.delete_job(job_id, owner_user_id=_uid(user))
    if not deleted:
        raise HTTPException(status_code=404, detail="Job not found")
    snapshot = audit.compact(current, audit.JOB_KEYS) or {"id": job_id}
    snapshot["applicantStats"] = (current or {}).get("applicantStats")
    await audit_trail.record(request, user, "job.deleted", entity_type="job", entity_id=job_id, before=snapshot)
    await asyncio.to_thread(storage.delete_prefix, f"applicants/{job_id}")
    await asyncio.to_thread(storage.delete_uri, deleted.get("announcementImageUri"))
    extraction.forget_cached_locations(f"applicants/{job_id}/")
    return {"deleted": True, "id": job_id}


_BROWSER_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "image/avif"})


async def _job_announcement(job_id: str, user: AuthenticatedUser) -> tuple[str, str, str]:
    return _announcement_file(await database.get_job_summary(job_id, owner_user_id=_uid(user)))


def _announcement_file(job: dict | None) -> tuple[str, str, str]:
    if not job or not job.get("announcementImageUri"):
        raise HTTPException(status_code=404, detail="This job has no announcement document")
    uri = job["announcementImageUri"]
    name = f"{job.get('referenceCode') or 'announcement'}{Path(uri).suffix}"
    return uri, name, job.get("announcementMimeType") or ""


def _first_page_png(pdf: bytes) -> bytes:
    import fitz

    doc = fitz.open(stream=pdf, filetype="pdf")
    try:
        if len(doc) == 0:
            raise file_types.PreviewError("The document has no pages.")
        return doc[0].get_pixmap(matrix=fitz.Matrix(2.0, 2.0)).tobytes("png")
    finally:
        doc.close()


@router.get("/jobs/{job_id}/announcement")
async def get_local_hiring_job_announcement_image(
    job_id: str,
    as_image: bool = Query(True),
    as_pdf: bool = Query(False),
    user: AuthenticatedUser = Depends(get_current_user),
):
    job = await database.get_job_summary(job_id, owner_user_id=_uid(user))
    if job and advert.can_generate(job):
        try:
            pdf = await advert.render_pdf(job, await local_hiring_store.job_description(job_id))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Advert for job %s could not be built", job_id)
            raise HTTPException(status_code=503, detail="The advert could not be built right now. Try again.") from exc
        if as_image and not as_pdf:
            return Response(content=await asyncio.to_thread(_first_page_png, pdf), media_type="image/png")
        return Response(content=pdf, media_type="application/pdf")
    uri, name, mime = _announcement_file(job)
    if as_pdf or not as_image:
        return await _stored_file_response(uri, name, as_pdf=as_pdf, mime_hint=mime)
    raw = await asyncio.to_thread(storage.download_bytes, uri)
    if not raw:
        raise HTTPException(status_code=404, detail="The announcement's file is missing from storage")
    kind = file_types.sniff(raw, name)
    if kind.mime in _BROWSER_IMAGE_MIMES:
        return Response(content=raw, media_type=kind.mime)
    try:
        pdf = raw if kind.family == "pdf" else await asyncio.to_thread(conversion.to_pdf, raw, name)
        png = await asyncio.to_thread(_first_page_png, pdf)
    except Exception as exc:
        raise HTTPException(status_code=415, detail="This announcement cannot be shown as a picture.") from exc
    return Response(content=png, media_type="image/png")


@router.get("/jobs/{job_id}/announcement/preview")
async def get_local_hiring_job_announcement_preview_html(
    job_id: str,
    sheet: int = Query(0, ge=0, le=1000),
    user: AuthenticatedUser = Depends(get_current_user),
):
    uri, name, _mime = await _job_announcement(job_id, user)
    return await _office_preview(uri, name, sheet)


@router.post("/jobs/{job_id}/applicants")
async def create_local_hiring_applicant(
    job_id: str,
    req: CreateApplicantRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    created = await database.create_applicant(job_id, req.model_dump(), owner_user_id=_uid(user))
    if not created:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"applicant": created}


@router.post("/jobs/{job_id}/applicants/from-files")
async def create_local_hiring_applicant_from_files(
    job_id: str,
    files: List[UploadFile] = File(...),
    user: AuthenticatedUser = Depends(get_current_user),
):
    job = await database.get_job_summary(job_id, owner_user_id=_uid(user))
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if not files:
        raise HTTPException(status_code=400, detail="At least one file is required")

    files_data: List[tuple[str, bytes, str]] = []
    for f in files:
        filename = f.filename or "document.png"
        ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        raw = await f.read()
        if ext == ".zip":
            try:
                with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                    for info in zf.infolist():
                        if info.is_dir() or "__MACOSX" in info.filename:
                            continue
                        inner_name = Path(info.filename).name
                        if not inner_name or inner_name.startswith("."):
                            continue
                        inner_ext = "." + inner_name.rsplit(".", 1)[-1].lower() if "." in inner_name else ""
                        if inner_ext in _DOCUMENT_EXTS:
                            files_data.append((inner_name, zf.read(info.filename), ""))
            except zipfile.BadZipFile:
                raise HTTPException(status_code=400, detail=f"Invalid ZIP file: {filename}")
        elif ext in _DOCUMENT_EXTS:
            files_data.append((filename, raw, f.content_type or ""))
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported file type: {filename}")

    if not files_data:
        raise HTTPException(
            status_code=400, detail="No supported documents (PDF, images or Word files) found in uploaded files"
        )

    created = await extraction.create_applicant_from_files(job, files_data)
    if not created:
        raise HTTPException(status_code=500, detail="Failed to process applicant files")
    return {"applicant": created}


@router.get("/jobs/{job_id}/applicants/{applicant_id}")
async def get_local_hiring_applicant(
    job_id: str,
    applicant_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    uid = _uid(user)
    job = await database.get_job_summary(job_id, owner_user_id=uid)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    app = await database.get_applicant(job_id, applicant_id, owner_user_id=uid)
    if not app:
        raise HTTPException(status_code=404, detail="Applicant not found")
    if job.get("source") == "hr":
        major = ((app.get("hrState") or {}).get("gpa") or {}).get("qualificationMajor")
        app["specializations"] = specializations.for_applicant(
            await local_hiring_store.job_specializations(job_id), major
        )
    return {"job": _applicant_page_job(job), "applicant": app}


_APPLICANT_PAGE_JOB_KEYS = (
    "id",
    "referenceCode",
    "campaignTitle",
    "campaignTitleAr",
    "subtitle",
    "titleAr",
    "source",
    "hrAdvertId",
    "hrVacancyId",
    "department",
    "applicationPeriod",
    "applicationPeriodAr",
    "announcementGenerated",
)


def _applicant_page_job(job: dict) -> dict:
    out = {key: job.get(key) for key in _APPLICANT_PAGE_JOB_KEYS}
    out["requirements"] = job.get("requirements") or []
    out["requiredDocuments"] = job.get("requiredDocuments") or []
    out["hasAnnouncement"] = bool(job.get("announcementImageUri")) or bool(job.get("announcementGenerated"))
    return out


@router.post("/jobs/{job_id}/applicants/{applicant_id}/documents/{doc_id}")
async def upload_local_hiring_applicant_document(
    job_id: str,
    applicant_id: str,
    doc_id: str,
    file: UploadFile = File(...),
    user: AuthenticatedUser = Depends(get_current_user),
):
    filename = file.filename or "document.png"
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in _DOCUMENT_EXTS:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {filename}")

    uid = _uid(user)
    job = await database.get_job_summary(job_id, owner_user_id=uid)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    app = await database.get_applicant(job_id, applicant_id, owner_user_id=uid)
    if not app:
        raise HTTPException(status_code=404, detail="Applicant not found")

    raw = await file.read()
    updated_app = await extraction.scan_and_evaluate_applicant_document(
        job, app, doc_id, filename, raw, file.content_type or "", owner_user_id=uid
    )
    return {"applicant": updated_app}


@router.get("/jobs/{job_id}/applicants/{applicant_id}/documents/{doc_id}/file")
async def get_local_hiring_applicant_document_file(
    job_id: str,
    applicant_id: str,
    doc_id: str,
    as_image: bool = Query(True),
    as_pdf: bool = Query(False),
    download: bool = Query(False),
    user: AuthenticatedUser = Depends(get_current_user),
):
    app = await database.get_applicant(job_id, applicant_id, owner_user_id=_uid(user))
    if not app:
        raise HTTPException(status_code=404, detail="Applicant not found")
    att = next((a for a in (app.get("attachments") or []) if a.get("id") == doc_id), None)
    if not att:
        att = next((a for a in (app.get("extraAttachments") or []) if a.get("id") == doc_id), None)
    if not att:
        raise HTTPException(status_code=404, detail="Document not found")
    return await _stored_file_response(
        att.get("fileUri"),
        str(att.get("fileName") or "document"),
        as_pdf=as_pdf,
        download=download,
        as_image=as_image,
        mime_hint=att.get("mimeType") or "",
    )


_OFFICE_PREVIEW_CACHE: dict = {}
_OFFICE_PREVIEW_CACHE_SIZE = 48


async def _office_preview(file_uri: str | None, name: str, sheet: int) -> dict:
    from talentdesk.application.ports.documents import office_preview

    if not file_uri:
        raise HTTPException(status_code=404, detail="No file has been received for this document yet")
    raw = await asyncio.to_thread(storage.download_bytes, file_uri)
    if not raw:
        raise HTTPException(status_code=404, detail="The document's file is missing from storage")
    kind = file_types.sniff(raw, name)
    if kind.family not in ("sheet", "word"):
        raise HTTPException(status_code=400, detail="Only Excel and Word files are shown as HTML.")
    key = (file_uri, sheet if kind.family == "sheet" else None)
    cached = _OFFICE_PREVIEW_CACHE.get(key)
    if cached is not None:
        return cached
    named = name if Path(name or "").suffix.lower() == kind.ext else f"{name or 'document'}{kind.ext}"
    try:
        if kind.family == "sheet":
            sheets, html = await asyncio.to_thread(office_preview.sheet_html, raw, named, sheet)
            preview = {"sheets": sheets, "html": html, "sheetIndex": sheet}
        else:
            preview = {"html": await asyncio.to_thread(office_preview.word_html, raw, named)}
    except Exception as exc:
        logger.warning("HTML preview of %s failed: %s", named, exc)
        raise HTTPException(status_code=422, detail="This file could not be shown here. You can download it instead.")
    if len(_OFFICE_PREVIEW_CACHE) >= _OFFICE_PREVIEW_CACHE_SIZE:
        _OFFICE_PREVIEW_CACHE.pop(next(iter(_OFFICE_PREVIEW_CACHE)))
    _OFFICE_PREVIEW_CACHE[key] = preview
    return preview


@router.get("/jobs/{job_id}/applicants/{applicant_id}/documents/{doc_id}/preview")
async def get_local_hiring_applicant_document_preview_html(
    job_id: str,
    applicant_id: str,
    doc_id: str,
    sheet: int = Query(0, ge=0, le=1000),
    user: AuthenticatedUser = Depends(get_current_user),
):
    app = await database.get_applicant(job_id, applicant_id, owner_user_id=_uid(user))
    if not app:
        raise HTTPException(status_code=404, detail="Applicant not found")
    att = next(
        (a for a in [*(app.get("attachments") or []), *(app.get("extraAttachments") or [])] if a.get("id") == doc_id),
        None,
    )
    if not att:
        raise HTTPException(status_code=404, detail="Document not found")
    return await _office_preview(att.get("fileUri"), str(att.get("fileName") or "document"), sheet)


@router.get("/onboarding/candidates/{candidate_id}/documents/{doc_id}/preview")
async def get_onboarding_document_preview_html(
    candidate_id: str,
    doc_id: str,
    sheet: int = Query(0, ge=0, le=1000),
    user: AuthenticatedUser = Depends(get_current_user),
):
    doc = await onboarding.document_file(candidate_id, doc_id, owner_user_id=_uid(user))
    if not doc:
        raise HTTPException(status_code=404, detail="Candidate or document not found")
    return await _office_preview(doc.get("fileUri"), str(doc.get("fileName") or doc_id), sheet)


async def _stored_file_response(
    file_uri: str | None,
    name: str,
    *,
    as_pdf: bool = False,
    download: bool = False,
    as_image: bool = False,
    mime_hint: str = "",
) -> Response:
    if not file_uri:
        raise HTTPException(status_code=404, detail="No file has been received for this document yet")
    raw = await asyncio.to_thread(storage.download_bytes, file_uri)
    if not raw:
        raise HTTPException(status_code=404, detail="The document's file is missing from storage")
    if as_pdf:
        try:
            pdf = await asyncio.to_thread(conversion.to_pdf, raw, name)
        except file_types.PreviewError as exc:
            raise HTTPException(status_code=415, detail=str(exc)) from exc
        return Response(content=pdf, media_type="application/pdf")
    kind = file_types.sniff(raw, name)
    mime = kind.mime if kind.family != "unknown" else (mime_hint or "application/octet-stream")
    if download:
        if not Path(name).suffix and kind.ext:
            name += kind.ext
        return Response(content=raw, media_type=mime, headers={"Content-Disposition": _attachment_header(name)})
    if as_image and kind.family == "pdf":
        import fitz

        doc = fitz.open(stream=raw, filetype="pdf")
        try:
            if len(doc) > 0:
                pix = doc[0].get_pixmap(matrix=fitz.Matrix(2.0, 2.0))
                return Response(content=pix.tobytes("png"), media_type="image/png")
        finally:
            doc.close()
    return Response(content=raw, media_type=mime)


@router.get("/jobs/{job_id}/applicants/{applicant_id}/documents/{doc_id}/highlights")
async def get_local_hiring_applicant_document_highlights(
    job_id: str,
    applicant_id: str,
    doc_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    app = await database.get_applicant(job_id, applicant_id, owner_user_id=_uid(user))
    if not app:
        raise HTTPException(status_code=404, detail="Applicant not found")
    return await extraction.get_applicant_document_highlights(app, doc_id)


@router.post("/jobs/{job_id}/applicants/{applicant_id}/approve")
async def approve_local_hiring_applicant(
    job_id: str,
    applicant_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    current = await database.get_applicant(job_id, applicant_id, owner_user_id=_uid(user))
    if not current:
        raise HTTPException(status_code=404, detail="Applicant not found")
    if current.get("source") == "hr":
        raise HTTPException(status_code=409, detail=SCREENER_PANEL_ONLY)
    updated = await database.approve_applicant(job_id, applicant_id, owner_user_id=_uid(user))
    if not updated:
        raise HTTPException(status_code=404, detail="Applicant not found")
    before, after = audit.changes(
        audit.compact(current, audit.APPLICANT_KEYS), audit.compact(updated, audit.APPLICANT_KEYS)
    )
    await audit_trail.record(
        request,
        user,
        "applicant.approved",
        entity_type="applicant",
        entity_id=applicant_id,
        parent_id=job_id,
        before=before,
        after=after,
    )
    return {"applicant": updated}


class FindingCommentRequest(BaseModel):
    text: str


class FindingVerifyRequest(BaseModel):
    verified: bool


FINDING_COMMENT_MAX = 2000


def _finding_keys(job: dict, app: dict) -> set:
    keys = {r.get("id") for r in job.get("requirements") or []}
    keys |= {d.get("id") for d in job.get("requiredDocuments") or []}
    keys |= {r.get("id") for r in app.get("requirements") or []}
    keys |= {a.get("id") for a in (app.get("attachments") or []) + (app.get("extraAttachments") or [])}
    return {k for k in keys if k}


async def _finding_target(job_id: str, applicant_id: str, key: str, user: AuthenticatedUser) -> None:
    uid = _uid(user)
    job = await database.get_job_summary(job_id, owner_user_id=uid)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    app = await database.get_applicant(job_id, applicant_id, owner_user_id=uid)
    if not app:
        raise HTTPException(status_code=404, detail="Applicant not found")
    if key not in _finding_keys(job, app):
        raise HTTPException(status_code=404, detail="Finding not found")


def _finding_author(user: AuthenticatedUser) -> dict:
    email = (user.email or "").strip()
    return {
        "by": (user.name or "").strip() or email or "Unknown",
        "email": email,
        "at": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/jobs/{job_id}/applicants/{applicant_id}/findings/{key}/comments")
async def comment_on_finding(
    job_id: str,
    applicant_id: str,
    key: str,
    body: FindingCommentRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Write a comment first")
    if len(text) > FINDING_COMMENT_MAX:
        raise HTTPException(status_code=400, detail=f"A comment is at most {FINDING_COMMENT_MAX} characters")
    await _finding_target(job_id, applicant_id, key, user)
    comment = {"id": uuid4().hex[:12], **_finding_author(user), "text": text}

    def add(review: dict) -> dict:
        review["comments"] = [*review["comments"], comment]
        return review

    updated = await database.update_finding_review(job_id, applicant_id, key, add, owner_user_id=_uid(user))
    if not updated:
        raise HTTPException(status_code=404, detail="Applicant not found")
    await audit_trail.record(
        request,
        user,
        "finding.commented",
        entity_type="applicant",
        entity_id=applicant_id,
        parent_id=job_id,
        details={"finding": key, "commentId": comment["id"], "text": text},
    )
    return {"applicant": updated}


@router.post("/jobs/{job_id}/applicants/{applicant_id}/findings/{key}/verify")
async def verify_finding(
    job_id: str,
    applicant_id: str,
    key: str,
    body: FindingVerifyRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    await _finding_target(job_id, applicant_id, key, user)
    mark = _finding_author(user) if body.verified else None

    def set_mark(review: dict) -> dict:
        review["verified"] = mark
        return review

    updated = await database.update_finding_review(job_id, applicant_id, key, set_mark, owner_user_id=_uid(user))
    if not updated:
        raise HTTPException(status_code=404, detail="Applicant not found")
    await audit_trail.record(
        request,
        user,
        "finding.verified" if body.verified else "finding.unverified",
        entity_type="applicant",
        entity_id=applicant_id,
        parent_id=job_id,
        details={"finding": key, "verified": body.verified},
    )
    return {"applicant": updated}


@router.delete("/jobs/{job_id}/applicants/{applicant_id}")
async def delete_local_hiring_applicant(
    job_id: str,
    applicant_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    current = await database.get_applicant(job_id, applicant_id, owner_user_id=_uid(user))
    deleted = await database.delete_applicant(job_id, applicant_id, owner_user_id=_uid(user))
    if not deleted:
        raise HTTPException(status_code=404, detail="Applicant not found")
    await audit_trail.record(
        request,
        user,
        "applicant.deleted",
        entity_type="applicant",
        entity_id=applicant_id,
        parent_id=job_id,
        before=audit.compact(current, audit.APPLICANT_KEYS) or {"id": applicant_id},
    )
    await asyncio.to_thread(storage.delete_prefix, f"applicants/{job_id}/{applicant_id}")
    extraction.forget_cached_locations(f"applicants/{job_id}/{applicant_id}/")
    return {"deleted": True, "id": applicant_id}


@router.get("/onboarding/candidates")
async def list_onboarding_candidates(user: AuthenticatedUser = Depends(get_current_user)):
    seen = await team.visible(await team.access_for(user))
    candidates = await database.list_onboarding_candidates(owner_user_id=_uid(user))
    return {"candidates": [c for c in candidates if sees_candidate(seen, c)]}


@router.get("/onboarding/candidates/{candidate_id}")
async def get_onboarding_candidate(
    candidate_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    cand = await database.get_onboarding_candidate(candidate_id, owner_user_id=_uid(user))
    if not cand:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return cand


@router.post("/onboarding/candidates/{candidate_id}/documents/{doc_id}/read")
async def read_onboarding_document_again(
    candidate_id: str,
    doc_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        cand = await onboarding.read_again(candidate_id, doc_id, owner_user_id=_uid(user))
    except onboarding.OnboardingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not cand:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return cand


@router.get("/onboarding/candidates/{candidate_id}/documents/{doc_id}/file")
async def get_onboarding_document_file(
    candidate_id: str,
    doc_id: str,
    as_pdf: bool = False,
    download: bool = False,
    user: AuthenticatedUser = Depends(get_current_user),
):
    doc = await onboarding.document_file(candidate_id, doc_id, owner_user_id=_uid(user))
    if not doc:
        raise HTTPException(status_code=404, detail="Candidate or document not found")
    return await _stored_file_response(
        doc.get("fileUri"), doc.get("fileName") or doc_id, as_pdf=as_pdf, download=download
    )


@router.post("/onboarding/candidates/{candidate_id}/discrepancies/resolve")
async def resolve_onboarding_discrepancy(
    candidate_id: str,
    req: ResolveDiscrepancyRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    cand = await onboarding.resolve_discrepancy(candidate_id, req.doc_id, req.field_key, req.choice, _uid(user))
    if not cand:
        raise HTTPException(status_code=404, detail="Candidate not found")
    await audit_trail.record(
        request,
        user,
        "onboarding.discrepancy_resolved",
        entity_type="onboarding_candidate",
        entity_id=candidate_id,
        details={"document": req.doc_id, "field": req.field_key, "choice": req.choice},
    )
    return cand


@router.delete("/onboarding/candidates/{candidate_id}")
async def delete_onboarding_candidate(
    candidate_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    current = await onboarding.get_candidate(candidate_id, _uid(user), read=False)
    if not await database.delete_onboarding_candidate(candidate_id, owner_user_id=_uid(user)):
        raise HTTPException(status_code=404, detail="Candidate not found")
    await audit_trail.record(
        request,
        user,
        "onboarding.candidate_deleted",
        entity_type="onboarding_candidate",
        entity_id=candidate_id,
        before=audit.compact(current, audit.CANDIDATE_KEYS) or {"id": candidate_id},
    )
    return {"deleted": True, "id": candidate_id}


class StartDateRequest(BaseModel):
    startDate: str = ""


@router.put("/onboarding/candidates/{candidate_id}/start-date")
async def set_onboarding_start_date(
    candidate_id: str,
    req: StartDateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    current = await onboarding.get_candidate(candidate_id, _uid(user), read=False)
    try:
        cand = await onboarding.set_start_date(candidate_id, _uid(user), req.startDate)
    except onboarding.OnboardingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not cand:
        raise HTTPException(status_code=404, detail="Candidate not found")
    await audit_trail.record(
        request,
        user,
        "onboarding.start_date_set",
        entity_type="onboarding_candidate",
        entity_id=candidate_id,
        before={"startDate": (current or {}).get("startDate")},
        after={"startDate": cand.get("startDate")},
    )
    return cand


@router.post("/chat", response_model=ChatResponse)
async def chat_with_copilot(
    req: ChatRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    session_id = req.session_id or f"talentdesk-{uuid4().hex[:8]}"
    return await copilot.handle_chat_turn(
        session_id, req.message, req.context, owner_user_id=_uid(user), requested_by=user.email or user.user_id
    )


@router.get("/chat/history")
async def get_chat_history(
    session_id: str = Query(...),
    user: AuthenticatedUser = Depends(get_current_user),
):
    return {
        "session_id": session_id,
        "messages": await database.get_chat_history(session_id, owner_user_id=_uid(user)),
    }


router.include_router(local_hiring_router)
router.include_router(audit_router)


router.include_router(build_talk_router(ApplicantChatAdapter(), scope="applicants"))


for _adapter, _scope in PAGE_CHATS:
    router.include_router(build_talk_router(_adapter, scope=_scope, speech=False))
