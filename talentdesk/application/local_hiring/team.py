import logging
import os
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Mapping, Optional, Set

from talentdesk.application import access_policy as policy
from talentdesk.application.errors import Forbidden, NotFound
from talentdesk.application.ports.persistence import account_store, team_store
from talentdesk.domain.local_hiring.team import (
    ADMINS_ONLY,
    BATCH_EDITOR,
    BATCH_MANAGERS_ONLY,
    BATCH_OWNER,
    BATCH_REFUSED,
    BATCH_SHARE_ROLES,
    MEMBERS_ONLY,
    NOT_ON_TEAM,
    REVIEWER,
    ROLE_REFUSED,
    ROLES,
    SCREENER,
    VIEW_ONLY,
    VIEWER,
    Access,
    TeamError,
    Visible,
    clean_assignments,
    email_key,
    iso_time,
    members_with_built_in,
    note_named,
    seen_by,
    shows,
    valid_email,
)
from talentdesk.domain.user import AuthenticatedUser

logger = logging.getLogger("talentdesk.access")


def access_on() -> bool:
    return os.getenv("TEAM_ACCESS", "").strip().lower() not in ("0", "false", "no", "off")


def check_setup() -> None:
    production = os.getenv("ENV", "development").strip().lower() == "production"
    if not access_on():
        logger.warning("TEAM_ACCESS is off: every signed-in user can see and change everything")
        return
    if built_in_admins():
        return
    message = "Access by role is on but no admin is set: put at least one email in TEAM_ADMINS"
    if production:
        raise RuntimeError(message)
    logger.warning(message)


def env_admins() -> Set[str]:
    return {email_key(e) for e in os.getenv("TEAM_ADMINS", "").split(",") if email_key(e)}


def built_in_admins() -> Dict[str, str]:
    settings = env_admins()
    if settings:
        return {e: "settings" for e in settings}
    return {email_key(e): "super" for e in os.getenv("SUPER_USER_EMAILS", "").split(",") if email_key(e)}


def _clean_name(value: Any) -> str:
    return " ".join(str(value or "").split())


async def access_for(user: AuthenticatedUser) -> Access:
    email = email_key(user.email)
    login_name = _clean_name(user.name)
    member, rows, named = (None, [], [])
    if email:
        member, rows, named = await team_store.member_access(email, login_name, access_on(), built_in_admins())
    access = Access(
        email=email,
        name=((member or {}).get("name") or "").strip() or login_name or email,
        is_admin=(bool(email) and email in built_in_admins())
        or bool((member or {}).get("is_admin"))
        or (bool(user.is_super_user) and not env_admins()),
        member=member is not None,
        enforced=access_on(),
    )
    targets = {"advert": access.adverts, "job": access.jobs, "applicant": access.applicants}
    for row in rows:
        if row["role"] in ROLES and row["scope"] in targets:
            targets[row["scope"]].setdefault(row["scope_id"], set()).add(row["role"])
    note_named(access, named)
    return access


async def batch_roles(access: Access) -> Optional[Dict[str, str]]:
    if access.sees_all:
        return None
    return await team_store.batch_roles(access.email) if access.member and access.email else {}


@dataclass(frozen=True)
class Limits:
    jobs: Optional[Visible] = None
    batches: Optional[Dict[str, str]] = None


async def limits_for(user: AuthenticatedUser) -> Limits:
    if not access_on():
        return Limits()
    access = await access_for(user)
    return Limits(await visible(access), await batch_roles(access))


async def visible(access: Access) -> Optional[Visible]:
    if access.sees_all:
        return None
    return seen_by(access, await team_store.jobs(), await team_store.applicant_jobs(sorted(access.applicants)))


async def require_role(user: AuthenticatedUser, job_id: str, applicant_id: str, role: str) -> None:
    if not access_on():
        return
    access = await access_for(user)
    job = await team_store.job(job_id)
    if job is None or not access.may(role, job, applicant_id):
        raise Forbidden(ROLE_REFUSED[role])


