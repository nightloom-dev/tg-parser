"""The registry: building the sources, supervising them, and their alerts.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import logging

from src.tgparser.core import notify, registry
from src.tgparser.sources.reddit import adapter as reddit
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import subreddits


def test_registry_builds_a_platform_named_only_in_the_configuration():
    """Adding a platform is a package plus a word in SOURCES — the core never
    names one, so this is the test that keeps that true."""
    built = registry.load(["telegram", "reddit"])
    assert [s.name for s in built] == ["telegram", "reddit"]
    assert isinstance(built[0], reader.TelegramSource)
    assert isinstance(built[1], reddit.RedditSource)

    # Reports merge across platforms, and a source with nothing to say is skipped.
    with subreddits("forhire"):
        assert registry.titles(built)["reddit:forhire"] == "r/forhire"
        assert any("r/forhire" in line for line in registry.describe(built)["reddit"])
    assert registry.legend(built)["reddit"], "the /list footnotes come from the sources too"
    assert registry.describe([object()]) == {}, "describe() is optional"

    try:
        registry.load(["hackernews"])
    except SystemExit as exc:
        assert "hackernews" in str(exc), "the message must name the missing adapter"
    else:
        raise AssertionError("an unknown source must not start silently")


def test_one_source_failing_leaves_the_others_alone():
    """The whole point of the supervisor: an expired session or a Reddit outage
    is that source's problem and nobody else's."""
    runs = {"bad": 0, "good": 0}

    class Bad:
        name = "bad"

        async def run(self, sink):
            runs["bad"] += 1
            raise RuntimeError("provider is down")

    class Good:
        name = "good"

        async def run(self, sink):
            runs["good"] += 1
            while True:
                await asyncio.sleep(0.01)

    async def go():
        tasks = [asyncio.create_task(registry.supervise(s, None)) for s in (Bad(), Good())]
        await asyncio.sleep(0.2)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    quiet = logging.getLogger("src.tgparser.core.registry")
    level, registry.RESTART_MIN = quiet.level, 0.01
    quiet.setLevel(logging.CRITICAL)
    try:
        asyncio.run(go())
    finally:
        quiet.setLevel(level)
        registry.RESTART_MIN = 5.0

    assert runs["bad"] > 1, "a crashed source is restarted"
    assert runs["good"] == 1, "and the healthy one is never touched"


def test_one_source_cannot_be_started_twice():
    """Two TelegramSources share one StringSession, and Telegram answers a
    second client on it with AUTH_KEY_DUPLICATED — the session is then dead."""
    try:
        registry.load(["telegram", "telegram"])
    except SystemExit as exc:
        assert "more than once" in str(exc)
    else:
        raise AssertionError("SOURCES=telegram telegram must not start two clients")


def test_supervise_shouts_when_a_source_will_not_stay_up():
    """/status only answers when somebody asks it, and nobody asks until the
    orders have already stopped."""
    class Broken:
        name = "broken"
        runs = 0

        async def run(self, sink):
            Broken.runs += 1
            raise RuntimeError("reddit said no")

    sent = []

    async def catch(text):
        sent.append(text)

    async def go():
        task = asyncio.create_task(registry.supervise(Broken(), None))
        for _ in range(2000):
            if Broken.runs >= 4:
                break
            await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    quiet = logging.getLogger("src.tgparser.core.registry")
    level, saved_min, saved_max = quiet.level, registry.RESTART_MIN, registry.RESTART_MAX
    saved_alert, saved_health = notify.alert, dict(registry.health)
    quiet.setLevel(logging.CRITICAL)
    registry.RESTART_MIN = registry.RESTART_MAX = 0.0
    notify.alert = catch
    try:
        asyncio.run(go())
    finally:
        quiet.setLevel(level)
        registry.RESTART_MIN, registry.RESTART_MAX = saved_min, saved_max
        notify.alert = saved_alert
        state = registry.health.pop("broken", {})
        registry.health.update(saved_health)

    assert Broken.runs >= 4, "the supervisor keeps restarting it"
    assert len(sent) == 1, "one alert per run of crashes, not one per crash"
    assert "broken" in sent[0] and "reddit said no" in sent[0]
    assert state["restarts"] >= 4 and state["fails"] >= 4, "and /status keeps the count"


def test_a_source_that_never_gets_a_clean_cycle_is_alerted_however_long_it_waits():
    """A polling source waits out its interval first and asks second. One whose
    first request fails every time ran for minutes before each crash, and used
    to read as recovered every time — so it was never alerted about at all."""

    class Patient:
        name = "patient"
        runs = 0

        async def run(self, sink):
            Patient.runs += 1
            raise RuntimeError("HTTP 400")

    class Flaky:
        name = "flaky"
        runs = 0

        async def run(self, sink):
            Flaky.runs += 1
            registry.beat("flaky")  # a clean cycle, then the crash
            raise RuntimeError("one bad cycle")

    sent = []

    async def catch(text):
        sent.append(text)

    async def go(source):
        task = asyncio.create_task(registry.supervise(source, None))
        for _ in range(2000):
            if type(source).runs >= 4:
                break
            await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    quiet = logging.getLogger("src.tgparser.core.registry")
    saved = (quiet.level, registry.RESTART_MIN, registry.RESTART_MAX, registry.STABLE_AFTER,
             notify.alert, dict(registry.health))
    quiet.setLevel(logging.CRITICAL)
    # Every run "lasts": all that is left to tell them apart is the clean cycle.
    registry.RESTART_MIN = registry.RESTART_MAX = registry.STABLE_AFTER = 0.0
    notify.alert = catch
    try:
        asyncio.run(go(Patient()))
        asyncio.run(go(Flaky()))
    finally:
        (level, registry.RESTART_MIN, registry.RESTART_MAX, registry.STABLE_AFTER,
         notify.alert, health) = saved
        quiet.setLevel(level)
        registry.health.clear()
        registry.health.update(health)
    assert len(sent) == 1 and "patient" in sent[0], sent
    assert not any("flaky" in text for text in sent), \
        "a source that keeps getting clean cycles in is only unlucky, not down"
