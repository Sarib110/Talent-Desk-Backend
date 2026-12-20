from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any, Callable, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from talentdesk.adapters.inbound.http.auth import AuthenticatedUser, get_current_user
from talentdesk.application.assistant.chat.agent import AgentChatAdapter
from talentdesk.application.assistant.chat.attachments import (
    CONTENT_TYPES,
    AttachmentError,
    check_size,
    extract_text,
    file_kind,
    scan,
)
from talentdesk.application.assistant.chat.engine import (
    MAX_ATTACHMENTS,
    MAX_FOCUS_CHARS,
    MAX_QUOTE_CHARS,
    Focus,
    Turn,
    run_turn,
)
from talentdesk.application.assistant.chat.proposals import (
    MAX_EDIT_CHARS,
    ApplyChoice,
    ProposalConflict,
    ProposalInvalid,
    ProposalNeedsConfirmation,
    ProposalNotFound,
    apply_proposal,
    discard_proposal,
    public_proposal,
)
from talentdesk.application.ports.chat_store import CONVERSATION_ROLES, ChatStore, conversations, short_title

MAX_AUDIO_BYTES = 10 * 1024 * 1024
MAX_LOADED_MESSAGES = 1000


class TargetBody(BaseModel):
    key: str
    ref: Optional[str] = None


class FocusBody(BaseModel):
    title: str = Field("", max_length=300)
    text: str = Field("", max_length=MAX_FOCUS_CHARS)


class MessageBody(BaseModel):
    message: str
    conversation_id: Optional[uuid.UUID] = None
    target: Optional[TargetBody] = None
    focus: Optional[FocusBody] = None
    quote: Optional[str] = Field(None, max_length=MAX_QUOTE_CHARS)
    attachment_ids: list[uuid.UUID] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)
    lang: Literal["en", "ar"] = "en"


class ApplyChoiceBody(BaseModel):
    index: int = Field(ge=0)
    text: Optional[str] = Field(None, max_length=MAX_EDIT_CHARS)


class ApplyBody(BaseModel):
    changes: Optional[list[ApplyChoiceBody]] = None
    accept_warnings: bool = False


def _default_llm(adapter: AgentChatAdapter) -> Any:
    from talentdesk.application.ports.llm import language_model, model_name

    model = adapter.model or model_name()
    options: dict[str, Any] = {} if model.startswith("gemini-3") else {"temperature": 0.2}
    if model.startswith("gemini-3") and adapter.thinking_level:
        options["thinking_level"] = adapter.thinking_level
    return language_model().chat_model(model, streaming=True, **options)


def _focus(body: MessageBody) -> Optional[Focus]:
    if not body.focus:
        return None
    title, text = body.focus.title.strip(), body.focus.text.strip()
    return Focus(title=title, text=text) if title or text else None


def _public_message(message: dict, proposals: dict[str, dict]) -> dict:
    meta = message.get("meta") or {}
    out = {
        "id": message["id"],
        "role": message["role"],
        "content": message["content"],
        "created_at": message["created_at"],
    }
    if message["role"] == "user":
        out["target"] = (
            {"key": message["target_key"], "ref": message.get("target_ref")} if message.get("target_key") else None
        )
        out["quote"] = meta.get("quote")
        out["focus_title"] = meta.get("focus_title")
        out["attachment_ids"] = message.get("attachment_ids") or []
    else:
        out["suggestions"] = meta.get("suggestions") or []
        out["sources"] = meta.get("sources") or []
        out["citations"] = meta.get("citations") or []
        out["proposal"] = proposals.get(meta.get("proposal_id"))
        out["unanswered"] = bool(meta.get("unanswered"))
    return out


