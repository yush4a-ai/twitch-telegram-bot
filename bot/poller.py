from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Literal

from aiohttp import ClientConnectorError, ClientError
from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramServerError,
    TelegramRetryAfter,
)
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from .chat_listener import ChatListener
from .database import (
    Database,
    PreviewDestinationState,
    ReportDelivery,
    StreamHistoryRecord,
)
from .deep_links import TELEGRAM_BOT_USERNAME, build_track_deep_link
from .logging_utils import mask_chat_id
from .live_post import (
    LivePostContent,
    LivePostMediaStatus,
    LivePostTarget,
    LivePostUpdater,
    LivePostUpdateResult,
)
from .report import build_report_html, format_stream_period
from .report_delivery import validate_report_destination
from .preview_runtime import PreviewObservation, PreviewObserver
from . import stream_thumbnail
from .token_store import TokenStore
from .follow_listener import FollowEventListener
from .twitch import MAX_LOGINS_PER_REQUEST, ClipInfo, StreamInfo, TwitchAuthError, TwitchClient
from .notification_queue import NotificationJob, NotificationQueue
from .category_alerts import CategoryObservation
from .category_alert_store import CategoryAlertStore
from .notification_worker import (
    NotificationOutcome, NotificationRetryAfter, NotificationTerminalError,
)
from .viewer_filter import matches_viewer_filter
from .streamer_post import compose_streamer_post
from .telegram_send_budget import TelegramSendBudget
from .viewer_reminders import ViewerReminderService
from .viewer_history import ViewerHistoryService

logger = logging.getLogger(__name__)


def normalize_telegram_channel_username(username: str | None) -> str | None:
    if not isinstance(username, str):
        return None
    normalized = username.strip().lstrip("@").lower()
    return normalized or None


class TelegramChannelUsernameCache:
    def __init__(self) -> None:
        self._usernames: dict[int, str] = {}

    def update(self, chat_id: int, username: str | None) -> None:
        normalized = normalize_telegram_channel_username(username)
        if normalized is None:
            self._usernames.pop(chat_id, None)
            return
        self._usernames[chat_id] = normalized

    def discard(self, chat_id: int) -> None:
        self._usernames.pop(chat_id, None)

    def get(self, chat_id: int) -> str | None:
        return self._usernames.get(chat_id)

MESSAGE_TEMPLATE = (
    "🔴 <b>{channel_name}</b>\n\n<b>{title}</b>{collab_line}\n\n"
    "🎮 {game_name}\n"
    "👁 Сейчас смотрят: {viewer_count}"
)
# без категории (Twitch иногда отдаёт пустое поле) строку про игру не показываем
MESSAGE_TEMPLATE_NO_GAME = (
    "🔴 <b>{channel_name}</b>\n\n<b>{title}</b>{collab_line}\n\n"
    "👁 Сейчас смотрят: {viewer_count}"
)

# Telegram-канал: без отдельной строки логина стримера — название стрима само
# кликабельно на Twitch, поэтому канал/логин в тексте не дублируется.
CHANNEL_MESSAGE_TEMPLATE = (
    "🔴 Стрим «{title}» уже идёт!{collab_line}\n\n"
    "🎮 <b>Категория:</b> {game_name}\n"
    "👥 Зрителей: {viewer_count}"
)
CHANNEL_MESSAGE_TEMPLATE_NO_GAME = (
    "🔴 Стрим «{title}» уже идёт!{collab_line}\n\n"
    "👥 Зрителей: {viewer_count}"
)

# бюджет на УЖЕ экранированный заголовок в channel-шаблоне: с остальным
# фиксированным текстом (anchor, категория, зрители, ссылка на уведомления)
# даже в худшем случае укладывается в CAPTION_UTF16_LIMIT с большим запасом
_CHANNEL_TITLE_MAX_CODE_UNITS = 200

# В течение этого окна возврат Twitch в live считается продолжением одной логической
# сессии даже при новом stream_id. Это намеренно не связано со сроком жизни live-поста.
RESTART_MERGE_GRACE_SECONDS = 30 * 60

# Telegram live-пост удаляем заметно раньше финализации Twitch-сессии. После удаления
# в БД остаются stream_id, started_at и вся статистика, поэтому reconnect всё ещё можно
# бесшумно присоединить к исходной сессии.
OFFLINE_GRACE_SECONDS = 5 * 60

# сколько хранить сырые данные отчёта (график, ники чатеров) для повторного /report
REPORT_DATA_RETENTION_SECONDS = 24 * 60 * 60

# с какого перерыва между стримами помечаем возвращение канала в эфир — берём неделю,
# чтобы обычные выходные или пара пропущенных дней не считались «долгим отсутствием»
RETURN_AFTER_BREAK_DAYS = 7

# сколько итоговых отчётов формируем за один круг опроса: каждый тянет запросы
# к Twitch и сборку HTML, и без ограничения пачка завершившихся стримов занимала бы
# цикл на минуты — живые посты в это время не обновлялись бы
MAX_REPORTS_PER_CYCLE = 5

# Суммарно не даём Telegram RetryAfter удерживать один poll-цикл дольше этого
# бюджета. После исчерпания работа откладывается до следующего круга, поэтому один
# flood-limited чат не тормозит обновления всех остальных.
TELEGRAM_RETRY_SLEEP_BUDGET_SECONDS = 2.0
MAX_RETRY_AFTER_SECONDS = 30

# маркер неуспешного вызова Telegram: None — валидный результат (например, у edit),
# поэтому нужен отдельный объект-признак
_FAILED = object()


_KEYCAP_DIGITS = {
    "0": "0️⃣", "1": "1️⃣", "2": "2️⃣", "3": "3️⃣", "4": "4️⃣",
    "5": "5️⃣", "6": "6️⃣", "7": "7️⃣", "8": "8️⃣", "9": "9️⃣",
}


def _keycap_number(value: int) -> str:
    return "".join(_KEYCAP_DIGITS[digit] for digit in str(value))


def _truncate_escaped_utf16(raw_text: str, max_code_units: int) -> str:
    """HTML-escapes ``raw_text`` and truncates the *escaped* HTML on a UTF-16
    code-unit boundary (Telegram's own length unit) that never lands inside
    an entity such as ``&amp;``, so the result is both well-formed HTML and
    safely under ``max_code_units`` regardless of how much escaping expands
    the source (a title of only "&" characters expands 5x)."""
    escaped = html.escape(raw_text)
    encoded = escaped.encode("utf-16-le")
    if len(encoded) // 2 <= max_code_units:
        return escaped
    truncated = encoded[: max_code_units * 2].decode("utf-16-le", errors="ignore")
    # an entity ends in ";" — cutting mid-entity would leak a literal "&name"
    # into the caption, so back off to the last safe boundary before one
    last_amp = truncated.rfind("&")
    if last_amp != -1 and ";" not in truncated[last_amp:]:
        truncated = truncated[:last_amp]
    return truncated.rstrip() + "…"


def _load_json_list(raw: str | None) -> list:
    """Разбирает список из JSON, сохранённого в БД. Пустой список вместо исключения:
    повреждённая строка не должна лишать пользователя всего итогового отчёта."""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        logger.warning("Не удалось разобрать сохранённый JSON, пропускаю: %.80s", raw)
        return []
    if not isinstance(data, list):
        return []
    return [tuple(item) if isinstance(item, list) else item for item in data]


