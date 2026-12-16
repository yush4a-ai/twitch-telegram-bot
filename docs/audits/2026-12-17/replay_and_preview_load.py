"""Bounded offline workload. PYTHONPATH=.:tests, no real Telegram or Twitch clients."""
import asyncio
import json
import tempfile
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from bot.database import Database
from bot.live_post import LocalAnimation, LivePostContent, LivePostMediaResult, LivePostMediaStatus
from bot.preview_runtime import PreviewManager, PreviewObservation
from bot.telegram_replay import ReplayDispatcher, dump_update
from scripts.mini_app_media_load import _TempDestinations
from test_preview_admission import _Provider
from test_telegram_replay import legacy_envelope, preview_updates

STREAMS, VIEWERS, ROUNDS, UPDATES = 20, 50, 10, 1000


class Sender:
    def __init__(self):
        self.edits = Counter()
        self.uploads = 0

    async def apply_animation(self, *, target, animation, **kwargs):
        self.edits[target.twitch_login, target.chat_id] += 1
        if isinstance(animation, LocalAnimation):
            self.uploads += 1
        else:
            assert animation.file_id == target.twitch_login
        await asyncio.sleep(0)
        return LivePostMediaResult(LivePostMediaStatus.APPLIED, target.twitch_login)


async def rotate(root):
    db = _TempDestinations(root / "subscriptions.db", STREAMS, VIEWERS, 1)
    provider = _Provider(LocalAnimation("synthetic-only.mp4", 6))
    sender = Sender()
    manager = PreviewManager(
        db, sender, provider, enabled=True, initial_delay_seconds=0, interval_seconds=300,
        max_concurrent_jobs=1, max_active_sessions=2, job_timeout_seconds=5,
        poll_interval_seconds=60, build_content=lambda *_: LivePostContent("Test", None),
    )
    observations = tuple(PreviewObservation(f"s{i:05d}", True, f"physical{i}", "Test",
                                             None, 1, None) for i in range(STREAMS))
    manager.start()
    try:
        for i in range(STREAMS * ROUNDS // 2):
            manager.observe_cycle(observations)
            while provider.created < (i+1)*2 or not all(
                r.completed_rounds for r in manager._sessions.values()
            ):
                assert manager.health_snapshot()["manager_running"]
                await asyncio.sleep(.001)
            assert manager.health_snapshot()["deferred_sessions"] == STREAMS - 2
            assert manager.health_snapshot()["last_error"] is None
            assert provider.peak <= 2
    finally:
        await manager.shutdown()
        db.close()
    await asyncio.sleep(0)
    assert provider.active == 0 and not manager._closing_tasks
    assert not manager._late_provider_tasks and not manager._cleanup_tasks
    assert len(sender.edits) == STREAMS * VIEWERS and set(sender.edits.values()) == {ROUNDS}
    assert sender.uploads == provider.created == STREAMS * ROUNDS
    return dict(unique_destinations=len(sender.edits), edits=sender.edits.total(),
                uploads=sender.uploads, reuses=sender.edits.total()-sender.uploads,
                peak_sessions=provider.peak, remaining_sessions=provider.active)


async def seed(path):
    db = Database(str(path))
    await db.connect()
    samples = list(preview_updates())
    try:
        for uid in range(UPDATES):
            event = samples[uid % len(samples)].model_copy(update={"update_id": uid})
            payload = (legacy_envelope if uid < UPDATES // 2 else dump_update)(event)
            await db.receive_telegram_update(999, uid, event.event_type, payload)
    finally:
        await db.close()


async def recover(path):
    db = Database(str(path))
    await db.connect()
    seen = Counter()
    dp = ReplayDispatcher(db=db)
    bot = SimpleNamespace(id=999)

    async def feed(bot, update, **kwargs):
        assert update.event_type in ("message", "channel_post", "callback_query")
        seen[update.update_id] += 1
        await asyncio.sleep(0)

    dp.feed_update = feed
    try:
        await dp.recover_pending(bot)
        await dp.recover_pending(bot)
        assert seen == Counter(range(UPDATES))
        rows = await (await db.conn.execute(
            "SELECT status, COUNT(*) FROM telegram_update_inbox GROUP BY status")).fetchall()
        assert rows == [("done", UPDATES)]
        assert (await (await db.conn.execute("PRAGMA integrity_check")).fetchone())[0] == "ok"
        return dict(done=seen.total(), duplicates=seen.total()-len(seen), integrity="ok")
    finally:
        await db.close()


async def main():
    with tempfile.TemporaryDirectory(prefix="signal-load-") as directory:
        root = Path(directory)
        await seed(root / "inbox.db")
        started = time.monotonic()
        async with asyncio.TaskGroup() as group:
            video = group.create_task(rotate(root))
            events = group.create_task(recover(root / "inbox.db"))
        elapsed = round(time.monotonic() - started, 2)
    assert not root.exists()
    print(json.dumps(dict(previews=video.result(), replay=events.result(), seconds=elapsed)))


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), timeout=120))