def build_agent_chat_router(
    adapter: AgentChatAdapter,
    scope: str,
    store: Optional[ChatStore] = None,
    llm_factory: Optional[Callable[[], Any]] = None,
    speech: bool = True,
) -> APIRouter:
    store = store or conversations
    router = APIRouter(tags=[f"{adapter.agent}-talk"])
    base = f"/talk/{scope}/{{record_id}}"
    to_thread = asyncio.to_thread

    async def _open(user: AuthenticatedUser, record_id: str) -> tuple[str, Any]:
        rid = adapter.normalize_record_id(record_id)
        return rid, await to_thread(adapter.check_access, user, rid)

    async def _conversation(rid: str, user: AuthenticatedUser, conversation_id: uuid.UUID) -> dict:
        conversation = await to_thread(store.conversation, adapter.agent, rid, user.user_id, str(conversation_id))
        if not conversation:
            raise HTTPException(status_code=404, detail="Conversation not found.")
        return conversation

    def _spec(key: str, ref: Optional[str]):
        spec = adapter.target(key)
        if spec is None:
            raise HTTPException(status_code=404, detail=f"Unknown target '{key}'.")
        if spec.needs_ref and not ref:
            raise HTTPException(status_code=400, detail=f"Target '{key}' needs a ref naming the item.")
        return spec

    @router.post(f"{base}/messages")
    async def post_message(
        record_id: str,
        body: MessageBody,
        user: AuthenticatedUser = Depends(get_current_user),
    ):
        rid, scope = await _open(user, record_id)
        turn = Turn(
            record_id=rid,
            message=body.message,
            user_id=user.user_id,
            workspace_id=user.workspace_id,
            conversation_id=str(body.conversation_id) if body.conversation_id else None,
            target_key=body.target.key if body.target else None,
            target_ref=body.target.ref if body.target else None,
            focus=_focus(body),
            quote=(body.quote or "").strip() or None,
            attachment_ids=[str(attachment_id) for attachment_id in body.attachment_ids],
            lang=body.lang,
        )
        llm = llm_factory() if llm_factory else _default_llm(adapter)
        return StreamingResponse(
            run_turn(adapter, store, scope, turn, llm),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.get(f"{base}/conversations")
    async def get_conversations(record_id: str, user: AuthenticatedUser = Depends(get_current_user)):
        rid, _ = await _open(user, record_id)
        return {"conversations": await to_thread(store.conversations, adapter.agent, rid, user.user_id)}

    @router.get(f"{base}/conversations/{{conversation_id}}")
    async def get_conversation(
        record_id: str,
        conversation_id: uuid.UUID,
        user: AuthenticatedUser = Depends(get_current_user),
    ):
        rid, _ = await _open(user, record_id)
        conversation = await _conversation(rid, user, conversation_id)
        stored = await to_thread(store.messages, conversation["id"], MAX_LOADED_MESSAGES)
        shown = [message for message in stored if message["role"] in CONVERSATION_ROLES]
        proposal_ids = [m["meta"]["proposal_id"] for m in shown if (m.get("meta") or {}).get("proposal_id")]
        rows = await to_thread(store.proposals, adapter.agent, rid, proposal_ids)
        proposals = {row["id"]: public_proposal(row) for row in rows}
        first_question = next((m["content"] for m in shown if m["role"] == "user"), "")
        return {
            "id": conversation["id"],
            "title": conversation.get("title") or short_title(first_question),
            "created_at": conversation["created_at"],
            "updated_at": conversation["updated_at"],
            "messages": [_public_message(message, proposals) for message in shown],
        }

    @router.delete(f"{base}/conversations/{{conversation_id}}", status_code=204)
    async def delete_conversation(
        record_id: str,
        conversation_id: uuid.UUID,
        user: AuthenticatedUser = Depends(get_current_user),
    ):
        rid, _ = await _open(user, record_id)
        conversation = await _conversation(rid, user, conversation_id)
        await to_thread(store.delete_conversation, conversation["id"])
        return Response(status_code=204)

    @router.post(f"{base}/proposals/{{proposal_id}}/apply")
    async def apply(
        record_id: str,
        proposal_id: uuid.UUID,
        body: Optional[ApplyBody] = None,
        user: AuthenticatedUser = Depends(get_current_user),
    ):
        rid, scope = await _open(user, record_id)
        body = body or ApplyBody()
        choices = None if body.changes is None else [ApplyChoice(c.index, c.text) for c in body.changes]
        try:
            return await to_thread(
                apply_proposal,
                adapter,
                store,
                scope,
                rid,
                user.user_id,
                str(proposal_id),
                choices,
                body.accept_warnings,
            )
        except ProposalNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ProposalConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ProposalInvalid as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ProposalNeedsConfirmation as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "The edited wording changes figures or references. Confirm to apply it anyway.",
                    "problems": exc.problems,
                },
            ) from exc

    @router.post(f"{base}/proposals/{{proposal_id}}/discard")
    async def discard(record_id: str, proposal_id: uuid.UUID, user: AuthenticatedUser = Depends(get_current_user)):
        rid, _ = await _open(user, record_id)
        try:
            return await to_thread(discard_proposal, adapter, store, rid, user.user_id, str(proposal_id))
        except ProposalNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ProposalConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get(f"{base}/targets")
    async def get_targets(record_id: str, user: AuthenticatedUser = Depends(get_current_user)):
        await _open(user, record_id)
        return {
            "targets": [
                {"key": spec.key, "label": spec.label, "needs_ref": spec.needs_ref, "value": spec.value}
                for spec in adapter.targets()
            ]
        }

    @router.post(f"{base}/attachments")
    async def post_attachment(
        record_id: str,
        file: UploadFile = File(...),
        user: AuthenticatedUser = Depends(get_current_user),
    ):
        rid, _ = await _open(user, record_id)
        filename = (file.filename or "attachment").strip()
        content = await file.read()
        try:
            check_size(content)
            kind = file_kind(filename)
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename)[-120:]
            storage_key = f"agent-chat/{adapter.agent}/{rid}/{uuid.uuid4()}-{safe_name}"
            scan_status, storage_uri = await to_thread(
                scan, adapter.agent, adapter.storage_bucket(), storage_key, content, CONTENT_TYPES[kind]
            )
            text, pages = await to_thread(extract_text, content, filename)
        except AttachmentError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        if not text.strip():
            raise HTTPException(status_code=422, detail="No text could be read from the file.")
        row = await to_thread(
            store.add_attachment,
            agent=adapter.agent,
            record_id=rid,
            user_id=user.user_id,
            workspace_id=user.workspace_id,
            filename=filename,
            content_type=CONTENT_TYPES[kind],
            size_bytes=len(content),
            pages=pages,
            text=text,
            storage_uri=storage_uri,
            scan_status=scan_status,
        )
        return {
            "attachment_id": row["id"],
            "filename": filename,
            "pages": pages,
            "characters": len(text),
            "scan_status": scan_status,
        }

    @router.get(f"{base}/versions")
    async def get_versions(
        record_id: str,
        target_key: str = Query(...),
        target_ref: Optional[str] = Query(None),
        user: AuthenticatedUser = Depends(get_current_user),
    ):
        rid, _ = await _open(user, record_id)
        spec = _spec(target_key, target_ref)
        versions = await to_thread(store.versions, adapter.agent, rid, spec.key, target_ref)
        return {"target": {"key": spec.key, "ref": target_ref}, "versions": versions}

    @router.post(f"{base}/versions/{{version_id}}/restore")
    async def restore_version(
        record_id: str,
        version_id: str,
        user: AuthenticatedUser = Depends(get_current_user),
    ):
        rid, scope = await _open(user, record_id)
        try:
            version_id = str(uuid.UUID(version_id))
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Version not found.") from exc
        version = await to_thread(store.version, adapter.agent, rid, version_id)
        if not version:
            raise HTTPException(status_code=404, detail="Version not found.")
        spec = _spec(version["target_key"], version.get("target_ref"))
        ref = version.get("target_ref")
        previous = await to_thread(adapter.load_text, scope, rid, spec.key, ref)
        if adapter.restore_checks_current:
            newest = await to_thread(store.versions, adapter.agent, rid, spec.key, ref, 1)
            if newest and newest[0]["text"] != previous:
                raise HTTPException(
                    status_code=409, detail="The text changed after this edit, so it cannot be undone here."
                )
        await to_thread(adapter.save_text, scope, rid, spec.key, ref, version["text"])
        restored = await to_thread(
            store.add_version,
            agent=adapter.agent,
            record_id=rid,
            target_key=spec.key,
            target_ref=ref,
            text=version["text"],
            source="restore",
            created_by=user.user_id,
        )
        return {
            "target": {"key": spec.key, "ref": ref},
            "version_id": restored["id"],
            "restored_from": version_id,
            "previous_text": previous,
            "updated_text": version["text"],
        }

    if not speech:
        return router

    @router.post("/talk/speech-to-text")
    async def speech_to_text(
        audio: UploadFile = File(...),
        lang: Literal["en", "ar"] = Form("en"),
        user: AuthenticatedUser = Depends(get_current_user),
    ):
        del user
        content = await audio.read()
        if not content:
            raise HTTPException(status_code=400, detail="The recording is empty.")
        if len(content) > MAX_AUDIO_BYTES:
            raise HTTPException(status_code=413, detail="The recording is too long.")
        from talentdesk.application.ports.speech import speech

        return {"text": await to_thread(speech.transcribe, content, lang)}

    return router
