import os
from typing import Any, Dict, Iterable, Optional, Set

from talentdesk.application.errors import Forbidden
from talentdesk.application.ports.persistence import team_store
from talentdesk.domain.local_hiring.team import (
    ADMINS_ONLY,
    NOT_ON_TEAM,
    REVIEWER,
    ROLE_REFUSED,
    ROLES,
    SCREENER,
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


def access_on() -> bool:
    return os.getenv("CV_REC_TEAM_ACCESS", "").strip().lower() in ("1", "true", "yes", "on")


def env_admins() -> Set[str]:
    return {email_key(e) for e in os.getenv("CV_REC_TEAM_ADMINS", "").split(",") if email_key(e)}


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


async def check_access(
    user: AuthenticatedUser, method: str, job_id: Optional[str], applicant_id: Optional[str], advert: Optional[str]
) -> None:
    if not access_on() or (not job_id and advert is None):
        return
    access = await access_for(user)
    if access.is_admin:
        return
    if method == "DELETE":
        raise Forbidden(ADMINS_ONLY)
    seen = await visible(access)
    if seen is None:
        return
    if advert is not None:
        allowed = advert in seen.advert_keys
    elif applicant_id:
        allowed = seen.sees_applicant(job_id, applicant_id)
    else:
        allowed = seen.sees_job(job_id)
    if not allowed:
        raise Forbidden(NOT_ON_TEAM)


async def job_of_applicant(applicant_id: str) -> Optional[str]:
    return await team_store.job_of(applicant_id)


async def client_view(access: Access, seen: Optional[Visible]) -> Dict[str, Any]:
    members, rows, vacant_rows = await team_store.team_rows()
    built_in = built_in_admins()
    admins = set(built_in) | {m["email"] for m in members if m.get("is_admin")}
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
        "me": {"email": access.email, "name": access.name, "isAdmin": access.is_admin, "member": access.member},
        "members": members_with_built_in(members, built_in, access),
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
    if await team_store.remove_member(key):
        return
    if key in built_in_admins():
        raise TeamError("This person is an admin through the platform's settings: change it there.")
    raise TeamError("This person is not on the hiring team.")


async def set_scope_team(
    scope: str, scope_id: str, screeners: Iterable[str], reviewers: Iterable[str], by: str, vacant: Iterable[str] = ()
) -> None:
    wanted = {
        SCREENER: {email_key(e) for e in screeners if email_key(e)},
        REVIEWER: {email_key(e) for e in reviewers if email_key(e)},
    }
    await team_store.set_scope_team(scope, scope_id, wanted, {str(r) for r in vacant}, by, set(built_in_admins()))
