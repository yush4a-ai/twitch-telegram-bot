"""Здоровье EventSub: тревога живёт только пока канал действительно сломан."""

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp

from bot.database import Database
from bot.follow_listener import FollowEventListener
from bot.token_store import TokenStore
from bot.twitch import TwitchAuthError


def listener() -> FollowEventListener:
    return FollowEventListener(Mock(), Mock(), "client", Mock())


class TokenBlockedLoginsTests(unittest.TestCase):
    def test_blocked_logins_are_listed_but_tokens_are_not(self):
        store = TokenStore(Mock(), "client", "secret", Mock())
        store._terminal_refresh_tokens = {"two": "refresh-secret-two", "one": "refresh-secret-one"}

        self.assertEqual(store.health_snapshot(), {"auth_blocked_logins": 2})
        names = store.blocked_logins()
        self.assertEqual(names, ["one", "two"])
        self.assertNotIn("refresh-secret", str(names))


class FollowHealthTests(unittest.TestCase):
    def test_error_is_quiet_when_no_channel_is_failing(self):
        subject = listener()
        subject._last_error = "TwitchAuthError"
        subject._last_error_at = time.time()

        snapshot = subject.health_snapshot()

        # Ошибка осталась в истории, но активной тревоги нет: каналы подключены.
        self.assertIsNone(snapshot["last_error"])
        self.assertEqual(snapshot["failed_logins"], 0)

    def test_error_is_visible_while_a_channel_fails(self):
        subject = listener()
        subject._last_error = "TwitchAuthError"
        subject._last_error_at = time.time()
        subject._failed.add("dobriy_yura")

        snapshot = subject.health_snapshot()

        self.assertEqual(snapshot["last_error"], "TwitchAuthError")
        self.assertEqual(snapshot["failed_logins"], 1)

    def test_recovery_clears_the_active_error(self):
        subject = listener()
        subject._last_error = "TwitchAuthError"
        subject._failed.add("dobriy_yura")
        subject._failed.discard("dobriy_yura")

        self.assertIsNone(subject.health_snapshot()["last_error"])


class FollowAuthorizationRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Database(":memory:")
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)
        await self.db.save_user_token(
            "channel",
            "broadcaster",
            "access",
            "refresh",
            time.time() + 3600,
            telegram_user_id=42,
        )
        self.store = TokenStore(self.db, "client", "secret", SimpleNamespace())

    async def test_auth_failure_at_startup_does_not_notify(self):
        store = SimpleNamespace(
            execute_with_token=AsyncMock(
                side_effect=TwitchAuthError("требуется повторная авторизация")
            ),
        )
        notifier = AsyncMock()
        subject = FollowEventListener(
            SimpleNamespace(), store, "client", SimpleNamespace(),
            auth_notifier=notifier,
        )

        await subject._listen("mimka_mur")

        notifier.assert_not_awaited()
        self.assertIn("mimka_mur", subject._failed)

    async def test_a_working_login_is_notified_once_when_auth_breaks(self):
        store = SimpleNamespace(
            execute_with_token=AsyncMock(
                side_effect=TwitchAuthError("требуется повторная авторизация")
            ),
        )
        notifier = AsyncMock()
        subject = FollowEventListener(
            SimpleNamespace(), store, "client", SimpleNamespace(),
            auth_notifier=notifier,
        )
        subject._ever_ready.add("mimka_mur")

        await subject._listen("mimka_mur")
        await subject._listen("mimka_mur")

        notifier.assert_awaited_once_with("mimka_mur")

    async def test_revocation_message_marks_the_used_token_blocked(self):
        welcome = {
            "metadata": {"message_type": "session_welcome"},
            "payload": {"session": {"id": "session", "keepalive_timeout_seconds": 1}},
        }
        revocation = {
            "metadata": {"message_type": "revocation"},
            "payload": {"subscription": {"status": "authorization_revoked"}},
        }
        message = SimpleNamespace(
            type=aiohttp.WSMsgType.TEXT, json=lambda: revocation
        )
        ws = SimpleNamespace(
            receive_json=AsyncMock(return_value=welcome),
            receive=AsyncMock(return_value=message),
            close=AsyncMock(),
        )
        session = SimpleNamespace(ws_connect=AsyncMock(return_value=ws))
        token_store = SimpleNamespace(mark_auth_blocked=AsyncMock())
        subject = FollowEventListener(
            SimpleNamespace(), token_store, "client", session
        )
        subject._subscribe = AsyncMock()

        with self.assertRaises(TwitchAuthError):
            await subject._connection("mimka_mur", "175", "access-secret")

        token_store.mark_auth_blocked.assert_awaited_once_with(
            "mimka_mur", "access-secret"
        )
        ws.close.assert_awaited_once()

    async def test_deleted_login_stops_listener_and_clears_auth_problem(self):
        subject = FollowEventListener(self.db, self.store, "client", SimpleNamespace())
        subject._listen = lambda login: asyncio.Event().wait()
        await subject._sync_channels()
        task = subject._tasks["channel"]
        await self.store.mark_auth_blocked("channel")
        await self.db.delete_person_data(42)
        await subject._sync_channels()
        self.assertTrue(task.cancelled())
        self.assertEqual(subject.health_snapshot()["configured_logins"], 0)
        self.assertEqual(self.store.blocked_logins(), [])

    async def test_blocked_login_is_skipped_until_its_token_changes(self):
        await self.store.mark_auth_blocked("channel")
        subject = FollowEventListener(
            self.db, self.store, "client", SimpleNamespace()
        )
        attempts: list[str] = []

        async def hold(login: str) -> None:
            attempts.append(login)
            await asyncio.Event().wait()

        subject._listen = hold
        await subject._sync_channels()
        self.assertEqual(subject._tasks, {})
        self.assertEqual(attempts, [])

        await self.db.save_user_token(
            "channel", "broadcaster", "new-access", "new-refresh",
            time.time() + 3600,
        )
        await subject._sync_channels()

        task = subject._tasks["channel"]
        await asyncio.sleep(0)
        self.assertEqual(attempts, ["channel"])
        self.assertEqual(self.store.health_snapshot(), {"auth_blocked_logins": 0})
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_stale_auth_block_clears_after_reauthorization(self):
        await self.store.mark_auth_blocked("channel")
        self.assertTrue(await self.store.auth_blocked("channel"))

        await self.db.save_user_token(
            "channel", "broadcaster", "new-access", "new-refresh",
            time.time() + 3600,
        )

        self.assertFalse(await self.store.auth_blocked("channel"))
        self.assertEqual(self.store.health_snapshot(), {"auth_blocked_logins": 0})

    async def test_revocation_of_old_access_token_does_not_block_new_authorization(self):
        await self.store.mark_auth_blocked("channel", access_token="other-access")
        self.assertEqual(self.store.health_snapshot(), {"auth_blocked_logins": 0})

        await self.store.mark_auth_blocked("channel", access_token="access")
        self.assertTrue(await self.store.auth_blocked("channel"))


if __name__ == "__main__":
    unittest.main()
