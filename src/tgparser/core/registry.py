"""Which sources run, and keeping them running.

A platform is a package under `tgparser/sources/<name>/` with an `adapter`
module exposing `build()`. Nothing in the core names one: the list comes from
SOURCES in the environment and is resolved by import, so adding a platform is a
new package plus a word in the configuration.
"""

import asyncio
import importlib
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

from .models import Post

log = logging.getLogger(__name__)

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
    #   add(ref) / drop(ref) -> str   runtime source management, wired to
    #       /add and /remove. Only a platform whose feeds are discovered at
    #       runtime needs these; one configured from the environment does not.


def load(names: list[str]) -> list[Source]:
    """Import and build every named adapter, or explain which one is missing."""
    sources: list[Source] = []
    for name in names:
        try:
            module = importlib.import_module(f"..sources.{name}.adapter", __package__)
        except ModuleNotFoundError as exc:
            missing = exc.name or ""
            if missing.startswith(f"{__package__.rsplit('.', 1)[0]}.sources.{name}"):
                raise SystemExit(
                    f"SOURCES lists {name!r}, but there is no"
                    f" tgparser/sources/{name}/adapter.py"
                ) from exc
            # The adapter exists; something it imports does not. Saying which
            # beats "no such source" for a missing optional dependency.
            raise SystemExit(f"source {name!r} needs {missing!r}, which is not installed") from exc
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


def _lines(sources: list[Source], method: str) -> list[str]:
    """Collect an optional reporting method that returns lines of text.

    Optional because they are for the operator's /list, and a source that has
    nothing interesting to say about itself should not have to say it.
    """
    out: list[str] = []
    for source in sources:
        fn = getattr(source, method, None)
        if fn is None:
            continue
        try:
            out.extend(fn())
        except Exception:
            log.exception("source %s failed to %s itself", source.name, method)
    return out


def describe(sources: list[Source]) -> list[str]:
    """One line per feed, for /list. Already escaped by whoever wrote it."""
    return _lines(sources, "describe")


def legend(sources: list[Source]) -> list[str]:
    """The footnotes those lines need."""
    return _lines(sources, "legend")


# Backoff for a source that will not stay up. Capped, because the usual cause is
# an outage at the other end and there is nothing to do but keep trying quietly.
RESTART_MIN = 5.0
RESTART_MAX = 300.0
# A run that lasted this long counts as healthy, so the next failure starts the
# backoff over instead of inheriting yesterday's five minutes.
STABLE_AFTER = 60.0


async def supervise(source: Source, sink: Sink) -> None:
    """Run one source forever, surviving anything it throws.

    This is what makes the sources independent: an expired Telegram session or
    an Apify outage takes down its own adapter and nothing else. Before this
    the whole process died and systemd was the retry loop.
    """
    delay = RESTART_MIN
    while True:
        started = asyncio.get_running_loop().time()
        try:
            await source.run(sink)
            log.warning("source %s stopped on its own", source.name)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("source %s crashed", source.name)
        if asyncio.get_running_loop().time() - started >= STABLE_AFTER:
            delay = RESTART_MIN
        log.info("restarting source %s in %.0fs", source.name, delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, RESTART_MAX)
