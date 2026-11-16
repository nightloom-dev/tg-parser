"""The Reddit reader: the feed, its rate limits, and subreddits managed from the bot.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import html
import time
from collections import Counter

from src.tgparser.core import dedup, pipeline, registry, store
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.reddit import adapter as reddit
from src.tgparser.sources.reddit import rss
from src.tgparser.sources.reddit import store as reddit_store
from tests.helpers import FEED, FakeFeed, drain, iso, subreddits


def recent(rows: list[dict], age: int = 60) -> list[dict]:
    """Feed rows re-dated to `age` seconds ago. The fixture's own dates fall
    behind the clock, and a poll skips anything older than REDDIT_MAX_AGE."""
    return [dict(row, created_utc=iso(time.time() - age)) for row in rows]


def test_reddit_reads_an_entry_the_way_reddit_writes_one():
    rows = rss.parse(FEED)
    assert len(rows) == 2, "every entry in the feed, and nothing but the entries"

    p = reddit.normalize(rows[0])
    assert p.source == "reddit:forhire" and p.platform == "reddit"
    assert p.external_id == "1abc2de", "the t3_ kind prefix is not part of the id"
    assert p.text.startswith("[Hiring] Django dev"), "on r/forhire the title carries the tag"
    assert "admin panel" in p.text, "and the body carries the task"
    assert "Need a REST API & a small admin panel" in p.text, \
        "the feed escapes the client's own & a second time; both passes have to come off"
    assert "<p>" not in p.text and "&lt;" not in p.text, "the html is markup, not text"
    assert "USD.\nDM me." in p.text, "a <br> is a line, not a word boundary that vanishes"
    assert p.author == "u/someclient", "the feed spells it /u/someclient"
    assert p.created_at == 1789806600, "published — when the post was written"
    assert p.created_at != 1789808400, "not updated, which moves when it is edited"
    assert p.url == "https://www.reddit.com/r/forhire/comments/1abc2de/hiring_django_dev/"
    assert p.context == (), "a submission has no preceding chatter"
    assert p.raw is rows[0], "the entry is kept whole for debugging"


def test_reddit_splits_a_multireddit_across_sources():
    """One request covers every subreddit, so the source has to come from the
    entry. Taking it from the list asked for would file r/slavelabour's posts
    under r/forhire and make the per-feed statistics meaningless."""
    posts = [reddit.normalize(row, "forhire") for row in rss.parse(FEED)]
    assert [p.source for p in posts] == ["reddit:forhire", "reddit:slavelabour"]

    with subreddits("forhire", "slavelabour"):
        assert reddit.RedditSource().titles() == {
            "reddit:forhire": "r/forhire", "reddit:slavelabour": "r/slavelabour",
        }, "both feeds are named in the reports, not the multireddit as one thing"
        assert len(reddit.RedditSource().describe()) == 2


def test_reddit_feeds_the_same_queue_as_telegram():
    """The interface check: a Reddit poll lands in the one queue, deduped by
    the core, with repeats already gone."""
    rows = recent(rss.parse(FEED))
    source = reddit.RedditSource()

    async def go():
        await source._poll(FakeFeed([*rows, dict(rows[0])]), pipeline.sink)
        return drain()

    with subreddits("forhire", "slavelabour"):
        drained = asyncio.run(go())
        assert [(p.source, p.external_id) for p in drained] == [
            ("reddit:forhire", "1abc2de"), ("reddit:slavelabour", "zz9top"),
        ], "the repeated entry is claimed only once"

        # Throttling is the one failure that is certain to happen. It costs one
        # interval, not the adapter.
        asyncio.run(source._poll(FakeFeed(rss.RedditError("HTTP 429: slow down")), pipeline.sink))

        # A subreddit that is gone is not something the next interval will fix, so
        # it goes up to the supervisor instead of being asked for every five minutes.
        try:
            asyncio.run(source._poll(FakeFeed(rss.RedditFatal("HTTP 404")), pipeline.sink))
        except rss.RedditFatal:
            pass
        else:
            raise AssertionError("a fatal Reddit error must reach the supervisor")


def test_reddit_skips_what_is_not_an_order_post():
    assert reddit.normalize({"dataType": "comment", "id": "c1", "body": "good luck"}) is None, \
        "a comment is an answer to an order, not one"
    assert reddit.normalize({"dataType": "post", "id": "p1", "title": "", "body": ""}) is None, \
        "an empty post is dropped exactly as an empty Telegram message is"
    assert reddit.normalize({"dataType": "post", "title": "x", "body": "y"}) is None, \
        "an entry with no id at all cannot be claimed, so it is not delivered"

    # An entry whose id is only in its link, and one whose link is relative.
    from_url = reddit.normalize({
        "title": "[Hiring] Rust", "body": "x",
        "url": "https://www.reddit.com/r/forhire/comments/zz9top/hiring_rust/",
    })
    assert from_url.external_id == "zz9top", "the id is recovered from the permalink"
    assert from_url.source == "reddit:forhire", "and so is the subreddit"
    relative = reddit.normalize({
        "title": "[Hiring] Go", "body": "x", "permalink": "/r/forhire/comments/ab12cd/x/",
    })
    assert relative.url == "https://www.reddit.com/r/forhire/comments/ab12cd/x/"


def test_reddit_links_to_the_thread_not_to_the_client_s_site():
    """On a link submission the outbound target ends up in `url` and the thread
    in `permalink`. The thread is the one the operator can answer in, and the
    one `orders.links` compares for identity."""
    p = reddit.normalize({
        "dataType": "post", "id": "lk99", "title": "[Hiring] Shopify work",
        "body": "details on our site",
        "url": "https://example.com/careers",
        "permalink": "/r/forhire/comments/lk99/hiring_shopify_work/",
        "subreddit": "forhire",
    })
    assert p.url == "https://www.reddit.com/r/forhire/comments/lk99/hiring_shopify_work/"


def test_reddit_keeps_rows_whose_kind_it_does_not_recognise():
    """An allow-list of type labels silently dropped every row the moment the
    transport changed, and a stored `raw` from an older run is replayed here."""
    assert reddit.normalize(
        {"dataType": "t3", "id": "x1", "title": "[Hiring] Go", "body": "y"}, "forhire"
    ), "an unfamiliar label for a post is not a reason to throw it away"
    assert reddit.normalize(
        {"type": "reddit-post", "id": "x2", "title": "[Hiring]", "body": "y"}, "forhire"
    )
    assert reddit.normalize({"id": "x4", "title": "[Hiring]", "body": "y"}) is None, \
        "nor is `reddit:` with no subreddit behind it a feed anybody could name"
    # Comments and profiles are still refused, whatever they are spelled like.
    for kind in ("comment", "reddit-comment", "user", "community"):
        row = {"dataType": kind, "id": "x3", "title": "t", "body": "b"}
        assert reddit.normalize(row) is None, kind


def test_reddit_asks_for_one_listing_within_reddit_s_own_ceiling():
    """100 entries is 44.9h of the two busiest job subreddits and ~9h of ten of
    them — deep enough that a five-minute poll never reaches the end of one."""
    api = rss.Reddit(("forhire", "slavelabour"), user_agent="ua", limit=500)
    assert api.url == "https://www.reddit.com/r/forhire+slavelabour/new.rss", \
        "several subreddits are one request, not one each"
    api.subreddits = ("forhire", "slavelabour", "jobbit")
    assert api.url.endswith("/r/forhire+slavelabour+jobbit/new.rss"), \
        "and the list can change under a session that is already open"
    assert api._params["limit"] == str(rss.MAX_LIMIT), "100 is all Reddit serves"
    assert reddit.USER_AGENT, "Reddit throttles a caller with no User-Agent hardest"

    saved = reddit.LIMIT
    reddit.LIMIT = 500
    try:
        reddit.RedditSource().validate()
    except SystemExit:
        pass
    else:
        raise AssertionError("a limit Reddit will not serve is refused, not clamped in silence")
    finally:
        reddit.LIMIT = saved

    # What an .env written for the one-request poll may still say: a small page
    # only costs requests, a poll a minute leaves /add no turn. Read as the least
    # that works, with a word in the log — never a bot that will not start.
    warned = []
    saved = reddit._LIMIT_SET, reddit._INTERVAL_SET, reddit.log.warning
    reddit._LIMIT_SET, reddit._INTERVAL_SET = 20, 60.0
    reddit.log.warning = lambda msg, *a: warned.append(msg % a)
    try:
        reddit.RedditSource().validate()
    finally:
        reddit._LIMIT_SET, reddit._INTERVAL_SET, reddit.log.warning = saved
    assert any("REDDIT_LIMIT=20" in w for w in warned), warned
    assert any("REDDIT_INTERVAL=60" in w for w in warned), warned
    assert reddit.LIMIT >= reddit.MIN_LIMIT and reddit.INTERVAL >= 150


def test_reddit_tells_a_wait_from_a_dead_end():
    class Resp:
        def __init__(self, status, headers=None):
            self.status, self.headers = status, headers or {}

    rss.Reddit._raise_for_status(Resp(200), "")  # a good response raises nothing

    for status in (408, 429, 500, 503):
        try:
            rss.Reddit._raise_for_status(Resp(status), "busy")
        except rss.RedditFatal as exc:
            raise AssertionError(f"HTTP {status} is worth retrying") from exc
        except rss.RedditError:
            pass
        else:
            raise AssertionError(f"HTTP {status} must not pass as success")

    for status in (400, 401, 403, 404):
        try:
            rss.Reddit._raise_for_status(Resp(status), "nope")
        except rss.RedditFatal:
            pass
        else:
            raise AssertionError(f"HTTP {status} must not be retried")

    try:
        rss.Reddit._raise_for_status(Resp(429, {"Retry-After": "12"}), "slow down")
    except rss.RedditError as exc:
        assert exc.retry_after == 12.0, "Reddit knows its own throttle better than our backoff"

    try:
        rss.Reddit._raise_for_status(Resp(429, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), "")
    except rss.RedditError as exc:
        assert getattr(exc, "retry_after", None) is None, \
            "a date is not a count of seconds, and must fall back to our backoff"


def test_reddit_retries_a_wait_and_stops_at_a_dead_end():
    api = rss.Reddit(("forhire",), user_agent="ua", retries=2)
    attempts = []

    async def flaky(after=""):
        attempts.append(1)
        if len(attempts) < 3:
            raise rss.RedditError("HTTP 429")
        return FEED

    api._attempt = flaky
    base, rss.RETRY_BASE = rss.RETRY_BASE, 0.001
    try:
        assert [row["id"] for row in asyncio.run(api.entries())] == ["t3_1abc2de", "t3_zz9top"]
        assert len(attempts) == 3, "a throttled listing is asked for again, not given up on"

        fatal = []

        async def dead(after=""):
            fatal.append(1)
            raise rss.RedditFatal("HTTP 404")

        api._attempt = dead
        try:
            asyncio.run(api.entries())
        except rss.RedditFatal:
            pass
        else:
            raise AssertionError("a fatal error must not be swallowed")
        assert fatal == [1], "a subreddit that is gone is asked about once, not three times"

        always = []

        async def down(after=""):
            always.append(1)
            raise rss.RedditError("HTTP 503")

        api._attempt = down
        try:
            asyncio.run(api.entries())
        except rss.RedditFatal as exc:
            raise AssertionError("an outage is not a configuration error") from exc
        except rss.RedditError:
            pass
        assert len(always) == 3, "the first try plus rss.RETRIES"
    finally:
        rss.RETRY_BASE = base


def test_reddit_retries_a_body_that_is_not_a_feed():
    """Reddit answers 200 with a page of its own when it would rather not serve
    the listing. A block page that happens to be well-formed used to read as a
    subreddit with nothing new in it — quietly, and for ever."""
    for body in ("<html><body>whoa there, pardner</body></html>", "<!doctype html><p>nope"):
        try:
            rss.parse(body)
        except rss.RedditFatal as exc:
            raise AssertionError("a bad body is the same request again, not a dead end") from exc
        except rss.RedditError:
            pass
        else:
            raise AssertionError(f"{body[:20]!r} is not an empty feed")

    empty = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>newest submissions</title></feed>"""
    assert rss.parse(empty) == [], "a subreddit with nothing new in it is not an error"


