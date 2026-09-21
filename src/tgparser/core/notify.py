"""Where the core hands finished work to the outside world.

Four functions, filled in by __main__ with the delivery channel's own. The
core calls them and never imports the channel, which is what keeps aiogram out
of everything upstream of it — and lets the tests swap a list for a bot.

Deliberately module-level names rather than an injected object: it is the
same wiring the bot already uses for the source commands, and a registry of one
implementation is not worth a protocol.
"""

import logging
from collections.abc import Awaitable, Callable

log = logging.getLogger(__name__)


async def _unwired(*args: object, **kwargs: object) -> None:
    """Loud on purpose.

    Returning quietly would make a missed `_wire` call invisible and permanent:
    by the time delivery is attempted the post is already claimed in `seen` and
    the order already in `orders`, so nothing would ever retry it and the order
    would be lost for good. Better to fail where it can still be noticed.
    """
    raise RuntimeError(
        "no delivery channel wired up — __main__._wire must run before the pipeline"
    )


# Send the card for a new order.
deliver: Callable[[int, dict, list[str]], Awaitable[None]] = _unwired
# Rewrite an already-sent card, because a repost added a link to it.
refresh: Callable[[int, dict, list[str]], Awaitable[None]] = _unwired
# Operational trouble, to the operators only — never to an order feed.
alert: Callable[[str], Awaitable[None]] = _unwired
# A forum topic, already whole: the mailbox source skips both model stages, so
# there is no order row to hang it off and nothing to refresh later.
deliver_forum: Callable[[dict], Awaitable[None]] = _unwired
