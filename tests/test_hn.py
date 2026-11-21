"""The Hacker News reader.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import functools
import os
import pathlib
import re
import time
from collections import Counter
from datetime import UTC, datetime

from src.tgparser.core import notify, pipeline, registry, store
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.hn import adapter as hn
from src.tgparser.sources.hn import api as hn_api
from src.tgparser.sources.hn import threads as hn_threads
from tests.helpers import HN_FREELANCER, HN_HIRING, HN_ORDER, HN_STORY, drain, patched

HN_LINKED = dict(
    HN_ORDER, objectID="48361271",
    comment_text=(
        "Tether | Remote<p>- Technical Lead (GPU Infrastructure): <a href=\"https:&#x2F;&#x2F;"
        "careers.tether.io&#x2F;o&#x2F;technical-lead-gpu-infrastructure-pakistan?source=Hackernews\""
        " rel=\"nofollow\">https:&#x2F;&#x2F;careers.tether.io&#x2F;o&#x2F;technical-lead-gpu-"
        "infrastructur...</a>"
    ),
)
HN_REPLY = {
    "author": "dunefox", "comment_text": "This is &quot;Who is hiring&quot;... you&#x27;re not hiring.",
    "created_at_i": 1789900885, "objectID": "49774482",
    "parent_id": 49686668, "story_id": 49522897,
}


class FakeAlgolia:
    """hn.api.Algolia, minus the network. Its paging and retries are tested separately."""

    def __init__(self, stories=None, hits=(), error=None, failing=None):
        self.found = dict(stories or {})
        self.hits = list(hits)
        self.error = error
        # {thread key: what its search raises} — one search breaking alone.
        self.failing = dict(failing or {})
        self.searched: list[str] = []
        self.asked: list[tuple[list[int], int]] = []
        self.errors = Counter()

    async def stories(self, thread, since):
        self.searched.append(thread.key)
        if self.error or thread.key in self.failing:
            raise self.error or self.failing[thread.key]
        return list(self.found.get(thread.key, []))

    async def comments(self, story_ids, since):
        self.asked.append((list(story_ids), since))
        if self.error:
            raise self.error
        return list(self.hits)


@contextlib.contextmanager
def hn_reading(*keys: str, threads: tuple | None = None):
    """HN_THREADS, and the list it picks from, for the length of one test."""
    saved = hn.WANTED, hn.THREADS
    hn.WANTED = list(keys)
    if threads is not None:
        hn.THREADS = threads
    try:
        yield
    finally:
        hn.WANTED, hn.THREADS = saved


HN_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
             "September", "October", "November", "December")


def hn_title(thread: str, at: float) -> str:
    """A thread's title for the month `at` falls in, spelled the way HN does."""
    moment = datetime.fromtimestamp(at, UTC)
    return f"{thread} ({HN_MONTHS[moment.month - 1]} {moment.year})"


def hn_story(story_id: int, age: int = 60,
             thread: str = "Ask HN: Freelancer? Seeking freelancer?") -> dict:
    """A story posted `age` seconds ago, titled for the month it was posted in."""
    at = int(time.time()) - age
    return dict(HN_STORY, id=story_id, title=hn_title(thread, at), created_at=at)


def hn_at(year: int, month: int, day: int, hour: int = 12) -> int:
    return int(datetime(year, month, day, hour, tzinfo=UTC).timestamp())


@contextlib.contextmanager
def hn_alerts():
    """notify.alert as a list, and no month already reported missing."""
    sent: list[str] = []

    async def catch(text):
        sent.append(text)
        return True

    saved = notify.alert
    notify.alert = catch
    store.conn().execute("DELETE FROM hn_missing")
    try:
        yield sent
    finally:
        notify.alert = saved


def hn_hit(hit: dict, story_id: int, comment_id: int, age: int = 60, **extra) -> dict:
    """A hit moved into another story and re-dated, so a poll reads it as new."""
    parent = extra.pop("parent_id", story_id)
    return dict(hit, objectID=str(comment_id), story_id=story_id, parent_id=parent,
                created_at_i=int(time.time()) - age, **extra)


