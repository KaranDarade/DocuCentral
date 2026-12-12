"""Development-only in-memory email outbox API (explicitly gated and local-only)."""

from __future__ import annotations

import hmac
import ipaddress
from datetime import datetime
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from app.auth.email import DEV_OUTBOX_MAX_MESSAGES, EmailMessage, get_dev_outbox
from app.core.config import Settings, get_settings
from app.core.exceptions import ForbiddenError, NotFoundError

_DEV_OUTBOX_ALLOWED_ENVS = frozenset({"development", "dev", "local", "test"})

router = APIRouter(prefix="/dev/outbox", tags=["dev-outbox"])


def is_dev_outbox_enabled(settings: Settings) -> bool:
    """Return True strictly for explicit local/dev/test envs using ConsoleEmailProvider."""
    return (
        settings.app_env.lower().strip() in _DEV_OUTBOX_ALLOWED_ENVS
        and settings.email_provider.lower().strip() == "console"
    )


def _unwrap_ip(peer_host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip_obj = ipaddress.ip_address(peer_host)
    except ValueError:
        return None
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _is_loopback_peer(peer_host: str) -> bool:
    if peer_host == "testclient":
        return True
    ip_obj = _unwrap_ip(peer_host)
    return ip_obj is not None and ip_obj.is_loopback


def _is_trusted_private_docker_peer(peer_host: str, settings: Settings) -> bool:
    if not settings.dev_outbox_trusted_cidrs:
        return False
    ip_obj = _unwrap_ip(peer_host)
    if ip_obj is None:
        return False
    if (
        ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
        or not ip_obj.is_private
        or ip_obj.is_global
    ):
        return False
    for raw_cidr in settings.dev_outbox_trusted_cidrs:
        try:
            net = ipaddress.ip_network(raw_cidr.strip(), strict=False)
        except ValueError:
            continue
        if (
            ip_obj.version == net.version
            and ip_obj in net
            and not net.is_global
            and not net.is_link_local
        ):
            return True
    return False


def _is_local_origin(origin_header: str) -> bool:
    try:
        parsed = urlparse(origin_header.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme in {"http", "https"} and host in {"localhost", "127.0.0.1", "::1"}


async def require_dev_outbox_access(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> None:
    """Verify dev outbox is enabled and peer + proxy secret satisfy local boundary."""
    if not is_dev_outbox_enabled(settings):
        raise NotFoundError("Not found.")

    # Ignore forwarded client headers (X-Forwarded-For / X-Real-IP / Forwarded) completely.
    peer_host = request.client.host if request.client is not None else ""
    is_loopback = _is_loopback_peer(peer_host)
    is_trusted_docker = _is_trusted_private_docker_peer(peer_host, settings)

    if not is_loopback and not is_trusted_docker:
        raise ForbiddenError("Development outbox is restricted to local development.")

    origin = request.headers.get("Origin")
    if origin is not None and not _is_local_origin(origin):
        raise ForbiddenError("Cross-origin access to development outbox is forbidden.")

    expected_secret = (settings.dev_outbox_proxy_secret or "").strip()
    provided_secret = request.headers.get("X-Dev-Outbox-Key", "")

    if is_trusted_docker:
        if not expected_secret or not hmac.compare_digest(provided_secret, expected_secret):
            raise ForbiddenError("Invalid or missing development outbox proxy credentials.")
        return

    # Loopback peer: if a proxy secret is configured, require matching X-Dev-Outbox-Key.
    if expected_secret and not hmac.compare_digest(provided_secret, expected_secret):
        raise ForbiddenError("Invalid or missing development outbox proxy credentials.")


class DevOutboxSummaryResponse(BaseModel):
    id: str
    kind: str
    to: str
    subject: str
    action_url: str
    created_at: datetime


class DevOutboxMessageResponse(DevOutboxSummaryResponse):
    body: str
    html_body: str | None = None


class DevOutboxListResponse(BaseModel):
    items: list[DevOutboxSummaryResponse]
    total: int
    max_capacity: int = DEV_OUTBOX_MAX_MESSAGES


class DevOutboxClearResponse(BaseModel):
    cleared: int
    message: str


def _to_summary(msg: EmailMessage) -> DevOutboxSummaryResponse:
    return DevOutboxSummaryResponse(
        id=msg.id,
        kind=msg.kind,
        to=msg.to,
        subject=msg.subject,
        action_url=msg.action_url,
        created_at=msg.created_at,
    )


def _to_detail(msg: EmailMessage) -> DevOutboxMessageResponse:
    return DevOutboxMessageResponse(
        id=msg.id,
        kind=msg.kind,
        to=msg.to,
        subject=msg.subject,
        action_url=msg.action_url,
        created_at=msg.created_at,
        body=msg.body,
        html_body=msg.html_body,
    )


@router.get("", response_model=DevOutboxListResponse)
async def list_dev_outbox(
    _: None = Depends(require_dev_outbox_access),
) -> DevOutboxListResponse:
    messages = list(reversed(get_dev_outbox()))
    return DevOutboxListResponse(
        items=[_to_summary(m) for m in messages],
        total=len(messages),
        max_capacity=DEV_OUTBOX_MAX_MESSAGES,
    )


@router.get("/{message_id}", response_model=DevOutboxMessageResponse)
async def get_dev_outbox_message(
    message_id: str,
    _: None = Depends(require_dev_outbox_access),
) -> DevOutboxMessageResponse:
    for msg in reversed(get_dev_outbox()):
        if msg.id == message_id:
            return _to_detail(msg)
    raise NotFoundError("Captured email not found.")


@router.delete("", response_model=DevOutboxClearResponse)
async def clear_dev_outbox(
    _: None = Depends(require_dev_outbox_access),
) -> DevOutboxClearResponse:
    outbox = get_dev_outbox()
    count = len(outbox)
    outbox.clear()
    return DevOutboxClearResponse(cleared=count, message="Development email outbox cleared.")
