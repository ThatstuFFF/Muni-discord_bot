"""Discord event handling for the local-LLM bot."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import random
from typing import Awaitable, Callable

import discord
from discord import app_commands

from config import Settings

from .context_builder import ContextBuildError, build_conversation_context
from .follow_up import FollowUpTracker
from .game_mode import GameMode, GameProcessMonitor, GameReplyCooldown
from .memory_commands import (
    extract_subject,
    parse_admin_command,
    parse_memory_command,
    parse_spontaneous_command,
    remove_leading_bot_address,
)
from .memory_context import append_memory_hints
from .memory_store import MemoryStore, MemoryStoreError, VocabularyEntry
from .ollama_client import OllamaClient, OllamaError
from .spontaneous import (
    RecentChatActivity,
    SpontaneousGuard,
    spontaneous_probability,
)
from .vocabulary import extract_vocabulary


LOGGER = logging.getLogger(__name__)
DISCORD_SAFE_MESSAGE_LIMIT = 1900
SPONTANEOUS_RESPONSE_LIMIT = 500
MEMORY_ACKS = ("おぼえた", "覚えた", "うん", "頭にいれた", "たぶん覚えた")
MEMORY_FORGET_ACKS = ("わすれた", "消えた", "もうしらん")
FOLLOW_UP_TTL_SECONDS = 120.0
GAME_PROCESS_POLL_INTERVAL_SECONDS = 10.0
GAME_REPLY_COOLDOWN_SECONDS = 45.0
GAME_UNLOAD_TIMEOUT_SECONDS = 10.0
GAME_MODE_REPLIES = (
    "いまむり",
    "ゲームしてる",
    "あと",
    "忙しい",
    "いま戦ってる",
    "しずかに",
    "あとで",
)
SPONTANEOUS_ACTIVE_WINDOW_SECONDS = 60.0
SPONTANEOUS_COOLDOWN_SECONDS = 120.0
SPONTANEOUS_BURST_WINDOW_SECONDS = 300.0
SPONTANEOUS_BURST_LIMIT = 3
SPONTANEOUS_BASE_CHANCE = 0.02
SPONTANEOUS_ACTIVE_BONUS = 0.03
SPONTANEOUS_KNOWN_WORD_BONUS = 0.05
SPONTANEOUS_MAX_CHANCE = 0.15


async def _dispatch_spontaneous_application_command(
    interaction: discord.Interaction,
    action: str,
) -> None:
    """Route an application command to the client that received it."""

    await _dispatch_application_command(
        interaction,
        "_handle_spontaneous_interaction",
        action,
    )


async def _dispatch_application_command(
    interaction: discord.Interaction,
    handler_name: str,
    *arguments: object,
) -> None:
    """Route an application command callback to the receiving client."""

    handler = getattr(interaction.client, handler_name, None)
    if not callable(handler):
        await interaction.response.send_message(
            "このBotでは使えないコマンドです",
            ephemeral=True,
        )
        return
    await handler(interaction, *arguments)


def build_spontaneous_command_group() -> app_commands.Group:
    """Build the ``/乱入`` application command and its subcommands."""

    group = app_commands.Group(
        name="乱入",
        description="このチャンネルの自発乱入を設定します",
        guild_only=True,
    )

    @group.command(name="on", description="このチャンネルで自発乱入を有効化")
    async def spontaneous_on(interaction: discord.Interaction) -> None:
        await _dispatch_spontaneous_application_command(interaction, "on")

    @group.command(name="off", description="このチャンネルで自発乱入を無効化")
    async def spontaneous_off(interaction: discord.Interaction) -> None:
        await _dispatch_spontaneous_application_command(interaction, "off")

    @group.command(name="status", description="このチャンネルの乱入設定を確認")
    async def spontaneous_status(interaction: discord.Interaction) -> None:
        await _dispatch_spontaneous_application_command(interaction, "status")

    @group.command(name="list", description="サーバー内の乱入対象チャンネルを確認")
    async def spontaneous_list(interaction: discord.Interaction) -> None:
        await _dispatch_spontaneous_application_command(interaction, "list")

    return group


def build_standard_application_commands() -> list[app_commands.Command]:
    """Build slash commands for memory and administrator features."""

    @app_commands.command(
        name="botwords",
        description="このチャンネルで覚えた言葉を表示します",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def botwords(interaction: discord.Interaction) -> None:
        await _dispatch_application_command(
            interaction,
            "_handle_admin_interaction",
            "botwords",
            "",
        )

    @app_commands.command(
        name="memory",
        description="このチャンネルの記憶を検索します",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    @app_commands.describe(query="検索する記憶や単語（空欄ならすべて）")
    async def memory(interaction: discord.Interaction, query: str = "") -> None:
        await _dispatch_application_command(
            interaction,
            "_handle_admin_interaction",
            "memory",
            query,
        )

    @app_commands.command(
        name="forget",
        description="記憶をIDまたは本文で削除します（管理者用）",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    @app_commands.describe(target="削除する記憶のIDまたは本文")
    async def forget(interaction: discord.Interaction, target: str) -> None:
        await _dispatch_application_command(
            interaction,
            "_handle_admin_interaction",
            "forget",
            target,
        )

    @app_commands.command(
        name="status",
        description="Botの現在の動作モードを表示します",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def status(interaction: discord.Interaction) -> None:
        await _dispatch_application_command(
            interaction,
            "_handle_admin_interaction",
            "status",
            "",
        )

    @app_commands.command(
        name="覚えて",
        description="このチャンネルに記憶を保存します",
    )
    @app_commands.guild_only()
    @app_commands.describe(content="Botに覚えさせる内容")
    async def remember(interaction: discord.Interaction, content: str) -> None:
        await _dispatch_application_command(
            interaction,
            "_handle_memory_interaction",
            "remember",
            content,
        )

    @app_commands.command(
        name="忘れて",
        description="自分が保存した記憶を削除します",
    )
    @app_commands.guild_only()
    @app_commands.describe(content="忘れさせる記憶の本文")
    async def forget_own(interaction: discord.Interaction, content: str) -> None:
        await _dispatch_application_command(
            interaction,
            "_handle_memory_interaction",
            "forget",
            content,
        )

    return [botwords, memory, forget, status, remember, forget_own]


def load_system_prompt(path: Path, bot_name: str) -> str:
    """Read the prompt file and inject the configured bot name."""

    prompt = path.read_text(encoding="utf-8").strip()
    if not prompt:
        raise OSError(f"System prompt is empty: {path}")
    return prompt.replace("{{BOT_NAME}}", bot_name)


def split_message(text: str, limit: int = DISCORD_SAFE_MESSAGE_LIMIT) -> list[str]:
    """Split generated text into Discord-safe chunks without losing content."""

    if limit <= 0:
        raise ValueError("limit must be greater than zero")

    remaining = text.strip()
    if not remaining:
        return []

    chunks: list[str] = []
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit + 1)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, limit + 1)
        if split_at <= 0:
            split_at = limit

        chunk = remaining[:split_at].rstrip()
        if not chunk:
            chunk = remaining[:limit]
            split_at = limit
        chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()

    if remaining:
        chunks.append(remaining)
    return chunks


class DiscordLLMClient(discord.Client):
    """Discord client that handles addressed messages and short follow-ups."""

    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.default()
        intents.messages = True
        intents.message_content = True

        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.tree.add_command(build_spontaneous_command_group())
        for command in build_standard_application_commands():
            self.tree.add_command(command)
        self.settings = settings
        self.system_prompt = load_system_prompt(
            settings.system_prompt_path,
            settings.bot_name,
        )
        self.spontaneous_prompt = load_system_prompt(
            settings.system_prompt_path.parent / "spontaneous.txt",
            settings.bot_name,
        )
        self.ollama = OllamaClient(
            base_url=settings.ollama_base_url,
            model=settings.ollama_model,
            timeout_seconds=settings.ollama_timeout_seconds,
            keep_alive=settings.ollama_keep_alive,
        )
        self.memory_store = MemoryStore(settings.database_path)
        self._generation_semaphore: asyncio.Semaphore | None = None
        self._game_process_monitor = GameProcessMonitor(settings.game_process_names)
        self._game_monitor_task: asyncio.Task | None = None
        self._game_sync_lock: asyncio.Lock | None = None
        self._model_unload_pending = False
        self._game_reply_cooldown = GameReplyCooldown(
            cooldown_seconds=GAME_REPLY_COOLDOWN_SECONDS,
        )
        self._follow_up_tracker = FollowUpTracker(
            ttl_seconds=FOLLOW_UP_TTL_SECONDS,
        )
        self._recent_chat_activity = RecentChatActivity(
            window_seconds=SPONTANEOUS_ACTIVE_WINDOW_SECONDS,
        )
        self._spontaneous_guard = SpontaneousGuard(
            cooldown_seconds=SPONTANEOUS_COOLDOWN_SECONDS,
            burst_window_seconds=SPONTANEOUS_BURST_WINDOW_SECONDS,
            burst_limit=SPONTANEOUS_BURST_LIMIT,
        )
        self._spontaneous_channel_cache: dict[tuple[int, int], bool] = {}

    async def setup_hook(self) -> None:
        """Register Discord application commands before the client becomes ready."""

        try:
            synced = await self.tree.sync()
        except discord.DiscordException:
            LOGGER.exception("Could not synchronize Discord application commands.")
            return
        LOGGER.info(
            "Synchronized %d Discord application command(s).",
            len(synced),
        )

    async def on_ready(self) -> None:
        if self.user is None:
            LOGGER.info("Discord connected successfully.")
            return

        try:
            await self._sync_game_mode()
        except Exception:
            LOGGER.exception("Could not synchronize the initial game mode.")
        self._start_game_monitor()
        if not self._game_process_monitor.is_game_mode:
            LOGGER.info("NORMAL MODE entered (no configured game detected).")
        LOGGER.info(
            "Discord connected successfully as Discord account %s "
            "(user_id=%s, configured_bot_name=%s).",
            self.user.name,
            self.user.id,
            self.settings.bot_name,
        )

    def _get_generation_semaphore(self) -> asyncio.Semaphore:
        if self._generation_semaphore is None:
            self._generation_semaphore = asyncio.Semaphore(1)
        return self._generation_semaphore

    def _start_game_monitor(self) -> None:
        if self._game_monitor_task is None or self._game_monitor_task.done():
            self._game_monitor_task = asyncio.create_task(
                self._monitor_game_processes(),
                name="game-process-monitor",
            )

    async def _monitor_game_processes(self) -> None:
        """Poll configured game processes without blocking Discord callbacks."""

        while True:
            await asyncio.sleep(GAME_PROCESS_POLL_INTERVAL_SECONDS)
            try:
                await self._sync_game_mode()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Unexpected error while monitoring game processes.")

    async def _try_unload_model(self) -> None:
        if not self._model_unload_pending or not self._game_process_monitor.is_game_mode:
            return

        semaphore = self._get_generation_semaphore()
        try:
            async with semaphore:
                if not self._game_process_monitor.is_game_mode:
                    return
                await asyncio.wait_for(
                    self.ollama.unload_model(),
                    timeout=GAME_UNLOAD_TIMEOUT_SECONDS,
                )
        except asyncio.TimeoutError:
            LOGGER.error(
                "Ollama model unload timed out; it will be retried on the next poll."
            )
            return
        except OllamaError:
            LOGGER.error(
                "Ollama model unload failed; it will be retried on the next poll."
            )
            return
        except Exception:
            LOGGER.exception(
                "Unexpected error while unloading the Ollama model; "
                "it will be retried on the next poll."
            )
            return

        self._model_unload_pending = False
        LOGGER.info("Ollama model unloaded for GAME MODE.")

    async def _sync_game_mode(self) -> None:
        if self._game_sync_lock is None:
            self._game_sync_lock = asyncio.Lock()

        async with self._game_sync_lock:
            transition = await asyncio.to_thread(self._game_process_monitor.scan)
            if transition is not None:
                if transition.current is GameMode.GAME:
                    self._model_unload_pending = True
                    detected = ", ".join(transition.detected_processes)
                    LOGGER.info(
                        "GAME MODE entered (detected game: %s).",
                        detected or "unknown",
                    )
                else:
                    self._model_unload_pending = False
                    self._game_reply_cooldown.clear()
                    LOGGER.info("Game exited (all configured games stopped).")
                    LOGGER.info("NORMAL MODE restored.")

            if self._game_process_monitor.is_game_mode:
                await self._try_unload_model()

    def _status_response(self) -> str:
        if self._game_process_monitor.is_game_mode:
            detected = ", ".join(self._game_process_monitor.detected_processes)
            if not detected:
                detected = "登録ゲーム"
            return (
                "ゲーム中\n"
                "mode: game\n"
                "llm: sleeping\n"
                f"game: {detected}"
            )
        return (
            "いきてる\n"
            "mode: normal\n"
            f"model: {self.ollama.model}\n"
            f"keep_alive: {self.ollama.keep_alive}"
        )

    def _trigger_matches(self, message: discord.Message) -> tuple[bool, bool]:
        """Return whether the bot mention and configured-name triggers matched."""

        bot_mentioned = False
        if self.user is not None:
            mentioned_user_ids = getattr(message, "raw_mentions", ())
            bot_mentioned = self.user.id in mentioned_user_ids or any(
                mentioned_user.id == self.user.id
                for mentioned_user in message.mentions
            )
        name_matched = self.settings.bot_name.casefold() in message.content.casefold()
        return bot_mentioned, name_matched

    def _should_respond(self, message: discord.Message) -> bool:
        """Return whether the bot was mentioned or its configured name was used."""

        bot_mentioned, name_matched = self._trigger_matches(message)
        return bot_mentioned or name_matched

    @staticmethod
    def _is_call_only_content(content: str) -> bool:
        """Return whether addressed content contains no actual request or text."""

        return not content.strip().strip(
            " \t\r\n:：,，、.!！?？。"
        )

    @staticmethod
    def _channel_id(message: discord.Message) -> int | None:
        channel = getattr(message, "channel", None)
        channel_id = getattr(channel, "id", None)
        return int(channel_id) if channel_id is not None else None

    @staticmethod
    async def _send_fallback(message: discord.Message) -> None:
        try:
            await message.reply(
                "今ちょっと頭動いてない",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.DiscordException:
            LOGGER.error("Discord API error while sending the fallback reply.")

    async def _send_response(self, message: discord.Message, response: str) -> None:
        chunks = split_message(response)
        if not chunks:
            await self._send_fallback(message)
            return

        for index, chunk in enumerate(chunks):
            if index == 0:
                await message.reply(
                    chunk,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await message.channel.send(
                    chunk,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

    async def _send_spontaneous_response(
        self,
        message: discord.Message,
        response: str,
    ) -> None:
        """Send one bounded channel message without a reply chain or fallback."""

        content = " ".join(response.strip().split())[:SPONTANEOUS_RESPONSE_LIMIT].strip()
        if not content:
            return
        await message.channel.send(
            content,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @staticmethod
    def _scope(message: discord.Message) -> tuple[int, int] | None:
        guild = getattr(message, "guild", None)
        channel = getattr(message, "channel", None)
        if guild is None or channel is None:
            return None
        return int(guild.id), int(channel.id)

    @staticmethod
    def _is_admin(message: discord.Message) -> bool:
        return DiscordLLMClient._is_admin_for(message.author)

    @staticmethod
    def _is_admin_for(author: discord.abc.User) -> bool:
        permissions = getattr(author, "guild_permissions", None)
        if permissions is None:
            return False
        return bool(
            getattr(permissions, "administrator", False)
            or getattr(permissions, "manage_guild", False)
        )

    @staticmethod
    def _can_manage_spontaneous(message: discord.Message) -> bool:
        return DiscordLLMClient._can_manage_spontaneous_for(
            author=message.author,
            channel=getattr(message, "channel", None),
        )

    @staticmethod
    def _can_manage_spontaneous_for(*, author: discord.abc.User, channel: object) -> bool:
        if channel is not None and hasattr(channel, "permissions_for"):
            permissions = channel.permissions_for(author)
        else:
            permissions = getattr(author, "guild_permissions", None)
        if permissions is None:
            return False
        return bool(
            getattr(permissions, "administrator", False)
            or getattr(permissions, "manage_channels", False)
        )

    async def _send_static(self, message: discord.Message, response: str) -> bool:
        try:
            await self._send_response(message, response)
        except discord.DiscordException:
            LOGGER.exception("Discord API error while sending a command response.")
            return False
        return True

    async def _handle_game_mode_message(self, message: discord.Message) -> None:
        """Reply to an addressed message without waking the local model."""

        channel_id = self._channel_id(message)
        if channel_id is not None and not self._game_reply_cooldown.reserve(channel_id):
            LOGGER.info("GAME MODE fixed reply skipped because its cooldown is active.")
            return

        response = random.choice(GAME_MODE_REPLIES)
        sent = await self._send_static(message, response)
        if channel_id is None:
            return
        if sent:
            self._game_reply_cooldown.confirm(channel_id)
        else:
            self._game_reply_cooldown.release(channel_id)

    @staticmethod
    def _channel_mention(
        guild: discord.Guild,
        channel_id: int,
        viewer: discord.abc.User,
    ) -> str | None:
        channel = guild.get_channel(channel_id)
        if channel is None:
            return None
        if hasattr(channel, "permissions_for"):
            permissions = channel.permissions_for(viewer)
            if not getattr(permissions, "view_channel", False):
                return None
        return str(getattr(channel, "mention", f"<#{channel_id}>"))

    async def _spontaneous_command_response(
        self,
        *,
        guild: discord.Guild | None,
        channel: object | None,
        author: discord.abc.User,
        action: str,
    ) -> str:
        """Run a spontaneous-join action and return its user-facing response."""

        if guild is None or channel is None:
            return "サーバーだけで使える"

        guild_id = getattr(guild, "id", None)
        channel_id = getattr(channel, "id", None)
        if guild_id is None or channel_id is None:
            return "サーバーだけで使える"
        guild_id = int(guild_id)
        channel_id = int(channel_id)

        if action == "status":
            try:
                enabled = await asyncio.to_thread(
                    self.memory_store.is_spontaneous_enabled,
                    guild_id=guild_id,
                    channel_id=channel_id,
                )
                return "ここはまざる" if enabled else "ここではまざらない"
            except MemoryStoreError:
                LOGGER.exception("Could not read spontaneous channel status.")
                return "設定が読めん"

        if action == "list":
            try:
                channels = await asyncio.to_thread(
                    self.memory_store.list_spontaneous_channels,
                    guild_id=guild_id,
                    limit=100,
                )
                if not channels:
                    return "まざる場所はまだない"

                lines = ["まざる場所:"]
                lines.extend(
                    mention
                    for spontaneous_channel in channels
                    if (
                        mention := self._channel_mention(
                            guild,
                            spontaneous_channel.channel_id,
                            author,
                        )
                    )
                )
                return (
                    "見えるまざる場所はまだない"
                    if len(lines) == 1
                    else "\n".join(lines)
                )
            except MemoryStoreError:
                LOGGER.exception("Could not list spontaneous channels.")
                return "設定が読めん"

        if action not in {"on", "off"}:
            return "使い方: /乱入 on / off / status / list"

        if not self._can_manage_spontaneous_for(author=author, channel=channel):
            return "チャンネル管理者しか設定できない"

        enabled = action == "on"
        bot_user = getattr(guild, "me", None) or self.user
        if enabled and bot_user is not None and hasattr(channel, "permissions_for"):
            bot_permissions = channel.permissions_for(bot_user)
            if not all(
                (
                    getattr(bot_permissions, "view_channel", False),
                    getattr(bot_permissions, "send_messages", False),
                    getattr(bot_permissions, "read_message_history", False),
                )
            ):
                return "ここではBotが読めないか喋れない"

        try:
            await asyncio.to_thread(
                self.memory_store.set_spontaneous_channel,
                guild_id=guild_id,
                channel_id=channel_id,
                enabled=enabled,
                updated_by=int(author.id),
            )
            self._spontaneous_channel_cache[(guild_id, channel_id)] = enabled
            self._recent_chat_activity.clear(channel_id)
            self._spontaneous_guard.clear(channel_id)
            return "ここ まざる" if enabled else "ここではだまる"
        except MemoryStoreError:
            LOGGER.exception("Could not update spontaneous channel setting.")
            return "設定を変えられん"

    async def _handle_spontaneous_command(
        self,
        message: discord.Message,
        action: str,
    ) -> None:
        response = await self._spontaneous_command_response(
            guild=getattr(message, "guild", None),
            channel=getattr(message, "channel", None),
            author=message.author,
            action=action,
        )
        await self._send_static(message, response)

    async def _handle_spontaneous_interaction(
        self,
        interaction: discord.Interaction,
        action: str,
    ) -> None:
        """Acknowledge and execute a slash-command spontaneous-join action."""

        await self._handle_application_interaction(
            interaction,
            lambda: self._spontaneous_command_response(
                guild=interaction.guild,
                channel=interaction.channel,
                author=interaction.user,
                action=action,
            ),
        )

    async def _handle_application_interaction(
        self,
        interaction: discord.Interaction,
        operation: Callable[[], Awaitable[str]],
    ) -> None:
        """Defer a slash command and send its bounded private response."""

        try:
            await interaction.response.defer(ephemeral=True)
            response = await operation()
            for chunk in split_message(response):
                await interaction.followup.send(chunk, ephemeral=True)
        except asyncio.CancelledError:
            raise
        except discord.DiscordException:
            LOGGER.exception("Discord API error while handling application command.")
        except Exception:
            LOGGER.exception("Unexpected error while handling application command.")

    async def _is_spontaneous_enabled(
        self,
        *,
        guild_id: int,
        channel_id: int,
    ) -> bool:
        key = (int(guild_id), int(channel_id))
        cached = self._spontaneous_channel_cache.get(key)
        if cached is not None:
            return cached
        try:
            enabled = await asyncio.to_thread(
                self.memory_store.is_spontaneous_enabled,
                guild_id=guild_id,
                channel_id=channel_id,
            )
        except MemoryStoreError:
            LOGGER.exception("Could not read spontaneous channel setting.")
            return False
        self._spontaneous_channel_cache[key] = enabled
        return enabled

    async def _evaluate_spontaneous_join(
        self,
        message: discord.Message,
        channel_id: int,
    ) -> tuple[bool, list[VocabularyEntry], list[str] | None]:
        scope = self._scope(message)
        if scope is None:
            return False, [], None
        guild_id, _ = scope

        enabled = await self._is_spontaneous_enabled(
            guild_id=guild_id,
            channel_id=channel_id,
        )
        if not enabled:
            return False, [], None

        author_id = getattr(message.author, "id", None)
        if author_id is not None:
            self._recent_chat_activity.record(channel_id, int(author_id))

        terms = await asyncio.to_thread(extract_vocabulary, message.content)
        if not self._spontaneous_guard.can_join(channel_id):
            return False, [], terms
        if (
            self._generation_semaphore is not None
            and self._generation_semaphore.locked()
        ):
            LOGGER.info("Spontaneous join skipped while another generation is busy.")
            return False, [], terms

        active_chat = self._recent_chat_activity.is_active(channel_id)
        known_words: list[VocabularyEntry] = []
        try:
            if terms:
                known_words = await asyncio.to_thread(
                    self.memory_store.find_known_words,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    words=terms,
                    minimum_count=1,
                    limit=10,
                )
        except MemoryStoreError:
            LOGGER.exception("Could not check known words for spontaneous join.")

        chance = spontaneous_probability(
            active_chat=active_chat,
            known_word=bool(known_words),
            base_chance=SPONTANEOUS_BASE_CHANCE,
            active_bonus=SPONTANEOUS_ACTIVE_BONUS,
            known_word_bonus=SPONTANEOUS_KNOWN_WORD_BONUS,
            max_chance=SPONTANEOUS_MAX_CHANCE,
        )
        roll = random.random()
        selected = roll < chance
        if selected:
            selected = self._spontaneous_guard.reserve(channel_id)
        LOGGER.info(
            "Spontaneous routing (active_chat=%s, known_word=%s, "
            "chance=%.3f, selected=%s).",
            active_chat,
            bool(known_words),
            chance,
            selected,
        )
        return selected, known_words, terms

    def _addressed_content(self, message: discord.Message) -> str:
        bot_user_id = self.user.id if self.user is not None else None
        return remove_leading_bot_address(
            message.content,
            bot_user_id=bot_user_id,
            bot_name=self.settings.bot_name,
        )

    async def _memory_command_response(
        self,
        *,
        guild: discord.Guild | None,
        channel: object | None,
        author: discord.abc.User,
        action: str,
        content: str,
    ) -> str:
        """Run a user memory action and return its response text."""

        if guild is None or channel is None:
            return "サーバーで覚えるやつ"
        guild_id = getattr(guild, "id", None)
        channel_id = getattr(channel, "id", None)
        if guild_id is None or channel_id is None:
            return "サーバーで覚えるやつ"
        guild_id = int(guild_id)
        channel_id = int(channel_id)

        if not content:
            return "なにを？" if action == "remember" else "なにを忘れるの？"
        if len(content) > self.memory_store.MEMORY_TEXT_LIMIT:
            return "長すぎて頭に入らん"

        try:
            if action == "remember":
                result = await asyncio.to_thread(
                    self.memory_store.save_memory,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    content=content,
                    created_by=int(author.id),
                    subject=extract_subject(content),
                )
                return (
                    "それもう覚えてる"
                    if not result.inserted
                    else random.choice(MEMORY_ACKS)
                )

            outcome = await asyncio.to_thread(
                self.memory_store.delete_user_memory,
                guild_id=guild_id,
                channel_id=channel_id,
                created_by=int(author.id),
                content=content,
            )
            return {
                "deleted": random.choice(MEMORY_FORGET_ACKS),
                "not_found": "そんなの覚えてない",
                "ambiguous": "どれかわからん。管理者にIDで消してもらって",
            }.get(outcome, "わからん")
        except (MemoryStoreError, ValueError):
            LOGGER.exception("Memory command failed.")
            return "記憶の箱がこわれた"

    async def _handle_memory_command(
        self,
        message: discord.Message,
        action: str,
        content: str,
    ) -> None:
        response = await self._memory_command_response(
            guild=getattr(message, "guild", None),
            channel=getattr(message, "channel", None),
            author=message.author,
            action=action,
            content=content,
        )
        await self._send_static(message, response)

    async def _handle_memory_interaction(
        self,
        interaction: discord.Interaction,
        action: str,
        content: str,
    ) -> None:
        await self._handle_application_interaction(
            interaction,
            lambda: self._memory_command_response(
                guild=interaction.guild,
                channel=interaction.channel,
                author=interaction.user,
                action=action,
                content=content,
            ),
        )

    async def _admin_command_response(
        self,
        *,
        guild: discord.Guild | None,
        channel: object | None,
        author: discord.abc.User,
        action: str,
        argument: str,
    ) -> str:
        """Run an administrator action and return its response text."""

        if guild is None or channel is None:
            return "サーバーだけで使える"
        guild_id = getattr(guild, "id", None)
        channel_id = getattr(channel, "id", None)
        if guild_id is None or channel_id is None:
            return "サーバーだけで使える"
        if not self._is_admin_for(author):
            return "管理者しか見ちゃだめ"
        guild_id = int(guild_id)
        channel_id = int(channel_id)

        try:
            if action == "status":
                return self._status_response()

            if action == "botwords":
                entries = await asyncio.to_thread(
                    self.memory_store.get_top_words,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    limit=20,
                    minimum_count=1,
                )
                if not entries:
                    return "まだ言葉を覚えてない"
                lines = ["最近の言葉:"]
                lines.extend(
                    f"{index}. {entry.word} ({entry.count}回)"
                    for index, entry in enumerate(entries, start=1)
                )
                return "\n".join(lines)

            if action == "memory":
                terms = extract_vocabulary(argument)
                memories = await asyncio.to_thread(
                    self.memory_store.search_memories,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    query=argument,
                    terms=terms,
                    limit=10,
                )
                if not memories:
                    return "このチャンネルでは何も覚えてない"
                lines = ["このチャンネルの記憶:"]
                lines.extend(
                    f"[{memory.id}] {memory.content}" for memory in memories
                )
                return "\n".join(lines)

            if action == "forget":
                if not argument:
                    return "IDか記憶本文を指定して"
                if argument.isdigit():
                    deleted = await asyncio.to_thread(
                        self.memory_store.delete_memory_by_id,
                        guild_id=guild_id,
                        channel_id=channel_id,
                        memory_id=int(argument),
                    )
                    return "消した" if deleted else "そのIDはない"

                outcome = await asyncio.to_thread(
                    self.memory_store.delete_memory_by_content_admin,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    content=argument,
                )
                return {
                    "deleted": "消した",
                    "not_found": "その記憶はない",
                    "ambiguous": "同じ記憶が複数ある。IDで指定して",
                }.get(outcome, "わからん")
        except MemoryStoreError:
            LOGGER.exception("Administrator memory command failed.")
            return "記憶の箱がこわれた"

        return ""

    async def _handle_admin_command(
        self,
        message: discord.Message,
        action: str,
        argument: str,
    ) -> None:
        response = await self._admin_command_response(
            guild=getattr(message, "guild", None),
            channel=getattr(message, "channel", None),
            author=message.author,
            action=action,
            argument=argument,
        )
        if response:
            await self._send_static(message, response)

    async def _handle_admin_interaction(
        self,
        interaction: discord.Interaction,
        action: str,
        argument: str,
    ) -> None:
        await self._handle_application_interaction(
            interaction,
            lambda: self._admin_command_response(
                guild=interaction.guild,
                channel=interaction.channel,
                author=interaction.user,
                action=action,
                argument=argument,
            ),
        )

    async def _record_vocabulary(
        self,
        message: discord.Message,
        *,
        words: list[str] | None = None,
    ) -> None:
        scope = self._scope(message)
        if scope is None:
            return
        guild_id, channel_id = scope
        try:
            if words is None:
                words = await asyncio.to_thread(extract_vocabulary, message.content)
            await asyncio.to_thread(
                self.memory_store.record_message,
                guild_id=guild_id,
                channel_id=channel_id,
                discord_user_id=int(message.author.id),
                display_name=str(
                    getattr(message.author, "display_name", None)
                    or getattr(message.author, "name", "unknown")
                ),
                words=words,
            )
        except MemoryStoreError:
            LOGGER.exception("Could not update vocabulary; continuing without it.")

    async def _load_memory_hints(
        self,
        message: discord.Message,
        *,
        words: list[str] | None = None,
    ) -> tuple[list, list, list]:
        scope = self._scope(message)
        if scope is None:
            return [], [], []
        guild_id, channel_id = scope
        try:
            if words is None:
                words = await asyncio.to_thread(extract_vocabulary, message.content)
            memories = await asyncio.to_thread(
                self.memory_store.search_memories,
                guild_id=guild_id,
                channel_id=channel_id,
                query=message.content,
                terms=words,
                limit=5,
            )
            vocabulary = []
            user_vocabulary = []
            vocabulary_roll = random.random()
            if vocabulary_roll < 0.02:
                vocabulary = await asyncio.to_thread(
                    self.memory_store.get_top_words,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    limit=5,
                    minimum_count=1,
                )
            elif vocabulary_roll < 0.22:
                vocabulary = await asyncio.to_thread(
                    self.memory_store.get_top_words,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    limit=10,
                    minimum_count=3,
                )
            if random.random() < 0.08:
                user_vocabulary = await asyncio.to_thread(
                    self.memory_store.get_user_top_words,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    discord_user_id=int(message.author.id),
                    limit=5,
                    minimum_count=2,
                )
            return memories, vocabulary, user_vocabulary
        except MemoryStoreError:
            LOGGER.exception("Could not load memory hints; continuing without them.")
            return [], [], []

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return

        bot_mentioned, name_matched = self._trigger_matches(message)
        addressed_content = ""
        call_only = False

        spontaneous_command = parse_spontaneous_command(message.content)
        if spontaneous_command is not None:
            await self._handle_spontaneous_command(
                message,
                spontaneous_command.action,
            )
            return

        admin_command = parse_admin_command(message.content)
        if admin_command is not None:
            await self._handle_admin_command(
                message,
                admin_command.action,
                admin_command.argument,
            )
            return

        if bot_mentioned or name_matched:
            addressed_content = self._addressed_content(message)
            call_only = self._is_call_only_content(addressed_content)
            memory_command = parse_memory_command(addressed_content)
            if memory_command is not None:
                await self._handle_memory_command(
                    message,
                    memory_command.action,
                    memory_command.content,
                )
                return

        channel_id = self._channel_id(message)
        follow_up = (
            channel_id is not None
            and self._follow_up_tracker.consume(channel_id)
        )

        if self._game_process_monitor.is_game_mode:
            await self._record_vocabulary(message)
            if bot_mentioned or name_matched or follow_up:
                LOGGER.info("LLM request blocked because GAME MODE.")
                await self._handle_game_mode_message(message)
            else:
                LOGGER.info(
                    "Message recorded but no reply was sent because GAME MODE is active."
                )
            return

        spontaneous = False
        known_words: list[VocabularyEntry] = []
        extracted_words: list[str] | None = None
        if not (bot_mentioned or name_matched or follow_up) and channel_id is not None:
            spontaneous, known_words, extracted_words = await self._evaluate_spontaneous_join(
                message,
                channel_id,
            )

        await self._record_vocabulary(message, words=extracted_words)

        if self._game_process_monitor.is_game_mode:
            if spontaneous and channel_id is not None:
                self._spontaneous_guard.release(channel_id)
            if bot_mentioned or name_matched or follow_up:
                LOGGER.info("LLM request blocked because GAME MODE.")
                await self._handle_game_mode_message(message)
            else:
                LOGGER.info(
                    "Message recorded but no reply was sent because GAME MODE is active."
                )
            return

        if not (bot_mentioned or name_matched or follow_up or spontaneous):
            LOGGER.info(
                "Message received but no response was selected "
                "(bot_mentioned=%s, name_matched=%s, follow_up=%s, "
                "spontaneous=%s).",
                bot_mentioned,
                name_matched,
                follow_up,
                spontaneous,
            )
            return

        LOGGER.info(
            "Message routing (bot_mentioned=%s, name_matched=%s, "
            "follow_up=%s, spontaneous=%s, call_only=%s).",
            bot_mentioned,
            name_matched,
            follow_up,
            spontaneous,
            call_only,
        )

        try:
            async with message.channel.typing():
                context = await build_conversation_context(
                    message,
                    bot_name=self.settings.bot_name,
                    spontaneous=spontaneous,
                )
                memories, vocabulary, user_vocabulary = await self._load_memory_hints(
                    message,
                    words=extracted_words,
                )
                if spontaneous and known_words:
                    known_keys = {entry.word.casefold() for entry in known_words}
                    vocabulary = [
                        *known_words,
                        *(
                            entry
                            for entry in vocabulary
                            if entry.word.casefold() not in known_keys
                        ),
                    ]
                context = append_memory_hints(
                    context,
                    memories=memories,
                    vocabulary=vocabulary,
                    user_vocabulary=user_vocabulary,
                )
                request_system_prompt = self.system_prompt
                if spontaneous:
                    request_system_prompt = (
                        f"{self.system_prompt}\n\n{self.spontaneous_prompt}"
                    )
                generation_blocked = False
                async with self._get_generation_semaphore():
                    if self._game_process_monitor.is_game_mode:
                        generation_blocked = True
                    else:
                        response = await self.ollama.chat(
                            [
                                {
                                    "role": "system",
                                    "content": request_system_prompt,
                                },
                                {"role": "user", "content": context},
                            ]
                        )
                if generation_blocked:
                    if spontaneous and channel_id is not None:
                        self._spontaneous_guard.release(channel_id)
                    LOGGER.info("LLM request blocked because GAME MODE.")
                    if bot_mentioned or name_matched or follow_up:
                        await self._handle_game_mode_message(message)
                    return
        except asyncio.CancelledError:
            if spontaneous and channel_id is not None:
                self._spontaneous_guard.release(channel_id)
            raise
        except ContextBuildError:
            LOGGER.error("Discord API error while reading recent conversation.")
            if spontaneous and channel_id is not None:
                self._spontaneous_guard.release(channel_id)
            else:
                await self._send_fallback(message)
            return
        except OllamaError:
            LOGGER.error("Ollama error while generating a reply.")
            if spontaneous and channel_id is not None:
                self._spontaneous_guard.release(channel_id)
            else:
                await self._send_fallback(message)
            return
        except discord.DiscordException:
            LOGGER.exception("Discord API error while handling a message.")
            if spontaneous and channel_id is not None:
                self._spontaneous_guard.release(channel_id)
            return
        except Exception:
            LOGGER.exception("Unexpected error while handling a triggered message.")
            if spontaneous and channel_id is not None:
                self._spontaneous_guard.release(channel_id)
            else:
                await self._send_fallback(message)
            return

        try:
            if spontaneous and not response.strip():
                LOGGER.warning("Spontaneous response was empty; nothing was sent.")
                if channel_id is not None:
                    self._spontaneous_guard.release(channel_id)
                return
            if spontaneous:
                await self._send_spontaneous_response(message, response)
            else:
                await self._send_response(message, response)
            if spontaneous and channel_id is not None:
                self._spontaneous_guard.confirm_join(channel_id)
                LOGGER.info("Spontaneous join sent; cooldown started.")
            elif call_only and channel_id is not None:
                self._follow_up_tracker.arm(channel_id)
                LOGGER.info(
                    "Follow-up armed for the next message in this channel."
                )
        except asyncio.CancelledError:
            if spontaneous and channel_id is not None:
                self._spontaneous_guard.release(channel_id)
            raise
        except discord.DiscordException:
            if spontaneous and channel_id is not None:
                self._spontaneous_guard.release(channel_id)
            LOGGER.exception("Discord API error while sending the reply.")
        except Exception:
            if spontaneous and channel_id is not None:
                self._spontaneous_guard.release(channel_id)
            LOGGER.exception("Unexpected error while sending the reply.")

    async def close(self) -> None:
        try:
            if self._game_monitor_task is not None:
                self._game_monitor_task.cancel()
                try:
                    await self._game_monitor_task
                except asyncio.CancelledError:
                    pass
            await self.ollama.close()
        finally:
            await super().close()
