"""Entry point. One process, one event loop, one task per source plus the core.

All the wiring between the three layers happens here and nowhere else: the core
learns how to send a notification, the bot learns which sources exist, and the
sources learn nothing about either.
"""

import asyncio
import functools
import logging
import os
import signal
from collections.abc import Awaitable
from typing import IO

try:
    import fcntl
except ImportError:  # Windows: no second start is caught there
    fcntl = None

from .core import config, logs, notify, pipeline, registry, store
from .core.config import cfg
from .delivery import billing, heartbeat
from .delivery import telegram as delivery

log = logging.getLogger(__name__)

# The lock this process holds beside its database for as long as it runs
# (_only_one): kept here, since closing it lets a second start in.
_lock: IO | None = None

# Seconds a stop gives the updates already fetched — a tap, a command — to be
# answered. Telegram was told it has them, and will not send them again.
ANSWER_GRACE = 5.0


def _wire(sources: list[registry.Source]) -> None:
    # The core reaches the outside world through these names, which is the
    # whole reason it never imports aiogram.
    notify.deliver = delivery.deliver
    notify.alert = delivery.alert
    notify.reposted = delivery.reposted

    # And the bot reaches the sources through these, so /list and /stats can
    # report on platforms this module is the only one to have heard of.
    delivery.source_titles = lambda: registry.titles(sources)
    delivery.describe_sources = lambda: registry.describe(sources)
    delivery.sources_legend = lambda: registry.legend(sources)
    delivery.source_vitals = lambda: registry.vitals(sources)
    # Which sources /off and /on can switch: the ones this host reads.
    delivery.source_names = lambda: [s.name for s in sources]
    # And what they read, for the places a user may leave out.
    delivery.source_reads = lambda: registry.reads(sources)

    # /mail belongs to whichever source keeps a journal of what it read. Only
    # the mailbox does — the others hand everything to the pipeline, which has
    # /stats and /last of its own.
    journalled = [s for s in sources if hasattr(s, "letters")]
    if journalled:
        delivery.recent_letters = journalled[0].letters

    # /add and /remove go to whichever source the argument belongs to: Telegram
    # keeps its chats in the database, Reddit its subreddits. The mailbox has
    # neither — its forums are code, not names.
    if any(hasattr(s, "add") and hasattr(s, "drop") for s in sources):
        delivery.add_source = functools.partial(registry.manage, sources, "add")
        delivery.drop_source = functools.partial(registry.manage, sources, "drop")


def _only_one(db_path: str) -> None:
    """Refuse to start beside another bot on the same database.

    Everything that keeps a card from going twice and a post from being read
    twice lives in one process's memory — the rows in the air, the posts being
    parsed, the lock around dedup — and a second process on the same database
    sends every card again and bills both stages again; on the same
    TG_SESSION its Telegram client can get the session revoked. So the first
    start takes an exclusive lock on DB_PATH + ".lock", held until the process
    ends however it ends, and a second start exits, saying why, before it
    opens anything. A database in memory — the self-check — is nobody else's.
    """
    global _lock
    if fcntl is None or db_path == ":memory:":
        return
    # Not closed here: the lock lasts as long as the file is open.
    lock = open(db_path + ".lock", "a+")  # noqa: SIM115
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.seek(0)
        pid = lock.read().strip()
        lock.close()
        raise SystemExit(
            f"another tg-parser{f' (pid {pid})' if pid else ''} is running on {db_path}:"
            " two would send every card twice, and two Telegram clients on one TG_SESSION"
            " can get it revoked. Stop it first (sudo systemctl stop tgparser). A second"
            " bot needs a checkout of its own, with its own .env: BOT_TOKEN, TG_SESSION"
            " and DB_PATH.") from None
    lock.truncate(0)
    lock.write(f"{os.getpid()}\n")
    lock.flush()
    _lock = lock


