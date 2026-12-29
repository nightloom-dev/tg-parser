"""The listing poller: what is new on a page, how often each subreddit is read,
what a day may cost, and what the admins hear.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import math
import random
import time
from collections import Counter
from types import SimpleNamespace

from src.tgparser.core import notify, pipeline, registry, store
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.reddit import adapter as reddit
from src.tgparser.sources.reddit import monid, poller
from src.tgparser.sources.reddit import store as reddit_store
from src.tgparser.sources.reddit.provider import NotFound, Page, ProviderError, Stopped
from tests.helpers import drain, journalled, patched, subreddits
from tests.test_monid import Server, fixture

PRICE = 0.0003


def item(post_id: str, created: float, sub: str = "forhire", **more) -> dict:
    return monid.row({"id": post_id, "title": f"[Hiring] {post_id}", "selftext": "Need it done.",
                      "author": f"client_{post_id}", "createdUtc": int(created),
                      "permalink": f"/r/{sub}/comments/{post_id}/x/", "subreddit": sub} | more)


class FakeReddit:
    """A Provider over listings kept here: {subreddit: its posts, newest
    first}, given PAGE at a time. `fail` maps a subreddit to an exception, or
    a list of them, one a request; `None` in it is an answer."""

    PAGE = 25

    def __init__(self, listings=None, *, fail=None, money=10.0):
        self.listings = {sub: list(posts) for sub, posts in (listings or {}).items()}
        self.fail = dict(fail or {})
        self.money = money
        self.asked: list[tuple[str, str | None]] = []
        self.errors: Counter[str] = Counter()
        self.requests = 0
        self.spent = 0.0
        self.notes: list[str] = []
        self.wait = 0.0
        self.opened = self.closed = 0

    async def __aenter__(self):
        self.opened += 1
        return self

    async def __aexit__(self, *exc):
        self.closed += 1

    def owed(self):
        return self.wait

    async def balance(self):
        if isinstance(self.money, Exception):
            raise self.money
        return self.money

    async def fetch_new(self, subs, cursor=None):
        (sub,) = subs
        self.asked.append((sub, cursor))
        self.requests += 1
        exc = self.fail.get(sub)
        if isinstance(exc, list):
            exc = exc.pop(0) if exc else None
        if exc is not None:
            if not isinstance(exc, NotFound | Stopped):
                self.errors[exc.kind] += 1
            raise exc
        self.spent += PRICE
        if sub not in self.listings:
            raise NotFound(f"r/{sub}")
        start = int(cursor or 0)
        posts = sorted(self.listings[sub], key=lambda p: -p["created_utc"])
        end = start + self.PAGE
        return Page(posts[start:end], str(end) if len(posts) > end else None)


def source_for(api: FakeReddit) -> poller.ListingSource:
    return poller.ListingSource(lambda: api)


async def _rounds(source, api, sink=None) -> list[str]:
    """Every subreddit that is due, read one after another."""
    read = []
    while (sub := source._next(api)) is not None:
        read.append(sub)
        await source._visit(api, sink or pipeline.sink, sub)
    return read


def go(source, api, sink=None) -> list[str]:
    return asyncio.run(_rounds(source, api, sink))


def due_now(*subs: str) -> None:
    """The next read of these — of all, unless named — is now."""
    conn = store.conn()
    for name in subs or list(reddit_store.polls()):
        conn.execute("UPDATE reddit_polls SET next_at = ? WHERE name = ?",
                     (int(time.time()), name))
    conn.commit()


def last_read(seconds: float) -> None:
    """Every subreddit was read to the end that long ago, and not since."""
    at = int(time.time() - seconds)
    conn = store.conn()
    conn.execute("UPDATE reddit_polls SET polled_at = ?", (at,))
    conn.execute("UPDATE reddit_cursor SET at = ?", (at,))
    conn.execute("UPDATE reddit_subs SET added_at = MIN(added_at, ?)", (at,))
    conn.commit()


@contextlib.contextmanager
def alerts():
    told: list[str] = []

    async def catch(text):
        told.append(text)
        return True

    with patched(notify, "alert", catch):
        yield told


@contextlib.contextmanager
def fresh_counters():
    """Today's reddit counters from zero: the day's budget is among them, and
    every check shares the day."""
    conn = store.conn()
    saved = conn.execute("SELECT day, source, kind, n FROM stats WHERE source = 'reddit'"
                         " OR source LIKE 'reddit:%'").fetchall()

    def clear():
        conn.execute("DELETE FROM stats WHERE source = 'reddit' OR source LIKE 'reddit:%'")
        conn.commit()

    clear()
    try:
        yield
    finally:
        clear()
        conn.executemany("INSERT INTO stats (day, source, kind, n) VALUES (?,?,?,?)",
                         [tuple(row) for row in saved])
        conn.commit()


@contextlib.contextmanager
def reddit_of(*names, at=None):
    """Those subreddits, just added, with clean counters and nothing queued."""
    with fresh_counters(), subreddits(*names, at=int(time.time()) if at is None else at):
        drain()
        store.conn().execute("DELETE FROM seen WHERE source LIKE 'reddit:%'")
        store.conn().commit()
        try:
            yield
        finally:
            drain()


def ops() -> dict:
    today = store.day()
    return dict(store.platform_stats(today, today).get("reddit", {}))


def ids() -> list[str]:
    return [p.external_id for p in drain()]


# --- what is new --------------------------------------------------------------


def test_the_first_read_of_a_subreddit_tells_nobody_and_the_second_only_the_new():
    """Dedup by id, on the live page: nothing of the first read is handed over,
    the same page again brings nothing, and one new post on it brings one."""
    rows = [monid.row(p) for p in fixture("forhire_page1")["output"]["data"]["posts"]]
    shift = int(time.time()) - rows[0]["created_utc"] - 60
    for row in rows:
        row["created_utc"] += shift
    with reddit_of("forhire"):
        api = FakeReddit({"forhire": rows})
        source = source_for(api)
        assert go(source, api) == ["forhire"] and ids() == [], "the first read is only noted"
        assert len(api.asked) == 1, "one page of it"
        assert go(source, api) == [], "and it is not due again at once"

        due_now()
        go(source, api)
        assert ids() == [] and len(api.asked) == 2, "the same page: nothing new, one call"

        api.listings["forhire"].append(item("new1", time.time() - 5))
        due_now()
        go(source, api)
        assert ids() == ["new1"], "the one post no page showed before"
        due_now()
        go(source, api)
        assert ids() == [] and len(api.asked) == 4
        row = reddit_store.polls()["forhire"]
        assert row["last_created"] >= time.time() - 10 and row["polled_at"] >= time.time() - 5
        assert ops()["fresh"] == 1 and ops()["poll"] == 4
        assert ops()["usd_micro"] == 4 * 300, "what the calls cost, to the millionth"


def test_a_post_let_through_late_is_new_whatever_its_date():
    """A moderator approves a post hours after it was written, and it takes its
    place below posts read long ago: told by its id, not by its date. A post
    from under the first page that slid up when others were deleted is not."""
    now = time.time()
    with reddit_of("forhire"):
        posts = [item(f"p{n}", now - 600 * n) for n in range(1, 41)]
        api = FakeReddit({"forhire": posts})
        source = source_for(api)
        go(source, api)
        api.listings["forhire"].append(item("late", now - 7200 - 5))
        due_now()
        go(source, api)
        assert ids() == ["late"]

        # Two of the page deleted: p26 and on were under it all along.
        api.listings["forhire"] = [p for p in api.listings["forhire"]
                                   if p["id"] not in ("p3", "p4", "p5")]
        due_now()
        go(source, api)
        assert ids() == [], "old, only never seen"
        assert ops()["stale"] >= 1

        # Approved after more than REDDIT_MAX_AGE: no news any more.
        with patched(poller, "MAX_AGE", 3600):
            api.listings["forhire"].append(item("later", now - 5000))
            due_now()
            go(source, api)
        assert ids() == [] and not reddit_store.losses(), "and no loss: it was hidden, not missed"
        assert journalled("reddit:forhire", "later")["reason"] == "listed_late"
        assert journalled("reddit:forhire", "p26")["reason"] == "before_added"


def test_what_grew_too_old_while_nobody_read_is_a_loss():
    now = time.time()
    with reddit_of("forhire", at=int(now - 30 * 86400)):
        api = FakeReddit({"forhire": [item("o1", now - 20 * 86400)]})
        source = source_for(api)
        go(source, api)
        reddit_store.told([loss["rowid"] for loss in reddit_store.losses()])
        last_read(5 * 86400)
        api.listings["forhire"] += [item("gone4", now - 4 * 86400), item("gone1", now - 86400)]
        due_now()
        go(source, api)
        assert ids() == ["gone1"], "down for five days: what is still news is read"
        (lost,) = reddit_store.losses()
        assert abs(lost["since"] - (now - 5 * 86400)) < 5
        assert abs(lost["until"] - (now - reddit.MAX_AGE)) < 5
        assert journalled("reddit:forhire", "gone4")["reason"] == "too_old", \
            "the word the dump counts a loss by"


def test_a_page_with_nothing_known_is_read_on_to_three_pages():
    now = time.time()
    with reddit_of("forhire"), alerts() as told:
        old = [item(f"o{n}", now - 90000 - n) for n in range(30)]
        api = FakeReddit({"forhire": old})
        source = source_for(api)
        go(source, api)
        read_to = reddit_store.polls()["forhire"]["polled_at"]

        # Thirty new: the page after the first meets what is known.
        api.listings["forhire"] += [item(f"a{n}", now - n) for n in range(30)]
        api.asked.clear()
        due_now()
        go(source, api)
        assert api.asked == [("forhire", None), ("forhire", "25")]
        assert sorted(ids()) == sorted(f"a{n}" for n in range(30)), "all of them, once each"
        assert not reddit_store.losses() and "gap" not in ops()

        # A hundred new: three pages, and what is under them is lost and told.
        last_read(5000)
        api.listings["forhire"] += [item(f"b{n}", now + 1 - n * 10) for n in range(100, 0, -1)]
        api.listings["forhire"] = [p for p in api.listings["forhire"] if p["id"][0] != "a"]
        api.asked.clear()
        due_now()
        go(source, api)
        assert [cursor for _, cursor in api.asked] == [None, "25", "50"], "three pages at most"
        assert len(ids()) == 75
        (lost,) = reddit_store.losses()
        assert abs(lost["since"] - (now - 5000)) < 5 and lost["until"] == int(now + 1 - 750)
        assert ops()["gap"] == 1
        asyncio.run(source._look(api))
        assert any("часть постов потеряна" in t and "r/forhire" in t for t in told), told
        assert not reddit_store.losses(), "told once"
        assert read_to


def test_a_read_cut_short_is_read_again_whole():
    """The second page fails: were the first one's posts written down as known,
    the next read would stop at them and nobody would ask for the rest."""
    now = time.time()
    with reddit_of("forhire"):
        api = FakeReddit({"forhire": [item("o1", now - 90000)]})
        source = source_for(api)
        go(source, api)
        api.listings["forhire"] += [item(f"a{n}", now - n) for n in range(40)]
        api.fail["forhire"] = [None, ProviderError("x", kind="5xx")]
        due_now()
        go(source, api)
        first = ids()
        assert len(first) == 25, "what was read is handed over at once"
        assert ops()["poll_fail"] == 1
        due_now()
        go(source, api)
        second = ids()
        assert len(second) == 15 and not set(first) & set(second), "the rest, and none twice"
        assert not reddit_store.losses()


def test_the_end_of_the_listing_is_not_a_missing_subreddit():
    now = time.time()
    with reddit_of("forhire"):
        api = FakeReddit({"forhire": []})
        source = source_for(api)
        go(source, api)
        assert reddit_store.polls()["forhire"]["polled_at"], "an empty subreddit is read too"
        api.listings["forhire"] = [item(f"a{n}", now - n) for n in range(26)]
        api.fail["forhire"] = [None, NotFound("no more")]
        due_now()
        go(source, api)
        assert len(ids()) == 25 and reddit_store.polls()["forhire"]["misses"] == 0
        # The same answer is a page the source failed to find this once: asked
        # for again, it is there.
        due_now()
        go(source, api)
        assert ids() == ["a25"] and not reddit_store.losses()

        # Not there three times: the end of the list, or a hole. Told.
        last_read(5000)
        api.listings["forhire"] = [item(f"z{n}", now - n) for n in range(40)]
        for left in (2, 1, 0):
            api.fail["forhire"] = [None, NotFound("no more")]
            due_now()
            go(source, api)
            assert len(reddit_store.losses()) == (not left), left
        assert len(ids()) == 25
        (lost,) = reddit_store.losses()
        assert lost["until"] == int(now - 24)


def test_a_pinned_post_is_not_where_a_read_stops():
    """It is on top of every page, so it is always known, and says nothing of
    how far down the new ones go."""
    now = time.time()
    with reddit_of("forhire"):
        pin = item("pin", now - 400 * 86400)
        api = FakeReddit({"forhire": [item(f"o{n}", now - 90000 - n) for n in range(30)]})
        plain = api.fetch_new

        async def pinned(subs, cursor=None):
            page = await plain(subs, cursor)
            return page if cursor else Page([pin, *page.rows], page.cursor)

        api.fetch_new = pinned
        source = source_for(api)
        go(source, api)
        api.listings["forhire"] += [item(f"a{n}", now - n) for n in range(30)]
        due_now()
        go(source, api)
        assert len(ids()) == 30, "and the second page was asked for"


def test_a_post_reddit_hides_is_journalled_once_and_read_if_it_comes_back():
    now = time.time()
    with reddit_of("forhire"):
        api = FakeReddit({"forhire": [item("o1", now - 9000)]})
        source = source_for(api)
        go(source, api)
        api.listings["forhire"].append(item("h1", now - 60, selftext="[removed]"))
        for _ in range(2):
            due_now()
            go(source, api)
        assert ids() == [] and ops()["removed"] == 1
        assert journalled("reddit:forhire", "h1")["reason"] == "removed"
        api.listings["forhire"][-1] = item("h1", now - 60)
        due_now()
        go(source, api)
        assert ids() == ["h1"]


def test_what_the_reader_before_left_unread_is_told_once():
    """The switch from the archive: every subreddit starts from a clean page,
    and what was written since the archive stopped is a loss, said in one
    message for the whole list."""
    now = time.time()
    with reddit_of("forhire", "webdev", "quiet", at=int(now - 40 * 86400)), alerts() as told:
        for sub in ("forhire", "webdev", "quiet"):
            reddit_store.move(sub, int(now - 5 * 86400))
        api = FakeReddit({"forhire": [item("f1", now - 100)],
                          "webdev": [item("w1", now - 200, "webdev")],
                          "quiet": [item("q1", now - 20 * 86400, "quiet")]})
        source = source_for(api)
        assert source._first_reads_left()

        async def one_then_rest():
            await source._visit(api, pipeline.sink, source._next(api))
            await source._look(api)
            before = [t for t in told if "потеряна" in t]
            await _rounds(source, api)
            await source._look(api)
            return before

        assert asyncio.run(one_then_rest()) == [], "not one message a subreddit"
        lost = [t for t in told if "потеряна" in t]
        assert len(lost) == 1 and "r/forhire" in lost[0] and "r/webdev" in lost[0], lost
        assert "r/quiet" not in lost[0], "nothing was written there since"
        assert ids() == [] and ops()["gap"] == 2
        assert reddit_store.cursors()["forhire"] >= int(now) - 1, \
            "and the old reader's cursor moves along, for the day it is switched back"


def test_what_the_archive_read_in_between_is_not_told_as_lost():
    """Switched to the archive and back: its cursor says how far it read, and
    from this reader's own last read on it was all told as lost."""
    now = time.time()
    with reddit_of("forhire"):
        api = FakeReddit({"forhire": [item("b0", now - 90000)]})
        source = source_for(api)
        go(source, api)
        last_read(2 * 86400)
        reddit_store.move("forhire", int(now - 60))
        api.listings["forhire"] += [item(f"b{n}", now - n * 600) for n in range(1, 200)]
        due_now()
        go(source, api)
        assert len(ids()) == 75 and not reddit_store.losses() and "gap" not in ops()