def test_reddit_keeps_the_budget_a_client_typed_as_less_than():
    """`<` and `>` reach the feed escaped, and taking the entities off before
    the tags makes them indistinguishable from markup: the tag pattern then ate
    "<$500, need >" whole and delivered a shorter post that read as normal."""
    body = rss.plain('<div class="md"><p>Budget &lt;$500, need &gt;2 yrs, R&amp;D.</p></div>')
    assert body == "Budget <$500, need >2 yrs, R&D.", body


def test_reddit_cuts_its_own_signature_off_a_post():
    """Reddit closes every entry with who posted it and to which subreddit. A
    post a client puts up in several subreddits differs only in that line, so
    with it in the text the hash that folds a verbatim repost before stage 2
    never matched: each copy was billed again and sent as a card of its own."""
    def entry(sub: str, post_id: str, user: str, body: str) -> str:
        thread = f"https://www.reddit.com/r/{sub}/comments/{post_id}/telegram_bot/"
        content = (
            f'{body} &#32; submitted by &#32; <a href="https://www.reddit.com/user/{user}">'
            f' /u/{user} </a> &#32; to &#32; <a href="https://www.reddit.com/r/{sub}/">'
            f' r/{sub} </a> <br/> <span><a href="{thread}">[link]</a></span> &#32;'
            f' <span><a href="{thread}">[comments]</a></span>')
        return (f'<entry><author><name>/u/{user}</name></author>'
                f'<category term="{sub}" label="r/{sub}"/>'
                f'<content type="html">{html.escape(content)}</content>'
                f'<id>t3_{post_id}</id><link href="{thread}"/>'
                f'<published>2026-09-19T08:30:00+00:00</published>'
                f'<title>[Hiring] Telegram bot with payments</title></entry>')

    body = ('<!-- SC_OFF --><div class="md"><p>Need a Telegram bot with payments.'
            ' Budget $300.</p></div><!-- SC_ON -->')
    feed = ('<feed xmlns="http://www.w3.org/2005/Atom">'
            + entry("forhire", "1sig001", "someclient", body)
            + entry("slavelabour", "1sig002", "reposter", body)
            + entry("forhire", "1sig003", "linker", "")
            + "</feed>")
    first, copy, link_only = (reddit.normalize(row) for row in rss.parse(feed))
    assert first.text.endswith("Budget $300."), first.text
    assert "submitted by" not in first.text and "[comments]" not in copy.text
    assert first.author == "u/someclient", "who posted it is kept where it belongs"
    assert first.source != copy.source
    assert dedup.fingerprint(first.text) == dedup.fingerprint(copy.text), \
        "the same post in another subreddit is the same message, and hashes as one"
    assert link_only.text == "[Hiring] Telegram bot with payments", \
        "a post with no body of its own is its title"

    quoted = "I was submitted by /u/x to r/y once.\nStill need a bot."
    assert rss.unsigned(quoted) == quoted, "only the closing line is Reddit's"
    assert rss.unsigned("Need a bot.\n\nsubmitted by    /u/[deleted]\n[link]   [comments]") \
        == "Need a bot.", "a deleted account, and a feed of one subreddit with no `to r/…`"


