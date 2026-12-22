from typing import Optional

PUBLIC = "public"
MEMBER = "member"
CONTRIBUTOR = "contributor"
ADMIN = "admin"
JOB_VIEW = "job.view"
JOB_EDIT = "job.edit"
BATCH_VIEW = "batch.view"
BATCH_EDIT = "batch.edit"
BATCH_MANAGE = "batch.manage"
CANDIDATE_VIEW = "candidate.view"
CANDIDATE_EDIT = "candidate.edit"
TALK_VIEW = "talk.view"
TALK_EDIT = "talk.edit"

FIXED = {
    ("GET", "/dashboard"): PUBLIC,
    ("GET", "/dashboard/stamp"): PUBLIC,
    ("GET", "/team"): PUBLIC,
    ("GET", "/batches"): PUBLIC,
    ("GET", "/jobs"): PUBLIC,
    ("GET", "/jobs/export"): PUBLIC,
    ("GET", "/onboarding/candidates"): PUBLIC,
    ("GET", "/oracle/status"): PUBLIC,
    ("GET", "/oracle/sync/latest"): PUBLIC,
    ("GET", "/oracle/lookups"): MEMBER,
    ("POST", "/talk/speech-to-text"): MEMBER,
    ("POST", "/oracle/sync"): CONTRIBUTOR,
    ("POST", "/batches"): CONTRIBUTOR,
    ("POST", "/batches/upload"): CONTRIBUTOR,
    ("POST", "/batches/upload-slots"): CONTRIBUTOR,
    ("POST", "/batches/from-uploads"): CONTRIBUTOR,
    ("POST", "/jobs"): ADMIN,
    ("POST", "/announcements/extract"): ADMIN,
    ("GET", "/announcements/preview"): ADMIN,
    ("POST", "/chat"): ADMIN,
    ("GET", "/chat/history"): ADMIN,
    ("GET", "/audit"): ADMIN,
    ("POST", "/team/members"): ADMIN,
    ("PATCH", "/team/members/{email}"): ADMIN,
    ("DELETE", "/team/members/{email}"): ADMIN,
    ("POST", "/team/members/{email}/sign-in-link"): ADMIN,
    ("PUT", "/team/scope"): ADMIN,
}

_BATCH_READS = ("/compare", "/highlight")
_TALK_WRITES = ("/apply", "/restore")


def classify(method: str, path: str) -> Optional[str]:
    path = path.removeprefix("/api")
    fixed = FIXED.get((method, path))
    if fixed:
        return fixed
    if path.startswith("/auth/"):
        return PUBLIC
    reads = method == "GET"
    if path.startswith("/talk/") and "/{record_id}/" in path:
        return TALK_EDIT if path.endswith(_TALK_WRITES) else TALK_VIEW
    if path.startswith("/batches/{batch_id}"):
        if path.startswith("/batches/{batch_id}/shares"):
            return BATCH_VIEW if reads else BATCH_MANAGE
        if method == "DELETE" and path == "/batches/{batch_id}":
            return BATCH_MANAGE
        return BATCH_VIEW if reads or path.endswith(_BATCH_READS) else BATCH_EDIT
    if path.startswith("/onboarding/candidates/{candidate_id}"):
        if method == "DELETE":
            return ADMIN
        return CANDIDATE_VIEW if reads else CANDIDATE_EDIT
    if path.startswith("/jobs/{job_id}"):
        if method == "DELETE":
            return ADMIN
        return JOB_VIEW if reads else JOB_EDIT
    return None


def needed(method: str, path: str) -> str:
    return classify(method, path) or ADMIN
