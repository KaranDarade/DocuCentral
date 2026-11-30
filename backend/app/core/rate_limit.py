"""In-memory sliding-window rate limiter for Phase 1 auth and password-reset endpoints.

Note: Single-process in-memory implementation suitable for Phase 1 modular monolith.
If deployed across multiple API replicas, back this interface with PostgreSQL or Redis.
"""

import time
from collections import defaultdict, deque
from threading import Lock

from app.core.exceptions import RateLimitError


class SlidingWindowRateLimiter:
    """Thread-safe sliding-window rate limiter keyed by client/action identifier."""

    def __init__(self, max_requests: int = 20, window_seconds: int = 60) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def check(self, key: str) -> None:
        """Record a request for key or raise RateLimitError if window quota is exceeded."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._buckets[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                raise RateLimitError("Too many requests. Please try again later.")
            bucket.append(now)

    def reset(self) -> None:
        """Clear all recorded buckets (primarily for test isolation)."""
        with self._lock:
            self._buckets.clear()