def test_reddit_takes_the_thread_link_not_a_media_one():
    """A post with video carries its manifest as a second <link>, and the
    operator can answer in a thread but not in a DASH manifest."""
    feed = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry>
  <link rel="enclosure" href="https://v.redd.it/abc123/DASH.mpd" type="application/dash+xml"/>
  <link href="https://www.reddit.com/r/forhire/comments/vid01/hiring_video_editor/"/>
  <id>t3_vid01</id>
  <title>[Hiring] Video editor</title>
  <content type="html">&lt;div class="md"&gt;&lt;p&gt;Edit this, 10 min.&lt;/p&gt;&lt;/div&gt;</content>
  <category term="forhire" label="r/forhire"/>
  <published>2026-09-19T08:30:00+00:00</published>
  <author><name>/u/vidclient</name></author>
</entry>
</feed>"""
    p = reddit.normalize(rss.parse(feed)[0])
    assert p.url == "https://www.reddit.com/r/forhire/comments/vid01/hiring_video_editor/"


def test_reddit_files_one_subreddit_under_one_key_whatever_the_capitals():
    """The feed spells a subreddit the way its owner capitalised it and the
    configuration spells it however it was typed. Two spellings would be two
    claim keys for one post, and a /list entry /stats never files under."""
    for typed in ("r/ProgrammingBuddies", "/r/ProgrammingBuddies/", "reddit:ProgrammingBuddies",
                  "https://old.reddit.com/r/ProgrammingBuddies/comments/x/"):
        assert reddit._subreddit_name(typed) == "programmingbuddies", typed
    p = reddit.normalize({
        "id": "t3_cs01", "title": "[Hiring] Go", "body": "x",
        "subreddit": "ProgrammingBuddies",
        "permalink": "/r/ProgrammingBuddies/comments/cs01/x/",
    })
    assert p.source == "reddit:programmingbuddies"
    from_link = reddit.normalize({
        "id": "t3_cs02", "title": "[Hiring] Go", "body": "x",
        "permalink": "/r/ProgrammingBuddies/comments/cs02/x/",
    })
    assert from_link.source == "reddit:programmingbuddies", "and the same from the link alone"


def test_reddit_waits_as_long_as_reddit_asks():
    """Retry-After has to beat our own backoff — it knows about the throttle
    and the backoff does not — and without one the wait has to grow."""
    class Clock:
        def __init__(self):
            self.waits = []

        async def sleep(self, seconds):
            self.waits.append(seconds)

    def waits_for(exc):
        api = rss.Reddit(("forhire",), user_agent="ua", retries=3)

        async def down(after=""):
            raise exc

        api._attempt = down
        clock = Clock()
        # rss reaches for asyncio only to sleep, so this is the whole clock.
        saved, rss.asyncio = rss.asyncio, clock
        try:
            asyncio.run(api.entries())
        except rss.RedditError:
            pass
        finally:
            rss.asyncio = saved
        return clock.waits

    throttled = rss.RedditError("HTTP 429")
    throttled.retry_after = 12.0
    assert waits_for(throttled) == [12.0, 12.0, 12.0], "Reddit's own number, every attempt"
    assert waits_for(rss.RedditError("HTTP 503")) == [
        rss.RETRY_BASE, rss.RETRY_BASE * 2, rss.RETRY_BASE * 4,
    ], "and without one, a wait that grows instead of a hammer"


def test_reddit_takes_its_wait_from_the_rate_limit_when_there_is_no_retry_after():
    """The anonymous budget production landed in answers `x-ratelimit-used: 1`,
    `x-ratelimit-remaining: 0.0`, `x-ratelimit-reset: 22` — and no Retry-After
    at all. Without reading the reset, every retry fell inside the window
    Reddit was still counting, and the throttle turned into the anti-bot wall."""
    class Resp:
        def __init__(self, status, headers=None):
            self.status, self.headers = status, headers or {}

    def wait_for(headers):
        try:
            rss.Reddit._raise_for_status(Resp(429, headers), "slow down")
        except rss.RedditError as exc:
            return getattr(exc, "retry_after", None)
        raise AssertionError("HTTP 429 must not pass as success")

    assert wait_for({"x-ratelimit-reset": "22"}) == 22.0, \
        "Reddit says how long its own window has left, and 22s is longer than our backoff"
    assert wait_for({"Retry-After": "7", "x-ratelimit-reset": "22"}) == 7.0, \
        "Retry-After still wins: it is about this request, the reset is about the window"
    assert wait_for(
        {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT", "x-ratelimit-reset": "22"}
    ) == 22.0, "a date is not a count of seconds, and the reset beside it is"
    assert wait_for({"x-ratelimit-reset": "-3"}) == 0.0, \
        "clamped at both ends, or a bad header turns the backoff into a spin"
    assert wait_for({"x-ratelimit-reset": "99999"}) == 99999.0, \
        "not clamped down to RETRY_MAX: a wait we cannot honour stops the retries"
    assert wait_for({"x-ratelimit-reset": "soon"}) is None, \
        "and nonsense falls back to our own backoff"
    assert rss.RETRY_BASE >= 22.0, \
        "the backoff has to outlast the throttle window even when Reddit names neither"


def test_reddit_does_not_knock_inside_a_window_reddit_named():
    """A Retry-After longer than RETRY_MAX used to be clamped down to it and
    retried anyway — a request inside the window Reddit had just asked us to sit
    out, which is the escalation from 429 to the anti-bot 403 all over again.
    The adapter's interval is what covers a wait that long."""
    slept, calls = [], []

    class Resp:
        status, headers = 429, {"Retry-After": "600"}

        async def text(self):
            return "slow down"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Session:
        def get(self, url, params=None, **kw):
            calls.append(url)
            return Resp()

    async def go():
        api = rss.Reddit(["forhire"], user_agent="ua")
        api._session = Session()
        try:
            await api.entries()
        except rss.RedditError as exc:
            return str(exc)
        raise AssertionError("HTTP 429 must not pass as success")

    saved = asyncio.sleep

    async def no_sleep(seconds, *a, **kw):
        slept.append(seconds)
        await saved(0)

    asyncio.sleep = no_sleep
    try:
        message = asyncio.run(go())
    finally:
        asyncio.sleep = saved

    assert len(calls) == 1, f"one attempt, not a retry inside the ban: {calls}"
    assert slept == [], f"and not a single backoff pretending 600s fits in 120: {slept}"
    assert "1 attempts" in message, f"the log says what was actually tried: {message}"


