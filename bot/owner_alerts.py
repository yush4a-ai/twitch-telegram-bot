"""Оповещения владельцу в Telegram о переходах подсистем в плохое состояние.

Панель не должна требовать постоянных заходов, но и превращаться в спам-ленту
она не должна: сообщение уходит при смене состояния подсистемы и не чаще одного
раза в час на подсистему. Персональная проблема авторизации Twitch сообщается
один раз до восстановления: пользователю уже ушло предложение переподключить
аккаунт, а часовые повторы только дублировали бы её. В тексте нет секретов —
только что случилось и куда посмотреть.
"""
from __future__ import annotations

import logging
import time
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN_SECONDS = 3600.0
# Персональные проблемы авторизации не повторяем каждый час: пользователю уже
# ушло предложение переподключить Twitch, а владельцу достаточно одного сигнала.
NO_REPEAT_SUBSYSTEMS = frozenset({"auth"})

# Подсистема -> (заголовок в сообщении, совет)
SUBSYSTEM_TITLES = {
    "twitch": "Twitch",
    "auth": "Авторизация Twitch",
    "queue": "Очередь уведомлений",
    "database": "База данных",
    "backup": "Резервная копия",
    "billing": "Оплата",
}

BAD_TEXT = {
    "twitch": "связь нестабильна: уведомления о стримах могут опаздывать.",
    "auth": "нужен повторный вход: один из пользователей больше не может обновить доступ.",
    "queue": "есть неудачные задания: часть уведомлений не доставлена.",
    "database": "отвечает с ошибками: часть данных может не сохраняться.",
    "backup": "свежая копия не создана: откат может потерять данные.",
    "billing": "оплата прошла, а доступ не выдан: нужен ручной разбор.",
}

GOOD_TEXT = {
    "twitch": "снова работает.",
    "auth": "снова в порядке: Twitch-подключения действуют.",
    "queue": "снова в порядке: неудачных заданий нет.",
    "database": "снова отвечает нормально.",
    "backup": "снова создаётся.",
    "billing": "снова в порядке: оплаченные заказы получают доступ.",
}


def _bad_text(subsystem: str, snapshot: dict) -> str:
    queues = snapshot.get("queues") or {}
    if subsystem == "queue" and queues.get("unknown_live_sends"):
        return f"Telegram не подтвердил отправку. Проверьте уведомления ({queues['unknown_live_sends']})."
    if subsystem == "billing" and queues.get("pending_financial_events"):
        return "события платежей ждут обработки дольше 10 минут."
    if subsystem != "auth":
        return BAD_TEXT[subsystem]
    twitch = snapshot.get("twitch") or {}
    names = [
        name for name in (twitch.get("auth_blocked_names") or [])
        if isinstance(name, str) and name
    ]
    if not names:
        return BAD_TEXT["auth"]
    return "нужен повторный вход: " + ", ".join(names[:5]) + "."


def subsystem_states(snapshot: dict) -> dict[str, str]:
    """Сводит снимок панели к состояниям «в порядке» и «плохо».

    Неизвестное состояние плохим не считается: без данных тревога была бы ложной.
    """
    states: dict[str, str] = {}
    twitch = snapshot.get("twitch") or {}
    service_state = twitch.get("service_state")
    if service_state not in ("ok", "degraded"):
        service_state = twitch.get("state")
    if service_state in ("ok", "degraded"):
        states["twitch"] = "ok" if service_state == "ok" else "bad"
    auth_blocked = twitch.get("auth_blocked_logins")
    if isinstance(auth_blocked, int) and not isinstance(auth_blocked, bool):
        states["auth"] = "bad" if auth_blocked > 0 else "ok"
    errors = snapshot.get("errors") or {}
    queues = snapshot.get("queues") or {}
    if queues:
        failed = queues.get("failed_jobs") or 0
        states["queue"] = "bad" if failed or queues.get("unknown_live_sends") else "ok"
    if "database" in errors:
        states["database"] = "bad" if errors.get("database") else "ok"
    backup = snapshot.get("backup")
    if backup is not None:
        last = backup.get("last_backup_at")
        now = snapshot.get("generated_at") or time.time()
        interval = backup.get("interval_seconds") or 86400
        fresh = last and 0 <= now - last <= interval * 1.5
        states["backup"] = "ok" if fresh and not backup.get("last_attempt_failed") else "bad"
    billing = snapshot.get("billing")
    if queues.get("pending_financial_events"):
        states["billing"] = "bad"
    elif billing is not None or "pending_financial_events" in queues:
        states["billing"] = "bad" if ((billing or {}).get("awaiting_access") or 0) > 0 else "ok"
    return states


