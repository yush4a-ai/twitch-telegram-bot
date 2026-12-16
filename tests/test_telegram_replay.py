import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from aiogram.types import Update
from bot.database import Database


def ordinary(uid, text='/start'):
    return Update.model_validate({'update_id': uid, 'message': {'message_id': uid,
        'date': 1700000000, 'chat': {'id': 101, 'type': 'private'},
        'from': {'id': 101, 'is_bot': False, 'first_name': 'A'}, 'text': text}})


def preview_updates():
    message = ordinary(1, '/track alpha').model_dump(exclude_unset=True)['message']
    message['link_preview_options'] = {'is_disabled': True, 'show_above_text': False}
    for uid, fields in enumerate((
        {'message': message},
        {'message': {**message, 'link_preview_options': None, 'reply_to_message': message}},
        {'channel_post': {**message, 'chat': {'id': -100, 'type': 'channel'}}},
        {'callback_query': {'id': 'button', 'from': message['from_user'],
                            'chat_instance': 'ci', 'data': 'menu', 'message': message}},
    ), 20):
        yield Update.model_validate({'update_id': uid, **fields})


def legacy_envelope(update):
    return json.dumps({
        'update_id': update.update_id, 'fields': sorted(update.model_fields_set),
        'unserializable': [update.event_type], 'payload': update.model_dump(mode='python'),
    }, default=str)


class DumpUpdateTests(unittest.TestCase):
    """Один странный апдейт не должен ронять приём апдейтов целиком."""

    def test_ordinary_update_round_trips(self):
        from bot.telegram_replay import dump_update

        payload = json.loads(dump_update(ordinary(7)))
        self.assertEqual(payload['update_id'], 7)
        self.assertEqual(payload['message']['text'], '/start')

    def test_link_preview_defaults_do_not_require_a_diagnostic_envelope(self):
        from bot.telegram_replay import dump_update, update_kind

        with self.assertNoLogs('bot.telegram_replay', level='ERROR'):
            for update in preview_updates():
                restored = Update.model_validate_json(dump_update(update))
                self.assertEqual(update_kind(restored), update.event_type)
                self.assertEqual(restored.model_dump(exclude_unset=True),
                                 update.model_dump(exclude_unset=True))

    def test_older_full_json_ignores_null_event_fields(self):
        from bot.telegram_replay import update_kind

        self.assertEqual(update_kind(Update.model_validate_json(ordinary(1).model_dump_json())),
                         'message')

    def test_unserializable_update_is_stored_with_diagnostics(self):
        from pydantic_core import PydanticSerializationError
        from bot.telegram_replay import dump_update

        class Broken:
            def model_dump_json(self):
                raise PydanticSerializationError('unknown type')

        class Awkward:
            update_id = 652
            model_fields_set = {'update_id', 'message'}
            message = Broken()

            def model_dump_json(self, *, exclude_unset=False):
                raise PydanticSerializationError('unknown type')

            def model_dump(self, mode='python'):
                return {'update_id': 652, 'message': {'ok': True}}

        with self.assertLogs("bot.telegram_replay", level="ERROR") as warnings:
            payload = json.loads(dump_update(Awkward()))
        self.assertIn("PydanticSerializationError", warnings.output[0])
        self.assertEqual(payload['update_id'], 652)
        self.assertEqual(payload['unserializable'], ['message'])
        self.assertEqual(payload['payload']['update_id'], 652)


class UpdateKindTests(unittest.TestCase):
    def test_kind_names_what_telegram_sent(self):
        from bot.telegram_replay import update_kind

        self.assertEqual(update_kind(ordinary(1)), 'message')
        callback = Update.model_validate({
            'update_id': 2,
            'callback_query': {
                'id': 'c', 'chat_instance': 'i',
                'from': {'id': 101, 'is_bot': False, 'first_name': 'A'},
                'data': 'menu',
            },
        })
        self.assertEqual(update_kind(callback), 'callback_query')

    def test_payment_stays_financial(self):
        from bot.telegram_replay import update_kind

        payment = Update.model_validate({
            'update_id': 3,
            'message': {
                'message_id': 3, 'date': 1700000000,
                'chat': {'id': 101, 'type': 'private'},
                'from': {'id': 101, 'is_bot': False, 'first_name': 'A'},
                'successful_payment': {
                    'currency': 'XTR', 'total_amount': 150,
                    'invoice_payload': 'p', 'telegram_payment_charge_id': 'c',
                    'provider_payment_charge_id': 'pr',
                },
            },
        })
        self.assertEqual(update_kind(payment), 'financial')


class ReplayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / 'local.db')
        self.db = Database(self.path)
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)

    def dispatcher(self, feed):
        from bot.telegram_replay import ReplayDispatcher
        dp = ReplayDispatcher()
        dp['db'] = self.db
        dp.feed_update = feed
        return dp

    async def test_real_routes_receive_current_and_legacy_messages_once_after_restart(self):
        from bot.telegram_replay import ReplayDispatcher, dump_update

        bot = SimpleNamespace(id=999)
        expected = {}
        for update in preview_updates():
            for old in (False, True):
                uid = update.update_id + (100 if old else 0)
                event = update.model_copy(update={'update_id': uid})
                payload = legacy_envelope(event) if old else dump_update(event)
                await self.db.receive_telegram_update(bot.id, uid, event.event_type, payload)
                expected[uid] = event.event_type
        await self.db.close()
        self.db = Database(self.path)
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)
        dp = ReplayDispatcher(db=self.db)
        seen = []

        async def handler(event, event_update):
            message = getattr(event, 'message', None) or event
            self.assertEqual(message.text, '/track alpha')
            self.assertEqual(message.from_user.id, 101)
            source = message.reply_to_message or message
            self.assertIs(source.link_preview_options.is_disabled, True)
            self.assertIs(source.link_preview_options.show_above_text, False)
            seen.append((event_update.update_id, event_update.event_type))

        for name in set(expected.values()):
            getattr(dp, name).register(handler)
        await dp.recover_pending(bot)
        await dp.recover_pending(bot)
        self.assertCountEqual(seen, expected.items())
        rows = await (await self.db.conn.execute(
            "SELECT status, length(payload) FROM telegram_update_inbox")).fetchall()
        self.assertEqual(rows, [('done', 0)] * len(expected))

    async def test_unrecoverable_or_mismatched_updates_are_not_marked_done(self):
        malformed = [
            {'update_id': 1},
            {'update_id': 2, 'fields': ['message'], 'unserializable': ['message'],
             'payload': {'update_id': 2}},
            {'update_id': 3, 'fields': ['message'], 'unserializable': ['message'],
             'payload': ordinary(999).model_dump(mode='json', exclude_unset=True)},
            {'update_id': 4, 'channel_post': ordinary(4).model_dump(mode='json')['message']},
            {'update_id': 5, 'message': ordinary(5).model_dump(mode='json')['message'],
             'channel_post': ordinary(5).model_dump(mode='json')['message']},
        ]
        for uid, item in enumerate(malformed, 1):
            await self.db.receive_telegram_update(999, uid, 'message', json.dumps(item))
        await self.db.receive_telegram_update(999, 6, 'ordinary', ordinary(6).model_dump_json())
        seen = []

        async def feed(bot, update, **kwargs):
            seen.append(update.update_id)

        await self.dispatcher(feed).recover_pending(SimpleNamespace(id=999))
        self.assertEqual(seen, [6])
        rows = await (await self.db.conn.execute(
            "SELECT status, length(payload)>0 FROM telegram_update_inbox ORDER BY update_id"
        )).fetchall()
        self.assertEqual(rows, [('unknown', 1)] * 5 + [('done', 0)])

    async def test_completed_commands_survive_restart_without_second_mutation(self):
        calls = []
        async def feed(bot, update, **kwargs):
            calls.append(update.update_id)
            await self.db.add_channel(101, 'alpha')
        bot = SimpleNamespace(id=999)
        await self.dispatcher(feed)._process_update(bot, ordinary(1))
        await self.db.close()
        self.db = Database(self.path)
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)
        await self.dispatcher(feed)._process_update(bot, ordinary(1))
        self.assertEqual(calls, [1])
        self.assertEqual(await self.db.list_channels(101), ['alpha'])

    async def test_received_pending_update_is_recovered_before_polling(self):
        u = ordinary(2, '/track alpha')
        await self.db.receive_telegram_update(999, 2, 'ordinary', u.model_dump_json())
        calls = []
        async def feed(bot, update, **kwargs):
            calls.append(update.update_id)
        await self.dispatcher(feed).recover_pending(SimpleNamespace(id=999))
        self.assertEqual(calls, [2])

    async def test_crash_after_action_is_unknown_and_never_automatically_repeats(self):
        calls = []
        async def feed(bot, update, **kwargs):
            calls.append(update.update_id)
            await self.db.add_channel(101, 'alpha')
            raise asyncio.CancelledError()
        dp = self.dispatcher(feed)
        bot = SimpleNamespace(id=999)
        with self.assertRaises(asyncio.CancelledError):
            await dp._process_update(bot, ordinary(3))
        await dp.recover_pending(bot)
        await dp._process_update(bot, ordinary(3))
        self.assertEqual(calls, [3])
        row = await (await self.db.conn.execute('SELECT status FROM telegram_update_inbox WHERE update_id=3')).fetchone()
        self.assertEqual(row[0], 'unknown')

    async def test_storage_failure_propagates_before_any_handler(self):
        calls = []
        async def feed(*args, **kwargs):
            calls.append(1)
        dp = self.dispatcher(feed)
        await self.db.close()
        with self.assertRaises(Exception):
            await dp._process_update(SimpleNamespace(id=999), ordinary(4))
        self.assertEqual(calls, [])

    async def test_callback_and_channel_selection_duplicates_are_guarded(self):
        updates = [Update.model_validate({'update_id': 5, 'callback_query': {
            'id': 'c', 'from': {'id': 101, 'is_bot': False, 'first_name': 'A'},
            'chat_instance': 'ci', 'data': 'notify:alpha'}}),
            Update.model_validate({'update_id': 6, 'message': {'message_id': 6,
            'date': 1700000000, 'chat': {'id': 101, 'type': 'private'},
            'chat_shared': {'request_id': 123, 'chat_id': -100123}}})]
        calls = []
        async def feed(bot, update, **kwargs):
            calls.append(update.update_id)
        for u in updates:
            for _ in range(2):
                await self.dispatcher(feed)._process_update(SimpleNamespace(id=999), u)
        self.assertEqual(calls, [5, 6])

    async def test_financial_crash_returns_to_durable_replay(self):
        # Build a real, validated financial Update without transport.
        payload = ordinary(7).model_dump(mode='json', exclude_none=True)
        payload['message'].pop('text')
        payload['message']['successful_payment'] = {'currency': 'XTR', 'total_amount': 1,
            'invoice_payload': 'old', 'telegram_payment_charge_id': 'charge', 'provider_payment_charge_id': ''}
        u = Update.model_validate(payload)
        calls = []
        async def feed(bot, update, **kwargs):
            calls.append(update.update_id)
            if len(calls) == 1:
                raise RuntimeError('local failure')
        dp = self.dispatcher(feed)
        bot = SimpleNamespace(id=999)
        with self.assertRaises(RuntimeError):
            await dp._process_update(bot, u)
        await dp.recover_pending(bot)
        await dp._process_update(bot, u)
        self.assertEqual(calls, [7, 7])

    async def test_damaged_update_is_retained_and_does_not_block_recovery(self):
        await self.db.receive_telegram_update(999, 13, 'financial', '{')
        await self.db.receive_telegram_update(999, 14, 'ordinary', ordinary(14).model_dump_json())
        calls = []
        async def feed(bot, update, **kwargs):
            calls.append(update.update_id)
        await self.dispatcher(feed).recover_pending(SimpleNamespace(id=999))
        self.assertEqual(calls, [14])
        cursor = await self.db.conn.execute(
            "SELECT status, length(payload)>0 FROM telegram_update_inbox WHERE update_id=13")
        self.assertEqual(await cursor.fetchone(), ('unknown', 1))

    async def test_next_update_is_journaled_while_previous_oauth_can_still_wait(self):
        from aiogram import Dispatcher
        async def incoming(*args, **kwargs):
            yield ordinary(8, '/auth_twitch')
            yield ordinary(9, 'Меню')
        async def feed(*args, **kwargs):
            await asyncio.Event().wait()
        dp = self.dispatcher(feed)
        with patch.object(Dispatcher, '_listen_updates', incoming):
            iterator = dp._listen_updates(SimpleNamespace(id=999))
            first = await anext(iterator)
            row = await (await self.db.conn.execute(
                'SELECT status FROM telegram_update_inbox WHERE update_id=8')).fetchone()
            self.assertEqual(row, ('received',))
            task = asyncio.create_task(dp._process_update(SimpleNamespace(id=999), first))
            try:
                second = await asyncio.wait_for(anext(iterator), 1)
                self.assertEqual(second.update_id, 9)
                row = await (await self.db.conn.execute(
                    'SELECT status FROM telegram_update_inbox WHERE update_id=9')).fetchone()
                self.assertEqual(row, ('received',))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await iterator.aclose()

    async def test_recovery_menu_can_cancel_an_inflight_oauth(self):
        await self.db.receive_telegram_update(999, 10, 'ordinary', ordinary(10, '/auth_twitch').model_dump_json())
        await self.db.receive_telegram_update(999, 11, 'ordinary', ordinary(11, 'Меню').model_dump_json())
        finished = asyncio.Event()
        calls = []
        async def feed(bot, update, **kwargs):
            calls.append(update.update_id)
            if update.update_id == 10:
                await finished.wait()
            else:
                finished.set()
        await asyncio.wait_for(self.dispatcher(feed).recover_pending(SimpleNamespace(id=999)), 2)
        self.assertEqual(calls, [10, 11])

    async def test_cancel_start_polling_stops_owned_polling_before_db_close(self):
        from aiogram import Dispatcher
        entered = asyncio.Event()
        stopped = asyncio.Event()
        async def polling(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        async def feed(*args, **kwargs):
            pass
        dp = self.dispatcher(feed)
        with patch.object(Dispatcher, '_polling', polling):
            task = asyncio.create_task(dp.start_polling(SimpleNamespace(id=999),
                handle_signals=False, close_bot_session=False))
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.assertTrue(stopped.is_set())

    async def test_recovery_and_fresh_dispatch_share_one_handler_budget(self):
        release = asyncio.Event()
        active = 0
        peak = 0
        async def feed(*args, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await release.wait()
            finally:
                active -= 1
        dp = self.dispatcher(feed)
        tasks = [asyncio.create_task(dp._process_update(SimpleNamespace(id=999), ordinary(i)))
                 for i in range(100, 164)]
        try:
            await asyncio.sleep(1)
            release.set()
            await asyncio.gather(*tasks)
            self.assertLessEqual(peak, 32)
            self.assertEqual(active, 0)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