def test_reddit_tells_the_anti_bot_wall_from_a_subreddit_that_is_gone():
    """Both are 403. The wall is Reddit's own HTML page and clears the way a
    throttle does; a private, banned or misspelled subreddit refuses in JSON.
    Retrying every 403 would hide a misspelled subreddit for ever."""
    class Resp:
        def __init__(self, status, headers=None):
            self.status, self.headers = status, headers or {}

    for body in (
        "<!doctype html><html><body class=theme-beta><h1>whoa there</h1></body></html>",
        "<body class=theme-beta>blocked",
        "  \n<html><head>",
    ):
        try:
            rss.Reddit._raise_for_status(Resp(403), body)
        except rss.RedditFatal as exc:
            raise AssertionError("the anti-bot page is a wait, not a dead end") from exc
        except rss.RedditError:
            pass
        else:
            raise AssertionError("HTTP 403 must not pass as success")

    for body in ('{"reason": "private", "error": 403}', "Forbidden", ""):
        try:
            rss.Reddit._raise_for_status(Resp(403), body)
        except rss.RedditFatal:
            pass
        else:
            raise AssertionError(f"{body[:20]!r} is a dead end, not something to retry for ever")


def test_reddit_keeps_its_interval_across_a_restart():
    """A fatal reaches the supervisor on purpose, and the supervisor restarts
    the source in five seconds. run() polled before its first sleep, so the
    pair of them asked Reddit the same refused question every five seconds and
    REDDIT_INTERVAL never arrived once."""
    polls = []

    class Api:
        url = "https://www.reddit.com/r/forhire/new.rss"

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def entries(self, after=""):
            polls.append(asyncio.get_running_loop().time())
            raise rss.RedditFatal("HTTP 404")

    async def one_run(source):
        # Exactly what supervise() sees, minus the logging.
        with contextlib.suppress(rss.RedditFatal):
            await source.run(None)

    async def go():
        source = reddit.RedditSource()
        started = asyncio.get_running_loop().time()
        await one_run(source)
        assert polls[0] - started < reddit.INTERVAL, \
            "a cold start reads the feed at once, not one interval from now"
        await asyncio.sleep(0.01)  # the supervisor's restart delay, shortened
        await one_run(source)

    saved_api, saved_interval = reddit.Reddit, reddit.INTERVAL
    reddit.Reddit, reddit.INTERVAL = Api, 0.2
    try:
        with subreddits("forhire"):
            asyncio.run(go())
    finally:
        reddit.Reddit, reddit.INTERVAL = saved_api, saved_interval

    assert len(polls) == 2, polls
    assert polls[1] - polls[0] >= 0.2, \
        f"a restart after a fatal must not poll again inside the interval: {polls[1] - polls[0]:.3f}s"


