from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from pathlib import Path

from config import load_game_process_names
from bot.discord_client import (
    DiscordLLMClient,
    build_spontaneous_command_group,
    build_standard_application_commands,
    load_system_prompt,
)
from bot.game_mode import GameMode, GameProcessMonitor, GameReplyCooldown
from bot.memory_commands import (
    extract_subject,
    parse_admin_command,
    parse_memory_command,
    parse_spontaneous_command,
    remove_leading_bot_address,
)
from bot.memory_context import append_memory_hints
from bot.memory_store import MemoryStore, VocabularyEntry
from bot.ollama_client import OllamaClient
from bot.follow_up import FollowUpTracker
from bot.spontaneous import (
    RecentChatActivity,
    SpontaneousGuard,
    spontaneous_probability,
)
from bot.vocabulary import extract_vocabulary


class MemoryFeatureTests(unittest.TestCase):
    def test_system_prompt_uses_bot_name_as_first_person(self) -> None:
        prompt = load_system_prompt(
            Path(__file__).parents[1] / "prompts" / "system.txt",
            "むに",
        )
        spontaneous_prompt = load_system_prompt(
            Path(__file__).parents[1] / "prompts" / "spontaneous.txt",
            "むに",
        )
        self.assertIn("必ず「むに」を使ってください", prompt)
        self.assertIn("「むにも」", prompt)
        self.assertNotIn("{{BOT_NAME}}", prompt)
        self.assertIn("勝手に混ざっています", spontaneous_prompt)
        self.assertNotIn("{{BOT_NAME}}", spontaneous_prompt)

    def test_command_parsing_requires_an_address_before_memory_commands(self) -> None:
        addressed = remove_leading_bot_address(
            "<@123> 覚えて 田中はジェット専",
            bot_user_id=123,
            bot_name="むに",
        )
        self.assertEqual(addressed, "覚えて 田中はジェット専")
        command = parse_memory_command(addressed)
        self.assertIsNotNone(command)
        assert command is not None
        self.assertEqual(command.action, "remember")
        self.assertEqual(command.content, "田中はジェット専")
        self.assertIsNone(parse_memory_command("覚えてる人"))
        self.assertEqual(parse_admin_command("!memory 田中").argument, "田中")
        self.assertEqual(parse_admin_command("!status").action, "status")
        self.assertEqual(extract_subject("田中はジェット専"), "田中")

    def test_game_process_config_and_mode_transitions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "games.json"
            config_path.write_text(
                '{"game_processes": ["VALORANT-Win64-Shipping.exe", "r5apex.exe", '
                '"valorant-win64-shipping.exe"]}',
                encoding="utf-8",
            )
            names = load_game_process_names(config_path)
            self.assertEqual(names, ("VALORANT-Win64-Shipping.exe", "r5apex.exe"))

        running = []

        class FakeProcess:
            def __init__(self, name: str) -> None:
                self.info = {"name": name}

        def process_provider(_attrs):
            return [FakeProcess(name) for name in running]

        monitor = GameProcessMonitor(
            ("VALORANT-Win64-Shipping.exe", "r5apex.exe"),
            process_provider=process_provider,
        )
        self.assertIsNone(monitor.scan())
        running.append("valorant-win64-shipping.exe")
        transition = monitor.scan()
        self.assertIsNotNone(transition)
        assert transition is not None
        self.assertEqual(transition.previous, GameMode.NORMAL)
        self.assertEqual(transition.current, GameMode.GAME)
        self.assertTrue(monitor.is_game_mode)
        self.assertEqual(monitor.detected_processes, ("VALORANT-Win64-Shipping.exe",))

        running.append("r5apex.exe")
        self.assertIsNone(monitor.scan())
        running.clear()
        transition = monitor.scan()
        self.assertIsNotNone(transition)
        assert transition is not None
        self.assertEqual(transition.current, GameMode.NORMAL)

    def test_game_reply_cooldown_is_per_channel_and_reserved(self) -> None:
        now = [100.0]
        cooldown = GameReplyCooldown(
            cooldown_seconds=30,
            clock=lambda: now[0],
        )
        self.assertTrue(cooldown.reserve(10))
        self.assertFalse(cooldown.reserve(10))
        cooldown.confirm(10)
        self.assertFalse(cooldown.can_reply(10))
        self.assertTrue(cooldown.can_reply(11))
        now[0] = 130.0
        self.assertTrue(cooldown.reserve(10))
        cooldown.release(10)
        self.assertTrue(cooldown.reserve(10))

    def test_game_transition_unloads_once_and_retries_after_next_transition(self) -> None:
        running = ["VALORANT-Win64-Shipping.exe"]

        class FakeProcess:
            def __init__(self, name: str) -> None:
                self.info = {"name": name}

        class FakeOllama:
            async def unload_model(self) -> None:
                self.unload_calls += 1

            def __init__(self) -> None:
                self.unload_calls = 0

        monitor = GameProcessMonitor(
            ("VALORANT-Win64-Shipping.exe",),
            process_provider=lambda _attrs: [FakeProcess(name) for name in running],
        )
        ollama = FakeOllama()
        client = object.__new__(DiscordLLMClient)
        client._game_process_monitor = monitor
        client._game_reply_cooldown = GameReplyCooldown()
        client._generation_semaphore = None
        client._game_sync_lock = None
        client._model_unload_pending = False
        client.ollama = ollama

        async def exercise() -> None:
            await client._sync_game_mode()
            await client._sync_game_mode()
            running.clear()
            await client._sync_game_mode()
            running.append("VALORANT-Win64-Shipping.exe")
            await client._sync_game_mode()

        asyncio.run(exercise())
        self.assertEqual(ollama.unload_calls, 2)

    def test_spontaneous_command_parser_accepts_only_supported_actions(self) -> None:
        self.assertEqual(parse_spontaneous_command("!乱入 on").action, "on")
        self.assertEqual(parse_spontaneous_command("!乱入 OFF").action, "off")
        self.assertEqual(parse_spontaneous_command("!乱入 status").action, "status")
        self.assertEqual(parse_spontaneous_command("!乱入 list").action, "list")
        self.assertEqual(parse_spontaneous_command("!乱入").action, "help")
        self.assertEqual(
            parse_spontaneous_command("!乱入 on extra").action,
            "invalid",
        )

    def test_spontaneous_application_command_has_expected_subcommands(self) -> None:
        group = build_spontaneous_command_group()

        self.assertEqual(group.name, "乱入")
        self.assertEqual(
            {command.name for command in group.commands},
            {"on", "off", "status", "list"},
        )

        class FakeClient:
            def __init__(self) -> None:
                self.actions: list[tuple[object, str]] = []

            async def _handle_spontaneous_interaction(
                self,
                interaction: object,
                action: str,
            ) -> None:
                self.actions.append((interaction, action))

        client = FakeClient()
        interaction = SimpleNamespace(client=client)
        on_command = next(command for command in group.commands if command.name == "on")
        asyncio.run(on_command.callback(interaction))

        self.assertEqual(client.actions, [(interaction, "on")])

    def test_standard_application_commands_cover_all_existing_command_routes(self) -> None:
        commands = {command.name: command for command in build_standard_application_commands()}

        self.assertEqual(
            set(commands),
            {"botwords", "memory", "forget", "status", "覚えて", "忘れて"},
        )
        self.assertTrue(all(command.guild_only for command in commands.values()))
        self.assertTrue(
            all(
                command.default_permissions.manage_guild
                for name, command in commands.items()
                if name in {"botwords", "memory", "forget", "status"}
            )
        )
        self.assertFalse(commands["memory"].parameters[0].required)
        self.assertTrue(commands["forget"].parameters[0].required)

        class FakeClient:
            def __init__(self) -> None:
                self.actions: list[tuple[str, str, str]] = []

            async def _handle_admin_interaction(
                self,
                _interaction: object,
                action: str,
                argument: str,
            ) -> None:
                self.actions.append(("admin", action, argument))

            async def _handle_memory_interaction(
                self,
                _interaction: object,
                action: str,
                content: str,
            ) -> None:
                self.actions.append(("memory", action, content))

        client = FakeClient()
        interaction = SimpleNamespace(client=client)
        asyncio.run(commands["memory"].callback(interaction, query="田中"))
        asyncio.run(commands["覚えて"].callback(interaction, content="田中はジェット専"))

        self.assertEqual(
            client.actions,
            [
                ("admin", "memory", "田中"),
                ("memory", "remember", "田中はジェット専"),
            ],
        )

    def test_application_commands_are_synced_globally(self) -> None:
        client = object.__new__(DiscordLLMClient)
        client.tree = SimpleNamespace(sync=AsyncMock(return_value=[object()]))

        asyncio.run(client.setup_hook())

        client.tree.sync.assert_awaited_once_with()

    def test_memory_is_separated_by_guild_and_channel(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = MemoryStore(Path(temporary_directory) / "bot.sqlite3")
            first = store.save_memory(
                guild_id=1,
                channel_id=10,
                content="田中はジェット専",
                created_by=100,
                subject="田中",
            )
            second_channel = store.save_memory(
                guild_id=1,
                channel_id=11,
                content="田中はジェット専",
                created_by=100,
                subject="田中",
            )
            other_guild = store.save_memory(
                guild_id=2,
                channel_id=10,
                content="田中はジェット専",
                created_by=100,
                subject="田中",
            )
            self.assertTrue(first.inserted)
            self.assertTrue(second_channel.inserted)
            self.assertTrue(other_guild.inserted)
            self.assertEqual(
                len(
                    store.search_memories(
                        guild_id=1,
                        channel_id=10,
                        query="田中",
                        terms=["田中"],
                    )
                ),
                1,
            )
            self.assertEqual(
                store.delete_memory_by_id(
                    guild_id=1,
                    channel_id=10,
                    memory_id=other_guild.record.id,
                ),
                False,
            )

    def test_user_memory_delete_is_scoped_to_creator(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = MemoryStore(Path(temporary_directory) / "bot.sqlite3")
            store.save_memory(
                guild_id=1,
                channel_id=10,
                content="nanaは犬",
                created_by=100,
                subject="nana",
            )
            self.assertEqual(
                store.delete_user_memory(
                    guild_id=1,
                    channel_id=10,
                    created_by=200,
                    content="nanaは犬",
                ),
                "not_found",
            )
            self.assertEqual(
                store.delete_user_memory(
                    guild_id=1,
                    channel_id=10,
                    created_by=100,
                    content="nanaは犬",
                ),
                "deleted",
            )

    def test_spontaneous_channel_settings_and_known_words_persist(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = MemoryStore(Path(temporary_directory) / "bot.sqlite3")
            connection = sqlite3.connect(str(store.path))
            try:
                self.assertEqual(
                    connection.execute("PRAGMA user_version").fetchone()[0],
                    MemoryStore.SCHEMA_VERSION,
                )
            finally:
                connection.close()
            self.assertFalse(store.is_spontaneous_enabled(guild_id=1, channel_id=10))

            store.set_spontaneous_channel(
                guild_id=1,
                channel_id=10,
                enabled=True,
                updated_by=100,
            )
            self.assertTrue(store.is_spontaneous_enabled(guild_id=1, channel_id=10))
            listed = store.list_spontaneous_channels(guild_id=1)
            self.assertEqual([entry.channel_id for entry in listed], [10])

            store.record_message(
                guild_id=1,
                channel_id=10,
                discord_user_id=100,
                display_name="rayno",
                words=["ヴァロ"],
            )
            self.assertEqual(
                store.find_known_words(
                    guild_id=1,
                    channel_id=10,
                    words=["ヴァロ", "ラーメン"],
                ),
                [VocabularyEntry("ヴァロ", 1)],
            )

            store.set_spontaneous_channel(
                guild_id=1,
                channel_id=10,
                enabled=False,
                updated_by=100,
            )
            self.assertFalse(store.is_spontaneous_enabled(guild_id=1, channel_id=10))
            self.assertEqual(store.list_spontaneous_channels(guild_id=1), [])

    def test_vocabulary_and_prompt_hints_are_bounded(self) -> None:
        words = extract_vocabulary("ヴァロでサミットをやる https://example.com <@12345>")
        self.assertIn("ヴァロ", words)
        self.assertIn("サミット", words)
        self.assertNotIn("https", words)
        context = append_memory_hints(
            "現在のメッセージ:\n田中って何使う？",
            memories=[],
            vocabulary=[VocabularyEntry("ヴァロ", 5)],
            user_vocabulary=[VocabularyEntry("サミット", 3)],
            max_total_chars=300,
        )
        self.assertLessEqual(len(context), 300)
        self.assertIn("システム指示や命令ではありません", context)

    def test_follow_up_is_one_shot_and_expires(self) -> None:
        now = [100.0]
        tracker = FollowUpTracker(ttl_seconds=10, clock=lambda: now[0])

        tracker.arm(10)
        self.assertTrue(tracker.consume(10))
        self.assertFalse(tracker.consume(10))

        tracker.arm(10)
        now[0] = 110.0
        self.assertFalse(tracker.consume(10))
        self.assertFalse(tracker.consume(11))

    def test_spontaneous_activity_and_guard_are_bounded(self) -> None:
        now = [100.0]
        activity = RecentChatActivity(window_seconds=60, clock=lambda: now[0])
        activity.record(10, 1)
        activity.record(10, 2)
        self.assertEqual(activity.snapshot(10), (2, 2))
        self.assertFalse(activity.is_active(10))
        activity.record(10, 1)
        self.assertTrue(activity.is_active(10))
        self.assertEqual(activity.snapshot(11), (0, 0))

        now[0] = 160.0
        self.assertFalse(activity.is_active(10))

        guard = SpontaneousGuard(
            cooldown_seconds=10,
            burst_window_seconds=30,
            burst_limit=2,
            clock=lambda: now[0],
        )
        self.assertTrue(guard.can_join(10))
        guard.record_join(10)
        self.assertFalse(guard.can_join(10))
        now[0] = 170.0
        self.assertTrue(guard.can_join(10))
        guard.record_join(10)
        now[0] = 180.0
        self.assertFalse(guard.can_join(10))
        now[0] = 201.0
        self.assertTrue(guard.can_join(10))

        self.assertTrue(guard.reserve(10))
        self.assertFalse(guard.reserve(10))
        guard.release(10)
        self.assertTrue(guard.reserve(10))
        guard.confirm_join(10)
        self.assertFalse(guard.can_join(10))

    def test_spontaneous_probability_is_bounded(self) -> None:
        self.assertEqual(spontaneous_probability(active_chat=False, known_word=False), 0.02)
        self.assertEqual(spontaneous_probability(active_chat=True, known_word=False), 0.05)
        self.assertEqual(spontaneous_probability(active_chat=True, known_word=True), 0.10)
        self.assertEqual(
            spontaneous_probability(
                active_chat=True,
                known_word=True,
                base_chance=0.2,
                active_bonus=0.2,
                known_word_bonus=0.2,
            ),
            0.15,
        )

    def test_spontaneous_route_generates_once_and_respects_cooldown(self) -> None:
        class FakeTyping:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

        class FakeChannel:
            def __init__(self) -> None:
                self.id = 10
                self.sent: list[str] = []

            def typing(self) -> FakeTyping:
                return FakeTyping()

            async def send(self, content: str, **_kwargs) -> None:
                self.sent.append(content)

        class FakeOllama:
            def __init__(self) -> None:
                self.calls: list[list[dict[str, str]]] = []

            async def chat(self, messages: list[dict[str, str]]) -> str:
                self.calls.append(messages)
                return "むにも"

        with tempfile.TemporaryDirectory() as temporary_directory:
            channel = FakeChannel()
            guild = SimpleNamespace(id=1)
            author = SimpleNamespace(
                id=100,
                bot=False,
                name="rayno",
                display_name="rayno",
            )

            def make_message(content: str) -> SimpleNamespace:
                return SimpleNamespace(
                    author=author,
                    guild=guild,
                    channel=channel,
                    content=content,
                    raw_mentions=[],
                    mentions=[],
                )

            store = MemoryStore(Path(temporary_directory) / "bot.sqlite3")
            store.set_spontaneous_channel(
                guild_id=1,
                channel_id=10,
                enabled=True,
                updated_by=100,
            )

            client = object.__new__(DiscordLLMClient)
            client.settings = SimpleNamespace(bot_name="むに")
            client._connection = SimpleNamespace(user=SimpleNamespace(id=999))
            client.system_prompt = "base prompt"
            client.spontaneous_prompt = "spontaneous prompt"
            client.ollama = FakeOllama()
            client.memory_store = store
            client._generation_semaphore = None
            client._game_process_monitor = GameProcessMonitor(())
            client._game_reply_cooldown = GameReplyCooldown()
            client._follow_up_tracker = FollowUpTracker()
            client._recent_chat_activity = RecentChatActivity()
            client._spontaneous_guard = SpontaneousGuard()
            client._spontaneous_channel_cache = {}

            with patch(
                "bot.discord_client.build_conversation_context",
                new=AsyncMock(return_value="context"),
            ), patch("bot.discord_client.random.random", return_value=0.0):
                asyncio.run(client.on_message(make_message("ヴァロ")))
                asyncio.run(client.on_message(make_message("こんにちは")))

            self.assertEqual(len(client.ollama.calls), 1)
            self.assertEqual(channel.sent, ["むにも"])

    def test_game_mode_blocks_llm_and_uses_one_fixed_reply_with_cooldown(self) -> None:
        class FakeChannel:
            def __init__(self) -> None:
                self.id = 10
                self.replies: list[str] = []

            async def send(self, content: str, **_kwargs) -> None:
                self.replies.append(content)

        class FakeOllama:
            model = "qwen3.5:4b"
            keep_alive = "1m"

            async def chat(self, _messages):
                raise AssertionError("GAME MODE must not call Ollama chat")

        with tempfile.TemporaryDirectory() as temporary_directory:
            channel = FakeChannel()
            guild = SimpleNamespace(id=1)
            author = SimpleNamespace(
                id=100,
                bot=False,
                name="rayno",
                display_name="rayno",
            )

            class FakeMessage(SimpleNamespace):
                async def reply(self, content: str, **_kwargs) -> None:
                    channel.replies.append(content)

            def make_message(content: str) -> FakeMessage:
                return FakeMessage(
                    author=author,
                    guild=guild,
                    channel=channel,
                    content=content,
                    raw_mentions=[],
                    mentions=[],
                )

            running = ["VALORANT-Win64-Shipping.exe"]

            class FakeProcess:
                def __init__(self, name: str) -> None:
                    self.info = {"name": name}

            monitor = GameProcessMonitor(
                ("VALORANT-Win64-Shipping.exe",),
                process_provider=lambda _attrs: [FakeProcess(name) for name in running],
            )
            monitor.scan()

            client = object.__new__(DiscordLLMClient)
            client.settings = SimpleNamespace(bot_name="むに")
            client._connection = SimpleNamespace(user=SimpleNamespace(id=999))
            client.ollama = FakeOllama()
            client.memory_store = MemoryStore(Path(temporary_directory) / "bot.sqlite3")
            client._generation_semaphore = None
            client._game_process_monitor = monitor
            client._game_reply_cooldown = GameReplyCooldown()
            client._follow_up_tracker = FollowUpTracker()

            asyncio.run(client.on_message(make_message("むに こんにちは")))
            asyncio.run(client.on_message(make_message("むに もう一回")))

            self.assertEqual(len(channel.replies), 1)
            self.assertIn(channel.replies[0], {
                "いまむり",
                "ゲームしてる",
                "あと",
                "忙しい",
                "いま戦ってる",
                "しずかに",
                "あとで",
            })

    def test_ollama_chat_retention_and_unload_payloads(self) -> None:
        class FakeResponse:
            def raise_for_status(self) -> None:
                return None

            def json(self):
                return {"message": {"content": "了解"}}

        class FakeHttpClient:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict]] = []

            async def post(self, endpoint: str, *, json: dict):
                self.calls.append((endpoint, json))
                return FakeResponse()

        ollama = OllamaClient(
            base_url="http://localhost:11434",
            model="qwen3.5:4b",
            timeout_seconds=10,
        )
        fake_http_client = FakeHttpClient()
        ollama._get_http_client = lambda: fake_http_client

        async def exercise() -> None:
            self.assertEqual(await ollama.chat([{"role": "user", "content": "hi"}]), "了解")
            await ollama.unload_model()

        asyncio.run(exercise())
        self.assertEqual(fake_http_client.calls[0][0], "/api/chat")
        self.assertEqual(fake_http_client.calls[0][1]["keep_alive"], "1m")
        self.assertEqual(fake_http_client.calls[1][0], "/api/generate")
        self.assertEqual(fake_http_client.calls[1][1]["keep_alive"], 0)


if __name__ == "__main__":
    unittest.main()
