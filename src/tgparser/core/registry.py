"""Which sources run, and keeping them running.

A platform is a package under `tgparser/sources/<name>/` with an `adapter`
module exposing `build()`. Nothing in the core names one: the list comes from
SOURCES in the environment and is resolved by import, so adding a platform is a
new package plus a word in the configuration.

Which of those are read right now is a switch of its own: /off stops one
without a deploy and /on reads it again (switch). The switch is kept in the
database, and supervise() follows it.
"""

import asyncio
import html
import importlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Protocol, Self

from . import notify, store
from .models import Post

log = logging.getLogger(__name__)

# When this process came up. Read at import, which is close enough to the start
# for an uptime line and does not need a hook in __main__.
STARTED = time.time()

# What a source calls for every post it reads. False means the core has seen
# this one before, which a source may use to stop paging further back.
Sink = Callable[[Post], Awaitable[bool]]


class Source(Protocol):
    """Everything the core needs from a platform adapter."""

    #: The name under SOURCES, and the prefix of every `Post.source` it emits.
    name: str

    def validate(self) -> None:
        """Fail fast, at startup, on missing or nonsensical configuration."""

    def titles(self) -> dict[str, str]:
        """{Post.source: human-readable name}, for reports. May be empty."""

    async def run(self, sink: Sink) -> None:
        """Read the platform forever, handing every post to `sink`.

        Expected never to return. Whatever internal loops it needs are its own
        business — supervise() restarts the whole thing if it raises.
        """

    # Optional on top of the above, looked up with getattr and skipped when a
    # source does not have them:
    #   describe() -> list[str]   lines about its feeds for the bot's /list
    #   legend()   -> list[str]   footnotes those lines need
    #   vitals()   -> list[str]   how the platform itself is doing, printed
    #       under its line in /status: listing depth, last letter, today's
    #       failed requests. Escaped HTML, like describe().
    #   letters(n) -> list[str]   the last n items it handled, for /mail. Only
    #       a source that keeps a journal of its own has one; everything that
    #       goes through the pipeline is already in /stats and /last.
    #   add(ref) / drop(ref) -> str   runtime source management, wired to
    #       /add and /remove. Only a platform whose feeds are managed from the
    #       bot needs these; one configured from the environment does not.
    #       An add() that could not check the reference for a reason that
    #       clears by itself answers with a Later, and the bot asks again.
    #   owns(ref) -> bool   whether an /add or /remove argument is this
    #       source's — `r/forhire` is Reddit's. See owner().
    #   reads() -> list[str]   what it reads now, as the start of the
    #       Post.source it stamps, when that is more than its name: the
    #       mailbox's forums and, unless MAIL_LINKEDIN=0, its LinkedIn
    #       alerts. See reads().


class Later(str):
    """An /add answer that means "not now" rather than "no".

    A throttled check or a reader that is still reconnecting says nothing about
    the reference itself, so /add tries it again before passing this on. Still
    a str: everything that only prints the answer needs to know nothing — which
    is all /remove does with the one a disconnected Telegram reader gives it.
    """

    #: How long the other side asked to be left alone, when it said.
    wait: float | None

    def __new__(cls, text: str, wait: float | None = None) -> Self:
        later = super().__new__(cls, text)
        later.wait = wait
        return later


def load(names: list[str]) -> list[Source]:
    """Import and build every named adapter, or explain which one is missing."""
    root = __package__.rsplit(".", 1)[0]
    sources: list[Source] = []
    for name in names:
        if any(existing.name == name for existing in sources):
            # Two of one adapter is never what was meant, and for Telegram it is
            # actively destructive: a second client on the same StringSession
            # gets AUTH_KEY_DUPLICATED and the session is invalidated.
            raise SystemExit(f"SOURCES lists {name!r} more than once")
        package = f"{root}.sources.{name}"
        try:
            module = importlib.import_module(f"{package}.adapter")
        except ModuleNotFoundError as exc:
            missing = exc.name or ""
            if missing in (package, f"{package}.adapter", f"{root}.sources"):
                raise SystemExit(
                    f"SOURCES lists {name!r}, but there is no"
                    f" tgparser/sources/{name}/adapter.py"
                ) from exc
            # The adapter exists; something it imports does not. Saying which
            # beats "no such source" for a missing dependency or a typo in a
            # sibling module's name.
            raise SystemExit(f"source {name!r} needs {missing!r}, which is not installed") from exc
        except Exception as exc:
            # Adapters read their settings at import, so a malformed value —
            # TG_API_ID=abc — lands here. A traceback out of a dynamic import
            # says nothing about which source is at fault.
            raise SystemExit(
                f"source {name!r} failed to load: {type(exc).__name__}: {exc}"
            ) from exc
        if not hasattr(module, "build"):
            raise SystemExit(f"tgparser/sources/{name}/adapter.py has no build()")
        sources.append(module.build())
    return sources


