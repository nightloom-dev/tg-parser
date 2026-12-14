"""The Reddit reader: the archive's posts, its client, and subreddits managed
from the bot.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import logging
import os
import time
from collections import Counter

import aiohttp

from src.tgparser.core import pipeline, registry, store
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.reddit import adapter as reddit
from src.tgparser.sources.reddit import arctic
from src.tgparser.sources.reddit import store as reddit_store
from tests.helpers import ARCHIVED, FakeArchive, archived, drain, patched, subreddits


def test_reddit_reads_a_post_the_way_the_archive_keeps_one():
    row = arctic.row(ARCHIVED[0])
    p = reddit.normalize(row)
    assert p.source == "reddit:forhire" and p.platform == "reddit"
    assert p.external_id == "1abc2de"
    assert p.text.startswith("[Hiring] Django dev"), "on r/forhire the title carries the tag"
    assert "Need a REST API & a small admin panel" in p.text, \
        "Reddit writes the client's own & as an entity; it comes off"
    assert "Budget <2000 USD." in p.text, "and the budget written as less than survives"
    assert "\u200b" not in p.text and not p.text.endswith("\n"), \
        "the zero-width space Reddit's editor puts in a blank line is not text"
    assert p.author == "u/someclient" and p.author_key == "reddit:someclient"
    assert p.created_at == 1789806600
    assert p.url == "https://www.reddit.com/r/forhire/comments/1abc2de/hiring_django_dev/"
    assert p.context == (), "a submission has no preceding chatter"
    assert p.raw is row, "the row is kept whole for debugging"
    assert row["removed"] is None and row["flair"] == "Hiring"

    no_link = arctic.row({k: v for k, v in ARCHIVED[0].items() if k != "permalink"})
    assert reddit.normalize(no_link).url == "https://www.reddit.com/r/forhire/comments/1abc2de/", \
        "a post the archive gives no permalink for still links to its thread"


def test_reddit_tells_a_post_reddit_hides():
    """A post the spam filter or AutoModerator holds, or a moderator removed,
    is archived the moment it is written with `[removed]` for a body. It is a
    title nobody can answer, and the reader has to know it is one."""
    held = arctic.row(ARCHIVED[1])
    assert held["removed"] == "reddit" and held["body"] == "", held
    assert reddit.normalize(held).text == "[TASK] Telegram bot", "the title is all there is"

    gone = arctic.row(dict(ARCHIVED[0], selftext="[deleted]", removed_by_category=None))
    assert gone["removed"] == "deleted" and gone["body"] == "", \
        "no category, but a body that says so"
    late = arctic.row(dict(ARCHIVED[0], removed_by_category="moderator"))
    assert late["removed"] == "moderator" and "admin panel" in late["body"], \
        "removed after the archive read it: the body is kept, and it is still hidden"
    link = arctic.row(dict(ARCHIVED[0], selftext=""))
    assert link["removed"] is None and link["body"] == "", "a post with no body is not hidden"


def test_reddit_skips_what_is_not_an_order_post():
    assert reddit.normalize({"dataType": "comment", "id": "c1", "body": "good luck"}) is None, \
        "a comment is an answer to an order, not one"
    assert reddit.normalize({"dataType": "post", "id": "p1", "title": "", "body": ""}) is None, \
        "an empty post is dropped exactly as an empty Telegram message is"
    assert reddit.normalize({"dataType": "post", "title": "x", "body": "y"}) is None, \
        "a post with no id at all cannot be claimed, so it is not delivered"

    # One whose id is only in its link, and one whose link is relative.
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
    """On a link submission the outbound target is in `url` and the thread in
    `permalink`. The thread is the one the operator can answer in, and the one
    `orders.links` compares for identity."""
    row = arctic.row(archived("lk99", "forhire", time.time(), url="https://example.com/careers",
                              permalink="/r/forhire/comments/lk99/hiring_shopify_work/"))
    p = reddit.normalize(row)
    assert p.url == "https://www.reddit.com/r/forhire/comments/lk99/hiring_shopify_work/"


def test_reddit_keeps_rows_whose_kind_it_does_not_recognise():
    """An allow-list of type labels silently dropped every row the moment the
    transport changed, and a stored `raw` from an older reader — the Atom
    feed's `t3_` ids and dates in ISO — is replayed here."""
    assert reddit.normalize(
        {"dataType": "t3", "id": "x1", "title": "[Hiring] Go", "body": "y"}, "forhire"
    ), "an unfamiliar label for a post is not a reason to throw it away"
    assert reddit.normalize(
        {"type": "reddit-post", "id": "x2", "title": "[Hiring]", "body": "y"}, "forhire"
    )
    assert reddit.normalize({"id": "x4", "title": "[Hiring]", "body": "y"}) is None, \
        "nor is `reddit:` with no subreddit behind it a feed anybody could name"
    for kind in ("comment", "reddit-comment", "user", "community"):
        row = {"dataType": kind, "id": "x3", "title": "t", "body": "b"}
        assert reddit.normalize(row) is None, kind
    atom = reddit.normalize({"id": "t3_1abc2de", "title": "[Hiring] x", "body": "y",
                             "subreddit": "forhire",
                             "created_utc": "2026-09-19T08:30:00+00:00"})
    assert atom.external_id == "1abc2de" and atom.created_at == 1789806600, \
        "the claim key of a post the Atom reader read is the same one"


