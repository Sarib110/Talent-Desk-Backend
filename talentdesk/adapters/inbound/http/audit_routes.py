from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from talentdesk.adapters.inbound.http.auth import AuthenticatedUser, get_current_user
from talentdesk.application.local_hiring import team
from talentdesk.application.ports.audit import audit_log

router = APIRouter(tags=["audit"])

ADMINS_ONLY = "Only hiring-team admins can read the audit trail."


async def _admin(user: AuthenticatedUser) -> None:
    if user.is_super_user:
        return
    if not (await team.access_for(user)).is_admin:
        raise HTTPException(status_code=403, detail=ADMINS_ONLY)


@router.get("/audit")
async def audit_trail(
    entityType: Optional[str] = Query(None, max_length=60),
    entityId: Optional[str] = Query(None, max_length=200),
    parentId: Optional[str] = Query(None, max_length=200),
    actor: Optional[str] = Query(None, max_length=320),
    beforeId: Optional[int] = Query(None, ge=1),
    limit: int = Query(100, ge=1, le=500),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    await _admin(user)
    entries = await audit_log.history(
        entity_type=entityType,
        entity_id=entityId,
        parent_id=parentId,
        actor=actor,
        before_id=beforeId,
        limit=limit,
    )
    return {"entries": entries, "nextBeforeId": entries[-1]["id"] if len(entries) == limit else None}
