from fastapi import Depends, Request

from talentdesk.adapters.inbound.http.auth import get_current_user
from talentdesk.application import access_policy
from talentdesk.application.local_hiring import team
from talentdesk.domain.user import AuthenticatedUser


async def team_guard(request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> None:
    if not team.access_on():
        return
    path = getattr(request.scope.get("route"), "path", "")
    talk_scope = path.split("/talk/", 1)[1].split("/", 1)[0] if "/talk/" in path else None
    await team.authorize(user, access_policy.needed(request.method, path), request.path_params, talk_scope)
