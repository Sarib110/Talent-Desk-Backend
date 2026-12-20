from fastapi import Depends, Request

from talentdesk.adapters.inbound.http.auth import get_current_user
from talentdesk.application.local_hiring import team
from talentdesk.domain.user import AuthenticatedUser


async def team_guard(request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> None:
    if not team.access_on():
        return
    params = request.path_params
    job_id = params.get("job_id")
    applicant_id = params.get("applicant_id")
    advert = None
    record = params.get("record_id")
    talk_scope = request.url.path.split("/talk/", 1)[1].split("/", 1)[0] if "/talk/" in request.url.path else None
    if record and talk_scope == "applicants":
        applicant_id = record
        job_id = await team.job_of_applicant(record) or "-"
    elif record and talk_scope == "jobs":
        job_id = record
    elif record and talk_scope == "adverts":
        advert = record
    await team.check_access(user, request.method, job_id, applicant_id, advert)
