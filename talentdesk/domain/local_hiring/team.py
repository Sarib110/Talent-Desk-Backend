import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import quote

SCREENER = "screener"


REVIEWER = "reviewer"


VIEWER = "viewer"


ROLES = (SCREENER, REVIEWER, VIEWER)


EDIT_ROLES = frozenset({SCREENER, REVIEWER})


BATCH_OWNER = "owner"


BATCH_EDITOR = "editor"


BATCH_VIEWER = "viewer"


BATCH_SHARE_ROLES = (BATCH_EDITOR, BATCH_VIEWER)


SCOPES = ("advert", "job", "applicant")


NOT_ON_TEAM = "You are not on the hiring team of this job. An admin adds you on the Hiring team page."


ADMINS_ONLY = "Only an admin of the hiring team can do this."


MEMBERS_ONLY = "You are not on the hiring team. An admin adds you on the Hiring team page."


VIEW_ONLY = "You have view-only access here."


BATCH_REFUSED = "This batch is not shared with you. Its owner or an admin can share it."


BATCH_MANAGERS_ONLY = "Only the batch's owner or an admin can do this."


ROLE_REFUSED = {
    SCREENER: "Only a screener of this job sends screening verdicts.",
    REVIEWER: "Only a reviewer of this job reviews screening verdicts.",
}


_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def email_key(value: Any) -> str:
    return " ".join(str(value or "").split()).lower()


def valid_email(value: str) -> bool:
    return bool(_EMAIL.match(value or ""))


def advert_key(job: Dict[str, Any]) -> str:
    if job.get("hrAdvertId") is not None:
        return str(job["hrAdvertId"])
    if (job.get("source") or "local") == "hr":
        return "hr-none"
    return "local-" + quote((job.get("campaignTitle") or "").strip().lower() or "untitled", safe="-_.!~*'()")


def job_keys(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "hrAdvertId": row.get("hr_advert_id"),
        "source": row.get("source"),
        "campaignTitle": row.get("campaign_title"),
    }


@dataclass
class Access:
    email: str
    name: str
    is_admin: bool
    member: bool
    enforced: bool
    adverts: Dict[str, Set[str]] = field(default_factory=dict)
    jobs: Dict[str, Set[str]] = field(default_factory=dict)
    applicants: Dict[str, Set[str]] = field(default_factory=dict)
    named_jobs: Dict[str, Set[str]] = field(default_factory=dict)
    named_applicants: Dict[str, Set[str]] = field(default_factory=dict)
    named_applicant_jobs: Dict[str, str] = field(default_factory=dict)

    @property
    def view_only(self) -> bool:
        held = [roles for places in (self.adverts, self.jobs, self.applicants) for roles in places.values()]
        return not self.is_admin and bool(held) and not any(roles & EDIT_ROLES for roles in held)

    @property
    def can_contribute(self) -> bool:
        return not self.enforced or self.is_admin or (self.member and not self.view_only)

    @property
    def sees_all(self) -> bool:
        return self.is_admin or not self.enforced

    def job_roles(self, job: Dict[str, Any]) -> Set[str]:
        job_id = str(job.get("id"))
        own = self.jobs.get(job_id, set())
        named = self.named_jobs.get(job_id, set()) | own
        from_advert = self.adverts.get(advert_key(job), set())
        return {r for r in ROLES if (r in own if r in named else r in from_advert)}

    def applicant_roles(self, job: Dict[str, Any], applicant_id: str) -> Set[str]:
        own = self.applicants.get(str(applicant_id), set())
        named = self.named_applicants.get(str(applicant_id), set()) | own
        held = self.job_roles(job)
        return {r for r in ROLES if (r in own if r in named else r in held)}

    def may(self, role: str, job: Dict[str, Any], applicant_id: str) -> bool:
        return not self.enforced or self.is_admin or role in self.applicant_roles(job, applicant_id)

    def may_edit(self, job: Dict[str, Any], applicant_id: Optional[str] = None) -> bool:
        if self.sees_all:
            return True
        held = self.applicant_roles(job, applicant_id) if applicant_id else self.job_roles(job)
        return bool(held & EDIT_ROLES)

    def batch_role(self, batch_id: str, held: Dict[str, str]) -> Optional[str]:
        if self.sees_all:
            return BATCH_OWNER
        return held.get(str(batch_id)) if self.member else None


