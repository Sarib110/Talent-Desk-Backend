import os
from datetime import timedelta
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from talentdesk.adapters.inbound.http import audit as audit_trail
from talentdesk.adapters.inbound.http.auth import (
    SESSION_COOKIE,
    AuthenticatedUser,
    account_user,
    get_current_user,
    security,
)
from talentdesk.application import accounts
from talentdesk.application.errors import ApplicationError
from talentdesk.domain.local_hiring.team import email_key, valid_email

router = APIRouter(prefix="/api/auth", tags=["auth"])

LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "testserver")


class SignInBody(BaseModel):
    email: str = Field(..., min_length=1, max_length=254)
    password: str = Field(..., min_length=1, max_length=1000)
    remember: bool = False


class LinkBody(BaseModel):
    token: str = Field(..., min_length=1, max_length=200)


class SetPasswordBody(LinkBody):
    name: str = Field("", max_length=120)
    password: str = Field(..., min_length=1, max_length=1000)


class ChangePasswordBody(BaseModel):
    current: str = Field(..., min_length=1, max_length=1000)
    password: str = Field(..., min_length=1, max_length=1000)


def _cookie(request: Request) -> Dict[str, Any]:
    production = os.getenv("ENV", "development").strip().lower() == "production"
    return {
        "key": SESSION_COOKIE,
        "path": "/",
        "httponly": True,
        "samesite": "lax",
        "secure": production or request.url.hostname not in LOCAL_HOSTS,
    }


async def _enter(request: Request, response: Response, session: accounts.Session, keep: bool) -> Dict[str, Any]:
    earlier = request.cookies.get(SESSION_COOKIE)
    if earlier:
        await accounts.sign_out(earlier)
    response.set_cookie(
        value=session.token,
        max_age=int(session.lasts / timedelta(seconds=1)) if keep else None,
        **_cookie(request),
    )
    return {"user": {"email": session.email, "name": session.name}, "account": True}


@router.get("/session")
async def read_session(request: Request, response: Response, credentials=Depends(security)) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        user = await get_current_user(request, credentials)
    except HTTPException:
        return {"user": None, "account": False}
    return {
        "user": {"email": user.email or "", "name": user.name or ""},
        "account": bool(getattr(request.state, "session_token", None)),
    }


@router.post("/sign-in")
async def sign_in(body: SignInBody, request: Request, response: Response) -> Dict[str, Any]:
    email = email_key(body.email)
    try:
        session = await accounts.sign_in(email, body.password, body.remember)
    except ApplicationError:
        await audit_trail.record(
            request, None, "auth.sign_in_failed", entity_type="account", entity_id=email if valid_email(email) else None
        )
        raise
    await audit_trail.record(
        request, account_user(session.email, session.name), "auth.signed_in", entity_type="account", entity_id=email
    )
    return await _enter(request, response, session, body.remember)


@router.post("/sign-out")
async def sign_out(request: Request, response: Response) -> Dict[str, Any]:
    token = request.cookies.get(SESSION_COOKIE)
    request.state.audited = True
    if token:
        found = await accounts.signed_in(token)
        await accounts.sign_out(token)
        if found:
            user = account_user(found["email"], found["name"])
            await audit_trail.record(request, user, "auth.signed_out", entity_type="account", entity_id=found["email"])
    response.delete_cookie(**_cookie(request))
    return {"ok": True}


@router.post("/link")
async def read_link(body: LinkBody, request: Request) -> Dict[str, Any]:
    request.state.audited = True
    found = await accounts.read_link(body.token)
    return {"email": found["email"], "name": found["name"], "reset": found["has_password"]}


@router.post("/set-password")
async def set_password(body: SetPasswordBody, request: Request, response: Response) -> Dict[str, Any]:
    session = await accounts.set_password(body.token, body.name, body.password)
    await audit_trail.record(
        request,
        account_user(session.email, session.name),
        "auth.password_set",
        entity_type="account",
        entity_id=session.email,
    )
    return await _enter(request, response, session, False)


@router.post("/change-password")
async def change_password(
    body: ChangePasswordBody, request: Request, user: AuthenticatedUser = Depends(get_current_user)
) -> Dict[str, Any]:
    token = getattr(request.state, "session_token", None)
    if not token:
        raise HTTPException(status_code=400, detail="Your password is managed by the portal.")
    await accounts.change_password(token, user.email, body.current, body.password)
    await audit_trail.record(request, user, "auth.password_changed", entity_type="account", entity_id=user.email)
    return {"ok": True}