def test_hn_reads_a_comment_the_way_algolia_writes_one():
    p = hn.normalize(HN_ORDER, HN_FREELANCER, HN_STORY["title"])
    assert p.source == "hn:freelancer" and p.platform == "hn"
    assert p.external_id == "48361270"
    assert p.url == "https://news.ycombinator.com/item?id=48361270", "the post itself, not the thread"
    assert p.author == "fnmnlmusic", "the email in the post is spelled from the handle"
    assert p.created_at == 1780341157
    assert p.about == HN_STORY["title"] and p.context == (), \
        "stage 2 is told which thread it is reading, and nothing else"
    assert p.text.startswith("SEEKING FREELANCER | Remote (US+EU only)\n\nStack: Vue3"), \
        "each <p> is a paragraph of its own"
    assert "We've built" in p.text and "UI/UX" in p.text, "entities are decoded"
    assert "<p>" not in p.text

    linked = hn.normalize(HN_LINKED, HN_HIRING)
    assert ("https://careers.tether.io/o/technical-lead-gpu-infrastructure-pakistan"
            "?source=Hackernews") in linked.text, "the href is kept, it is where to apply"
    assert "infrastructur..." not in linked.text, "and not the cut-short text HN shows"
    assert linked.about == "" and linked.context == (), "no title, nothing to say where"

    assert hn.plain("budget &lt;$500, need &gt;2 years") == "budget <$500, need >2 years", \
        "a tag is taken off before an entity is decoded, never after"
    assert hn.plain("email join&lt;at&gt;oneleet&lt;dot&gt;com") == "email join<at>oneleet<dot>com"


def test_hn_skips_what_is_not_a_post():
    assert hn.normalize(HN_REPLY, HN_HIRING) is None, \
        "a reply under somebody's post is an answer to an order, not one"
    for text in ("[flagged]", "[dead]", "[deleted]", "", None):
        assert hn.normalize(dict(HN_ORDER, comment_text=text), HN_FREELANCER) is None, text
    assert hn.normalize(dict(HN_ORDER, objectID=""), HN_FREELANCER) is None, \
        "a comment with no id cannot be claimed, so it is not delivered"
    assert hn.normalize({k: v for k, v in HN_ORDER.items() if k != "story_id"},
                        HN_FREELANCER) is None


def test_hn_threads_are_found_by_title_whoever_posts_them():
    assert HN_HIRING.matches("Ask HN: Who is hiring? (September 2026)")
    assert not HN_HIRING.matches("Ask HN: Who wants to be hired? (September 2026)"), \
        "job seekers, not clients"
    for title in (
        "Ask HN: Freelancer? Seeking freelancer? (September 2026)",
        # November 2025's, the first one whoishiring did not post, had no month.
        "Ask HN: Freelancer? Seeking freelancer?",
    ):
        assert HN_FREELANCER.matches(title), title
    for title in (
        'Ask HN: "Freelancer? Seeking freelancer?" threads gone?',
        "Ask HN: No more freelancer thread from whoishiring?",
        "Ask HN: Freelancer? Seeking freelancer? (September 2026) — a recap",
    ):
        assert not HN_FREELANCER.matches(title), f"a post about the thread: {title}"
    assert not HN_FREELANCER.author, "nobody owns that thread since November 2025"
    assert HN_HIRING.author == "whoishiring"