def test_reddit_files_one_subreddit_under_one_key_whatever_the_capitals():
    """The archive spells a subreddit the way its owner capitalised it; /add
    spells it however it was typed. One key, or /stats files a feed /list
    never names."""
    p = reddit.normalize(arctic.row(archived("cap1", "ProgrammingBuddies", time.time())))
    assert p.source == "reddit:programmingbuddies"
    assert reddit._subreddit_name("https://old.reddit.com/r/ForHire/new/") == "forhire"
    assert reddit._subreddit_name("reddit:forhire") == "forhire"


def answer(status, body, **headers):
    return arctic._answer(status, headers, body)


def test_archive_tells_a_bad_moment_from_a_refusal():
    """422 is the archive giving up on a query under load, 429 its limit with
    the seconds to wait; both clear. A 400 is the question, which waiting
    does not change. And a 200 is only an answer when it holds the data."""
    assert answer(200, '{"data": [{"id": "a"}]}') == [{"id": "a"}]
    assert answer(200, '{"data": []}') == []
    cases = (
        (422, '{"data": null, "error": "Timeout. Maybe slow down a bit"}', {}, "busy", None),
        (429, '{"error": "rate limited"}', {"X-RateLimit-Reset": "37"}, "429", 37.0),
        (429, "", {"Retry-After": "12", "X-RateLimit-Reset": "37"}, "429", 12.0),
        (429, "", {"X-RateLimit-Reset": "-5"}, "429", 0.0),
        (503, "<html>cloudflare</html>", {}, "5xx", None),
        (522, "", {}, "5xx", None),
        (408, "", {}, "timeout", None),
        (200, '{"data": null, "error": "Timeout. Maybe slow down a bit"}', {}, "notjson", None),
        (200, "<html>Just a moment...</html>", {}, "notjson", None),
        (200, '{"data": {"id": "a"}}', {}, "notjson", None),
    )
    for status, body, headers, kind, wait in cases:
        try:
            answer(status, body, **headers)
        except arctic.ArchiveFatal as exc:
            raise AssertionError(f"{status} {body!r} is not final: {exc}") from exc
        except arctic.ArchiveError as exc:
            assert exc.kind == kind and exc.retry_after == wait, (status, body, exc.kind,
                                                                 exc.retry_after)
            assert exc.status == status
        else:
            raise AssertionError(f"{status} {body!r} is not an answer")
    assert "slow down" in str(_raised(422, '{"error": "Timeout. Maybe slow down a bit"}')), \
        "the archive's own words are what the log shows"
    for status, body in ((400, '{"data": null, "error": "\'limit\' must be between 1 and 100"}'),
                         (404, "Not Found"), (403, "")):
        exc = _raised(status, body)
        assert isinstance(exc, arctic.ArchiveFatal), (status, exc)
    assert "'limit' must be between" in str(_raised(400, '{"error": "\'limit\' must be between"}'))


