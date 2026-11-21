"""The bot's pulse, for a monitor outside the box: HEARTBEAT_URL requested
every HEARTBEAT_EVERY seconds while the bot is well, and not while it is not
(docs/operations.md, Watched from outside).

Every alert the bot has goes out through the bot itself, so the failures that
matter most are the ones it cannot tell: the process dead or crash-looping,
the box or its network down, the event loop wedged, the token revoked,
Telegram out of reach. A monitor that expects a request every few minutes —
healthchecks.io and the like — and alerts its owner by mail when they stop
hears all of them by their silence. Unset, nothing is requested.

"Well" is kept to what the bot owns and cannot report by itself:

  the loop     the request is made from the event loop, so a dead process, a
               wedged loop, a box or a network that is down send none;
  Telegram     answers the bot (getMe with its token): a revoked token or a
               Telegram out of reach is a bot that can neither deliver nor
               alert, which only a silence can tell;
  the outbox   with a message due, something went out in the last
               OUTBOX_LATE: a sender that stopped, a database that refuses
               writes, requests that hang;
  the sources  none switched on is the one the supervisor alerts about — a
               run of crashes and no clean cycle since — so that alert is
               heard even when it cannot get out.

Left out on purpose: a model provider that is down holds the queue by design
and is alerted by the bot, and a site a source reads that is down is the
source's to report; counted here, the monitor would go red with every outage
elsewhere and be learned to be ignored.
"""

import asyncio
import logging
import time

import aiohttp

from ..core import registry, store
from ..core.config import cfg
from . import telegram as delivery

log = logging.getLogger(__name__)

# Seconds a message may be due with nothing sent at all before the outbox
# counts as stuck. Nothing the bot waits out on purpose is this long: a
# broadcast to everyone goes on sending all the while, a flood wait of
# Telegram's is seconds to minutes, a write the database refused is tried
# again within one.
OUTBOX_LATE = 600.0
# Seconds Telegram and the monitor each get to answer.
TIMEOUT = 30
USER_AGENT = "tg-parser/0.1 (+https://github.com/nightloom-dev/tg-parser)"


async def trouble(since: float) -> str | None:
    """Why the bot is not well, in a few words for the log, or None.
    `since`: when the heartbeat started, which stands for the last message
    sent until the outbox has sent one."""
    for name, state in registry.health.items():
        if (state["fails"] >= registry.ALERT_AFTER and state["error"] is not None
                and registry.is_on(name)):
            return f"source {name} does not stay up: {state['error']}"[:300]
    now = time.time()
    if store.outbox_due(now, 1):
        sender = delivery.sender
        # The moments the sender let a message go: on the real clock, the
        # one this process runs on.
        last = sender.sent_at[-1] if sender is not None and sender.sent_at else since
        if now - last > OUTBOX_LATE:
            return f"the outbox has sent nothing for {(now - last) / 60:.0f} min with messages due"
    try:
        await delivery.bot.get_me(request_timeout=TIMEOUT)
    except Exception as exc:
        # The kind of failure only: the request's own words may carry the
        # address it went to, which holds the token.
        return f"Telegram does not answer the bot: {type(exc).__name__}"
    return None


class Heartbeat:
    """One beat at a time (`beat`), and what was last said about them, so
    the log has a line when something changes rather than one a beat."""

    def __init__(self, since: float | None = None) -> None:
        self.since = time.time() if since is None else since
        self.withheld: str | None = None
        self.unheard: str | None = None

    async def beat(self, session: aiohttp.ClientSession) -> bool:
        """Request HEARTBEAT_URL if the bot is well: whether the monitor
        heard it."""
        try:
            why = await trouble(self.since)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A database that cannot be read is not a bot that is well.
            why = f"the check failed: {type(exc).__name__}: {exc}"[:300]
        if why != self.withheld:
            if why is None:
                log.info("heartbeat: the bot is well again, the monitor hears it")
            else:
                log.warning("heartbeat: withheld, the monitor will raise the alarm: %s", why)
            self.withheld = why
        if why is not None:
            return False
        failed = await _ping(session)
        if failed != self.unheard:
            if failed is None:
                log.info("heartbeat: the monitor hears it")
            else:
                log.warning("heartbeat: the monitor did not take it: %s", failed)
            self.unheard = failed
        return failed is None


async def _ping(session: aiohttp.ClientSession) -> str | None:
    """One request to the monitor: None, or why it did not go. Never with
    the address in it, which is the monitor's secret: whoever has it can keep
    the check green."""
    try:
        async with session.get(cfg.heartbeat_url) as answer:
            if answer.status >= 400:
                return f"HTTP {answer.status}"
    except (TimeoutError, aiohttp.ClientError) as exc:
        return type(exc).__name__
    return None


async def loop() -> None:
    """Beat every HEARTBEAT_EVERY seconds, the first at once, for as long as
    the bot runs. Started only with HEARTBEAT_URL set (__main__)."""
    heart = Heartbeat()
    log.info("heartbeat: every %.0fs while the bot is well", cfg.heartbeat_every)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT),
                                     headers={"User-Agent": USER_AGENT}) as session:
        while True:
            try:
                await heart.beat(session)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Never out of here: until_stopped would end the bot over its
                # pulse. The kind only, for the address's sake (_ping); the
                # missing request says the rest.
                log.error("heartbeat: a beat failed: %s", type(exc).__name__)
            await asyncio.sleep(cfg.heartbeat_every)