def test_hn_feeds_the_same_queue_as_the_others():
    """The interface check: a poll lands in the one queue, deduped by the core,
    and each read starts where the last one left off."""
    sid, new_sid = 91000001, 91000002
    story = hn_story(sid)
    order = hn_hit(HN_ORDER, sid, 91000011)
    reply = hn_hit(HN_REPLY, sid, 91000012, parent_id=91000011)
    api = FakeAlgolia({"freelancer": [story]}, [order, reply, dict(order)])
    source = hn.HNSource()
    with hn_reading("freelancer"):
        started = int(time.time())
        asyncio.run(source._poll(api, pipeline.sink))
        assert [(p.source, p.external_id) for p in drain()] == [("hn:freelancer", "91000011")], \
            "the order once, the reply never"
        (ids, since), = api.asked
        assert ids == [sid] and abs(since - (started - hn.MAX_AGE)) <= 2, \
            "a thread never read before is read back to HN_MAX_AGE, and no further"

        asyncio.run(source._poll(api, pipeline.sink))
        assert drain() == [], "the same answer twice is one post"
        assert api.searched == ["freelancer", "freelancer"], "the threads are searched for every poll"
        _, since = api.asked[-1]
        assert abs(since - (started - hn.OVERLAP)) <= 2, \
            "the next read starts an overlap behind the last one, for Algolia's indexing lag"

        # A new month's thread turns up: it has never been read, so this read
        # reaches back to MAX_AGE once, for every thread — the rest is repeats.
        api.found["freelancer"] = [story, hn_story(new_sid, age=60)]
        asyncio.run(source._poll(api, pipeline.sink))
        ids, since = api.asked[-1]
        assert set(ids) == {sid, new_sid} and since <= int(time.time()) - hn.MAX_AGE + 2
        assert drain() == []

        # A restart forgets the cursor, not the ledger.
        asyncio.run(hn.HNSource()._poll(FakeAlgolia({"freelancer": [story]}, [order]),
                                        pipeline.sink))
        assert drain() == [], "whatever a restart reads again was claimed already"

        # An outage costs one interval, not the adapter; a refusal goes up.
        failed = FakeAlgolia(error=hn_api.HNError("HTTP 503", kind="5xx"))
        broken = hn.HNSource()
        asyncio.run(broken._poll(failed, pipeline.sink))
        assert broken._stories is None, "and nothing is taken for having been found"
        try:
            asyncio.run(hn.HNSource()._poll(FakeAlgolia(error=hn_api.HNFatal("HTTP 400")),
                                            pipeline.sink))
        except hn_api.HNFatal:
            pass
        else:
            raise AssertionError("a request Algolia refuses must reach the supervisor")


def test_hn_counts_what_it_does():
    today = store.day()
    before = store.platform_stats(today, today).get("hn", {})
    sid = 91000101
    api = FakeAlgolia({"hiring": [hn_story(sid, thread="Ask HN: Who is hiring?")]},
                      [hn_hit(HN_ORDER, sid, 91000111),
                       hn_hit(HN_REPLY, sid, 91000112, parent_id=91000111)])
    api.errors["429"] = 1  # a retry the client sat out
    with hn_reading("hiring"):
        asyncio.run(hn.HNSource()._poll(api, pipeline.sink))
    drained = drain()
    assert [p.source for p in drained] == ["hn:hiring"]
    after = store.platform_stats(today, today)["hn"]
    for kind, n in (("poll", 1), ("fetched", 2), ("fresh", 1), ("err:429", 1)):
        assert after.get(kind, 0) - before.get(kind, 0) == n, kind
    assert not api.errors, "the client's error counts are drained into the stats"
    assert store.stats_between(today, today)["hn:hiring"]["seen"] >= 1, \
        "and the post itself is counted under its thread, like any feed"


