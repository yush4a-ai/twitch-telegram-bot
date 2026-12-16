"""Сообщение владельцу Twitch-аккаунта о необходимости повторной авторизации.

Пользователь не должен узнавать о сломанном подключении от владельца бота или
из общей тревоги. Сообщение уходит только тому Telegram-пользователю, который
сохранил этот Twitch-токен, и не содержит самих токенов.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class TwitchReauthNotifier:
    def __init__(self, bot, db) -> None:
        self._bot = bot
        self._db = db

    async def __call__(self, twitch_login: str) -> bool:
        owner_id = await self._db.get_user_token_owner(twitch_login)
        if not owner_id:
            return False

        identity = await self._db.get_streamer_identity(owner_id)
        streamer_connect = (
            identity is not None
            and isinstance(identity[1], str)
            and identity[1].lower() == twitch_login.lower()
        )
        command = "/streamer_connect" if streamer_connect else "/auth_twitch"
        text = (
            f"Доступ бота к вашему Twitch-аккаунту {twitch_login} больше не действует. "
            "Уведомления о новых фолловерах для него остановлены.\n\n"
            f"Чтобы вернуть доступ, отправьте боту {command} и заново разрешите Twitch."
        )
        try:
            await self._bot.send_message(
                chat_id=owner_id,
                text=text,
                disable_web_page_preview=True,
            )
        except Exception as error:
            # Ошибка Telegram не должна ронять EventSub-слушатель.
            logger.warning(
                "Не удалось отправить сообщение о повторной авторизации Twitch: %s",
                type(error).__name__,
            )
            return False
        return True
