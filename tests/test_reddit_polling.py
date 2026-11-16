"""Reddit polls and sweeps: reading back to the last mark, page by page.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import time

from src.tgparser.core import notify, pipeline, registry, store
from src.tgparser.sources.reddit import adapter as reddit
from src.tgparser.sources.reddit import rss
from src.tgparser.sources.reddit import store as reddit_store
from tests.helpers import FakeFeed, drain, iso, other_database, patched, subreddits


def test_reddit_skips_what_was_written_before_anyone_asked_for_it():
    """Telegram starts a new chat at its latest message. A subreddit has no
    cursor: a quiet one's listing reaches months back, and without a floor the
    first poll after /add was a hundred stale orders, every one of them billed."""
    now = time.time()

    def row(i, sub, age):
        return {"id": f"t3_fl{i}", "title": f"[Hiring] floor test {i}", "body": "x",
                "subreddit": sub, "permalink": f"/r/{sub}/comments/fl{i}/x/",
                "created_utc": iso(now - age) if age is not None else ""}

    rows = [
        row(1, "newsub", 3600),                   # before /add
        row(2, "newsub", 60),                     # after it
        row(3, "oldsub", reddit.MAX_AGE + 3600),  # past what a claim outlives
        row(4, "oldsub", 3600),
        row(5, "oldsub", None),                   # undated: kept, not guessed at
    ]
    source = reddit.RedditSource()
    today = store.day()
    stale = lambda: store.platform_stats(today, today).get("reddit", {}).get("stale", 0)  # noqa: E731
    before = stale()
    with subreddits("oldsub"):
        reddit_store.add("newsub", int(now - 600))
        asyncio.run(source._poll(FakeFeed(rows), pipeline.sink))
        assert [p.external_id for p in drain()] == ["fl2", "fl4", "fl5"]
        assert stale() - before == 2
        asyncio.run(source._poll(FakeFeed(rows), pipeline.sink))
        assert stale() - before == 2, "a post that stays in the listing is skipped once, not per poll"

    saved = reddit.MAX_AGE
    for bad in (store.CLAIM_KEEP, int(reddit.INTERVAL)):
        reddit.MAX_AGE = bad
        try:
            reddit.RedditSource().validate()
        except SystemExit:
            pass
        else:
            raise AssertionError(f"REDDIT_MAX_AGE={bad} would read a post twice or never")
        finally:
            reddit.MAX_AGE = saved


def page_rows(now, prefix, n, age, sub="pagesub", step=1):
    """`n` entries of `sub`, newest first, the first written `age` seconds
    before `now` and each one `step` seconds before the one above it."""
    return [{"id": f"t3_{prefix}{i}", "title": f"[Hiring] {prefix} {i}", "body": "x",
             "subreddit": sub, "permalink": f"/r/{sub}/comments/{prefix}{i}/x/",
             "created_utc": iso(now - age - i * step)} for i in range(n)]


def _when_text(at):
    return reddit._when(at)


def ids_of(rows):
    return sorted(row["id"][3:] for row in rows)


def taken():
    return sorted(p.external_id for p in drain())


class Flaky(FakeFeed):
    """Page one and nothing after it: every turned page is a 429."""

    async def entries(self, after=""):
        if after:
            raise rss.RedditError("giving up after 1 attempts: HTTP 429", kind="429")
        return await super().entries(after)


@contextlib.contextmanager
def reddit_alerts():
    alerts = []

    async def catch(text):
        alerts.append(text)

    saved_mark, saved_alert = reddit_store.covered(), notify.alert
    notify.alert = catch
    try:
        yield alerts
    finally:
        notify.alert = saved_alert
        store.conn().execute("DELETE FROM reddit_read")
        store.conn().commit()
        if saved_mark is not None:
            reddit_store.cover(saved_mark)
        drain()


def test_reddit_reads_back_to_the_last_poll_however_many_pages_it_takes():
    """A page is a hundred entries, and two hundred subreddits write more than
    that between two polls after a restart or a run of 429s. What fell off the
    end of the page used to be lost without a word. Now a poll turns pages until
    it is back among what the last complete one read — ten covered entries in a
    row, not one out of place — a poll that fails half-way leaves that for the
    next one, and Reddit's own floor is the only loss, said out loud."""
    now = time.time()
    today = store.day()
    before = store.platform_stats(today, today).get("reddit", {})
    source = reddit.RedditSource()
    with subreddits("pagesub"), reddit_alerts() as alerts:
        # The last complete poll began fifty minutes ago, and read all of this.
        reddit_store.cover(int(now - 3000))
        read = page_rows(now, "old", 150, 3000 + reddit.SLACK)
        # Out of place, hours old: seven read long ago at the top of the page,
        # nine more at its end — one short of OVERLAP — and ten in between that
        # nobody has read: new to the ledger however old they are, so no part of
        # a run. None of it is the mark.
        top = page_rows(now, "top", 7, 6 * 3600)
        stray = page_rows(now, "stray", 9, 5 * 3600)
        for row in read + top + stray:
            store.claim("reddit:pagesub", row["id"][3:])
        odd = page_rows(now, "odd", 10, 4 * 3600)
        new = page_rows(now, "new", 250, 60)
        listing = top + new[:74] + odd + stray + new[74:] + read
        feed = FakeFeed(listing, {"429": 1})
        asyncio.run(source._poll(feed, pipeline.sink))
        assert feed.after == ["", "t3_stray8", "t3_new173"], feed.after
        assert taken() == ids_of(odd + new), "every one of them, and not one read before"
        assert reddit_store.covered() >= int(now), "and the mark moves to this poll"

        mark = int(now) - 1
        reddit_store.cover(mark)
        beat = registry._state("reddit")["last_ok"]
        more = page_rows(now, "more", 150, 30)
        asyncio.run(source._poll(Flaky(more + listing), pipeline.sink))
        assert taken() == ids_of(more[:100]) and reddit_store.covered() == mark, \
            "a page that failed every try leaves the mark where it was"
        assert registry._state("reddit")["last_ok"] == beat, \
            "and a poll that never got back to the mark is no sign of life"
        asyncio.run(source._poll(FakeFeed(more + listing), pipeline.sink))
        assert taken() == ids_of(more[100:]), \
            "so the next poll reads the rest of that stretch, and only the rest"
        assert registry._state("reddit")["last_ok"] > beat

        class Filtered(FakeFeed):
            """Three entries short of a full first page, and more below it."""

            async def entries(self, after=""):
                page = await super().entries(after)
                return page if after else page[3:]

        lean = page_rows(now, "lean", 150, 20)
        asyncio.run(source._poll(Filtered(lean + more + listing), pipeline.sink))
        assert taken() == ids_of(lean[3:]), "a short page is no end of the listing"
        assert not alerts, alerts

        # Two hours unread, and the listing ends 250 entries in: too soon for
        # Reddit's floor. Reddit having a moment, so nothing is written off.
        mark = int(now - 7200)
        reddit_store.cover(mark)
        asyncio.run(source._poll(FakeFeed(page_rows(now, "early", 250, 1)), pipeline.sink))
        assert len(taken()) == 250 and reddit_store.covered() == mark, \
            "an end that soon leaves the mark where it was"
        assert not [a for a in alerts if "потеряна" in a], alerts
        # Six hundred in, it is the floor: a short page, then nothing past its
        # last entry or the two above it.
        flood = page_rows(now, "flood", 600, 1)
        feed = FakeFeed(flood)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert len(taken()) == 600
        assert feed.after == ["", *(f"t3_flood{i * 100 + 99}" for i in range(6)),
                              "t3_flood598", "t3_flood597"], feed.after
        lost = [a for a in alerts if "потеряна" in a]
        assert len(lost) == 1 and "всё, что отдаёт Reddit — 6 стр., 600 постов" in lost[0], alerts
        assert _when_text(mark - reddit.SLACK) in lost[0], "with the times to read by hand"
        assert any("не дочитывается" in a for a in alerts), "two hours still: said first"
        assert "снова дочитан" in alerts[-1], alerts
        assert reddit_store.covered() >= int(now), "past the floor there is nothing to wait for"
        vitals = source.vitals()

        asyncio.run(source._poll(FakeFeed(page_rows(now, "calm", 3, 1)), pipeline.sink))
        assert len(taken()) == 3, "a listing shorter than a page is all there is"
        assert len(alerts) == 3, "and no loss in it"
        asyncio.run(source._poll(FakeFeed(rss.RedditError("x", kind="5xx"), {"5xx": 3}),
                                 pipeline.sink))
        listed = source.describe()

    after = store.platform_stats(today, today)["reddit"]
    delta = {kind: n - before.get(kind, 0) for kind, n in after.items()}
    assert (delta["poll"], delta["poll_fail"]) == (8, 3), delta
    assert delta["err:429"] == 1 and delta["err:5xx"] == 3, \
        "every failed attempt, retries included, by what went wrong"
    assert delta["fresh"] == 260 + 100 + 50 + 147 + 250 + 600 + 3 and delta["gap"] == 1
    assert vitals[0] == "⚠️ разрывов, посты потеряны: 1", "a loss is the first line"
    assert vitals[1].startswith("⚠️ неудачных опросов:") and "429×" in vitals[1], vitals
    assert any("прочитано всё" in line for line in vitals), vitals
    assert "последний пост" in listed[0], listed
    assert "reddit" not in store.stats_between(today, today), "none of it is a feed's traffic"


