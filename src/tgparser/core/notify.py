"""Where the core hands finished work to the outside world.

Three functions, filled in by __main__ with the delivery channel's own. The
core calls them and never imports the channel, which is what keeps aiogram out
of everything upstream of it — and lets the tests swap a list for a bot.
`Owed` keeps the alerts a source could not get through until they are.

Deliberately module-level names rather than an injected object: it is the
same wiring the bot already uses for the source commands, and a registry of one
implementation is not worth a protocol.
"""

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
# with nobody to read it. The bot keeps the alerts it owes at the same pace.
AGAIN = (60, 120, 300, 600, 1800, 3600)


class Owed:
    """The alerts a source has yet to get through to the admins, oldest first.

    `tell(text)` sends a new one after whatever is still owed, `tell()` only
    what is owed. One that reaches no admin — Telegram down, every admin's
    chat refusing it — stays owed, before anything newer: a loss told to
    nobody is a loss nobody hears of. `tell()` tries it again once the wait
    after the last try that reached nobody has passed (AGAIN), and only says
    it is owed until then; a new one is tried at once all the same, behind
    it. Kept in memory, on the source object `registry.supervise` keeps
    across restarts of the source; a restart of the process forgets them,
    and the bot has logged each one whole that reached nobody.
    """

    def __init__(self) -> None:
        self._texts: list[str] = []
        # Tries in a row that reached nobody, and when the next may be made.
        self._missed = 0
        self._next = 0.0

    async def tell(self, text: str | None = None) -> bool:
        """Whether nothing is owed any more."""
        if text is not None:
            self._texts.append(text)
        elif self._texts and time.monotonic() < self._next:
            return False
        while self._texts:
            # Taken off before the send and put back if it fails: two readers
            # of one source telling at once must not both send the same one.
            first = self._texts.pop(0)
            try:
                told = await alert(first)
            except Exception:
                log.exception("could not alert, kept for the next try: %s", first)
                told = False
            if not told:
                self._texts.insert(0, first)
                self._next = time.monotonic() + AGAIN[min(self._missed, len(AGAIN) - 1)]
                self._missed += 1
                return False
        self._missed = 0
        return True
