"""Measure Twitch calls for one finished stream with automatic reports off."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.database import Database
from bot.poller import StreamPoller


async def measure(chats):
    db = Database(":memory:")
    await db.connect()
    try:
        twitch = SimpleNamespace(
            get_user_id=AsyncMock(return_value="42"),
            get_top_clips=AsyncMock(return_value=[]),
            get_latest_vod_url=AsyncMock(return_value=None),
        )
        bot = SimpleNamespace(send_message=AsyncMock(), send_document=AsyncMock())
        now = time.time()
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 7200))
        for chat in range(101, 101 + chats):
            await db.add_channel(chat, "alpha")
            assert not await db.get_auto_report_enabled(chat, "alpha")
            await db.set_live_state(chat, "alpha", False, "s1", title="Live",
                                    offline_since=now - 3600, stream_started_at=started)
        await StreamPoller(bot, db, twitch, 60)._send_pending_stats()
        bot.send_message.assert_not_awaited()
        bot.send_document.assert_not_awaited()
        cursor = await db.conn.execute("SELECT COUNT(*) FROM stream_history")
        assert (await cursor.fetchone())[0] == chats
        print(chats, twitch.get_user_id.await_count, twitch.get_top_clips.await_count,
              twitch.get_latest_vod_url.await_count)
    finally:
        await db.close()


async def main():
    print("chats user_id clips vod")
    for count in (1, 5):
        await measure(count)


if __name__ == "__main__":
    asyncio.run(main())
