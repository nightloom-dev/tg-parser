"""Where the core hands finished work to the outside world.

Three functions, filled in by __main__ with the delivery channel's own. The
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


# Send the card for a new order to the users it matches.
deliver: Callable[[int, dict, list[str]], Awaitable[None]] = _unwired
# Operational trouble, to the operators only — never to an order feed.
alert: Callable[[str], Awaitable[None]] = _unwired


async def _no_more(order_id: int, source: str) -> None:
    """Nothing: the card went to everyone it matched when it was new."""


# A repost folded into an order (pipeline._fold), with where it came from
# (Post.source). Who it reaches that the order did not — a user who left out
# where the order came from and keeps where this copy did — is the bot's to
# work out, since only the bot names a place. Quiet when unwired, unlike the
# two above: the card itself went out already, and what an unwired one misses
# is only those few.
reposted: Callable[[int, str], Awaitable[None]] = _no_more