def _raised(status, body, **headers):
    try:
        answer(status, body, **headers)
    except arctic.ArchiveError as exc:
        return exc
    raise AssertionError(f"{status} raised nothing")


class Session:
    """aiohttp's session as the client uses it: `get` as a context manager.
    `answers` are (status, body, headers) per request, in turn."""

    def __init__(self, answers, hold=0.0):
        self.answers = list(answers)
        self.asked: list[tuple[str, dict]] = []
        self.hold = hold
        self.inside = self.most = 0
        self.starts: list[float] = []

    def get(self, url, params=None):
        session = self

        class Call:
            async def __aenter__(self):
                session.starts.append(asyncio.get_running_loop().time())
                session.asked.append((url, dict(params or {})))
                session.inside += 1
                session.most = max(session.most, session.inside)
                if session.hold:
                    await asyncio.sleep(session.hold)
                status, body, headers = session.answers.pop(0) if session.answers \
                    else (200, '{"data": []}', {})
                if isinstance(status, Exception):
                    raise status

                class Resp:
                    pass

                resp = Resp()
                resp.status, resp.headers = status, headers

                async def text():
                    return body

                resp.text = text
                return resp

            async def __aexit__(self, *exc):
                session.inside -= 1
                return False

        return Call()


def client(answers=(), **kw) -> tuple[arctic.Archive, Session]:
    api = arctic.Archive(user_agent="test", **kw)
    api._session = Session(answers)
    return api, api._session


def test_archive_asks_for_the_posts_it_means():
    """One subreddit, written after a moment, oldest first, a page of a
    hundred; the newest post anywhere trimmed to its date; ids at most 500."""
    api, session = client()

    async def go():
        await api.posts("forhire", 1789806600)
        await api.newest()
        await api.latest("forhire")
        await api.by_ids(f"id{i}" for i in range(600))
        assert await api.by_ids([]) == [], "and no request for no ids"

    asyncio.run(go())
    (url, posts), (_, newest), (_, latest), (ids_url, ids) = session.asked
    assert url == arctic.BASE + "/api/posts/search"
    assert posts == {"subreddit": "forhire", "after": "1789806600", "sort": "asc", "limit": "100"}
    assert newest == {"sort": "desc", "limit": "1", "fields": "created_utc"} \
        and "subreddit" not in newest, "how far the archive has read all of Reddit"
    assert latest == {"subreddit": "forhire", "sort": "desc", "limit": "1"}
    assert ids_url == arctic.BASE + "/api/posts/ids" and len(ids["ids"].split(",")) == 500
    assert api.requests == 4


