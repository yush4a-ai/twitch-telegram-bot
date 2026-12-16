from __future__ import annotations

import asyncio
import inspect
import logging
import math
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable, TypeAlias

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramServerError,
    TelegramRetryAfter,
)
from aiogram.types import FSInputFile, InlineKeyboardMarkup, InputMediaAnimation, InputMediaPhoto

from .database import Database, LivePostState
from .logging_utils import mask_chat_id


logger = logging.getLogger(__name__)

CAPTION_UTF16_LIMIT = 1024


class LivePostUpdateResult(Enum):
    UPDATED = "updated"
    RETRY_LATER = "retry_later"
    REPLACE_REQUIRED = "replace_required"
    KEEP_EXISTING = "keep_existing"
    STALE_TARGET = "stale_target"
    CONTENT_TOO_LONG = "content_too_long"


class LivePostMediaStatus(Enum):
    APPLIED = "applied"
    RETRY_LATER = "retry_later"
    SKIPPED_DISABLED = "skipped_disabled"
    STALE_TARGET = "stale_target"
    MESSAGE_MISSING = "message_missing"
    CAPTION_TOO_LONG = "caption_too_long"
    INVALID_MEDIA = "invalid_media"
    REJECTED = "rejected"
    STATE_CONFLICT = "state_conflict"


@dataclass(frozen=True)
class LivePostMediaResult:
    status: LivePostMediaStatus
    file_id: str | None = None
    retry_after: float | None = None


@dataclass(frozen=True)
class LivePostTarget:
    chat_id: int
    twitch_login: str
    logical_stream_id: str
    message_id: int


@dataclass(frozen=True)
class LivePostContent:
    html: str
    reply_markup: InlineKeyboardMarkup | None


@dataclass(frozen=True)
class LocalAnimation:
    path: str | Path
    duration_seconds: float
    filename: str | None = None


@dataclass(frozen=True)
class TelegramAnimation:
    file_id: str
    duration_seconds: float


AnimationInput: TypeAlias = LocalAnimation | TelegramAnimation
ContentFactory: TypeAlias = Callable[
    [], LivePostContent | Awaitable[LivePostContent]
]
PhysicalStreamGuard: TypeAlias = Callable[[], bool | Awaitable[bool]]


@dataclass
class _LockEntry:
    lock: asyncio.Lock
    references: int = 0


class _EditOutcome(Enum):
    APPLIED = "applied"
    RETRY_LATER = "retry_later"
    MISSING = "missing"
    TEXT_MISMATCH = "text_mismatch"
    KIND_MISMATCH = "kind_mismatch"
    REJECTED = "rejected"


def _error_text(error: BaseException) -> str:
    return str(error).lower()


def _is_not_modified(error: BaseException) -> bool:
    return "message is not modified" in _error_text(error)


def _is_missing(error: BaseException) -> bool:
    return "message to edit not found" in _error_text(error)


def _is_text_kind_mismatch(error: BaseException) -> bool:
    return "there is no text in the message to edit" in _error_text(error)


def _is_caption_kind_mismatch(error: BaseException) -> bool:
    text = _error_text(error)
    return any(
        marker in text
        for marker in (
            "message is not a media message",
            "there is no caption in the message to edit",
            "message has no caption",
        )
    )


def _is_invalid_media(error: BaseException) -> bool:
    text = _error_text(error)
    return any(
        marker in text
        for marker in (
            "wrong file identifier",
            "media_invalid",
            "invalid media",
            "invalid video",
            "invalid animation",
            "failed to get http url content",
        )
    )


def _caption_fits(raw_html: str) -> bool:
    return len(raw_html.encode("utf-16-le")) // 2 <= CAPTION_UTF16_LIMIT