def test_hn_says_so_once_when_a_thread_stops_being_posted():
    at = functools.partial(hn_at, 2031)
    october = {"id": 1, "title": "Ask HN: Who is hiring? (October 2031)", "author": "whoishiring",
               "created_at": at(10, 1), "comments": 300}
    with hn_alerts() as alerts, hn_reading("hiring", "freelancer"):
        early = hn.HNSource()
        early._stories = {"hiring": [], "freelancer": []}
        asyncio.run(early._check_missing(at(10, 2)))
        assert alerts == [], "before the 5th a missing thread is only a late one"

        source = hn.HNSource()
        source._stories = {"hiring": [october], "freelancer": []}
        asyncio.run(source._check_missing(at(10, 6)))
        assert len(alerts) == 1 and "Freelancer?" in alerts[0], alerts
        assert "freelancer" in alerts[0], "the alert names the key to drop from HN_THREADS"
        asyncio.run(source._check_missing(at(10, 20)))
        assert len(alerts) == 1, "once a month, not once a poll"
        restarted = hn.HNSource()
        restarted._stories = source._stories
        asyncio.run(restarted._check_missing(at(10, 21)))
        assert len(alerts) == 1, "and not once a deploy either: the month is in the database"
        asyncio.run(source._check_missing(at(11, 6)))
        assert len(alerts) == 3, "a new month is a new question, for both threads"

        assert source._missing_now(HN_FREELANCER, at(10, 6))
        assert not source._missing_now(HN_HIRING, at(10, 6))
        assert not hn.HNSource()._missing_now(HN_HIRING, at(10, 6)), \
            "not looked for yet is not missing"
        source._failed = {"freelancer"}
        assert not source._missing_now(HN_FREELANCER, at(12, 6)), \
            "a search that failed says nothing about whether the thread is there"


def test_hn_a_thread_belongs_to_the_month_in_its_title():
    at = functools.partial(hn_at, 2031)
    late = {"id": 2, "title": "Ask HN: Who is hiring? (October 2031)", "created_at": at(9, 30, 23)}
    assert hn.story_month(late) == "2031-10", "posted a little early, still October's"
    bare = {"id": 3, "title": "Ask HN: Freelancer? Seeking freelancer?", "created_at": at(11, 3)}
    assert hn.story_month(bare) == "2031-11", "no month in the title: when it was posted"
    odd = {"id": 4, "title": "Ask HN: Who is hiring? (Octember 2031)", "created_at": at(10, 1)}
    assert hn.story_month(odd) == "2031-10"
    source = hn.HNSource()
    source._stories = {"hiring": [late]}
    with hn_reading("hiring"):
        assert source.current(HN_HIRING, at(10, 6)) == [late]
        assert source.current(HN_HIRING, at(9, 30, 23)) == [], "and not September's"


def test_hn_a_new_thread_is_one_entry_in_the_list():
    """The future list of threads is data: an entry in THREADS and its key in
    HN_THREADS, and the adapter finds it, reads it, files it, names it and
    alerts about it like any other."""
    extra = hn_threads.Thread(key="gigs", label="Gigs", title=r"^Ask HN: Gigs \(\w+ \d{4}\)$",
                              query='"Ask HN: Gigs"')
    sid = 91000201
    story = hn_story(sid, thread="Ask HN: Gigs")
    api = FakeAlgolia({"gigs": [story]}, [hn_hit(HN_ORDER, sid, 91000211)])
    source = hn.HNSource()
    with hn_alerts() as alerts, hn_reading("hiring", "gigs", threads=(*hn_threads.THREADS, extra)):
        source.validate()
        assert source.titles() == {"hn:hiring": "HN · Who is hiring?", "hn:gigs": "HN · Gigs"}
        asyncio.run(source._poll(api, pipeline.sink))
        assert api.searched == ["hiring", "gigs"], "searched for like any other"
        drained = drain()
        assert [p.source for p in drained] == ["hn:gigs"] and drained[0].about == story["title"]
        lines = source.describe()
        month = story["title"].rsplit("(", 1)[1].rstrip(")")
        assert any("hn:gigs" in line and month in line for line in lines), lines
        assert any("hn:hiring" in line and "не найден" in line for line in lines), lines

        alerts.clear()
        store.conn().execute("DELETE FROM hn_missing")
        source._stories = {"hiring": [], "gigs": [dict(story, title="Ask HN: Gigs (October 2032)")]}
        asyncio.run(source._check_missing(hn_at(2032, 10, 6)))
        assert len(alerts) == 1 and "Who is hiring?" in alerts[0], alerts


