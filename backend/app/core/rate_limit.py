"""Bounded in-memory sliding-window rate limiter and proxy-aware client IP resolver."""

import time
from collections import OrderedDict, deque
from threading import Lock

from fastapi import Request

from app.core.config import Settings
from app.core.exceptions import RateLimitError


def extract_client_ip(request: Request, settings: Settings) -> str:
    """Resolve the client IP, honoring forwarded headers only when explicitly trusted."""
    if settings.trust_proxy_headers:
        forwarded_for = request.headers.get("X-Forwarded-For")
        if forwarded_for:
            first_hop = forwarded_for.split(",")[0].strip()
            if first_hop:
                return first_hop[:64]
        real_ip = request.headers.get("X-Real-IP")
        if real_ip and real_ip.strip():
            return real_ip.strip()[:64]
    return request.client.host if request.client else "unknown"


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

    def check(self, key: str, *, settings: Settings | None = None) -> None:
        """Record a request for key or raise RateLimitError if window quota is exceeded."""
        limit = settings.auth_rate_limit_max_requests if settings else self.max_requests
        window = settings.auth_rate_limit_window_seconds if settings else self.window_seconds
        cap = settings.auth_rate_limit_max_buckets if settings else self.max_buckets

        now = time.monotonic()
        cutoff = now - window
        with self._lock:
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
            else:
                self._buckets.move_to_end(key)

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                raise RateLimitError("Too many requests. Please try again later.")
            bucket.append(now)

    def bucket_count(self) -> int:
        with self._lock:
            return len(self._buckets)

    def reset(self) -> None:
        """Clear all recorded buckets (primarily for test isolation)."""
        with self._lock:
            self._buckets.clear()