async def until_stopped(*jobs: Awaitable) -> None:
    """Run `jobs` side by side until one of them fails, or until the process
    is told to stop — systemd's SIGTERM on a deploy or a restart, or Ctrl+C.

    Python's own SIGTERM ends the process where it stands, and every card in
    the air then is sent again by the next start: one Telegram had taken, but
    whose answer had not been written down. A stop instead cancels every job
    once, and the outbox's cancellation lets what is in the air land first
    (outbox.STOP_GRACE), as polling's lets the updates fetched be answered
    (_polling); the unit's TimeoutStopSec leaves room for both.
    """
    # Not gather: cancelled, it is done as soon as one job is, while the
    # outbox is still letting its messages land.
    tasks = [asyncio.ensure_future(job) for job in jobs]
    stopping: list[int] = []

    def stop(signum: int) -> None:
        # Once: uv passes on the signal systemd sends to it as well, and a
        # second cancel would cut the outbox's grace short.
        if not stopping:
            stopping.append(signum)
            log.info("%s: stopping, the messages in the air land first",
                     signal.Signals(signum).name)
            for task in tasks:
                task.cancel()

    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop, signum)
    try:
        # Every job runs for ever: the wait ends when one fails, or when a
        # stop has cancelled them all and each has finished.
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(signum)
    for task in done:
        if not task.cancelled() and task.exception() is not None:
            raise task.exception()
    log.info("stopped")


async def _polling() -> None:
    """The bot's updates, for as long as the process runs. Cancelled — the
    process stopping — it stops aiogram's polling the way aiogram does, and
    gives the updates already fetched ANSWER_GRACE to be answered.

    Cancelling start_polling itself left aiogram's own polling task running:
    it went on fetching updates, each fetch confirming the ones before it,
    whose handlers the end of the process then cut off. Nor does it close the
    bot's session, as it would by default: the outbox's cards in the air go
    through it, and a card cut off there was sent again by the next start
    though Telegram had it. `serve` closes it, last."""
    dp = delivery.dp
    polling = asyncio.ensure_future(
        dp.start_polling(delivery.bot, handle_signals=False, close_bot_session=False))
    try:
        await asyncio.shield(polling)
    except asyncio.CancelledError:
        try:
            await asyncio.wait_for(dp.stop_polling(), ANSWER_GRACE)
        except (RuntimeError, TimeoutError):  # not started yet, or stuck starting
            polling.cancel()
        await asyncio.gather(polling, return_exceptions=True)
        # aiogram keeps the handlers it started in `_handle_update_tasks` and
        # waits for none of them. One that renames it has nothing waited for
        # here, and the check on SIGTERM in tests/test_outbox.py says so.
        answering = [t for t in getattr(dp, "_handle_update_tasks", ()) if not t.done()]
        if answering:
            await asyncio.wait(answering, timeout=ANSWER_GRACE)
        raise


async def serve(*jobs: Awaitable) -> None:
    """The bot's updates and `jobs`, side by side until the process is told
    to stop or one of them fails (until_stopped), and the bot's session
    closed once nothing sends through it any more."""
    try:
        await until_stopped(_polling(), *jobs)
    finally:
        await delivery.bot.session.close()


async def main() -> None:
    logs.setup()
    # Before anything is opened or read: a second start must change nothing.
    _only_one(cfg.db_path)
    config.validate()
    delivery.validate()
    store.connect()

    sources = registry.load(cfg.sources)
    for source in sources:
        source.validate()
        # A source with nothing to read starts clean, goes green in /status and
        # produces nothing for ever — an empty Telegram chat list looks exactly
        # like a quiet week. Said once, at startup, where it is still fixable.
        if not registry.titles([source]):
            log.warning(
                "source %s has no feeds — it will read nothing until one is added",
                source.name,
            )
    log.info("sources: %s · feeds: %d",
             ", ".join(s.name for s in sources), len(registry.titles(sources)))

    _wire(sources)

    await serve(
        delivery.recap_loop(),
        # Every card and message owed to a user, at the pace Telegram allows.
        delivery.outbox_loop(),
        # Invoices read back, plans ending reminded of and ended.
        billing.loop(),
        pipeline.run(),
        # Retention belongs to the core: it used to ride on the Telegram sweep,
        # which left a deployment reading anything else pruning nothing.
        store.prune_loop(),
        # The pulse a monitor outside the box listens for, and alerts on when
        # it stops: only with HEARTBEAT_URL set, and only while the bot is well.
        *([heartbeat.loop()] if cfg.heartbeat_url else []),
        # One supervised task each: a source that crashes is restarted on its
        # own, and the others never notice.
        *(registry.supervise(source, pipeline.sink) for source in sources),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