def test_archive_asks_again_after_a_moment_and_not_after_a_refusal():
    """A 422 is usually gone in seconds and is asked again; a 429 waits as long
    as the archive said; a wait longer than a retry sits through, and a 400,
    are not asked again at all. Every attempt is counted."""
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    busy = (422, '{"error": "Timeout. Maybe slow down a bit"}', {})
    with patched(arctic.asyncio, "sleep", sleep):
        api, session = client([busy, busy, (200, '{"data": [{"id": "a", "created_utc": 1}]}', {})])
        rows = asyncio.run(api.posts("forhire", 0))
        assert [r["id"] for r in rows] == ["a"] and len(session.asked) == 3
        # Sat out in the pacing step, with every other request: "slow down".
        # two seconds each time, not longer with every try.
        assert [round(s) for s in slept] == [arctic.BUSY_PAUSE, arctic.BUSY_PAUSE], slept
        assert api.errors == Counter(busy=2)

        slept.clear()
        api, session = client([busy, busy, busy])
        try:
            asyncio.run(api.posts("forhire", 0))
        except arctic.ArchiveError as exc:
            assert exc.kind == "busy" and not isinstance(exc, arctic.ArchiveFatal)
        else:
            raise AssertionError("three 422s are a failure")
        assert len(session.asked) == arctic.RETRIES + 1 and api.errors["busy"] == 3

        slept.clear()
        api, session = client([(429, "", {"X-RateLimit-Reset": "20"}), (200, '{"data": []}', {})])
        asyncio.run(api.posts("forhire", 0))
        assert [round(s) for s in slept] == [20], slept

        slept.clear()
        api, session = client([(429, "", {"X-RateLimit-Reset": "600"})])
        try:
            asyncio.run(api.posts("forhire", 0))
        except arctic.ArchiveError as exc:
            assert exc.retry_after == 600.0
        else:
            raise AssertionError("a ten-minute wait is not sat through")
        assert len(session.asked) == 1 and not slept, "nor knocked on again inside it"
        try:
            asyncio.run(api.posts("other", 0))
        except arctic.ArchiveError as exc:
            assert exc.kind == "wait" and exc.retry_after > 590, exc
        else:
            raise AssertionError("a request inside the wait fails at once")
        assert len(session.asked) == 1 and api.errors == Counter({"429": 1}), \
            "not asked, and no failed request counted for it"

        # A reset in milliseconds is not a wait of fifty years; infinity is none.
        api, session = client([(429, "", {"X-RateLimit-Reset": "1795001019894"})])
        try:
            asyncio.run(api.posts("forhire", 0))
        except arctic.ArchiveError:
            pass
        else:
            raise AssertionError("past RETRY_MAX: not sat through")
        assert 0 < api._not_before - time.monotonic() <= arctic.OWE_MAX
        slept.clear()
        api, session = client([(429, "", {"X-RateLimit-Reset": "inf"}),
                               (200, '{"data": []}', {})])
        asyncio.run(api.posts("forhire", 0))
        assert slept == [arctic.RETRY_BASE] and len(session.asked) == 2, slept

        api, session = client([(400, '{"error": "bad"}', {})])
        try:
            asyncio.run(api.posts("forhire", 0))
        except arctic.ArchiveFatal:
            pass
        else:
            raise AssertionError("a 400 is final")
        assert len(session.asked) == 1 and api.errors == Counter(fatal=1)

        for failure, kind in ((TimeoutError(), "timeout"),
                              (aiohttp.ClientConnectionError("reset"), "net")):
            api, session = client([(failure, "", {})], retries=0)
            try:
                asyncio.run(api.posts("forhire", 0))
            except arctic.ArchiveError as exc:
                assert exc.kind == kind and not isinstance(exc, arctic.ArchiveFatal), exc
            else:
                raise AssertionError(f"{kind} is a failure")


def test_archive_keeps_to_a_couple_of_requests_a_second():
    """At most `parallel` requests in flight, their starts `gap` apart, and
    none of them inside a wait the archive named to any one of them."""
    api = arctic.Archive(user_agent="test", parallel=2, gap=0.05)
    api._session = session = Session([], hold=0.1)

    async def go():
        await asyncio.gather(*(api.posts(f"sub{i}", 0) for i in range(5)))

    asyncio.run(go())
    assert session.most == 2, session.most
    gaps = [b - a for a, b in zip(session.starts, session.starts[1:], strict=False)]
    assert min(gaps) >= 0.045, gaps

    api = arctic.Archive(user_agent="test", parallel=2, gap=0.0)
    api._session = session = Session([(429, "", {"X-RateLimit-Reset": "0.2"})], hold=0.0)

    async def named():
        loop = asyncio.get_running_loop()
        first = asyncio.create_task(api.posts("a", 0))
        await asyncio.sleep(0.01)
        started = loop.time()
        await api.posts("b", 0)
        await first
        return started

    started = asyncio.run(named())
    assert session.starts[1] - started >= 0.15, \
        "a request made beside the one that was told to wait waits too"


