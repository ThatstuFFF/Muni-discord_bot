"""Environment-backed application settings."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv


class ConfigurationError(ValueError):
    """Raised when a required or invalid setting is found."""


def load_game_process_names(path: Path) -> tuple[str, ...]:
    """Load configured process basenames used to enter GAME MODE."""

    config_path = Path(path).resolve()
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigurationError(
            f"Game process config was not found: {config_path}"
        ) from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigurationError(
            f"Game process config could not be read: {config_path}"
        ) from exc

    if not isinstance(data, dict) or not isinstance(data.get("game_processes"), list):
        raise ConfigurationError(
            "Game process config must contain a game_processes array."
        )

    names: list[str] = []
    seen: set[str] = set()
    for raw_name in data["game_processes"]:
        if not isinstance(raw_name, str):
            raise ConfigurationError(
                "Every game_processes entry must be a process filename."
            )
        name = raw_name.strip()
        if not name:
            raise ConfigurationError(
                "Game process filenames must not be empty."
            )
        if "/" in name or "\\" in name:
            raise ConfigurationError(
                "Game process entries must be filenames, not paths."
            )
        normalized_name = name.casefold()
        if normalized_name not in seen:
            names.append(name)
            seen.add(normalized_name)
    return tuple(names)


@dataclass(frozen=True)
class Settings:
    """Validated settings used by the Discord client and Ollama client."""

    discord_token: str
    ollama_base_url: str
    ollama_model: str
    bot_name: str
    ollama_timeout_seconds: float
    ollama_keep_alive: str
    system_prompt_path: Path
    database_path: Path
    game_process_config_path: Path
    game_process_names: tuple[str, ...]

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> "Settings":
        """Load and validate settings from ``.env`` and the process environment."""

        project_root = Path(__file__).resolve().parent
        dotenv_path = env_file or project_root / ".env"
        load_dotenv(dotenv_path=dotenv_path)

        discord_token = os.getenv("DISCORD_TOKEN", "").strip()
        if not discord_token:
            raise ConfigurationError(
                "DISCORD_TOKEN is not set. Copy .env.example to .env and add the bot token."
            )

        ollama_base_url = os.getenv(
            "OLLAMA_BASE_URL", "http://localhost:11434"
        ).strip().rstrip("/")
        parsed_url = urlparse(ollama_base_url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            raise ConfigurationError(
                "OLLAMA_BASE_URL must be an absolute http:// or https:// URL."
            )

        ollama_model = os.getenv("OLLAMA_MODEL", "qwen3.5:4b").strip()
        if not ollama_model:
            raise ConfigurationError("OLLAMA_MODEL must not be empty.")

        bot_name = os.getenv("BOT_NAME", "むに").strip()
        if not bot_name:
            raise ConfigurationError("BOT_NAME must not be empty.")

        timeout_text = os.getenv("OLLAMA_TIMEOUT_SECONDS", "120").strip()
        try:
            ollama_timeout_seconds = float(timeout_text)
        except ValueError as exc:
            raise ConfigurationError(
                "OLLAMA_TIMEOUT_SECONDS must be a positive number."
            ) from exc
        if ollama_timeout_seconds <= 0:
            raise ConfigurationError(
                "OLLAMA_TIMEOUT_SECONDS must be greater than zero."
            )

        ollama_keep_alive = os.getenv("OLLAMA_KEEP_ALIVE", "1m").strip()
        if not ollama_keep_alive:
            raise ConfigurationError("OLLAMA_KEEP_ALIVE must not be empty.")

        database_path_text = os.getenv("DATABASE_PATH", "data/bot.sqlite3").strip()
        if not database_path_text:
            raise ConfigurationError("DATABASE_PATH must not be empty.")
        database_path = Path(database_path_text)
        if not database_path.is_absolute():
            database_path = project_root / database_path
        database_path = database_path.resolve()

        system_prompt_path = project_root / "prompts" / "system.txt"
        if not system_prompt_path.is_file():
            raise ConfigurationError(
                f"System prompt was not found: {system_prompt_path}"
            )

        game_process_config_text = os.getenv(
            "GAME_PROCESS_CONFIG_PATH",
            "config/games.json",
        ).strip()
        if not game_process_config_text:
            raise ConfigurationError(
                "GAME_PROCESS_CONFIG_PATH must not be empty."
            )
        game_process_config_path = Path(game_process_config_text)
        if not game_process_config_path.is_absolute():
            game_process_config_path = project_root / game_process_config_path
        game_process_config_path = game_process_config_path.resolve()
        game_process_names = load_game_process_names(game_process_config_path)

        return cls(
            discord_token=discord_token,
            ollama_base_url=ollama_base_url,
            ollama_model=ollama_model,
            bot_name=bot_name,
            ollama_timeout_seconds=ollama_timeout_seconds,
            ollama_keep_alive=ollama_keep_alive,
            system_prompt_path=system_prompt_path,
            database_path=database_path,
            game_process_config_path=game_process_config_path,
            game_process_names=game_process_names,
        )
