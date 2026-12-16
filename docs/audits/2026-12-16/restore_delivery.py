"""Offline restart check with two writers and an encrypted disposable SQLite file."""

import asyncio
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet

from bot.admin_directory import AdminDirectory
from bot.database import Database
from bot.db_backup import create_backup
from bot.poller import StreamPoller
from bot.twitch import StreamInfo


async def run(root: Path) -> None:
    key = Fernet.generate_key().decode()
    source = root / "temporary.db"

    async def open_db(path: Path) -> Database:
        db = Database(str(path), token_encryption_key=key)
        await db.connect()
        return db

    first = await open_db(source)
    second = await open_db(source)
    try:
        chats = range(1001, 1101)
        for chat in chats:
            await first.add_channel(chat, "alpha")
        claims = await asyncio.gather(*(
            db.begin_live_send(chat, "alpha", "s1")
            for chat in chats for db in (first, second)
        ))
        winners = [attempt for attempt, _ in claims if attempt is not None]
        assert len(winners) == len(set(winners)) == 100
        assert all(
            (claims[k][0] is None) != (claims[k + 1][0] is None)
            for k in range(0, len(claims), 2)
        )
        for index, attempt in enumerate(winners[:50]):
            await first.finish_live_send(attempt, 1600 + index)

        await first.save_user_token("alpha", "42", "old", "old-refresh", 1, 101)
        expected = await first.get_user_token("alpha")
        await second.save_user_token("alpha", "42", "fresh", "fresh-refresh", 200, 101)
        saved = await first.save_user_token(
            "alpha", "42", "late", "late-refresh", 500, expected=expected,
        )
        assert not saved
        assert (await first.get_user_token("alpha"))[1] == "fresh"
    finally:
        await first.close()
        await second.close()

    backup = create_backup(source, root / "backups")
    db = await open_db(backup)
    try:
        send = AsyncMock(side_effect=AssertionError("unexpected duplicate"))
        bot = SimpleNamespace(send_message=send, edit_message_text=AsyncMock())
        twitch = SimpleNamespace(get_live_streams=AsyncMock(return_value={
            "alpha": StreamInfo("alpha", "s1", "Live", "Game", 42, "2026-12-15T12:00:00Z"),
        }))
        poller = StreamPoller(bot, db, twitch, 60)
        await poller._check_streams()
        await poller._check_streams()
        send.assert_not_awaited()
        health = await db.health_snapshot(time.time() + 180)
        assert health["unknown_live_sends"] == 50
        rows = await db.conn.execute(
            "SELECT chat_id, last_message_id FROM tracked_channels WHERE is_live=1 ORDER BY chat_id"
        )
        assert await rows.fetchall() == [
            (chat, 1600 + i if i < 50 else None) for i, chat in enumerate(chats)
        ]
        directory = AdminDirectory(db, backup_dir=root / "backups")
        assert (await directory.deliveries_24h(time.time()))["notifications"] == 50
        assert (await db.get_user_token("alpha"))[1] == "fresh"
        assert (await (await db.conn.execute("PRAGMA integrity_check")).fetchone())[0] == "ok"
        assert (await (await db.conn.execute("PRAGMA foreign_key_check")).fetchall()) == []
        print("200 claims, 100 winners, 50 confirmed, 50 unknown, 0 duplicates")
        print("Token replacement, backup integrity and foreign keys OK")
    finally:
        await db.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as name:
        asyncio.run(run(Path(name)))
