"""The registry: building the sources, supervising them, and their alerts.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import logging
import sqlite3

from src.tgparser.core import notify, registry, store
from src.tgparser.sources.reddit import adapter as reddit
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import patched, subreddits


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
            # The supervisor's count, not the run's: a run is a task of its
            # own (so /off can cancel it), and is counted a step after it fails.
            if registry.health.get("broken", {}).get("restarts", 0) >= 4:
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


def test_a_source_switched_off_stops_at_once_and_waits_for_on():
    """/off stops a platform with no deploy: its run is cancelled — not a
    crash, not a restart, nobody alerted — and /on starts it again. The
    switch is in the database, so a source switched off before a restart
    is not started by it."""
    events = []

    class Steady:
        name = "steady"

        async def run(self, sink):
            events.append("run")
            try:
                while True:
                    await asyncio.sleep(0.002)
            finally:
                # What a source opened is closed when it is stopped.
                events.append("closed")

    sent = []

    async def catch(text):
        sent.append(text)

    async def until(what, ticks=500):
        for _ in range(ticks):
            if what():
                return
            await asyncio.sleep(0.002)
        raise AssertionError(f"never came: {events}")

    async def go():
        task = asyncio.create_task(registry.supervise(Steady(), None))
        await until(lambda: events == ["run"])
        assert registry.switch("steady", on=False, by=7, by_name="Анна")
        assert not registry.switch("steady", on=False, by=8), "a second /off changes nothing"
        await until(lambda: events == ["run", "closed"])
        await asyncio.sleep(0.02)
        assert events == ["run", "closed"], "and nothing starts it while it is off"
        assert registry.switch("steady", on=True, by=7)
        await until(lambda: events == ["run", "closed", "run"])
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert events[-1] == "closed", "a stop of the process closes it the same way"

    async def cold():
        task = asyncio.create_task(registry.supervise(Steady(), None))
        await asyncio.sleep(0.02)
        assert events == [], "switched off before the start: not started at all"
        registry.switch("steady", on=True)
        await until(lambda: events == ["run"])
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    saved_alert, saved_health = notify.alert, dict(registry.health)
    notify.alert = catch
    try:
        asyncio.run(go())
        state = dict(registry.health["steady"])
        store.switch_source("steady", {"by": 7, "at": store.now()})
        assert store.source_off("steady")["by"] == 7, "the first /off is who switched it off"
        events.clear()
        asyncio.run(cold())
    finally:
        notify.alert = saved_alert
        registry.health.clear()
        registry.health.update(saved_health)
        store.switch_source("steady", None)
    assert state["restarts"] == 0 and state["fails"] == 0 and not state["error"], \
        "/off is not a crash: /status counts none and nobody is alerted"
    assert sent == []
    assert registry.is_on("steady")

    # The switch cannot take the supervisor down: a read of it that fails
    # counts as on, which is what every source was before there was one.
    def broken(name):
        raise sqlite3.OperationalError("database is locked")

    quiet = logging.getLogger("src.tgparser.core.registry")
    level = quiet.level
    quiet.setLevel(logging.CRITICAL)
    try:
        with patched(store, "source_off", broken):
            assert registry.is_on("steady")
    finally:
        quiet.setLevel(level)


def test_a_source_that_cancels_itself_is_a_crash_not_the_end():
    """A cancellation let out of the source's own code — Telethon cancels its
    pending requests when its connection drops — used to read as the
    supervisor's own and end it without a word: the platform never read
    again, nobody told. It is a crash, restarted and counted."""
    runs = []

    class Selfish:
        name = "selfish"

        async def run(self, sink):
            runs.append(1)
            raise asyncio.CancelledError

    async def go():
        task = asyncio.create_task(registry.supervise(Selfish(), None))
        for _ in range(500):
            if len(runs) >= 3:
                break
            await asyncio.sleep(0.001)
        assert not task.done(), "the supervisor is still there"
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    quiet = logging.getLogger("src.tgparser.core.registry")
    saved = (quiet.level, registry.RESTART_MIN, registry.RESTART_MAX, notify.alert,
             dict(registry.health))
    quiet.setLevel(logging.CRITICAL)
    registry.RESTART_MIN = registry.RESTART_MAX = 0.0

    async def catch(text):
        pass

    notify.alert = catch
    try:
        asyncio.run(go())
        state = dict(registry.health["selfish"])
    finally:
        (level, registry.RESTART_MIN, registry.RESTART_MAX, notify.alert, health) = saved
        quiet.setLevel(level)
        registry.health.clear()
        registry.health.update(health)
    assert len(runs) >= 3 and state["restarts"] >= 2 and "cancelled" in state["error"], state


def test_off_and_on_do_not_wait_out_a_crash_s_backoff():
    """A source that crashed waits before its restart, up to five minutes.
    /off during that wait stops it at once, and /on starts it at once, from
    a clean slate: no crash before the /off is held against it."""
    runs = []

    class Shaky:
        name = "shaky"

        async def run(self, sink):
            runs.append(1)
            if len(runs) == 1:
                raise RuntimeError("first try fails")
            while True:
                await asyncio.sleep(0.01)

    async def until(what):
        for _ in range(500):
            if what():
                return
            await asyncio.sleep(0.002)
        raise AssertionError(f"never came: {runs}, {registry.health.get('shaky')}")

    async def go():
        task = asyncio.create_task(registry.supervise(Shaky(), None))
        await until(lambda: registry.health.get("shaky", {}).get("fails") == 1)
        registry.switch("shaky", on=False, by=7)
        await asyncio.sleep(0.01)
        assert registry.health["shaky"]["fails"] == 0, "the switch ended the wait"
        registry.switch("shaky", on=True, by=7)
        await until(lambda: len(runs) == 2)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    quiet = logging.getLogger("src.tgparser.core.registry")
    saved = (quiet.level, registry.RESTART_MIN, notify.alert, dict(registry.health))
    quiet.setLevel(logging.CRITICAL)
    registry.RESTART_MIN = 300.0

    async def catch(text):
        pass

    notify.alert = catch
    try:
        asyncio.run(go())
    finally:
        (level, registry.RESTART_MIN, notify.alert, health) = saved
        quiet.setLevel(level)
        registry.health.clear()
        registry.health.update(health)
        registry.switch("shaky", on=True)
    assert len(runs) == 2, "started again at /on, not five minutes later"


def test_add_to_a_switched_off_source_says_it_is_off():
    """A subreddit added while Reddit is off is added, and read only after
    /on: said under the answer, where it would otherwise be missed."""

    class Subs:
        name = "subs"

        def owns(self, ref):
            return ref.startswith("s/")

        async def add(self, ref):
            return f"Добавлен {ref}."

        async def drop(self, ref):
            return f"Удалён {ref}."

    sources = [Subs()]
    assert asyncio.run(registry.manage(sources, "add", "s/one")) == "Добавлен s/one."
    registry.switch("subs", on=False, by=7)
    try:
        added = asyncio.run(registry.manage(sources, "add", "s/two"))
        removed = asyncio.run(registry.manage(sources, "drop", "s/two"))
    finally:
        registry.switch("subs", on=True)
    assert added.startswith("Добавлен s/two.") and "/on subs" in added, added
    assert removed == "Удалён s/two.", "a removal needs no reminder"
