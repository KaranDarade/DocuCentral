"""HTTP middleware: Request ID correlation, security headers, CSRF, and body size limits."""

import re
import time
import uuid

import structlog
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import request_id_ctx

logger = structlog.get_logger("docucentral.http")

_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_DEFAULT_MAX_BODY_BYTES = 1_048_576  # 1 MiB for standard API JSON/form requests
_UPLOAD_FRAMING_OVERHEAD_BYTES = 1_048_576  # 1 MiB multipart headers/boundaries headroom


def _sanitize_request_id(raw_value: str | None) -> str:
    """Return validated X-Request-ID or a fresh UUID4 if absent/malformed."""
    if raw_value is not None and _REQUEST_ID_RE.fullmatch(raw_value):
        return raw_value
    return str(uuid.uuid4())


class _BodyTooLarge(BaseException):
    """Internal control-flow signal raised when streamed request bytes exceed the cap."""

    def __init__(self, limit_bytes: int) -> None:
        self.limit_bytes = limit_bytes
        super().__init__(f"Request body exceeds {limit_bytes} bytes")


def _payload_too_large_response(limit_bytes: int) -> JSONResponse:
    return JSONResponse(
        status_code=413,
        content={
            "error": {
                "code": "payload_too_large",
                "message": f"Request body exceeds maximum allowed size of {limit_bytes} bytes.",
                "request_id": request_id_ctx.get(),
            }
        },
    )


def _invalid_content_length_response() -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "error": {
                "code": "invalid_content_length",
                "message": "Invalid Content-Length header.",
                "request_id": request_id_ctx.get(),
            }
        },
    )


class MaxBodySizeMiddleware:
    """Pure ASGI middleware enforcing hard upfront and streamed request body limits."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        upload_max_bytes: int,
        default_max_bytes: int = _DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        self.app = app
        self._default_max_bytes = default_max_bytes
        self._upload_max_bytes = upload_max_bytes

    def _limit_for_request(self, method: str, path: str) -> int:
        if method == "POST" and path.rstrip("/") == "/api/v1/documents":
            return self._upload_max_bytes
        return self._default_max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", ""))
        limit = self._limit_for_request(method, path)

        declared_lengths: list[int] = []
        for name, value in scope.get("headers", ()):
            if name.lower() == b"content-length":
                try:
                    raw_len = value.decode("latin-1").strip()
                except UnicodeDecodeError:
                    response = _invalid_content_length_response()
                    await response(scope, receive, send)
                    return
                if not raw_len.isascii() or not raw_len.isdigit():
                    response = _invalid_content_length_response()
                    await response(scope, receive, send)
                    return
                declared_lengths.append(int(raw_len))

        if declared_lengths:
            if len(set(declared_lengths)) > 1:
                response = _invalid_content_length_response()
                await response(scope, receive, send)
                return
            if declared_lengths[0] > limit:
                response = _payload_too_large_response(limit)
                await response(scope, receive, send)
                return

        received_bytes = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received_bytes
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body", b"")
                received_bytes += len(body)
                if received_bytes > limit:
                    raise _BodyTooLarge(limit)
            return message

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, send_wrapper)
        except _BodyTooLarge as exc:
            if response_started:
                raise
            response = _payload_too_large_response(exc.limit_bytes)
            await response(scope, receive, send)


class RequestIDAndLoggingMiddleware(BaseHTTPMiddleware):
    """Attach validated X-Request-ID and emit structured JSON access logs."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        req_id = _sanitize_request_id(request.headers.get("X-Request-ID"))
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
    """Add baseline HTTP security, optional HSTS, and auth no-store headers."""

    def __init__(self, app: ASGIApp, *, hsts_enabled: bool = False) -> None:
        super().__init__(app)
        self._hsts_enabled = hsts_enabled

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if self._hsts_enabled:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        if request.url.path == "/api/v1/auth" or request.url.path.startswith("/api/v1/auth/"):
            response.headers["Cache-Control"] = "no-store"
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
