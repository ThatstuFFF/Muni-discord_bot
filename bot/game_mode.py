"""Process-based GAME MODE state and fixed-reply cooldowns."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Any

import psutil


LOGGER = logging.getLogger(__name__)


class GameMode(str, Enum):
    """The two operating modes of the Discord bot."""

    NORMAL = "normal"
    GAME = "game"


@dataclass(frozen=True)
class GameModeTransition:
    """A state change detected by :class:`GameProcessMonitor`."""

    previous: GameMode
    current: GameMode
    detected_processes: tuple[str, ...]


class GameProcessMonitor:
    """Detect configured Windows process basenames and track mode transitions.

    This class only reads the process list. It never starts, stops, or otherwise
    controls a process. A ``None`` result from ``scan`` means the process list
    could not be read, so callers should keep the previous mode.
    """

    def __init__(
        self,
        process_names: Iterable[str],
        *,
        process_provider: Callable[..., Iterable[Any]] | None = None,
    ) -> None:
        configured: dict[str, str] = {}
        for raw_name in process_names:
            name = str(raw_name).strip()
            if name and name.casefold() not in configured:
                configured[name.casefold()] = name
        self._configured_processes = configured
        self._process_provider = process_provider or psutil.process_iter
        self._mode = GameMode.NORMAL
        self._detected_processes: tuple[str, ...] = ()

    @property
    def mode(self) -> GameMode:
        return self._mode

    @property
    def is_game_mode(self) -> bool:
        return self._mode is GameMode.GAME

    @property
    def configured_processes(self) -> tuple[str, ...]:
        return tuple(self._configured_processes.values())

    @property
    def detected_processes(self) -> tuple[str, ...]:
        return self._detected_processes

    @staticmethod
    def _process_name(process: Any) -> str | None:
        info = getattr(process, "info", None)
        if isinstance(info, dict):
            name = info.get("name")
            if name:
                return str(name).strip()

        name_method = getattr(process, "name", None)
        if callable(name_method):
            name = name_method()
            if name:
                return str(name).strip()
        return None

    def _read_running_processes(self) -> tuple[str, ...] | None:
        if not self._configured_processes:
            return ()

        detected_keys: set[str] = set()
        try:
            for process in self._process_provider(["name"]):
                try:
                    name = self._process_name(process)
                except (psutil.Error, OSError, AttributeError):
                    continue
                if name:
                    normalized_name = name.casefold()
                    if normalized_name in self._configured_processes:
                        detected_keys.add(normalized_name)
        except (psutil.Error, OSError) as exc:
            LOGGER.warning(
                "Could not inspect running processes (error_type=%s).",
                type(exc).__name__,
            )
            return None
        except Exception:
            LOGGER.exception("Unexpected error while inspecting running processes.")
            return None

        return tuple(
            configured_name
            for normalized_name, configured_name in self._configured_processes.items()
            if normalized_name in detected_keys
        )

    def scan(self) -> GameModeTransition | None:
        """Refresh the detected processes and return only actual mode changes."""

        detected_processes = self._read_running_processes()
        if detected_processes is None:
            return None

        self._detected_processes = detected_processes
        current_mode = GameMode.GAME if detected_processes else GameMode.NORMAL
        if current_mode is self._mode:
            return None

        transition = GameModeTransition(
            previous=self._mode,
            current=current_mode,
            detected_processes=detected_processes,
        )
        self._mode = current_mode
        return transition


class GameReplyCooldown:
    """Per-channel cooldown with an in-flight reservation for fixed replies."""

    def __init__(
        self,
        *,
        cooldown_seconds: float = 45.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if cooldown_seconds <= 0:
            raise ValueError("cooldown_seconds must be greater than zero")
        self._cooldown_seconds = float(cooldown_seconds)
        self._clock = clock
        self._last_replies: dict[int, float] = {}
        self._in_flight: set[int] = set()

    def can_reply(self, channel_id: int) -> bool:
        key = int(channel_id)
        if key in self._in_flight:
            return False
        last_reply = self._last_replies.get(key)
        if last_reply is None:
            return True
        if self._clock() - last_reply >= self._cooldown_seconds:
            self._last_replies.pop(key, None)
            return True
        return False

    def reserve(self, channel_id: int) -> bool:
        key = int(channel_id)
        if not self.can_reply(key):
            return False
        self._in_flight.add(key)
        return True

    def confirm(self, channel_id: int) -> None:
        key = int(channel_id)
        self._in_flight.discard(key)
        self._last_replies[key] = self._clock()

    def release(self, channel_id: int) -> None:
        self._in_flight.discard(int(channel_id))

    def clear(self) -> None:
        self._last_replies.clear()
        self._in_flight.clear()