def test_reddit_says_when_a_subreddit_never_shows_up():
    """The one silent failure left now that there is no second transport: a
    member of a multireddit that went private or got banned after it was added
    contributes nothing while the others keep `%d new of %d fetched` looking
    perfectly healthy."""
    warnings = []
    saved_warn = reddit.log.warning
    reddit.log.warning = lambda msg, *args: warnings.append(msg % args)
    try:
        with subreddits("forhire", "typosub"):
            source = reddit.RedditSource()
            asyncio.run(source._poll(FakeFeed(recent(rss.parse(FEED))), pipeline.sink))
            assert not source._checked and not any("typosub" in w for w in warnings), \
                "one page is half an hour of two hundred subreddits: too soon to say"
            source._since -= reddit.MISSING_AFTER
            asyncio.run(source._poll(FakeFeed(recent(rss.parse(FEED))), pipeline.sink))
            assert any("typosub" in line for line in warnings), warnings
            assert not any("forhire" in line for line in warnings), warnings
            assert source._checked, "asked once, a day in"

            warnings.clear()
            asyncio.run(source._poll(FakeFeed(recent(rss.parse(FEED))), pipeline.sink))
            assert not warnings, "and not again every five minutes, which nobody reads"
    finally:
        reddit.log.warning = saved_warn
        drain()