async def _require_job(access: Access, job_id: str, applicant_id: Optional[str], edit: bool) -> None:
    seen = await visible(access)
    if seen is None:
        return
    if not (seen.sees_applicant(job_id, applicant_id) if applicant_id else seen.sees_job(job_id)):
        raise Forbidden(NOT_ON_TEAM)
    if edit:
        job = await team_store.job(job_id)
        if job is None or not access.may_edit(job, applicant_id):
            raise Forbidden(VIEW_ONLY)


async def _require_batch(access: Access, batch_id: Optional[str], need: str) -> None:
    role = (await batch_roles(access) or {}).get(str(batch_id))
    if role is None:
        raise Forbidden(BATCH_REFUSED)
    if need == policy.BATCH_MANAGE and role != BATCH_OWNER:
        raise Forbidden(BATCH_MANAGERS_ONLY)
    if need == policy.BATCH_EDIT and role not in (BATCH_OWNER, BATCH_EDITOR):
        raise Forbidden(VIEW_ONLY)


async def _require_candidate(access: Access, candidate_id: str, edit: bool) -> None:
    found = await team_store.candidate_applicant(candidate_id)
    if not found:
        raise NotFound("Candidate not found")
    job_id, applicant_id = found
    if not job_id or not applicant_id:
        raise Forbidden(NOT_ON_TEAM)
    await _require_job(access, job_id, applicant_id, edit)


async def _require_talk(access: Access, scope: Optional[str], record: str, edit: bool) -> None:
    batch_need = policy.BATCH_EDIT if edit else policy.BATCH_VIEW
    if scope == "applicants":
        await _require_job(access, await team_store.job_of(record) or "-", record, edit)
    elif scope == "jobs":
        await _require_job(access, record, None, edit)
    elif scope == "adverts":
        seen = await visible(access)
        if seen is not None and record not in seen.advert_keys:
            raise Forbidden(NOT_ON_TEAM)
    elif scope == "batches":
        await _require_batch(access, record, batch_need)
    elif scope == "cvs":
        await _require_batch(access, await team_store.batch_of_cv(record), batch_need)
    elif scope == "candidates":
        await _require_candidate(access, record, edit)
    elif not access.member:
        raise Forbidden(MEMBERS_ONLY)


async def authorize(
    user: AuthenticatedUser, need: str, params: Mapping[str, Any], talk_scope: Optional[str] = None
) -> None:
    if not access_on() or need == policy.PUBLIC:
        return
    access = await access_for(user)
    if access.is_admin:
        return
    if need == policy.ADMIN:
        raise Forbidden(ADMINS_ONLY)
    if not access.member:
        raise Forbidden(MEMBERS_ONLY)
    if need == policy.MEMBER:
        return
    if need == policy.CONTRIBUTOR:
        if not access.can_contribute:
            raise Forbidden(VIEW_ONLY)
    elif need in (policy.JOB_VIEW, policy.JOB_EDIT):
        await _require_job(access, params["job_id"], params.get("applicant_id"), need == policy.JOB_EDIT)
    elif need in (policy.BATCH_VIEW, policy.BATCH_EDIT, policy.BATCH_MANAGE):
        await _require_batch(access, params["batch_id"], need)
    elif need in (policy.CANDIDATE_VIEW, policy.CANDIDATE_EDIT):
        await _require_candidate(access, params["candidate_id"], need == policy.CANDIDATE_EDIT)
    elif need in (policy.TALK_VIEW, policy.TALK_EDIT):
        await _require_talk(access, talk_scope, params["record_id"], need == policy.TALK_EDIT)
    else:
        raise Forbidden(ADMINS_ONLY)


async def share_batch(batch_id: str, email: str, role: str, by: str) -> None:
    key = email_key(email)
    if role not in BATCH_SHARE_ROLES:
        raise TeamError(f"Unknown role: {role}")
    if key in built_in_admins():
        raise TeamError("Admins already have access to every batch.")
    await team_store.share_batch(batch_id, key, role, by)


