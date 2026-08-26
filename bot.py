"""Entry point for the Discord local-LLM bot."""

from __future__ import annotations

import logging

import discord

from bot.discord_client import DiscordLLMClient
from config import ConfigurationError, Settings
from bot.memory_store import MemoryStoreError


LOGGER = logging.getLogger(__name__)


def configure_logging() -> None:
    """Configure console logging without including message contents or secrets."""

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def main() -> None:
    configure_logging()

    try:
        settings = Settings.from_env()
        client = DiscordLLMClient(settings)
    except ConfigurationError as exc:
        LOGGER.error("Configuration error: %s", exc)
        raise SystemExit(1) from exc
    except (OSError, UnicodeError):
        LOGGER.exception("Could not load the system prompt.")
        raise SystemExit(1) from None
    except MemoryStoreError:
        LOGGER.exception("Could not initialize the local memory database.")
        raise SystemExit(1) from None

    try:
        client.run(settings.discord_token)
    except discord.PrivilegedIntentsRequired:
        LOGGER.error(
            "Discord rejected the privileged intents. Enable Message Content Intent "
            "in the Developer Portal."
        )
        raise SystemExit(1) from None
    except discord.LoginFailure:
        LOGGER.error("Discord login failed. Check DISCORD_TOKEN.")
        raise SystemExit(1) from None
    except discord.HTTPException:
        LOGGER.exception("Discord API error while connecting.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