@contextlib.contextmanager
def probing(*outcomes):
    """The archive as the /add check sees it: per check, the newest post, None
    for none, or an error — and every Archive the check built."""
    made = []
    queue = list(outcomes)

    class Probe(FakeArchive):
        def __init__(self, **kw):
            super().__init__()
            made.append(kw)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def latest(self, subreddit):
            self.requests += 1
            made[-1] = dict(made[-1], asked=subreddit)
            outcome = queue.pop(0) if queue else None
            if isinstance(outcome, Exception):
                self.errors[outcome.kind] += 1
                raise outcome
            return arctic.row(outcome) if outcome else None

    with patched(reddit, "Archive", Probe):
        yield made


def asked(made: list) -> list:
    """The checks that actually went out."""
    return [kw for kw in made if "asked" in kw]


def test_subreddits_are_managed_from_the_bot_and_need_no_restart():
    """The list lives in the database, not in .env: /add and /remove change
    what the very next round reads, and a restart changes nothing."""
    source = reddit.RedditSource()
    newest = archived("nw1", "forhire", time.time() - 7200, title="[Hiring] Django dev")
    with subreddits(), probing(newest) as made:
        answer = asyncio.run(source.add("r/Forhire"))
        assert answer.startswith("Добавлен r/forhire"), answer
        assert "Django dev" in answer and "2ч назад" in answer, \
            "the check already fetched the newest post, so the answer names it"
        assert "давно" not in answer
        assert made[0]["asked"] == "forhire" and made[0]["retries"] == 0, \
            "one request, no retries: /add asks again by itself"
        assert set(reddit_store.subreddits()) == {"forhire"}

        again = asyncio.run(source.add("https://www.reddit.com/r/forhire/"))
        assert "уже в списке" in again and len(made) == 1, "and asked the archive nothing"
        for bad in ("r/_nope", "r/a", "r/" + "x" * 22, "r/кириллица"):
            assert "не имя сабреддита" in asyncio.run(source.add(bad)), bad
        assert len(made) == 1, "a name Reddit cannot have is refused without asking"

        archive = FakeArchive()
        asyncio.run(source._poll(archive, pipeline.sink))
        with probing(newest):
            asyncio.run(source.add("r/slavelabour"))
        asyncio.run(source._poll(archive, pipeline.sink))
        assert [sub for sub, _ in archive.asked] == ["forhire", "forhire", "slavelabour"], \
            "each round reads the list as it is now, a request per subreddit"
        assert reddit.RedditSource().titles() == {
            "reddit:forhire": "r/forhire", "reddit:slavelabour": "r/slavelabour",
        }, "a fresh source object — a restart — reads the same list"

        assert asyncio.run(source.drop("reddit:forhire")).startswith("Удалён r/forhire"), \
            "the key /list prints is enough to remove it"
        assert "forhire" not in reddit_store.cursors(), "and how far it was read goes with it"
        asyncio.run(source._poll(archive, pipeline.sink))
        assert archive.asked[-1][0] == "slavelabour"

        last = asyncio.run(source.drop("r/slavelabour"))
        assert "не осталось" in last, last
        before = archive.requests
        asyncio.run(source._poll(archive, pipeline.sink))
        assert archive.requests == before, "an empty list is not a request"
        assert "нет в списке" in asyncio.run(source.drop("r/slavelabour"))
        assert any("/add r/" in line for line in source.vitals()), "/status says how to start"