def note_named(access: Access, rows: Iterable[Dict[str, Any]]) -> None:
    for r in rows:
        if r["role"] not in ROLES:
            continue
        if r["scope"] == "job":
            access.named_jobs.setdefault(str(r["scope_id"]), set()).add(r["role"])
        elif r["scope"] == "applicant":
            access.named_applicants.setdefault(str(r["scope_id"]), set()).add(r["role"])
            if r.get("job_id"):
                access.named_applicant_jobs[str(r["scope_id"])] = str(r["job_id"])


@dataclass(frozen=True)
class Visible:
    jobs: FrozenSet[str]
    applicants: FrozenSet[str]
    applicant_jobs: FrozenSet[str]
    advert_keys: FrozenSet[str]
    hidden: FrozenSet[str] = frozenset()

    def sees_job(self, job_id: Any) -> bool:
        return str(job_id) in self.jobs or str(job_id) in self.applicant_jobs

    def sees_applicant(self, job_id: Any, applicant_id: Any) -> bool:
        return (str(job_id) in self.jobs and str(applicant_id) not in self.hidden) or str(
            applicant_id
        ) in self.applicants


def seen_by(access: Access, jobs: Sequence[Dict[str, Any]], applicant_jobs: Set[str]) -> Visible:
    by_id = {str(j["id"]): j for j in jobs}
    full = {jid for jid, j in by_id.items() if access.job_roles(j)}
    hidden = {
        applicant_id
        for applicant_id, job_id in access.named_applicant_jobs.items()
        if job_id in full and not access.applicant_roles(by_id[job_id], applicant_id)
    }
    seen = full | set(applicant_jobs)
    return Visible(
        jobs=frozenset(full),
        applicants=frozenset(access.applicants),
        applicant_jobs=frozenset(applicant_jobs),
        advert_keys=frozenset(advert_key(j) for jid, j in by_id.items() if jid in seen),
        hidden=frozenset(hidden),
    )


def sees_candidate(seen: Optional[Visible], candidate: Dict[str, Any]) -> bool:
    if seen is None:
        return True
    applicant_id = candidate.get("applicantId")
    return bool(applicant_id) and seen.sees_applicant(candidate.get("jobId"), applicant_id)


def iso_time(value: Any) -> Optional[str]:
    return value.isoformat() if isinstance(value, datetime) else (str(value) if value else None)


def shows(seen: Optional[Visible], scope: str, scope_id: str, job_id: Optional[str]) -> bool:
    if seen is None:
        return True
    if scope == "advert":
        return scope_id in seen.advert_keys
    if scope == "job":
        return seen.sees_job(scope_id)
    return seen.sees_applicant(job_id, scope_id)


def members_with_built_in(
    rows: Sequence[Dict[str, Any]], built_in: Dict[str, str], access: Access
) -> List[Dict[str, Any]]:
    out = [
        {
            "email": m["email"],
            "name": m.get("name") or "",
            "isAdmin": bool(m.get("is_admin")) or m["email"] in built_in,
            "builtIn": built_in.get(m["email"]),
            "stored": True,
            "addedBy": m.get("added_by") or "",
            "addedAt": iso_time(m.get("added_at")),
        }
        for m in rows
    ]
    held = {m["email"] for m in out}
    extra = [
        {
            "email": email,
            "name": access.name if email == access.email and access.name != email else "",
            "isAdmin": True,
            "builtIn": kind,
            "stored": False,
            "addedBy": "",
            "addedAt": None,
        }
        for email, kind in built_in.items()
        if email not in held
    ]
    extra.sort(key=lambda m: (m["name"] or m["email"]).lower())
    admins = [m for m in out if m["isAdmin"]]
    others = [m for m in out if not m["isAdmin"]]
    return admins + extra + others


class TeamError(ValueError):
    pass


def clean_assignments(items: Iterable[Dict[str, Any]]) -> List[Tuple[str, str, str]]:
    out: List[Tuple[str, str, str]] = []
    for item in items:
        role, scope, scope_id = (
            str(item.get("role") or ""),
            str(item.get("scope") or ""),
            str(item.get("scopeId") or "").strip(),
        )
        if role not in ROLES:
            raise TeamError(f"Unknown role: {role}")
        if scope not in SCOPES or not scope_id:
            raise TeamError("Each assignment needs an advert, a job or an applicant.")
        if (role, scope, scope_id) not in out:
            out.append((role, scope, scope_id))
    return out
