"""Durable ingress; ordinary ambiguous effects are quarantined, never guessed."""
import asyncio
import json
import logging
import signal
import time
from contextlib import suppress
from aiogram import Dispatcher
from aiogram.dispatcher.dispatcher import DEFAULT_BACKOFF_CONFIG
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.methods import TelegramMethod
from aiogram.client.default import Default
from aiogram.types import LinkPreviewOptions, Update


logger = logging.getLogger(__name__)


def dump_update(update) -> str:
    """Сохраняет апдейт так, чтобы один странный апдейт не ронял весь приём.

    Telegram иногда присылает то, что aiogram не может сериализовать (например,
    служебный объект `Default` внутри поля). Раньше это валило задачу polling, и
    бот падал по кругу, пока апдейт не переставал приходить. Теперь такой апдейт
    сохраняется безопасным представлением, а имена проблемных полей попадают в
    журнал, чтобы причину было видно.
    """
    try:
        # Telegram never sent aiogram's Default placeholders. Serializing them
        # can turn an otherwise valid command into a diagnostic envelope.
        return update.model_dump_json(exclude_unset=True)
    except Exception as error:
        broken = []
        for name in sorted(getattr(update, "model_fields_set", ()) or ()):
            value = getattr(update, name, None)
            if value is None:
                continue
            dumper = getattr(value, "model_dump_json", None)
            if not callable(dumper):
                continue
            try:
                dumper()
            except Exception:
                broken.append(name)
        logger.error(
            "Апдейт %s не сериализуется (%s); проблемные поля: %s",
            getattr(update, "update_id", "?"), type(error).__name__,
            ", ".join(broken) if broken else "не определены",
        )
        try:
            payload = update.model_dump(mode="python")
        except Exception:
            payload = {"update_id": getattr(update, "update_id", None)}
        return json.dumps({
            "update_id": getattr(update, "update_id", None),
            "fields": sorted(getattr(update, "model_fields_set", ()) or ()),
            "unserializable": broken,
            "payload": payload,
        }, default=str, ensure_ascii=False)


def update_kind(update):
    """Вид обновления: по нему видно, что именно прислал Telegram.

    Раньше всё, кроме платежей, помечалось словом «ordinary», и по журналу
    нельзя было понять, почему сообщение человека не попало в переписку.
    """
    message = update.message or update.business_message
    if message is not None and (message.successful_payment or message.refunded_payment):
        return 'financial'
    fields = sorted(name for name in update.model_fields_set
                    if name != 'update_id' and getattr(update, name, None) is not None)
    return fields[0] if fields else 'unknown'


def _restore_preview_defaults(value):
    """Undo default=str only for known aiogram placeholders in old envelopes."""
    if isinstance(value, list):
        for item in value:
            _restore_preview_defaults(item)
    elif isinstance(value, dict):
        options = value.get('link_preview_options')
        if isinstance(options, dict):
            for name, field in LinkPreviewOptions.model_fields.items():
                if isinstance(field.default, Default) and options.get(name) == str(field.default):
                    del options[name]
        for item in value.values():
            _restore_preview_defaults(item)


def _restore_update(payload, expected_id, kind):
    raw = json.loads(payload)
    if not isinstance(raw, dict) or raw.get('update_id') != expected_id:
        raise ValueError('update mismatch')
    if 'unserializable' in raw:
        raw = raw.get('payload')
        _restore_preview_defaults(raw)
    update = Update.model_validate(raw)
    # A diagnostic wrapper alone is a valid pydantic Update with no event.
    # Dispatching it would acknowledge a command no handler could receive.
    events = [name for name in Update.model_fields
              if name != 'update_id' and getattr(update, name) is not None]
    if update.update_id != expected_id or len(events) != 1:
        raise ValueError('missing or ambiguous Telegram event')
    actual = update_kind(update)
    if actual != kind and not (kind == 'ordinary' and actual != 'financial'):
        raise ValueError('unexpected Telegram event kind')
    return update