def titles(sources: list[Source]) -> dict[str, str]:
    """Readable names for every feed, merged across sources, for the reports."""
    out: dict[str, str] = {}
    for source in sources:
        try:
            out.update(source.titles())
        except Exception:
            # A report is not worth failing over, and one broken adapter must
            # not blank out the names of the others.
            log.exception("could not list the feeds of source %s", source.name)
    return out


def _per_source(sources: list[Source], method: str) -> dict[str, list[str]]:
    """{source name: lines} from an optional reporting method.

    Optional because they are for the operator's /list and /status, and a
    source that has nothing interesting to say about itself should not have to
    say it. Keyed by source, so the bot can give each platform its own message.
    """
    out: dict[str, list[str]] = {}
    for source in sources:
        fn = getattr(source, method, None)
        if fn is None:
            continue
        try:
            out[source.name] = fn()
        except Exception:
            log.exception("source %s failed to %s itself", source.name, method)
    return out


def vitals(sources: list[Source]) -> dict[str, list[str]]:
    """{source name: lines about the platform itself}, for /status."""
    return _per_source(sources, "vitals")


def owner(sources: list[Source], ref: str) -> Source | None:
    """Which source an /add or /remove argument is for.

    A source whose references have a shape of their own says so through
    `owns(ref)`: `r/forhire` is Reddit's and nobody else's. The source without
    `owns` takes whatever is left — Telegram reads a bare word as a username,
    and its references (@name, t.me links, ids, chat titles) have no shape
    another platform could claim first.
    """
    managed = [s for s in sources if hasattr(s, "add") and hasattr(s, "drop")]
    for source in managed:
        owns = getattr(source, "owns", None)
        if owns is not None and owns(ref):
            return source
    return next((s for s in managed if not hasattr(s, "owns")), None)


async def manage(sources: list[Source], action: str, ref: str) -> str:
    """Run /add or /remove against the source the argument belongs to."""
    source = owner(sources, ref)
    if source is None:
        return (
            f"Не понимаю, чей это источник: «{html.escape(ref)}». "
            "Форматы — в /add без аргументов."
        )
    reply = await getattr(source, action)(ref)
    if action == "add" and not isinstance(reply, Later) and not is_on(source.name):
        # A subreddit added to a Reddit that is switched off is added, and
        # read only once Reddit is on again: said where it would be missed.
        reply += f"\n⏸ Источник {source.name} выключен — включить: /on {source.name}"
    return reply


def span(seconds: float) -> str:
    """A duration in the roughest unit that still means something.

    Shared by /status and the lines sources write for it, so "12м" means the
    same thing whoever printed it.
    """
    seconds = int(max(0, seconds))
    if seconds < 90:
        return f"{seconds}с"
    if seconds < 5400:
        return f"{seconds // 60}м"
    if seconds < 172800:
        return f"{seconds // 3600}ч"
    return f"{seconds // 86400}д"


def reads(sources: list[Source]) -> list[str]:
    """What the sources read now, as the start of the Post.source each
    stamps: a source's name, or what its optional reads() says. The bot
    offers a user the places to leave out from this, so a part a source
    does not read is no button; a source that cannot say is taken by its
    name, like one with nothing more to say."""
    out: list[str] = []
    for source in sources:
        fn = getattr(source, "reads", None)
        try:
            out.extend(fn() if fn is not None else [source.name])
        except Exception:
            log.exception("source %s failed to say what it reads", source.name)
            out.append(source.name)
    return out


def describe(sources: list[Source]) -> dict[str, list[str]]:
    """{source name: one line per feed}, for /list. Already escaped by whoever wrote it."""
    return _per_source(sources, "describe")


def legend(sources: list[Source]) -> dict[str, list[str]]:
    """{source name: the footnotes its lines need}."""
    return _per_source(sources, "legend")