def test_a_subreddit_put_back_by_a_version_that_knew_no_polls_begins_again():
    now = time.time()
    with reddit_of("forhire"):
        api = FakeReddit({"forhire": [item("r0", now - 9000)]})
        source = source_for(api)
        go(source, api)
        # /remove and /add of the version before this one.
        store.conn().execute("UPDATE reddit_polls SET polled_at = ?", (int(now - 8000),))
        store.conn().commit()
        api.listings["forhire"].append(item("r1", now - 4000))
        due_now()
        go(source, api)
        assert ids() == [], "written before it was added"


def test_a_hidden_post_that_stays_on_the_page_is_counted_once():
    now = time.time()
    with reddit_of("forhire"):
        api = FakeReddit({"forhire": [item("s0", now - 900)]})
        source = source_for(api)
        go(source, api)
        api.listings["forhire"].append(item("hid1", now - 300, selftext="[removed]"))
        due_now()
        go(source, api)
        (held,) = store.conn().execute("SELECT next_at FROM reddit_held WHERE id = 'hid1'")
        assert held["next_at"] == int(now - 300) + reddit.RECHECK_AFTER, \
            "for the archive's second look, should it be read again"
        for _ in range(3):
            # Older than MAX_AGE now, so forgotten, and still on the page.
            with patched(poller, "MAX_AGE", 200):
                source._pruned = 0.0
                asyncio.run(source._look(api))
                due_now()
                go(source, api)
        assert ops()["removed"] == 1 and ops()["stale"] == 1, ops()


