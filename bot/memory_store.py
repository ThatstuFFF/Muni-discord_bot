"""SQLite-backed, channel-scoped memory and vocabulary storage."""

from __future__ import annotations

import re
import sqlite3
import threading
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


class MemoryStoreError(RuntimeError):
    """Raised when the local memory database cannot complete an operation."""


@dataclass(frozen=True)
class MemoryRecord:
    id: int
    subject: str | None
    content: str
    created_by: int
    created_at: str


@dataclass(frozen=True)
class MemorySaveResult:
    record: MemoryRecord
    inserted: bool


@dataclass(frozen=True)
class VocabularyEntry:
    word: str
    count: int


@dataclass(frozen=True)
class SpontaneousChannel:
    guild_id: int
    channel_id: int
    enabled: bool
    updated_by: int
    updated_at: str


def normalize_text(text: str) -> str:
    """Normalize text for comparisons without changing stored display text."""

    normalized = unicodedata.normalize("NFKC", str(text))
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized.casefold()


def _like_pattern(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class MemoryStore:
    """Small synchronous SQLite repository used through ``asyncio.to_thread``."""

    MEMORY_TEXT_LIMIT = 1000
    WORD_ROW_LIMIT = 5000
    SCHEMA_VERSION = 2

    def __init__(self, database_path: Path) -> None:
        self.path = Path(database_path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    def _initialize(self) -> None:
        try:
            with self._write_lock, self._connect() as connection:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = NORMAL")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version > self.SCHEMA_VERSION:
                    raise MemoryStoreError(
                        "The memory database was created by a newer bot version."
                    )
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        guild_id INTEGER NOT NULL,
                        discord_user_id INTEGER NOT NULL,
                        display_name TEXT NOT NULL,
                        message_count INTEGER NOT NULL DEFAULT 0,
                        last_seen_at TEXT NOT NULL,
                        PRIMARY KEY (guild_id, discord_user_id)
                    );

                    CREATE TABLE IF NOT EXISTS words (
                        guild_id INTEGER NOT NULL,
                        channel_id INTEGER NOT NULL,
                        word TEXT NOT NULL,
                        count INTEGER NOT NULL DEFAULT 0,
                        first_seen_at TEXT NOT NULL,
                        last_seen_at TEXT NOT NULL,
                        PRIMARY KEY (guild_id, channel_id, word)
                    );

                    CREATE TABLE IF NOT EXISTS user_words (
                        guild_id INTEGER NOT NULL,
                        channel_id INTEGER NOT NULL,
                        discord_user_id INTEGER NOT NULL,
                        word TEXT NOT NULL,
                        count INTEGER NOT NULL DEFAULT 0,
                        last_seen_at TEXT NOT NULL,
                        PRIMARY KEY (guild_id, channel_id, discord_user_id, word)
                    );

                    CREATE TABLE IF NOT EXISTS memories (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        guild_id INTEGER NOT NULL,
                        channel_id INTEGER NOT NULL,
                        subject TEXT,
                        normalized_subject TEXT,
                        content TEXT NOT NULL,
                        normalized_content TEXT NOT NULL,
                        created_by INTEGER NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS spontaneous_channels (
                        guild_id INTEGER NOT NULL,
                        channel_id INTEGER NOT NULL,
                        enabled INTEGER NOT NULL DEFAULT 1
                            CHECK (enabled IN (0, 1)),
                        updated_by INTEGER NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (guild_id, channel_id)
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_unique_content
                        ON memories(guild_id, channel_id, normalized_content);
                    CREATE INDEX IF NOT EXISTS idx_memories_scope_time
                        ON memories(guild_id, channel_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_memories_subject
                        ON memories(guild_id, channel_id, normalized_subject);
                    CREATE INDEX IF NOT EXISTS idx_words_frequency
                        ON words(guild_id, channel_id, count DESC, last_seen_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_user_words_frequency
                        ON user_words(
                            guild_id, channel_id, discord_user_id,
                            count DESC, last_seen_at DESC
                        );
                    CREATE INDEX IF NOT EXISTS idx_spontaneous_channels_enabled
                        ON spontaneous_channels(guild_id, enabled, channel_id);
                    """
                )
                if version < 1:
                    connection.execute("PRAGMA user_version = 1")
                if version < self.SCHEMA_VERSION:
                    connection.execute("PRAGMA user_version = 2")
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not initialize the memory database.") from exc

    @staticmethod
    def _memory_from_row(row: sqlite3.Row) -> MemoryRecord:
        return MemoryRecord(
            id=int(row["id"]),
            subject=row["subject"],
            content=str(row["content"]),
            created_by=int(row["created_by"]),
            created_at=str(row["created_at"]),
        )

    def record_message(
        self,
        *,
        guild_id: int,
        channel_id: int,
        discord_user_id: int,
        display_name: str,
        words: Iterable[str],
    ) -> None:
        """Update counters without retaining the message body."""

        unique_words = list(dict.fromkeys(str(word).strip() for word in words if word))
        timestamp = _now()
        safe_display_name = re.sub(r"[\r\n]+", " ", display_name).strip()[:100]
        if not safe_display_name:
            safe_display_name = "unknown"

        try:
            with self._write_lock, self._connect() as connection:
                connection.execute("BEGIN")
                connection.execute(
                    """
                    INSERT INTO users(
                        guild_id, discord_user_id, display_name,
                        message_count, last_seen_at
                    ) VALUES (?, ?, ?, 1, ?)
                    ON CONFLICT(guild_id, discord_user_id) DO UPDATE SET
                        display_name = excluded.display_name,
                        message_count = users.message_count + 1,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (guild_id, discord_user_id, safe_display_name, timestamp),
                )

                for word in unique_words:
                    safe_word = word[:64]
                    connection.execute(
                        """
                        INSERT INTO words(
                            guild_id, channel_id, word, count,
                            first_seen_at, last_seen_at
                        ) VALUES (?, ?, ?, 1, ?, ?)
                        ON CONFLICT(guild_id, channel_id, word) DO UPDATE SET
                            count = words.count + 1,
                            last_seen_at = excluded.last_seen_at
                        """,
                        (guild_id, channel_id, safe_word, timestamp, timestamp),
                    )
                    connection.execute(
                        """
                        INSERT INTO user_words(
                            guild_id, channel_id, discord_user_id, word,
                            count, last_seen_at
                        ) VALUES (?, ?, ?, ?, 1, ?)
                        ON CONFLICT(
                            guild_id, channel_id, discord_user_id, word
                        ) DO UPDATE SET
                            count = user_words.count + 1,
                            last_seen_at = excluded.last_seen_at
                        """,
                        (guild_id, channel_id, discord_user_id, safe_word, timestamp),
                    )

                self._prune_words(connection, guild_id, channel_id)
                connection.commit()
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not record vocabulary data.") from exc

    def _prune_words(
        self,
        connection: sqlite3.Connection,
        guild_id: int,
        channel_id: int,
    ) -> None:
        count = connection.execute(
            "SELECT COUNT(*) FROM words WHERE guild_id = ? AND channel_id = ?",
            (guild_id, channel_id),
        ).fetchone()[0]
        if count <= self.WORD_ROW_LIMIT:
            return

        delete_count = count - self.WORD_ROW_LIMIT
        connection.execute(
            """
            DELETE FROM words
            WHERE rowid IN (
                SELECT rowid FROM words
                WHERE guild_id = ? AND channel_id = ?
                ORDER BY count ASC, last_seen_at ASC
                LIMIT ?
            )
            """,
            (guild_id, channel_id, delete_count),
        )
        connection.execute(
            """
            DELETE FROM user_words
            WHERE guild_id = ? AND channel_id = ?
              AND word NOT IN (
                  SELECT word FROM words
                  WHERE guild_id = ? AND channel_id = ?
              )
            """,
            (guild_id, channel_id, guild_id, channel_id),
        )

    def save_memory(
        self,
        *,
        guild_id: int,
        channel_id: int,
        content: str,
        created_by: int,
        subject: str | None,
    ) -> MemorySaveResult:
        display_content = content.strip()
        if not display_content:
            raise ValueError("Memory content must not be empty.")
        if len(display_content) > self.MEMORY_TEXT_LIMIT:
            raise ValueError("Memory content is too long.")

        normalized_content = normalize_text(display_content)
        normalized_subject = normalize_text(subject) if subject else None
        timestamp = _now()

        try:
            with self._write_lock, self._connect() as connection:
                existing = connection.execute(
                    """
                    SELECT id, subject, content, created_by, created_at
                    FROM memories
                    WHERE guild_id = ? AND channel_id = ?
                      AND normalized_content = ?
                    """,
                    (guild_id, channel_id, normalized_content),
                ).fetchone()
                if existing is not None:
                    return MemorySaveResult(self._memory_from_row(existing), False)

                cursor = connection.execute(
                    """
                    INSERT INTO memories(
                        guild_id, channel_id, subject, normalized_subject,
                        content, normalized_content, created_by, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        guild_id,
                        channel_id,
                        subject,
                        normalized_subject,
                        display_content,
                        normalized_content,
                        created_by,
                        timestamp,
                    ),
                )
                memory_id = int(cursor.lastrowid)
                row = connection.execute(
                    """
                    SELECT id, subject, content, created_by, created_at
                    FROM memories WHERE id = ? AND guild_id = ? AND channel_id = ?
                    """,
                    (memory_id, guild_id, channel_id),
                ).fetchone()
                if row is None:
                    raise MemoryStoreError("The saved memory could not be reloaded.")
                return MemorySaveResult(self._memory_from_row(row), True)
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not save the memory.") from exc

    def search_memories(
        self,
        *,
        guild_id: int,
        channel_id: int,
        query: str = "",
        terms: Iterable[str] = (),
        limit: int = 5,
    ) -> list[MemoryRecord]:
        safe_limit = max(1, min(int(limit), 20))
        normalized_query = normalize_text(query)
        normalized_terms = list(
            dict.fromkeys(
                normalize_text(term)
                for term in terms
                if normalize_text(term) and len(normalize_text(term)) >= 2
            )
        )
        search_values = list(dict.fromkeys([normalized_query, *normalized_terms]))
        search_values = [value for value in search_values if value]

        conditions: list[str] = []
        parameters: list[object] = [guild_id, channel_id]
        for value in search_values:
            conditions.append(
                "(normalized_subject LIKE ? ESCAPE '\\' "
                "OR normalized_content LIKE ? ESCAPE '\\')"
            )
            pattern = _like_pattern(value)
            parameters.extend((pattern, pattern))

        where_search = " OR ".join(conditions) if conditions else "1 = 1"
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    f"""
                    SELECT id, subject, content, normalized_subject, normalized_content,
                           created_by, created_at
                    FROM memories
                    WHERE guild_id = ? AND channel_id = ? AND ({where_search})
                    ORDER BY created_at DESC
                    LIMIT 100
                    """,
                    parameters,
                ).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not search memories.") from exc

        def score(row: sqlite3.Row) -> tuple[int, str]:
            subject = row["normalized_subject"] or ""
            content = row["normalized_content"] or ""
            relevance = 0
            if normalized_query and normalized_query == subject:
                relevance += 100
            if normalized_query and normalized_query in subject:
                relevance += 50
            for term in normalized_terms:
                if term in subject:
                    relevance += 20
                elif term in content:
                    relevance += 5
            return relevance, str(row["created_at"])

        ordered_rows = sorted(rows, key=score, reverse=True)
        return [self._memory_from_row(row) for row in ordered_rows[:safe_limit]]

    def delete_user_memory(
        self,
        *,
        guild_id: int,
        channel_id: int,
        created_by: int,
        content: str,
    ) -> str:
        normalized_content = normalize_text(content)
        try:
            with self._write_lock, self._connect() as connection:
                rows = connection.execute(
                    """
                    SELECT id FROM memories
                    WHERE guild_id = ? AND channel_id = ?
                      AND created_by = ? AND normalized_content = ?
                    """,
                    (guild_id, channel_id, created_by, normalized_content),
                ).fetchall()
                if not rows:
                    return "not_found"
                if len(rows) != 1:
                    return "ambiguous"
                connection.execute(
                    """
                    DELETE FROM memories
                    WHERE id = ? AND guild_id = ? AND channel_id = ? AND created_by = ?
                    """,
                    (int(rows[0]["id"]), guild_id, channel_id, created_by),
                )
                return "deleted"
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not forget the memory.") from exc

    def delete_memory_by_id(
        self,
        *,
        guild_id: int,
        channel_id: int,
        memory_id: int,
    ) -> bool:
        try:
            with self._write_lock, self._connect() as connection:
                cursor = connection.execute(
                    """
                    DELETE FROM memories
                    WHERE id = ? AND guild_id = ? AND channel_id = ?
                    """,
                    (memory_id, guild_id, channel_id),
                )
                return cursor.rowcount == 1
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not delete the memory.") from exc

    def delete_memory_by_content_admin(
        self,
        *,
        guild_id: int,
        channel_id: int,
        content: str,
    ) -> str:
        normalized_content = normalize_text(content)
        try:
            with self._write_lock, self._connect() as connection:
                rows = connection.execute(
                    """
                    SELECT id FROM memories
                    WHERE guild_id = ? AND channel_id = ?
                      AND normalized_content = ?
                    """,
                    (guild_id, channel_id, normalized_content),
                ).fetchall()
                if not rows:
                    return "not_found"
                if len(rows) != 1:
                    return "ambiguous"
                connection.execute(
                    "DELETE FROM memories WHERE id = ? AND guild_id = ? AND channel_id = ?",
                    (int(rows[0]["id"]), guild_id, channel_id),
                )
                return "deleted"
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not delete the memory.") from exc

    def get_top_words(
        self,
        *,
        guild_id: int,
        channel_id: int,
        limit: int = 10,
        minimum_count: int = 3,
    ) -> list[VocabularyEntry]:
        safe_limit = max(1, min(int(limit), 30))
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    """
                    SELECT word, count FROM words
                    WHERE guild_id = ? AND channel_id = ? AND count >= ?
                    ORDER BY count DESC, last_seen_at DESC
                    LIMIT ?
                    """,
                    (guild_id, channel_id, max(1, minimum_count), safe_limit),
                ).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not read vocabulary data.") from exc
        return [VocabularyEntry(str(row["word"]), int(row["count"])) for row in rows]

    def get_user_top_words(
        self,
        *,
        guild_id: int,
        channel_id: int,
        discord_user_id: int,
        limit: int = 5,
        minimum_count: int = 2,
    ) -> list[VocabularyEntry]:
        safe_limit = max(1, min(int(limit), 20))
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    """
                    SELECT word, count FROM user_words
                    WHERE guild_id = ? AND channel_id = ?
                      AND discord_user_id = ? AND count >= ?
                    ORDER BY count DESC, last_seen_at DESC
                    LIMIT ?
                    """,
                    (
                        guild_id,
                        channel_id,
                        discord_user_id,
                        max(1, minimum_count),
                        safe_limit,
                    ),
                ).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not read user vocabulary data.") from exc
        return [VocabularyEntry(str(row["word"]), int(row["count"])) for row in rows]

    def find_known_words(
        self,
        *,
        guild_id: int,
        channel_id: int,
        words: Iterable[str],
        minimum_count: int = 1,
        limit: int = 20,
    ) -> list[VocabularyEntry]:
        """Return previously recorded channel words present in the candidates."""

        candidates = list(
            dict.fromkeys(
                str(word).strip() for word in words if str(word).strip()
            )
        )
        if not candidates:
            return []
        safe_limit = max(1, min(int(limit), 50))
        placeholders = ", ".join("?" for _ in candidates)
        parameters: list[object] = [guild_id, channel_id, max(1, minimum_count)]
        parameters.extend(candidates)
        parameters.append(safe_limit)
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    f"""
                    SELECT word, count FROM words
                    WHERE guild_id = ? AND channel_id = ? AND count >= ?
                      AND word IN ({placeholders})
                    ORDER BY count DESC, last_seen_at DESC
                    LIMIT ?
                    """,
                    parameters,
                ).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not find known vocabulary data.") from exc
        return [VocabularyEntry(str(row["word"]), int(row["count"])) for row in rows]

    def set_spontaneous_channel(
        self,
        *,
        guild_id: int,
        channel_id: int,
        enabled: bool,
        updated_by: int,
    ) -> None:
        """Enable or disable spontaneous joins for one guild channel."""

        timestamp = _now()
        try:
            with self._write_lock, self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO spontaneous_channels(
                        guild_id, channel_id, enabled, updated_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                        enabled = excluded.enabled,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (
                        guild_id,
                        channel_id,
                        int(bool(enabled)),
                        updated_by,
                        timestamp,
                    ),
                )
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not update spontaneous channel settings.") from exc

    def is_spontaneous_enabled(self, *, guild_id: int, channel_id: int) -> bool:
        """Return whether spontaneous joins are enabled for the channel."""

        try:
            with self._connect() as connection:
                row = connection.execute(
                    """
                    SELECT enabled FROM spontaneous_channels
                    WHERE guild_id = ? AND channel_id = ?
                    """,
                    (guild_id, channel_id),
                ).fetchone()
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not read spontaneous channel settings.") from exc
        return bool(row is not None and row["enabled"])

    def list_spontaneous_channels(
        self,
        *,
        guild_id: int,
        limit: int = 100,
    ) -> list[SpontaneousChannel]:
        """Return enabled spontaneous channels for a guild."""

        safe_limit = max(1, min(int(limit), 200))
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    """
                    SELECT guild_id, channel_id, enabled, updated_by, updated_at
                    FROM spontaneous_channels
                    WHERE guild_id = ? AND enabled = 1
                    ORDER BY channel_id
                    LIMIT ?
                    """,
                    (guild_id, safe_limit),
                ).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError("Could not list spontaneous channel settings.") from exc
        return [
            SpontaneousChannel(
                guild_id=int(row["guild_id"]),
                channel_id=int(row["channel_id"]),
                enabled=bool(row["enabled"]),
                updated_by=int(row["updated_by"]),
                updated_at=str(row["updated_at"]),
            )
            for row in rows
        ]
