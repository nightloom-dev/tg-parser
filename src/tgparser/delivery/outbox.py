"""The sender: every message the bot owes a user, out of the database queue
(store.outbox) at the pace Telegram allows.

Telegram takes about thirty messages a second from a bot and one a second in
any one chat, and answers more with "retry after N seconds". A card goes to
everyone it matches — five hundred users are five hundred messages — so it is
queued, one row per user, before anything is sent, and sent from here:

  rate      at most `rate` (SEND_RATE, 25) messages in any second, spaced
            evenly, and never two in one chat less than PER_CHAT apart — in
            a group's chat, PER_GROUP;
  turns     cards before anything else, and the orders take turns
            (store.outbox_due), so a second order is not held back; the
            page read off the queue holds one row per chat, so a hundred
            orders queued for the same readers still keep every chat busy;
  failures  "retry after" stops everything for as long as asked; a reader who
            blocked the bot is marked unreachable at the first refusal and
            their rows are dropped; a request Telegram rejects as such is
            given up on; anything else is tried again after BACKOFF, then
            given up on. A message given up on is counted and kept (`lost`).
            A database that refuses to write down a message Telegram took
            stops everything until it takes writes again, and only the write
            is tried again, never the message (`written`).

What is sent is the caller's (`send`): it draws the row when its turn comes
and writes down that it went, in the transaction that takes it off the queue,
so a restart sends what is left and nothing twice. The caller is told of the
first message given up on of each order or batch (`lost`), and of every row
once it has left the queue one way or another (`settled`): a broadcast is
reported when its last row has.
"""

import asyncio
import collections
import functools
import logging
import time
from collections.abc import Awaitable, Callable

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

from ..core import store

log = logging.getLogger(__name__)

# Telegram's own limit in one chat, in seconds between two messages.
PER_CHAT = 1.0
# And in a group's: about twenty messages a minute. A group's chat id is
# negative, a person's positive (store.reader).
PER_GROUP = 3.0
# Seconds before each try again of a message the network or Telegram failed;
# after the last, it is given up on. About an hour in all: long enough for an
# outage of Telegram's, short enough that a card still means something.
BACKOFF = (5, 30, 120, 600, 1800)
# Rows read off the queue at a time.
PAGE = 200
# The longest the sender sleeps with nothing to send: it is woken for every
# new row, and this is only in case a wake-up is missed.
IDLE = 30.0
# Seconds nothing is sent after the database refused a write — a full disk,
# a read-only remount, a lock held past its timeout — before the write is
# tried again; each refusal in a row waits the next of these, the last for
# as long as it lasts. A message sent meanwhile could not be written down
# either.
WRITE_AGAIN = (1, 5, 30, 60)
# Seconds a stop waits for the messages in the air to come back and be
# written down. A message is off the queue only once Telegram has answered:
# one cut off in the air is sent again by the next start. Telegram answers
# in a fraction of a second; one that does not within this is cut off.
STOP_GRACE = 10.0


class Skip(Exception):
    """A row that is no longer to be sent: its order is gone, or its reader no
    longer gets cards. Dropped and counted, never sent and never lost."""


class Unwritten(Exception):
    """Telegram took a message and the database refused to write it down.
    `write` is that write, which the sender tries again — never the message."""

    def __init__(self, write: Callable[[], object]) -> None:
        super().__init__("the database refused to write down a message Telegram took")
        self.write = write


def written(write: Callable[[], object]) -> None:
    """What a `send` calls once Telegram has taken its message, with the write
    that records it: done now or, refused, raised as Unwritten. Whatever comes
    after Telegram's answer is the sender's to retry, so a database that
    takes no writes cannot make one message go twice."""
    try:
        write()
    except Exception as exc:
        raise Unwritten(write) from exc


class Clock:
    """Real time. The checks bring one of their own, so a second of Telegram's
    limits takes no second to test."""

    def now(self) -> float:
        return time.time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))

    async def wait(self, event: asyncio.Event, timeout: float) -> None:
        """Until `event` is set or `timeout` passes."""
        try:
            await asyncio.wait_for(event.wait(), max(0.0, timeout))
        except TimeoutError:
            pass