def test_a_read_that_breaks_is_not_the_first_one_of_the_next_start():
    now = time.time()
    with reddit_of("forhire"):
        api = FakeReddit({"forhire": [item("k0", now - 900)]})
        source = source_for(api)
        go(source, api)
        api.listings["forhire"].append(item("k1", now))

        async def broken(post):
            raise KeyError("boom")

        due_now()
        try:
            go(source, api, broken)
        except KeyError:
            pass
        else:
            raise AssertionError("a bug goes up")
        assert reddit_store.polls()["forhire"]["next_at"] > now + 100
        due_now()
        go(source, api)
        assert ids() == ["k1"], "and the post is still new"


# --- how often ------------------------------------------------------------------


def test_the_subreddits_that_bring_orders_are_read_the_most_often():
    names = [f"sub{n:03d}" for n in range(250)]
    with reddit_of(*names):
        for n, sub in enumerate(names[:30]):
            store.bump(f"reddit:{sub}", "orders", 30 - n)
        store.bump("reddit:sub200", "vacancies", 40)
        with patched(poller, "PRIORITY", ("sub249", "notlisted")):
            source = source_for(FakeReddit())
            ranks = source._tiers(reddit_store.subreddits())
            assert Counter(ranks.values()) == {0: 20, 1: 80, 2: 150}
            assert ranks["sub249"] == 0, "named in REDDIT_PRIORITY: always"
            assert ranks["sub200"] == 0 and ranks["sub000"] == 0 and ranks["sub029"] == 1
            assert source._paces() == {1200.0: 20, 7200.0: 80, 21600.0: 150}
            # 20 a twenty minutes, 80 a two hours, 150 a six: 3000 calls.
            assert abs(source._projection() - 0.90) < 1e-6, source._projection()
        many = tuple(names[:25])
        with patched(poller, "PRIORITY", many):
            ranks = source_for(FakeReddit())._tiers(reddit_store.subreddits())
            assert all(ranks[sub] == 0 for sub in many), "all of them, however many"
            assert Counter(ranks.values()) == {0: 25, 1: 80, 2: 145}


