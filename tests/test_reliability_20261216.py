"""Offline regression cases for the 2026-12-16 review. Run explicitly with pytest."""

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import (
    TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter, TelegramServerError,
)

from bot.broadcast_worker import BroadcastWorker
from bot.database import Database
from bot.owner_alerts import OwnerAlerter, subsystem_states
from bot.poller import StreamPoller
from bot.token_store import TokenStore
from bot.twitch import StreamInfo, TwitchClient


def live(login="alpha", stream_id="new"):
    return StreamInfo(login, stream_id, "Live", "Game", 42, "2026-12-15T12:00:00Z")


class ReviewCases(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Database(":memory:")
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)
        self.bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=52)),
            edit_message_text=AsyncMock(), edit_message_media=AsyncMock(),
        )
        self.streams = {"alpha": live()}
        self.twitch = SimpleNamespace(get_live_streams=AsyncMock(return_value=self.streams))
        self.poller = StreamPoller(self.bot, self.db, self.twitch, 60)

    async def test_missing_old_card_does_not_block_next_stream(self):
        await self.db.add_channel(101, "alpha")
        await self.db.set_live_state(
            101, "alpha", False, "old", 51, "Previous", offline_since=time.time() - 3600,
            stream_started_at="2026-12-14T12:00:00Z",
        )
        await self.db.finalize_report_session(101, "alpha", "old")
        async def edit(*args, **kwargs):
            if kwargs["message_id"] == 51:
                raise TelegramBadRequest(None, "Bad Request: message to edit not found")
        self.bot.edit_message_text.side_effect = edit
        await self.poller._cleanup_offline_posts()
        for _ in range(3):
            await self.db.recover_finished_sessions()
            await self.poller._check_streams()
        self.assertEqual(self.bot.edit_message_text.await_args_list[0].kwargs["message_id"], 51)
        self.assertEqual(self.bot.edit_message_text.await_args_list[-1].kwargs["message_id"], 52)
        state = await self.db.get_live_state(101, "alpha")
        self.assertEqual((state[:3], self.bot.send_message.await_count), ((True, "new", 52), 1))

    async def test_missing_offline_media_and_transient_errors(self):
        for chat, kind in enumerate(("photo", "animation", "video"), 201):
            await self.db.add_channel(chat, "alpha")
            await self.db.set_live_state(chat, "alpha", False, "old", 51, "Previous",
                                         offline_since=time.time() - 3600, message_kind=kind)
            self.assertTrue(await self.db.set_live_message_kind_if_current(
                chat, "alpha", "old", 51, kind, False))
            await self.db.finalize_report_session(chat, "alpha", "old")
            self.bot.edit_message_caption = AsyncMock(side_effect=TelegramServerError(None, "Gateway"))
            await self.poller._cleanup_offline_posts()
            self.assertEqual((await self.db.get_live_state(chat, "alpha"))[2], 51)
            self.bot.edit_message_caption.side_effect = TelegramBadRequest(None, "message to edit not found")
            await self.poller._cleanup_offline_posts()
            self.assertIsNone((await self.db.get_live_state(chat, "alpha"))[2])

    async def test_unexpected_stream_in_response_is_not_an_offline_observation(self):
        client = TwitchClient("", "", None)
        client._request = AsyncMock(return_value={"data": [{"user_login": "other", "id": "1"}]})
        with self.assertRaises(ValueError):
            await client.get_live_streams(["alpha"])

    async def test_edit_502_does_not_silence_another_recipient(self):
        await self.db.add_channel(101, "alpha")
        await self.db.add_channel(102, "alpha")
        chats, _ = await self.db.snapshot_tracked_state()
        first, second = chats["alpha"]
        await self.db.set_live_state(first, "alpha", True, "new", 51, "Initial")
        self.bot.edit_message_text.side_effect = TelegramServerError(None, "Bad Gateway")
        try:
            await self.poller._check_streams()
        except TelegramServerError:
            pass  # The cycle can report degradation after processing unaffected recipients.
        self.assertTrue((await self.db.get_live_state(second, "alpha"))[0])
        self.assertEqual(self.bot.send_message.await_args.args[0], second)
        self.assertEqual(self.poller.health_snapshot()["last_telegram_error"], "TelegramServerError")

    async def test_missing_twitch_data_is_not_an_offline_observation(self):
        await self.db.add_channel(101, "alpha")
        await self.db.set_live_state(101, "alpha", True, "new", 51, "Live")
        client = TwitchClient("", "", None)
        client._request = AsyncMock(return_value={"pagination": {}})
        poller = StreamPoller(self.bot, self.db, client, 60)
        try:
            await poller._check_streams()
        except (ValueError, KeyError, RuntimeError):
            pass
        self.assertEqual((await self.db.get_live_state(101, "alpha"))[:3], (True, "new", 51))

    async def test_one_failed_twitch_batch_keeps_other_observations(self):
        for i in range(101):
            await self.db.add_channel(101 + i, f"channel{i:03}")
        ordered = list((await self.db.snapshot_tracked_state())[0])
        first, last = ordered[0], ordered[-1]
        await self.db.set_live_state(101 + int(last[7:]), last, True, "old", 51, "Live")
        client = TwitchClient("", "", None)
        client._request = AsyncMock(side_effect=[
            {"data": [{"user_login": first, "id": "new", "started_at": live().started_at}]},
            TimeoutError(),
        ])
        poller = StreamPoller(self.bot, self.db, client, 60)
        try:
            await poller._check_streams()
        except (TimeoutError, RuntimeError):
            pass
        self.assertEqual(client._request.await_count, 2)
        self.assertTrue((await self.db.get_live_state(101 + int(last[7:]), last))[0])
        self.assertTrue((await self.db.get_live_state(101 + int(first[7:]), first))[0])

    async def test_lost_reply_to_go_live_does_not_duplicate_post(self):
        await self.db.add_channel(101, "alpha")
        accepted = []

        async def send(chat_id, text, **kwargs):
            accepted.append(chat_id)
            if len(accepted) == 1:
                raise TelegramNetworkError(None, "reply lost after acceptance")
            return SimpleNamespace(message_id=53)

        self.bot.send_message.side_effect = send
        for now in (1000, 1060):
            with patch("bot.poller.time.time", return_value=now):
                await self.poller._check_streams()
        restarted = StreamPoller(self.bot, self.db, self.twitch, 60)
        await restarted._check_streams()
        self.assertEqual(accepted, [101])
        self.assertEqual((await self.db.health_snapshot(time.time()))["unknown_live_sends"], 1)

    async def test_reply_saved_before_crash_is_reused(self):
        await self.db.add_channel(101, "alpha")
        with patch.object(self.db, "set_live_state", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                await self.poller._check_streams()
        await StreamPoller(self.bot, self.db, self.twitch, 60)._check_streams()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual((await self.db.get_live_state(101, "alpha"))[2], 52)

    async def test_uncertain_queued_send_is_not_repeated(self):
        from bot.notification_queue import NotificationQueue
        from bot.notification_worker import NotificationWorker
        await self.db.add_channel(101, "alpha")
        poller = StreamPoller(self.bot, self.db, self.twitch, 60, notification_queue_enabled=True)
        self.bot.send_message.side_effect = TelegramNetworkError(None, "uncertain")
        worker = NotificationWorker(NotificationQueue(self.db), poller.send_queued_job,
                                    max_concurrency=1, per_chat_interval=0.0, clock=lambda: time.time() + 1)
        await poller._check_streams()
        await worker.run_once()
        self.assertEqual((await self.db.health_snapshot())["failed_jobs"], 1)
        await poller._check_streams()
        self.bot.send_message.assert_awaited_once()

    async def test_direct_start_respects_long_flood_wait(self):
        await self.db.add_channel(101, "alpha")
        self.bot.send_message.side_effect = [
            TelegramRetryAfter(None, "retry", retry_after=420), SimpleNamespace(message_id=52),
        ]
        for now in (1000, 1060, 1419):
            with patch("bot.poller.time.time", return_value=now):
                await self.poller._check_streams()
        self.bot.send_message.assert_awaited_once()
        with patch("bot.poller.time.time", return_value=1420):
            await self.poller._check_streams()
        self.assertEqual((await self.db.get_live_state(101, "alpha"))[2], 52)

    async def test_no_attempt_updates_on_unchanged_post(self):
        await self.db.add_channel(101, "alpha")
        await self.poller._check_streams()
        statements = []
        await self.db.conn.set_trace_callback(statements.append)
        try:
            await self.poller._check_streams()
        finally:
            await self.db.conn.set_trace_callback(None)
        self.assertFalse(any("UPDATE live_send_attempts" in sql for sql in statements))

    async def test_photo_respects_retry_after(self):
        await self.db.add_channel(101, "alpha")
        self.streams["alpha"].thumbnail_url = "https://example.test/{width}x{height}.jpg"
        self.bot.edit_message_media.side_effect = TelegramRetryAfter(None, "retry", retry_after=420)
        for now in (1000, 1060):
            with patch("bot.poller.time.time", return_value=now):
                await self.poller._check_streams()
        self.assertEqual(self.bot.edit_message_media.await_count, 1)

        self.bot.edit_message_media.side_effect = None
        with patch("bot.poller.time.time", return_value=1420):
            await self.poller._check_streams()
        self.assertEqual(self.bot.edit_message_media.await_count, 2)

    async def test_failed_grant_transfer_rolls_back_link(self):
        with patch.object(self.db, "_move_streamer_plus_to_new_channel", side_effect=RuntimeError("busy")):
            with self.assertRaises(RuntimeError):
                await self.db.link_streamer_identity(101, "42", "alpha", verified_at=123)
        self.assertIsNone(await self.db.get_streamer_identity(101))

    async def test_interrupted_digest_cannot_be_committed_by_next_writer(self):
        from sqlite3 import OperationalError
        with patch.object(self.db.conn, "commit", side_effect=OperationalError("busy")):
            with self.assertRaises(OperationalError):
                await self.db.queue_notification_digest(101, "alpha", "new", "Live", None, 1, now=10)
        await self.db.record_dialogue_message(202, "in", "test", now=10)
        self.assertEqual(await self.db.notification_digest_pending_count(101), 0)

    async def test_billing_reconcile_stops_while_waiting_for_page(self):
        from main import _cancel_task, _run_billing_reconcile
        entered = asyncio.Event()
        async def read_page(**kwargs):
            entered.set()
            await asyncio.Event().wait()
        service = SimpleNamespace(expire_pending=AsyncMock(return_value=0),
                                  apply_stars_transactions=read_page)
        task = asyncio.create_task(_run_billing_reconcile(service))
        await asyncio.wait_for(entered.wait(), 1)
        await _cancel_task(task, "Test reconcile")
        self.assertTrue(task.cancelled())

    async def test_dialogue_cannot_commit_unfinished_tracking(self):
        tasks = []

        async def fail_after_insert(*args):
            task = asyncio.create_task(self.db.record_dialogue_message(202, "in", "test", now=10))
            tasks.append(task)
            await asyncio.wait({task}, timeout=1)
            raise RuntimeError("interrupted subscription")

        with patch.object(self.db, "_mark_growth_activation", fail_after_insert):
            with self.assertRaisesRegex(RuntimeError, "interrupted subscription"):
                await self.db.add_channel(101, "alpha")
        await asyncio.gather(*tasks)
        self.assertEqual(len(await self.db.dialogue_history(202)), 1)
        self.assertEqual(await self.db.list_channels(101), [])

    async def refresh_during(self, change):
        await self.db.save_user_token("alpha", "1", "expired", "initial", 1, 101)
        store = TokenStore(self.db, "", "", None)
        started, done = asyncio.Event(), asyncio.Event()

        async def refresh(*args):
            started.set()
            await done.wait()
            return "rotated", "rotated-refresh", time.time() + 3600

        with patch("bot.token_store.refresh_user_token", refresh):
            task = asyncio.create_task(store.get_valid_token("alpha"))
            await asyncio.wait_for(started.wait(), 2)
            try:
                await change()
            finally:
                done.set()
            await task
        return await self.db.get_user_token("alpha")

    async def test_pending_token_write_does_not_overwrite_reconnect(self):
        import sqlite3
        await self.db.save_user_token("alpha", "1", "expired", "initial", 1, 101)
        store = TokenStore(self.db, "", "", None)
        with patch("bot.token_store.refresh_user_token",
                   AsyncMock(return_value=("rotated", "other", time.time() + 3600))) as refresh:
            with patch.object(self.db, "save_user_token", side_effect=sqlite3.OperationalError("busy")):
                with self.assertRaises(sqlite3.OperationalError):
                    await store.get_valid_token("alpha")
            await self.db.save_user_token("alpha", "1", "manual", "new", time.time() + 3600, 101)
            self.assertEqual(await store.get_valid_token("alpha"), ("1", "manual"))
            refresh.assert_awaited_once()
            self.assertEqual((await self.db.get_user_token("alpha"))[1], "manual")

    async def test_deletion_survives_late_refresh(self):
        token = await self.refresh_during(lambda: self.db.delete_person_data(101))
        self.assertTrue(token is None, "deleted token reappeared")

    async def test_manual_reconnect_survives_late_refresh(self):
        async def reconnect():
            await self.db.save_user_token("alpha", "1", "manual", "new", time.time() + 3600, 101)

        token = await self.refresh_during(reconnect)
        self.assertTrue(token is not None and token[1] == "manual", "new connection overwritten")

    async def campaign(self, ids):
        cid = await self.db.save_broadcast_campaign(title="Test", body="Test", created_by=99, now=10)
        await self.db.prepare_broadcast_recipients(cid, ids, now=10)
        await self.db.set_broadcast_state(cid, "sending", now=10)
        return cid

    async def test_stop_applies_to_unsent_part_of_batch(self):
        await self.db.conn.executemany("INSERT INTO known_private_users(user_id) VALUES (?)",
                                          [(101,), (102,), (103,)])
        await self.db.conn.commit()
        cid = await self.campaign([101, 102, 103])
        received = []

        async def send(user, campaign):
            received.append(user)
            if len(received) == 1:
                await self.db.stop_broadcast(cid, now=12)

        await BroadcastWorker(self.db, send).run_once()
        self.assertEqual(received, [101])

    async def test_deleted_profile_is_not_a_pending_recipient(self):
        await self.db.conn.execute("INSERT INTO known_private_users(user_id) VALUES (101)")
        await self.db.conn.commit()
        audience = await self.db.broadcast_audience(owner_id=99)
        self.assertEqual(audience["recipients"], [101])
        await self.campaign(audience["recipients"])
        await self.db.delete_person_data(101)
        send = AsyncMock()
        await BroadcastWorker(self.db, send).run_once()
        self.assertEqual(send.await_count, 0)

    async def test_queued_send_is_counted_once_and_suppressed_jobs_not_counted(self):
        from bot.admin_directory import AdminDirectory
        from bot.notification_queue import NotificationQueue
        from bot.notification_worker import NotificationWorker
        for chat in [101, 102]:
            await self.db.add_channel(chat, "alpha")
        poller = StreamPoller(self.bot, self.db, self.twitch, 60, notification_queue_enabled=True)
        worker = NotificationWorker(NotificationQueue(self.db), poller.send_queued_job,
                                    max_concurrency=2, per_chat_interval=0.0, clock=lambda: time.time() + 1)
        await poller._check_streams()
        await self.db.set_notify_enabled(102, "alpha", False)
        await worker.run_once()
        self.bot.send_message.assert_awaited_once()
        stats = await AdminDirectory(self.db, backup_dir=".").deliveries_24h(time.time() + 2)
        self.assertEqual(stats["notifications"], 1)

    async def test_deleted_profile_cannot_be_queued_from_old_audience(self):
        await self.db.conn.execute("INSERT INTO known_private_users(user_id) VALUES (101)")
        await self.db.conn.commit()
        audience = await self.db.broadcast_audience(owner_id=99)
        await self.db.delete_person_data(101)
        cid = await self.campaign(audience["recipients"])
        self.assertEqual(await self.db.next_broadcast_recipients(cid), [])

    async def test_stop_during_send_budget_wait(self):
        await self.db.conn.execute("INSERT INTO known_private_users(user_id) VALUES (101)")
        await self.db.conn.commit()
        cid = await self.campaign([101])
        send, budget = AsyncMock(), AsyncMock()
        async def stop(**kwargs):
            await self.db.stop_broadcast(cid, now=12)
        budget.wait_turn.side_effect = stop
        await BroadcastWorker(self.db, send, send_budget=budget).run_once()
        send.assert_not_awaited()
        self.assertEqual((await self.db.get_broadcast_campaign(cid))["state"], "stopped")

    async def test_digest_first_stream_uses_its_own_id(self):
        await self.db.add_channel(101, "alpha")
        poller = StreamPoller(self.bot, self.db, self.twitch, 60,
                              notification_queue_enabled=True, notification_digest_enabled=True)
        await poller._check_streams()
        self.assertEqual(await self.db.notification_digest_pending_count(101), 1)
        await poller._check_streams()
        self.assertEqual(self.bot.send_message.await_count, 0)

    async def test_digest_rechecks_quiet_hours_and_unfollow(self):
        await self.db.add_channel(101, "alpha")
        poller = StreamPoller(self.bot, self.db, self.twitch, 60,
                              notification_queue_enabled=True, notification_digest_enabled=True)
        await self.db.set_live_state(101, "alpha", True, "new", title="Live")
        await self.db.queue_notification_digest(101, "alpha", "new", "Live", None, 1, now=10)
        with patch.object(poller, "_private_alert_in_quiet_hours", AsyncMock(return_value=True)):
            await poller._flush_notification_digests(now=1000)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(await self.db.notification_digest_pending_count(101), 1)
        await self.db.remove_channel(101, "alpha")
        await poller._flush_notification_digests(now=1100)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(await self.db.notification_digest_pending_count(101), 0)

    async def test_new_auth_problem_reaches_owner(self):
        send = AsyncMock()
        now = 10000
        alerter = OwnerAlerter(send, clock=lambda: now)
        for names in (["alpha"], ["alpha", "beta"]):
            snapshot = {"twitch": {"auth_blocked_logins": len(names), "auth_blocked_names": names}}
            for _ in range(2):
                await alerter.inspect(snapshot)
                await alerter.repeat_if_still_bad(snapshot)
                now += 300
            now += 3600
        self.assertTrue(any("beta" in call.args[0] for call in send.await_args_list))

    async def test_report_metadata_is_shared_but_history_is_per_chat(self):
        self.twitch.get_user_id = AsyncMock(return_value="42")
        self.twitch.get_latest_vod_url = AsyncMock(return_value=None)
        self.twitch.get_top_clips = AsyncMock(return_value=[])
        now = time.time()
        for chat in range(101, 106):
            await self.db.add_channel(chat, "alpha")
            await self.db.set_live_state(chat, "alpha", False, "s1", title="Live",
                                         offline_since=now - 3600, stream_started_at=live().started_at)
        await self.poller._send_pending_stats()
        self.twitch.get_user_id.assert_awaited_once()
        self.twitch.get_latest_vod_url.assert_awaited_once()
        self.twitch.get_top_clips.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()
        rows = await self.db.conn.execute("SELECT COUNT(DISTINCT chat_id) FROM stream_history")
        self.assertEqual((await rows.fetchone())[0], 5)

    async def test_backup_age_uses_configured_interval(self):
        data = {"generated_at": 2000, "backup": {"last_backup_at": 1000, "interval_seconds": 600}}
        self.assertEqual(subsystem_states(data)["backup"], "bad")
        data["backup"]["interval_seconds"] = 1200
        self.assertEqual(subsystem_states(data)["backup"], "ok")

    async def test_three_day_old_daily_backup_is_stale(self):
        snapshot = {"backup": {"last_backup_at": time.time() - 3 * 86400}}
        self.assertEqual(subsystem_states(snapshot)["backup"], "bad")

    async def test_transient_refund_failure_leaves_replayable_event(self):
        import sqlite3
        from aiogram.types import Update
        from bot.handlers.payments import build_payment_router
        from bot.telegram_replay import ReplayDispatcher

        dp = ReplayDispatcher()
        dp["db"] = self.db
        dp["billing_service"] = SimpleNamespace()
        dp.include_router(build_payment_router())
        bot = SimpleNamespace(id=99)
        update = Update.model_validate({
            "update_id": 321,
            "message": {
                "message_id": 42, "date": 1700000000,
                "chat": {"id": 101, "type": "private"},
                "from": {"id": 101, "is_bot": False, "first_name": "Test"},
                "refunded_payment": {
                    "currency": "XTR", "total_amount": 1, "invoice_payload": "fixture",
                    "telegram_payment_charge_id": "fixture", "provider_payment_charge_id": "",
                },
            },
        })
        failed_read = AsyncMock(side_effect=sqlite3.OperationalError("temporary storage failure"))
        with patch("bot.handlers.payments._context", failed_read):
            try:
                await dp._process_update(bot, update)
            except sqlite3.OperationalError:
                pass
        failed_read.assert_awaited_once()
        await self.db.recover_telegram_updates(bot.id)
        cursor = await self.db.conn.execute(
            "SELECT status, length(payload)>0 FROM telegram_update_inbox WHERE update_id=321"
        )
        self.assertEqual(await cursor.fetchone(), ("received", 1))

        dp.feed_update = AsyncMock()
        await dp.recover_pending(bot, prepared=True, financial_before=time.time() - 30)
        dp.feed_update.assert_not_awaited()
        await dp.recover_pending(bot, prepared=True, financial_before=time.time() + 1)
        await dp._process_update(bot, update)
        dp.feed_update.assert_awaited_once()

    async def test_direct_delivery_is_counted(self):
        from bot.admin_directory import AdminDirectory

        await self.db.add_channel(101, "alpha")
        await self.poller._check_streams()
        self.bot.send_message.assert_awaited_once()
        stats = await AdminDirectory(self.db, backup_dir=".").deliveries_24h(time.time())
        self.assertEqual(stats["notifications"], 1)

    async def test_expected_category_replacement_is_not_a_queue_incident(self):
        from bot.category_alerts import CategoryObservation
        from bot.category_alert_store import CategoryAlertStore
        from bot.notification_queue import NotificationQueue

        await self.db.add_channel(101, "alpha")
        await self.db.set_live_state(101, "alpha", True, "new", 51, "Live",
                                     broadcaster_id="42", last_seen_live_at=1000)
        await self.db.issue_test_viewer_plus(101, "category-test", starts_at=0,
                                             expires_at=10000, issued_by=99, now=0)
        store = CategoryAlertStore(self.db, poll_interval=30)
        await store.save_preference(101, "alpha", enabled=True, category_ids=[],
                                    expected_version=0, now=1000)
        queue = NotificationQueue(self.db)
        for category, at in [("100", 1000), ("200", 1001), ("200", 1061),
                             ("300", 1100), ("300", 1160), ("400", 1200), ("400", 1260)]:
            transition = await store.observe(CategoryObservation("42", "new", category, category, at, True))
            if at == 1061:
                job, = await queue.claim_due(at, limit=1, lease_seconds=60)
                await store.record_success(101, transition.transition_id, now=at)
                await queue.ack(job.id, job.attempt_count, now=at)
        queues = await self.db.health_snapshot(1260)
        self.assertEqual(queues["pending_jobs"], 1)
        self.assertEqual(subsystem_states({"queues": queues})["queue"], "ok")

    async def test_mini_app_rejects_bad_json_and_response_body_timeout(self):
        import subprocess
        import json

        js = """
        import {createApi} from './bot/mini_app_ui/api.js';
        const api = createApi('fixture', {timeoutMs: 20});
        const data = [];
        for (const kind of ['html','timeout','wrong-shape','invalid-row']) {
          globalThis.fetch = async (_, {signal}) => ({
            ok:true, status:200, json: async () => {
              if (kind === 'wrong-shape') return {subscriptions: null};
              if (kind === 'invalid-row') return {subscriptions: [null]};
              if (kind === 'html') return JSON.parse('<html/>');
              return new Promise((_, reject) => {
                signal.addEventListener('abort', () => reject(signal.reason));
              });
            }
          });
          try { await api.post('/app/api/viewer/state'); data.push('resolved'); }
          catch (error) { data.push(error.code); }
        }
        console.log(JSON.stringify(data));
        """
        raw = subprocess.check_output(["node", "--input-type=module", "-e", js], timeout=10)
        self.assertEqual(json.loads(raw), ["invalid_response", "timeout", "invalid_response", "invalid_response"])

    async def test_control_valid_empty_twitch_data_means_offline(self):
        await self.db.add_channel(101, "alpha")
        await self.db.set_live_state(101, "alpha", True, "new", 51, "Live")
        client = TwitchClient("", "", None)
        client._request = AsyncMock(return_value={"data": []})
        await StreamPoller(self.bot, self.db, client, 60)._check_streams()
        self.assertFalse((await self.db.get_live_state(101, "alpha"))[0])

    async def test_control_rollback_without_another_writer(self):
        with patch.object(self.db, "_mark_growth_activation", side_effect=RuntimeError("test")):
            with self.assertRaisesRegex(RuntimeError, "test"):
                await self.db.add_channel(101, "alpha")
        self.assertEqual(await self.db.list_channels(101), [])

    async def test_control_editable_old_card_allows_next_stream(self):
        await self.db.add_channel(101, "alpha")
        await self.db.set_live_state(
            101, "alpha", False, "old", 51, "Previous", offline_since=time.time() - 3600,
            stream_started_at="2026-12-14T12:00:00Z",
        )
        await self.db.finalize_report_session(101, "alpha", "old")
        await self.poller._cleanup_offline_posts()
        await self.poller._check_streams()
        self.assertEqual((await self.db.get_live_state(101, "alpha"))[:3], (True, "new", 52))
        self.bot.send_message.assert_awaited_once()