def test_reddit_tells_the_end_of_the_listing_from_reddit_misbehaving():
    """Every answer that would have ended a poll on a wrong guess: an entry
    removed between two pages, a page that was not turned, a page that is the
    same as the one before, a fatal half-way, a reader down for longer than
    REDDIT_MAX_AGE, and a first poll on a database that has claims but no mark."""
    now = time.time()
    new = page_rows(now, "gone", 250, 60)
    # What the last complete poll, ten minutes ago, had read.
    base = page_rows(now, "base", 20, 1000)
    for row in base:
        store.claim("reddit:pagesub", row["id"][3:])

    class Vanishing(FakeFeed):
        """Removes the last entry of every page it serves before the next one."""

        async def entries(self, after=""):
            page = await super().entries(after)
            if page and len(page) == reddit.LIMIT:
                self.outcome = [row for row in self.outcome if row is not page[-1]]
            return page

    class Unturned(FakeFeed):
        async def entries(self, after=""):
            return await super().entries("")

    source = reddit.RedditSource()
    with subreddits("pagesub"), reddit_alerts() as alerts:
        reddit_store.cover(int(now - 600))
        feed = Vanishing(new + base)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert taken() == ids_of(new), "the entry asked after was gone; the one above it was not"
        assert feed.after[:3] == ["", "t3_gone99", "t3_gone98"], feed.after
        assert reddit_store.covered() >= int(now) and not alerts, alerts

        mark = int(now) - 1
        reddit_store.cover(mark)
        asyncio.run(source._poll(Unturned(page_rows(now, "same", 150, 60) + base),
                                 pipeline.sink))
        assert len(taken()) == 100 and reddit_store.covered() == mark, \
            "a page that was not turned is no end of anything"

        class Fatal(FakeFeed):
            async def entries(self, after=""):
                if after:
                    raise rss.RedditFatal("HTTP 404", status=404)
                return await super().entries(after)

        today = store.day()
        fresh = store.platform_stats(today, today)["reddit"].get("fresh", 0)
        try:
            asyncio.run(source._poll(Fatal(page_rows(now, "fatal", 150, 60) + base),
                                     pipeline.sink))
        except rss.RedditFatal:
            pass
        else:
            raise AssertionError("a fatal still reaches the supervisor")
        assert store.platform_stats(today, today)["reddit"]["fresh"] - fresh == 100, \
            "and the page it delivered before that is counted"
        assert len(taken()) == 100 and reddit_store.covered() == mark

        # Not turned once, with a post that came in since on top of page one:
        # taken at its word, the newcomer would be the next page and the listing
        # would seem to end under it. Asked again, the page turns.
        turn = page_rows(now, "turn", 250, 60)
        arrival = page_rows(now, "arrival", 1, 30)[0]

        class TurnsLate(FakeFeed):
            async def entries(self, after=""):
                if after and arrival not in self.outcome:
                    self.outcome = [arrival, *self.outcome]
                    after = ""
                return await super().entries(after)

        asyncio.run(source._poll(TurnsLate(turn + base), pipeline.sink))
        assert taken() == ids_of(turn) and reddit_store.covered() >= int(now), \
            "a page that was not turned once is asked for again"

        # Down four days: what was written since the mark and is past
        # REDDIT_MAX_AGE now is skipped by design, and is lost all the same.
        # What a subreddit added since wrote before it was added is no loss.
        reddit_store.cover(int(now - 4 * 86400))
        reddit_store.add("latesub", int(now - 86400))
        aged = page_rows(now, "aged", 30, reddit.MAX_AGE + 3600)
        prior = page_rows(now, "prior", 5, 2 * 86400, sub="latesub")
        asyncio.run(source._poll(FakeFeed(page_rows(now, "young", 20, 60) + prior + aged),
                                 pipeline.sink))
        assert len(taken()) == 20
        lost = [a for a in alerts if "потеряна" in a]
        assert len(lost) == 1 and "30 постов" in lost[0] and "REDDIT_MAX_AGE" in lost[0], alerts

        # An alert that never goes out costs the poll nothing: the mark moves
        # before it, and the poll stops waiting for it after ALERT_TIMEOUT.
        async def hang(text):
            await asyncio.sleep(3600)

        saved = notify.alert, reddit.ALERT_TIMEOUT
        notify.alert, reddit.ALERT_TIMEOUT = hang, 0.05
        try:
            reddit_store.cover(int(now - 4 * 86400))
            asyncio.run(asyncio.wait_for(
                source._poll(FakeFeed(page_rows(now, "young", 20, 60) + aged), pipeline.sink), 5))
        finally:
            notify.alert, reddit.ALERT_TIMEOUT = saved
        assert reddit_store.covered() >= int(now)

    # Pages of one poll keep REQUEST_GAP between them like any two requests.
    stamps = []

    class Clocked(FakeFeed):
        async def entries(self, after=""):
            stamps.append(asyncio.get_running_loop().time())
            return await super().entries(after)

    saved_gap, reddit.REQUEST_GAP = reddit.REQUEST_GAP, 0.05
    try:
        with subreddits("pagesub"), reddit_alerts():
            reddit_store.cover(int(now - 600))
            asyncio.run(reddit.RedditSource()._poll(
                Clocked(page_rows(now, "spaced", 150, 60) + base),
                pipeline.sink))
    finally:
        reddit.REQUEST_GAP = saved_gap
    assert len(stamps) == 2 and stamps[1] - stamps[0] >= 0.05, stamps

    # A database with claims and no mark: the version before this one read up
    # to its last claim. A first poll that fails half-way must not leave the
    # next one its own claims to stop on.
    import tempfile

    with tempfile.TemporaryDirectory() as tmp, other_database(f"{tmp}/seed.db"):
        reddit_store.install()
        reddit_store.add("seedsub", 0)
        then = int(now - 1800)
        read = page_rows(now, "seen", 50, 1800 + reddit.SLACK, sub="seedsub")
        for row in read:
            store.claim("reddit:seedsub", row["id"][3:])
        store.conn().execute("UPDATE seen SET at = ?", (then,))
        store.conn().commit()
        unread = page_rows(now, "unread", 150, 60, sub="seedsub")
        # Two hours since the last claim of the version before: no poll of this
        # one has failed, and the first one says nothing about it.
        quiet = reddit.RedditSource()
        deep = page_rows(now, "deep", 20, 9000, sub="seedsub")
        for row in deep:
            store.claim("reddit:seedsub", row["id"][3:])
        with reddit_alerts() as alerts:
            store.conn().execute("UPDATE seen SET at = ?", (int(now - 7200),))
            asyncio.run(quiet._poll(FakeFeed(page_rows(now, "q", 5, 60, sub="seedsub") + deep),
                                    pipeline.sink))
            assert reddit_store.covered() >= int(now) and not alerts, alerts
        store.conn().execute("UPDATE seen SET at = ?", (then,))
        store.conn().commit()
        seeded = reddit.RedditSource()
        asyncio.run(seeded._poll(Flaky(unread + read), pipeline.sink))
        assert reddit_store.covered() == then, "the mark is the last claim, and stays there"
        asyncio.run(seeded._poll(FakeFeed(unread + read), pipeline.sink))
        assert taken() == ids_of(unread), "and the next poll reads past its own claims"
        assert reddit_store.covered() >= int(now)


