from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable

# Sweep idle keys every this many calls, so memory tracks active clients
# rather than every IP/email ever seen.
SWEEP_EVERY = 256


class RateLimiter:
    """In-memory sliding window. Single-process by design (one container)."""

    def __init__(
        self, clock: Callable[[], float] = time.monotonic, *, sweep_every: int = SWEEP_EVERY
    ):
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._sweep_every = max(1, sweep_every)
        self._calls = 0
        self._max_window = 0.0

    def allow(self, key: str, *, max_hits: int, window_seconds: float) -> bool:
        now = self._clock()
        self._max_window = max(self._max_window, window_seconds)
        self._calls += 1
        if self._calls % self._sweep_every == 0:
            self._sweep(now)
        hits = self._hits.get(key)
        if hits is None:
            hits = self._hits[key] = deque()
        while hits and now - hits[0] >= window_seconds:
            hits.popleft()
        if len(hits) >= max_hits:
            if not hits:
                del self._hits[key]
            return False
        hits.append(now)
        return True

    def _sweep(self, now: float) -> None:
        """Drop keys whose newest hit is older than the largest window in use;
        no limit could still count them."""
        stale = [
            key for key, hits in self._hits.items()
            if not hits or now - hits[-1] >= self._max_window
        ]
        for key in stale:
            del self._hits[key]

    def __len__(self) -> int:
        return len(self._hits)