def test_reddit_add_refuses_what_it_cannot_read():
    """A subreddit the archive has no post of is refused, and so is one the
    archive would not answer about right then — but that answer is "not now",
    with the wait the archive named, and /add asks again."""
    source = reddit.RedditSource()
    busy = arctic.ArchiveError("HTTP 422: Timeout", kind="busy", status=422)
    limited = arctic.ArchiveError("HTTP 429", kind="429", status=429, retry_after=40.0)
    today = store.day()
    before = store.platform_stats(today, today).get("reddit", {})
    with subreddits():
        for outcome, expected, later in (
            (None, "нет ни одного", False),
            (arctic.ArchiveFatal("HTTP 400: bad", status=400), "отказал", False),
            (busy, "попробуй через пару минут", True),
            (limited, "Не удалось проверить", True),
        ):
            with probing(outcome):
                answer = asyncio.run(source.add("r/somesub"))
            assert expected in answer, (expected, answer)
            assert reddit_store.subreddits() == {}, f"nothing is added on {answer!r}"
            assert isinstance(answer, registry.Later) == later, answer
            if outcome is limited:
                assert answer.wait == 40.0, "the wait the archive named travels with it"
        after = store.platform_stats(today, today)["reddit"]
        assert after.get("err:busy", 0) - before.get("err:busy", 0) == 1, \
            "a check's failure is counted with the rounds'"
        assert after.get("requests", 0) - before.get("requests", 0) == 4

        old = archived("old1", "deadsub", time.time() - reddit.DORMANT - 86400)
        with probing(old):
            answer = asyncio.run(source.add("r/deadsub"))
        assert answer.startswith("Добавлен r/deadsub") and "давно" in answer, \
            "a subreddit that went quiet a month ago may be private or banned: said"

    with subreddits(*(f"sub{i}" for i in range(reddit.MAX_SUBS))), probing() as made:
        full = asyncio.run(source.add("r/onemore"))
        assert "потолок" in full and made == [], "one past the cap is refused before asking"
        assert len(reddit_store.subreddits()) == reddit.MAX_SUBS


def test_add_asks_the_archive_again_but_never_inside_a_wait_it_named():
    """A busy moment is asked about again after a pause; a wait the archive
    named that no retry can sit out is not knocked on."""
    import types as _types
    source = reddit.RedditSource()
    busy = arctic.ArchiveError("HTTP 422: Timeout", kind="busy", status=422)
    newest = archived("rt1", "retrysub", time.time() - 60)
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    with patched(bot, "add_source", source.add), \
            patched(bot, "asyncio", _types.SimpleNamespace(sleep=sleep)):
        with subreddits(), probing(busy, newest) as made:
            answer = asyncio.run(bot._add_patiently("r/retrysub", bot.ADD_TRIES))
        assert answer.startswith("Добавлен r/retrysub"), answer
        assert len(asked(made)) == 2 and slept == [bot.ADD_RETRY_GAP]

        slept.clear()
        banned = arctic.ArchiveError("HTTP 429", kind="429", status=429, retry_after=600.0)
        with subreddits(), probing(banned, newest) as made:
            answer = asyncio.run(bot._add_patiently("r/retrysub", bot.ADD_TRIES))
        assert isinstance(answer, registry.Later) and answer.wait == 600.0
        assert len(asked(made)) == 1 and slept == [], \
            "ten minutes outlast every retry: one request, and the answer at once"
        assert reddit_store.subreddits() == {}

        # The rounds were told to wait: the check keeps to it without asking.
        rounds = _types.SimpleNamespace(owed=lambda: 900.0)
        with subreddits(), probing(newest) as made, patched(source, "_api", rounds):
            answer = asyncio.run(source.add("r/retrysub"))
        assert isinstance(answer, registry.Later) and answer.wait == 900.0, answer
        assert made == [] and reddit_store.subreddits() == {}


def test_reddit_keeps_its_interval_across_a_restart():
    """A fatal reaches the supervisor on purpose, and the supervisor restarts
    the source in seconds. A round ahead of the first sleep would ask the same
    refused question every few seconds, and REDDIT_INTERVAL never arrive."""
    rounds = []

    class Api(FakeArchive):
        def __init__(self, **kw):
            super().__init__()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def newest(self):
            rounds.append(asyncio.get_running_loop().time())
            raise arctic.ArchiveFatal("HTTP 400: the API changed")

    async def one_run(source):
        # Exactly what supervise() sees, minus the logging.
        with contextlib.suppress(arctic.ArchiveFatal):
            await source.run(None)

    async def go():
        source = reddit.RedditSource()
        started = asyncio.get_running_loop().time()
        await one_run(source)
        assert rounds[0] - started < reddit.INTERVAL, \
            "a cold start reads at once, not one interval from now"
        await asyncio.sleep(0.01)  # the supervisor's restart delay, shortened
        await one_run(source)

    with subreddits("forhire"), patched(reddit, "Archive", Api), patched(reddit, "INTERVAL", 0.2):
        asyncio.run(go())
    assert len(rounds) == 2, rounds
    assert rounds[1] - rounds[0] >= 0.2, \
        f"a restart after a fatal must not ask again inside the interval: {rounds[1] - rounds[0]:.3f}s"


