from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from talentdesk.application.errors import (
    ApplicationError,
    Forbidden,
    InvalidRequest,
    NotFound,
    TooManyRequests,
    Unauthorized,
)

STATUS_CODES = {InvalidRequest: 400, Unauthorized: 401, Forbidden: 403, NotFound: 404, TooManyRequests: 429}


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApplicationError)
    async def application_error(request: Request, error: ApplicationError) -> JSONResponse:
        return JSONResponse(status_code=STATUS_CODES.get(type(error), 400), content={"detail": error.detail})