def test_a_busy_subreddit_is_read_before_its_pages_run_over():
    pace = poller.ListingSource._pace
    assert pace(2, None) == 21600 and pace(2, 50000) == 21600
    assert pace(2, 2400) == 3600, "a page and a half of new posts at most"
    assert pace(2, 60) == 1200 == pace(0, 60), "and never faster than the fastest"
    # A route that gives a hundred posts covers four of the main one's pages.
    now = time.time()
    rows = [item(f"p{n}", now - 60 * n) for n in range(100)]
    assert poller._span(rows, "c") == 60 * 25 and poller._span(rows[:25], "c") == 60 * 25
    assert poller._span(rows[:10], None) is None, "the whole of a short listing"


def test_a_busy_subreddit_loses_nothing_after_a_quiet_night():
    """Five hundred posts a day, nine times as close together at noon as at
    midnight, in the slowest tier: read by the pace of the night, the first
    read of the day would come when half the morning is below the third page."""
    start = 1_800_000_000.0
    clock = [start]
    fake_time = SimpleNamespace(time=lambda: clock[0], strftime=time.strftime,
                                localtime=time.localtime)
    posts, at = [], start - 86400
    while at < start + 3 * 86400:
        at += 86400 / 500 / (1 + 0.8 * math.sin(2 * math.pi * (at - start) / 86400))
        posts.append(item(f"n{len(posts)}", at))

    class DayAndNight(FakeReddit):
        async def fetch_new(self, subs, cursor=None):
            self.listings = {"forhire": [p for p in posts if p["created_utc"] <= clock[0]]}
            return await super().fetch_new(subs, cursor)

    got: Counter[str] = Counter()

    async def sink(post):
        got[post.external_id] += 1
        return True

    random.seed(7)
    slowest = (poller.Tier(0, 1200.0), poller.Tier(0, 7200.0), poller.Tier(None, 21600.0))
    with (reddit_of("forhire", at=int(start)), patched(poller, "time", fake_time),
          patched(poller, "TIERS", slowest)):
        api = DayAndNight()
        source = source_for(api)

        async def days():
            while clock[0] < start + 3 * 86400:
                await _rounds(source, api, sink)
                clock[0] += 60

        asyncio.run(days())
        assert not reddit_store.losses() and set(got.values()) == {1}
        assert len(got) > 1400, len(got)
        assert len(api.asked) < 3 * 40, "and not by reading it as often as the first tier"


def test_one_burst_does_not_keep_a_quiet_subreddit_fast():
    row = {"busiest": 60.0, "polled_at": 0}
    least = poller.TIERS[0].every / poller.SPANS
    assert poller._busiest(90000, row, 1200) == least, "no shorter than makes a difference"
    assert poller._busiest(None, row, 1200) is None, "the whole of a short listing"
    assert poller._busiest(90000, {"busiest": None, "polled_at": 0}, 1200) == 90000
    assert poller._busiest(500, {"busiest": 9000.0, "polled_at": 0}, 1200) == least
    now, span, reads = 0.0, least, 0
    while (every := poller.ListingSource._pace(2, span)) < poller.TIERS[2].every:
        span = poller._busiest(90000, {"busiest": span, "polled_at": now}, now + every)
        now, reads = now + every, reads + 1
    assert 2 * 86400 < now < 4 * 86400 and reads < 90, (now / 86400, reads)
    # A clock that jumped years ahead, or back, breaks nothing.
    assert poller._busiest(90000, {"busiest": 9000.0, "polled_at": 1}, 2e9) == 90000
    assert poller._busiest(90000, {"busiest": 9000.0, "polled_at": 2000000000}, 0) == 9000


def test_reads_are_spread_over_the_interval():
    with reddit_of("forhire"):
        source = source_for(FakeReddit())
        now = time.time()
        with patched(poller, "PRIORITY", ("forhire",)):
            usual = [source._due("forhire", now, None) - now for _ in range(200)]
            spread = [source._due("forhire", now, None, spread=True) - now for _ in range(200)]
        assert 1070 <= min(usual) < 1160 and 1240 < max(usual) <= 1321
        assert min(spread) < 500 and max(spread) > 900 and max(spread) <= 1200


def test_the_poller_reads_side_by_side_and_stops_clean():
    """run(): several at once, each subreddit by one worker at a time; /off
    cancels it, and what it opened is closed and what it spent is booked."""
    names = [f"sub{n}" for n in range(12)]
    now = time.time()
    with reddit_of(*names), patched(poller, "TICK", 0.01):
        api = FakeReddit({sub: [item(f"x{sub}", now - 50, sub)] for sub in names})
        plain, inside, most = api.fetch_new, set(), 0

        async def slow(subs, cursor=None):
            nonlocal most
            assert subs[0] not in inside, "never two workers on one subreddit"
            inside.add(subs[0])
            most = max(most, len(inside))
            try:
                await asyncio.sleep(0.02)
                return await plain(subs, cursor)
            finally:
                inside.discard(subs[0])

        api.fetch_new = slow
        source = source_for(api)

        async def on_and_off():
            run = asyncio.create_task(source.run(pipeline.sink))
            while len(api.asked) < len(names):
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            run.cancel()
            await asyncio.wait((run,))
            assert run.cancelled()

        asyncio.run(asyncio.wait_for(on_and_off(), 10))
        assert most == poller.PARALLEL and api.opened == api.closed == 1
        assert sorted(sub for sub, _ in api.asked) == sorted(names), "each once, none twice"
        assert ops()["usd_micro"] == 300 * len(names) and source._reader is None

        # A bug ends the run with its own name on it, for the supervisor.
        async def broken(post):
            raise KeyError("boom")

        for sub in names:
            api.listings[sub].append(item(f"n{sub}", now, sub))
        due_now()
        try:
            asyncio.run(asyncio.wait_for(source.run(broken), 10))
        except KeyError as exc:
            assert "boom" in str(exc)
        else:
            raise AssertionError("a bug must reach the supervisor")