class Probe:
    """rss.Reddit as the /add check sees it: one listing, or one refusal — or,
    as a tuple, one of those per check in turn."""

    outcome: object = []
    made: list = []

    def __init__(self, subreddits=(), **kw):
        Probe.made.append((tuple(subreddits), kw))
        self.errors = Counter()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def entries(self, after=""):
        Probe.made[-1] = Probe.made[-1] + (asyncio.get_running_loop().time(),)
        outcome = Probe.outcome
        if isinstance(outcome, tuple):
            outcome, Probe.outcome = outcome[0], outcome[1:]
        if isinstance(outcome, Exception):
            self.errors[outcome.kind] += 1
            raise outcome
        return outcome


def requested(made: list) -> list:
    """The probes that actually went out — entries() stamps its time on them."""
    return [probe for probe in made if len(probe) > 2]


@contextlib.contextmanager
def probing(outcome):
    saved = reddit.Reddit
    reddit.Reddit, Probe.outcome, Probe.made = Probe, outcome, []
    try:
        yield Probe.made
    finally:
        reddit.Reddit = saved


def test_subreddits_are_managed_from_the_bot_and_need_no_restart():
    """The list lives in the database, not in .env: /add and /remove change
    what the very next poll asks for, and a restart changes nothing."""
    source = reddit.RedditSource()
    newest = dict(rss.parse(FEED)[0], created_utc=iso(time.time() - 7200))
    with subreddits(), probing([newest]) as made:
        answer = asyncio.run(source.add("r/Forhire"))
        assert answer.startswith("Добавлен r/forhire"), answer
        assert "Django dev" in answer and "2ч назад" in answer, \
            "the check already fetched the newest post, so the answer names it"
        assert made[0][0] == ("forhire",)
        assert made[0][1]["follow_redirects"] is False and made[0][1]["retries"] == 0, \
            "one request, no retries, and a redirect to the search page is an answer"
        assert set(reddit_store.subreddits()) == {"forhire"}

        again = asyncio.run(source.add("https://www.reddit.com/r/forhire/"))
        assert "уже в списке" in again and len(made) == 1, "and asked Reddit nothing"
        for bad in ("r/_nope", "r/a", "r/" + "x" * 22, "r/кириллица"):
            assert "не имя сабреддита" in asyncio.run(source.add(bad)), bad
        assert len(made) == 1, "a name Reddit cannot have is refused without asking it"

        feed = FakeFeed([])
        asyncio.run(source._poll(feed, pipeline.sink))
        asyncio.run(source.add("r/slavelabour"))
        asyncio.run(source._poll(feed, pipeline.sink))
        assert feed.asked == [("forhire",), ("forhire", "slavelabour")], \
            "each poll asks for the list as it is now"
        assert reddit.RedditSource().titles() == {
            "reddit:forhire": "r/forhire", "reddit:slavelabour": "r/slavelabour",
        }, "a fresh source object — a restart — reads the same list"

        assert asyncio.run(source.drop("reddit:forhire")).startswith("Удалён r/forhire"), \
            "the key /list prints is enough to remove it"
        asyncio.run(source._poll(feed, pipeline.sink))
        assert feed.asked[-1] == ("slavelabour",)

        last = asyncio.run(source.drop("r/slavelabour"))
        assert "не осталось" in last, last
        asyncio.run(source._poll(feed, pipeline.sink))
        assert len(feed.asked) == 3, "an empty list is not a request to Reddit"
        assert "нет в списке" in asyncio.run(source.drop("r/slavelabour"))
        assert any("/add r/" in line for line in source.vitals()), "/status says how to start"


def redirected(to: str) -> rss.RedditFatal:
    exc = rss.RedditFatal(f"HTTP 302: redirected to {to}", kind="redirect", status=302)
    exc.location = to
    return exc