def test_reddit_says_when_a_subreddit_never_shows_up():
    """A subreddit that went private or got banned after it was added has no
    new posts, which is also what a quiet one looks like: a day in, the log
    names the ones nothing came from."""
    warnings = []
    saved_warn = reddit.log.warning
    reddit.log.warning = lambda msg, *args: warnings.append(msg % args)
    archive = FakeArchive([archived("ms1", "forhire", time.time() - 60)])
    try:
        with subreddits("forhire", "typosub"):
            source = reddit.RedditSource()
            asyncio.run(source._poll(archive, pipeline.sink))
            assert not source._checked and not any("typosub" in w for w in warnings), \
                "too soon to say"
            source._since -= reddit.MISSING_AFTER
            asyncio.run(source._poll(archive, pipeline.sink))
            assert any("typosub" in line for line in warnings), warnings
            assert not any("r/forhire" in line for line in warnings), warnings
            assert source._checked, "asked once, a day in"
            warnings.clear()
            asyncio.run(source._poll(archive, pipeline.sink))
            assert not warnings, "and not again every five minutes, which nobody reads"
    finally:
        reddit.log.warning = saved_warn
        drain()


def test_reddit_says_what_it_reads_in_list_and_status():
    source = reddit.RedditSource()
    with subreddits("forhire", at=int(time.time()) - 86400):
        assert "ещё не опрашивался" in source.describe()[0]
        legend = " ".join(source.legend())
        assert "Arctic Shift" in legend and "/add r/имя" in legend
        assert ("перепроверяются" in legend) == reddit.RECHECK
        archive = FakeArchive([archived("ls1", "forhire", time.time() - 120)])
        asyncio.run(source._poll(archive, pipeline.sink))
        assert "последний пост 2м назад" in source.describe()[0], source.describe()
        status = source.vitals()
        assert any("прочитано всё до" in line for line in status), status
        assert any("скрытых постов ждут перепроверки" in line for line in status), status
        assert any(line.startswith("сегодня: опросов") and "запросов" in line
                   for line in status), status
        source._frontier, source._frontier_at = int(time.time()) - 3600, time.time()
        assert any("архив Arctic Shift отстаёт от Reddit на 60м" in line
                   for line in source.vitals()), "a lagging archive is the first thing said"
    drain()


def test_reddit_settings_are_checked_at_startup():
    source = reddit.RedditSource()
    with patched(reddit, "MAX_AGE", 8 * 86400):
        try:
            source.validate()
        except SystemExit as exc:
            assert "claim retention" in str(exc)
        else:
            raise AssertionError("a post older than its claim would be read as new again")
    with patched(reddit, "MAX_AGE", 3000):
        try:
            source.validate()
        except SystemExit as exc:
            assert "has to be at least" in str(exc), exc
        else:
            raise AssertionError("the alert that reading stopped would come after the loss")
    records = []

    class Catch(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Catch()
    reddit.log.addHandler(handler)
    saved = os.environ.get("REDDIT_JOBS_DEPTH")
    os.environ["REDDIT_JOBS_DEPTH"] = "86400"
    try:
        source.validate()
    finally:
        reddit.log.removeHandler(handler)
        if saved is None:
            os.environ.pop("REDDIT_JOBS_DEPTH")
        else:
            os.environ["REDDIT_JOBS_DEPTH"] = saved
    assert any("REDDIT_JOBS_DEPTH is set but read by nothing" in r for r in records), records