# --- what goes wrong --------------------------------------------------------------


def test_a_refusal_stops_the_poller_until_somebody_acts():
    for kind, words in (("balance", "кончились деньги"), ("key", "MONID_API_KEY"),
                        ("blocked", "лимит рабочего пространства")):
        with reddit_of("forhire", "webdev"), alerts() as told:
            api = FakeReddit({"forhire": [], "webdev": []},
                             fail={"forhire": Stopped("said <so>", kind=kind),
                                   "webdev": Stopped("said <so>", kind=kind)})
            source = source_for(api)
            go(source, api)
            assert len(api.asked) == 1, "one refusal is enough"
            assert len(told) == 1 and words in told[0] and "said &lt;so&gt;" in told[0], told
            assert "/on reddit" in told[0]
            due_now()
            go(source, api)
            asyncio.run(source._look(api))
            assert len(api.asked) == 1 and len(told) == 1, "nothing more is asked, or said"
            assert "чтение остановлено" in source.vitals()[0]

            # /off and /on: it tries again, and says so at once if it is no better.
            async def on_again(source=source, api=api):
                run = asyncio.create_task(source.run(pipeline.sink))
                while source._halted is None or len(api.asked) < 2:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.02)
                run.cancel()
                await asyncio.wait((run,))

            asyncio.run(asyncio.wait_for(on_again(), 10))
            assert len([t for t in told if "поллер остановлен" in t]) == 2, told


def test_a_stop_that_passes_by_itself_is_asked_about_again():
    for kind, words in (("retired", "убрал эндпоинт"), ("price", "дороже")):
        with reddit_of("forhire", "webdev"), alerts() as told:
            stop = Stopped("not found in registry", kind=kind)
            api = FakeReddit({"forhire": [], "webdev": []}, fail={"forhire": stop, "webdev": stop})
            source = source_for(api)
            go(source, api)
            assert len(api.asked) == 1 and len(told) == 1 and words in told[0], told
            assert "проверяю сам" in told[0] and "/on reddit" in told[0]
            assert source._recheck - time.time() > poller.RECHECK - 60

            # Still gone: one read asks, the other workers wait, nobody is told twice.
            source._recheck = 0.0
            due_now()
            go(source, api)
            assert len(api.asked) == 2 and len(told) == 1 and source._halted is not None

            # Back: that read goes through, and so does everybody after it.
            api.fail.clear()
            source._recheck = 0.0
            due_now()
            assert sorted(go(source, api)) == ["forhire", "webdev"]
            assert source._halted is None and source._recheck == float("inf")
            assert len(told) == 2 and "снова читается" in told[1], told
            assert not any("остановлено" in line for line in source.vitals())

            # A recheck that meets an empty wallet waits for somebody, and says so.
            source._told.clear()
            api.fail = {"forhire": stop, "webdev": stop}
            due_now()
            go(source, api)
            api.fail = dict.fromkeys(api.fail, Stopped("no money", kind="balance"))
            source._recheck = 0.0
            due_now()
            go(source, api)
            assert source._halted.kind == "balance" and source._recheck == float("inf")
            assert "кончились деньги" in told[-1] and len(told) == 4, told


def test_a_subreddit_that_is_gone_is_switched_off_after_three_times():
    now = time.time()
    with reddit_of("forhire", "gone"), alerts() as told:
        api = FakeReddit({"forhire": [item("a", now - 60)], "gone": [item("g", now, "gone")]})
        source = source_for(api)
        go(source, api)
        del api.listings["gone"]
        for n in range(3):
            assert not told and source.describe()[1].startswith("r/gone · последний пост"), n
            due_now()
            go(source, api)
        assert len(told) == 1 and "r/gone отключён" in told[0], told
        assert "отключён" in source.describe()[1] and ops()["off"] == 1
        due_now()
        assert "gone" not in go(source, api), "and it is not paid for any more"
        assert "отключено: 1" in " ".join(source.vitals())

        # A provider that finds nothing at all has not lost every subreddit.
        api.listings.clear()
        source._answers.clear()
        for _ in range(5):
            due_now()
            source._hold = 0.0
            go(source, api)
        assert reddit_store.polls()["forhire"]["off_at"] is None and len(told) == 1
        assert ops()["err:missing"] == 5, "a failure like any other, for the alert of errors"
        # And what stays unread is late, whatever the reason.
        source._began = 0.0
        last_read(9000)
        assert source._behind_schedule(now) == {"forhire"}

        # /add asks for it again, and reads it on from there.
        assert "не находится" in asyncio.run(source.add("r/gone"))
        api.listings["gone"] = [item("g2", time.time() - 5, "gone")]
        answer = asyncio.run(source.add("r/gone"))
        assert answer.startswith("Снова читается r/gone"), answer
        assert reddit_store.polls()["gone"]["off_at"] is None


def test_a_failed_read_is_made_again_sooner_and_an_outage_is_not_hammered():
    names = [f"sub{n:02d}" for n in range(30)]
    with reddit_of(*names):
        api = FakeReddit(fail={sub: ProviderError("x", kind="5xx") for sub in names})
        source = source_for(api)
        go(source, api)
        assert len(api.asked) == poller.STREAK, "after ten in a row nobody is asked"
        assert source._hold - time.time() > 50
        waits = [row["next_at"] - time.time() for row in reddit_store.polls().values()]
        assert waits and all(110 <= wait <= 121 for wait in waits), waits

        source._hold = 0.0
        due_now()
        api.asked.clear()
        go(source, api)
        assert len(api.asked) == 1 and source._hold - time.time() > 100, "and longer each time"

        # It answers again: the count starts over.
        source._hold = 0.0
        api.fail.clear()
        api.listings = {sub: [] for sub in names}
        due_now()
        assert len(go(source, api)) == 30 and source._streak == 0

        # A wait Monid named holds everybody, and is nobody's failure.
        api.wait = 30.0
        due_now()
        assert go(source, api) == []


