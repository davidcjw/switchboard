"""In-process per-key rate limiting (slice 6).

A sliding-window RPM counter kept in memory — no Redis, single instance, as the
PLAN dictates. Keyed by the key *hash* so it never holds a plaintext key. Time
is injected (`now`) so the pure windowing logic is deterministic under test;
callers pass `time.monotonic()`.

Thread-safe: `allow` runs under a lock because the dispatcher records spend in a
threadpool and the ASGI server may field requests concurrently. The check and
the record are one atomic step, so two simultaneous requests can't both slip
past a limit of N by reading the same pre-increment count.
"""

import threading
from collections import deque

WINDOW_SECONDS = 60.0


class RateLimiter:
    def __init__(self) -> None:
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, rpm_limit: int, now: float) -> bool:
        """Record a request and report whether it's within `rpm_limit`.

        Returns False (and records nothing) when the trailing 60s already holds
        `rpm_limit` requests, so a rejected request doesn't consume a slot."""
        with self._lock:
            window = self._events.setdefault(key, deque())
            cutoff = now - WINDOW_SECONDS
            while window and window[0] <= cutoff:
                window.popleft()
            if len(window) >= rpm_limit:
                return False
            window.append(now)
            return True