class OwnerAlerter:
    def __init__(
        self,
        send: Callable[[str], Awaitable[None]] | None,
        *,
        cooldown: float = DEFAULT_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.time,
        confirmations: int = 2,
    ) -> None:
        self._send = send
        self._cooldown = cooldown
        self._clock = clock
        self._previous: dict[str, str] = {}
        self._sent_at: dict[str, float] = {}
        # Состояние, которое мы увидели один раз и ещё не подтвердили вторым
        # циклом. Без этого любая разовая заминка поднимала тревогу, а через
        # пять минут приходило «снова работает» (жалоба владельца).
        self._pending: dict[str, tuple[str, int]] = {}
        self._auth_seen: dict[str, int] = {}
        self._auth_notified: set[str] = set()
        self._confirmations = max(1, int(confirmations))

    async def inspect(self, snapshot: dict) -> list[str]:
        """Отправляет сообщения о подтверждённых переходах."""
        if self._send is None:
            return []
        now = self._clock()
        delivered: list[str] = []
        for subsystem, state in subsystem_states(snapshot).items():
            confirmed = self._previous.get(subsystem)
            new_names = []
            if subsystem == "auth":
                names = (snapshot.get("twitch") or {}).get("auth_blocked_names") or ()
                self._auth_seen = {
                    name: self._auth_seen.get(name, 0) + 1 for name in names
                    if state == "bad" and isinstance(name, str) and name
                }
                self._auth_notified.intersection_update(self._auth_seen)
                new_names = [name for name, count in self._auth_seen.items()
                             if count >= self._confirmations and name not in self._auth_notified]
            if state == confirmed:
                self._pending.pop(subsystem, None)
                if not new_names:
                    continue
            else:
                pending, count = self._pending.get(subsystem, ("", 0))
                count = count + 1 if pending == state else 1
                if count < self._confirmations:
                    self._pending[subsystem] = (state, count)
                    continue
                self._pending.pop(subsystem, None)
            self._previous[subsystem] = state
            if state == "bad":
                # Повтор о незакрытом сбое — отдельным методом, не чаще раза в час.
                last = self._sent_at.get(subsystem)
                if last is not None and now - last < self._cooldown:
                    continue
                detail = snapshot
                if subsystem == "auth" and new_names:
                    self._auth_notified.update(new_names)
                    detail = {"twitch": {"auth_blocked_names": new_names}}
                text = f"{SUBSYSTEM_TITLES[subsystem]}: {_bad_text(subsystem, detail)}"
            elif confirmed == "bad":
                text = f"{SUBSYSTEM_TITLES[subsystem]}: {GOOD_TEXT[subsystem]}"
            else:
                continue
            # Telegram может принять сообщение до того, как ответ оборвётся.
            self._sent_at[subsystem] = now
            try:
                await self._send(text)
            except Exception:
                logger.exception("Не удалось отправить оповещение владельцу")
                continue
            delivered.append(text)
        return delivered

    async def repeat_if_still_bad(self, snapshot: dict) -> list[str]:
        """Напоминание о незакрытом сбое: то же состояние, но час уже прошёл."""
        if self._send is None:
            return []
        now = self._clock()
        delivered: list[str] = []
        for subsystem, state in subsystem_states(snapshot).items():
            if subsystem in NO_REPEAT_SUBSYSTEMS:
                continue
            if state != "bad" or self._previous.get(subsystem) != "bad":
                continue
            if now - self._sent_at.get(subsystem, 0.0) < self._cooldown:
                continue
            text = f"{SUBSYSTEM_TITLES[subsystem]}: всё ещё {_bad_text(subsystem, snapshot)}"
            self._sent_at[subsystem] = now
            try:
                await self._send(text)
            except Exception:
                logger.exception("Не удалось повторить оповещение владельцу")
                continue
            delivered.append(text)
        return delivered
