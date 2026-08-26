"""Lightweight state and probability helpers for spontaneous joins."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable


class RecentChatActivity:
    """Track only recent author IDs, without retaining message contents."""

    def __init__(
        self,
        *,
        window_seconds: float = 60.0,
        max_entries: int = 100,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if window_seconds <= 0:
            raise ValueError("window_seconds must be greater than zero")
        if max_entries <= 0:
            raise ValueError("max_entries must be greater than zero")
        self._window_seconds = window_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._messages: dict[int, deque[tuple[float, int]]] = {}

    def record(self, channel_id: int, author_id: int) -> None:
        key = int(channel_id)
        entries = self._messages.setdefault(key, deque())
        now = self._clock()
        self._prune(entries, now)
        entries.append((now, int(author_id)))
        while len(entries) > self._max_entries:
            entries.popleft()

    def snapshot(self, channel_id: int) -> tuple[int, int]:
        key = int(channel_id)
        entries = self._messages.get(key)
        if entries is None:
            return 0, 0
        self._prune(entries, self._clock())
        if not entries:
            self._messages.pop(key, None)
            return 0, 0
        return len(entries), len({author_id for _, author_id in entries})

    def is_active(
        self,
        channel_id: int,
        *,
        minimum_messages: int = 3,
        minimum_users: int = 2,
    ) -> bool:
        message_count, user_count = self.snapshot(channel_id)
        return message_count >= minimum_messages and user_count >= minimum_users

    def clear(self, channel_id: int) -> None:
        self._messages.pop(int(channel_id), None)

    def _prune(self, entries: deque[tuple[float, int]], now: float) -> None:
        cutoff = now - self._window_seconds
        while entries and entries[0][0] <= cutoff:
            entries.popleft()


class SpontaneousGuard:
    """Enforce per-channel cooldown and a short burst limit."""

    def __init__(
        self,
        *,
        cooldown_seconds: float = 120.0,
        burst_window_seconds: float = 300.0,
        burst_limit: int = 3,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if cooldown_seconds <= 0:
            raise ValueError("cooldown_seconds must be greater than zero")
        if burst_window_seconds <= 0:
            raise ValueError("burst_window_seconds must be greater than zero")
        if burst_limit <= 0:
            raise ValueError("burst_limit must be greater than zero")
        self._cooldown_seconds = cooldown_seconds
        self._burst_window_seconds = burst_window_seconds
        self._burst_limit = burst_limit
        self._clock = clock
        self._last_join: dict[int, float] = {}
        self._joins: dict[int, deque[float]] = {}
        self._in_flight: set[int] = set()

    def can_join(self, channel_id: int) -> bool:
        key = int(channel_id)
        if key in self._in_flight:
            return False
        now = self._clock()
        joins = self._joins.get(key)
        if joins is not None:
            self._prune(joins, now)
            if not joins:
                self._joins.pop(key, None)
                joins = None

        last_join = self._last_join.get(key)
        if last_join is not None and now - last_join < self._cooldown_seconds:
            return False
        return joins is None or len(joins) < self._burst_limit

    def record_join(self, channel_id: int) -> None:
        key = int(channel_id)
        self._in_flight.discard(key)
        now = self._clock()
        joins = self._joins.setdefault(key, deque())
        self._prune(joins, now)
        joins.append(now)
        self._last_join[key] = now

    def reserve(self, channel_id: int) -> bool:
        """Reserve a channel before an asynchronous spontaneous generation."""

        key = int(channel_id)
        if not self.can_join(key):
            return False
        self._in_flight.add(key)
        return True

    def release(self, channel_id: int) -> None:
        """Release a failed or cancelled spontaneous generation."""

        self._in_flight.discard(int(channel_id))

    def confirm_join(self, channel_id: int) -> None:
        """Commit a reserved channel after the Discord message was sent."""

        self.record_join(channel_id)

    def clear(self, channel_id: int) -> None:
        key = int(channel_id)
        self._last_join.pop(key, None)
        self._joins.pop(key, None)
        self._in_flight.discard(key)

    def _prune(self, joins: deque[float], now: float) -> None:
        cutoff = now - self._burst_window_seconds
        while joins and joins[0] <= cutoff:
            joins.popleft()


def spontaneous_probability(
    *,
    active_chat: bool,
    known_word: bool,
    base_chance: float = 0.02,
    active_bonus: float = 0.03,
    known_word_bonus: float = 0.05,
    max_chance: float = 0.15,
) -> float:
    """Calculate a bounded chance without consulting an LLM."""

    if max_chance < 0:
        raise ValueError("max_chance must not be negative")
    chance = base_chance
    if active_chat:
        chance += active_bonus
    if known_word:
        chance += known_word_bonus
    return min(max_chance, max(0.0, chance))