async def unshare_batch(batch_id: str, email: str) -> None:
    if not await team_store.unshare_batch(batch_id, email_key(email)):
        raise TeamError("This batch is not shared with this person.")


async def client_view(access: Access, seen: Optional[Visible]) -> Dict[str, Any]:
    members, rows, vacant_rows = await team_store.team_rows()
    built_in = built_in_admins()
    admins = set(built_in) | {m["email"] for m in members if m.get("is_admin")}
    people = members_with_built_in(members, built_in, access)
    if access.is_admin:
        states = {s["email"]: s for s in await account_store.states()}
        for person in people:
            state = states.get(person["email"])
            person["name"] = person["name"] or (state or {}).get("name") or ""
            person["signIn"] = "none" if state is None else ("active" if state["active"] else "invited")
            person["lastSignInAt"] = iso_time((state or {}).get("last_sign_in_at"))
    assignments = [
        {
            "id": r["id"],
            "email": r["email"],
            "role": r["role"],
            "scope": r["scope"],
            "scopeId": r["scope_id"],
            "jobId": r.get("job_id"),
            "label": r.get("applicant_name") or "",
            "assignedAt": iso_time(r.get("assigned_at")),
        }
        for r in rows
        if r["email"] not in admins and shows(seen, r["scope"], r["scope_id"], r.get("job_id"))
    ]
    return {
        "enforced": access.enforced,
        "me": {
            "email": access.email,
            "name": access.name,
            "isAdmin": access.is_admin,
            "member": access.member,
            "viewOnly": access.enforced and access.view_only,
            "canContribute": access.can_contribute,
        },
        "members": people,
        "assignments": assignments,
        "vacant": [
            {"scope": v["scope"], "scopeId": v["scope_id"], "role": v["role"], "jobId": v.get("job_id")}
            for v in vacant_rows
            if shows(seen, v["scope"], v["scope_id"], v.get("job_id"))
        ],
    }


async def add_member(email: str, name: str, is_admin: bool, assignments: Iterable[Dict[str, Any]], by: str) -> None:
    key = email_key(email)
    if not valid_email(key):
        raise TeamError("Enter the person's work email.")
    items = clean_assignments(assignments)
    assign = not is_admin and key not in built_in_admins()
    await team_store.add_member(key, _clean_name(name)[:120], bool(is_admin), items, by, assign)


async def update_member(
    email: str,
    *,
    name: Optional[str],
    is_admin: Optional[bool],
    assignments: Optional[Iterable[Dict[str, Any]]],
    by: str,
) -> None:
    items = clean_assignments(assignments) if assignments is not None else None
    await team_store.update_member(
        email_key(email),
        _clean_name(name)[:120] if name is not None else None,
        bool(is_admin) if is_admin is not None else None,
        items,
        by,
        set(built_in_admins()),
    )


async def remove_member(email: str, by: str) -> None:
    key = email_key(email)
    if key == email_key(by):
        raise TeamError("You cannot remove yourself from the hiring team.")
    removed = await team_store.remove_member(key)
    if key not in built_in_admins():
        await account_store.close_account(key)
    if removed:
        return
    if key in built_in_admins():
        raise TeamError("This person is an admin through the platform's settings: change it there.")
    raise TeamError("This person is not on the hiring team.")


async def set_scope_team(
    scope: str,
    scope_id: str,
    screeners: Iterable[str],
    reviewers: Iterable[str],
    by: str,
    vacant: Iterable[str] = (),
    viewers: Iterable[str] = (),
) -> None:
    people = {SCREENER: screeners, REVIEWER: reviewers, VIEWER: viewers}
    wanted = {role: {email_key(e) for e in emails if email_key(e)} for role, emails in people.items()}
    await team_store.set_scope_team(scope, scope_id, wanted, {str(r) for r in vacant}, by, set(built_in_admins()))
