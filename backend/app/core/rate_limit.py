"""Bounded in-memory sliding-window rate limiter and proxy-aware client IP resolver."""

import ipaddress
import time
from collections import OrderedDict, deque
from collections.abc import Sequence
from functools import lru_cache
from threading import Lock

from fastapi import Request

from app.core.config import Settings
from app.core.exceptions import RateLimitError

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


@lru_cache(maxsize=32)
def _parse_trusted_networks(cidrs: tuple[str, ...]) -> tuple[IPNetwork, ...]:
    networks: list[IPNetwork] = []
    for raw in cidrs:
        cleaned = raw.strip()
        if not cleaned:
            continue
        networks.append(ipaddress.ip_network(cleaned, strict=False))
    return tuple(networks)


def _parse_ip(raw: str | None) -> IPAddress | None:
    if not raw:
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _is_trusted_proxy(ip: IPAddress, trusted_networks: tuple[IPNetwork, ...]) -> bool:
    return any(ip in net for net in trusted_networks)


def extract_client_ip(request: Request, settings: Settings) -> str:
    """Resolve client IP safely without trusting client-spoofable forwarding headers.

    When ``trust_proxy_headers`` is enabled and the direct TCP peer belongs to
    ``trusted_proxy_cidrs``:
    1. Prefer ``X-Real-IP`` (overwritten by Caddy with ``{remote_host}``).
    2. Otherwise walk ``X-Forwarded-For`` from right to left, skipping trusted proxy
       hops, and return the rightmost untrusted client IP (never the leftmost hop).
    """
    peer_raw = request.client.host if request.client else None
    peer_ip = _parse_ip(peer_raw)

    if settings.trust_proxy_headers and peer_ip is not None:
        trusted_networks = _parse_trusted_networks(tuple(settings.trusted_proxy_cidrs))
        if _is_trusted_proxy(peer_ip, trusted_networks):
            real_ip = _parse_ip(request.headers.get("X-Real-IP"))
            if real_ip is not None:
                return str(real_ip)[:64]

            forwarded_for = request.headers.get("X-Forwarded-For")
            if forwarded_for:
                rightmost_valid: IPAddress | None = None
                for hop in reversed(forwarded_for.split(",")):
                    hop_ip = _parse_ip(hop)
                    if hop_ip is None:
                        continue
                    if rightmost_valid is None:
                        rightmost_valid = hop_ip
                    if not _is_trusted_proxy(hop_ip, trusted_networks):
                        return str(hop_ip)[:64]
                if rightmost_valid is not None:
                    return str(rightmost_valid)[:64]

    if peer_ip is not None:
        return str(peer_ip)[:64]
    return peer_raw[:64] if peer_raw else "unknown"


class SlidingWindowRateLimiter:
    """Thread-safe bounded sliding-window rate limiter keyed by client/action identifier."""

    def __init__(
        self,
        max_requests: int = 20,
        window_seconds: int = 60,
        max_buckets: int = 10_000,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_buckets = max(1, max_buckets)
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = Lock()

    def configure(
        self,
        *,
        max_requests: int,
        window_seconds: int,
        max_buckets: int = 10_000,
    ) -> None:
        """Update limiter quotas from runtime Settings."""
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_buckets = max(1, max_buckets)

    def check(
        self,
        key: str,
        *,
        settings: Settings | None = None,
        max_requests: int | None = None,
        window_seconds: int | None = None,
    ) -> None:
        """Record a request for key or raise RateLimitError if window quota is exceeded."""
        self.check_many(
            (key,),
            settings=settings,
            max_requests=max_requests,
            window_seconds=window_seconds,
        )

    def check_many(
        self,
        keys: Sequence[str],
        *,
        settings: Settings | None = None,
        max_requests: int | None = None,
        window_seconds: int | None = None,
    ) -> None:
        """Atomically verify and record independent rate-limit keys for a single request."""
        if not keys:
            return
        limit = (
            max_requests
            if max_requests is not None
            else (settings.auth_rate_limit_max_requests if settings else self.max_requests)
        )
        window = (
            window_seconds
            if window_seconds is not None
            else (settings.auth_rate_limit_window_seconds if settings else self.window_seconds)
        )
        cap = settings.auth_rate_limit_max_buckets if settings else self.max_buckets

        now = time.monotonic()
        cutoff = now - window
        with self._lock:
            for key in keys:
                bucket = self._buckets.get(key)
                if bucket is not None:
                    self._buckets.move_to_end(key)
                    while bucket and bucket[0] <= cutoff:
                        bucket.popleft()
                    if len(bucket) >= limit:
                        raise RateLimitError("Too many requests. Please try again later.")
                elif limit <= 0:
                    raise RateLimitError("Too many requests. Please try again later.")

            for key in keys:
                bucket = self._buckets.get(key)
                if bucket is None:
                    # Evict expired head buckets or oldest LRU entry if full
                    while len(self._buckets) >= cap:
                        oldest_key, oldest_bucket = next(iter(self._buckets.items()))
                        while oldest_bucket and oldest_bucket[0] <= cutoff:
                            oldest_bucket.popleft()
                        if not oldest_bucket or len(self._buckets) >= cap:
                            self._buckets.pop(oldest_key, None)
                    bucket = deque()
                    self._buckets[key] = bucket
                bucket.append(now)

    def bucket_count(self) -> int:
        with self._lock:
            return len(self._buckets)

    def reset(self) -> None:
        """Clear all recorded buckets (primarily for test isolation)."""
        with self._lock:
            self._buckets.clear()
