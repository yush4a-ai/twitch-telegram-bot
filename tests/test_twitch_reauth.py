"""Повторная авторизация Twitch: кому писать и что просить сделать."""
from __future__ import annotations

import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

os.environ.setdefault("PYTHON_DOTENV_DISABLED", "1")

from bot.database import Database
from bot.twitch_reauth import TwitchReauthNotifier


class TokenOwnerDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db = Database(":memory:")
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)

    async def test_token_owner_is_read_without_exposing_tokens(self) -> None:
        await self.db.save_user_token(
            "mimka_mur",
            "175908033",
            "access-secret",
            "refresh-secret",
            time.time() + 3600,
            telegram_user_id=5090524254,
        )

        self.assertEqual(await self.db.get_user_token_owner("mimka_mur"), 5090524254)
        self.assertIsNone(await self.db.get_user_token_owner("unknown"))

    async def test_legacy_token_without_owner_has_no_recipient(self) -> None:
        await self.db.save_user_token(
            "legacy", "1", "access", "refresh", time.time() + 3600
        )

        self.assertIsNone(await self.db.get_user_token_owner("legacy"))


class TwitchReauthNotifierTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.db = SimpleNamespace(
            get_user_token_owner=AsyncMock(return_value=5090524254),
            get_streamer_identity=AsyncMock(return_value=None),
        )

    async def test_regular_user_is_asked_to_run_auth_twitch(self) -> None:
        notifier = TwitchReauthNotifier(self.bot, self.db)

        self.assertTrue(await notifier("mimka_mur"))

        call = self.bot.send_message.await_args.kwargs
        self.assertEqual(call["chat_id"], 5090524254)
        self.assertIn("mimka_mur", call["text"])
        self.assertIn("/auth_twitch", call["text"])
        self.assertNotIn("refresh", call["text"].lower())

    async def test_verified_streamer_is_asked_to_reconnect_cabinet(self) -> None:
        self.db.get_streamer_identity.return_value = ("175908033", "Mimka_Mur")
        notifier = TwitchReauthNotifier(self.bot, self.db)

        self.assertTrue(await notifier("mimka_mur"))

        text = self.bot.send_message.await_args.kwargs["text"]
        self.assertIn("/streamer_connect", text)
        self.assertNotIn("/auth_twitch", text)

    async def test_unknown_owner_is_not_messaged(self) -> None:
        self.db.get_user_token_owner.return_value = None
        notifier = TwitchReauthNotifier(self.bot, self.db)

        self.assertFalse(await notifier("mimka_mur"))
        self.bot.send_message.assert_not_awaited()

    async def test_telegram_failure_does_not_escape_into_listener(self) -> None:
        self.bot.send_message.side_effect = RuntimeError("telegram unavailable")
        notifier = TwitchReauthNotifier(self.bot, self.db)

        self.assertFalse(await notifier("mimka_mur"))


if __name__ == "__main__":
    unittest.main()