def test_the_day_s_budget_leaves_the_priority_ones_and_then_nothing():
    with (reddit_of("forhire", "webdev"), alerts() as told, patched(poller, "BUDGET", 0.01),
          patched(poller, "PRIORITY", ("forhire",))):
        api = FakeReddit({"forhire": [], "webdev": []})
        source = source_for(api)
        assert go(source, api) == ["forhire", "webdev"], "the priority one first"
        store.bump_platform("reddit", "usd_micro", 10_000)
        due_now()
        assert go(source, api) == ["forhire"], "at the whole of it, only that one"
        asyncio.run(source._look(api))
        asyncio.run(source._look(api))
        spent = [t for t in told if "дневной бюджет исчерпан" in t]
        assert len(spent) == 1 and "только приоритетные" in spent[0], told
        assert "только приоритетные" in source.vitals()[0]
        store.bump_platform("reddit", "usd_micro", 2_000)
        due_now()
        assert go(source, api) == [], "at 120% nothing"
        asked = len(api.asked)
        answer = asyncio.run(source.add("r/python"))
        assert "бюджет исчерпан" in answer and len(api.asked) == asked, "nor by /add"
        assert not isinstance(answer, registry.Later)
        asyncio.run(source._look(api))
        spent = [t for t in told if "дневной бюджет исчерпан" in t]
        assert len(spent) == 2 and "не читается" in spent[1]
        assert not source._behind_schedule(time.time() + 86400), "which is no failure to read"

        # A new day, a new budget.
        store.conn().execute("UPDATE stats SET day = ? WHERE source = 'reddit'", (store.day(-1),))
        store.conn().commit()
        assert go(source, api) == ["forhire", "webdev"]
    # With no priority list the fastest tier is what is spared.
    with patched(poller, "PRIORITY", ()):
        assert poller.ListingSource._spared("a", {"a": 0, "b": 1})
        assert not poller.ListingSource._spared("b", {"a": 0, "b": 1})


def test_the_admins_hear_of_errors_silence_and_an_empty_wallet():
    with reddit_of("forhire"), alerts() as told:
        api = FakeReddit({"forhire": []}, money=2.5)
        source = source_for(api)
        now = time.time()
        look = lambda: asyncio.run(source._look(api))  # noqa: E731

        look()
        look()
        assert [t for t in told if "На балансе Monid $2.50" in t] == told[:1], told
        assert len(told) == 1
        assert "баланс Monid $2.50" in source.vitals()[-1]
        source._money_next, api.money = 0.0, 20.0
        look()
        source._money_next, api.money = 0.0, ProviderError("no", kind="scope", status=403)
        look()
        source._money_next = 0.0
        look()
        assert len(told) == 2 and "wallet:read" in told[1], "said once: the key reads all the same"

        told.clear()
        source._calls.extend([(now, 9, 1)])
        look()
        assert not told, "too few to say anything"
        source._calls.append((now, 11, 1))
        source._calls.appendleft((now - 2000, 100, 100))
        look()
        assert not told, "one in ten is not over a tenth, and what is old does not count"
        source._calls.append((now, 5, 5))
        look()
        look()
        assert len(told) == 1 and "много ошибок" in told[0] and "7 из 25" in told[0], told
        source._calls.append((now, 50, 0))
        look()
        assert len(told) == 1, "under a tenth and not well under: it would be told again"
        source._calls.append((now, 100, 0))
        look()
        assert len(told) == 2 and "снова мало" in told[1]

        # Every read answered, and nothing new anywhere: an old listing.
        told.clear()
        for sub, span in (("forhire", 3600), ("webdev", 3600)):
            reddit_store.add(sub, int(now - 9000))
            reddit_store.read(sub, at=int(now), next_at=int(now + 600), posts=[],
                              newest=int(now - 1900), span=span)
        source._new_at = now - 1900
        look()
        assert not told, "eight or nine posts of each are what is missing, and that happens"
        source._new_at = now - 2400
        look()
        look()
        assert len(told) == 1 and "ни одного нового поста" in told[0], told
        # Nothing can be read: that is another alert, and not the end of this.
        api.fail["forhire"] = ProviderError("x", kind="5xx")
        source._answers.clear()
        look()
        assert len(told) == 1
        source._new_at = time.time()
        look()
        assert len(told) == 2 and "снова идут" in told[1]

        # Quiet subreddits promise nothing in an hour, and something in days.
        told.clear()
        source._told.clear()
        for sub in ("forhire", "webdev"):
            reddit_store.read(sub, at=int(now), next_at=int(now + 600), posts=[],
                              newest=int(now - 90000), span=20 * 86400)
        source._new_at = now - 6 * 3600
        look()
        assert not told
        source._new_at = now - 4 * 86400
        look()
        assert len(told) == 1 and "ни одного нового поста" in told[0], told
        source._new_at = now
        look()

        told.clear()
        with patched(poller, "BUDGET", 0.0001):
            look()
        look()
        with patched(poller, "BUDGET", 0.0001):
            look()
        assert len([t for t in told if "план дороже бюджета" in t]) == 1, "once a week"
        assert not any("—" in t for t in told)


def test_what_goes_unread_is_told_in_one_alert_and_not_for_nothing():
    """One by one, each subreddit as it came late, an outage of a night was a
    hundred and sixty messages; and a subreddit moved to a faster tier, or free
    to be read again at midnight, was late the minute it was."""
    names = [f"sub{n}" for n in range(30)]
    clock = [time.time()]
    fake_time = SimpleNamespace(time=lambda: clock[0], strftime=time.strftime,
                                localtime=time.localtime)
    with reddit_of(*names), alerts() as told, patched(poller, "time", fake_time):
        api = FakeReddit({sub: [item(f"q{sub}", clock[0] - 50, sub)] for sub in names})
        source = source_for(api)
        go(source, api)
        source._began = 0.0

        def look_for(hours: float) -> list[str]:
            told.clear()
            for _ in range(int(hours * 12)):
                clock[0] += 300
                asyncio.run(source._look(api))
            return [t for t in told if "дочитывается" in t or "снова читается" in t]

        assert look_for(1) == [], "an hour and three intervals"
        said = look_for(24)
        assert 2 <= len(said) <= 4 and "sub0" in said[0] and "всего 30" in said[-1], said
        assert len(look_for(48)) == 2, "and every day it lasts"

        # The budget spent: nobody is to read them, which is no good news.
        with patched(poller, "BUDGET", 1e-9):
            assert look_for(1) == []
        # Midnight: all of them late, and read within minutes.
        due_now()
        for name in names:
            api.listings[name].append(item(f"w{name}", clock[0], name))
        go(source, api)
        (said,) = look_for(0.1)
        assert "снова читается" in said
        assert look_for(0.1) == []


