import asyncio
import os
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from typing import Any, Dict, Optional, Tuple

from talentdesk.application.errors import Forbidden, InvalidRequest, NotFound, TooManyRequests, Unauthorized
from talentdesk.application.local_hiring import team
from talentdesk.application.ports.persistence import account_store, team_store
from talentdesk.domain.accounts import hash_password, new_token, password_problem, token_hash, verify_password
from talentdesk.domain.local_hiring.team import email_key

ATTEMPTS = 5
ATTEMPT_WINDOW = timedelta(minutes=15)
SESSION = timedelta(hours=12)
LONG_SESSION = timedelta(days=14)
INVITE_LASTS = timedelta(days=7)
RESET_LASTS = timedelta(days=1)

WRONG = "The email or the password is not right."
WRONG_CURRENT = "Your current password is not right."
WAIT = "Too many attempts. Wait 15 minutes, then try again."
LINK_GONE = "This link has expired or was already used. Ask an admin for a new one."
NOT_ON_TEAM = "Add this person to the hiring team first."


@dataclass(frozen=True)
class Session:
    token: str
    email: str
    name: str
    lasts: timedelta


@lru_cache
def _nobody() -> str:
    return hash_password(new_token())


async def _hash(password: str) -> str:
    return await asyncio.to_thread(hash_password, password)


async def _matches(password: str, stored: Optional[str]) -> bool:
    return await asyncio.to_thread(lambda: verify_password(password, stored or _nobody())) and stored is not None


async def _open(email: str, name: str, lasts: timedelta) -> Session:
    token = new_token()
    await account_store.open_session(token_hash(token), email, lasts)
    return Session(token, email, name, lasts)


async def sign_in(email: str, password: str, remember: bool) -> Session:
    key = email_key(email)
    if not await account_store.take_attempt(key, ATTEMPTS, ATTEMPT_WINDOW):
        raise TooManyRequests(WAIT)
    account = await account_store.account(key)
    if not await _matches(password, (account or {}).get("password_hash")):
        raise Unauthorized(WRONG)
    await account_store.clear_attempts(key)
    return await _open(key, account["name"], LONG_SESSION if remember else SESSION)


async def sign_out(token: str) -> None:
    await account_store.close_session(token_hash(token))


async def signed_in(token: str) -> Optional[Dict[str, Any]]:
    return await account_store.session_account(token_hash(token))


async def create_link(email: str, by: str) -> Tuple[str, bool]:
    key = email_key(email)
    if key not in team.built_in_admins():
        member, _, _ = await team_store.member_access(key, "", False, ())
        if not member:
            raise InvalidRequest(NOT_ON_TEAM)
    reset = await account_store.account(key) is not None
    token = new_token()
    await account_store.save_link(token_hash(token), key, by, RESET_LASTS if reset else INVITE_LASTS)
    return token, reset


async def seed_demo_admin() -> None:
    email, password = email_key(os.getenv("DEMO_ADMIN_EMAIL")), os.getenv("DEMO_ADMIN_PASSWORD") or ""
    on = os.getenv("SEED_DEMO", "").strip().lower() in ("1", "true", "yes", "on")
    production = os.getenv("ENV", "development").strip().lower() == "production"
    if not on or production or not email or not password or await account_store.account(email):
        return
    token, _ = await create_link(email, "demo")
    await account_store.use_link(token_hash(token), "Demo Admin", await _hash(password))


async def read_link(token: str) -> Dict[str, Any]:
    found = await account_store.link(token_hash(token))
    if not found:
        raise NotFound(LINK_GONE)
    return found


async def set_password(token: str, name: str, password: str) -> Session:
    found = await read_link(token)
    problem = password_problem(password, found["email"])
    if problem:
        raise InvalidRequest(problem)
    shown = " ".join(name.split()) or found["name"]
    if not await account_store.use_link(token_hash(token), shown, await _hash(password)):
        raise NotFound(LINK_GONE)
    return await _open(found["email"], shown, SESSION)


async def change_password(token: str, email: str, current: str, password: str) -> None:
    if not await account_store.take_attempt(email, ATTEMPTS, ATTEMPT_WINDOW):
        raise TooManyRequests(WAIT)
    account = await account_store.account(email)
    if not await _matches(current, (account or {}).get("password_hash")):
        raise Forbidden(WRONG_CURRENT)
    await account_store.clear_attempts(email)
    problem = password_problem(password, email)
    if problem:
        raise InvalidRequest(problem)
    await account_store.change_password(email, await _hash(password), token_hash(token))