def test_hn_adapter_names_no_thread():
    """What makes "a new thread is one entry" true: the adapter and the client
    read THREADS and never spell a key of their own."""
    for module in ("adapter.py", "api.py"):
        text = (pathlib.Path(hn.__file__).parent / module).read_text(encoding="utf-8")
        for thread in hn_threads.THREADS:
            assert not re.search(rf"[\"']{thread.key}[\"']", text), f"{module} names {thread.key!r}"
    import importlib

    saved, env = hn.WANTED, os.environ.pop("HN_THREADS", None)
    try:
        fresh = importlib.reload(hn)
        assert fresh.WANTED == [t.key for t in hn_threads.THREADS], \
            "unset, HN_THREADS is every thread in the list"
    finally:
        if env is not None:
            os.environ["HN_THREADS"] = env
        hn.WANTED = saved


def test_hn_refuses_a_configuration_it_cannot_read():
    source = hn.HNSource()
    with hn_reading("hiring", "freelancer"):
        source.validate()  # the shipped defaults are fine

    def refused(**patch) -> bool:
        saved = {name: getattr(hn, name) for name in patch}
        for name, value in patch.items():
            setattr(hn, name, value)
        try:
            source.validate()
        except SystemExit:
            return True
        finally:
            for name, value in saved.items():
                setattr(hn, name, value)
        return False

    assert refused(WANTED=["hiring", "hirng"]), "a typo in HN_THREADS is not read as nothing"
    assert refused(WANTED=[]), "nothing to read is not a way to run"
    assert refused(MAX_AGE=store.CLAIM_KEEP), "a comment older than its claim comes back"
    assert refused(MAX_AGE=int(hn.INTERVAL) - 1), "posts would fall between polls"
    bad = hn_threads.Thread(key="bad", label="x", title="(unclosed", query="x")
    assert refused(WANTED=["bad"], THREADS=(bad,)), "a pattern that does not compile"
    nobody = hn_threads.Thread(key="nobody", label="x", title="^x$")
    assert refused(WANTED=["nobody"], THREADS=(nobody,)), "nothing to search by"
    twice = (*hn_threads.THREADS, hn_threads.Thread(key="hiring", label="x", title="^x$", query="x"))
    assert refused(THREADS=twice), "two threads under one feed name"
    upper = hn_threads.Thread(key="Hiring", label="x", title="^x$", query="x")
    assert refused(WANTED=["hiring"], THREADS=(upper,)), "a key HN_THREADS could not spell"


