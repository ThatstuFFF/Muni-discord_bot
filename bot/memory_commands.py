"""Pure command parsing helpers for memory and administrator commands."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class MemoryCommand:
    action: str
    content: str


@dataclass(frozen=True)
class AdminCommand:
    action: str
    argument: str = ""


@dataclass(frozen=True)
class SpontaneousCommand:
    action: str


def remove_leading_bot_address(
    content: str,
    *,
    bot_user_id: int | None,
    bot_name: str,
) -> str:
    """Remove a leading real mention or exact configured bot-name prefix."""

    remaining = content.strip()
    if bot_user_id is not None:
        mention_pattern = re.compile(rf"^<@!?{int(bot_user_id)}>\s*", re.IGNORECASE)
        remaining = mention_pattern.sub("", remaining, count=1).strip()

    configured_name = bot_name.strip()
    if configured_name and remaining.casefold().startswith(configured_name.casefold()):
        suffix = remaining[len(configured_name) :]
        if not suffix or suffix[0].isspace() or suffix[0] in ":：,，!！":
            remaining = suffix.lstrip(" \t\r\n:：,，!！")
    return remaining.strip()


def parse_memory_command(content: str) -> MemoryCommand | None:
    """Parse an explicitly addressed ``覚えて`` or ``忘れて`` command."""

    match = re.match(r"^(覚えて|忘れて)(?:\s+(.*))?$", content.strip(), re.DOTALL)
    if match is None:
        return None
    action = "remember" if match.group(1) == "覚えて" else "forget"
    return MemoryCommand(action=action, content=(match.group(2) or "").strip())


def parse_admin_command(content: str) -> AdminCommand | None:
    """Parse a no-LLM administrator command."""

    stripped = content.strip()
    if re.fullmatch(r"!botwords", stripped, re.IGNORECASE):
        return AdminCommand("botwords")
    if re.fullmatch(r"!status", stripped, re.IGNORECASE):
        return AdminCommand("status")

    memory_match = re.fullmatch(r"!memory(?:\s+(.+))?", stripped, re.IGNORECASE | re.DOTALL)
    if memory_match is not None:
        return AdminCommand("memory", (memory_match.group(1) or "").strip())

    forget_match = re.fullmatch(r"!forget\s+(.+)", stripped, re.IGNORECASE | re.DOTALL)
    if forget_match is not None:
        return AdminCommand("forget", forget_match.group(1).strip())

    return None


def parse_spontaneous_command(content: str) -> SpontaneousCommand | None:
    """Parse the Japanese command used to configure spontaneous joins."""

    match = re.fullmatch(
        r"!乱入(?:\s+(.+))?",
        content.strip(),
        re.IGNORECASE | re.DOTALL,
    )
    if match is None:
        return None
    action = (match.group(1) or "help").strip().casefold()
    if action not in {"help", "on", "off", "status", "list"}:
        action = "invalid"
    return SpontaneousCommand(action=action)


def extract_subject(content: str) -> str | None:
    """Extract the simple ``subjectは...`` form without using an LLM."""

    match = re.match(r"^\s*([^\s、。！？!?]{1,64})\s*は\s*.+$", content, re.DOTALL)
    if match is None:
        return None
    subject = match.group(1).strip()
    return subject or None