def test_reddit_moves_the_mark_only_on_an_answer_it_can_trust():
    """The second round of answers a poll used to take at its word: the end of
    the listing one page in, a listing of somebody else's subreddits, a stale
    copy of it, a page with nothing datable on it, a mark ahead of the clock, a
    wait Reddit named that outlasts the interval — and the answers that are
    fine after all: a listing that ends just past the mark, a page that fails
    once."""
    now = time.time()
    base = page_rows(now, "base", 20, 1000)
    for row in base:
        store.claim("reddit:pagesub", row["id"][3:])
    today = store.day()

    def fails():
        return store.platform_stats(today, today).get("reddit", {}).get("poll_fail", 0)

    class Dry(FakeFeed):
        """Page one, and nothing after any entry of it: Reddit having a moment."""

        async def entries(self, after=""):
            if after:
                self.after.append(after)
                return []
            return await super().entries(after)

    class Hiccup(FakeFeed):
        """Every page after the first fails once, and is there when asked again."""

        async def entries(self, after=""):
            if after and after not in self.after:
                self.after.append(after)
                raise rss.RedditError("HTTP 503", kind="5xx", status=503)
            return await super().entries(after)

    source = reddit.RedditSource()
    with subreddits("pagesub"), reddit_alerts() as alerts:
        mark = int(now - 1800)
        reddit_store.cover(mark)
        before = fails()
        dry = Dry(page_rows(now, "dry", 150, 60) + base)
        asyncio.run(source._poll(dry, pipeline.sink))
        assert len(taken()) == 100 and reddit_store.covered() == mark, \
            "a full page and then nothing is no end of anything"
        assert dry.after == ["", "t3_dry99", "t3_dry98", "t3_dry97"], dry.after
        assert fails() - before == 1 and not alerts, alerts
        asyncio.run(source._poll(FakeFeed(page_rows(now, "dry", 150, 60) + base), pipeline.sink))
        assert len(taken()) == 50, "and the next poll reads the rest"

        # Ends four entries past the mark: back among what was read.
        reddit_store.cover(int(now - 600))
        asyncio.run(source._poll(FakeFeed(page_rows(now, "shallow", 120, 60) + base[:4]),
                                 pipeline.sink))
        assert len(taken()) == 120 and reddit_store.covered() >= int(now) and not alerts

        hiccup = Hiccup(page_rows(now, "hic", 350, 60) + base)
        reddit_store.cover(int(now - 600))
        asyncio.run(source._poll(hiccup, pipeline.sink))
        assert len(taken()) == 350 and reddit_store.covered() >= int(now), \
            "a page that fails once is asked again, in its turn, and so is every next one"

        mark = int(now) - 1
        reddit_store.cover(mark)
        before = fails()
        alien = page_rows(now, "alien", 30, 60, sub="askreddit")
        asyncio.run(source._poll(FakeFeed(alien + page_rows(now, "own", 5, 60) + base),
                                 pipeline.sink))
        assert taken() == ids_of(page_rows(now, "own", 5, 60)), \
            "somebody else's listing is read by nobody"
        assert reddit_store.covered() == mark and fails() - before == 1

        source._top = int(now - 60)
        asyncio.run(source._poll(FakeFeed(base), pipeline.sink))
        assert reddit_store.covered() == mark, "a copy of the listing stuck in a cache"
        source._top = None

        undated = [dict(row, created_utc="") for row in page_rows(now, "nodate", 5, 60)]
        asyncio.run(source._poll(FakeFeed(undated), pipeline.sink))
        assert len(taken()) == 5 and reddit_store.covered() == mark, \
            "read, since they may be orders, but no sign of where the mark is"

        # Ahead of the clock: every claim would pass for covered, this poll's own
        # included. It reads on past them, and puts the mark back on the clock.
        reddit_store.cover(int(now + 3600))
        ahead = page_rows(now, "ahead", 150, 60)
        asyncio.run(source._poll(Flaky(ahead + base), pipeline.sink))
        asyncio.run(source._poll(FakeFeed(ahead + base), pipeline.sink))
        assert len(taken()) == 150 and int(now) <= reddit_store.covered() <= time.time()
        assert not [a for a in alerts if "потеряна" in a], alerts

        # Stuck for two hours across two polls: said once.
        reddit_store.cover(int(now - 7200))
        stuck = page_rows(now, "stuck", 150, 60)
        asyncio.run(source._poll(Flaky(stuck + base), pipeline.sink))
        asyncio.run(source._poll(Flaky(stuck + base), pipeline.sink))
        assert sum("не дочитывается" in a for a in alerts) == 1, alerts
        drain()

        # A wait Reddit named that outlasts the interval fails the poll at once,
        # rather than sleep through the hour the mark is watched for.
        mark = reddit_store.covered()
        source._not_before = time.monotonic() + 10_000
        started = time.monotonic()
        asyncio.run(source._poll(FakeFeed(base), pipeline.sink))
        assert time.monotonic() - started < 5 and reddit_store.covered() == mark
        held = reddit.RedditSource()
        held._not_before = source._not_before

        async def probe_behind_a_poll():
            await held._lock.acquire()  # a poll in the middle of its request
            try:
                return await held.add("r/heldsub")
            finally:
                held._lock.release()

        answer = asyncio.run(asyncio.wait_for(probe_behind_a_poll(), 5))
        assert isinstance(answer, registry.Later) and "не беспокоить" in answer, \
            "and a check names the wait at once instead of queueing behind it"

        # Nothing to read is everything read: a list emptied for a week and
        # filled again owes nothing for that week.
        reddit_store.cover(int(now - 7 * 86400))
        with subreddits():
            asyncio.run(source._poll(FakeFeed(base), pipeline.sink))
        assert reddit_store.covered() >= int(now), "an empty list is all of it read"


