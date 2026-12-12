"""HTTP middleware: Request ID correlation, security headers, and SPA CSRF enforcement."""

import time
import uuid

import structlog
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from app.core.logging import request_id_ctx

logger = structlog.get_logger("docucentral.http")

_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class RequestIDAndLoggingMiddleware(BaseHTTPMiddleware):
    """Attach X-Request-ID and emit structured JSON access logs."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        req_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        token = request_id_ctx.set(req_id)
        start = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            request_id_ctx.reset(token)

        response.headers["X-Request-ID"] = req_id
        logger.info(
            "http_request",
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
            duration_ms=duration_ms,
            request_id=req_id,
        )
        return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add baseline HTTP security headers to all responses."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return response


class CSRFSPAHeaderMiddleware(BaseHTTPMiddleware):
    """Require X-Requested-With: XMLHttpRequest on state-changing API requests.

    Limitation: Standard HTML <form> submissions cannot attach custom headers.
    DocuCentral's SPA uses fetch() with JSON payloads; if server-rendered HTML forms
    are ever introduced, a Synchronizer or Double-Submit CSRF token must be added.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if (
            request.method in _STATE_CHANGING_METHODS
            and request.url.path.startswith("/api/")
            and request.headers.get("X-Requested-With") != "XMLHttpRequest"
        ):
            return JSONResponse(
                status_code=403,
                content={
                    "error": {
                        "code": "csrf_header_missing",
                        "message": "Missing required X-Requested-With header.",
                        "request_id": request_id_ctx.get(),
                    }
                },
            )
        return await call_next(request)