def _build_return_note(last_end: float | None) -> str | None:
    """«Первый стрим за N дней», если канал долго не выходил в эфир. None, если
    перерыв обычный или истории по каналу ещё нет."""
    if last_end is None:
        return None
    days = int((time.time() - last_end) // 86400)
    if days < RETURN_AFTER_BREAK_DAYS:
        return None
    return f"👋 Первый стрим за {days} {_plural_days(days)}"


def _plural_days(days: int) -> str:
    if 11 <= days % 100 <= 14:
        return "дней"
    last = days % 10
    if last == 1:
        return "день"
    if 2 <= last <= 4:
        return "дня"
    return "дней"


# короткий подпись-префикс перед ссылкой вроде "tg:", "instagram:", "vk:"
_LINK_LABEL_RE = r"(?:[a-zA-Zа-яА-Я0-9_]{1,15}\s*:\s*)?"
# сама ссылка: полный URL или голый домен с распространённым TLD + необязательный путь
_LINK_BODY_RE = (
    r"(?:https?://\S+"
    r"|(?:[a-zA-Z0-9-]+\.)+(?:com|ru|tv|gg|me|net|org|io|co|app)(?:/\S*)?)"
)
# сам разделитель-эмодзи, ближайший к ссылке — убираем максимум один с каждой стороны
_SIDE_EMOJI_RE = r"[\U0001F534\U0001F7E0\U0001F7E1\U0001F7E2\U0001F535\U0001F7E3⚫⚪]"

_LINK_WITH_ONE_SIDE_EMOJI_RE = re.compile(
    rf"(?:{_SIDE_EMOJI_RE}\s*)?{_LINK_LABEL_RE}{_LINK_BODY_RE}(?:\s*{_SIDE_EMOJI_RE})?",
    re.IGNORECASE,
)


def _strip_links(title: str) -> str:
    """Убирает ссылки (URL, t.me/..., голые домены) вместе с ближайшим одним
    эмодзи-разделителем с каждой стороны, если он есть. Остальной текст, включая
    другие разделители и упоминания без ссылок (коллабы и т.п.), не трогает."""
    cleaned = _LINK_WITH_ONE_SIDE_EMOJI_RE.sub(" ", title)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


_TWITCH_MENTION_RE = re.compile(r"(?<!\w)@([A-Za-z0-9_]{1,25})(?!\w)")


def _split_twitch_mentions(title: str) -> tuple[str, list[str]]:
    """Выносит ``@login`` из заголовка в список Twitch-коллабораторов.

    Адреса электронной почты не совпадают с шаблоном. Повторяющиеся логины
    возвращаются один раз с сохранением исходного порядка.
    """
    mentions: list[str] = []
    seen: set[str] = set()
    for match in _TWITCH_MENTION_RE.finditer(title):
        mention = match.group(1)
        normalized = mention.casefold()
        if normalized not in seen:
            seen.add(normalized)
            mentions.append(mention)

    clean_title = _TWITCH_MENTION_RE.sub(" ", title)
    clean_title = re.sub(r"\s+([,.;:!?])", r"\1", clean_title)
    clean_title = re.sub(r"\s{2,}", " ", clean_title).strip()
    return clean_title, mentions


def _find_collab_mentions(title: str | None, self_login: str, candidates: dict[str, str | None]) -> list[str]:
    """Ищет в заголовке стрима упоминание других отслеживаемых каналов — по логину
    или отображаемому имени (регистронезависимо, с границей слова) — и возвращает их
    логины. candidates — {twitch_login: display_name} всех отслеживаемых каналов,
    кроме самого self_login."""
    if not title:
        return []
    found = []
    for login, display_name in candidates.items():
        if login == self_login:
            continue
        names = {login, display_name} if display_name else {login}
        for name in names:
            if re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", title, re.IGNORECASE):
                found.append(login)
                break
    return found


def _is_within_quiet_hours(start_minute: int, end_minute: int, now: datetime) -> bool:
    """start_minute/end_minute — минуты от полуночи UTC. Если start > end, интервал
    переходит через полночь (например, 23:00-08:00)."""
    current_minute = now.hour * 60 + now.minute
    if start_minute <= end_minute:
        return start_minute <= current_minute < end_minute
    return current_minute >= start_minute or current_minute < end_minute


def _format_offset(seconds: int) -> str:
    hours, remainder = divmod(max(0, seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


# во сколько раз зрителей должно резко прибыть и так же резко убыть на соседнем
# замере, чтобы точку сочли подозрительным всплеском (накруткой), а не органическим
# ростом — органический рост/спад аудитории за минуту почти никогда не выглядит так
SPIKE_RATIO_THRESHOLD = 1.6
# ниже этого числа зрителей всплеск не рассматриваем — на маленьких каналах
# обычные колебания легко дают такое же процентное отклонение
SPIKE_MIN_VIEWERS = 200


def _detect_viewer_spikes(
    samples: list[tuple[float, int, str, str]]
) -> tuple[list[tuple[float, int, str, str]], list[tuple[float, int]]]:
    """Находит одиночные "шипы" на графике зрителей — резкий скачок вверх, тут же
    сменяющийся таким же резким спадом на следующем замере. Возвращает (samples без
    точек-шипов, [(offset_ts, viewer_count), ...] отмеченных точек) — очищенные
    samples используются для честного пересчёта пика/среднего, отмеченные точки
    показываются в отчёте как вероятная накрутка."""
    if len(samples) < 3:
        return samples, []

    spikes: list[tuple[float, int]] = []
    spike_indices: set[int] = set()

    for i in range(1, len(samples) - 1):
        prev_count = samples[i - 1][1]
        curr_count = samples[i][1]
        next_count = samples[i + 1][1]

        if curr_count < SPIKE_MIN_VIEWERS:
            continue

        rose_sharply = prev_count > 0 and curr_count / prev_count >= SPIKE_RATIO_THRESHOLD
        fell_sharply = next_count > 0 and curr_count / next_count >= SPIKE_RATIO_THRESHOLD

        if rose_sharply and fell_sharply:
            spike_indices.add(i)
            spikes.append((samples[i][0], curr_count))

    if not spike_indices:
        return samples, []

    cleaned = [s for idx, s in enumerate(samples) if idx not in spike_indices]
    return cleaned, spikes


def _build_vod_chapters(samples: list[tuple[float, int, str, str]], start_ts: float) -> list[dict]:
    """Таймкоды ключевых моментов для VOD-архива — смена игры и пик зрителей,
    построены на основе тех же поминутных замеров, что и график в HTML-отчёте
    (не требует дополнительных запросов к Twitch)."""
    chapters: list[dict] = []
    last_game: str | None = None
    peak_viewer_count = -1
    peak_offset = 0

    for sampled_at, viewer_count, _title, game_name in samples:
        offset = max(0, int(sampled_at - start_ts))
        if last_game is None:
            chapters.append({"offset": offset, "label": f"Начало: {game_name}"})
        elif game_name != last_game:
            chapters.append({"offset": offset, "label": f"Смена игры → {game_name}"})
        last_game = game_name

        if viewer_count > peak_viewer_count:
            peak_viewer_count = viewer_count
            peak_offset = offset

    if peak_viewer_count >= 0:
        chapters.append({"offset": peak_offset, "label": f"Пик зрителей: {peak_viewer_count}"})

    chapters.sort(key=lambda c: c["offset"])
    return chapters


# Telegram отвечает Forbidden, когда доставка невозможна в принципе: пользователь
# заблокировал бота, аккаунт деактивирован, чат удалён или бот исключён из группы.
# Такие подписки выключаются, чтобы не пробовать снова каждый цикл. Ошибки прав
# (CHAT_WRITE_FORBIDDEN и подобные) сюда не входят: их владелец может исправить.
_UNREACHABLE_CHAT_MARKERS = (
    "bot was blocked by the user",
    "user is deactivated",
    "chat not found",
    "bot was kicked",
    "bot is not a member",
    "peer_id_invalid",
    "bot was blocked",
)


def _chat_is_unreachable(error: BaseException) -> bool:
    text = str(error).casefold()
    return any(marker in text for marker in _UNREACHABLE_CHAT_MARKERS)


class _ReportMetadata:
    """Shared public Twitch results for one pass over pending reports."""

    def __init__(self, twitch):
        self.twitch = twitch
        self.ids: dict[str, str | None] = {}
        self.vods: dict[tuple[str, str], str | None] = {}
        self.clips: dict[tuple[str, str, str], list[ClipInfo]] = {}
        self.until = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def user_id(self, login: str) -> str | None:
        if login not in self.ids:
            self.ids[login] = await self.twitch.get_user_id(login)
        return self.ids[login]


class StreamPoller:
    def __init__(
        self,
        bot: Bot,
        db: Database,
        twitch: TwitchClient,
        interval_seconds: int,
        token_store: TokenStore | None = None,
        chat_listener: ChatListener | None = None,
        follow_listener: FollowEventListener | None = None,
        owner_chat_id: int | None = None,
        live_post_updater: LivePostUpdater | None = None,
        preview_observer: PreviewObserver | None = None,
        telegram_channel_username_cache: TelegramChannelUsernameCache | None = None,
        notification_queue_enabled: bool = False,
        notification_digest_enabled: bool = False,
        notification_digest_window_seconds: int = 300,
        notification_digest_max_lines: int = 5,
        viewer_filters_enabled: bool = False,
        bot_username: str = TELEGRAM_BOT_USERNAME,
        telegram_send_budget: TelegramSendBudget | None = None,
        reminder_clock=time.time,
    ) -> None:
        self._bot = bot
        self._db = db
        self._twitch = twitch
        self._interval = interval_seconds
        self._category_alert_store = (
            CategoryAlertStore(db, poll_interval=interval_seconds)
            if isinstance(interval_seconds, (int, float)) and interval_seconds > 0 else None
        )
        self._token_store = token_store
        self._chat_listener = chat_listener
        self._follow_listener = follow_listener
        self._owner_chat_id = owner_chat_id
        self._stop_event = asyncio.Event()
        self._created_at = time.time()
        self._running = False
        self._last_twitch_success: float | None = None
        self._unobserved_logins = 0
        self._photo_retry: dict[tuple[int, str], float] = {}
        self._send_retry: dict[int, float] = {}
        self._last_cycle_started_at: float | None = None
        self._last_successful_cycle_at: float | None = None
        self._last_cycle_duration_seconds: float | None = None
        self._last_cycle_error: str | None = None
        self._last_logged_cycle_error: str | None = None
        self._telegram_retry_sleep_budget = TELEGRAM_RETRY_SLEEP_BUDGET_SECONDS
        self._thumbnail_refresh: dict[str, dict[int, tuple[str, float]]] = {}
        self._live_post_updater = live_post_updater or LivePostUpdater(bot, db)
        self._preview_observer = preview_observer
        self._telegram_channel_username_cache = (
            telegram_channel_username_cache or TelegramChannelUsernameCache()
        )
        self._notification_queue_enabled = notification_queue_enabled
        self._notification_digest_enabled = notification_digest_enabled
        self._notification_digest_window = max(30, int(notification_digest_window_seconds))
        self._notification_digest_max_lines = max(1, int(notification_digest_max_lines))
        self._viewer_filters_enabled = viewer_filters_enabled
        self._bot_username = bot_username
        self._telegram_send_budget = telegram_send_budget
        self._viewer_reminders = ViewerReminderService(db)
        self._viewer_history = ViewerHistoryService(db)
        self._reminder_clock = reminder_clock
        self._paused_media_cleanup_task: asyncio.Task | None = None
        # ссылки на фоновые задачи уведомлений о рейдах: без них задача может быть
        # собрана сборщиком мусора прямо во время отправки, а её исключение — потеряно
        self._background_tasks: set[asyncio.Task] = set()

    def stop(self) -> None:
        self._stop_event.set()

    def set_preview_observer(self, observer: PreviewObserver | None) -> None:
        self._preview_observer = observer

    def set_telegram_channel_username_cache(
        self, cache: TelegramChannelUsernameCache
    ) -> None:
        self._telegram_channel_username_cache = cache

    async def _viewer_allows_private_alert(
        self, chat_id: int, login: str, title: str | None,
        game_name: str | None,
    ) -> bool:
        if not self._viewer_filters_enabled or chat_id <= 0:
            return True
        rule = await self._db.get_effective_viewer_filter(chat_id, login)
        return rule is None or matches_viewer_filter(rule, game_name, title)

    def health_snapshot(self, now: float | None = None) -> dict[str, object]:
        snapshot_at = time.time() if now is None else now
        error = getattr(self._live_post_updater, "last_telegram_error", None)
        snapshot = {
            "last_telegram_error": error[1] if isinstance(error, tuple) else None,
            "last_telegram_error_age_seconds": (
                max(0.0, snapshot_at - error[0]) if isinstance(error, tuple) else None
            ),
            "running": self._running,
            "unobserved_logins": self._unobserved_logins,
            "last_twitch_success_age_seconds": (
                max(0.0, snapshot_at - self._last_twitch_success)
                if self._last_twitch_success is not None else None
            ),
            "last_cycle_started_at": self._last_cycle_started_at,
            "last_successful_cycle_at": self._last_successful_cycle_at,
            "last_successful_cycle_age_seconds": (
                max(0.0, snapshot_at - self._last_successful_cycle_at)
                if self._last_successful_cycle_at is not None
                else None
            ),
            "last_cycle_duration_seconds": self._last_cycle_duration_seconds,
            "last_cycle_error": self._last_cycle_error,
            "active_chat_listeners": (
                self._chat_listener.active_count if self._chat_listener is not None else 0
            ),
            "background_tasks": len(self._background_tasks),
            "stopping": self._stop_event.is_set(),
            "uptime_seconds": max(0.0, snapshot_at - self._created_at),
            "stale_after_seconds": self._interval * 3,
        }
        observer = self._preview_observer
        if observer is not None and hasattr(observer, "health_snapshot"):
            try:
                snapshot["preview"] = observer.health_snapshot()
            except Exception as error:
                snapshot["preview"] = {
                    "enabled": False,
                    "manager_running": False,
                    "disabled_reason": "health_error",
                    "last_error": type(error).__name__,
                }
        return snapshot

    async def shutdown(self) -> None:
        """Гасит всё, что поллер запустил в фоне, до закрытия общей HTTP-сессии.

        Без этого веб-сокеты чата и незавершённые уведомления о рейдах обрывались бы
        уже закрытой сессией — в логах остановки появлялся мусор, а последнее
        уведомление могло не уйти."""
        if self._chat_listener is not None:
            self._chat_listener.set_raid_callback(None)
        tasks = list(self._background_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._chat_listener is not None:
            await self._chat_listener.stop_all()

    async def _tg_call(
        self,
        coro_factory,
        description: str,
        *,
        retries: int = 1,
        permanent_failure_is_success: bool = False,
        unavailable_chat_id: int | None = None,
        raise_on_uncertain_send: bool = False,
    ):
        """Единая точка вызова Telegram API из поллера.

        Главное — TelegramRetryAfter (429): раньше он не ловился нигде и всплывал
        в общий обработчик цикла, обрывая опрос на середине, из-за чего часть чатов
        в этом круге вообще не получала ни поста, ни отчёта. Возвращает _FAILED,
        если отправить не удалось."""
        for attempt in range(retries + 1):
            try:
                return await coro_factory()
            except TelegramRetryAfter as e:
                if attempt >= retries:
                    logger.warning("%s: лимит Telegram, пропускаю до следующего цикла", description)
                    return _FAILED
                delay = min(e.retry_after, MAX_RETRY_AFTER_SECONDS)
                if delay > self._telegram_retry_sleep_budget:
                    logger.info(
                        "%s: лимит Telegram (%sс), откладываю до следующего цикла",
                        description,
                        e.retry_after,
                    )
                    return _FAILED
                self._telegram_retry_sleep_budget -= delay
                logger.info("%s: лимит Telegram, жду %sс", description, delay)
                await asyncio.sleep(delay)
            except (TelegramForbiddenError, TelegramBadRequest) as e:
                if unavailable_chat_id is not None and _chat_is_unreachable(e):
                    await self._suppress_unreachable_chat(unavailable_chat_id)
                else:
                    logger.warning("%s: %s", description, e)
                # Для удаления «нет такого сообщения» и «бот больше не участник»
                # означают, что локальную ссылку на пост всё равно можно забыть.
                return None if permanent_failure_is_success else _FAILED
            except (TelegramNetworkError, TelegramServerError, TimeoutError) as e:
                if isinstance(self._live_post_updater, LivePostUpdater):
                    self._live_post_updater.record_telegram_error(e)
                if raise_on_uncertain_send and not isinstance(e.__cause__, ClientConnectorError):
                    raise
                logger.warning("%s: сеть недоступна (%s)", description, e)
                return _FAILED
            except Exception:
                if raise_on_uncertain_send:
                    raise
                logger.exception("%s: неожиданная ошибка", description)
                return _FAILED
        return _FAILED

    async def _suppress_unreachable_chat(self, chat_id: int) -> None:
        """Выключает подписки чата, который бот больше не может достать.

        Пишет ровно одну строку в журнал: раньше такой чат давал предупреждение
        каждый цикл, пока владелец не заметит.
        """
        disabled = await self._db.disable_notifications_for_chat(chat_id)
        logger.warning(
            "Чат %s недоступен для бота: уведомления отключены (%s подписок)",
            mask_chat_id(chat_id),
            disabled,
        )

    async def run(self) -> None:
        logger.info("Поллер запущен, интервал %s сек", self._interval)
        if self._chat_listener is not None:
            self._chat_listener.set_raid_callback(self._on_raid_detected)
        await self._resume_chat_listeners()
        self._running = True
        try:
            while not self._stop_event.is_set():
                started_at = time.time()
                self._telegram_retry_sleep_budget = TELEGRAM_RETRY_SLEEP_BUDGET_SECONDS
                self._last_cycle_started_at = started_at
                try:
                    await self._check_once()
                except Exception as e:
                    error_signature = f"{type(e).__name__}: {e}"
                    # Одинаковый outage не должен печатать traceback каждый poll.
                    # Повторно логируем только изменившуюся проблему; health при этом
                    # продолжает показывать деградацию на каждом запросе владельца.
                    if error_signature != self._last_logged_cycle_error:
                        logger.exception("Ошибка в цикле опроса Twitch")
                    self._last_logged_cycle_error = error_signature
                    # В health отдаём только класс исключения: произвольный текст
                    # внешней ошибки теоретически может содержать credential/URL.
                    self._last_cycle_error = type(e).__name__
                else:
                    if self._last_logged_cycle_error is not None:
                        logger.info("Цикл опроса Twitch восстановился")
                    self._last_logged_cycle_error = None
                    self._last_successful_cycle_at = time.time()
                    self._last_cycle_error = None
                finally:
                    self._last_cycle_duration_seconds = time.time() - started_at

                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval)
                except asyncio.TimeoutError:
                    pass
        finally:
            self._running = False

    async def _resume_chat_listeners(self) -> None:
        """Сбор чат-активности и уникальных ников — это in-memory состояние, которое
        полностью теряется при падении/перезапуске процесса. Для стримов, уже шедших
        на момент запуска (is_live=1 в БД), нужно явно перезапустить слушателя —
        иначе бот решит, что сбор для них уже идёт (тот же stream_id), и пропустит
        его до самого конца стрима."""
        if self._chat_listener is None:
            return
        live_logins = await self._db.all_distinct_live_logins()
        for login in live_logins:
            self._chat_listener.start(login)
        if live_logins:
            logger.info(
                "Возобновлён сбор чат-активности для %s уже идущих стримов: %s",
                len(live_logins), ", ".join(live_logins),
            )

    async def _check_channel_bans(self) -> None:
        """Раз в цикл проверяет каналы, отслеживаемые из личного чата владельца бота,
        на бан/саспенд/удаление аккаунта на Twitch — шлёт алерт при переходе
        существовал → не существует. Одним батч-запросом на все логины разом,
        чтобы не создавать лишней нагрузки на Twitch API."""
        if self._owner_chat_id is None:
            return
        logins = await self._db.list_channels(self._owner_chat_id)
        if not logins:
            return

        try:
            existing = await self._twitch.get_existing_logins(logins)
        except Exception:
            logger.exception("Не удалось проверить существование каналов на Twitch")
            return

        for login in logins:
            exists_now = login in existing
            existed_before = await self._db.get_existence_status(login)
            if existed_before and not exists_now:
                await self._notify_channel_banned(login)
            await self._db.set_existence_status(login, exists_now)

    async def _notify_channel_banned(self, login: str) -> None:
        text = (
            f"🚨 Канал <b>{html.escape(login)}</b> больше не существует на Twitch. "
            "Возможно, аккаунт забанен, приостановлен или удалён."
        )
        await self._tg_call(
            lambda: self._bot.send_message(self._owner_chat_id, text),
            f"Алерт о бане канала {login}",
        )

    async def _check_once(self) -> None:
        # Стадии независимы по внешним сервисам: outage Twitch не должен блокировать
        # доставку уже сохранённого Telegram outbox, удаление постов и retention.
        # Ошибки собираем и поднимаем после всех шагов, чтобы health всё равно показал
        # деградацию цикла, но полезная работа остальных стадий не пропала.
        failures: list[tuple[str, Exception]] = []
        steps = (
            # Если процесс остановился сразу после успешной финализации, но до очистки
            # tracked state, сначала завершаем идемпотентную локальную уборку.
            ("recovery завершённых сессий", self._db.recover_finished_sessions),
            ("опрос Twitch-стримов", self._check_streams),
            ("доставка итоговых отчётов", self._send_pending_stats),
            ("удаление offline-постов", self._cleanup_offline_posts),
            ("проверка банов", self._check_channel_bans),
            ("проверка переименований", self._check_channel_renames),
            ("завершение тихих часов", self._check_quiet_hours_end),
            (
                "retention cleanup",
                lambda: self._db.purge_old_report_data(
                    time.time() - REPORT_DATA_RETENTION_SECONDS
                ),
            ),
            ("viewer history cleanup", lambda: self._viewer_history.purge_expired(
                now=time.time(),
            )),
        )
        for name, operation in steps:
            try:
                await operation()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                failures.append((name, e))
        if failures:
            summary = "; ".join(
                f"{name}: {type(error).__name__}" for name, error in failures
            )
            raise RuntimeError(f"Сбой стадий poll-цикла: {summary}") from failures[0][1]

    async def _check_quiet_hours_end(self) -> None:
        """Раз в цикл проверяет каждый чат с настроенными тихими часами: если сейчас
        тихие часы уже закончились и накопились отложенные отчёты — присылает сводку
        «кто стримил, пока тебя не было» с кнопками показать/не показывать подробности.
        Сводка отправляется один раз (флаг quiet_hours_digest_sent) — не спамит каждый
        цикл, пока пользователь не ответит на кнопки под уже отправленной сводкой."""
        now = datetime.now(timezone.utc)
        quiet_chat_ids = set(await self._db.all_quiet_hours_chat_ids())
        deferred_chat_ids = set(await self._db.all_deferred_recipient_chat_ids())
        for chat_id in sorted(quiet_chat_ids | deferred_chat_ids):
            await self._reconcile_deferred_recipient(chat_id)
            if not await self._db.has_deferred_reports(chat_id):
                continue
            quiet_hours = await self._db.get_quiet_hours(chat_id)
            if quiet_hours is not None:
                start_minute, end_minute, _utc_offset, notify_after_enabled = quiet_hours
            else:
                start_minute = end_minute = 0
                notify_after_enabled = True
            if quiet_hours is not None and _is_within_quiet_hours(
                start_minute, end_minute, now
            ):
                # снова вошли в тихие часы — сбрасываем флаг, чтобы следующая сводка
                # (по итогам этого захода) снова могла быть отправлена один раз
                await self._db.clear_quiet_hours_digest_sent(chat_id)
                continue
            if not await self._db.has_deferred_reports(chat_id):
                continue
            if await self._db.is_quiet_hours_digest_sent(chat_id):
                continue
            if not notify_after_enabled:
                # пользователь отключил сводку — просто отбрасываем накопленные записи
                await self._db.get_and_clear_deferred_reports(chat_id)
                continue
            if await self._send_quiet_hours_digest(chat_id):
                await self._db.mark_quiet_hours_digest_sent(chat_id)

    async def _reconcile_deferred_recipient(self, chat_id: int) -> None:
        """Не даёт старому получателю увидеть отчёт после перепривязки маршрута."""
        entries = await self._db.peek_deferred_reports(chat_id)
        for source_chat_id, login, stream_id, ended_at in entries:
            if not await self._automatic_report_enabled(source_chat_id, login):
                await self._db.delete_deferred_report(
                    chat_id, source_chat_id, login, stream_id
                )
                continue
            current_recipient = await self._db.resolve_post_recipient(source_chat_id, login)
            if current_recipient == chat_id:
                continue
            if current_recipient is None:
                await self._db.delete_deferred_report(
                    chat_id, source_chat_id, login, stream_id
                )
                logger.info(
                    "Отложенный отчёт %s не отправлен: для источника %s больше нет получателя",
                    login,
                    mask_chat_id(source_chat_id),
                )
                continue
            await self._db.relocate_deferred_report(
                chat_id,
                current_recipient,
                source_chat_id,
                login,
                stream_id,
                ended_at,
            )
            logger.info(
                "Отложенный отчёт %s перенаправлен из %s в %s",
                login,
                mask_chat_id(chat_id),
                mask_chat_id(current_recipient),
            )

    async def _send_quiet_hours_digest(self, chat_id: int) -> bool:
        """Отложенные записи намеренно НЕ удаляются здесь — они остаются в БД до тех
        пор, пока пользователь не нажмёт «Показать»/«Не нужно» под сводкой (переживает
        рестарт бота между отправкой сводки и ответом на неё)."""
        entries = await self._db.peek_deferred_reports(chat_id)
        if not entries:
            return False
        if not await validate_report_destination(
            self._db,
            chat_id,
            source_chat_id=None,
            operation="Сводка отложенных отчётов",
        ):
            # Deferred-очередь хранит только указатели на уже сохранённую историю.
            # Убираем недопустимый destination, чтобы не ретраить группу бесконечно.
            await self._db.get_and_clear_deferred_reports(chat_id)
            return False
        logins = sorted({login for _source_chat_id, login, _stream_id, _ended_at in entries})
        lines = "\n".join(f"• {html.escape(login)}" for login in logins)
        text = (
            "🌙 Пока тихие часы были включены, стримили:\n"
            f"{lines}\n\n"
            "Показать подробные отчёты по этим стримам?"
        )
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Показать", callback_data=f"quietdigest:show:{chat_id}"),
                    InlineKeyboardButton(text="Не нужно", callback_data=f"quietdigest:skip:{chat_id}"),
                ]
            ]
        )
        sent = await self._tg_call(
            lambda: self._bot.send_message(chat_id, text, reply_markup=keyboard),
            f"Сводка тихих часов в {mask_chat_id(chat_id)}",
            permanent_failure_is_success=True,
        )
        if sent is None:
            # Блокировка бота/удалённый чат не исправятся повтором каждую минуту.
            # Подробности уже сохранены в stream_history и останутся доступны через
            # /report после восстановления доступа.
            await self._db.get_and_clear_deferred_reports(chat_id)
            logger.warning(
                "Отложенные отчёты для %s сняты с автоотправки после permanent "
                "Telegram error; история сохранена",
                mask_chat_id(chat_id),
            )
            return False
        return sent is not _FAILED

    async def _check_channel_renames(self) -> None:
        """Раз в цикл сверяет отображаемое имя (display_name) отслеживаемых каналов
        с последним известным — Twitch позволяет менять регистр/написание ника, и молча
        отслеживать логин недостаточно, если стример переименовался полностью. Уведомляет
        все чаты, которые следят за этим каналом."""
        logins = await self._db.all_distinct_logins()
        if not logins:
            return

        try:
            display_names = await self._twitch.get_display_names(logins)
        except Exception:
            logger.exception("Не удалось проверить отображаемые имена каналов")
            return

        for login, display_name in display_names.items():
            previous = await self._db.get_display_name(login)
            if previous is not None and previous != display_name:
                await self._notify_channel_renamed(login, previous, display_name)
            await self._db.set_display_name(login, display_name)

    async def _notify_channel_renamed(self, login: str, old_name: str, new_name: str) -> None:
        text = (
            f"✏️ Канал <b>{html.escape(login)}</b> сменил отображаемое имя: "
            f"«{html.escape(old_name)}» → «{html.escape(new_name)}»."
        )
        for chat_id in await self._db.chats_for_login(login):
            if await self._private_alert_blocked(chat_id, login):
                continue

            async def send_rename(recipient: int = chat_id):
                if await self._private_alert_blocked(recipient, login):
                    return None
                return await self._bot.send_message(recipient, text)

            await self._tg_call(
                send_rename,
                f"Алерт о переименовании канала в {mask_chat_id(chat_id)}",
            )

    def _on_raid_detected(self, login: str, raider_name: str, viewer_count: int) -> None:
        """Синхронный callback из ChatListener (вызывается прямо из парсинга IRC-строки) —
        оборачиваем в задачу, чтобы не блокировать чтение сокета отправкой в Telegram."""
        task = asyncio.create_task(self._notify_raid(login, raider_name, viewer_count))
        # ссылку нужно держать: задачи без ссылок сборщик мусора вправе убить
        # прямо посреди отправки, а их исключения иначе нигде не всплывают
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        task.add_done_callback(self._log_task_error)

    @staticmethod
    def _log_task_error(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error("Фоновая задача завершилась ошибкой: %s", error, exc_info=error)

    async def _notify_raid(self, login: str, raider_name: str, viewer_count: int) -> None:
        text = (
            f"⚡ Канал <b>{html.escape(login)}</b> рейдят! "
            f"<b>{html.escape(raider_name)}</b> привёл {viewer_count} зрителей."
        )
        for chat_id in await self._db.chats_for_login(login):
            if not await self._db.get_raid_detection_enabled(chat_id, login):
                continue
            if await self._private_alert_blocked(chat_id, login):
                continue

            async def send_raid(recipient: int = chat_id):
                if not await self._db.get_raid_detection_enabled(recipient, login):
                    return None
                if await self._private_alert_blocked(recipient, login):
                    return None
                return await self._bot.send_message(recipient, text)

            await self._tg_call(
                send_raid,
                f"Уведомление о рейде в {mask_chat_id(chat_id)}",
            )

    async def _detect_collab(self, chat_id: int, login: str, title: str | None) -> list[str]:
        """Если в финальном заголовке стрима упоминается логин или отображаемое имя
        другого канала, отслеживаемого этим же чатом — считаем стрим коллабом с ним.
        Кандидаты берём только среди каналов chat_id, а не глобально по всем чатам
        бота — иначе один чат мог бы увидеть в своём отчёте канал, который отслеживает
        только другой, никак не связанный с ним чат. display_name берём из кэша,
        который уже поддерживает _check_channel_renames, чтобы не делать лишний
        запрос к Twitch API."""
        if not title:
            return []
        other_logins = [l for l in await self._db.list_channels(chat_id) if l != login]
        if not other_logins:
            return []
        # одна выборка имён вместо запроса на каждый логин
        display_names = await self._db.get_display_names_map()
        candidates = {other: display_names.get(other) for other in other_logins}
        return _find_collab_mentions(title, login, candidates)

    async def _check_streams(self) -> None:
        pending_samples: dict[str, tuple[StreamInfo, float, dict[str, list[int]]]] = {}
        try:
            await self._check_streams_cycle(pending_samples)
        except BaseException:
            # Если следующий чат упал после записи счётчиков предыдущих чатов,
            # сохраняем их samples до передачи ошибки основному циклу.
            try:
                await self._flush_sample_batches(pending_samples)
            except Exception:
                logger.exception("Не удалось сохранить накопленные stream samples после ошибки poll")
            raise

    async def _flush_sample_batches(
        self, pending_samples: dict[str, tuple[StreamInfo, float, dict[str, list[int]]]]
    ) -> None:
        for login, (stream, sampled_at, by_logical_stream) in list(pending_samples.items()):
            for logical_stream_id, sampled_chats in list(by_logical_stream.items()):
                await self._db.record_stream_observation(
                    login, logical_stream_id, sampled_at, stream.viewer_count,
                    stream.title or "(без названия)", stream.game_name or "н/д",
                    sampled_chats,
                )
                if (
                    self._category_alert_store is not None
                    and stream.broadcaster_id
                    and getattr(stream, "game_id", None)
                ):
                    try:
                        await self._category_alert_store.observe(CategoryObservation(
                            broadcaster_id=stream.broadcaster_id,
                            logical_stream_id=logical_stream_id,
                            category_id=stream.game_id,
                            category_name=stream.game_name,
                            observed_at=sampled_at,
                            is_live=True,
                        ))
                    except Exception as error:
                        logger.warning(
                            "Category observation skipped after stored stream sample: %s",
                            type(error).__name__,
                        )
                del by_logical_stream[logical_stream_id]
            del pending_samples[login]

    async def _check_streams_cycle(
        self, pending_samples: dict[str, tuple[StreamInfo, float, dict[str, list[int]]]]
    ) -> None:
        # три запроса на весь круг вместо нескольких на каждую пару «канал × чат»
        chats_by_login, states = await self._db.snapshot_tracked_state()
        media_candidates = await self._db.list_private_media_cleanup_candidates()
        paused_media = [
            candidate for candidate in media_candidates
            if (
                candidate[0] not in chats_by_login.get(candidate[1], ())
                or not states.get((candidate[0], candidate[1]), (False,) * 10)[9]
            )
        ]
        logins = list(dict.fromkeys([
            *chats_by_login,
            *(login for _chat_id, login, _stream_id, _message_id in paused_media),
        ]))
        if not logins:
            self._unobserved_logins = 0
            self._last_twitch_success = time.time()
            self._publish_preview_observations(())
            return
        queued_starts = (
            await self._db.snapshot_queued_live_starts()
            if self._notification_queue_enabled else set()
        )
        if self._notification_queue_enabled and self._notification_digest_enabled:
            queued_starts.update(await self._db.digest_starts())
        telegram_channel_ids = await self._db.telegram_channel_ids()
        last_stream_ends = await self._db.snapshot_last_stream_ends()
        live_streams = {}
        unknown = set()
        first_failure = None
        for offset in range(0, len(logins), MAX_LOGINS_PER_REQUEST):
            chunk = logins[offset:offset + MAX_LOGINS_PER_REQUEST]
            try:
                live_streams.update(await self._twitch.get_live_streams(chunk))
            except (ClientError, TimeoutError, ValueError, RuntimeError) as error:
                unknown.update(chunk)
                first_failure = first_failure or error
        now = time.time()
        self._unobserved_logins = len(unknown)
        if first_failure is not None:
            logins = [login for login in logins if login not in unknown]
            if not logins:
                raise first_failure
            paused_media = [row for row in paused_media if row[1] not in unknown]
        else:
            self._last_twitch_success = now
        self._send_retry = {chat: at for chat, at in self._send_retry.items() if at > now}
        self._photo_retry = {key: deadline for key, deadline in self._photo_retry.items()
                             if deadline > now}
        follower_snapshot_cache: dict[str, int | None] = {}

        for login in logins:
            chat_ids = chats_by_login.get(login, ())
            stream = live_streams.get(login)
            previous_refreshes = self._thumbnail_refresh.get(login, {})
            thumbnail_refreshes = {
                chat_id: previous_refreshes[chat_id]
                for chat_id in chat_ids if chat_id in previous_refreshes
            }
            if stream is None:
                thumbnail_url = None
            else:
                refresh_bucket = int(now // stream_thumbnail.REFRESH_SECONDS)
                thumbnail_url = stream_thumbnail.build_url(
                    stream.thumbnail_url, refresh_bucket
                )
            category_offline_observed = False
            sampled_chat_ids: dict[str, list[int]] = {}
            update_requests: list[tuple[int, str, str, int, str | None]] = []
            if stream is not None:
                pending_samples[login] = (stream, now, sampled_chat_ids)
            for chat_id in chat_ids:
                include_track_link = chat_id in telegram_channel_ids
                thumbnail_destination = chat_id > 0 or include_track_link
                (
                    was_live,
                    last_stream_id,
                    last_message_id,
                    last_message_kind,
                    last_title,
                    offline_since,
                    _stream_started_at,
                    _last_seen_live_at,
                    _peak_viewers,
                    notify_enabled,
                    followers_at_start,
                    stats_sent,
                    last_broadcaster_id,
                ) = states[(chat_id, login)]

                if stream is not None:
                    refreshed_stream, refresh_at = thumbnail_refreshes.get(chat_id, (None, 0.0))
                    thumbnail_refresh_due = bool(thumbnail_url) and (
                        refreshed_stream != stream.stream_id or now >= refresh_at
                    )
                    photo_result = None
                    # После падения процесс мог не успеть зафиксировать offline. Если
                    # Twitch уже выдал новый id за пределами reconnect-window, сначала
                    # переводим старую logical session в финализацию. Иначе новый id
                    # перезапишет tracked state до создания history/outbox старой.
                    last_seen_delta = (
                        now - _last_seen_live_at
                        if _last_seen_live_at is not None
                        else None
                    )
                    stale_restart_session = (
                        was_live
                        and last_stream_id is not None
                        and last_stream_id != stream.stream_id
                        and not (
                            last_seen_delta is not None
                            and 0 <= last_seen_delta < RESTART_MERGE_GRACE_SECONDS
                        )
                    )
                    if stale_restart_session:
                        # Валидный старый timestamp позволяет финализировать сразу.
                        # При отсутствующем/future timestamp начинаем обычное 30-минутное
                        # ожидание от now: это задержит новый пост, но не потеряет старую
                        # сессию и не примет clock anomaly за reconnect.
                        recovered_offline_since = (
                            _last_seen_live_at
                            if last_seen_delta is not None and last_seen_delta >= 0
                            else now
                        )
                        await self._db.set_live_state(
                            chat_id,
                            login,
                            False,
                            last_stream_id,
                            last_message_id,
                            last_title,
                            offline_since=recovered_offline_since,
                            stream_started_at=_stream_started_at,
                            peak_viewers=_peak_viewers,
                            message_kind=last_message_kind,
                            **({"preserve_live_message": True}
                               if self._notification_queue_enabled and last_message_id is None else {}),
                        )
                        continue

                    # Возврат произошёл уже после окна reconnect, но прежняя сессия ещё
                    # ждёт финального отчёта в этом цикле. Не перезаписываем её новым
                    # stream_id: _send_pending_stats() завершит старую, а следующий poll
                    # опубликует новый эфир обычным уведомлением.
                    if (
                        not was_live
                        and not stats_sent
                        and last_stream_id is not None
                        and offline_since is not None
                        and now - offline_since >= RESTART_MERGE_GRACE_SECONDS
                    ):
                        continue

                    title = stream.title or "(без названия)"
                    same_stream = was_live and last_stream_id == stream.stream_id
                    # Возврат после offline — отдельное состояние от наличия Telegram-
                    # поста. Даже если пост уже удалён через 5 минут и Twitch выдал новый
                    # stream_id, до финальных 30 минут продолжаем прежнюю сессию.
                    reconnect = (
                        not was_live
                        and not stats_sent
                        and last_stream_id is not None
                        and offline_since is not None
                        and now - offline_since < RESTART_MERGE_GRACE_SECONDS
                    )
                    # Процесс мог упасть до того, как успел увидеть offline. Если
                    # Twitch уже выдал новый id, но последний live-poll был внутри
                    # reconnect window, это продолжение прежней logical session.
                    restart_reconnect = (
                        was_live
                        and last_stream_id is not None
                        and last_stream_id != stream.stream_id
                        and last_seen_delta is not None
                        and 0 <= last_seen_delta < RESTART_MERGE_GRACE_SECONDS
                    )
                    reconnect = reconnect or restart_reconnect
                    continuing_session = same_stream or reconnect
                    effective_stream_id = last_stream_id if reconnect else stream.stream_id
                    photo_allowed = (chat_id, login) not in self._photo_retry
                    # живой пост о старте стрима всегда публикуется в исходный чат —
                    # привязка к личке (post_recipient) влияет только на финальный отчёт

                    if self._chat_listener is not None and (
                        not continuing_session or not self._chat_listener.is_running(login)
                    ):
                        self._chat_listener.start(login)

                    game_name = stream.game_name or None
                    photo_fallback_due = bool(
                        thumbnail_destination and last_message_id is not None
                        and thumbnail_url is not None
                        and await self._photo_fallback_due(chat_id, login)
                    )
                    # прошлый стрим ещё не попал в историю (она пишется при завершении),
                    # поэтому пометку можно пересчитывать на каждой итерации — она
                    # остаётся стабильной до конца текущего эфира
                    return_note = _build_return_note(last_stream_ends.get((chat_id, login)))
                    queue_go_live = False
                    queue_waiting = False

                    if not notify_enabled:
                        # уведомления выключены для этого канала в этом чате — статистика
                        # всё равно собирается, но пост не публикуется и не редактируется.
                        # Уже опубликованный post сохраняем для resume/offline cleanup.
                        message_id = last_message_id
                        message_kind = last_message_kind
                    elif continuing_session and last_message_id is not None:
                        if self._notification_queue_enabled:
                            message_id = last_message_id
                            message_kind = last_message_kind
                        else:
                            update_result = await self._edit(
                                chat_id, last_message_id, login,
                                last_stream_id or stream.stream_id,
                                title, stream.viewer_count,
                                game_name, return_note,
                                include_track_link=include_track_link,
                                stream=stream,
                            )
                            if update_result is LivePostUpdateResult.STALE_TARGET:
                                continue
                            if (
                                update_result is not False
                                and update_result is not LivePostUpdateResult.REPLACE_REQUIRED
                            ):
                                message_id = last_message_id
                                message_kind = last_message_kind
                                if (
                                    thumbnail_destination
                                    and photo_allowed and (thumbnail_refresh_due or photo_fallback_due)
                                    and thumbnail_url is not None
                                    and message_kind != "video"
                                ):
                                    photo_result = await self._refresh_thumbnail(
                                        chat_id,
                                        message_id,
                                        login,
                                        last_stream_id or stream.stream_id,
                                        title,
                                        stream.viewer_count,
                                        game_name,
                                        return_note,
                                        thumbnail_url,
                                        stream=stream,
                                    )
                                    if photo_result.status is LivePostMediaStatus.APPLIED:
                                        message_kind = "photo"
                            else:
                                # Старый media post не вмещает текст; пересоздаём.
                                message_id = await self._replace_live_post_if_current(
                                    chat_id,
                                    login,
                                    last_stream_id or stream.stream_id,
                                    last_message_id,
                                    title,
                                    stream.viewer_count,
                                    game_name,
                                    return_note,
                                    include_track_link=include_track_link,
                                    stream=stream,
                                )
                                message_kind = "text"
                    elif (
                        continuing_session
                        and self._notification_queue_enabled
                        and last_message_id is None
                        and last_stream_id is not None
                        and (chat_id, login, last_stream_id) in queued_starts
                    ):
                        # Job ещё ждёт worker или уже завершился без поста; poll не
                        # должен создавать параллельный Telegram sender.
                        message_id = None
                        message_kind = "text"
                        queue_waiting = True
                    elif continuing_session:
                        # Пост уже штатно удалён после 5 минут offline. Возвращаем карточку,
                        # но без звука: для пользователя это не новый старт стрима.
                        # Worker мог сохранить message ID между снимком tracked
                        # state и снимком jobs. В этом случае новый send создал бы
                        # дубль, поэтому перед legacy resume читаем актуальный ID.
                        fresh_post = (
                            await self._db.get_live_post_state(chat_id, login)
                            if self._notification_queue_enabled and last_message_id is None
                            else None
                        )
                        if (
                            fresh_post is not None
                            and fresh_post.logical_stream_id == last_stream_id
                            and fresh_post.message_id is not None
                        ):
                            message_id = fresh_post.message_id
                            message_kind = fresh_post.message_kind
                            queue_waiting = True
                        elif chat_id > 0 and await self._db.is_restored_viewer_session(chat_id, login, last_stream_id):
                            # Undo resumes the previous session, without creating a second
                            # sender after its queued delivery was acknowledged while absent.
                            message_id = None
                            message_kind = "text"
                            queue_waiting = True
                        else:
                            message_id = (
                                await self._notify(
                                    chat_id, login, title, stream.viewer_count, game_name, return_note,
                                    silent=True,
                                    include_track_link=include_track_link,
                                    stream=stream, logical_stream_id=effective_stream_id,
                                ) if await self._viewer_allows_private_alert(
                                    chat_id, login, title, game_name,
                                ) else None
                            )
                            message_kind = "text"
                    else:
                        if last_message_id is not None:
                            if chat_id > 0 and hasattr(self._db, "get_live_post_state"):
                                # Завершённый личный пост никогда не удаляем при
                                # переходе к следующей session. Если cleanup ещё не
                                # успел отредактировать его, делаем это сейчас, затем
                                # освобождаем указатель (старое сообщение остаётся в
                                # истории, новый эфир получит новый message_id).
                                if not await self._db.get_live_post_ended(chat_id, login):
                                    details = await self._db.get_live_post_details(chat_id, login)
                                    ended = await self._edit_private_ended(
                                        chat_id,
                                        last_message_id,
                                        login,
                                        last_stream_id or stream.stream_id,
                                        details[0] or last_title or "(без названия)",
                                        details[1],
                                    )
                                    if ended is not LivePostUpdateResult.UPDATED:
                                        continue
                                    if not await self._db.mark_live_post_ended_if_current(
                                        chat_id,
                                        login,
                                        last_stream_id or stream.stream_id,
                                        last_message_id,
                                    ):
                                        continue
                                if stats_sent:
                                    await self._db.clear_finished_session(chat_id, login)
                                else:
                                    continue
                                last_message_id = None
                            else:
                                # стрим прервался надолго, потом начался заново (новый
                                # stream_id) — без этого старый пост о прошлом запуске
                                # остаётся висеть навсегда, потому что is_live уже снова
                                # стало True и он больше не подпадает под условие
                                # pending_offline_posts().
                                async with self._live_post_updater.serialized(
                                    chat_id, last_message_id
                                ):
                                    current = await self._db.get_live_post_state(
                                        chat_id, login
                                    )
                                    if (
                                        current is None
                                        or current.message_id != last_message_id
                                        or current.logical_stream_id != last_stream_id
                                    ):
                                        continue
                                    deleted = await self._tg_call(
                                        lambda: self._bot.delete_message(
                                            chat_id, last_message_id
                                        ),
                                        f"Удаление прошлого поста {last_message_id} "
                                        f"в {mask_chat_id(chat_id)}",
                                        permanent_failure_is_success=True,
                                    )
                                    if deleted is _FAILED:
                                        # Не затираем идентификатор недоступного старого поста:
                                        # повторим переход к новой сессии в следующем poll.
                                        continue
                                    if not await self._db.clear_live_message_if_current(
                                        chat_id,
                                        login,
                                        last_stream_id,
                                        last_message_id,
                                    ):
                                        continue
                        if self._notification_queue_enabled:
                            message_id = None
                            queue_go_live = await self._viewer_allows_private_alert(
                                chat_id, login, title, game_name,
                            )
                            if queue_go_live and await self._digest_eligible(chat_id, login):
                                # У чата нет живого видео по этому каналу: отдельное
                                # сообщение не создаём, канал попадёт в общую сводку.
                                await self._db.queue_notification_digest(
                                    chat_id,
                                    login,
                                    effective_stream_id,
                                    title,
                                    game_name,
                                    stream.viewer_count,
                                    now=now,
                                )
                                queue_go_live = False
                        else:
                            message_id = (
                                await self._notify(
                                    chat_id, login, title, stream.viewer_count, game_name, return_note,
                                    include_track_link=include_track_link,
                                    stream=stream, logical_stream_id=effective_stream_id,
                                ) if await self._viewer_allows_private_alert(
                                    chat_id, login, title, game_name,
                                ) else None
                            )
                        message_kind = "text"

                    # при reconnect держим прежний stream_id как идентификатор
                    # сессии — иначе накопленные viewer_sum/peak_viewers/samples
                    # обнулятся или расколются между двумя stream_id, и итоговый отчёт
                    # не увидит часть до рестарта
                    effective_started_at = (
                        _stream_started_at or stream.started_at
                        if continuing_session
                        else stream.started_at
                    )

                    await self._db.set_live_state(
                        chat_id,
                        login,
                        True,
                        effective_stream_id,
                        message_id,
                        title,
                        stream_started_at=effective_started_at,
                        last_seen_live_at=now,
                        message_kind=message_kind,
                        **({"attach_live_send": True}
                           if message_id is not None and message_id != last_message_id else {}),
                        **({"queued_go_live": True} if queue_go_live else {}),
                        **({"preserve_live_message": True} if queue_waiting else {}),
                        **({"broadcaster_id": stream.broadcaster_id}
                           if stream.broadcaster_id else {}),
                    )
                    if (
                        not self._notification_queue_enabled and chat_id > 0
                        and message_id is not None and message_id != last_message_id
                    ):
                        try:
                            await self._viewer_history.record_direct_live(
                                chat_id, login, effective_stream_id, message_id,
                                now=now,
                            )
                        except Exception as error:
                            logger.warning("Viewer history write failed: %s", type(error).__name__)
                    if (
                        not self._notification_queue_enabled
                        and
                        thumbnail_destination
                        and notify_enabled
                        and message_id is not None
                        and thumbnail_url is not None
                        and message_kind == "text"
                        and photo_allowed and photo_result is None
                        and (message_id != last_message_id or thumbnail_refresh_due)
                    ):
                        photo_result = await self._refresh_thumbnail(
                            chat_id,
                            message_id,
                            login,
                            effective_stream_id,
                            title,
                            stream.viewer_count,
                            game_name,
                            return_note,
                            thumbnail_url,
                            stream=stream,
                        )
                        if photo_result.status is LivePostMediaStatus.APPLIED:
                            message_kind = "photo"
                    if (
                        self._follow_listener is not None
                        and self._follow_listener.is_configured(login)
                    ):
                        await self._db.start_follow_event_count(
                            chat_id,
                            login,
                            effective_stream_id,
                            self._follow_listener.covers_stream_start(
                                login, effective_started_at
                            ),
                        )
                    await self._db.record_viewer_sample(chat_id, login, stream.viewer_count)
                    sampled_chat_ids.setdefault(effective_stream_id, []).append(chat_id)
                    media_url = None
                    if (
                        self._notification_queue_enabled and notify_enabled
                        and message_id is not None
                    ):
                        media_url = (
                            thumbnail_url
                            if thumbnail_destination and photo_allowed and (thumbnail_refresh_due or photo_fallback_due)
                            and message_kind != "video"
                            else None
                        )
                        update_requests.append((
                            chat_id, login, effective_stream_id, message_id, media_url,
                        ))
                    retry_after = photo_result.retry_after if photo_result is not None else None
                    if retry_after is not None:
                        self._photo_retry[chat_id, login] = now + retry_after
                    if thumbnail_refresh_due and (
                        media_url is not None
                        or retry_after is not None
                        or (photo_result is not None and
                            photo_result.status is not LivePostMediaStatus.RETRY_LATER)
                    ):
                        thumbnail_refreshes[chat_id] = (
                            stream.stream_id,
                            now + max(stream_thumbnail.REFRESH_SECONDS, retry_after or 0.0),
                        )
                    # Внутри одной логической сессии исходный снимок фолловеров нельзя
                    # обновлять: иначе итог станет разницей лишь с последним poll/reconnect.
                    effective_followers_at_start = (
                        followers_at_start if continuing_session else None
                    )
                    await self._maybe_snapshot_followers(
                        chat_id,
                        login,
                        effective_followers_at_start,
                        follower_snapshot_cache,
                    )
                else:
                    if was_live:
                        if (
                            not category_offline_observed
                            and self._category_alert_store is not None
                            and last_broadcaster_id and last_stream_id
                        ):
                            category_offline_observed = True
                            try:
                                await self._category_alert_store.observe(CategoryObservation(
                                    broadcaster_id=last_broadcaster_id,
                                    logical_stream_id=last_stream_id,
                                    category_id=None, category_name=None,
                                    observed_at=now, is_live=False,
                                ))
                            except Exception as error:
                                logger.warning(
                                    "Category offline observation skipped: %s",
                                    type(error).__name__,
                                )
                        # Пока только отмечаем offline. Удаление поста и финализация
                        # логической сессии выполняются независимыми таймерами.
                        await self._db.set_live_state(
                            chat_id,
                            login,
                            False,
                            last_stream_id,
                            last_message_id,
                            last_title,
                            offline_since=now,
                            stream_started_at=_stream_started_at,
                            peak_viewers=_peak_viewers,
                            message_kind=last_message_kind,
                            **({"preserve_live_message": True}
                               if self._notification_queue_enabled and last_message_id is None else {}),
                        )

            await self._flush_sample_batches(pending_samples)
            if update_requests:
                await NotificationQueue(self._db).request_live_updates(
                    update_requests, now=now
                )

            if stream is not None and thumbnail_refreshes:
                self._thumbnail_refresh[login] = thumbnail_refreshes
            else:
                self._thumbnail_refresh.pop(login, None)

        await self._flush_notification_digests(now, unknown=unknown)
        if paused_media and (
            self._paused_media_cleanup_task is None
            or self._paused_media_cleanup_task.done()
        ):
            cleanup = asyncio.create_task(
                self._restore_paused_media(paused_media, live_streams, now),
                name="paused-media-cleanup",
            )
            self._paused_media_cleanup_task = cleanup
            self._background_tasks.add(cleanup)
            cleanup.add_done_callback(self._background_tasks.discard)

        self._publish_preview_observations(
            tuple(
                PreviewObservation(
                    twitch_login=login,
                    online=(stream := live_streams.get(login)) is not None,
                    physical_stream_id=stream.stream_id if stream is not None else None,
                    title=(stream.title or "(без названия)") if stream is not None else "",
                    game_name=(stream.game_name or None) if stream is not None else None,
                    viewer_count=stream.viewer_count if stream is not None else 0,
                    twitch_started_at=stream.started_at if stream is not None else None,
                )
                for login in logins
            ),
            unknown=unknown,
        )
        if first_failure is not None:
            raise first_failure

    def _publish_preview_observations(
        self, observations: tuple[PreviewObservation, ...], *, unknown: set[str] | None = None,
    ) -> None:
        observer = self._preview_observer
        if observer is None:
            return
        try:
            if unknown:
                observer.observe_cycle(observations, unknown=unknown)
            else:
                observer.observe_cycle(observations)
        except Exception as error:
            logger.warning(
                "Preview observer пропустил poll cycle: %s", type(error).__name__
            )

    async def _finish_chat_collection(
        self, login: str, went_offline: list[tuple[int, str]],
    ) -> None:
        """При окончательной финализации забирает чат и раскладывает его по подпискам.

        Буфер ChatListener читается ровно один раз на канал: get_and_clear_* очищает
        его, поэтому при нескольких чатах данные нужно сохранить за один вызов. Метод
        вызывается только после 30-минутного окна reconnect: краткий offline больше не
        останавливает listener и не дробит статистику чата."""
        if self._chat_listener is None:
            return
        if not self._chat_listener.is_running(login):
            return

        activity = self._chat_listener.get_and_clear_activity(login)
        # считаем чатеров по написавшим, а не по JOIN — Twitch глушит join/part
        # на крупных каналах, из-за чего счётчик показывал единицы при живом чате
        nicks = self._chat_listener.get_and_clear_chatters(login)
        self._chat_listener.get_and_clear_unique_viewers(login)
        join_reliable = self._chat_listener.get_and_clear_join_reliability(login)
        # если упёрлись в потолок числа чатеров, счётчик занижен — помечаем
        if self._chat_listener.chatters_overflowed(login):
            join_reliable = False
        top_chatters = self._chat_listener.get_and_clear_top_chatters(login)
        raid_events = self._chat_listener.get_and_clear_raid_events(login)
        await self._chat_listener.stop(login)

        now = time.time()
        # ники одинаковы для всех чатов, поэтому пишем их один раз на стрим:
        # копия на каждый чат давала сотни тысяч лишних строк за эфир
        saved_stream_ids: set[str] = set()

        for chat_id, last_stream_id in went_offline:
            if last_stream_id not in saved_stream_ids:
                await self._db.save_stream_chatters(login, last_stream_id, nicks)
                saved_stream_ids.add(last_stream_id)
            await self._db.add_chat_activity_samples(chat_id, login, last_stream_id, activity)
            await self._db.save_stream_chat_meta(
                chat_id, login, last_stream_id, join_reliable,
                json.dumps(top_chatters) if top_chatters else None,
                json.dumps(raid_events) if raid_events else None,
                now,
            )

    async def _maybe_snapshot_followers(
        self,
        chat_id: int,
        login: str,
        followers_at_start: int | None,
        snapshot_cache: dict[str, int | None] | None = None,
    ) -> None:
        if self._token_store is None:
            return
        if followers_at_start is not None:
            return
        cache = snapshot_cache if snapshot_cache is not None else {}
        if login in cache:
            count = cache[login]
        else:
            try:
                count = await self._token_store.execute_with_token(
                    login,
                    lambda broadcaster_id, access_token: self._twitch.get_followers_count(
                        broadcaster_id, access_token
                    ),
                )
            except TwitchAuthError:
                # Канал не подключал свой Twitch или токен отозван. Это ожидаемое
                # состояние: раньше каждый такой канал каждый цикл печатал
                # traceback, и журнал терял реальные проблемы.
                cache[login] = None
                logger.debug(
                    "Фолловеры %s пропущены: нет действующего Twitch-токена", login
                )
                return
            except Exception:
                cache[login] = None
                logger.exception("Не удалось получить число фолловеров для %s", login)
                return
            cache[login] = count
        if count is None:
            return
        await self._db.set_followers_at_start(chat_id, login, count)

    async def _cleanup_offline_posts(self) -> None:
        now = time.time()
        if self._notification_queue_enabled:
            await NotificationQueue(self._db).enqueue_due_offline_cleanup(
                now, OFFLINE_GRACE_SECONDS
            )
            return
        for (
            chat_id, login, message_id, offline_since, stats_sent,
        ) in await self._db.pending_offline_posts():
            if now - offline_since < OFFLINE_GRACE_SECONDS:
                continue
            # Личные сообщения остаются в истории: после grace-period редактируем
            # ту же карточку в состояние «эфир завершён». Публичные чаты сохраняют
            # прежнее удаление без изменения шаблонов и report routing.
            if (
                chat_id > 0
                and hasattr(self._db, "get_live_post_state")
            ):
                if (
                    hasattr(self._db, "get_live_post_ended")
                    and await self._db.get_live_post_ended(chat_id, login)
                ):
                    continue
                state = await self._db.get_live_post_state(chat_id, login)
                if state is None or state.logical_stream_id is None:
                    continue
                details = await self._db.get_live_post_details(chat_id, login)
                title, game_name = details
                title = title or "(без названия)"
                state = await self._db.get_live_post_state(chat_id, login)
                if (
                    state is None
                    or state.message_id != message_id
                    or state.logical_stream_id is None
                ):
                    continue
                updated = await self._edit_private_ended(
                    chat_id,
                    message_id,
                    login,
                    state.logical_stream_id,
                    title,
                    game_name,
                )
                if updated is LivePostUpdateResult.UPDATED:
                    await self._db.mark_live_post_ended_if_current(
                        chat_id, login, state.logical_stream_id, message_id
                    )
                    if stats_sent:
                        await self._db.clear_finished_session(chat_id, login)
                continue
            if not hasattr(self._db, "get_live_post_state"):
                deleted = await self._tg_call(
                    lambda: self._bot.delete_message(chat_id, message_id),
                    f"Удаление поста {message_id} в {mask_chat_id(chat_id)}",
                    permanent_failure_is_success=True,
                )
                if deleted is not _FAILED:
                    await self._db.clear_live_message(chat_id, login)
                    if stats_sent:
                        await self._db.clear_finished_session(chat_id, login)
                continue
            state = await self._db.get_live_post_state(chat_id, login)
            if state is None or state.logical_stream_id is None:
                continue
            async with self._live_post_updater.serialized(chat_id, message_id):
                state = await self._db.get_live_post_state(chat_id, login)
                if (
                    state is None
                    or state.message_id != message_id
                    or state.logical_stream_id is None
                ):
                    continue
                deleted = await self._tg_call(
                    lambda: self._bot.delete_message(chat_id, message_id),
                    f"Удаление поста {message_id} в {mask_chat_id(chat_id)}",
                    permanent_failure_is_success=True,
                )
                # При временной ошибке сети/лимите Telegram сохраняем message_id, чтобы
                # повторить удаление в следующем цикле, а не оставить пост навсегда.
                if deleted is not _FAILED:
                    cleared = await self._db.clear_live_message_if_current(
                        chat_id,
                        login,
                        state.logical_stream_id,
                        message_id,
                    )
                    if cleared and stats_sent:
                        await self._db.clear_finished_session(chat_id, login)

    async def _send_pending_stats(self) -> None:
        now = time.time()
        metadata = _ReportMetadata(self._twitch)
        # Outbox — самостоятельный durable источник истины. Его нельзя обходить
        # только через tracked_channels: startup reconciliation намеренно удаляет
        # tracking недоступного Telegram-канала, но pending delivery всё равно должна
        # пройти final guard и завершиться terminal либо быть доставлена.
        attempted_deliveries: set[tuple[int, str, str]] = set()
        for delivery in await self._db.pending_report_deliveries(
            MAX_REPORTS_PER_CYCLE
        ):
            key = (
                delivery.source_chat_id,
                delivery.twitch_login,
                delivery.stream_id,
            )
            attempted_deliveries.add(key)
            delivered = await self._deliver_persisted_report(delivery)
            if delivered:
                await self._db.finalize_report_session(
                    delivery.source_chat_id, delivery.twitch_login, delivery.stream_id,
                )

        pending = await self._db.pending_stats()
        ready = [
            row for row in pending
            if now - row[2] >= RESTART_MERGE_GRACE_SECONDS
        ]

        # ChatListener общий для Twitch-логина. Снимаем его буфер ровно один раз и
        # только после истечения окна reconnect, до построения любого из отчётов.
        if ready and self._chat_listener is not None:
            ready_logins = {row[1] for row in ready}
            by_login: dict[str, list[tuple[int, str]]] = {}
            # Listener и его RAM-буфер общие для Twitch login. Если timestamps у
            # нескольких source chats отличаются даже на доли секунды, первая ready-
            # строка не должна очистить буфер до сохранения meta остальных строк.
            for row in pending:
                chat_id, login, *_, stream_id, _followers = row
                if login in ready_logins and stream_id is not None:
                    by_login.setdefault(login, []).append((chat_id, stream_id))
            for login, sessions in by_login.items():
                await self._finish_chat_collection(login, sessions)

        for (
            chat_id,
            login,
            offline_since,
            title,
            started_at,
            peak_viewers,
            viewer_sum,
            viewer_samples,
            stream_id,
            followers_at_start,
        ) in ready[:MAX_REPORTS_PER_CYCLE]:
            # Уже начатая automatic delivery имеет собственные recipient/payload.
            # Возобновляем её до нового routing/quiet-hours решения, иначе успешно
            # отправленный text + pending HTML мог бы превратиться в deferred row.
            existing_delivery = (
                await self._db.get_report_delivery_for_stream(
                    chat_id, login, stream_id
                )
                if stream_id is not None
                else None
            )
            if existing_delivery is not None:
                if (chat_id, login, stream_id) in attempted_deliveries:
                    # Эта delivery уже получила ровно одну попытку в начале цикла.
                    # При temporary failure оставляем её до следующего poll.
                    continue
                delivered = await self._deliver_persisted_report(
                    existing_delivery
                )
                if delivered:
                    await self._db.finalize_report_session(chat_id, login, stream_id)
                continue

            if not await self._automatic_report_enabled(chat_id, login):
                saved = await self._send_stats(
                    chat_id, login, stream_id, title, started_at,
                    peak_viewers, viewer_sum, viewer_samples, followers_at_start,
                    deliver=False, ended_at=offline_since, metadata=metadata,
                )
                if saved:
                    await self._db.finalize_report_session(chat_id, login, stream_id)
                continue

            recipient_chat_id = await self._db.resolve_post_recipient(chat_id, login)
            is_exempt = await self._db.get_quiet_hours_exempt(chat_id, login)
            if (
                recipient_chat_id is not None
                and not is_exempt
                and await self._is_recipient_in_quiet_hours(recipient_chat_id)
            ):
                # получатель сейчас «спит» — не шлём отчёт сразу, а копим его в очередь,
                # чтобы прислать одной сводкой, когда тихие часы закончатся. Каналы,
                # отмеченные как исключение, всегда идут сразу, минуя тихие часы.
                # Итоги стрима при этом считаем и сохраняем сразу: иначе сводка потом
                # не найдёт, что показывать, и стрим пропадёт вместе с /report
                await self._send_stats(
                    chat_id, login, stream_id, title, started_at,
                    peak_viewers, viewer_sum, viewer_samples, followers_at_start,
                    deliver=False, ended_at=offline_since, metadata=metadata,
                )
                await self._db.add_deferred_report(
                    recipient_chat_id, chat_id, login, stream_id, offline_since
                )
                logger.info(
                    "Итоговый отчёт %s отложен для %s из-за тихих часов (источник %s)",
                    login,
                    mask_chat_id(recipient_chat_id),
                    mask_chat_id(chat_id),
                )
                await self._db.finalize_report_session(chat_id, login, stream_id)
                continue

            delivered = await self._send_stats(
                chat_id,
                login,
                stream_id,
                title,
                started_at,
                peak_viewers,
                viewer_sum,
                viewer_samples,
                followers_at_start,
                deliver=recipient_chat_id is not None,
                ended_at=offline_since, metadata=metadata,
            )
            if delivered:
                if recipient_chat_id is not None:
                    if recipient_chat_id > 0:
                        destination_kind = "личный чат"
                    elif await self._db.is_telegram_channel(recipient_chat_id):
                        destination_kind = "Telegram-канал"
                    else:
                        destination_kind = "запрещённый маршрут без отправки"
                    logger.info(
                        "Итоговый отчёт %s обработан: %s %s (источник %s)",
                        login,
                        destination_kind,
                        mask_chat_id(recipient_chat_id),
                        mask_chat_id(chat_id),
                    )
                await self._db.finalize_report_session(chat_id, login, stream_id)

    async def _automatic_report_enabled(self, chat_id: int, login: str) -> bool:
        if await self._db.is_telegram_channel(chat_id):
            return await self._db.get_channel_report_enabled(chat_id, login)
        return await self._db.get_auto_report_enabled(chat_id, login)

    async def _is_recipient_in_quiet_hours(self, chat_id: int) -> bool:
        # Специальный режим Telegram-канала не использует пользовательские тихие
        # часы: итог публикуется в сам канал сразу после финализации.
        if chat_id <= 0:
            return False
        quiet_hours = await self._db.get_quiet_hours(chat_id)
        if quiet_hours is None:
            return False
        start_minute, end_minute, _utc_offset, _notify_after = quiet_hours
        return _is_within_quiet_hours(start_minute, end_minute, datetime.now(timezone.utc))

    async def _private_alert_in_quiet_hours(self, chat_id: int, login: str) -> bool:
        return (
            chat_id > 0
            and not await self._db.get_quiet_hours_exempt(chat_id, login)
            and await self._is_recipient_in_quiet_hours(chat_id)
        )

    async def _private_alert_blocked(self, chat_id: int, login: str) -> bool:
        if chat_id <= 0:
            return False
        if not await self._db.is_personal_channel_active(chat_id, login):
            return True
        return await self._private_alert_in_quiet_hours(chat_id, login)

    async def _send_stats(
        self,
        chat_id: int,
        login: str,
        stream_id: str | None,
        title: str | None,
        started_at: str,
        peak_viewers: int | None,
        viewer_sum: int,
        viewer_samples: int,
        followers_at_start: int | None,
        deliver: bool = True,
        ended_at: float | None = None,
        metadata: _ReportMetadata | None = None,
    ) -> bool:
        """deliver=False — сохранить итоги без автоматической отправки.
        Используется при выключенном автоотчёте и во время тихих часов;
        история остаётся доступной для ручного /report."""
        if deliver and stream_id is not None:
            existing_delivery = await self._db.get_report_delivery_for_stream(
                chat_id, login, stream_id
            )
            if existing_delivery is not None:
                return await self._deliver_persisted_report(existing_delivery)

        duration_text = self._format_duration(started_at, ended_at)
        avg_viewers = round(viewer_sum / viewer_samples) if viewer_samples else 0
        peak = peak_viewers or 0
        new_followers_text = await self._compute_new_followers(
            chat_id, login, stream_id, followers_at_start
        )
        new_followers_num = int(new_followers_text) if new_followers_text is not None else None

        report_html = None
        unique_chatters = 0
        join_reliable = True
        vod_url = None
        top_chatters: list[tuple[str, int]] = []
        raid_events: list[tuple[float, int, str | None]] = []
        viewer_spikes: list[tuple[float, int]] = []
        comparison_lines: list[str] = []
        history_record: StreamHistoryRecord | None = None
        report_format = await self._db.get_report_format(chat_id, login)
        collab_logins = await self._detect_collab(chat_id, login, title)
        if stream_id is not None:
            chat_activity = await self._db.get_chat_activity_samples(chat_id, login, stream_id)
            chatter_nicks = await self._db.get_chat_unique_nicks(chat_id, login, stream_id)
            unique_chatters = len(chatter_nicks)
            # Meta удаляем только после durable history/outbox commit. Иначе падение
            # между чтением и записью безвозвратно теряло топ чатеров и рейды.
            meta = await self._db.get_stream_chat_meta(chat_id, login, stream_id)
            join_reliable = True
            top_chatters = []
            raw_raid_events: list[tuple[float, int, str | None]] = []
            if meta is not None:
                join_reliable, top_chatters_json, raid_events_json = meta
                top_chatters = _load_json_list(top_chatters_json)
                raw_raid_events = _load_json_list(raid_events_json)
            raid_detection_enabled = await self._db.get_raid_detection_enabled(chat_id, login)
            raid_events = raw_raid_events if raid_detection_enabled else []
            metadata = metadata or _ReportMetadata(self._twitch)

            samples = await self._db.get_stream_samples(chat_id, login, stream_id)
            samples, viewer_spikes = _detect_viewer_spikes(samples)
            if viewer_spikes:
                # честный пик/среднее без учёта подозрительных "шипов" — иначе одна
                # накрученная точка искажает статистику всего стрима
                viewer_values = [count for _ts, count, _title, _game in samples]
                if viewer_values:
                    peak = max(viewer_values)
                    avg_viewers = round(sum(viewer_values) / len(viewer_values))

            # уже отфильтрованные от накрутки samples передаём дальше, а не даём
            # _fetch_and_save_vod заново читать сырые данные — иначе таймкод «Пик
            # зрителей» в VOD мог бы указывать ровно на выброшенный из отчёта всплеск
            vod_url = await self._fetch_and_save_vod(
                chat_id, login, stream_id, started_at, samples, metadata=metadata,
            )

            history = await self._db.get_history_stats(
                chat_id, login, exclude_stream_id=stream_id
            )
            comparison_lines = self._build_comparison(history, peak, avg_viewers)
            # при отложенной отправке HTML не собираем: сводка построит его заново,
            # когда пользователь попросит показать отчёт
            if deliver and report_format != "brief":
                top_clips = await self._fetch_top_clips(login, started_at, metadata=metadata)
                # сборка HTML — синхронная и тяжёлая (тысячи точек графика и ников):
                # в event loop она подвешивала бы весь бот на время формирования
                report_html = await asyncio.to_thread(
                    build_report_html,
                    login,
                    started_at,
                    duration_text,
                    peak,
                    avg_viewers,
                    samples,
                    new_followers=new_followers_text,
                    chat_activity=chat_activity,
                    unique_chatters=unique_chatters,
                    # После process restart часть сообщений могла остаться только
                    # в потерянной RAM; persistent marker не даёт выдать срез как полный.
                    unique_chatters_reliable=join_reliable,
                    chatter_nicks=chatter_nicks,
                    top_clips=top_clips,
                    vod_url=vod_url,
                    top_chatters=top_chatters,
                    raid_events=raid_events,
                    collab_logins=collab_logins,
                    viewer_spikes=viewer_spikes,
                )

            duration_seconds = self._duration_seconds(started_at, ended_at)
            history_record = StreamHistoryRecord(
                chat_id=chat_id,
                twitch_login=login,
                stream_id=stream_id,
                ended_at=ended_at if ended_at is not None else time.time(),
                duration_seconds=duration_seconds,
                peak_viewers=peak,
                avg_viewers=avg_viewers,
                new_followers=new_followers_num,
                started_at=started_at, title=title,
                new_followers_text=new_followers_text,
                unique_chatters=unique_chatters, join_reliable=join_reliable,
                top_chatters_json=json.dumps(top_chatters) if top_chatters else None,
                raid_events_json=json.dumps(raid_events) if raid_events else None,
                collab_json=json.dumps(collab_logins) if collab_logins else None,
            )

        if not deliver:
            # Итоги сохранены; при тихих часах их покажет отложенная сводка,
            # при выключенном автоотчёте они доступны только через /report.
            if history_record is not None:
                await self._db.add_stream_history_record(history_record)
                await self._db.delete_stream_chat_meta(chat_id, login, stream_id)
            return True

        if stream_id is None:
            # Без устойчивого Twitch stream_id невозможно построить уникальный ключ
            # outbox. Не отправляем payload вне persistent delivery state.
            logger.warning(
                "Итоговый отчёт %s не отправлен: отсутствует stream_id", login
            )
            return True

        collab_label = f" 🤝 (коллаб с {', '.join(html.escape(c) for c in collab_logins)})" if collab_logins else ""
        text = (
            f"📊 Стрим <b>{html.escape(login)}</b> завершён{collab_label}\n\n"
            f"{html.escape(title or '(без названия)')}\n\n"
            f"{format_stream_period(started_at, history_record.ended_at)}"
            f"\n<blockquote>Длительность: {duration_text}\n"
            f"Пик зрителей: {peak}\n"
            f"Среднее число зрителей: {avg_viewers}"
        )
        if new_followers_text is not None:
            text += f"\nНовых фолловеров: {new_followers_text}"
        if unique_chatters:
            text += f"\nПисали в чат: {unique_chatters}"
        if not join_reliable:
            text += "\nДанные чата: неполные после перезапуска бота"
        text += '</blockquote>'
        if comparison_lines:
            text += "\n\n" + "\n".join(comparison_lines)
        if top_chatters:
            top_lines = "\n".join(
                f"{i}. {html.escape(nick)}: {count}" for i, (nick, count) in enumerate(top_chatters, 1)
            )
            text += f"\n\n💬 <b>Топ чатеров</b>\n{top_lines}"
        if raid_events:
            named = [name for _ts, _count, name in raid_events if name]
            if named:
                text += f"\n\n⚡ Рейды: {', '.join(html.escape(n) for n in named)}"
                if len(named) < len(raid_events):
                    text += f" (+{len(raid_events) - len(named)} неопознанных всплесков)"
            else:
                text += f"\n\n⚡ Вероятных рейдов: {len(raid_events)}"
        if viewer_spikes:
            text += (
                f"\n\n🚩 Обнаружен резкий всплеск и такой же резкий спад зрителей "
                f"({len(viewer_spikes)} момент(ов), похоже на накрутку). Не учтён в пике и среднем."
            )
        if vod_url is not None:
            text += f"\n\n🎬 Запись: {html.escape(vod_url)}"

        recipient_chat_id = await self._db.resolve_post_recipient(chat_id, login)
        if recipient_chat_id is None:
            logger.info(
                "Итоговый отчёт %s не отправлен: для группы %s не привязана личка",
                login,
                mask_chat_id(chat_id),
            )
            # История и HTML уже рассчитаны выше; отсутствие личного получателя —
            # штатное состояние, поэтому отчёт считаем обработанным и не ретраим
            # каждую минуту в общий чат.
            if history_record is not None:
                await self._db.add_stream_history_record(history_record)
                await self._db.delete_stream_chat_meta(chat_id, login, stream_id)
            return True
        if history_record is None:
            raise RuntimeError("Automatic delivery requires persistent stream history")
        delivery = await self._db.save_history_and_report_delivery(
            history_record,
            recipient_chat_id,
            report_format,
            text,
            report_html,
            time.time(),
        )
        await self._db.delete_stream_chat_meta(chat_id, login, stream_id)
        return await self._deliver_persisted_report(delivery)

    async def _deliver_persisted_report(self, delivery: ReportDelivery) -> bool:
        """Доставляет только pending-части automatic report из persistent outbox.

        True завершает автоматическую доставку. False оставляет её на следующий цикл.
        """
        if delivery.terminal_failed or delivery.complete:
            return True
        if not await validate_report_destination(
            self._db,
            delivery.recipient_chat_id,
            source_chat_id=delivery.source_chat_id,
            telegram_channel_login=delivery.twitch_login,
            operation=f"Итоговый отчёт {delivery.twitch_login}",
        ):
            await self._db.mark_report_delivery_terminal(
                delivery, "destination_rejected", time.time()
            )
            return True
        if not await self._automatic_report_enabled(
            delivery.source_chat_id, delivery.twitch_login
        ):
            await self._db.mark_report_delivery_terminal(
                delivery, "auto_report_disabled", time.time()
            )
            return True

        if not delivery.text_sent:
            if not await validate_report_destination(
                self._db,
                delivery.recipient_chat_id,
                source_chat_id=delivery.source_chat_id,
                telegram_channel_login=delivery.twitch_login,
                operation=f"Итоговый текст {delivery.twitch_login}",
            ):
                await self._db.mark_report_delivery_terminal(
                    delivery, "destination_rejected", time.time()
                )
                return True
            sent = await self._send_report_part(
                delivery,
                "text",
                lambda: self._bot.send_message(
                    delivery.recipient_chat_id, delivery.text_payload
                ),
                f"Итоговый отчёт в {mask_chat_id(delivery.recipient_chat_id)}",
            )
            if sent is _FAILED:
                return False
            if sent is None:
                return True
            await self._db.mark_report_text_sent(delivery, time.time())

        if delivery.report_format == "brief":
            return True

        if delivery.html_sent:
            return True
        if delivery.html_payload is None:
            await self._db.mark_report_delivery_terminal(
                delivery, "html_payload_missing", time.time()
            )
            return True

        if not await validate_report_destination(
            self._db,
            delivery.recipient_chat_id,
            source_chat_id=delivery.source_chat_id,
            telegram_channel_login=delivery.twitch_login,
            operation=f"HTML-отчёт {delivery.twitch_login}",
        ):
            await self._db.mark_report_delivery_terminal(
                delivery, "destination_rejected", time.time()
            )
            return True
        if not await self._automatic_report_enabled(
            delivery.source_chat_id, delivery.twitch_login
        ):
            await self._db.mark_report_delivery_terminal(
                delivery, "auto_report_disabled", time.time()
            )
            return True
        file = BufferedInputFile(
            delivery.html_payload.encode("utf-8"),
            filename=(
                f"stream_{delivery.twitch_login}_{delivery.stream_id}.html"
            ),
        )
        sent = await self._send_report_part(
            delivery,
            "html",
            lambda: self._bot.send_document(delivery.recipient_chat_id, file),
            f"HTML-отчёт в {mask_chat_id(delivery.recipient_chat_id)}",
        )
        if sent is _FAILED:
            return False
        if sent is not None:
            await self._db.mark_report_html_sent(delivery, time.time())
        return True

    async def _send_report_part(
        self, delivery: ReportDelivery, part: Literal["text", "html"], send, description: str
    ):
        if not await self._db.claim_report_part(delivery, part, time.time()):
            return _FAILED
        try:
            sent = await self._tg_call(
                send,
                description,
                permanent_failure_is_success=True,
                raise_on_uncertain_send=True,
            )
        except Exception as error:
            logger.warning(
                "%s: исход отправки неизвестен (%s), автоматический повтор отменён",
                description,
                type(error).__name__,
            )
            return None
        if sent is _FAILED:
            await self._db.defer_report_delivery_retry(
                delivery, time.time(), claimed_part=part
            )
        elif sent is None:
            await self._db.mark_report_delivery_terminal(
                delivery, f"{part}_permanent_failure", time.time()
            )
        return sent

    @staticmethod
    def _build_comparison(
        history: tuple[int, float, float, int, int] | None, peak: int, avg_viewers: int
    ) -> list[str]:
        if history is None:
            return []
        count, avg_peak, avg_avg, best_peak, best_avg = history

        lines = []
        if avg_peak:
            diff_pct = round((peak - avg_peak) / avg_peak * 100)
            sign = "+" if diff_pct >= 0 else ""
            lines.append(f"Пик зрителей {sign}{diff_pct}% от среднего по прошлым {count} стримам")
        if peak > best_peak:
            lines.append(f"🏆 Новый рекорд по пику: {peak} (прошлый: {best_peak})")
        if avg_viewers > best_avg:
            lines.append(f"🏆 Новый рекорд по среднему: {avg_viewers} (прошлый: {best_avg})")
        return lines

    @staticmethod
    def _duration_seconds(started_at: str, ended_at: float | None = None) -> int:
        try:
            start = datetime.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            return 0
        end = (
            datetime.fromtimestamp(ended_at, timezone.utc)
            if ended_at is not None
            else datetime.now(timezone.utc)
        )
        return max(int((end - start).total_seconds()), 0)

    async def _compute_new_followers(
        self,
        chat_id: int,
        login: str,
        stream_id: str | None,
        followers_at_start: int | None,
    ) -> str | None:
        if stream_id is not None:
            event_count = await self._db.get_follow_event_count(chat_id, login, stream_id)
            if event_count is not None:
                # Если во время эфира EventSub хотя бы раз прерывался, не выдаём
                # старую разницу общего числа за точное число новых подписок.
                return f"+{event_count[0]}" if event_count[1] else None

        # Запасной путь для старых записей, созданных до внедрения EventSub.
        # Это изменение общего числа, а не число самих follow-событий.
        if self._token_store is None or followers_at_start is None:
            return None
        try:
            current_count = await self._token_store.execute_with_token(
                login,
                lambda broadcaster_id, access_token: self._twitch.get_followers_count(
                    broadcaster_id, access_token
                ),
            )
        except TwitchAuthError:
            logger.debug(
                "Итоговые фолловеры %s пропущены: нет действующего Twitch-токена",
                login,
            )
            return None
        except Exception:
            logger.exception("Не удалось получить итоговое число фолловеров для %s", login)
            return None
        diff = current_count - followers_at_start
        return f"+{diff}" if diff >= 0 else str(diff)

    async def _fetch_and_save_vod(
        self,
        chat_id: int,
        login: str,
        stream_id: str,
        started_at: str,
        samples: list[tuple[float, int, str, str]],
        *, metadata: _ReportMetadata | None = None,
    ) -> str | None:
        """Ищет VOD только что завершённого стрима и сохраняет его вместе с таймкодами
        ключевых моментов (смена игры, пик зрителей) — если у канала запись стрима
        не включена, Twitch просто не отдаст видео с этим stream_id, тогда None.

        samples должны быть уже очищены от подозрительных всплесков (см.
        _detect_viewer_spikes в вызывающем коде) — иначе таймкод «Пик зрителей»
        может указать на тот же выброс, который текстовый отчёт отмечает как
        вероятную накрутку и исключает из статистики."""
        try:
            metadata = metadata or _ReportMetadata(self._twitch)
            broadcaster_id = await metadata.user_id(login)
            if broadcaster_id is None:
                return None
            key = (broadcaster_id, stream_id)
            if key not in metadata.vods:
                metadata.vods[key] = await self._twitch.get_latest_vod_url(broadcaster_id, stream_id)
            vod_url = metadata.vods[key]
        except Exception:
            logger.exception("Не удалось получить VOD для %s", login)
            return None
        if vod_url is None:
            return None

        try:
            start = datetime.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            chapters = _build_vod_chapters(samples, start.timestamp())
        except ValueError:
            chapters = []

        await self._db.save_vod(chat_id, login, stream_id, vod_url, None, json.dumps(chapters))
        return vod_url

    async def _fetch_top_clips(
        self, login: str, started_at: str, *, metadata: _ReportMetadata | None = None,
    ) -> list[ClipInfo]:
        """Топ-3 клипа канала за время стрима. Клипы создаются зрителями по горячим
        моментам — их появление на Twitch может немного отставать от реального
        времени, поэтому берём небольшой запас после текущего момента не требуется:
        started_at..сейчас уже покрывает всё, что успели нарезать во время эфира."""
        try:
            metadata = metadata or _ReportMetadata(self._twitch)
            broadcaster_id = await metadata.user_id(login)
            if broadcaster_id is None:
                return []
            key = (broadcaster_id, started_at, metadata.until)
            if key not in metadata.clips:
                metadata.clips[key] = await self._twitch.get_top_clips(*key)
            return list(metadata.clips[key])
        except Exception:
            logger.exception("Не удалось получить клипы для %s", login)
            return []

    @staticmethod
    def _format_duration(started_at: str, ended_at: float | None = None) -> str:
        try:
            start = datetime.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            return "неизвестно"
        end = (
            datetime.fromtimestamp(ended_at, timezone.utc)
            if ended_at is not None
            else datetime.now(timezone.utc)
        )
        seconds = int((end - start).total_seconds())
        hours, remainder = divmod(max(seconds, 0), 3600)
        minutes = remainder // 60
        if hours:
            return f"{hours} ч {minutes} мин"
        return f"{minutes} мин"

    async def _build_keyboard(
        self, login: str, *, ended: bool = False
    ) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(
                    text="Открыть Twitch" if ended else "Смотреть на Twitch",
                    url=f"https://twitch.tv/{login}",
                )]
            ]
        )

    async def _channel_display_name(self, login: str) -> str:
        display_name = await self._db.get_display_name(login)
        return display_name or login

    async def _build_live_text(
        self,
        login: str,
        title: str,
        game_name: str | None,
        viewer_count: int,
        return_note: str | None,
        *,
        include_track_link: bool = False,
        is_channel: bool = False,
    ) -> str:
        clean_title, collab_logins = _split_twitch_mentions(_strip_links(title))
        clean_title = clean_title or "(без названия)"
        collab_line = ""
        if collab_logins:
            collab_links = " × ".join(
                f'<a href="https://www.twitch.tv/{collab}">{html.escape(collab)}</a>'
                for collab in collab_logins
            )
            collab_line = f"\n🤝 Вместе с: {collab_links}"

        if is_channel:
            template = (
                CHANNEL_MESSAGE_TEMPLATE if game_name else CHANNEL_MESSAGE_TEMPLATE_NO_GAME
            )
            escaped_title = _truncate_escaped_utf16(
                clean_title, _CHANNEL_TITLE_MAX_CODE_UNITS
            )
            twitch_url = html.escape(
                f"https://www.twitch.tv/{login}", quote=True
            )
            title_html = f'<a href="{twitch_url}">{escaped_title}</a>'
            text = template.format(
                title=title_html,
                collab_line=collab_line,
                game_name=html.escape(game_name or ""),
                viewer_count=viewer_count,
            )
        else:
            channel_name = await self._channel_display_name(login)
            template = MESSAGE_TEMPLATE if game_name else MESSAGE_TEMPLATE_NO_GAME
            text = template.format(
                channel_name=html.escape(channel_name),
                title=html.escape(clean_title),
                collab_line=collab_line,
                game_name=html.escape(game_name or ""),
                viewer_count=_keycap_number(viewer_count),
            )

        if return_note:
            text += f"\n\n{return_note}"
        if include_track_link:
            subscribe_url = html.escape(
                build_track_deep_link(login, bot_username=self._bot_username), quote=True
            )
            text += (
                f'\n\n🔔 <a href="{subscribe_url}">'
                "Подключить уведомления</a>"
            )
        return text

    async def _build_private_live_text(
        self,
        login: str,
        title: str,
        game_name: str | None,
        viewer_count: int,
        return_note: str | None = None,
        *,
        ended: bool = False,
    ) -> str:
        """Компактная карточка для лички; публичные шаблоны не затрагивает."""
        clean_title, collab_logins = _split_twitch_mentions(_strip_links(title))
        clean_title = clean_title or "(без названия)"
        escaped_title = _truncate_escaped_utf16(
            clean_title, _CHANNEL_TITLE_MAX_CODE_UNITS
        )
        twitch_url = html.escape(f"https://www.twitch.tv/{login}", quote=True)
        title_html = f'<a href="{twitch_url}">{escaped_title}</a>'
        channel_name = html.escape(await self._channel_display_name(login))
        text = f"<b>{channel_name}</b> «{title_html}» " \
            f"{'завершил эфир' if ended else 'в эфире'}"
        if collab_logins:
            # В личной карточке кликабельным остаётся только название стрима;
            # коллабы показываем обычным безопасным текстом.
            collab_names = " × ".join(html.escape(collab) for collab in collab_logins)
            text += f"\n🤝 Вместе с: {collab_names}"
        if game_name:
            text += f"\n\n🎮 {html.escape(game_name)}"
        if not ended:
            text += f"\n👁 {viewer_count} зрителей"
        if return_note:
            text += f"\n\n{return_note}"
        return text

    async def send_queued_job(self, job: NotificationJob) -> NotificationOutcome:
        if job.kind == "offline_cleanup":
            return await self._send_queued_offline_cleanup(job)
        if job.kind == "viewer_reminder":
            return await self._send_queued_reminder(job)
        if job.chat_id > 0 and not await self._db.is_personal_channel_active(
            job.chat_id, job.twitch_login,
        ):
            return NotificationOutcome.STALE
        if job.kind == "viewer_category_change":
            return await self._send_queued_category_change(job)
        if job.kind == "live_update":
            return await self._send_queued_live_update(job)
        if job.kind != "go_live":
            return NotificationOutcome.STALE
        state = await self._db.get_live_post_state(job.chat_id, job.twitch_login)
        live = await self._db.get_live_state(job.chat_id, job.twitch_login)
        if (
            state is None or not state.notify_enabled or state.message_id is not None
            or not live[0] or live[1] != job.logical_stream_id
        ):
            return NotificationOutcome.STALE
        current = next(
            (row for row in await self._db.list_live_channels(
                job.chat_id, twitch_login=job.twitch_login
            )
             if row[0] == job.twitch_login),
            None,
        )

        if current is None:
            return NotificationOutcome.STALE
        _login, title, viewers, game_name = current
        if viewers is None:
            raise RuntimeError("queued live sample is not ready")
        if not await self._viewer_allows_private_alert(
            job.chat_id, job.twitch_login, title, game_name,
        ):
            return NotificationOutcome.STALE
        if await self._private_alert_in_quiet_hours(job.chat_id, job.twitch_login):
            raise NotificationRetryAfter(60.0)
        include_track_link = await self._db.is_telegram_channel(job.chat_id)
        last_end = await self._db.get_last_stream_end(job.chat_id, job.twitch_login)
        message_id = await self._notify(
            job.chat_id, job.twitch_login, title, viewers, game_name,
            _build_return_note(last_end),
            include_track_link=include_track_link,
            direct=True, logical_stream_id=job.logical_stream_id,
        )
        if message_id is None:
            if job.chat_id > 0 and not await self._db.is_personal_channel_active(
                job.chat_id, job.twitch_login,
            ):
                return NotificationOutcome.STALE
            raise RuntimeError("queued Telegram send returned no message")
        return await self._attach_queued_post(job, message_id)

    async def _attach_queued_post(self, job: NotificationJob, message_id: int) -> NotificationOutcome:
        if not await self._db.set_live_message_if_current(
            job.chat_id, job.twitch_login, job.logical_stream_id, message_id
        ):
            current = await self._db.get_live_post_state(job.chat_id, job.twitch_login)
            if current is not None and current.message_id == message_id:
                return NotificationOutcome.STALE
            try:
                await self._bot.delete_message(job.chat_id, message_id)
            except Exception as error:
                logger.warning("Не удалось удалить устаревший queued post: %s", type(error).__name__)
            return NotificationOutcome.STALE
        return NotificationOutcome.SENT

    async def _send_queued_reminder(self, job: NotificationJob) -> NotificationOutcome:
        now = self._reminder_clock()
        if not await self._viewer_reminders.ready_for_delivery(job, now=now):
            return NotificationOutcome.STALE
        login = html.escape(job.twitch_login)
        link = html.escape(f"https://www.twitch.tv/{job.twitch_login}", quote=True)
        text = f"<b>{login}</b> ещё в эфире.\n<a href=\"{link}\">Смотреть эфир</a>"
        if not await self._viewer_reminders.begin_delivery(
            job, now=self._reminder_clock(),
        ):
            return NotificationOutcome.STALE
        try:
            await self._bot.send_message(
                job.chat_id, text, parse_mode="HTML", disable_web_page_preview=True,
            )
        except TelegramRetryAfter:
            await self._viewer_reminders.mark_retryable(
                job, now=self._reminder_clock(),
            )
            raise
        except TelegramNetworkError:
            await self._viewer_reminders.mark_unknown(job, now=self._reminder_clock())
            return NotificationOutcome.STALE
        except (TelegramBadRequest, TelegramForbiddenError):
            await self._viewer_reminders.mark_suppressed(job, now=self._reminder_clock())
            return NotificationOutcome.STALE
        await self._viewer_reminders.mark_sent(job, now=self._reminder_clock())
        return NotificationOutcome.SENT

    async def _restore_paused_media(
        self,
        candidates: list[tuple[int, str, str, int]],
        live_streams: dict[str, StreamInfo],
        now: float,
    ) -> None:
        for chat_id, login, logical_stream_id, message_id in candidates:
            try:
                stream = live_streams.get(login)
                if stream is None or not await self._photo_fallback_due(chat_id, login):
                    continue
                photo_url = stream_thumbnail.build_url(
                    stream.thumbnail_url, int(now // stream_thumbnail.REFRESH_SECONDS),
                )
                if photo_url is None:
                    continue
                if self._telegram_send_budget is not None:
                    await self._telegram_send_budget.wait_turn(normal=False)
                result = await self._refresh_thumbnail(
                    chat_id, message_id, login, logical_stream_id,
                    stream.title or "(без названия)", stream.viewer_count,
                    stream.game_name or None, None, photo_url,
                )
                if (
                    result.status is LivePostMediaStatus.RETRY_LATER
                    and result.retry_after is not None
                    and self._telegram_send_budget is not None
                ):
                    self._telegram_send_budget.defer_preview(result.retry_after)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning("Paused media cleanup пропущен: %s", type(error).__name__)

    async def _send_queued_category_change(self, job: NotificationJob) -> NotificationOutcome:
        if job.chat_id <= 0 or not job.category_transition_id or self._category_alert_store is None:
            return NotificationOutcome.STALE
        now = time.time()
        transition = await self._category_alert_store.ready_for_delivery(
            job.chat_id, job.twitch_login, job.category_transition_id, now=now,
        )
        if transition is None or transition.logical_stream_id != job.logical_stream_id:
            return NotificationOutcome.STALE
        remaining = await self._category_alert_store.cooldown_remaining(
            job.chat_id, transition, now=now,
        )
        if remaining > 0:
            raise NotificationRetryAfter(remaining)
        title = html.escape(transition.to_category_name or "новая категория")
        login = html.escape(job.twitch_login)
        link = html.escape(f"https://www.twitch.tv/{job.twitch_login}", quote=True)
        text = f"<b>{login}</b> сменил категорию на <b>{title}</b>.\n<a href=\"{link}\">Смотреть эфир</a>"
        await self._bot.send_message(
            job.chat_id, text, parse_mode="HTML", disable_web_page_preview=True,
        )
        await self._category_alert_store.record_success(
            job.chat_id, transition.transition_id, now=time.time(),
        )
        return NotificationOutcome.SENT

    async def _send_queued_live_update(
        self, job: NotificationJob
    ) -> NotificationOutcome:
        live = await self._db.get_live_state(job.chat_id, job.twitch_login)
        state = await self._db.get_live_post_state(job.chat_id, job.twitch_login)
        if (
            state is None or not state.notify_enabled
            or not live[0] or live[1] != job.logical_stream_id
            or state.logical_stream_id != job.logical_stream_id
            or state.message_id != job.payload_version
        ):
            return NotificationOutcome.STALE
        current = next(
            (row for row in await self._db.list_live_channels(
                job.chat_id, twitch_login=job.twitch_login
            ) if row[0] == job.twitch_login),
            None,
        )
        if current is None or current[2] is None:
            raise RuntimeError("queued live update sample is not ready")
        _login, title, viewers, game_name = current
        return_note = _build_return_note(
            await self._db.get_last_stream_end(job.chat_id, job.twitch_login)
        )
        include_track_link = await self._db.is_telegram_channel(job.chat_id)
        result = await self._edit(
            job.chat_id, state.message_id, job.twitch_login,
            job.logical_stream_id, title, viewers, game_name, return_note,
            include_track_link=include_track_link,
            require_live=True,
            propagate_retry_after=True,
        )
        if result is LivePostUpdateResult.STALE_TARGET:
            return NotificationOutcome.STALE
        if result is LivePostUpdateResult.RETRY_LATER:
            raise RuntimeError("queued live edit retry later")
        if result is LivePostUpdateResult.REPLACE_REQUIRED:
            replacement = await self._replace_live_post_if_current(
                job.chat_id, job.twitch_login, job.logical_stream_id,
                state.message_id, title, viewers, game_name, return_note,
                include_track_link=include_track_link, queued_job=job,
            )
            if replacement is None:
                raise RuntimeError("queued live replacement retry later")
            return (
                NotificationOutcome.SENT if replacement != state.message_id
                else NotificationOutcome.STALE
            )
        if result is not LivePostUpdateResult.UPDATED:
            raise NotificationTerminalError("queued live edit rejected")
        if (job.chat_id > 0 or include_track_link) and job.media_url and state.message_kind != "video":
            media_result = await self._refresh_thumbnail(
                job.chat_id, state.message_id, job.twitch_login,
                job.logical_stream_id, title, viewers, game_name,
                return_note, job.media_url, propagate_retry_after=True,
                require_live=True,
            )
            if media_result.status is LivePostMediaStatus.RETRY_LATER:
                raise RuntimeError("queued thumbnail retry later")
            if media_result.status is LivePostMediaStatus.STALE_TARGET:
                return NotificationOutcome.STALE
        return NotificationOutcome.SENT

    async def _send_queued_offline_cleanup(
        self, job: NotificationJob
    ) -> NotificationOutcome:
        state = await self._db.get_offline_cleanup_state(job.chat_id, job.twitch_login)
        if (
            state is None or state.logical_stream_id != job.logical_stream_id
            or state.message_id != job.payload_version
            or (job.chat_id > 0 and state.ended)
        ):
            return NotificationOutcome.STALE
        remaining = state.offline_since + OFFLINE_GRACE_SECONDS - time.time()
        if remaining > 0:
            raise NotificationRetryAfter(remaining)
        if job.chat_id > 0:
            title, game_name = await self._db.get_live_post_details(
                job.chat_id, job.twitch_login
            )
            result = await self._edit_private_ended(
                job.chat_id, state.message_id, job.twitch_login,
                state.logical_stream_id, title or "(без названия)", game_name,
            )
            if result is LivePostUpdateResult.STALE_TARGET:
                return NotificationOutcome.STALE
            if result is LivePostUpdateResult.RETRY_LATER:
                raise RuntimeError("offline edit retry later")
            if result is not LivePostUpdateResult.UPDATED:
                raise NotificationTerminalError("offline edit rejected")
            marked = await self._db.mark_live_post_ended_if_current(
                job.chat_id, job.twitch_login,
                state.logical_stream_id, state.message_id,
            )
            if marked and state.stats_sent:
                await self._db.clear_finished_session(job.chat_id, job.twitch_login)
            return NotificationOutcome.SENT if marked else NotificationOutcome.STALE

        async with self._live_post_updater.serialized(job.chat_id, state.message_id):
            state = await self._db.get_offline_cleanup_state(
                job.chat_id, job.twitch_login
            )
            if (
                state is None or state.logical_stream_id != job.logical_stream_id
                or state.message_id != job.payload_version
            ):
                return NotificationOutcome.STALE
            try:
                await self._bot.delete_message(job.chat_id, state.message_id)
            except (TelegramBadRequest, TelegramForbiddenError):
                # Сохраняем прежнее правило: недоступный публичный пост больше
                # не требует локального указателя и повторной попытки удаления.
                pass
            cleared = await self._db.clear_live_message_if_current(
                job.chat_id, job.twitch_login,
                state.logical_stream_id, state.message_id,
            )
            if cleared and state.stats_sent:
                await self._db.clear_finished_session(job.chat_id, job.twitch_login)
            return NotificationOutcome.SENT if cleared else NotificationOutcome.STALE

    async def _digest_eligible(self, chat_id: int, login: str) -> bool:
        """Собирать ли это уведомление в сводку вместо отдельного сообщения.

        Сводка — только для личных чатов и только когда канал не выбран для
        живого видео: избранные каналы продолжают приходить отдельно. Проверяем
        именно выбор и подписку: идентификатор нового эфира записывается позже,
        и решение по нему ошибочно отправляло избранный канал в сводку.
        """
        if not self._notification_digest_enabled or chat_id <= 0:
            return False
        try:
            if await self._db.has_active_video_selection(chat_id, login):
                return False
        except Exception:
            # Не смогли проверить — ведём себя как раньше, отдельным сообщением.
            return False
        return True

    def _build_digest_message(
        self, entries: list[tuple[int, str, str, str | None, int]], total: int
    ) -> tuple[str, InlineKeyboardMarkup]:
        shown = entries[: self._notification_digest_max_lines]
        lines = []
        for _entry_id, login, _title, game_name, viewer_count in shown:
            details = []
            if game_name:
                details.append(html.escape(str(game_name)))
            if viewer_count:
                details.append(f"{viewer_count} зрителей")
            line = f"• {html.escape(login)}"
            if details:
                line += ": " + " · ".join(details)
            lines.append(line)
        text = f"🔴 Сейчас в эфире: {total}\n" + "\n".join(lines)
        hidden = total - len(shown)
        if hidden > 0:
            text += f"\nи ещё {hidden}"
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=f"Смотреть {login}",
                        url=f"https://www.twitch.tv/{login}",
                    )
                ]
                for _entry_id, login, _title, _game_name, _viewers in shown
            ]
        )
        return text, keyboard

    async def _flush_notification_digests(
        self, now: float, *, unknown: set[str] | None = None,
    ) -> None:
        """Отправляет накопленные сводки: несколько каналов одним сообщением."""
        if not self._notification_digest_enabled:
            return
        chat_ids = await self._db.list_due_notification_digests(
            now=now, window_seconds=self._notification_digest_window
        )
        for chat_id in chat_ids:
            if self._telegram_send_budget is not None:
                await self._telegram_send_budget.wait_turn(normal=True)
            active = {row[0] for row in await self._db.list_personal_channel_status(chat_id)
                      if not row[4]}
            entries = []
            suppressed = []
            for row in await self._db.active_digest_entries(chat_id):
                _, login, title, game, _, live = row
                if unknown and login in unknown:
                    continue
                if (not live or login not in active
                        or not await self._viewer_allows_private_alert(chat_id, login, title, game)):
                    suppressed.append(row[0])
                elif not await self._private_alert_in_quiet_hours(chat_id, login):
                    entries.append(row[:5])
            await self._db.mark_notification_digest_sent(suppressed, now=now)
            if not entries:
                continue
            text, keyboard = self._build_digest_message(entries, len(entries))
            sent = await self._tg_call(
                lambda: self._bot.send_message(chat_id, text, reply_markup=keyboard),
                f"Сводка уведомлений в {mask_chat_id(chat_id)}",
                permanent_failure_is_success=True,
            )
            if sent is None:
                # Блокировка бота или удалённый чат: копить дальше бессмысленно.
                await self._db.drop_notification_digest_chat(chat_id)
                continue
            if sent is _FAILED:
                continue
            await self._db.mark_notification_digest_sent(
                [row[0] for row in entries], now=now
            )

    async def _notify(
        self,
        chat_id: int,
        login: str,
        title: str,
        viewer_count: int,
        game_name: str | None = None,
        return_note: str | None = None,
        *,
        silent: bool = False,
        include_track_link: bool = False,
        direct: bool = False,
        respect_viewer_filter: bool = True,
        stream: StreamInfo | None = None,
        logical_stream_id: str | None = None,
    ) -> int | None:
        if chat_id > 0 and not await self._db.is_personal_channel_active(chat_id, login):
            return None
        if respect_viewer_filter and not await self._viewer_allows_private_alert(
            chat_id, login, title, game_name,
        ):
            return None
        if not include_track_link:
            if chat_id > 0:
                text = await self._build_private_live_text(
                    login, title, game_name, viewer_count, return_note
                )
            else:
                text = await self._build_live_text(
                    login, title, game_name, viewer_count, return_note,
                    include_track_link=False,
                    is_channel=False,
                )
        else:
            text = await self._build_live_text(
                login, title, game_name, viewer_count, return_note,
                include_track_link=include_track_link,
                is_channel=include_track_link,
            )
        keyboard = await self._build_keyboard(login)
        base_content = LivePostContent(html=text, reply_markup=keyboard)

        async def send():
            if chat_id > 0 and not await self._db.is_personal_channel_active(chat_id, login):
                return None
            if await self._private_alert_in_quiet_hours(chat_id, login):
                if direct:
                    raise NotificationRetryAfter(60.0)
                return None
            # Queue/rate-limit waits can outlive a Plus grant. Resolve the current
            # template at the actual Telegram dispatch boundary.
            content = await self._with_streamer_template(chat_id, login, base_content, stream=stream)
            if chat_id > 0 and not await self._db.is_personal_channel_active(chat_id, login):
                return None
            if await self._private_alert_in_quiet_hours(chat_id, login):
                if direct:
                    raise NotificationRetryAfter(60.0)
                return None
            if not direct and self._send_retry.get(chat_id, 0) > time.time():
                return None
            attempt = None
            if logical_stream_id is not None:
                attempt, recovered = await self._db.begin_live_send(chat_id, login, logical_stream_id)
                if attempt is None:
                    if recovered is None and direct:
                        raise NotificationTerminalError("unconfirmed go-live")
                    return recovered
            try:
                result = await self._bot.send_message(
                    chat_id, content.html, reply_markup=content.reply_markup,
                    disable_web_page_preview=True, disable_notification=silent,
                )
            except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter, ClientConnectorError) as error:
                if isinstance(error, TelegramRetryAfter) and not direct:
                    self._send_retry[chat_id] = time.time() + error.retry_after
                if attempt is not None:
                    await self._db.finish_live_send(attempt, None)
                raise
            except (TelegramNetworkError, TelegramServerError, TimeoutError) as error:
                if direct and isinstance(self._live_post_updater, LivePostUpdater):
                    self._live_post_updater.record_telegram_error(error)
                if isinstance(error.__cause__, ClientConnectorError):
                    if attempt is not None:
                        await self._db.finish_live_send(attempt, None)
                elif direct:
                    raise NotificationTerminalError("unconfirmed go-live") from error
                raise
            if attempt is not None:
                await self._db.finish_live_send(attempt, result.message_id)
            return result.message_id
        message = (
            await send() if direct else await self._tg_call(
                send,
                f"Отправка поста о старте стрима в {mask_chat_id(chat_id)}",
                unavailable_chat_id=chat_id,
            )
        )
        if message is _FAILED or message is None:
            return None
        return message

    async def _edit_private_ended(
        self,
        chat_id: int,
        message_id: int,
        login: str,
        logical_stream_id: str,
        title: str,
        game_name: str | None,
    ) -> LivePostUpdateResult:
        async def build_content() -> LivePostContent:
            return LivePostContent(
                html=await self._build_private_live_text(
                    login, title, game_name, 0, ended=True
                ),
                reply_markup=await self._build_keyboard(login, ended=True),
            )

        return await self._live_post_updater.update_content(
            target=LivePostTarget(
                chat_id=chat_id,
                twitch_login=login,
                logical_stream_id=logical_stream_id,
                message_id=message_id,
            ),
            build_content=build_content,
            require_live=False,
        )

    async def _refresh_thumbnail(
        self,
        chat_id: int,
        message_id: int,
        login: str,
        logical_stream_id: str,
        title: str,
        viewer_count: int,
        game_name: str | None,
        return_note: str | None,
        image_url: str,
        *, propagate_retry_after: bool = False,
        require_live: bool | None = None,
        stream: StreamInfo | None = None,
    ):
        target = LivePostTarget(
            chat_id=chat_id,
            twitch_login=login,
            logical_stream_id=logical_stream_id,
            message_id=message_id,
        )
        include_track_link = await self._db.is_telegram_channel(chat_id)
        content = lambda: self._live_post_content(
            login,
            title,
            game_name,
            viewer_count,
            return_note,
            include_track_link=include_track_link,
            private_chat=chat_id > 0,
            chat_id=chat_id,
            stream=stream,
        )
        state = await self._db.get_live_post_state(chat_id, login)
        if state is not None and (
            state.message_kind == "animation"
            or (
                state.message_kind == "photo"
                and state.media_transition_pending
                and state.media_transition_target_kind == "animation"
            )
        ):
            observer = self._preview_observer
            # Нехватка места в захвате не должна подменять уже показанное видео
            # фото: человек видит это как поломку. Фото возвращаем только тогда,
            # когда анимации по этому стриму ещё не было.
            capacity_fallback = bool(
                state.message_kind != "animation"
                and observer is not None
                and hasattr(observer, "photo_fallback_needed")
                and observer.photo_fallback_needed(login)
            )
            return await self._live_post_updater.restore_photo(
                target=target, photo_url=image_url, build_content=content,
                allow_active_video_fallback=capacity_fallback,
                propagate_retry_after=propagate_retry_after,
            )
        return await self._live_post_updater.apply_photo(
            target=target,
            photo_url=image_url,
            build_content=content,
            propagate_retry_after=propagate_retry_after,
            require_live=require_live,
        )

    async def _photo_fallback_due(self, chat_id: int, login: str) -> bool:
        state = await self._db.get_live_post_state(chat_id, login)
        if state is None or not (
            state.message_kind == "animation"
            or (
                state.message_kind == "photo"
                and state.media_transition_pending
                and state.media_transition_target_kind == "animation"
            )
        ):
            return False
        destination = await self._db.get_preview_destination_state(chat_id, login)
        if destination is None or not destination.preview_enabled or not destination.notify_enabled:
            return True
        if state.message_kind == "animation":
            # Видео уже показано: из-за нехватки места назад к фото не откатываем.
            return False
        observer = self._preview_observer
        return bool(
            observer is not None
            and hasattr(observer, "photo_fallback_needed")
            and observer.photo_fallback_needed(login)
        )

    async def _edit(
        self,
        chat_id: int,
        message_id: int,
        login: str,
        logical_stream_id: str,
        title: str,
        viewer_count: int,
        game_name: str | None = None,
        return_note: str | None = None,
        *,
        include_track_link: bool = False,
        require_live: bool | None = None,
        propagate_retry_after: bool = False,
        stream: StreamInfo | None = None,
    ) -> LivePostUpdateResult:
        """Обновляет current post и сохраняет типизированную lifecycle-семантику."""
        return await self._live_post_updater.update_content(
            target=LivePostTarget(
                chat_id=chat_id,
                twitch_login=login,
                logical_stream_id=logical_stream_id,
                message_id=message_id,
            ),
            build_content=lambda: self._live_post_content(
                login,
                title,
                game_name,
                viewer_count,
                return_note,
                include_track_link=include_track_link,
                private_chat=chat_id > 0,
                chat_id=chat_id,
                stream=stream,
            ),
            require_live=require_live,
            propagate_retry_after=propagate_retry_after,
        )

    async def _live_post_content(
        self,
        login: str,
        title: str,
        game_name: str | None,
        viewer_count: int,
        return_note: str | None,
        *,
        include_track_link: bool,
        private_chat: bool = False,
        chat_id: int | None = None,
        stream: StreamInfo | None = None,
    ) -> LivePostContent:
        if private_chat:
            content = LivePostContent(
                html=await self._build_private_live_text(
                    login, title, game_name, viewer_count, return_note
                ),
                reply_markup=await self._build_keyboard(login),
            )
        else:
            content = LivePostContent(
                html=await self._build_live_text(
                    login, title, game_name, viewer_count, return_note,
                    include_track_link=include_track_link,
                    is_channel=include_track_link,
                ),
                reply_markup=await self._build_keyboard(login),
            )
        return await self._with_streamer_template(chat_id, login, content, stream=stream)

    async def _with_streamer_template(
        self, chat_id: int | None, login: str, content: LivePostContent,
        *, stream: StreamInfo | None = None,
    ) -> LivePostContent:
        if chat_id is None or chat_id >= 0 or (stream is not None and not stream.broadcaster_id):
            return content
        template = await self._db.get_active_streamer_template_for_destination(
            chat_id, login, observed_broadcaster_id=stream.broadcaster_id if stream else None,
        )
        return compose_streamer_post(content, template) if template else content

    async def build_preview_content(
        self,
        observation: PreviewObservation,
        destination: PreviewDestinationState,
    ) -> LivePostContent:
        return await self._live_post_content(
            observation.twitch_login,
            observation.title,
            observation.game_name,
            observation.viewer_count,
            _build_return_note(destination.last_stream_ended_at),
            include_track_link=destination.include_track_link,
            private_chat=(destination.chat_id > 0 and not destination.include_track_link),
            chat_id=destination.chat_id,
        )

    async def _replace_live_post_if_current(
        self,
        chat_id: int,
        login: str,
        logical_stream_id: str,
        message_id: int,
        title: str,
        viewer_count: int,
        game_name: str | None,
        return_note: str | None,
        *,
        include_track_link: bool,
        stream: StreamInfo | None = None,
        queued_job: NotificationJob | None = None,
    ) -> int | None:
        async with self._live_post_updater.serialized(chat_id, message_id):
            state = await self._db.get_live_post_state(chat_id, login)
            if (
                state is None
                or state.logical_stream_id != logical_stream_id
                or state.message_id != message_id
            ):
                return state.message_id if state is not None else None
            try:
                await self._bot.delete_message(chat_id, message_id)
            except (TelegramForbiddenError, TelegramBadRequest):
                pass
            except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter, TimeoutError):
                return message_id
            if not await self._db.clear_live_message_if_current(
                chat_id, login, logical_stream_id, message_id
            ):
                return None
            replacement = await self._notify(
                chat_id,
                login,
                title,
                viewer_count,
                game_name,
                return_note,
                silent=True,
                include_track_link=include_track_link,
                respect_viewer_filter=False,
                stream=stream, logical_stream_id=logical_stream_id,
            )
            if replacement is not None and queued_job is not None:
                if await self._attach_queued_post(queued_job, replacement) is NotificationOutcome.STALE:
                    return message_id
            return replacement
