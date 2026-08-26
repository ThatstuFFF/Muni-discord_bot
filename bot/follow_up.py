"""Short-lived follow-up state for call-and-response conversations."""

from __future__ import annotations

import time
from collections.abc import Callable


class FollowUpTracker:
    """Arm one automatic reply for the next message in a channel."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be greater than zero")
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._pending: dict[int, float] = {}

    def arm(self, channel_id: int) -> None:
        """Wait for one next message in the given channel."""

        self._pending[int(channel_id)] = self._clock() + self._ttl_seconds

    def consume(self, channel_id: int) -> bool:
        """Consume a pending follow-up, returning whether it was still valid."""

        key = int(channel_id)
        expires_at = self._pending.pop(key, None)
        if expires_at is None:
            return False
        if expires_at <= self._clock():
            return False
        return True