class Sender:
    """Sends the outbox, for as long as it runs. One per process: `poke` it
    when rows are added."""

    def __init__(
        self, send: Callable[[object], Awaitable[None]], *, rate: float,
        clock: Clock | None = None, per_chat: float = PER_CHAT, per_group: float = PER_GROUP,
        lost: Callable[[object, str], Awaitable[None]] | None = None,
        settled: Callable[[object], Awaitable[None]] | None = None,
        stuck: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.send, self.rate, self.per_chat, self.per_group = send, rate, per_chat, per_group
        self.on_lost, self.on_settled, self.on_stuck = lost, settled, stuck
        self.clock = clock or Clock()
        self.stir = asyncio.Event()
        # The page needs reading again: rows were added, or came due.
        self.stale = True
        self.page: list = []
        self.flying: dict[int, asyncio.Task] = {}
        self.busy: set[int] = set()
        self.last: dict[int, float] = {}
        # The moments of the last `rate` messages: the next one waits until
        # the oldest of them is a second old.
        self.sent_at: collections.deque[float] = collections.deque(maxlen=max(1, int(rate)))
        self.hold = 0.0
        # Rows Telegram took whose write-down the database refused: row id →
        # the row and the write. Never sent again by this process; the writes
        # are tried again before anything else is sent (_write_down).
        self.unwritten: dict[int, tuple[object, Callable[[], object]]] = {}
        # Writes the database refused in a row.
        self.refusals = 0

    def poke(self) -> None:
        """Rows were added: read the queue again before the next send."""
        self.stale = True
        self.stir.set()

    def _slot(self) -> float:
        """The earliest the next message may go."""
        if not self.sent_at:
            return self.hold
        slot = self.sent_at[-1] + 1.0 / self.rate
        if len(self.sent_at) == self.sent_at.maxlen:
            slot = max(slot, self.sent_at[0] + 1.0)
        return max(slot, self.hold)

    def _gap(self, chat: int) -> float:
        """The least time between two messages in this chat."""
        return self.per_group if chat < 0 else self.per_chat

    def _pick(self, now: float):
        """The first row of the page whose chat may be written to now."""
        for i, row in enumerate(self.page):
            chat = row["chat_id"]
            if row["id"] in self.flying or chat in self.busy:
                continue
            if chat not in self.last or now - self.last[chat] >= self._gap(chat):
                return self.page.pop(i)
        return None

    def _idle(self, now: float) -> float:
        """How long nothing can go: until a chat on the page may be written to
        again, or a row comes due. A send that ends wakes the sender anyway."""
        moments = [self.last[c] + self._gap(c) for c in {r["chat_id"] for r in self.page}
                   if c in self.last and c not in self.busy]
        if (due := store.outbox_next(now)) is not None:
            moments.append(due)
        return max(0.0, min([now + IDLE, *moments]) - now)

    async def run(self, until_empty: bool = False) -> None:
        """Send for ever — or, with `until_empty`, until nothing is left to
        send, for the checks. Cancelled — the process stopping — it takes no
        new row, gives the messages in the air STOP_GRACE to come back and be
        written down, and leaves every row it had not sent on the queue."""
        try:
            while True:
                now = self.clock.now()
                if self.unwritten and self.hold <= now:
                    # A row written down only now has left the queue only
                    # now: the last of a broadcast is what reports it.
                    for row in self._write_down():
                        await self._settle(row)
                if (slot := self._slot()) > now:
                    await self.clock.sleep(slot - now)
                    continue
                read = self.stale or not self.page
                if read:
                    self.stale = False
                    self.page = store.outbox_due(now, PAGE, [*self.flying, *self.unwritten])
                # A Telegram that hangs must not grow the requests in the air
                # without bound.
                room = len(self.flying) < 2 * self.rate
                row = self._pick(now) if room else None
                if row is None and room and not read:
                    # The page holds one row per chat, so what is left of it
                    # may be only chats just written to while the next row of
                    # each that has been sent waits unread: read it again
                    # before waiting.
                    self.page = store.outbox_due(now, PAGE, [*self.flying, *self.unwritten])
                    row = self._pick(now)
                if row is not None:
                    self._launch(row, now)
                    continue
                if until_empty and not self.flying and not store.outbox_waiting():
                    return
                self.stir.clear()
                await self.clock.wait(self.stir, self._idle(now))
                if not self.stir.is_set():
                    self.stale = True  # woken by the clock: something came due
        finally:
            await self._land()

    async def _land(self) -> None:
        """The messages in the air, given STOP_GRACE to come back: each one
        that does is written down, and is not sent again by the next start.
        The rest are cut off and stay owed."""
        deadline = self.clock.now() + STOP_GRACE
        while self.flying and (left := deadline - self.clock.now()) > 0:
            self.stir.clear()
            await self.clock.wait(self.stir, left)
        flying = list(self.flying.values())
        for task in flying:
            task.cancel()
        await asyncio.gather(*flying, return_exceptions=True)
        if self.unwritten:
            # Not settled: the process is stopping, and the caller looks at
            # what left the queue when it starts again.
            self._write_down()
        if self.unwritten:
            log.error("outbox: %d message(s) Telegram took could not be written down:"
                      " the next start sends them again", len(self.unwritten))

    def _launch(self, row, now: float) -> None:
        chat = row["chat_id"]
        self.busy.add(chat)
        self.last[chat] = now
        self.sent_at.append(now)
        task = self.flying[row["id"]] = asyncio.create_task(self._one(row))
        task.add_done_callback(self._ended)

    def _ended(self, task: asyncio.Task) -> None:
        # Only a write the database refused while a row Telegram did not take
        # was judged — its try again, its skip, its loss — gets this far. The
        # row stays as it was, owed, and goes once when its turn comes again;
        # meanwhile nothing goes.
        if not task.cancelled() and (exc := task.exception()) is not None:
            self._refused(exc)

    async def _one(self, row) -> None:
        chat = row["chat_id"]
        try:
            await self.send(row)
            # A card is off the queue already, written down with its delivery
            # by `send`; this is for any other message.
            written(functools.partial(store.outbox_done, row["id"]))
        except Unwritten as exc:
            await self._unwritten(row, exc)
            return  # still owed, and not settled
        except Skip as exc:
            store.outbox_skip(chat, row["id"])
            log.info("outbox: %s for %s skipped: %s", _what(row), chat, exc)
        except TelegramRetryAfter as exc:
            # Telegram's flood control is the bot's, not the chat's: nothing
            # goes until it says. No try is counted against the row. A group's
            # chat has a limit of its own, which a busy group reaches alone:
            # that one chat waits, and every DM's cards go on.
            until = self.clock.now() + exc.retry_after + 1
            if chat < 0:
                self.last[chat] = until
            else:
                self.hold = max(self.hold, until)
            store.outbox_retry(row["id"], until, f"retry after {exc.retry_after}s", tried=False)
            log.warning("throttled by Telegram%s: nothing is sent for %ss",
                        f" in group {chat}" if chat < 0 else "", exc.retry_after)
        except TelegramForbiddenError:
            self._unreachable(chat)
        except TelegramBadRequest as exc:
            if no_chat(exc):
                self._unreachable(chat)
            else:
                # The request itself is wrong — a card Telegram cannot parse —
                # and will be wrong again: no try would change it.
                await self._lose(row, exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            tries = row["tries"] + 1
            if tries > len(BACKOFF):
                await self._lose(row, exc)
            else:
                store.outbox_retry(row["id"], self.clock.now() + BACKOFF[tries - 1], _why(exc))
                log.warning("outbox: %s for %s failed (try %d), again in %ss: %s",
                            _what(row), chat, tries, BACKOFF[tries - 1], _why(exc))
        finally:
            self.flying.pop(row["id"], None)
            self.busy.discard(chat)
            self.stir.set()
        # The database took this row's write.
        self.refusals = 0
        # Not when cancelled: the row is still owed, and the next start
        # settles it.
        await self._settle(row)

    async def _settle(self, row) -> None:
        """The row has left the queue: what follows it is the caller's."""
        if self.on_settled is not None:
            try:
                await self.on_settled(row)
            except Exception:
                log.exception("outbox: what follows %s could not be done", _what(row))

    async def _unwritten(self, row, exc: Unwritten) -> None:
        """Telegram took the message and the database refused to write it
        down: kept here, never sent again by this process, and only its write
        tried again — nothing else is sent until it goes. The admins are told
        once, when the first is kept."""
        first = not self.unwritten
        self.unwritten[row["id"]] = (row, exc.write)
        why = _why(exc.__cause__ or exc)
        self._refused(exc.__cause__ or exc)
        log.warning("outbox: %s for %s was sent and could not be written down: %s",
                    _what(row), row["chat_id"], why)
        if first and self.on_stuck is not None:
            try:
                await self.on_stuck(why)
            except Exception:
                log.exception("outbox: the refused write could not be told")

    def _write_down(self) -> list:
        """The writes the database refused, tried again: each that goes now
        is done with; at the first refused, nothing is sent for a while
        longer. The rows written down now, which have left the queue only
        now, for the caller to settle."""
        done = []
        for row_id, (row, write) in list(self.unwritten.items()):
            try:
                write()
            except Exception as exc:
                self._refused(exc)
                return done
            del self.unwritten[row_id]
            done.append(row)
        self.refusals = 0
        log.warning("outbox: the database takes writes again, sending goes on")
        return done

    def _refused(self, exc: BaseException) -> None:
        """The database refused a write: nothing is sent until the next of
        WRITE_AGAIN has passed. A refusal while that wait runs — another
        message in the air — changes nothing."""
        now = self.clock.now()
        if self.hold > now:
            return
        wait = WRITE_AGAIN[min(self.refusals, len(WRITE_AGAIN) - 1)]
        self.refusals += 1
        self.hold = now + wait
        log.warning("outbox: the database refused a write (%d in a row), nothing is sent"
                    " for %ss: %s", self.refusals, wait, _why(exc))

    def _unreachable(self, chat: int) -> None:
        """The reader blocked the bot or is gone: marked unreachable at the
        first refusal, counted once, and nothing more queued for them is
        sent. Counted, not alerted — with many users, an alert each would
        bury the ones that matter."""
        # A group's chat is marked by the bot's own send (telegram._post_to);
        # here its rows are only dropped, never taken for a person's.
        if chat > 0 and store.set_flag(chat, "reachable", False):  # counted there, once
            log.info("user %s blocked the bot: nothing is sent to them now", chat)
        dropped = store.outbox_skip(chat)
        self.page = [row for row in self.page if row["chat_id"] != chat]
        if dropped:
            log.info("outbox: %d message(s) for %s dropped", dropped, chat)

    async def _lose(self, row, exc: Exception) -> None:
        why = _why(exc)
        first = store.outbox_lost(row["id"], why)
        log.warning("outbox: gave up on %s for %s after %d tries: %s",
                    _what(row), row["chat_id"], row["tries"] + 1, why)
        # Once per order or batch, kept by the outbox's own lost rows: a card
        # Telegram cannot take fails for everyone alike, and a restart must not
        # say it again.
        if first and self.on_lost is not None:
            try:
                await self.on_lost(row, why)
            except Exception:
                log.exception("outbox: the loss could not be told")


def _what(row) -> str:
    return f"order {row['order_id']}" if row["order_id"] is not None else f"{row['batch']}"


def _why(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def no_chat(exc: TelegramBadRequest) -> bool:
    """Whether Telegram refused a send for knowing no chat by that id — a
    person who never opened the bot, or deleted their account — rather than
    for what was sent: the one refusal that is the reader's, not the text's."""
    return "chat not found" in str(exc).lower()
