"""Reddit rounds: every subreddit read from its cursor, the posts Reddit hides
and the second look at them, and what is alerted when reading stops.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import time

from src.tgparser.core import notify, pipeline, registry, store
from src.tgparser.sources.reddit import adapter as reddit
from src.tgparser.sources.reddit import arctic
from src.tgparser.sources.reddit import store as reddit_store
from tests.helpers import FakeArchive, archived, drain, journalled, patched, subreddits


@contextlib.contextmanager
def reddit_alerts():
    alerts = []

    async def catch(text):
        alerts.append(text)
        return True

    with patched(notify, "alert", catch):
        yield alerts


def ops() -> dict:
    today = store.day()
    return dict(store.platform_stats(today, today).get("reddit", {}))


def grew(before: dict, key: str) -> int:
    return ops().get(key, 0) - before.get(key, 0)


def ids(posts) -> list[str]:
    return sorted(p.external_id for p in posts)


def test_reddit_reads_each_subreddit_from_where_it_left_off():
    """A cursor per subreddit: the first read starts where it was added, and
    every one after where the last got to, a LOOKBACK before it — the archive
    reads a post seconds after it is written, and not strictly in order."""
    now = time.time()
    added = int(now - 3600)
    archive = FakeArchive([
        archived("before1", "cura", added - 60),        # before /add
        archived("a1", "cura", now - 1800),
        archived("b1", "curb", now - 600),
    ])
    with subreddits("cura", "curb", at=added):
        source = reddit.RedditSource()
        before = ops()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert ids(drain()) == ["a1", "b1"], "written before /add is not an order of today"
        assert archive.asked == [("cura", added - 1), ("curb", added - 1)], \
            "a second early: the archive's `after` leaves that second out"
        cursors = reddit_store.cursors()
        assert set(cursors) == {"cura", "curb"} and all(now - 5 <= at <= now + 5
                                                       for at in cursors.values()), cursors
        assert grew(before, "fresh") == 2 and grew(before, "requests") == 3, ops()
        assert grew(before, "poll") == 1 and not grew(before, "poll_fail")

        archive.items.append(archived("a2", "cura", time.time()))
        archive.asked.clear()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert ids(drain()) == ["a2"], "the new one, and the old ones not again"
        assert archive.asked[0] == ("cura", cursors["cura"] - reddit.LOOKBACK)
        assert registry._state("reddit")["last_ok"] > 0, "a clean round is a heartbeat"


def test_reddit_never_reads_past_what_the_archive_has_read():
    """The archive's newest post is how far it has read Reddit. A cursor stops
    there, not at the clock: a post it reads later is still ahead of it. And a
    post it reads only after its subreddit was read past it — out of order —
    is found by the LOOKBACK and counted as `late`."""
    now = time.time()
    frontier = int(now - 1200)
    archive = FakeArchive([archived("f1", "frontsub", now - 1500)], frontier=frontier)
    with subreddits("frontsub", at=int(now - 7200)):
        source = reddit.RedditSource()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert reddit_store.cursors()["frontsub"] == frontier, "the archive's edge, not now"
        assert ids(drain()) == ["f1"]

        # Written before the cursor, read by the archive only now.
        archive.items.append(archived("f2", "frontsub", frontier - 120))
        archive.frontier = int(time.time())
        before = ops()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert ids(drain()) == ["f2"] and grew(before, "late") == 1, ops()
        assert reddit_store.cursors()["frontsub"] >= now - 5


def test_reddit_pages_through_a_busy_subreddit_and_the_posts_that_share_a_second():
    """A hundred posts a page, oldest first, and the next page from the second
    of the last one again: three posts written in that one second, one of
    them past the page, are all read. A subreddit days behind reads PAGES
    pages a round and goes on from there next round."""
    now = time.time()
    start = int(now - 20000)
    items = [archived(f"p{i:03d}", "busysub", start + 10 * i) for i in range(99)]
    items += [archived(f"t{i}", "busysub", start + 1000) for i in range(3)]
    items += [archived(f"q{i:03d}", "busysub", start + 1010 + 10 * i) for i in range(150)]
    archive = FakeArchive(items)
    with subreddits("busysub", at=start - 1):
        asyncio.run(reddit.RedditSource()._poll(archive, pipeline.sink))
        assert len({p.external_id for p in drain()}) == len(items), "every one, once"
        afters = [after for _, after in archive.asked]
        assert afters[1] == start + 999, "the second of the last post again, not past it"

    many = [archived(f"m{i:04d}", "hugesub", start + i) for i in range(reddit.PAGES * 100 + 50)]
    archive = FakeArchive(many)
    with subreddits("hugesub", at=start - 1), patched(reddit, "LOOKBACK", 0):
        source = reddit.RedditSource()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert len(archive.asked) == reddit.PAGES, "a round's share, and no more"
        cursor = reddit_store.cursors()["hugesub"]
        assert start + 900 < cursor < start + reddit.PAGES * 100, \
            "as far as the pages went, not the round's start"
        first = len(drain())
        asyncio.run(source._poll(archive, pipeline.sink))
        assert first + len(drain()) == len(many), "and the rest the round after"


def test_reddit_journals_what_reddit_hides_and_holds_it_for_a_second_look():
    """Removed, held by the spam filter, deleted: a title nobody can answer, so
    not an order — but journalled and counted once, however many rounds read
    it again, and looked up again later unless waiting changes nothing."""
    now = time.time()
    archive = FakeArchive([
        archived("h1", "hidesub", now - 300, removed="reddit"),
        archived("h2", "hidesub", now - 200, removed="deleted"),
        archived("ok1", "hidesub", now - 100),
    ])
    with subreddits("hidesub", at=int(now - 3600)):
        source = reddit.RedditSource()
        before = ops()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert ids(drain()) == ["ok1"]
        row = journalled("reddit:hidesub", "h1")
        assert (row["outcome"], row["reason"], row["note"]) == ("skipped", "removed", "reddit")
        assert row["post"]["text"] == "[Hiring] h1", "its title, which is all there is"
        held = {r["id"]: r for r in store.conn().execute("SELECT * FROM reddit_held")}
        assert held["h1"]["next_at"] == int(now - 300) + reddit.RECHECK_AFTER
        assert held["h2"]["next_at"] is None, "a post its author deleted is not coming back"
        assert grew(before, "removed") == 2

        asyncio.run(source._poll(archive, pipeline.sink))
        assert grew(before, "removed") == 2, "read again in the LOOKBACK, counted once"
        assert store.conn().execute(
            "SELECT 1 FROM seen WHERE source='reddit:hidesub' AND external_id='h1'"
        ).fetchone() is None, "and never claimed: a later approval must still get through"
    drain()


def test_reddit_delivers_a_hidden_post_once_a_moderator_approves_it():
    """The archive reads a post again 48h after it was written. A post that
    was hidden then and is shown now was approved in between: delivered then,
    late and not lost. One the archive has not read again yet is asked about
    again while it is young enough to be read as new; one it read again and
    still hides is done with; a lookup that failed is made next round."""
    now = time.time()
    old = int(now - reddit.RECHECK_AFTER - 600)
    # Written so long ago that eight more hours would take it past MAX_AGE.
    last = int(now - reddit.MAX_AGE + reddit.RECHECK_EVERY)
    with subreddits("approvesub", "gonesub", at=old - 3600):
        # Read up to now: what the round reads is the recheck alone.
        for sub in ("approvesub", "gonesub"):
            reddit_store.move(sub, int(now))
        hidden = archived("ap1", "approvesub", old, removed="reddit")
        pipeline.skipped(reddit.normalize(arctic.row(hidden), "approvesub"), "removed", "reddit")
        for post_id, sub in (("ap1", "approvesub"), ("st1", "approvesub"),
                             ("nf1", "approvesub"), ("gn1", "gonesub"), ("rr1", "approvesub")):
            reddit_store.hold(post_id, sub, old, "reddit", old + reddit.RECHECK_AFTER)
        reddit_store.hold("lt1", "approvesub", last, "moderator", int(now - 1))
        reddit_store.hold("ex1", "approvesub", int(now - reddit.MAX_AGE - 60), "reddit",
                          int(now - 60))
        archive = FakeArchive([
            archived("ap1", "approvesub", old, title="[Hiring] approved"),
            archived("st1", "approvesub", old, removed="moderator"),
            archived("lt1", "approvesub", last, removed="moderator"),
            archived("rr1", "approvesub", old, removed="moderator",
                     _meta={"retrieved_2nd_on": old + 48 * 3600}),
            archived("gn1", "gonesub", old),
        ], fail={"ids": [arctic.ArchiveError("HTTP 422", kind="busy", status=422)]})
        source = reddit.RedditSource()
        before = ops()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert not drain() and reddit_store.waiting() == 6, \
            "a lookup that failed leaves them due; one past REDDIT_MAX_AGE is forgotten"
        assert journalled("reddit:approvesub", "ap1")["outcome"] == "skipped"

        # /remove while a round was on: what it held is not delivered.
        store.conn().execute("DELETE FROM reddit_subs WHERE name = 'gonesub'")
        store.conn().commit()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert sorted(archive.looked_up[-1]) == ["ap1", "gn1", "lt1", "nf1", "rr1", "st1"]
        assert ids(drain()) == ["ap1"] and grew(before, "approved") == 1, ops()
        assert journalled("reddit:approvesub", "ap1")["outcome"] == "queued"
        held = {r["id"]: r["next_at"] for r in store.conn().execute(
            "SELECT id, next_at FROM reddit_held")}
        assert held["ap1"] is None and held["gn1"] is None, held
        assert held["st1"] >= now + reddit.RECHECK_EVERY - 5, "still hidden: again later"
        assert held["nf1"] >= now + reddit.RECHECK_EVERY - 5, "not in the archive: the same"
        assert held["lt1"] is None, "too old to be new by the next look: not again"
        assert held["rr1"] is None, "read a second time and still hidden: the last word"

        archive.looked_up.clear()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert archive.looked_up == [] and not drain(), "nothing due until then"

        # An id the archive cannot read would fail every lookup it is in.
        reddit_store.hold("BAD id", "approvesub", old, "reddit", int(now - 1))
        reddit_store.hold("ok2", "approvesub", old, "reddit", int(now - 1))
        archive.fail["ids"] = arctic.ArchiveFatal("HTTP 400: bad ids", status=400)
        asyncio.run(source._poll(archive, pipeline.sink))
        assert archive.looked_up[-1] == ["ok2"], archive.looked_up
        assert reddit_store.waiting() == 2, "refused as asked: neither is asked about again"


def test_reddit_keeps_a_cursor_where_a_read_failed():
    """A subreddit whose read fails keeps its cursor and is read from there at
    the next round; the others move on. A round that could not ask how far the
    archive has read reads nothing, and neither is a heartbeat."""
    now = time.time()
    busy = arctic.ArchiveError("HTTP 422: Timeout", kind="busy", status=422)
    archive = FakeArchive([archived("k1", "keepa", now - 60), archived("k2", "keepb", now - 60)],
                          fail={"keepb": [busy]})
    with subreddits("keepa", "keepb", at=int(now - 3600)):
        reddit_store.move("keepa", int(now - 900))
        reddit_store.move("keepb", int(now - 900))
        source = reddit.RedditSource()
        source._swept = now                         # rounds that look LOOKBACK back
        registry._state("reddit")["last_ok"] = 0.0
        before = ops()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert ids(drain()) == ["k1"]
        cursors = reddit_store.cursors()
        assert cursors["keepb"] == int(now - 900) and cursors["keepa"] > now - 5, cursors
        assert grew(before, "poll_fail") == 1 and registry._state("reddit")["last_ok"] == 0.0

        asyncio.run(source._poll(archive, pipeline.sink))
        assert ids(drain()) == ["k2"] and ("keepb", int(now - 900) - reddit.LOOKBACK) \
            in archive.asked, "from where it stopped"
        assert registry._state("reddit")["last_ok"] > 0

        archive.fail["newest"] = busy
        archive.asked.clear()
        before = ops()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert archive.asked == [] and grew(before, "poll_fail") == 1, \
            "without the archive's edge no cursor can be moved, so nothing is read"


def test_reddit_says_once_when_subreddits_go_unread_and_when_they_are_back():
    """An hour without a read is alerted once, with how long is left before
    what was missed is too old to read; a round that reads them all says so."""
    now = time.time()
    busy = arctic.ArchiveError("HTTP 503", kind="5xx", status=503)
    archive = FakeArchive([archived("s1", "stalea", now - 60)], fail={"newest": busy})
    with subreddits("stalea", "staleb", at=int(now - 10 * 86400)), reddit_alerts() as alerts:
        reddit_store.move("stalea", int(now - 2 * 3600))
        reddit_store.move("staleb", int(now - 600))
        source = reddit.RedditSource()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert len(alerts) == 1 and "не дочитывается" in alerts[0], alerts
        assert "1 из 2 - r/stalea" in alerts[0] and "staleb" not in alerts[0], alerts[0]
        assert "дочитается, если чтение наладится до" in alerts[0]
        assert any(line.startswith("⚠️ прочитано всё только до") for line in source.vitals())

        asyncio.run(source._poll(archive, pipeline.sink))
        assert len(alerts) == 1, "once, not every round"

        # Another one falls behind while the first still is: named on its own.
        reddit_store.move("staleb", int(now - 600))
        store.conn().execute("UPDATE reddit_cursor SET at = ? WHERE name = 'staleb'",
                             (int(now - 3 * 3600),))
        store.conn().commit()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert len(alerts) == 2 and "1 из 2 - r/staleb" in alerts[1], alerts[1:]
        assert "И ещё 1 - из прошлого сообщения" in alerts[1]

        # Unread past REDDIT_MAX_AGE: what it missed is being lost, said now.
        store.conn().execute("UPDATE reddit_cursor SET at = ? WHERE name = 'stalea'",
                             (int(now - reddit.MAX_AGE - 600),))
        store.conn().commit()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert len(alerts) == 3 and "посты теряются" in alerts[2] and "r/stalea" in alerts[2]
        asyncio.run(source._poll(archive, pipeline.sink))
        assert len(alerts) == 3, "once"

        del archive.fail["newest"]
        asyncio.run(source._poll(archive, pipeline.sink))
        assert "снова дочитан" in alerts[-1] and any("потеряна" in a for a in alerts[3:]), alerts
        assert ids(drain()) == ["s1"], "and what it missed is read"


def test_reddit_says_an_unread_subreddit_once_an_admin_can_be_told():
    """That subreddits go unread was said once and dropped when it reached
    no admin, Telegram down: the stretch in which what they missed can still
    be read went by with nobody told (R17-002). Kept, as every other alert
    of a source is, and told by a later round."""
    now = time.time()
    busy = arctic.ArchiveError("HTTP 503", kind="5xx", status=503)
    archive = FakeArchive([], fail={"newest": busy})
    alerts, up = [], [False]

    async def alert(text):
        alerts.append(text)
        return up[0]

    # No wait before the next try: notify.AGAIN's pace is test_bot's to check.
    with subreddits("mutea", at=int(now - 10 * 86400)), patched(notify, "alert", alert), \
            patched(notify, "AGAIN", (0,)):
        reddit_store.move("mutea", int(now - 2 * 3600))
        source = reddit.RedditSource()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert len(alerts) == 1 and "не дочитывается" in alerts[0], alerts
        up[0] = True
        asyncio.run(source._poll(archive, pipeline.sink))
        assert len(alerts) == 2 and alerts[1] == alerts[0], f"told by the next round: {alerts}"
        asyncio.run(source._poll(archive, pipeline.sink))
        assert len(alerts) == 2, "and once it got there, not again"


def test_reddit_says_what_is_too_old_to_read_any_more():
    """A subreddit unread for longer than REDDIT_MAX_AGE: what was written then
    is not read as new, and the admins are told which hours, every time — by
    the next round, when the one that read past it crashed before it could."""
    now = time.time()
    archive = FakeArchive([archived("o1", "oldsub", now - reddit.MAX_AGE - 3600),
                           archived("o2", "oldsub", now - 60)])
    with subreddits("oldsub", at=int(now - 10 * 86400)), reddit_alerts() as alerts:
        reddit_store.move("oldsub", int(now - reddit.MAX_AGE - 7200))
        before = ops()
        asyncio.run(reddit.RedditSource()._poll(archive, pipeline.sink))
        assert ids(drain()) == ["o2"]
        lost = [a for a in alerts if "потеряна" in a]
        assert len(lost) == 1 and "r/oldsub: с " in lost[0], alerts
        assert grew(before, "gap") == 1
        assert reddit_store.cursors()["oldsub"] > now - 5, "and it is read up to now"
        assert reddit_store.losses() == [], "told, and not again"

    archive = FakeArchive([archived("o3", "lostsub", now - 60), archived("x1", "crashsub", now)])

    async def sink(post):
        if post.source == "reddit:crashsub":
            raise RuntimeError("database is locked")
        return await pipeline.sink(post)

    with subreddits("lostsub", "crashsub", at=int(now - 10 * 86400)), \
            reddit_alerts() as alerts:
        reddit_store.move("lostsub", int(now - reddit.MAX_AGE - 7200))
        reddit_store.move("crashsub", int(now - 600))
        before = ops()
        try:
            asyncio.run(reddit.RedditSource()._poll(archive, sink))
        except* RuntimeError as group:
            assert "database is locked" in str(group.exceptions[0]), group
        else:
            raise AssertionError("the sink's error goes up to the supervisor")
        assert grew(before, "gap") == 1 and reddit_store.cursors()["lostsub"] > now - 5
        assert len(alerts) == 1 and "r/lostsub: с " in alerts[0], \
            "the cursor went past it, so it is told before the error goes up"
        drain()


def test_reddit_keeps_a_loss_until_the_admins_have_it():
    """The hours a subreddit lost are written down until an admin got the
    alert that names them: with Telegram down, the next round tells them."""
    now = time.time()
    archive = FakeArchive([archived("k1", "keptsub", now - 60)])

    async def down(text):
        return False

    def kept() -> list[str]:
        return [row["name"] for row in reddit_store.losses()]

    # No wait before the next try: notify.AGAIN's pace is test_bot's to check.
    with subreddits("keptsub", at=int(now - 10 * 86400)), patched(notify, "AGAIN", (0,)):
        reddit_store.move("keptsub", int(now - reddit.MAX_AGE - 7200))
        source = reddit.RedditSource()
        with patched(notify, "alert", down):
            asyncio.run(source._poll(archive, pipeline.sink))
        assert ids(drain()) == ["k1"]
        assert kept() == ["keptsub"], "nobody got it: still owed"
        with reddit_alerts() as alerts:
            asyncio.run(source._poll(archive, pipeline.sink))
            assert [a for a in alerts if "потеряна" in a and "r/keptsub: с " in a], alerts
        assert kept() == [], "told, and not again"

        # A restart forgets what the keeper held, never the store: the
        # source built anew tells it again.
        store.conn().execute("UPDATE reddit_cursor SET at = ? WHERE name = 'keptsub'",
                             (int(now - reddit.MAX_AGE - 7200),))
        store.conn().commit()
        with patched(notify, "alert", down):
            asyncio.run(source._poll(archive, pipeline.sink))
        assert kept() == ["keptsub"]
        with reddit_alerts() as alerts:
            asyncio.run(reddit.RedditSource()._poll(archive, pipeline.sink))
            assert [a for a in alerts if "потеряна" in a and "r/keptsub: с " in a], alerts
        assert kept() == [], "told by the new one"
        drain()


def test_reddit_starts_where_the_atom_reader_stopped():
    """Reddit's feed went away while the Atom reader was reading it; its mark
    is when it last read everything. A subreddit with no cursor yet starts
    there, so the days in between are read; one added since, from /add."""
    now = time.time()
    mark = int(now - 86400)
    archive = FakeArchive([archived("g1", "legacya", now - 40000)])
    with subreddits("legacya", at=int(now - 30 * 86400)):
        reddit_store.add("legacyb", int(now - 600))
        store.conn().execute("INSERT INTO reddit_read (id, at) VALUES (1, ?)", (mark,))
        store.conn().commit()
        source = reddit.RedditSource()
        source._swept = now
        assert source._oldest(reddit_store.subreddits()) == mark, "/status counts from it too"
        asyncio.run(source._poll(archive, pipeline.sink))
        assert dict(archive.asked) == {"legacya": mark - reddit.LOOKBACK,
                                       "legacyb": int(now - 600) - 1}, archive.asked
        assert ids(drain()) == ["g1"]


def test_reddit_reads_again_a_subreddit_whose_cursor_is_ahead_of_the_clock():
    """A cursor written by a clock that was ahead would make every post up to
    it look read. The subreddit is read again from its floor, and the cursor
    put back on the clock."""
    now = time.time()
    archive = FakeArchive([archived("c1", "clocksub", now - 3000)])
    with subreddits("clocksub", at=int(now - 7200)):
        reddit_store.move("clocksub", int(now + 86400))
        asyncio.run(reddit.RedditSource()._poll(archive, pipeline.sink))
        assert archive.asked == [("clocksub", int(now - 7200) - 1)]
        assert ids(drain()) == ["c1"]
        assert reddit_store.cursors()["clocksub"] <= now + 5


def test_reddit_files_nothing_under_a_subreddit_it_does_not_belong_to():
    now = time.time()
    archive = FakeArchive([archived("w1", "rightsub", now - 60)])

    async def posts(subreddit, after, limit=100):
        archive.requests += 1
        return [arctic.row(archived("w2", "othersub", now - 60))]

    archive.posts = posts
    with subreddits("rightsub", at=int(now - 3600)):
        before = ops()
        asyncio.run(reddit.RedditSource()._poll(archive, pipeline.sink))
        assert drain() == [] and grew(before, "foreign") == 1


def test_reddit_reads_hours_back_once_an_hour():
    """A post the archive adds hours after it was written — filling in its own
    outage — is behind every cursor by then. Once an hour, and at the first
    round after a start, every subreddit is read SWEEP_DEPTH back."""
    now = time.time()
    archive = FakeArchive([archived("w1", "sweepsub", now - 60)])
    with subreddits("sweepsub", at=int(now - 86400)):
        reddit_store.move("sweepsub", int(now - 300))
        source = reddit.RedditSource()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert archive.asked == [("sweepsub", int(now - 300) - reddit.SWEEP_DEPTH)]
        assert ids(drain()) == ["w1"]

        archive.items.append(archived("w0", "sweepsub", now - 3 * 3600))
        archive.asked.clear()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert archive.asked[0][1] > now - 2 * reddit.LOOKBACK and not drain(), \
            "between sweeps, a LOOKBACK"

        source._swept -= reddit.SWEEP_EVERY
        before = ops()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert ids(drain()) == ["w0"] and grew(before, "late") == 1, ops()


def test_reddit_reads_the_usual_way_a_subreddit_whose_long_read_is_turned_away():
    """The six-hour read is the heavy one, and the one a loaded archive answers
    422. Its subreddit is read a LOOKBACK back in the same round, so it is not
    left unread; the hour's sweep is done for the others all the same; and the
    long read is asked for again at every round until it is answered."""
    now = time.time()
    at = int(now - 300)
    busy = arctic.ArchiveError("HTTP 422: Timeout", kind="busy", status=422)
    archive = FakeArchive([archived("d1", "deepa", now - 60), archived("d2", "deepb", now - 60)],
                          fail={"deepb": [busy]})
    with subreddits("deepa", "deepb", at=int(now - 86400)):
        reddit_store.move("deepa", at)
        reddit_store.move("deepb", at)
        source = reddit.RedditSource()
        registry._state("reddit")["last_ok"] = 0.0
        before = ops()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert sorted(archive.asked) == [("deepa", at - reddit.SWEEP_DEPTH),
                                         ("deepb", at - reddit.SWEEP_DEPTH),
                                         ("deepb", at - reddit.LOOKBACK)], archive.asked
        assert ids(drain()) == ["d1", "d2"], "read in the same round, the usual way"
        assert not grew(before, "poll_fail") and registry._state("reddit")["last_ok"] > 0, \
            "every subreddit was read to the present"

        # Written three hours ago and in the archive only now: behind every
        # cursor, and found by the long read alone.
        archive.items += [archived("d0", "deepb", now - 3 * 3600),
                          archived("d9", "deepa", now - 3 * 3600)]
        archive.asked.clear()
        before = ops()
        asyncio.run(source._poll(archive, pipeline.sink))
        asked = dict(archive.asked)
        assert len(archive.asked) == 2 and asked["deepa"] > now - 2 * reddit.LOOKBACK, \
            "the sweep is not started over for everybody"
        assert asked["deepb"] <= now + 5 - reddit.SWEEP_DEPTH, "the one still owed it"
        assert ids(drain()) == ["d0"] and grew(before, "late") == 1, ops()

        archive.asked.clear()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert all(after > now - 2 * reddit.LOOKBACK for _, after in archive.asked), \
            f"owed to nobody now: {archive.asked}"

        # A failure that is no 422 gets no second question in the same round,
        # and the long read stays owed.
        source._swept -= reddit.SWEEP_EVERY
        archive.fail["deepb"] = [arctic.ArchiveError("HTTP 503", kind="5xx", status=503)]
        archive.asked.clear()
        before = ops()
        asyncio.run(source._poll(archive, pipeline.sink))
        assert [sub for sub, _ in archive.asked].count("deepb") == 1 \
            and grew(before, "poll_fail") == 1, archive.asked
        archive.asked.clear()
        asyncio.run(source._poll(archive, pipeline.sink))
        asked = dict(archive.asked)
        assert asked["deepb"] <= now + 5 - reddit.SWEEP_DEPTH \
            and asked["deepa"] > now - 2 * reddit.LOOKBACK, archive.asked
        assert ids(drain()) == ["d9"], "found by the hour's sweep before the 503"