# Backoff for a source that will not stay up. Capped, because the usual cause is
# an outage at the other end and there is nothing to do but keep trying quietly.
RESTART_MIN = 5.0
RESTART_MAX = 300.0
# A run that lasted this long, and got a clean cycle in along the way, counts as
# healthy, so the next failure starts the backoff over instead of inheriting
# yesterday's five minutes.
STABLE_AFTER = 60.0
# Same shape as llm._health and mail._health: a run of crashes reaches the
# admins, one does not, and a source that stays down does not repeat itself
# more often than this.
ALERT_AFTER = 2
ALERT_EVERY = 1800.0

# What every supervised source is doing, for the bot's /status. In memory on
# purpose: "crashes since this process started" is the number the operator
# wants, and it is meaningless across a restart of the service anyway.
health: dict[str, dict] = {}


def _state(name: str) -> dict:
    return health.setdefault(
        name, {"started_at": 0.0, "last_ok": 0.0, "restarts": 0, "fails": 0,
               "error": None, "alerted_at": None}
    )


def beat(name: str) -> None:
    """A source reporting that a cycle of its own came back clean.

    Called from inside the polling loops, so it must never raise into one: a
    status board that can take down the source it watches is worse than no
    status board. Nothing here can — it is a dict write and a clock read.
    """
    state = _state(name)
    state["last_ok"] = time.time()
    state["error"] = None


async def _alert_crash(name: str, state: dict) -> None:
    """Tell the admins about a source that will not stay up.

    Without this /status only answers when somebody thinks to ask it, and the
    whole point is that nobody thinks to ask until orders have stopped arriving.
    """
    if state["fails"] < ALERT_AFTER:
        return
    now = asyncio.get_running_loop().time()
    if state["alerted_at"] is not None and now - state["alerted_at"] < ALERT_EVERY:
        return
    state["alerted_at"] = now
    try:
        await notify.alert(
            f"🚨 <b>Источник {html.escape(name)} не держится</b>\n"
            f"{state['fails']} падений подряд, заказы оттуда не идут.\n\n"
            # Collapsed, and cut before escaping: a cut through "&amp;" is a
            # message Telegram refuses, and then the alert is lost.
            f"<blockquote expandable>{html.escape(str(state['error'] or '?')[:600])}"
            "</blockquote>\n\n"
            "Подробности: /status"
        )
    except Exception:
        # An alert that cannot be sent must not take down the supervisor that
        # was already reporting a problem — but swallowing it whole leaves a
        # broken delivery channel invisible in the one place it matters.
        log.exception("could not alert about source %s", name)


# --- switched off from the bot -----------------------------------------------

# One per supervised source, set by switch() so that its supervisor stops or
# starts it at once rather than at its next look. Made by supervise() itself:
# an Event belongs to the event loop it is first waited in.
_switched: dict[str, asyncio.Event] = {}


def is_on(name: str) -> bool:
    """Whether the source `name` is to be read: not switched off with /off.

    A read of the switch that fails counts as on — what every source was
    before there was a switch — rather than raising into the supervisor, which
    must never raise: a supervisor that dies ends the whole process.
    """
    try:
        return store.source_off(name) is None
    except Exception:
        log.exception("could not read whether source %s is switched off", name)
        return True


def switch(name: str, on: bool, by: int | None = None, by_name: str | None = None) -> bool:
    """Switch a source on or off: /on and /off. True when it changed.

    Written down first, so that a restart or a deploy keeps it as it was left;
    then the source's supervisor is woken to stop or start it now.
    """
    off = None if on else {"by": by, "by_name": by_name, "at": store.now()}
    changed = store.switch_source(name, off)
    if changed:
        log.info("source %s switched %s by %s", name, "on" if on else "off", by)
        if (event := _switched.get(name)) is not None:
            event.set()
    return changed


async def _while_off(name: str, switched: asyncio.Event) -> None:
    """Wait for /on. Cleared before each look, and nothing awaits between the
    two, so a switch made in between cannot be missed."""
    log.info("source %s is switched off: not read until /on %s", name, name)
    while True:
        switched.clear()
        if is_on(name):
            break
        await switched.wait()
    log.info("source %s switched on: reading from where it stopped", name)