def test_reddit_add_refuses_what_it_cannot_read():
    """A subreddit that is not there, private or banned is refused with the
    reason, and so is one Reddit would not answer about — the admin asked for
    a checked list, not a hopeful one."""
    source = reddit.RedditSource()
    cases = (
        (rss.RedditFatal('HTTP 404: {"reason": "banned", "error": 404}', status=404), "забанен"),
        (rss.RedditFatal('HTTP 403: {"reason": "private", "error": 403}', status=403),
         "приватный"),
        (rss.RedditFatal("HTTP 404: Not Found", status=404), "такого сабреддита нет"),
        (redirected("https://www.reddit.com/subreddits/search?q=somesub"),
         "такого сабреддита нет"),
        (redirected("https://www.reddit.com/over18?dest=https%3A%2F%2Fwww.reddit.com%2Fr%2Fx"),
         "другую страницу"),
        (rss.RedditError("HTTP 429: slow down", kind="429", status=429), "Не удалось проверить"),
        (rss.RedditError("not an Atom feed", kind="notfeed"), "попробуй через пару минут"),
    )
    today = store.day()
    before = store.platform_stats(today, today).get("reddit", {})
    with subreddits():
        for outcome, expected in cases:
            with probing(outcome):
                answer = asyncio.run(source.add("r/somesub"))
            assert expected in answer, (expected, answer)
            assert reddit_store.subreddits() == {}, f"nothing is added on {answer!r}"
            assert isinstance(answer, registry.Later) == (not isinstance(outcome, rss.RedditFatal)), \
                f"only a refusal waiting cannot fix is final: {answer!r}"
    after = store.platform_stats(today, today)["reddit"]
    assert after.get("err:429", 0) - before.get("err:429", 0) == 1, \
        "a check spends the same budget a poll does, and is counted with them"

    class Resp:
        status, headers = 302, {"Location": "https://www.reddit.com/subreddits/search?q=x"}

    try:
        rss.Reddit._raise_for_status(Resp(), "")
    except rss.RedditFatal as exc:
        assert exc.kind == "redirect" and "/subreddits/search" in exc.location
    else:
        raise AssertionError("a redirect is where Reddit sends a name it does not know")

    with subreddits(*(f"sub{i}" for i in range(reddit.MAX_SUBS))), probing([]) as made:
        full = asyncio.run(source.add("r/onemore"))
        assert "потолок" in full and made == [], "one past the cap is refused before asking Reddit"
        assert len(reddit_store.subreddits()) == reddit.MAX_SUBS


def test_reddit_check_and_poll_keep_their_distance():
    """Production's anonymous budget is about one request a minute. A check
    squeezed in right behind a poll is a 429 and a refusal nobody earned."""
    source = reddit.RedditSource()
    polled = []

    class Feed(FakeFeed):
        async def entries(self, after=""):
            polled.append(asyncio.get_running_loop().time())
            return []

    async def go():
        await source.add("r/gapsub")
        await source._poll(Feed([]), pipeline.sink)

    saved = reddit.REQUEST_GAP
    reddit.REQUEST_GAP = 0.2
    try:
        with subreddits(), probing([]) as made:
            asyncio.run(go())
    finally:
        reddit.REQUEST_GAP = saved
    checked = made[0][2]
    assert polled[0] - checked >= 0.2, f"only {polled[0] - checked:.3f}s between two requests"


def test_reddit_check_neither_knocks_inside_a_named_wait_nor_waits_for_ever():
    """A poll that got `Retry-After: 600` gives up at once, and the /add after
    it used to go straight out inside that window — the step from a 429 to the
    anti-bot wall. And a check stuck behind a poll sitting out its backoff kept
    the admin without an answer for minutes."""
    source = reddit.RedditSource()
    throttled = rss.RedditError("giving up after 1 attempts: HTTP 429", kind="429")
    throttled.retry_after = 600.0
    with subreddits("forhire"), probing([]) as made:
        asyncio.run(source._poll(FakeFeed(throttled), pipeline.sink))
        named = asyncio.run(source.add("r/waitsub"))
        assert set(reddit_store.subreddits()) == {"forhire"}, "and nothing was added"
    assert not requested(made) and "не беспокоить" in named, named

    polled = []

    class Feed(FakeFeed):
        async def entries(self, after=""):
            polled.append(asyncio.get_running_loop().time())
            await asyncio.sleep(0.3)
            return []

    async def poll_waits_out_the_break():
        loop = asyncio.get_running_loop()
        waiting = reddit.RedditSource()
        waiting._not_before = loop.time() + 0.2
        started = loop.time()
        await waiting._poll(Feed([]), pipeline.sink)
        return polled[-1] - started

    async def check_behind_a_long_poll():
        busy = reddit.RedditSource()
        poll = asyncio.create_task(busy._poll(Feed([]), pipeline.sink))
        await asyncio.sleep(0.05)
        answer = await busy.add("r/busysub")
        await poll
        return answer

    saved = reddit.PROBE_PATIENCE
    reddit.PROBE_PATIENCE = 0.1
    try:
        with subreddits("forhire"), probing([]) as made:
            assert asyncio.run(poll_waits_out_the_break()) >= 0.2, \
                "the next poll sits out what Reddit asked for too"
            busy = asyncio.run(check_behind_a_long_poll())
    finally:
        reddit.PROBE_PATIENCE = saved
    assert not requested(made) and "идёт опрос" in busy, busy
    assert isinstance(busy, registry.Later) and isinstance(named, registry.Later)

    gave_up = []

    async def refuse(after=""):
        raise throttled

    api = rss.Reddit(("forhire",), user_agent="ua", retries=2)
    api._attempt = refuse
    try:
        asyncio.run(api.entries())
    except rss.RedditError as exc:
        gave_up.append(exc)
    assert gave_up[0].retry_after == 600.0, "the error that ends the retries still names the wait"


