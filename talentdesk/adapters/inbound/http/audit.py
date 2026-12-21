import logging
from typing import Any, Optional

from fastapi import Request

from talentdesk.application.ports.audit import audit_log
from talentdesk.domain import audit
from talentdesk.domain.user import AuthenticatedUser

logger = logging.getLogger("talentdesk.audit")

MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ID_PARAMS = (
    ("applicant_id", "applicant"),
    ("cv_id", "cv"),
    ("candidate_id", "onboarding_candidate"),
    ("position_id", "position"),
    ("proposal_id", "proposal"),
    ("version_id", "version"),
    ("conversation_id", "conversation"),
    ("email", "team_member"),
    ("job_id", "job"),
    ("batch_id", "batch"),
    ("record_id", "record"),
)
_PARENT_PARAMS = ("job_id", "batch_id", "record_id")


async def write(entry: dict) -> None:
    try:
        await audit_log.record(entry)
    except Exception:  # noqa: BLE001 - the audit trail never blocks the action it records
        logger.exception(
            "audit entry not written: %s %s %s", entry.get("action"), entry.get("entity_type"), entry.get("entity_id")
        )


async def record(
    request: Request,
    user: Optional[AuthenticatedUser],
    action: str,
    *,
    entity_type: str,
    entity_id: Optional[str],
    parent_id: Optional[str] = None,
    before: Any = None,
    after: Any = None,
    details: Any = None,
) -> None:
    request.state.audited = True
    await write(
        audit.entry(
            action,
            actor=getattr(user, "email", None),
            actor_name=getattr(user, "name", None),
            entity_type=entity_type,
            entity_id=entity_id,
            parent_id=parent_id,
            before=before,
            after=after,
            details=details,
            method=request.method,
            path=request.url.path,
        )
    )


def _target(path_params: dict) -> tuple:
    for param, kind in _ID_PARAMS:
        if path_params.get(param):
            parent = next(
                (path_params[p] for p in _PARENT_PARAMS if p != param and path_params.get(p)),
                None,
            )
            return kind, str(path_params[param]), parent
    return None, None, None


async def audit_requests(request: Request, call_next):
    response = await call_next(request)
    if request.method not in MUTATING or not request.url.path.startswith("/api/"):
        return response
    if getattr(request.state, "audited", False):
        return response
    user = getattr(request.state, "user", None)
    endpoint = request.scope.get("endpoint")
    action = getattr(endpoint, "__name__", None) or f"{request.method.lower()} {request.url.path}"
    entity_type, entity_id, parent_id = _target(request.scope.get("path_params") or {})
    await write(
        audit.entry(
            action,
            actor=getattr(user, "email", None),
            actor_name=getattr(user, "name", None),
            entity_type=entity_type,
            entity_id=entity_id,
            parent_id=parent_id,
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
        )
    )
    return response