async def _run_while_on(source: Source, sink: Sink, switched: asyncio.Event) -> bool:
    """source.run(sink) until it returns or raises — what it raises comes out
    of here — or until the source is switched off, which cancels it: then True.

    A task of its own rather than a plain await, so that /off can cancel the
    reading without cancelling the supervisor. Cancelled, a source stops the
    way it does when the process stops: it closes what it opened, and its
    cursors stay where the sink had the posts, so /on reads on from there.
    """
    run = asyncio.ensure_future(source.run(sink))
    try:
        while True:
            switched.clear()
            if not is_on(source.name):
                return True
            woken = asyncio.ensure_future(switched.wait())
            try:
                await asyncio.wait((run, woken), return_when=asyncio.FIRST_COMPLETED)
            finally:
                woken.cancel()
            if run.done():
                if run.cancelled():
                    # Not by us: a cancellation the source's own code let out
                    # (Telethon cancels its pending requests when its
                    # connection drops). Raised as it is, it would read as the
                    # supervisor's own and end it without a word; it is a
                    # crash like any other.
                    raise RuntimeError("the run was cancelled from inside the source")
                run.result()
                return False
    finally:
        # Here on /off, and on the supervisor's own cancellation when the
        # process stops — which must not leave a reader running on its own.
        if not run.done():
            run.cancel()
            # wait() rather than await: it leaves the run's own cancellation
            # where it is, and raises only if this task is cancelled meanwhile.
            await asyncio.wait((run,))
            if not run.cancelled() and run.exception() is not None:
                log.error("source %s failed while stopping", source.name,
                          exc_info=run.exception())
        elif not run.cancelled():
            # A run that crashed just as the process was told to stop: read,
            # so that asyncio does not report it as never retrieved.
            run.exception()


async def _backoff(name: str, switched: asyncio.Event, delay: float) -> bool:
    """Wait `delay` before a restart; True when the source is switched off
    in the meantime, which ends the wait at once."""
    switched.clear()
    if not is_on(name):
        return True
    try:
        await asyncio.wait_for(switched.wait(), delay)
    except TimeoutError:
        return False
    return True


async def supervise(source: Source, sink: Sink) -> None:
    """Run one source forever, surviving anything it throws.

    This is what makes the sources independent: an expired Telegram session or
    a Reddit outage takes down its own adapter and nothing else. Before this
    the whole process died and systemd was the retry loop.

    It also follows the source's switch: a source switched off with /off is
    stopped and waits for /on, which is neither a crash nor a restart.
    """
    delay = RESTART_MIN
    state = _state(source.name)
    switched = _switched[source.name] = asyncio.Event()
    while True:
        if not is_on(source.name):
            await _while_off(source.name, switched)
            # Back on: a clean slate. The crashes from before it was switched
            # off are not this run's to back off from or to alert about.
            delay = RESTART_MIN
            state.update(fails=0, error=None, alerted_at=None)
        started = asyncio.get_running_loop().time()
        state["started_at"] = time.time()
        try:
            if await _run_while_on(source, sink, switched):
                continue
            log.warning("source %s stopped on its own", source.name)
            state["error"] = "остановился сам"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("source %s crashed", source.name)
            state["error"] = f"{type(exc).__name__}: {exc}"
        state["restarts"] += 1
        # Time alone is not health. A polling source waits out its interval
        # first and asks second, so one whose first request fails every time
        # still ran for minutes before each crash — and read as recovered
        # every time, so its crashes never added up to an alert.
        lasted = asyncio.get_running_loop().time() - started >= STABLE_AFTER
        if lasted and state["last_ok"] >= state["started_at"]:
            delay = RESTART_MIN
            # A source that ran an hour and then died is not the one to shout
            # about; the counter is for the one that cannot get off the ground.
            state["fails"] = 1
            state["alerted_at"] = None
        else:
            state["fails"] += 1
        await _alert_crash(source.name, state)
        log.info("restarting source %s in %.0fs", source.name, delay)
        if await _backoff(source.name, switched, delay):
            # Switched off meanwhile, and perhaps on again before this looked:
            # /off and /on do not wait out a crash's backoff, and what follows
            # them is a clean slate, as after any /on.
            delay = RESTART_MIN
            state.update(fails=0, error=None, alerted_at=None)
            continue
        delay = min(delay * 2, RESTART_MAX)
