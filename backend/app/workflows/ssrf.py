"""SSRF validation, IP-pinned outbound transport, and HMAC-SHA256 webhook signing."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
from dataclasses import dataclass
from urllib.parse import ParseResult, urlparse, urlunparse

import httpx

from app.audit.assistant import (
    AuditAssistantPrivacyError,
    PinnedIPTransport,
    _format_pinned_authority,
    _parse_literal_ip,
    _resolve_tcp_ips,
    _resolve_tcp_ips_async,
    _unwrap_ip,
)
from app.core.exceptions import BadRequestError

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_NAT64_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)
_BLOCKED_EXACT_HOSTNAMES = frozenset({"localhost", "metadata.google.internal"})
_BLOCKED_HOST_SUFFIXES = (".localhost", ".internal", ".local")
_DEFAULT_WEBHOOK_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


@dataclass(frozen=True)
class ValidatedWebhookTarget:
    """Validated webhook URL bound to its resolved IP(s) and original Host/SNI identity."""

    original_url: str
    pinned_url: str
    host_header: str
    sni_hostname: str | None
    resolved_ips: tuple[str, ...]
    pinned_ip: str


def _is_blocked_webhook_ip(
    raw_ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """Return True if an IP falls in any non-global, private, CGNAT, or NAT64 range."""
    ip_obj = _unwrap_ip(str(raw_ip))
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if any(ip_obj in net for net in _NAT64_NETWORKS):
            return True
        if ip_obj.sixtofour is not None and _is_blocked_webhook_ip(ip_obj.sixtofour):
            return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        return True
    return (
        not ip_obj.is_global
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _parse_webhook_url_parts(
    url: str, *, allow_private_ips: bool = False
) -> tuple[str, ParseResult, str, int]:
    """Validate webhook URL structure, scheme, credentials, fragments, and literal hosts/IPs."""
    cleaned = url.strip()
    if not cleaned:
        raise BadRequestError("Webhook URL must use http:// or https:// with a valid host.")
    if "#" in cleaned:
        raise BadRequestError("Webhook URL must not contain fragments.")

    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise BadRequestError("Webhook URL must use http:// or https:// with a valid host.")
    if parsed.username is not None or parsed.password is not None:
        raise BadRequestError("Webhook URL must not contain embedded credentials.")
    if parsed.fragment:
        raise BadRequestError("Webhook URL must not contain fragments.")
    if not allow_private_ips and scheme != "https":
        raise BadRequestError("Production webhooks must use https://.")

    hostname = parsed.hostname.lower().rstrip(".")
    if not hostname:
        raise BadRequestError("Webhook URL must use http:// or https:// with a valid host.")
    if not allow_private_ips and (
        hostname in _BLOCKED_EXACT_HOSTNAMES or hostname.endswith(_BLOCKED_HOST_SUFFIXES)
    ):
        raise BadRequestError("Webhook hostname resolves to restricted internal target.")

    literal_ip = _parse_literal_ip(hostname)
    if literal_ip is not None and not allow_private_ips and _is_blocked_webhook_ip(literal_ip):
        raise BadRequestError("Webhook destination resolves to a blocked internal IP range.")

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise BadRequestError("Webhook URL contains an invalid port.") from exc

    port = explicit_port or (443 if scheme == "https" else 80)
    return cleaned, parsed, hostname, port


def validate_webhook_url_syntax(url: str, *, allow_private_ips: bool = False) -> str:
    """Validate webhook URL syntax and literal host/IP without performing DNS lookups."""
    cleaned, _parsed, _hostname, _port = _parse_webhook_url_parts(
        url, allow_private_ips=allow_private_ips
    )
    return cleaned


def _build_validated_target(
    *,
    cleaned_url: str,
    parsed: ParseResult,
    hostname: str,
    resolved_ips: tuple[str, ...],
    allow_private_ips: bool,
) -> ValidatedWebhookTarget:
    if not resolved_ips:
        raise BadRequestError(f"Unable to resolve webhook hostname: {hostname}")

    if not allow_private_ips:
        for ip_str in resolved_ips:
            if _is_blocked_webhook_ip(_unwrap_ip(ip_str)):
                raise BadRequestError(
                    "Webhook destination resolves to a blocked internal IP range."
                )

    scheme = parsed.scheme.lower()
    pinned_ip = resolved_ips[0]
    pinned_authority = _format_pinned_authority(pinned_ip, scheme, parsed.port)
    pinned_url = urlunparse(
        (
            scheme,
            pinned_authority,
            parsed.path or "",
            parsed.params,
            parsed.query,
            "",
        )
    )

    default_port = 443 if scheme == "https" else 80
    header_host = f"[{hostname}]" if ":" in hostname else hostname
    host_header = (
        header_host
        if (parsed.port is None or parsed.port == default_port)
        else f"{header_host}:{parsed.port}"
    )
    sni_hostname: str | None = None if _parse_literal_ip(hostname) is not None else hostname

    return ValidatedWebhookTarget(
        original_url=cleaned_url,
        pinned_url=pinned_url,
        host_header=host_header,
        sni_hostname=sni_hostname,
        resolved_ips=resolved_ips,
        pinned_ip=pinned_ip,
    )


def build_syntax_only_webhook_target(
    url: str, *, allow_private_ips: bool = False
) -> ValidatedWebhookTarget:
    """Construct a syntax-validated target without DNS resolution (for injected mock clients)."""
    cleaned, parsed, hostname, _port = _parse_webhook_url_parts(
        url, allow_private_ips=allow_private_ips
    )
    scheme = parsed.scheme.lower()
    default_port = 443 if scheme == "https" else 80
    header_host = f"[{hostname}]" if ":" in hostname else hostname
    host_header = (
        header_host
        if (parsed.port is None or parsed.port == default_port)
        else f"{header_host}:{parsed.port}"
    )
    sni_hostname: str | None = None if _parse_literal_ip(hostname) is not None else hostname
    return ValidatedWebhookTarget(
        original_url=cleaned,
        pinned_url=cleaned,
        host_header=host_header,
        sni_hostname=sni_hostname,
        resolved_ips=(),
        pinned_ip="",
    )


def validate_webhook_url(url: str, *, allow_private_ips: bool = False) -> str:
    """Validate outbound webhook URL scheme and synchronously resolved IPs against SSRF."""
    cleaned, parsed, hostname, port = _parse_webhook_url_parts(
        url, allow_private_ips=allow_private_ips
    )
    if allow_private_ips:
        return cleaned

    try:
        resolved_ips = _resolve_tcp_ips(hostname, port)
    except OSError as exc:
        raise BadRequestError(f"Unable to resolve webhook hostname: {hostname}") from exc

    _build_validated_target(
        cleaned_url=cleaned,
        parsed=parsed,
        hostname=hostname,
        resolved_ips=resolved_ips,
        allow_private_ips=allow_private_ips,
    )
    return cleaned


async def validate_webhook_url_async(
    url: str,
    *,
    allow_private_ips: bool = False,
    dns_timeout_seconds: float = 3.0,
    dns_max_concurrency: int = 8,
) -> ValidatedWebhookTarget:
    """Validate webhook URL and resolve DNS off the asyncio event loop with IP pinning."""
    cleaned, parsed, hostname, port = _parse_webhook_url_parts(
        url, allow_private_ips=allow_private_ips
    )
    if allow_private_ips:
        return build_syntax_only_webhook_target(cleaned, allow_private_ips=True)
    try:
        resolved_ips = await _resolve_tcp_ips_async(
            hostname,
            port,
            timeout_seconds=dns_timeout_seconds,
            max_concurrency=dns_max_concurrency,
            allow_external_ai=True,
            target_label="Webhook",
        )
    except AuditAssistantPrivacyError as exc:
        raise BadRequestError(str(exc)) from exc

    return _build_validated_target(
        cleaned_url=cleaned,
        parsed=parsed,
        hostname=hostname,
        resolved_ips=resolved_ips,
        allow_private_ips=allow_private_ips,
    )


def build_pinned_webhook_async_client(
    target: ValidatedWebhookTarget,
    *,
    timeout: httpx.Timeout | float | None = None,
    inner_transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Create a no-redirect, proxy-isolated, IP-pinned AsyncClient preserving Host & TLS SNI."""
    transport = PinnedIPTransport(
        host_header=target.host_header,
        sni_hostname=target.sni_hostname,
        inner=inner_transport,
    )
    return httpx.AsyncClient(
        transport=transport,
        timeout=timeout if timeout is not None else _DEFAULT_WEBHOOK_TIMEOUT,
        follow_redirects=False,
        trust_env=False,
    )


def sign_webhook_payload(secret: str, payload_bytes: bytes) -> str:
    """Return HMAC-SHA256 signature header value."""
    digest = hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"