def test_a_subreddit_moved_up_is_read_at_once_and_none_holds_a_place_it_does_not_use():
    names = [f"sub{n:03d}" for n in range(30)]
    with reddit_of(*names):
        api = FakeReddit({sub: [] for sub in names})
        source = source_for(api)
        go(source, api)
        slow = next(sub for sub, tier in source._ranks.items() if tier == 1)
        store.conn().execute("UPDATE reddit_polls SET next_at = ?", (int(time.time() + 600),))
        store.conn().execute("UPDATE reddit_polls SET next_at = ? WHERE name = ?",
                             (int(time.time() + 3600), slow))
        store.conn().commit()
        assert go(source, api) == []
        with patched(poller, "PRIORITY", (slow,)):
            source._ranked_for = None
            assert go(source, api) == [slow] and go(source, api) == []

        # Switched off, the best one leaves its place to the next.
        source._ranked_for = None
        first = names[0]
        assert source._tiers(names)[first] == 0
        store.conn().execute("UPDATE reddit_polls SET off_at = 1 WHERE name = ?", (first,))
        store.conn().commit()
        ranks = source._tiers(names)
        assert ranks[first] == 1 and sum(tier == 0 for tier in ranks.values()) == 20


def test_a_busy_subreddit_is_not_due_for_ever():
    """Its page covers minutes once and nothing the next time: held to the pace
    of the page before, its next read is always too far ahead, and is paid for
    again and again."""
    now = time.time()
    names = [f"sub{n:03d}" for n in range(30)]
    with reddit_of(*names):
        api = FakeReddit({sub: [] for sub in names})
        source = source_for(api)
        go(source, api)
        slow = next(sub for sub, tier in source._ranks.items() if tier == 1)
        reddit_store.read(slow, at=int(now), next_at=0, posts=[], newest=None, span=60)
        api.asked.clear()
        assert go(source, api) == [slow]
        assert len(api.asked) == 1


def test_a_subreddit_taken_off_while_its_page_is_on_its_way_hands_nothing_over():
    now = time.time()
    with reddit_of("forhire"):
        api = FakeReddit({"forhire": [item(f"v{n}", now - n * 60) for n in range(20)]})
        source = source_for(api)
        go(source, api)
        plain = api.fetch_new

        async def slow(subs, cursor=None):
            page = await plain(subs, cursor)
            await source.drop("r/forhire")
            return page

        api.fetch_new = slow
        due_now()
        go(source, api)
        assert ids() == [] and "forhire" not in reddit_store.polls()


def test_a_loss_is_measured_from_the_newest_post_seen():
    """The listing lags by minutes, or the clock was ahead when it was read:
    from the time of the last read, what lies between was lost in silence."""
    now = time.time()
    for read_at in (now - 120, now + 7200):
        with reddit_of("forhire"):
            api = FakeReddit({"forhire": [item("u0", now - 900)]})
            source = source_for(api)
            go(source, api)
            store.conn().execute("UPDATE reddit_polls SET polled_at = ?", (int(read_at),))
            store.conn().execute("UPDATE reddit_cursor SET at = ?", (int(read_at),))
            store.conn().execute("UPDATE reddit_subs SET added_at = ?", (int(now - 5000),))
            store.conn().commit()
            # All written before the last read, and on no page of it.
            api.listings["forhire"] += [item(f"u{n}", now - 800 + n * 5) for n in range(1, 101)]
            due_now()
            go(source, api)
            assert len(ids()) == 75
            (lost,) = reddit_store.losses()
            assert (lost["since"], lost["until"]) == (int(now - 900), int(now - 800 + 26 * 5))


def test_a_note_of_the_provider_and_an_alert_nobody_got_are_kept():
    with reddit_of("forhire"):
        api = FakeReddit({"forhire": []})
        source = source_for(api)
        api.notes.append("маршрут подорожал")

        async def nobody(text):
            return False

        with patched(notify, "alert", nobody):
            asyncio.run(source._look(api))
        assert len(source._owed) == 1 and not api.notes
        source._owed._next = 0.0
        with alerts() as told:
            asyncio.run(source._look(api))
        assert told == ["маршрут подорожал"]


# --- the bot ----------------------------------------------------------------------


def test_a_subreddit_added_from_the_bot_is_checked_and_starts_from_that_page():
    now = time.time()
    with reddit_of():
        api = FakeReddit({"forhire": [item("a1", now - 7200, title="[Hiring] Django dev")],
                          "empty": []})
        source = source_for(api)
        answer = asyncio.run(source.add("https://www.reddit.com/r/ForHire/"))
        assert answer.startswith("Добавлен r/forhire") and "Django dev" in answer, answer
        assert "2ч назад" in answer and "давно" not in answer
        assert "уже в списке" in asyncio.run(source.add("r/forhire")) and len(api.asked) == 1
        assert go(source, api) == [], "the check was its first read"
        api.listings["forhire"].append(item("a2", time.time()))
        due_now()
        go(source, api)
        assert ids() == ["a2"] and not reddit_store.losses()

        assert "Постов там пока нет" in asyncio.run(source.add("r/empty"))
        assert "не находится" in asyncio.run(source.add("r/nosuch"))
        assert "не имя сабреддита" in asyncio.run(source.add("r/_bad"))
        assert "nosuch" not in reddit_store.subreddits()

        api.fail["later"] = ProviderError("x", kind="timeout")
        answer = asyncio.run(source.add("r/later"))
        assert isinstance(answer, registry.Later) and "timeout" in answer
        api.fail["later"] = Stopped("no money", kind="balance")
        answer = asyncio.run(source.add("r/later"))
        assert not isinstance(answer, registry.Later) and "кончились деньги" in answer
        source._reader, api.wait = api, 90.0
        answer = asyncio.run(source.add("r/later"))
        assert isinstance(answer, registry.Later) and answer.wait == 90.0
        source._reader = None

        assert asyncio.run(source.drop("reddit:forhire")).startswith("Удалён r/forhire")
        assert not reddit_store.known(["a1", "a2"]) and "forhire" not in reddit_store.polls(), \
            "off the list with all that was known of it"
        with patched(poller, "MAX_SUBS", 1):
            assert "потолок" in asyncio.run(source.add("r/webdev"))