def test_hn_reads_past_algolia_s_thousand_hit_ceiling():
    """A search answers with 1000 hits at most, newest first, and `page` does not
    reach past them. The rest is read by moving the upper bound down."""
    everything = [{"objectID": str(i), "created_at_i": 1000 + i // 2} for i in range(2500)]
    asked: list[str] = []

    async def fake_get(path, params):
        asked.append(params["numericFilters"])
        low, high = None, None
        for part in params["numericFilters"].split(","):
            if part.startswith("created_at_i>") and not part.startswith("created_at_i>="):
                low = int(part.split(">", 1)[1])
            elif part.startswith("created_at_i<="):
                high = int(part.split("<=", 1)[1])
        hits = sorted(
            (h for h in everything
             if h["created_at_i"] > low and (high is None or h["created_at_i"] <= high)),
            key=lambda h: -h["created_at_i"],
        )
        return {"hits": hits[:hn_api.MAX_HITS], "nbHits": len(hits)}

    api = hn_api.Algolia()
    api._get = fake_get
    got = asyncio.run(api._search({"tags": "comment"}, 1000))
    assert len(got) == 2498, "every hit newer than `since`, each once"
    assert len({h["objectID"] for h in got}) == len(got)
    assert len(asked) == 3 and asked[0] == "created_at_i>1000", asked
    assert asked[1].startswith("created_at_i>1000,created_at_i<="), \
        "the next request stops where the last one's oldest hit was"

    # And a small answer is one request.
    asked.clear()
    assert len(asyncio.run(api._search({"tags": "comment"}, 2240))) == 18 and len(asked) == 1

    # An answer that does not say how many there are is read on while it is full:
    # read as zero, the count stopped at the first thousand.
    async def uncounted(path, params):
        body = await fake_get(path, params)
        del body["nbHits"]
        return body

    api._get = uncounted
    asked.clear()
    assert len(asyncio.run(api._search({"tags": "comment"}, 1000))) == 2498 and len(asked) == 3

    # Stories are checked against the thread's own title, not taken on the search's word.
    async def stories_get(path, params):
        assert params["tags"] == "story" and params["query"] == HN_FREELANCER.query
        return {"hits": [
            {"objectID": "3", "title": "Ask HN: Freelancer? Seeking freelancer? (July 2026)",
             "created_at_i": 30, "num_comments": 20, "author": "jon_north"},
            {"objectID": "2", "title": 'Ask HN: "Freelancer? Seeking freelancer?" threads gone?',
             "created_at_i": 20},
            {"objectID": "1", "title": "Ask HN: Freelancer? Seeking freelancer? (June 2026)",
             "created_at_i": 10, "num_comments": 32, "author": "jon_north"},
            {"title": "Ask HN: Freelancer? Seeking freelancer? (May 2026)", "created_at_i": 5},
        ], "nbHits": 4}

    api._get = stories_get
    found = asyncio.run(api.stories(HN_FREELANCER, 0))
    assert [s["id"] for s in found] == [1, 3], \
        "matching titles only, oldest first, and one with no id skipped rather than fatal"
    assert found[1] == {"id": 3, "title": "Ask HN: Freelancer? Seeking freelancer? (July 2026)",
                        "author": "jon_north", "created_at": 30, "comments": 20}


def test_hn_tells_a_wait_from_a_dead_end():
    hn_api.Algolia.raise_for_status(200, {}, "")  # a good response raises nothing
    for status in (408, 429, 500, 503):
        try:
            hn_api.Algolia.raise_for_status(status, {"Retry-After": "7"}, "busy")
        except hn_api.HNFatal as exc:
            raise AssertionError(f"HTTP {status} is worth retrying") from exc
        except hn_api.HNError as exc:
            assert exc.retry_after == 7.0, "the server's own wait is kept"
        else:
            raise AssertionError(f"HTTP {status} must not pass as success")
    for status in (400, 403, 404):
        try:
            hn_api.Algolia.raise_for_status(status, {}, "no")
        except hn_api.HNFatal:
            pass
        else:
            raise AssertionError(f"HTTP {status} is not going to change")
    for body in ("<html>proxy error</html>", '{"message": "nope"}', "[]"):
        try:
            hn_api.parse(body)
        except hn_api.HNFatal as exc:
            raise AssertionError("a body that is not a search is a blip, not a refusal") from exc
        except hn_api.HNError as exc:
            assert exc.kind == "notjson"
        else:
            raise AssertionError(f"{body!r} must not read as an empty month")
    assert hn_api.parse('{"hits": [], "nbHits": 0}')["hits"] == []

    # A failed attempt is retried, counted, and given up on with the last reason.
    calls = []

    async def flaky(path, params):
        calls.append(path)
        raise hn_api.HNError("HTTP 503", kind="5xx")

    api = hn_api.Algolia(retries=1)
    api._attempt = flaky
    saved = hn_api.RETRY_BASE
    hn_api.RETRY_BASE = 0.0
    try:
        asyncio.run(api._get("search_by_date", {}))
    except hn_api.HNFatal as exc:
        raise AssertionError("a run of 503s is not a refusal") from exc
    except hn_api.HNError as exc:
        assert exc.kind == "5xx" and "2 attempts" in str(exc)
    else:
        raise AssertionError("a request that never answered must not pass as one")
    finally:
        hn_api.RETRY_BASE = saved
    assert len(calls) == 2 and api.errors["5xx"] == 2, "every attempt is counted"


def test_hn_reports_on_itself():
    source = hn.HNSource()
    with hn_reading("hiring", "freelancer"):
        assert source.titles() == {
            "hn:hiring": "HN · Who is hiring?",
            "hn:freelancer": "HN · Freelancer? Seeking freelancer?",
        }, "one feed per thread, not per month"
        assert all("ещё не искали" in line for line in source.describe())
        story = hn_story(1, age=0, thread="Ask HN: Who is hiring?")
        source._stories = {"hiring": [story], "freelancer": []}
        source._latest["hiring"] = int(time.time()) - 7200
        hiring, freelancer = source.describe()
        month = story["title"].rsplit("(", 1)[1].rstrip(")")
        assert "<code>hn:hiring</code>" in hiring and month in hiring
        assert f'href="{hn.ITEM}1"' in hiring and "последний пост 2ч назад" in hiring
        assert "не найден" in freelancer
        assert "HN_THREADS" in source.legend()[0]
        *warnings, found, today = source.vitals()
        assert all(w.startswith("⚠️") for w in warnings), "what is wrong comes first, marked"
        assert found.startswith("треды: hiring ✓"), found
        assert today.startswith("сегодня: опросов")
        source._failed = {"hiring"}
        assert "hiring ⚠️ поиск треда не удался" in source.vitals()[-2]

        built = registry.load(["telegram", "reddit", "hn"])
        assert [s.name for s in built] == ["telegram", "reddit", "hn"]
        assert isinstance(built[2], hn.HNSource)
        assert registry.owner(built, "https://news.ycombinator.com/item?id=1") is not built[2], \
            "the threads are configuration: /add never reaches this source"

    text = bot._plain(bot.render_platform_stats(
        "hn", "Hacker News за сегодня",
        {"hn:hiring": {"seen": 250, "passed": 12, "orders": 3, "maybe": 2}},
        {"poll": 144, "err:notjson": 1, "no_thread": 1},
        {"hn:hiring": "HN · Who is hiring?"}, {},
    ))
    assert "Тред" in text and "HN · Who is hiring?" in text, text
    assert "опросов · 144" in text and "ошибка: не JSON · 1" in text
    assert "тред за месяц не найден · 1" in text
    assert "hn" in bot.help_text(admin=True), "the menus name the platform"


def test_hn_a_sink_that_breaks_leaves_nothing_unread():
    """The cursor moves once the posts are handed over, not before: a poll that
    dies halfway is read again from where it started."""
    sid = 91000301
    story = hn_story(sid)
    hits = [hn_hit(HN_ORDER, sid, 91000310 + n, age=600 - n) for n in range(3)]
    api = FakeAlgolia({"freelancer": [story]}, hits)
    calls = {"n": 0}

    async def locked(post):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("database is locked")
        return await pipeline.sink(post)

    source = hn.HNSource()
    with hn_reading("freelancer"):
        try:
            asyncio.run(source._poll(api, locked))
        except RuntimeError:
            pass
        else:
            raise AssertionError("a sink that raises reaches the supervisor")
        assert source._asked == {}, "nothing counts as read"
        assert [p.external_id for p in drain()] == ["91000310"]
        asyncio.run(source._poll(api, pipeline.sink))
        assert [p.external_id for p in drain()] == ["91000311", "91000312"], \
            "the rest arrive with the next poll, and the first is not sent twice"


def test_hn_a_stop_longer_than_max_age_is_counted_and_alerted():
    """Off for longer than HN_MAX_AGE — by /off, or down — the comments of
    the start of the stop are older than anything read as new, and no read
    reaches them. Said once, not taken for a quiet week."""
    sid = 91000351
    api = FakeAlgolia({"freelancer": [hn_story(sid)]}, [])
    source = hn.HNSource()
    today = store.day()
    before = store.platform_stats(today, today).get(hn.NAME, {}).get("gap", 0)
    with hn_reading("freelancer"), hn_alerts() as sent:
        asyncio.run(source._poll(api, pipeline.sink))
        assert sent == [], "a first read has nothing behind it"
        source._asked[sid] -= hn.MAX_AGE  # the reader stopped that long
        asyncio.run(source._poll(api, pipeline.sink))
        asyncio.run(source._poll(api, pipeline.sink))
    assert len(sent) == 1 and "пропущены комментарии" in sent[0], sent
    assert store.platform_stats(today, today)[hn.NAME]["gap"] == before + 1
    assert any("пропусков в чтении" in line for line in source.vitals())


def test_hn_keeps_an_alert_until_it_arrives():
    """The comments a stop lost, or a thread nobody posts, said while Telegram
    is down: owed, and sent with the next poll, in the order they happened,
    once each — and counted once, when they happened."""
    sid = 91000361
    api = FakeAlgolia({"freelancer": [hn_story(sid)]}, [])
    source = hn.HNSource()
    today = store.day()

    async def down(text):
        return False

    with hn_reading("freelancer"), hn_alerts() as sent:
        asyncio.run(source._poll(api, pipeline.sink))
        source._asked[sid] -= hn.MAX_AGE
        before = store.platform_stats(today, today).get(hn.NAME, {})
        # No wait before the next try: notify.AGAIN's pace is test_bot's to check.
        with patched(notify, "alert", down), patched(notify, "AGAIN", (0,)):
            asyncio.run(source._poll(api, pipeline.sink))
            found, source._stories = source._stories, {"freelancer": []}
            asyncio.run(source._check_missing(hn_at(2031, 10, 6)))
            source._stories = found
        assert sent == []
        asyncio.run(source._poll(api, pipeline.sink))
        assert len(sent) == 2 and "пропущены комментарии" in sent[0] \
            and "Freelancer?" in sent[1], sent
        asyncio.run(source._poll(api, pipeline.sink))
        assert len(sent) == 2, "once each"
        after = store.platform_stats(today, today)[hn.NAME]
        assert after["gap"] - before.get("gap", 0) == 1
        assert after["no_thread"] - before.get("no_thread", 0) == 1


def test_hn_one_broken_search_does_not_stop_the_others():
    sid_hiring, sid_free = 91000401, 91000402
    hiring = hn_story(sid_hiring, thread="Ask HN: Who is hiring?")
    free = hn_story(sid_free)
    hits = [hn_hit(HN_ORDER, sid_hiring, 91000411), hn_hit(HN_ORDER, sid_free, 91000412)]
    source = hn.HNSource()
    with hn_alerts() as alerts, hn_reading("hiring", "freelancer"):
        asyncio.run(source._poll(FakeAlgolia({"hiring": [hiring], "freelancer": [free]}, hits),
                                 pipeline.sink))
        assert len(drain()) == 2

        # At the next poll the hiring search breaks. The freelancer thread, and
        # the hiring story already found, are still read.
        broken = FakeAlgolia({"freelancer": [free]},
                             [hn_hit(HN_ORDER, sid_hiring, 91000413),
                              hn_hit(HN_ORDER, sid_free, 91000414)],
                             failing={"hiring": hn_api.HNFatal("HTTP 400: bad query")})
        asyncio.run(source._poll(broken, pipeline.sink))
        assert sorted(p.external_id for p in drain()) == ["91000413", "91000414"]
        assert set(broken.asked[-1][0]) == {sid_hiring, sid_free}
        assert source._failed == {"hiring"} and broken.searched == ["hiring", "freelancer"]
        assert not any("Who is hiring?" in text for text in alerts), \
            "a search that failed is not a thread gone"

        # It comes back.
        asyncio.run(source._poll(FakeAlgolia({"hiring": [hiring], "freelancer": [free]}),
                                 pipeline.sink))
        assert source._failed == set(), "and the next poll's search clears it"

    # The very first search has nothing to fall back on: that poll fails.
    first = hn.HNSource()
    with hn_reading("hiring", "freelancer"):
        asyncio.run(first._poll(
            FakeAlgolia({"hiring": [hiring]}, failing={"freelancer": hn_api.HNError("503")}),
            pipeline.sink,
        ))
    assert first._stories is None
