"""Where the core hands finished work to the outside world.

Three functions, filled in by __main__ with the delivery channel's own. The
core calls them and never imports the channel, which is what keeps aiogram out
of everything upstream of it — and lets the tests swap a list for a bot.
`Owed` keeps the alerts that could not get through until they are: the one
keeper, the sources' and the bot's alike.

Deliberately module-level names rather than an injected object: it is the
same wiring the bot already uses for the source commands, and a registry of one
implementation is not worth a protocol.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import NoReturn

log = logging.getLogger(__name__)


async def _unwired(*args: object, **kwargs: object) -> NoReturn:
    """Loud on purpose.

    Returning quietly would make a missed `_wire` call invisible and permanent:
    by the time delivery is attempted the post is already claimed in `seen` and
    the order already in `orders`, so nothing would ever retry it and the order
    would be lost for good. Better to fail where it can still be noticed.
    """
    raise RuntimeError(
        "no delivery channel wired up — __main__._wire must run before the pipeline"
    )


# Send the card for a new order to the users it matches.
deliver: Callable[[int, dict, list[str]], Awaitable[None]] = _unwired
# Operational trouble, to the operators only — never to an order feed. Says
# whether at least one admin got it, and never raises for one that did not:
# the caller is reporting trouble already, and only one that owes the admins
# something — a loss, the hours it lost — needs to know, to keep it (Owed).
# A text Telegram takes in no form says yes, logged whole: kept, it would be
# refused on every try and hold every later one behind it.
alert: Callable[[str], Awaitable[bool]] = _unwired


async def _no_more(order_id: int, source: str) -> None:
    """Nothing: the card went to everyone it matched when it was new."""


# A repost folded into an order (pipeline._fold), with where it came from
# (Post.source). Who it reaches that the order did not — a user who left out
# where the order came from and keeps where this copy did — is the bot's to
# work out, since only the bot names a place. Quiet when unwired, unlike the
# two above: the card itself went out already, and what an unwired one misses
# is only those few.
reposted: Callable[[int, str], Awaitable[None]] = _no_more


# Seconds an alert that reached no admin waits before it is tried again: each
# try in a row that reaches nobody waits the next of these, the last for as
# long as it lasts. An admin who never opened the bot, or blocked it, can be
# out of reach for days, and a try at every poll is a log line at every poll
# with nobody to read it. Every Owed keeps this pace, the bot's included.
AGAIN = (60, 120, 300, 600, 1800, 3600)
# The most alerts one keeper holds. An outage longer than the outbox's
# backoff gives up on every card due, each with an alert of its own, and
# the admins would get them one message each once Telegram is back: past
# these, an alert is logged whole and only counted, and one more message
# says how many.
KEPT = 10


class Owed:
    """The alerts yet to get through to the admins, oldest first: the one
    keeper of "kept until an admin got it", the sources' and the bot's.

    `tell(text)` sends a new one after whatever is still owed, `tell()` only
    what is owed. One that reaches no admin — Telegram down, every admin's
    chat refusing it — stays owed, before anything newer: a loss told to
    nobody is a loss nobody hears of. `tell()` tries it again once the wait
    after the last try that reached nobody has passed (AGAIN), and only says
    it is owed until then; a new one is tried at once all the same, behind
    it. Once everything owed got through, the waits start over from the
    first. An alert is let go only once an admin got it: a send cut off —
    the source switched off, the process stopping — leaves it owed. Past
    KEPT owed, a new one is logged whole and counted instead, and the count
    is the last message once the rest got through.

    A source calls `tell()` with every read. `alone`: the keeper also tries
    again by itself, in a task it holds, once each wait is over — for a
    caller with no next read to bring it along, as the bot's outbox, which
    may never lose another card. Kept in memory: a source's on the source
    object `registry.supervise` keeps across restarts of the source; a
    restart of the process forgets them, and the bot has logged each one
    whole that reached nobody. `send` is what sends one, `alert` when not
    given; `clock`, what the waits are counted on.
    """

    def __init__(self, *, alone: bool = False,
                 send: Callable[[str], Awaitable[bool]] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._texts: list[str] = []
        # The alerts past KEPT, logged and not kept: how many.
        self._cut = 0
        # Tries in a row that reached nobody, and when the next may be made.
        self._missed = 0
        self._next = 0.0
        self._send = send
        self._clock = clock
        self._alone = alone
        # The task that tries again by itself, and the one asleep, if any.
        self._later: asyncio.Task | None = None
        self._asleep: asyncio.Task | None = None
        # The texts whose send raised, each logged whole once.
        self._raised: set[str] = set()

    def __len__(self) -> int:
        """How many messages are owed: none is `not owed`."""
        return len(self._texts) + bool(self._cut)

    def drop(self, text: str) -> bool:
        """Take back an alert that is no longer true before an admin got it
        — a mailbox down that answers again: whether it was still owed."""
        if text not in self._texts:
            return False
        self._texts.remove(text)
        self._raised.discard(text)
        return True

    async def tell(self, text: str | None = None) -> bool:
        """Whether nothing is owed any more."""
        if text is not None and len(self._texts) < KEPT:
            self._texts.append(text)
        elif text is not None:
            self._cut += 1
            log.error("an alert past the %d kept for the admins, counted and not kept: %s",
                      KEPT, text)
        elif self and self._clock() < self._next:
            return False
        while self:
            # Taken off before the send, so that two telling at once do not
            # both send the same one, and put back unless an admin got it —
            # in a finally, since a cancelled send raises past everything else.
            cut = 0 if self._texts else self._cut
            if cut:
                self._cut, first = 0, (
                    f"⚠️ <b>Ещё алертов, не дошедших до админов: {cut}</b>\n"
                    f"Пока до админов было не достучаться, хранились только первые {KEPT},"
                    " остальные целиком в логе бота.")
            else:
                first = self._texts.pop(0)
            told = False
            try:
                told = await self._try(first)
            finally:
                if not told and cut:
                    self._cut += cut
                elif not told:
                    self._texts.insert(0, first)
            if not told:
                self._next = self._clock() + AGAIN[min(self._missed, len(AGAIN) - 1)]
                self._missed += 1
                self._again()
                return False
        self._missed = 0
        return True

    async def _try(self, text: str) -> bool:
        """One send: whether an admin got it. The bot's alert never raises
        and logs what reached nobody itself; one that raises all the same is
        logged here, whole the first time and in one line after, as the bot
        logs a try that reached nobody again."""
        try:
            told = bool(await (self._send or alert)(text))
        except Exception as exc:
            if text in self._raised:
                log.warning("could not alert again, still kept: %s: %s | %s",
                            type(exc).__name__, exc, text.split("\n", 1)[0][:200])
            else:
                self._raised.add(text)
                log.exception("could not alert, kept for the next try: %s", text)
            return False
        if told:
            self._raised.discard(text)
        return told

    def _again(self) -> None:
        """With `alone`, the next try is the keeper's own, once the wait is
        over. One asleep already is started over: the wait may have started
        over too, after everything owed got through, and be shorter than the
        one it sleeps. One trying now waits again afterwards, from `_next`."""
        if not self._alone:
            return
        if self._later is not None and not self._later.done():
            if self._asleep is not self._later:
                return
            self._later.cancel()
        self._later = asyncio.create_task(self._retry())

    async def _retry(self) -> None:
        me = asyncio.current_task()
        while self:
            self._asleep = me
            try:
                await asyncio.sleep(max(0.0, self._next - self._clock()))
            finally:
                if self._asleep is me:
                    self._asleep = None
            await self.tell()