class ReplayDispatcher(Dispatcher):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._ingress_budget = asyncio.Semaphore(32)

    async def _listen_updates(self, bot, *args, **kwargs):
        async for update in super()._listen_updates(bot, *args, **kwargs):
            # This executes BEFORE yielding to aiogram, hence BEFORE its next offset ACK.
            await self.workflow_data['db'].receive_telegram_update(
                bot.id, update.update_id, update_kind(update), dump_update(update))
            yield update

    async def _process_update(self, bot, update, call_answer=True, **kwargs):
        async with self._ingress_budget:
            return await self._dispatch_durable_update(bot, update, call_answer, **kwargs)

    async def _dispatch_durable_update(self, bot, update, call_answer=True, **kwargs):
        db = self.workflow_data['db']
        kind = update_kind(update)
        await db.receive_telegram_update(bot.id, update.update_id, kind, dump_update(update))
        if not await db.claim_telegram_update(bot.id, update.update_id):
            return True
        outcome = {'failed': False}
        try:
            response = await self.feed_update(bot, update, ingress_outcome=outcome, **kwargs)
            if call_answer and isinstance(response, TelegramMethod):
                await bot(response)
        except BaseException:
            # Cancellation/crash leaves processing durable; recovery uses the same rule.
            await db.finish_telegram_update(bot.id, update.update_id,
                'received' if kind == 'financial' else 'unknown')
            raise
        await db.finish_telegram_update(bot.id, update.update_id,
            'unknown' if outcome['failed'] else 'done')
        return response is not UNHANDLED

    async def recover_pending(self, bot, *, prepared=False, financial_before=None):
        db = self.workflow_data['db']
        if not prepared:
            await db.recover_telegram_updates(bot.id)
        semaphore = asyncio.Semaphore(32)
        tasks = set()
        async def process(update):
            try:
                return await self._process_update(bot, update)
            except Exception as error:
                if update_kind(update) != 'financial':
                    raise
                logger.warning("Повтор события %s отложен (%s)", update.update_id, type(error).__name__)
            finally:
                semaphore.release()
        after_id = -1
        try:
            while True:
                payloads = await db.pending_telegram_updates(
                    bot.id, limit=32, after_id=after_id, financial_before=financial_before,
                )
                if not payloads:
                    break
                for after_id, kind, payload in payloads:
                    try:
                        update = _restore_update(payload, after_id, kind)
                    except (ValueError, RecursionError):
                        if await db.claim_telegram_update(bot.id, after_id):
                            await db.finish_telegram_update(bot.id, after_id, 'unknown')
                            logger.error("Повреждено входящее событие %s", after_id)
                        continue
                    await semaphore.acquire()
                    # Keep completed tasks until checked: no lost recovery exceptions.
                    done = {task for task in tasks if task.done()}
                    for task in done:
                        task.result()
                    tasks.difference_update(done)
                    tasks.add(asyncio.create_task(process(update)))
            if tasks:
                await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _retry_financial(self, bot):
        while True:
            await asyncio.sleep(30)
            try:
                await self.recover_pending(bot, prepared=True, financial_before=time.time() - 30)
            except Exception as error:
                logger.warning("Повтор платежей отложен (%s)", type(error).__name__)

    async def start_polling(self, *bots, **kwargs):
        if len(bots) != 1:
            raise ValueError('Single-writer ingress requires one bot')
        bot = bots[0]
        handle_signals = kwargs.pop('handle_signals', True)
        close_session = kwargs.pop('close_bot_session', True)
        kwargs.setdefault('allowed_updates', self.resolve_used_update_types())
        kwargs.setdefault('handle_as_tasks', True)
        kwargs.setdefault('tasks_concurrency_limit', 32)
        kwargs.setdefault('polling_timeout', 10)
        kwargs.setdefault('backoff_config', DEFAULT_BACKOFF_CONFIG)
        async with self._running_lock:
            self._stop_signal = asyncio.Event()
            self._stopped_signal = asyncio.Event()
            if handle_signals:
                loop = asyncio.get_running_loop()
                for sig in (signal.SIGINT, signal.SIGTERM):
                    with suppress(NotImplementedError):
                        loop.add_signal_handler(sig, self._signal_stop_polling, sig)
            data = {'dispatcher': self, 'bots': bots, **self.workflow_data, **kwargs}
            data.pop('bot', None)
            tasks = []
            await self.emit_startup(bot=bot, **data)
            try:
                await self.workflow_data['db'].recover_telegram_updates(bot.id)
                recovery = asyncio.create_task(self.recover_pending(bot, prepared=True))
                tasks = [asyncio.create_task(self._polling(bot=bot, **data)),
                         asyncio.create_task(self._stop_signal.wait()), recovery,
                         asyncio.create_task(self._retry_financial(bot))]
                waiting = set(tasks)
                while waiting:
                    done, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                    if any(task is not recovery for task in done):
                        break
            finally:
                owned = tasks + list(self._handle_update_tasks)
                for task in owned:
                    task.cancel()
                if owned:
                    await asyncio.gather(*owned, return_exceptions=True)
                try:
                    await self.emit_shutdown(bot=bot, **data)
                finally:
                    if close_session:
                        await bot.session.close()
                    self._stopped_signal.set()