def test_reddit_sweeps_below_where_polls_stop_once_an_hour():
    """A post that turns up in the listing below where polls stop — approved by
    a moderator hours after it was written, or from a subreddit the merged
    listing left out for a while — is never reached by a poll that stops at the
    mark. Once an hour a poll reads on to the end of what Reddit serves."""
    now = time.time()
    fresh = page_rows(now, "swnew", 30, 60)
    older = page_rows(now, "swold", 300, 1200)
    for row in older:
        store.claim("reddit:pagesub", row["id"][3:])
    late = page_rows(now, "swlate", 1, 3 * 3600)
    listing = fresh + older + late
    today = store.day()
    found = store.platform_stats(today, today).get("reddit", {}).get("late", 0)
    with subreddits("pagesub"), reddit_alerts() as alerts:
        source = reddit.RedditSource()
        reddit_store.cover(int(now - 600))
        feed = FakeFeed(listing)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert taken() == ids_of(fresh) and feed.after == [""], "a poll stops at the mark"
        source._swept_at -= reddit.SWEEP_EVERY
        due = source._swept_at
        # Failing below the mark, a sweep has still read all above it; it is just
        # not done, and the next poll sweeps again.
        reddit_store.cover(int(now - 600))
        asyncio.run(source._poll(Flaky(listing), pipeline.sink))
        assert reddit_store.covered() >= int(now) and source._swept_at == due
        feed = FakeFeed(listing)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert taken() == ids_of(late), "the sweep an hour on reads down and finds it"
        assert len(feed.after) > 4 and not alerts, (feed.after, alerts)
        assert source._swept_at >= now, "and the next one is an hour from now"
    assert store.platform_stats(today, today)["reddit"]["late"] - found == 1