def test_add_asks_reddit_again_but_never_inside_a_wait_it_named():
    """Reddit's throttle refused every other check of a pasted list, and each
    refusal was an /add to type again. A 429 is asked about again after a
    pause; a wait Reddit named that no retry can sit out is not knocked on."""
    import types as _types
    source = reddit.RedditSource()
    throttled = rss.RedditError("HTTP 429: slow down", kind="429", status=429)
    newest = dict(rss.parse(FEED)[0], created_utc=iso(time.time() - 60))
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    saved = bot.add_source, bot.asyncio
    bot.add_source, bot.asyncio = source.add, _types.SimpleNamespace(sleep=sleep)
    try:
        with subreddits(), probing((throttled, [newest])) as made:
            answer = asyncio.run(bot._add_patiently("r/retrysub", bot.ADD_TRIES))
        assert answer.startswith("Добавлен r/retrysub"), answer
        assert len(requested(made)) == 2 and slept == [bot.ADD_RETRY_GAP]

        slept.clear()
        with subreddits(), probing(throttled) as made:
            answer = asyncio.run(bot._add_patiently("r/retrysub", bot.ADD_TRIES))
        assert isinstance(answer, registry.Later) and f"Попыток: {bot.ADD_TRIES}" in answer
        assert len(requested(made)) == bot.ADD_TRIES, answer
        assert slept == [bot.ADD_RETRY_GAP * n for n in range(1, bot.ADD_TRIES)], \
            "the pause grows, and nothing is slept after the last try"

        slept.clear()
        banned = rss.RedditError("giving up after 1 attempts: HTTP 429", kind="429")
        banned.retry_after = 600.0
        bot.add_source = reddit.RedditSource().add
        with subreddits(), probing(banned) as made:
            answer = asyncio.run(bot._add_patiently("r/retrysub", bot.ADD_TRIES))
        assert answer.wait == 600.0, "the wait Reddit named travels with the answer"
        assert len(requested(made)) == 1 and slept == [], \
            "ten minutes outlast every retry: one request, and the answer at once"
        assert "Попыток" not in answer, "nor does it claim tries it did not make"
        assert reddit_store.subreddits() == {}
    finally:
        bot.add_source, bot.asyncio = saved


def test_reddit_counts_its_own_start_as_a_request():
    """A process that has just started may be seconds behind the last request
    of the one before it — every deploy is one — and Reddit counts from that."""
    polls = []

    class Api:
        url = "https://www.reddit.com/r/forhire/new.rss"

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def entries(self, after=""):
            polls.append(asyncio.get_running_loop().time())
            raise rss.RedditFatal("HTTP 404")

    async def go():
        started = asyncio.get_running_loop().time()
        with contextlib.suppress(rss.RedditFatal):
            await reddit.RedditSource().run(None)
        return polls[0] - started

    saved = reddit.Reddit, reddit.REQUEST_GAP
    reddit.Reddit, reddit.REQUEST_GAP = Api, 0.2
    try:
        with subreddits("forhire"):
            waited = asyncio.run(go())
    finally:
        reddit.Reddit, reddit.REQUEST_GAP = saved
    assert waited >= 0.2, waited


def test_reddit_asks_reddit_for_the_page_it_means():
    """FakeFeed stands in for entries(), so this is the one place `after`
    is seen reaching the request itself."""
    sent = []

    class Resp:
        status, headers = 200, {}

        async def text(self):
            return FEED

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Session:
        def get(self, url, params, allow_redirects):
            sent.append(dict(params))
            return Resp()

    api = rss.Reddit(("forhire",), user_agent="ua", retries=0)
    api._session = Session()
    asyncio.run(api.entries())
    asyncio.run(api.entries("t3_1abc2de"))
    assert sent == [{"limit": "100"}, {"limit": "100", "after": "t3_1abc2de"}], sent
    assert api._params == {"limit": "100"}, "the next request starts from the top again"


def test_reddit_errors_say_what_went_wrong():
    """The statistics file each failed request under what it was, so a day of
    429s reads differently from a day of the anti-bot wall."""
    class Resp:
        def __init__(self, status, headers=None):
            self.status, self.headers = status, headers or {}

    def kind(status, body=""):
        try:
            rss.Reddit._raise_for_status(Resp(status), body)
        except rss.RedditError as exc:
            return exc.kind, exc.status
        return None

    assert kind(429) == ("429", 429)
    assert kind(503) == ("5xx", 503)
    assert kind(408) == ("timeout", 408)
    assert kind(403, "<html>whoa there</html>") == ("antibot", 403)
    assert kind(404, "{}") == ("fatal", 404)
    try:
        rss.parse("<html>nope</html>")
    except rss.RedditError as exc:
        assert exc.kind == "notfeed"
    else:
        raise AssertionError("a page that is not a feed must not parse")

    api = rss.Reddit(("forhire",), user_agent="ua", retries=2)
    tries = []

    async def throttled(after=""):
        tries.append(1)
        if len(tries) < 3:
            raise rss.RedditError("HTTP 429", kind="429")
        return FEED

    api._attempt = throttled
    base, rss.RETRY_BASE = rss.RETRY_BASE, 0.001
    try:
        asyncio.run(api.entries())
    finally:
        rss.RETRY_BASE = base
    assert api.errors == Counter({"429": 2}), "the attempts the backoff sat out still count"
