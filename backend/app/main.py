"""FastAPI application factory, health endpoints, middleware, and router registration."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.audit.router import router as audit_router
from app.auth.dev_outbox import is_dev_outbox_enabled
from app.auth.dev_outbox import router as dev_outbox_router
from app.auth.router import router as auth_router
from app.core.config import _DEPLOYED_ENVS, Settings, get_settings
from app.core.database import DatabaseManager
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import (
    _UPLOAD_FRAMING_OVERHEAD_BYTES,
    CSRFSPAHeaderMiddleware,
    MaxBodySizeMiddleware,
    RequestIDAndLoggingMiddleware,
    SecurityHeadersMiddleware,
)
from app.documents.router import router as documents_router
from app.eval.router import router as eval_router
from app.extraction.router import router as extraction_router
from app.notifications.router import router as notifications_router
from app.organizations.router import router as organizations_router
from app.processing.router import router as processing_router
from app.rag.router import router as rag_router
from app.reviews.router import router as reviews_router
from app.workflows.router import router as workflows_router

_HEALTH_READY_TIMEOUT_SECONDS = 3.0


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    configure_logging(debug=cfg.debug)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db_manager = DatabaseManager(cfg)
        app.state.db = db_manager
        try:
            yield
        finally:
            await db_manager.dispose()

    is_deployed = cfg.app_env.lower().strip() in _DEPLOYED_ENVS
    app = FastAPI(
        title=cfg.app_name,
        version=cfg.app_version,
        description="Enterprise Document Intelligence & AI-Powered Workflow Automation Platform",
        docs_url=None if is_deployed else "/docs",
        redoc_url=None if is_deployed else "/redoc",
        openapi_url=None if is_deployed else "/openapi.json",
        lifespan=lifespan,
    )

    register_exception_handlers(app)
    if settings is not None:
        app.dependency_overrides[get_settings] = lambda: cfg

    # Starlette add_middleware uses LIFO ordering: last added executes outermost (first).
    # Incoming order:
    # RequestIDAndLogging -> CORSMiddleware -> SecurityHeaders -> CSRFSPAHeader -> MaxBodySize
    app.add_middleware(
        MaxBodySizeMiddleware,
        upload_max_bytes=cfg.max_upload_size_bytes + _UPLOAD_FRAMING_OVERHEAD_BYTES,
    )
    app.add_middleware(CSRFSPAHeaderMiddleware)
    app.add_middleware(SecurityHeadersMiddleware, hsts_enabled=cfg.session_cookie_secure)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-Requested-With", "X-Organization-Id", "X-Request-ID"],
    )
    app.add_middleware(RequestIDAndLoggingMiddleware)

    @app.get("/health", tags=["health"])
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": cfg.app_version, "env": cfg.app_env}

    @app.get("/health/ready", tags=["health"])
    async def health_ready(request: Request) -> JSONResponse:
        db_manager: DatabaseManager = request.app.state.db

        async def _check_db() -> None:
            async with db_manager.session_factory() as session:
                await session.execute(text("SELECT 1"))

        try:
            await asyncio.wait_for(_check_db(), timeout=_HEALTH_READY_TIMEOUT_SECONDS)
            return JSONResponse(
                status_code=200,
                content={"status": "ready", "database": "connected", "version": cfg.app_version},
            )
        except Exception:
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "database": "disconnected"},
            )

    api_v1 = APIRouter(prefix="/api/v1")
    api_v1.include_router(auth_router)
    api_v1.include_router(organizations_router)
    api_v1.include_router(audit_router)
    api_v1.include_router(documents_router)
    api_v1.include_router(extraction_router)
    api_v1.include_router(reviews_router)
    api_v1.include_router(rag_router)
    api_v1.include_router(workflows_router)
    api_v1.include_router(notifications_router)
    api_v1.include_router(eval_router)
    api_v1.include_router(processing_router)
    if is_dev_outbox_enabled(cfg):
        api_v1.include_router(dev_outbox_router)
    app.include_router(api_v1)

    return app
