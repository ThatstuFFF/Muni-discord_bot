"""Lightweight Japanese vocabulary extraction for the pet bot."""

from __future__ import annotations

import logging
import re
from typing import Any


LOGGER = logging.getLogger(__name__)

try:
    from sudachipy import Dictionary, SplitMode
except ImportError:  # pragma: no cover - exercised when the optional dependency is absent
    Dictionary = None  # type: ignore[assignment,misc]
    SplitMode = None  # type: ignore[assignment,misc]


_TOKENIZER: Any | None = None
_TOKENIZER_INITIALIZED = False
_SUDACHI_WARNING_SHOWN = False

_URL_OR_MENTION_RE = re.compile(
    r"(?:https?://\S+|www\.\S+|<[@#&!]\d+>|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,})",
    re.IGNORECASE,
)
_FALLBACK_TOKEN_RE = re.compile(
    r"[一-龯々〆ヵヶぁ-んァ-ヶーA-Za-z][一-龯々〆ヵヶぁ-んァ-ヶーA-Za-z0-9_-]{1,31}"
)
_HEX_TOKEN_RE = re.compile(r"^[0-9a-f]{24,}$", re.IGNORECASE)

# These words are too generic to make the bot feel server-specific.
STOPWORDS = frozenset(
    {
        "これ",
        "それ",
        "あれ",
        "ここ",
        "そこ",
        "どこ",
        "もの",
        "こと",
        "とき",
        "ため",
        "よう",
        "わけ",
        "やつ",
        "感じ",
        "全部",
        "自分",
        "今日",
        "明日",
        "昨日",
        "今週",
        "来週",
        "時間",
    }
)


def _get_tokenizer() -> Any | None:
    global _TOKENIZER, _TOKENIZER_INITIALIZED, _SUDACHI_WARNING_SHOWN

    if _TOKENIZER_INITIALIZED:
        return _TOKENIZER

    _TOKENIZER_INITIALIZED = True
    if Dictionary is None or SplitMode is None:
        if not _SUDACHI_WARNING_SHOWN:
            LOGGER.warning("SudachiPy is unavailable; using the regex vocabulary fallback.")
            _SUDACHI_WARNING_SHOWN = True
        return None

    try:
        _TOKENIZER = Dictionary().create()
    except Exception:
        LOGGER.exception("Could not initialize SudachiPy; using the regex fallback.")
        _TOKENIZER = None
    return _TOKENIZER


def _clean_text(text: str) -> str:
    return _URL_OR_MENTION_RE.sub(" ", text.replace("\x00", " "))


def _is_candidate(word: str) -> bool:
    candidate = word.strip().replace("\u3000", " ")
    if len(candidate) < 2 or len(candidate) > 32:
        return False
    if candidate in STOPWORDS or candidate.casefold() in STOPWORDS:
        return False
    if _HEX_TOKEN_RE.fullmatch(candidate):
        return False
    if candidate.isdigit() or not any(character.isalnum() for character in candidate):
        return False
    if candidate.startswith(("--", "__")):
        return False
    return True


def _sudachi_words(text: str) -> list[str]:
    tokenizer = _get_tokenizer()
    if tokenizer is None:
        return []

    words: list[str] = []
    try:
        tokens = tokenizer.tokenize(text, SplitMode.C)
        for token in tokens:
            parts_of_speech = token.part_of_speech()
            if not parts_of_speech or parts_of_speech[0] != "名詞":
                continue
            if len(parts_of_speech) > 1 and parts_of_speech[1] in {
                "非自立",
                "接尾",
                "数詞",
            }:
                continue
            # Preserve the server's visible spelling (for example ``ヴァロ``)
            # so references can use the same form users see.
            words.append(token.surface())
    except Exception:
        LOGGER.exception("SudachiPy failed while extracting vocabulary.")
        return []
    return words


def extract_vocabulary(text: str) -> list[str]:
    """Return unique, useful noun-like words while preserving their order."""

    cleaned = _clean_text(text)
    candidates = _sudachi_words(cleaned)
    if not candidates:
        candidates = _FALLBACK_TOKEN_RE.findall(cleaned)

    result: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        word = candidate.strip()
        if not _is_candidate(word):
            continue
        key = word.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(word)
    return result
