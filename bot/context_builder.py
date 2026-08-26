"""Build a compact prompt context from recent Discord messages."""

from __future__ import annotations

import discord


DEFAULT_HISTORY_LIMIT = 20
DEFAULT_CONTEXT_CHAR_LIMIT = 6000


class ContextBuildError(RuntimeError):
    """Raised when Discord history cannot be read."""


def _display_name(author: discord.abc.User) -> str:
    name = getattr(author, "display_name", None) or getattr(author, "name", "unknown")
    return str(name).replace("\r", " ").replace("\n", " ").strip() or "unknown"


def _is_system_message(message: discord.Message) -> bool:
    is_system = getattr(message, "is_system", None)
    return bool(is_system()) if callable(is_system) else False


def _message_text(message: discord.Message, *, limit: int = 2000) -> str:
    content = message.content.strip()
    if content:
        if len(content) > limit:
            return content[:limit].rstrip() + "…"
        return content
    if message.attachments:
        return "（本文なし・添付ファイルあり）"
    return "（本文なし）"


def _is_usable_message(message: discord.Message) -> bool:
    """Exclude this bot, other bots, and Discord system messages."""

    return not message.author.bot and not _is_system_message(message)


async def build_conversation_context(
    current_message: discord.Message,
    *,
    bot_name: str,
    history_limit: int = DEFAULT_HISTORY_LIMIT,
    context_char_limit: int = DEFAULT_CONTEXT_CHAR_LIMIT,
    spontaneous: bool = False,
) -> str:
    """Fetch and format recent conversation for a normal or spontaneous reply."""

    if history_limit < 1:
        raise ValueError("history_limit must be greater than zero")
    if context_char_limit < 1000:
        raise ValueError("context_char_limit must be at least 1000")

    previous_message_limit = history_limit - 1
    try:
        if previous_message_limit:
            history = [
                message
                async for message in current_message.channel.history(
                    limit=previous_message_limit,
                    before=current_message,
                )
            ]
        else:
            history = []
    except discord.DiscordException as exc:
        raise ContextBuildError from exc

    usable_messages = [
        message
        for message in reversed(history)
        if message.id != current_message.id and _is_usable_message(message)
    ]

    current_text = _message_text(
        current_message,
        limit=min(2000, max(1000, context_char_limit // 3)),
    )
    if spontaneous:
        fixed_suffix = (
            "\n\n"
            "現在の発言:\n"
            f"{current_text}\n\n"
            "この会話に短く自然に混ざる一言だけを書いてください。"
            f" Bot名は「{bot_name}」です。"
        )
    else:
        caller = _display_name(current_message.author)
        fixed_suffix = (
            "\n\n"
            "現在Botに話しかけているユーザー:\n"
            f"{caller}\n\n"
            "現在のメッセージ:\n"
            f"{current_text}\n\n"
            "この会話の流れを踏まえて、現在のメッセージへの返答だけを書いてください。"
            f" Bot名は「{bot_name}」です。"
        )
    history_prefix = "最近のDiscord会話:\n"
    history_budget = max(0, context_char_limit - len(history_prefix) - len(fixed_suffix))

    selected_lines: list[str] = []
    used_chars = 0
    for message in reversed(usable_messages):
        line = f"{_display_name(message.author)}: {_message_text(message)}"
        line_length = len(line) + (1 if selected_lines else 0)
        if used_chars + line_length > history_budget:
            break
        selected_lines.append(line)
        used_chars += line_length
    selected_lines.reverse()
    conversation = "\n".join(selected_lines) if selected_lines else "（参照できる会話はありません）"

    return history_prefix + f"{conversation}\n\n" + fixed_suffix.lstrip("\n")