def test_reddit_sweeps_twelve_pages_but_catches_up_a_day():
    """At 300 subreddits the 1200 entries a poll read at most are 7–13h of the
    listing, so an outage that long lost posts Reddit was still serving. A poll
    now reads down to the mark as far as CATCHUP_ENTRIES, while past the mark
    the hourly sweep still reads SWEEP_ENTRIES in all. The pace a read that deep
    saw turns both into hours, for /status and for the stale-mark alert."""
    now = time.time()
    base = page_rows(now, "cubase", 20, 20 * 3600)
    for row in base:
        store.claim("reddit:pagesub", row["id"][3:])
    today = store.day()
    gaps = store.platform_stats(today, today).get("reddit", {}).get("gap", 0)
    with subreddits("pagesub"), reddit_alerts() as alerts:
        # An outage of nineteen hours: 2500 posts since, one every 25 seconds.
        cold = reddit.RedditSource()
        reddit_store.cover(int(now - 19 * 3600))
        asyncio.run(cold._poll(Flaky(page_rows(now, "cuflaky", 150, 60) + base),
                               pipeline.sink))
        stuck = [a for a in alerts if "не дочитывается" in a]
        assert len(stuck) == 1 and "уложится в 3000 постов ленты" in stuck[0], \
            "before any deep read the alert says it in entries"
        assert not any(line.startswith("вглубь") for line in cold.vitals())
        drain()

        source = reddit.RedditSource()
        new = page_rows(now, "cunew", 2500, 60, step=25)
        feed = FakeFeed(new + base)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert taken() == ids_of(new) and len(feed.after) == 26, len(feed.after)
        assert reddit_store.covered() >= int(now), "back to the mark, 26 pages down"
        assert not [a for a in alerts if "потеряна" in a], alerts
        # 2520 entries over twenty hours: 126 an hour, so twelve pages are ~9h
        # and a catch-up ~23h.
        assert round(source._pace * 3600) == 126, source._pace * 3600
        depth = next(line for line in source.vitals() if line.startswith("вглубь"))
        assert "часовой проход ~9ч" in depth and "догонка после простоя ~23ч" in depth, depth
        assert "~126 постов в час" in depth, depth

        # A poll that fails two pages in, over a quiet stretch, is no pace.
        # And with one, the alert says by when the catch-up has to start.
        mark = int(now - 2 * 3600)
        reddit_store.cover(mark)
        asyncio.run(source._poll(Flaky(page_rows(now, "cuquiet", 300, 60, step=60) + base),
                                 pipeline.sink))
        assert round(source._pace * 3600) == 126, source._pace * 3600
        reach = source._reach(reddit.CATCHUP_ENTRIES)
        deadline = mark - reddit.SLACK - reddit.OVERLAP / source._pace + reach
        stuck = [a for a in alerts if "не дочитывается" in a]
        assert f"если начнётся до {_when_text(deadline)}" in stuck[-1], stuck[-1]
        assert "~23ч при нынешних ~126 постах в час" in stuck[-1], stuck[-1]
        drain()

        # Two days down and a flood since: it stops at CATCHUP_ENTRIES and says
        # what it could not read, with the times.
        reddit_store.cover(int(now - 2 * 86400))
        flood = page_rows(now, "cuflood", 3200, 30, step=10)
        feed = FakeFeed(flood)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert taken() == ids_of(flood[:reddit.CATCHUP_ENTRIES]) and len(feed.after) == 30
        lost = [a for a in alerts if "потеряна" in a]
        assert len(lost) == 1 and "до предела догонки после простоя — 30 стр., 3000 постов" \
            in lost[0], lost
        stuck = [a for a in alerts if "не дочитывается" in a]
        assert "уже не дочитать: опрос, начатый сейчас, дойдёт только до" in stuck[-1] \
            and "~23ч при нынешних ~126 постах в час" in stuck[-1], \
            "two days down is past the deadline, and it says so"
        assert reddit_store.covered() >= int(now), "nothing deeper is coming"

        # Past a mark ten minutes old the sweep reads twelve pages and stops,
        # with nothing lost: the ones below were read an hour ago.
        reddit_store.cover(int(now - 600))
        fresh = page_rows(now, "cusw", 30, 60)
        older = page_rows(now, "cuold", 2000, 1200)
        for row in older:
            store.claim("reddit:pagesub", row["id"][3:])
        source._swept_at -= reddit.SWEEP_EVERY
        feed = FakeFeed(fresh + older)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert taken() == ids_of(fresh) and len(feed.after) == 12, len(feed.after)
        assert source._swept_at >= now and len(lost) == 1
    assert store.platform_stats(today, today)["reddit"]["gap"] - gaps == 1


