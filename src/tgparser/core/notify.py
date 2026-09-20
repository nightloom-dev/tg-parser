"""Where the core hands finished work to the outside world.

Three functions, filled in by __main__ with the delivery channel's own. The
core calls them and never imports the channel, which is what keeps aiogram out
of everything upstream of it — and lets the tests swap a list for a bot.

Deliberately three module-level names rather than an injected object: it is the
same wiring the bot already uses for the source commands, and a registry of one
implementation is not worth a protocol.
"""

import logging
from collections.abc import Awaitable, Callable

log = logging.getLogger(__name__)


async def _unwired(*args: object, **kwargs: object) -> None:
    log.warning("notification dropped: no delivery channel wired up")


# Send the card for a new order.
deliver: Callable[[int, dict, list[str]], Awaitable[None]] = _unwired
# Rewrite an already-sent card, because a repost added a link to it.
refresh: Callable[[int, dict, list[str]], Awaitable[None]] = _unwired
# Operational trouble, to the operators only — never to an order feed.
alert: Callable[[str], Awaitable[None]] = _unwired