def test_the_poller_says_how_it_is_doing():
    now = time.time()
    with reddit_of("forhire", "webdev"):
        api = FakeReddit({"forhire": [item("a1", now - 600)], "webdev": []})
        source = source_for(api)
        assert "ждут первого чтения: 2" in " ".join(source.vitals())
        assert "ещё не опрашивался" in source.describe()[0]
        go(source, api)
        api.listings["forhire"] += [item("a2", now - 120), item("a3", now - 1200)]
        due_now()
        go(source, api)
        ids()
        assert "последний пост 2м назад" in source.describe()[0], source.describe()
        assert "раз в 20м" in source.describe()[0]
        lines = source.vitals()
        text = "\n".join(lines)
        assert "p50 2м · p95 20м · постов 2" in text, text
        assert "сегодня: опросов 4 · вызовов 4 · новых постов 2" in text, text
        assert "потрачено сегодня $0.00 из $2.00" in text and "опрос: 2 раз в 20м" in text
        assert not any("⚠️" in line for line in lines), text
        assert "Monid" in source.legend()[0] and "/add r/имя" in source.legend()[0]

        shown = dict(bot._ops("reddit", {"poll": 5, "usd_micro": 1_805_000, "err:monid": 2}))
        assert shown["потрачено"] == "$1.80" or shown["потрачено"] == "$1.81"
        assert shown["ошибка: сбой Monid"] == 2


def test_which_reader_is_on_is_a_setting():
    with patched(reddit, "PROVIDER", "monid"):
        assert isinstance(reddit.build(), poller.ListingSource)
    with patched(reddit, "PROVIDER", "arctic"):
        assert type(reddit.build()) is reddit.RedditSource, "the old one, whole"
    with patched(reddit, "PROVIDER", "praw"):
        try:
            reddit.build()
        except SystemExit as exc:
            assert "REDDIT_PROVIDER" in str(exc)
        else:
            raise AssertionError("a reader nobody wrote")

    source = source_for(FakeReddit())
    with patched(monid, "KEY", "k"):
        source.validate()
        for name, value, word in (("BUDGET", 0.0, "DAILY_BUDGET_USD"),
                                  ("BUDGET", float("nan"), "DAILY_BUDGET_USD"),
                                  ("MAX_AGE", 8 * 86400, "claim retention"),
                                  ("MAX_AGE", 3600, "at least")):
            with patched(poller, name, value):
                try:
                    source.validate()
                except SystemExit as exc:
                    assert word in str(exc), exc
                else:
                    raise AssertionError(f"{name}={value} must not start")
    with patched(monid, "KEY", ""):
        try:
            source.validate()
        except SystemExit as exc:
            assert "MONID_API_KEY" in str(exc)
        else:
            raise AssertionError("no key, no reading")


def test_a_day_of_polling_costs_what_was_planned():
    """The clock run through a day: 50 subreddits in tiers a fifth of the real
    ones, a post an hour each. Within 15% of the plan, no post twice, and none
    missed."""
    names = [f"sub{n:03d}" for n in range(50)]
    fifth = tuple(tier._replace(size=tier.size and tier.size // 5) for tier in poller.TIERS)
    start = 1_800_000_000.0
    clock = [start]

    fake_time = SimpleNamespace(time=lambda: clock[0], strftime=time.strftime,
                                localtime=time.localtime)

    class Hourly(FakeReddit):
        """Every subreddit has a post an hour, at a minute of its own."""

        async def fetch_new(self, subs, cursor=None):
            (sub,) = subs
            minute = int(sub[3:]) % 60 * 60
            hour = int((clock[0] - minute) // 3600)
            self.listings[sub] = [item(f"{sub}x{h}", h * 3600 + minute, sub)
                                  for h in range(hour, hour - 40, -1)]
            return await super().fetch_new(subs, cursor)

    got: Counter[str] = Counter()

    async def sink(post):
        got[post.external_id] += 1
        return True

    random.seed(7)
    with (reddit_of(*names, at=int(start)), patched(poller, "time", fake_time),
          patched(poller, "TIERS", fifth)):
        api = Hourly()
        source = source_for(api)

        async def day():
            await _rounds(source, api, sink)
            api.asked.clear()
            planned = source._projection()
            while clock[0] < start + 86400:
                clock[0] += 60
                await _rounds(source, api, sink)
            return planned

        planned = asyncio.run(day())
        cost = len(api.asked) * PRICE
        assert abs(planned - 0.90 / 5) < 0.01, planned
        assert abs(cost / planned - 1) < 0.15, (cost, planned)
        assert set(got.values()) == {1}, "no post twice"
        # Every post of the day but those of the last hours, which the
        # slowest tier has yet to come for.
        missed = [f"{sub}x{h}" for sub in names
                  for h in range(int(start // 3600) + 1, int((start + 86400) // 3600) - 8)
                  if f"{sub}x{h}" not in got]
        assert not missed, missed[:5]
        assert not reddit_store.losses()


def test_the_poller_reads_monid_s_own_pages_over_http():
    """The two halves together, on the live pages: a first read, then a page
    with nothing known on it, the page after it by its cursor, and the three
    posts the two share handed over once."""
    def page(name: str, keep: slice = slice(None)) -> dict:
        body = fixture(name)
        posts = body["output"]["data"]["posts"]
        for p in posts:
            p["createdUtc"] += shift
        body["output"]["data"]["posts"] = posts[keep]
        return body

    shift = int(time.time()) - fixture("forhire_page1")["output"]["data"]["posts"][0][
        "createdUtc"] - 30
    server = Server((200, page("forhire_page2", slice(-5, None))),
                    (200, page("forhire_page1")), (200, page("forhire_page2")),
                    (200, page("forhire_page1")))
    with reddit_of("forhire"):
        # Added before any of it, so that the first read has nothing to lose.
        async def go_over_http():
            async with server.client() as api:
                source = poller.ListingSource(lambda: api)
                for _ in range(3):
                    await _rounds(source, api)
                    due_now()
                return api

        api = asyncio.run(go_over_http())
        got = ids()
        assert len(got) == len(set(got)) == 42, len(got)
        assert [body["input"]["body"].get("cursor") for body in server.asked] \
            == [None, None, "cur_page2", None]
        assert ops()["usd_micro"] == 1200 and ops()["requests"] == 4 and api.spent == 0
        assert not reddit_store.losses()