class LivePostUpdater:
    """Сериализует и редактирует live-post, не управляя send/delete lifecycle."""

    def __init__(self, bot: Bot, db: Database | None = None) -> None:
        self._bot = bot
        self._db = db
        self._lock_registry: dict[tuple[int, int], _LockEntry] = {}
        self._lock_registry_guard = asyncio.Lock()
        self.last_telegram_error: tuple[float, str] | None = None

    def record_telegram_error(self, error: BaseException) -> None:
        self.last_telegram_error = (time.time(), type(error).__name__)

    @property
    def active_lock_count(self) -> int:
        return len(self._lock_registry)

    @asynccontextmanager
    async def serialized(self, chat_id: int, message_id: int):
        key = (chat_id, message_id)
        async with self._lock_registry_guard:
            entry = self._lock_registry.get(key)
            if entry is None:
                entry = _LockEntry(asyncio.Lock())
                self._lock_registry[key] = entry
            entry.references += 1

        acquired = False
        try:
            await entry.lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                entry.lock.release()
            async with self._lock_registry_guard:
                entry.references -= 1
                if entry.references == 0:
                    self._lock_registry.pop(key, None)

    async def update_content(
        self,
        *,
        target: LivePostTarget,
        build_content: ContentFactory,
        require_live: bool | None = None,
        propagate_retry_after: bool = False,
    ) -> LivePostUpdateResult:
        db = self._require_db()
        async with self.serialized(target.chat_id, target.message_id):
            state = await db.get_live_post_state(
                target.chat_id, target.twitch_login
            )
            if not self._is_current(state, target, require_live=require_live):
                return LivePostUpdateResult.STALE_TARGET

            content = await self._build_content(build_content)
            state = await db.get_live_post_state(
                target.chat_id, target.twitch_login
            )
            if not self._is_current(state, target, require_live=require_live):
                return LivePostUpdateResult.STALE_TARGET
            if state.media_transition_pending:
                return await self._reconcile_pending_locked(
                    target, content, propagate_retry_after=propagate_retry_after,
                    require_live=require_live,
                )
            if state.message_kind == "text":
                outcome = await self._edit_text(
                    target, content, propagate_retry_after=propagate_retry_after
                )
            elif state.message_kind in {"photo", "video", "animation"}:
                if not _caption_fits(content.html):
                    return LivePostUpdateResult.CONTENT_TOO_LONG
                outcome = await self._edit_caption(
                    target, content, propagate_retry_after=propagate_retry_after
                )
            else:
                logger.warning(
                    "Неизвестный kind live-post %r для %s",
                    state.message_kind,
                    mask_chat_id(target.chat_id),
                )
                return LivePostUpdateResult.KEEP_EXISTING
            return self._update_result(outcome, require_live=require_live)

    async def apply_photo(
        self,
        *,
        target: LivePostTarget,
        photo_url: str,
        build_content: ContentFactory,
        propagate_retry_after: bool = False,
        require_live: bool | None = None,
    ) -> LivePostMediaResult:
        # Lightweight thumbnail path; never starts capture/render work.
        db = self._require_db()
        async with self.serialized(target.chat_id, target.message_id):
            state = await db.get_live_post_state(target.chat_id, target.twitch_login)
            if not self._is_current(state, target, require_live=require_live):
                return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
            if not state.notify_enabled:
                return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)
            if state.media_transition_pending or state.message_kind not in {"text", "photo"}:
                return LivePostMediaResult(LivePostMediaStatus.STATE_CONFLICT)

            content = await self._build_content(build_content)
            if not _caption_fits(content.html):
                return LivePostMediaResult(LivePostMediaStatus.CAPTION_TOO_LONG)
            state = await db.get_live_post_state(target.chat_id, target.twitch_login)
            if not self._is_current(state, target, require_live=require_live):
                return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
            if not state.notify_enabled:
                return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)
            if state.media_transition_pending or state.message_kind not in {"text", "photo"}:
                return LivePostMediaResult(LivePostMediaStatus.STATE_CONFLICT)

            media = InputMediaPhoto(
                media=photo_url, caption=content.html, parse_mode="HTML"
            )
            try:
                await self._bot.edit_message_media(
                    chat_id=target.chat_id,
                    message_id=target.message_id,
                    media=media,
                    reply_markup=content.reply_markup,
                )
            except TelegramRetryAfter as error:
                if propagate_retry_after:
                    raise
                return LivePostMediaResult(
                    LivePostMediaStatus.RETRY_LATER, retry_after=float(error.retry_after),
                )
            except (TelegramNetworkError, TelegramServerError, TimeoutError) as error:
                self.record_telegram_error(error)
                return LivePostMediaResult(LivePostMediaStatus.RETRY_LATER)
            except TelegramBadRequest as error:
                if not _is_not_modified(error):
                    if _is_missing(error):
                        return LivePostMediaResult(LivePostMediaStatus.MESSAGE_MISSING)
                    if _is_invalid_media(error):
                        return LivePostMediaResult(LivePostMediaStatus.INVALID_MEDIA)
                    return LivePostMediaResult(LivePostMediaStatus.REJECTED)
            except TelegramForbiddenError:
                return LivePostMediaResult(LivePostMediaStatus.REJECTED)

            updated = await db.set_live_message_kind_if_current(
                target.chat_id,
                target.twitch_login,
                target.logical_stream_id,
                target.message_id,
                "photo",
                False,
            )
            return LivePostMediaResult(
                LivePostMediaStatus.APPLIED
                if updated
                else LivePostMediaStatus.STATE_CONFLICT
            )

    async def apply_animation(
        self,
        *,
        target: LivePostTarget,
        animation: AnimationInput,
        is_current_physical_stream: PhysicalStreamGuard,
        build_content: ContentFactory,
    ) -> LivePostMediaResult:
        db = self._require_db()

        async def effective_media_enabled() -> bool:
            destination = await db.get_preview_destination_state(
                target.chat_id, target.twitch_login,
            )
            return bool(
                destination is not None and destination.preview_enabled
                and destination.notify_enabled and destination.is_live
                and destination.logical_stream_id == target.logical_stream_id
                and destination.message_id == target.message_id
            )

        async with self.serialized(target.chat_id, target.message_id):
            state = await db.get_live_post_state(
                target.chat_id, target.twitch_login
            )
            if not self._is_current(state, target):
                return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
            if not self._media_enabled(state):
                return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)
            if not await effective_media_enabled():
                return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)
            if not await self._guard_is_current(is_current_physical_stream):
                return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)

            content = await self._build_content(build_content)
            if not _caption_fits(content.html):
                return LivePostMediaResult(LivePostMediaStatus.CAPTION_TOO_LONG)

            state = await db.get_live_post_state(
                target.chat_id, target.twitch_login
            )
            if not self._is_current(state, target):
                return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
            if not self._media_enabled(state):
                return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)
            if not await effective_media_enabled():
                return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)
            if not await self._guard_is_current(is_current_physical_stream):
                return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
            state = await db.get_live_post_state(
                target.chat_id, target.twitch_login
            )
            if not self._is_current(state, target):
                return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
            if not self._media_enabled(state):
                return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)

            if state.media_transition_pending:
                try:
                    reconciled = await self._reconcile_pending_locked(
                        target, content, propagate_retry_after=True,
                    )
                except TelegramRetryAfter as error:
                    return LivePostMediaResult(
                        LivePostMediaStatus.RETRY_LATER, retry_after=float(error.retry_after),
                    )
                if reconciled is not LivePostUpdateResult.UPDATED:
                    return LivePostMediaResult(
                        self._media_status_from_reconciliation(reconciled)
                    )
                state = await db.get_live_post_state(
                    target.chat_id, target.twitch_login
                )
                if not self._is_current(state, target):
                    return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
                if not self._media_enabled(state):
                    return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)
                if not await self._guard_is_current(is_current_physical_stream):
                    return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
                state = await db.get_live_post_state(
                    target.chat_id, target.twitch_login
                )
                if not self._is_current(state, target):
                    return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
                if not self._media_enabled(state):
                    return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)

            first_transition = state.message_kind != "animation" and not state.media_transition_pending
            if first_transition and not await db.begin_animation_transition(
                target.chat_id,
                target.twitch_login,
                target.logical_stream_id,
                target.message_id,
            ):
                return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
            if first_transition:
                if not await self._guard_is_current(is_current_physical_stream):
                    await self._clear_pending(target)
                    return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
                state = await db.get_live_post_state(
                    target.chat_id, target.twitch_login
                )
                if not self._is_current(state, target):
                    return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
                if not self._media_enabled(state):
                    await self._clear_pending(target)
                    return LivePostMediaResult(
                        LivePostMediaStatus.SKIPPED_DISABLED
                    )
                if not state.media_transition_pending:
                    return LivePostMediaResult(LivePostMediaStatus.STATE_CONFLICT)

            media_input: FSInputFile | str
            if isinstance(animation, LocalAnimation):
                media_input = FSInputFile(
                    animation.path, filename=animation.filename or "preview.mp4"
                )
            elif isinstance(animation, TelegramAnimation):
                media_input = animation.file_id
            else:
                if first_transition:
                    await self._clear_pending(target)
                raise TypeError(f"Unsupported animation input: {type(animation)!r}")

            duration_seconds = animation.duration_seconds
            if not math.isfinite(duration_seconds) or duration_seconds <= 0:
                if first_transition:
                    await self._clear_pending(target)
                raise ValueError("Animation duration must be finite and positive")

            media = InputMediaAnimation(
                media=media_input,
                caption=content.html,
                parse_mode="HTML",
                width=854,
                height=480,
                duration=math.ceil(duration_seconds),
            )
            if not await effective_media_enabled():
                if first_transition:
                    await self._clear_pending(target)
                return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)
            try:
                message = await self._bot.edit_message_media(
                    chat_id=target.chat_id,
                    message_id=target.message_id,
                    media=media,
                    reply_markup=content.reply_markup,
                )
            except TelegramRetryAfter as error:
                if first_transition:
                    await self._clear_pending(target)
                return LivePostMediaResult(
                    LivePostMediaStatus.RETRY_LATER, retry_after=float(error.retry_after),
                )
            except (TelegramNetworkError, TelegramServerError, TimeoutError) as error:
                self.record_telegram_error(error)
                return LivePostMediaResult(LivePostMediaStatus.RETRY_LATER)
            except TelegramBadRequest as error:
                if _is_not_modified(error):
                    if state.message_kind == "animation" and not state.media_transition_pending:
                        if not await db.finish_animation_transition(
                            target.chat_id,
                            target.twitch_login,
                            target.logical_stream_id,
                            target.message_id,
                        ):
                            return LivePostMediaResult(
                                LivePostMediaStatus.STATE_CONFLICT
                            )
                        return LivePostMediaResult(LivePostMediaStatus.APPLIED)
                    try:
                        reconciled = await self._reconcile_pending_locked(
                            target, content, propagate_retry_after=True,
                        )
                    except TelegramRetryAfter as error:
                        return LivePostMediaResult(
                            LivePostMediaStatus.RETRY_LATER, retry_after=float(error.retry_after),
                        )
                    state = await db.get_live_post_state(
                        target.chat_id, target.twitch_login
                    )
                    if (
                        reconciled is LivePostUpdateResult.UPDATED
                        and self._is_current(state, target)
                        and state.message_kind == "animation"
                        and not state.media_transition_pending
                    ):
                        return LivePostMediaResult(LivePostMediaStatus.APPLIED)
                    if reconciled is LivePostUpdateResult.RETRY_LATER:
                        return LivePostMediaResult(LivePostMediaStatus.RETRY_LATER)
                    if reconciled is LivePostUpdateResult.REPLACE_REQUIRED:
                        return LivePostMediaResult(
                            LivePostMediaStatus.MESSAGE_MISSING
                        )
                    if reconciled is LivePostUpdateResult.UPDATED and state.message_kind == "text":
                        return LivePostMediaResult(LivePostMediaStatus.STATE_CONFLICT)
                    return LivePostMediaResult(LivePostMediaStatus.RETRY_LATER)
                if first_transition:
                    await self._clear_pending(target)
                if _is_missing(error):
                    return LivePostMediaResult(LivePostMediaStatus.MESSAGE_MISSING)
                if _is_invalid_media(error):
                    return LivePostMediaResult(LivePostMediaStatus.INVALID_MEDIA)
                return LivePostMediaResult(LivePostMediaStatus.REJECTED)
            except TelegramForbiddenError:
                if first_transition:
                    await self._clear_pending(target)
                return LivePostMediaResult(LivePostMediaStatus.REJECTED)

            if not await db.finish_animation_transition(
                target.chat_id,
                target.twitch_login,
                target.logical_stream_id,
                target.message_id,
            ):
                return LivePostMediaResult(LivePostMediaStatus.STATE_CONFLICT)
            animation_message = getattr(message, "animation", None)
            file_id = getattr(animation_message, "file_id", None)
            return LivePostMediaResult(LivePostMediaStatus.APPLIED, file_id)

    async def restore_photo(
        self, *, target: LivePostTarget, photo_url: str,
        build_content: ContentFactory,
        allow_active_video_fallback: bool = False,
        propagate_retry_after: bool = False,
    ) -> LivePostMediaResult:
        """Replace an animation after its video right ends or capacity is unavailable."""
        db = self._require_db()
        if not photo_url.startswith("https://") or (
            target.chat_id <= 0 and not await db.is_telegram_channel(target.chat_id)
        ):
            return LivePostMediaResult(LivePostMediaStatus.INVALID_MEDIA)
        async with self.serialized(target.chat_id, target.message_id):
            state = await db.get_live_post_state(target.chat_id, target.twitch_login)
            if not self._is_current(state, target, require_live=True):
                return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
            if state.message_kind != "animation" and not (
                state.message_kind == "photo"
                and state.media_transition_pending
                and state.media_transition_target_kind == "animation"
            ):
                return LivePostMediaResult(LivePostMediaStatus.STATE_CONFLICT)
            destination = await db.get_preview_destination_state(target.chat_id, target.twitch_login)
            if destination is None or destination.logical_stream_id != target.logical_stream_id or destination.message_id != target.message_id:
                return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
            if destination.preview_enabled and destination.notify_enabled and not allow_active_video_fallback:
                return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)
            content = await self._build_content(build_content)
            if not _caption_fits(content.html):
                return LivePostMediaResult(LivePostMediaStatus.CAPTION_TOO_LONG)
            state = await db.get_live_post_state(target.chat_id, target.twitch_login)
            destination = await db.get_preview_destination_state(target.chat_id, target.twitch_login)
            if not self._is_current(state, target, require_live=True) or destination is None or destination.logical_stream_id != target.logical_stream_id or destination.message_id != target.message_id:
                return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
            if state.message_kind not in {"photo", "animation"} or (destination.preview_enabled and destination.notify_enabled and not allow_active_video_fallback):
                return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)
            if not state.media_transition_pending or state.media_transition_target_kind == "animation":
                if not await db.begin_photo_transition(
                    target.chat_id, target.twitch_login, target.logical_stream_id, target.message_id,
                ):
                    return LivePostMediaResult(LivePostMediaStatus.STATE_CONFLICT)
            elif state.media_transition_target_kind != "photo":
                return LivePostMediaResult(LivePostMediaStatus.STATE_CONFLICT)
            destination = await db.get_preview_destination_state(target.chat_id, target.twitch_login)
            state = await db.get_live_post_state(target.chat_id, target.twitch_login)
            if not self._is_current(state, target, require_live=True) or destination is None or destination.logical_stream_id != target.logical_stream_id or destination.message_id != target.message_id:
                await self._clear_pending(target)
                return LivePostMediaResult(LivePostMediaStatus.STALE_TARGET)
            if destination.preview_enabled and destination.notify_enabled and not allow_active_video_fallback:
                await self._clear_pending(target)
                return LivePostMediaResult(LivePostMediaStatus.SKIPPED_DISABLED)
            media = InputMediaPhoto(media=photo_url, caption=content.html, parse_mode="HTML")
            try:
                await self._bot.edit_message_media(
                    chat_id=target.chat_id, message_id=target.message_id,
                    media=media, reply_markup=content.reply_markup,
                )
            except (TelegramNetworkError, TelegramServerError, TimeoutError) as error:
                self.record_telegram_error(error)
                # Telegram may have applied the edit. Keep the pending marker for retry.
                return LivePostMediaResult(LivePostMediaStatus.RETRY_LATER)
            except TelegramRetryAfter as error:
                if propagate_retry_after:
                    raise
                return LivePostMediaResult(
                    LivePostMediaStatus.RETRY_LATER, retry_after=float(error.retry_after),
                )
            except TelegramBadRequest as error:
                if not _is_not_modified(error):
                    if _is_missing(error):
                        return LivePostMediaResult(LivePostMediaStatus.MESSAGE_MISSING)
                    if _is_invalid_media(error):
                        return LivePostMediaResult(LivePostMediaStatus.INVALID_MEDIA)
                    return LivePostMediaResult(LivePostMediaStatus.REJECTED)
            except TelegramForbiddenError:
                return LivePostMediaResult(LivePostMediaStatus.REJECTED)
            updated = await db.set_live_message_kind_if_current(
                target.chat_id, target.twitch_login, target.logical_stream_id,
                target.message_id, "photo", False,
            )
            return LivePostMediaResult(
                LivePostMediaStatus.APPLIED if updated else LivePostMediaStatus.STATE_CONFLICT,
            )

    async def update(
        self,
        *,
        chat_id: int,
        message_id: int,
        message_kind: str,
        text: str,
        reply_markup: InlineKeyboardMarkup | None,
    ) -> LivePostUpdateResult:
        """P2A-compatible text-only entry point for callers without durable target."""
        if message_kind != "text":
            raise ValueError(f"Unsupported message kind: {message_kind!r}")
        target = LivePostTarget(chat_id, "", "", message_id)
        outcome = await self._edit_text(
            target, LivePostContent(text, reply_markup)
        )
        return self._update_result(outcome)

    def _require_db(self) -> Database:
        if self._db is None:
            raise RuntimeError("Database is required for durable live-post operations")
        return self._db

    @staticmethod
    def _is_current(
        state: LivePostState | None, target: LivePostTarget,
        *, require_live: bool | None = None,
    ) -> bool:
        return bool(
            state is not None
            and state.logical_stream_id == target.logical_stream_id
            and state.message_id == target.message_id
            and (require_live is None or state.is_live == require_live)
        )

    @staticmethod
    def _media_enabled(state: LivePostState) -> bool:
        # The fresh destination projection checks the current grant and selection.
        # The legacy toggle in LivePostState is never an authorization source.
        return state.notify_enabled

    @staticmethod
    async def _build_content(factory: ContentFactory) -> LivePostContent:
        content = factory()
        if inspect.isawaitable(content):
            content = await content
        if not isinstance(content, LivePostContent):
            raise TypeError("build_content must return LivePostContent")
        return content

    @staticmethod
    async def _guard_is_current(guard: PhysicalStreamGuard) -> bool:
        result = guard()
        if inspect.isawaitable(result):
            result = await result
        return bool(result)

    async def _edit_text(
        self, target: LivePostTarget, content: LivePostContent,
        *, propagate_retry_after: bool = False,
    ) -> _EditOutcome:
        try:
            await self._bot.edit_message_text(
                content.html,
                chat_id=target.chat_id,
                message_id=target.message_id,
                reply_markup=content.reply_markup,
                disable_web_page_preview=True,
            )
            return _EditOutcome.APPLIED
        except TelegramRetryAfter as error:
            if propagate_retry_after:
                raise
            logger.info(
                "Лимит Telegram при обновлении поста в %s, повтор через %sс",
                mask_chat_id(target.chat_id),
                error.retry_after,
            )
            return _EditOutcome.RETRY_LATER
        except (TelegramNetworkError, TelegramServerError, TimeoutError) as error:
            self.record_telegram_error(error)
            logger.warning(
                "Сеть недоступна при обновлении поста в %s: %s",
                mask_chat_id(target.chat_id),
                error,
            )
            return _EditOutcome.RETRY_LATER
        except TelegramBadRequest as error:
            if _is_not_modified(error):
                return _EditOutcome.APPLIED
            if _is_missing(error):
                return _EditOutcome.MISSING
            if _is_text_kind_mismatch(error):
                return _EditOutcome.TEXT_MISMATCH
            logger.warning(
                "Не удалось отредактировать сообщение %s в %s: %s",
                target.message_id,
                mask_chat_id(target.chat_id),
                error,
            )
            return _EditOutcome.REJECTED
        except TelegramForbiddenError as error:
            logger.warning(
                "Не удалось отредактировать сообщение %s в %s: %s",
                target.message_id,
                mask_chat_id(target.chat_id),
                error,
            )
            return _EditOutcome.REJECTED

    async def _edit_caption(
        self, target: LivePostTarget, content: LivePostContent,
        *, propagate_retry_after: bool = False,
    ) -> _EditOutcome:
        try:
            await self._bot.edit_message_caption(
                chat_id=target.chat_id,
                message_id=target.message_id,
                caption=content.html,
                parse_mode="HTML",
                reply_markup=content.reply_markup,
            )
            return _EditOutcome.APPLIED
        except TelegramRetryAfter:
            if propagate_retry_after:
                raise
            return _EditOutcome.RETRY_LATER
        except (TelegramNetworkError, TelegramServerError, TimeoutError) as error:
            self.record_telegram_error(error)
            return _EditOutcome.RETRY_LATER
        except TelegramBadRequest as error:
            if _is_not_modified(error):
                return _EditOutcome.APPLIED
            if _is_missing(error):
                return _EditOutcome.MISSING
            if _is_caption_kind_mismatch(error):
                return _EditOutcome.KIND_MISMATCH
            logger.warning(
                "Не удалось обновить caption сообщения %s в %s: %s",
                target.message_id,
                mask_chat_id(target.chat_id),
                error,
            )
            return _EditOutcome.REJECTED
        except TelegramForbiddenError as error:
            logger.warning(
                "Не удалось обновить caption сообщения %s в %s: %s",
                target.message_id,
                mask_chat_id(target.chat_id),
                error,
            )
            return _EditOutcome.REJECTED

    async def _reconcile_pending_locked(
        self, target: LivePostTarget, content: LivePostContent,
        *, propagate_retry_after: bool = False,
        require_live: bool | None = None,
    ) -> LivePostUpdateResult:
        db = self._require_db()
        state = await db.get_live_post_state(target.chat_id, target.twitch_login)
        if not self._is_current(state, target, require_live=require_live):
            return LivePostUpdateResult.STALE_TARGET
        if not state.media_transition_pending:
            return LivePostUpdateResult.STALE_TARGET
        if not _caption_fits(content.html):
            return LivePostUpdateResult.CONTENT_TOO_LONG

        caption_outcome = await self._edit_caption(
            target, content, propagate_retry_after=propagate_retry_after
        )
        if caption_outcome is _EditOutcome.APPLIED:
            if (
                (
                    state.media_transition_target_kind == "animation"
                    and state.message_kind in {"photo", "video"}
                )
                or (
                    state.media_transition_target_kind == "photo"
                    and state.message_kind == "animation"
                )
            ):
                # A caption edit proves only that media exists. The original video/photo
                # may still be present after an interrupted media replacement.
                return LivePostUpdateResult.UPDATED
            updated = await db.set_live_message_kind_if_current(
                target.chat_id,
                target.twitch_login,
                target.logical_stream_id,
                target.message_id,
                state.media_transition_target_kind,
                False,
            )
            return (
                LivePostUpdateResult.UPDATED
                if updated
                else LivePostUpdateResult.STALE_TARGET
            )
        if caption_outcome is not _EditOutcome.KIND_MISMATCH:
            return self._update_result(caption_outcome, require_live=require_live)

        text_outcome = await self._edit_text(
            target, content, propagate_retry_after=propagate_retry_after
        )
        if text_outcome is _EditOutcome.APPLIED:
            updated = await db.set_live_message_kind_if_current(
                target.chat_id,
                target.twitch_login,
                target.logical_stream_id,
                target.message_id,
                "text",
                False,
            )
            return (
                LivePostUpdateResult.UPDATED
                if updated
                else LivePostUpdateResult.STALE_TARGET
            )
        return self._update_result(text_outcome, require_live=require_live)

    async def _clear_pending(self, target: LivePostTarget) -> bool:
        return await self._require_db().clear_video_transition(
            target.chat_id,
            target.twitch_login,
            target.logical_stream_id,
            target.message_id,
        )

    @staticmethod
    def _update_result(
        outcome: _EditOutcome, *, require_live: bool | None = None,
    ) -> LivePostUpdateResult:
        # An absent offline post is already retired. The caller still verifies
        # the offline session and message ID before releasing its pointer.
        if require_live is False and outcome is _EditOutcome.MISSING:
            return LivePostUpdateResult.UPDATED
        return {
            _EditOutcome.APPLIED: LivePostUpdateResult.UPDATED,
            _EditOutcome.RETRY_LATER: LivePostUpdateResult.RETRY_LATER,
            _EditOutcome.MISSING: LivePostUpdateResult.REPLACE_REQUIRED,
            _EditOutcome.TEXT_MISMATCH: LivePostUpdateResult.REPLACE_REQUIRED,
            _EditOutcome.KIND_MISMATCH: LivePostUpdateResult.KEEP_EXISTING,
            _EditOutcome.REJECTED: LivePostUpdateResult.KEEP_EXISTING,
        }[outcome]

    @staticmethod
    def _media_status_from_reconciliation(
        result: LivePostUpdateResult,
    ) -> LivePostMediaStatus:
        return {
            LivePostUpdateResult.RETRY_LATER: LivePostMediaStatus.RETRY_LATER,
            LivePostUpdateResult.REPLACE_REQUIRED: LivePostMediaStatus.MESSAGE_MISSING,
            LivePostUpdateResult.STALE_TARGET: LivePostMediaStatus.STALE_TARGET,
            LivePostUpdateResult.CONTENT_TOO_LONG: LivePostMediaStatus.CAPTION_TOO_LONG,
            LivePostUpdateResult.KEEP_EXISTING: LivePostMediaStatus.STATE_CONFLICT,
            LivePostUpdateResult.UPDATED: LivePostMediaStatus.STATE_CONFLICT,
        }[result]