def test_reddit_reads_the_job_subreddits_a_day_deep_on_their_own():
    """A moderator approves a post on r/ProgrammingJobs hours after it was
    written, and the merged listing files it under when it was written: below
    where polls stop, and at 300 subreddits below where the sweep stops as well.
    Once an hour the narrow feed reads the job subreddits alone, a day back. It
    is a safety net: no mark, no alert, and a pass that fails costs nothing."""
    now = time.time()
    today = store.day()

    def ops():
        return store.platform_stats(today, today).get("reddit", {})

    before = ops()
    # Newest first, as the listing serves them: one post minutes old, 150 that
    # the merged listing read over the last twelve hours, two approved fifteen
    # hours after they were written and read by nobody, and a day and more back
    # what was read then.
    early = page_rows(now, "jbearly", 1, 30, sub="forhire")
    read = page_rows(now, "jbread", 150, 120, sub="forhire", step=300)
    late = page_rows(now, "jblate", 2, 15 * 3600, sub="programmingjobs")
    older = page_rows(now, "jbold", 100, 30 * 3600, sub="forhire", step=60)
    for row in read + older:
        store.claim(f"reddit:{row['subreddit']}", row["id"][3:])
    never = page_rows(now, "jbnever", 5, 40 * 3600, sub="programmingjobs")
    listing = early + read + late + older + never
    with subreddits("programmingjobs", "forhire", "askreddit"), reddit_alerts() as alerts:
        source = reddit.RedditSource()
        source._swept_at = now - reddit.SWEEP_EVERY / 2
        mark = int(now - 600)
        reddit_store.cover(mark)
        feed = FakeFeed(listing)
        asyncio.run(source._sweep_jobs(feed, pipeline.sink))
        assert feed.after == [], "half an hour after the start, not before"

        source._jobs_at -= reddit.SWEEP_EVERY
        asyncio.run(source._sweep_jobs(feed, pipeline.sink))
        assert set(feed.asked[0]) == {"forhire", "programmingjobs"}, feed.asked
        assert feed.after == ["", "t3_jbread98"], "a day down, ten in a row, and it stops"
        assert taken() == ids_of(early + late), "what the merged listing never read"
        assert reddit_store.covered() == mark, "and no mark moves"
        assert 23 * 3600 < source._jobs_reach < 31 * 3600, source._jobs_reach
        after = ops()
        assert after["jobs_late"] - before.get("jobs_late", 0) == 2, \
            "the two approved late, and not the one that is merely early"
        assert after["jobs_pass"] - before.get("jobs_pass", 0) == 1
        assert after["pages"] - before.get("pages", 0) == 2
        narrow = next(line for line in source.vitals() if line.startswith("узкая лента"))
        assert "сабреддитов 2" in narrow and "нашла сегодня" in narrow, narrow
        assert "последний проход" in narrow and "прочитал на" in narrow, narrow
        assert any("forhire, hiring или jobs" in line for line in source.legend())

        asyncio.run(source._sweep_jobs(FakeFeed(listing), pipeline.sink))
        assert not drain(), "an hour until the next pass"

        # Failures cost the pass and nothing else, and the next poll tries again:
        # a page that fails, somebody else's listing, a listing that is empty or
        # ends a page in, short of the depth, with nothing to say it is the end.
        due = source._jobs_at = source._jobs_at - reddit.SWEEP_EVERY
        short = page_rows(now, "jbshort", 100, 60, sub="forhire")
        for row in short:
            store.claim("reddit:forhire", row["id"][3:])
        for outcome in (rss.RedditError("HTTP 503", kind="5xx", status=503),
                        page_rows(now, "jbalien", 5, 60, sub="askreddit") + listing,
                        [], short):
            asyncio.run(source._sweep_jobs(FakeFeed(outcome), pipeline.sink))
        assert source._jobs_at == due and ops()["jobs_fail"] - before.get("jobs_fail", 0) == 4
        assert not drain() and reddit_store.covered() == mark
        # A refusal will not clear in five minutes: it waits the hour.
        asyncio.run(source._sweep_jobs(FakeFeed(rss.RedditFatal("HTTP 403")), pipeline.sink))
        assert source._jobs_at >= now and ops()["jobs_fail"] - before.get("jobs_fail", 0) == 5
        assert not alerts, "a safety net raises no alert"

        # Never on the heels of the merged listing's own sweep.
        source._jobs_at, source._swept_at = due, time.time()
        feed = FakeFeed(listing)
        asyncio.run(source._sweep_jobs(feed, pipeline.sink))
        assert feed.after == [], "a quarter of an hour after the sweep, not before"

        with patched(reddit, "JOBS_DEPTH", 0):
            feed = FakeFeed(listing)
            asyncio.run(source._sweep_jobs(feed, pipeline.sink))
            assert feed.after == [] and not any(
                line.startswith("узкая лента") for line in source.vitals()), "0 is off"
            assert len(source.legend()) == 1
        with subreddits("askreddit"):
            source._swept_at = now - reddit.SWEEP_EVERY / 2
            feed = FakeFeed(listing)
            asyncio.run(source._sweep_jobs(feed, pipeline.sink))
            assert feed.after == [] and source._jobs_at > due, "no job subreddit, no pass"
            assert "узкая лента: нет сабреддитов" in "\n".join(source.vitals())

    with patched(reddit, "JOBS_DEPTH", reddit.MAX_AGE + 1):
        try:
            reddit.RedditSource().validate()
        except SystemExit as exc:
            assert "REDDIT_JOBS_DEPTH" in str(exc)
        else:
            raise AssertionError("a narrow feed deeper than REDDIT_MAX_AGE starts")

    # And run() makes the pass after every poll, which decides for itself.
    calls = []

    class Stop(Exception):
        pass

    class Api:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def poll(api, sink):
        calls.append("poll")

    async def jobs(api, sink):
        calls.append("jobs")
        raise Stop

    looped = reddit.RedditSource()
    looped._poll, looped._sweep_jobs = poll, jobs
    with patched(reddit, "Reddit", Api), subreddits("forhire"):
        # Bounded: without the pass, run() sleeps out its interval for ever.
        with contextlib.suppress(Stop, TimeoutError):
            asyncio.run(asyncio.wait_for(looped.run(pipeline.sink), 5))
    assert calls == ["poll", "jobs"], calls
