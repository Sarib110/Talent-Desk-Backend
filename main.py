import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from talentdesk.adapters.inbound.http.audit import audit_requests
from talentdesk.adapters.inbound.http.auth_routes import router as auth_router
from talentdesk.adapters.inbound.http.errors import register_error_handlers
from talentdesk.adapters.inbound.http.routes import router
from talentdesk.adapters.outbound.postgres.database import init_db
from talentdesk.application import accounts, retention, tasks
from talentdesk.application.local_hiring import team
from talentdesk.bootstrap import wire

logger = logging.getLogger("talentdesk")


@asynccontextmanager
async def lifespan(app: FastAPI):
    os.makedirs(os.getenv("LOCAL_UPLOAD_DIR", "uploads"), exist_ok=True)
    worker = None
    try:
        await init_db()
        await accounts.seed_demo_admin()
        if tasks.worker_enabled():
            worker = tasks.Worker(tasks.concurrency_from_env())
            worker.start()
            await retention.schedule()
    except Exception as exc:
        logger.warning("Database initialisation deferred: %s", exc)
    yield
    if worker:
        await worker.stop()


def create_app() -> FastAPI:
    wire()
    team.check_setup()
    show_docs = (
        os.getenv("ENV", "development").lower() != "production" and os.getenv("SHOW_DOCS", "true").lower() == "true"
    )
    app = FastAPI(
        title="TalentDesk API",
        description="TalentDesk: CV extraction, local hiring, onboarding and the recruitment assistant",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if show_docs else None,
        redoc_url="/redoc" if show_docs else None,
    )

    raw_cors_origins = os.getenv("CORS_ORIGINS", "*")
    origins = (
        ["*"] if raw_cors_origins.strip() == "*" else [o.strip() for o in raw_cors_origins.split(",") if o.strip()]
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=origins != ["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.middleware("http")(audit_requests)

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response

    register_error_handlers(app)
    app.include_router(auth_router)
    app.include_router(router)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8080")),
        workers=int(os.getenv("WORKERS", "1")),
        log_level=os.getenv("LOG_LEVEL", "info"),
    )
