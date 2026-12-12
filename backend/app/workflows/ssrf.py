"""SSRF validation and HMAC-SHA256 webhook signing helpers."""

import hashlib
import hmac
import ipaddress
import socket
from urllib.parse import urlparse

from app.core.exceptions import BadRequestError


def validate_webhook_url(url: str, *, allow_private_ips: bool = False) -> str:
    """Validate outbound webhook URL scheme and resolved IP addresses against SSRF."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise BadRequestError("Webhook URL must use http:// or https:// with a valid host.")
    if not allow_private_ips and parsed.scheme != "https":
        raise BadRequestError("Production webhooks must use https://.")

    hostname = parsed.hostname.lower()
    if not allow_private_ips and hostname in {"localhost", "metadata.google.internal"}:
        raise BadRequestError("Webhook hostname resolves to restricted internal target.")

    if allow_private_ips:
        return url.strip()

    try:
        addr_infos = socket.getaddrinfo(hostname, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise BadRequestError(f"Unable to resolve webhook hostname: {hostname}") from exc

    for info in addr_infos:
        ip_str = str(info[4][0])
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise BadRequestError("Webhook destination resolves to a blocked internal IP range.")
    return url.strip()


def sign_webhook_payload(secret: str, payload_bytes: bytes) -> str:
    """Return HMAC-SHA256 signature header value."""
    digest = hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"
