"""Monid's client: what it asks, what it pays, and what it makes of every
answer, against a server on this machine that answers from tests/fixtures/monid.

The two pages of r/forhire, the crawl4ai one, the "not found" and the 502
are live answers of 2026-12-22 with ids, authors, titles and texts replaced:
the repository is public, and their writers are people. The refusals of Monid
itself are written after its documentation; only the 401 was seen live.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import io
import json
import logging
import pathlib
import tempfile
import time

from aiohttp import web

from src.tgparser.sources.reddit import adapter as reddit
from src.tgparser.sources.reddit import monid
from src.tgparser.sources.reddit.provider import NotFound, ProviderError, Stopped
from tests.helpers import patched
from tests.test_eval import _eval_module

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "monid"
KEY = "monid_live_secret_key"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


class Server:
    """api.monid.ai on this machine. `answers` are given in turn, each a
    (status, body) or (status, body, headers), or seconds to say nothing for;
    `runs` are what `GET /v1/runs/{id}` says, in turn, the last for ever."""

    def __init__(self, *answers, runs=(), balance=(200, {"balance": {"value": 10.87}})):
        self.answers = list(answers)
        self.runs = list(runs)
        self.wallet = balance
        self.asked: list[dict] = []
        self.keys: list[str] = []
        self.auth: set[str] = set()
        self.polled = 0

    async def _run(self, request: web.Request) -> web.Response:
        self.asked.append(await request.json())
        self.keys.append(request.headers["Idempotency-Key"])
        self.auth.add(request.headers["Authorization"])
        answer = self.answers.pop(0)
        if isinstance(answer, float):
            await asyncio.sleep(answer)
            answer = (200, fixture("forhire_page1"))
        return self._said(*answer)

    async def _get(self, request: web.Request) -> web.Response:
        self.polled += 1
        return self._said(*(self.runs.pop(0) if len(self.runs) > 1 else self.runs[0]))

    async def _balance(self, request: web.Request) -> web.Response:
        return self._said(*self.wallet)

    @staticmethod
    def _said(status, body, headers=None) -> web.Response:
        if isinstance(body, str):
            return web.Response(status=status, text=body, headers=headers)
        return web.json_response(body, status=status, headers=headers)

    @property
    def routes(self) -> list[str]:
        return [body["input"]["body"]["route"] for body in self.asked]

    @contextlib.asynccontextmanager
    async def client(self):
        app = web.Application()
        app.router.add_post("/v1/run", self._run)
        app.router.add_get("/v1/runs/{id}", self._get)
        app.router.add_get("/v1/wallet/balance", self._balance)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        with (patched(monid, "BASE", f"http://127.0.0.1:{port}"),
              patched(monid, "RETRY_BASE", 0.01), patched(monid, "RUN_EVERY", (0.01, 0.02))):
            try:
                async with monid.Monid(KEY) as api:
                    yield api
            finally:
                await runner.cleanup()


def ask(server: Server, *cursors, sub: str = "forhire"):
    """(the pages, or the error, the client) of one question a cursor."""
    async def go():
        async with server.client() as api:
            try:
                return [await api.fetch_new([sub], cursor)
                        for cursor in (cursors or (None,))], api
            except ProviderError as exc:
                return exc, api
    return asyncio.run(go())


def test_monid_is_asked_for_the_new_posts_of_one_subreddit_at_a_price():
    """`hot` is what it gives unless told `new`; the price ceiling and a key
    of its own go with every call."""
    server = Server((200, fixture("forhire_page1")), (200, fixture("forhire_page2")))
    (first, second), api = ask(server, None, "backchannel:cur_page2")
    assert server.asked[0] == {
        "provider": "anyapi", "endpoint": "/reddit.subreddit_posts", "maxCost": 0.0004,
        "tag": "reddit-poll", "input": {"body": {
            "subreddit": "forhire", "sort": "new", "limit": 100, "route": "backchannel"}}}
    assert server.asked[1]["input"]["body"]["cursor"] == "cur_page2", \
        "the next page is asked for with the token alone, on the route that gave it"
    assert len(set(server.keys)) == 2, "a new question goes under a new key"
    assert server.auth == {f"Bearer {KEY}"}
    assert len(first.rows) == 25 and first.cursor == "backchannel:cur_page2"
    assert {r["id"] for r in first.rows} & {r["id"] for r in second.rows}, "the pages overlap"
    assert api.requests == 2 and not api.errors and abs(api.spent - 0.0006) < 1e-9

    try:
        asyncio.run(monid.Monid(KEY).fetch_new(["forhire", "askreddit"]))
    except ValueError as exc:
        assert "one subreddit" in str(exc)
    else:
        raise AssertionError("two subreddits in a call are not found by any route")


def test_monid_s_post_is_read_like_any_other_of_reddit_s():
    row = monid.row(fixture("forhire_page1")["output"]["data"]["posts"][0])
    p = reddit.normalize(row)
    assert p.source == "reddit:forhire" and p.external_id == "fx001"
    assert p.text.startswith("[For Hire] ") and "Budget is <$500 & paid weekly." in p.text, \
        "its text comes unescaped, and is left as it is"
    assert "[portfolio](https://example.com/work)" in p.text, "with the links in it"
    assert p.author_key == "reddit:redditor_001" and p.created_at == 1797964926
    assert p.url == "https://www.reddit.com/r/forhire/comments/fx001/post_001/"
    assert row["removed"] is None
    literal = monid.row({"id": "t3_x", "title": "a", "selftext": "write &lt;b&gt;\n\n&#x200B;"})
    assert literal["body"] == "write &lt;b&gt;" and literal["id"] == "x"
    for gone in ("[removed]", "[deleted]"):
        hidden = monid.row({"id": "x", "title": "a", "selftext": gone})
        assert hidden["body"] == "" and hidden["removed"] == gone.strip("[]")


def test_monid_falls_back_to_the_next_route():
    """One more try at the main route after the provider's failure, under a new
    key — the old one would only give the failed run back — then the last.
    The two dear and flaky ones are never asked."""
    down = (502, fixture("provider_502"))
    server = Server(down, down, (200, fixture("forhire_backchannel")))
    (page,), api = ask(server)
    assert server.routes == ["backchannel", "backchannel", "crawl4ai"], server.routes
    assert len(set(server.keys)) == 3
    assert len(page.rows) == 3 and page.cursor == "crawl4ai:cur_oD89", \
        "and its next page is asked for on the same route"
    assert api.errors == {"5xx": 2} and abs(api.spent - 0.0003) < 1e-9, \
        "what failed was free, and the bill says so"

    server = Server(down, down, down)
    exc, api = ask(server)
    assert isinstance(exc, ProviderError) and exc.kind == "5xx"
    assert server.routes == ["backchannel", "backchannel", "crawl4ai"]
    assert not {"badger", "scrapecreators"} & {route for route, _ in monid.ROUTES}

    # A run that ended in time is not one that worked.
    timed_out = {"runId": "r1", "status": "TIMED_OUT"}
    server = Server((408, timed_out), (200, fixture("forhire_page1")))
    (page,), api = ask(server)
    assert len(page.rows) == 25 and api.errors == {"408": 1}
    assert abs(api.spent - 0.0003) < 1e-9, "a run out of time is not charged"


def test_monid_tells_its_own_refusal_from_the_provider_s():
    """The API gives the provider's status as its own: a 401 with a run in it
    is the provider's trouble with its account, and the next route may do; one
    without is our key."""
    theirs = dict(fixture("provider_502"), providerResponse={"httpStatus": 401})
    server = Server((401, theirs), (200, fixture("forhire_backchannel")))
    (page,), api = ask(server)
    assert server.routes == ["backchannel", "crawl4ai"] and api.errors == {"refused": 1}

    for status, body, kind in (
            (401, fixture("error_401"), "key"),
            (403, dict(fixture("error_401"), code=403, errorCode="FORBIDDEN"), "key"),
            (402, fixture("error_402"), "balance"),
            (410, {"code": 410, "message": "gone", "errorCode": "ENDPOINT_RETIRED"}, "retired"),
            (200, fixture("blocked"), "blocked")):
        server = Server((status, body))
        exc, api = ask(server)
        assert isinstance(exc, Stopped) and exc.kind == kind, (status, exc)
        assert len(server.asked) == 1, "asked once: no route behind the same door"
        assert api.spent == 0
    assert "Daily budget of $2.00 reached" in str(exc), "a block says which limit it was"


def test_monid_s_limit_is_waited_out_under_the_same_key():
    server = Server((429, fixture("error_429"), {"Retry-After": "0.05"}),
                    (200, fixture("forhire_page1")))
    (page,), api = ask(server)
    assert len(page.rows) == 25 and server.routes == ["backchannel", "backchannel"]
    assert len(set(server.keys)) == 1, "nothing ran, so it is the same request still"
    assert api.errors == {"429": 1} and abs(api.spent - 0.0003) < 1e-9

    # Longer than a request sits through: the poller's to wait, everybody's.
    server = Server((429, fixture("error_429"), {"Retry-After": "600"}))

    async def go():
        async with server.client() as api:
            try:
                await api.fetch_new(["forhire"])
            except ProviderError as exc:
                return exc, api.owed()

    exc, owed = asyncio.run(go())
    assert exc.kind == "429" and exc.retry_after == 600 and 590 < owed <= 600
    assert len(server.asked) == 1


def test_monid_is_not_paid_twice_for_an_answer_that_got_lost():
    """A request nobody heard the end of is repeated under the same key: the
    run is there already, and its answer comes back for one price."""
    with patched(monid, "TIMEOUT", 0.15):
        server = Server(5.0, (200, fixture("forhire_page1")))
        (page,), api = ask(server)
        assert len(page.rows) == 25 and len(set(server.keys)) == 1
        assert server.routes == ["backchannel", "backchannel"] and api.errors == {"timeout": 1}
        assert abs(api.spent - 0.0003) < 1e-9

        # Never heard of at all: booked at the most it may have cost.
        server = Server(5.0, 5.0, (200, fixture("forhire_backchannel")))
        (page,), api = ask(server)
        assert server.routes == ["backchannel", "backchannel", "crawl4ai"]
        assert len(set(server.keys)) == 2
        assert abs(api.spent - (monid.MAX_COST + 0.0003)) < 1e-9, api.spent

        # Cut off by /off in the middle, the same.
        async def cut():
            server = Server(5.0)
            async with server.client() as api:
                task = asyncio.create_task(api.fetch_new(["forhire"]))
                while not server.asked:
                    await asyncio.sleep(0.005)
                task.cancel()
                await asyncio.wait((task,))
                return api.spent

        assert asyncio.run(cut()) == monid.MAX_COST

    # Being started still: asked again shortly, under the same key.
    busy = (409, {"code": 409, "message": "in use", "errorCode": "IDEMPOTENCY_KEY_IN_USE"})
    server = Server(busy, (200, fixture("forhire_page1")))
    (page,), api = ask(server)
    assert len(set(server.keys)) == 1 and len(server.keys) == 2 and not api.errors

    # Nobody there: no run, so no bill, and no other route behind that door.
    async def nobody():
        with (patched(monid, "BASE", "http://127.0.0.1:9"), patched(monid, "RETRY_BASE", 0.01)):
            async with monid.Monid(KEY) as api:
                try:
                    await api.fetch_new(["forhire"])
                except ProviderError as exc:
                    return exc, api

    exc, api = asyncio.run(nobody())
    assert exc.kind == "net" and api.spent == 0 and api.requests == monid.REPEATS + 1


def test_monid_s_own_failure_is_repeated_once_and_then_another_route():
    broken = (500, {"code": 500, "message": "oops", "errorCode": "INTERNAL_ERROR"})
    server = Server(broken, broken, (200, fixture("forhire_backchannel")))
    (page,), api = ask(server)
    assert server.routes == ["backchannel", "backchannel", "crawl4ai"]
    assert server.keys[0] == server.keys[1] != server.keys[2]
    assert api.errors == {"monid": 2}
    assert abs(api.spent - 0.0004 - 0.0003) < 1e-9, \
        "whether the first one ran nobody said: booked at the most it may have cost"

    # A gateway's 404 is no word of Monid's that the endpoint is gone.
    server = Server((404, "default backend - 404"), (200, fixture("forhire_page1")))
    (page,), api = ask(server)
    assert len(page.rows) == 25 and server.keys[0] == server.keys[1]
    gone = (410, {"code": 410, "message": "retired", "errorCode": "ENDPOINT_RETIRED"})
    exc, api = ask(Server(gone))
    assert isinstance(exc, Stopped) and exc.kind == "retired" and api.spent == 0


def test_monid_s_lost_answer_is_repeated_whatever_came_before_it():
    """The repeat under one key is owed to the timeout, not to the first of the
    tries: after a 429 it went to the next route with a new key, and the run
    nobody saw the end of was paid for and thrown away."""
    limited = (429, fixture("error_429"), {"Retry-After": "0"})
    with patched(monid, "TIMEOUT", 0.2):
        server = Server(limited, 0.6, (200, fixture("forhire_page1")))
        (_,), api = ask(server)
    assert server.routes == ["backchannel"] * 3 and len(set(server.keys)) == 1
    assert abs(api.spent - 0.0003) < 1e-9


def test_monid_s_wait_is_read_as_seconds_or_a_date_and_never_for_ever():
    from email.utils import formatdate
    for header, least, most in ((formatdate(time.time() + 600, usegmt=True), 590, 601),
                                ("20000", 3600, 3600), ("1e30", 3600, 3600)):
        exc, api = ask(Server((429, fixture("error_429"), {"Retry-After": header})))
        assert exc.kind == "429" and least <= exc.retry_after <= most, (header, exc.retry_after)


def test_monid_never_raises_the_price_by_itself():
    dear = (400, fixture("error_max_cost"))
    served = (200, fixture("forhire_backchannel"))
    server = Server(dear, served, served)
    (_, _), api = ask(server, None, None)
    assert server.routes == ["backchannel", "crawl4ai", "crawl4ai"], \
        "a route over the limit is left alone for an hour"
    assert {body["maxCost"] for body in server.asked} == {0.0004}
    assert len(api.notes) == 1 and "backchannel подорожал" in api.notes[0]

    server = Server(dear, dear)
    exc, api = ask(server)
    assert isinstance(exc, Stopped) and exc.kind == "price", exc
    assert server.routes == ["backchannel", "crawl4ai"] and api.spent == 0


def test_monid_dropping_a_route_does_not_stop_the_others():
    """On 2026-12-28 `albatross` went from a provider's 502 to Monid's own 400,
    which was read as a fault of the question: no other route was asked, and
    Reddit was not read for hours."""
    gone = (400, fixture("error_unknown_route"))
    served = (200, fixture("forhire_backchannel"))
    server = Server(gone, served, served)
    pages, api = ask(server, None, None)
    assert [len(page.rows) for page in pages] == [3, 3], pages
    assert server.routes == ["backchannel", "crawl4ai", "crawl4ai"], \
        "a route that is gone is left alone for an hour"
    assert api.errors == {"noroute": 1} and abs(api.spent - 0.0006) < 1e-9
    assert len(api.notes) == 1 and "backchannel больше нет" in api.notes[0]

    exc, api = ask(Server(gone, gone))
    assert isinstance(exc, Stopped), "with none left the admins are told"

    # Any other 400 is the question's: asked of every route it would only fail.
    server = Server((400, {"code": 400, "message": "subreddit is required"}))
    exc, _ = ask(server)
    assert exc.kind == "fatal" and len(server.asked) == 1


def test_monid_says_a_subreddit_is_missing_only_when_two_routes_agree():
    """It is no 404: a 200, free, with "found": false. One source that did not
    find it is no proof."""
    gone = (200, fixture("not_found"))
    server = Server(gone, gone)
    exc, api = ask(server, sub="nosuch")
    assert isinstance(exc, NotFound) and server.routes == ["backchannel", "crawl4ai"]
    assert api.spent == 0 and not api.errors

    server = Server(gone, (200, fixture("forhire_backchannel")))
    (page,), _ = ask(server)
    assert len(page.rows) == 3, "found by the other one"

    down = (502, fixture("provider_502"))
    exc, _ = ask(Server(gone, down, down))
    assert not isinstance(exc, NotFound), "and nobody to agree is not a yes"

    # On a later page it is how the end of the list is said.
    server = Server(gone)
    exc, _ = ask(server, "backchannel:cur_page9")
    assert isinstance(exc, NotFound) and server.routes == ["backchannel"]


def test_monid_follows_a_run_that_is_not_finished_at_once():
    accepted = (202, {"runId": "r7", "status": "RUNNING"})
    server = Server(accepted, runs=[(200, {"runId": "r7", "status": "RUNNING"}),
                                    (500, "oops"), (200, fixture("forhire_page1"))])
    (page,), api = ask(server)
    assert len(page.rows) == 25 and server.polled == 3 and api.requests == 1
    assert abs(api.spent - 0.0003) < 1e-9

    with patched(monid, "RUN_WAIT", 0.05):
        server = Server(accepted, (200, fixture("forhire_backchannel")),
                        runs=[(200, {"runId": "r7", "status": "RUNNING"})])
        (page,), api = ask(server)
        assert server.routes == ["backchannel", "crawl4ai"] and api.errors == {"slow": 1}
        assert abs(api.spent - (monid.MAX_COST + 0.0003)) < 1e-9, "it may yet be billed"

    # An error page has a `status` too, and is not the run's end: taken for it,
    # the run went on and was paid for, and another was started beside it.
    server = Server(accepted, runs=[(502, {"status": 502, "title": "Bad gateway"}),
                                    (500, {"status": "error"}),
                                    (200, fixture("forhire_page1"))])
    (page,), api = ask(server)
    assert len(page.rows) == 25 and server.routes == ["backchannel"]
    assert abs(api.spent - 0.0003) < 1e-9

    # A key that may start runs and not read them pays for nothing it can use.
    exc, _ = ask(Server(accepted, runs=[(403, fixture("error_401"))]))
    assert isinstance(exc, Stopped) and exc.kind == "key"


def test_monid_s_answers_that_make_no_sense_are_failures():
    for body in ("<html>", {"hello": 1}, [], dict(fixture("forhire_page1"), output=None)):
        server = Server((200, body), (200, fixture("forhire_backchannel")))
        (page,), api = ask(server)
        assert len(page.rows) == 3 and api.errors == {"notjson": 1}, body
        assert server.routes == ["backchannel", "crawl4ai"]

    # Nothing in it is a date, and one post like it must not stop the rest.
    odd = fixture("forhire_page1")
    for item, created in zip(odd["output"]["data"]["posts"], (1e999, -5, 1e30, "x", None),
                             strict=False):
        item["createdUtc"] = created
    server = Server((200, json.dumps(odd)))
    (page,), api = ask(server)
    assert [item["created_utc"] for item in page.rows[:5]] == [0] * 5 and len(page.rows) == 25
    for body in ('{"runId": "x", "status": ["COMPLETED"]}', "[" * 100_000):
        server = Server((200, body), (200, fixture("forhire_backchannel")))
        (page,), api = ask(server)
        assert len(page.rows) == 3 and api.errors == {"notjson": 1}

    # Monid's schema lets the provider's status be left out: posts are posts.
    bare = fixture("forhire_page1")
    del bare["providerResponse"]["httpStatus"]
    server = Server((200, bare))
    (page,), api = ask(server)
    assert len(page.rows) == 25 and len(server.asked) == 1

    exc, api = ask(Server((422, {"code": 422, "message": "no", "errorCode": "VALIDATION_FAILED"})))
    assert exc.kind == "fatal" and api.spent == 0, "refused as asked: every route would"


def test_monid_s_key_is_in_no_log_and_no_error():
    records: list[str] = []

    class Catch(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Catch(logging.DEBUG)
    monid.log.addHandler(handler)
    try:
        exc, _ = ask(Server((401, {"code": 401, "message": f"bad key {KEY}",
                                   "errorCode": "UNAUTHENTICATED"})))
        ask(Server(*[(500, f"echo {KEY}")] * 6))
        # The provider's own words, and an output that makes no sense.
        echo = fixture("provider_502")
        echo["providerResponse"]["error"] = {"error": f"Bearer {KEY}"}
        odd = dict(fixture("forhire_page1"), output={"echo": KEY})
        for body in (echo, odd):
            said, _ = ask(Server(*[(200, body)] * 4))
            assert isinstance(said, ProviderError) and KEY not in str(said), said
    finally:
        monid.log.removeHandler(handler)
    assert "bad key" in str(exc) and KEY not in str(exc)
    assert records and not any(KEY in line for line in records)


def test_monid_s_balance_is_read_and_a_key_without_it_still_reads():
    async def read(server):
        async with server.client() as api:
            try:
                return await api.balance(), api.requests
            except ProviderError as exc:
                return exc, api.requests

    assert asyncio.run(read(Server())) == (10.87, 0), "free, and not a call"
    exc, _ = asyncio.run(read(Server(balance=(403, fixture("error_401")))))
    assert exc.kind == "scope" and not isinstance(exc, Stopped)
    exc, _ = asyncio.run(read(Server(balance=(200, "nonsense"))))
    assert exc.kind == "error"


def test_the_probe_reads_a_page_and_writes_it_for_replay():
    """scripts/redditprobe.py is how a new key is tried before a deploy: it
    says what came and what it cost, writes posts replay.py can run, stops at
    a refusal, and never prints the key."""
    with _eval_module("redditprobe") as script, tempfile.TemporaryDirectory() as tmp:
        def run(server: Server, pages: int, out: pathlib.Path | None) -> tuple[int, str]:
            async def go():
                async with server.client():
                    return await script.probe(["forhire"], pages, True, out)

            said = io.StringIO()
            with patched(monid, "KEY", KEY), contextlib.redirect_stdout(said):
                return asyncio.run(go()), said.getvalue()

        out = pathlib.Path(tmp, "r.jsonl")
        code, said = run(Server((200, fixture("forhire_page1")), (200, fixture("forhire_page2"))),
                         2, out)
        assert code == 0 and "2 calls, $0.00060" in said and "balance $10.87" in said, said
        assert "25 posts, 25 of them new" in said and "22 of them new" in said, said
        with _eval_module() as ev:
            posts = ev.capture.posts(ev.capture.read(out))
        assert len(posts) == 47 and {post.source for post in posts} == {"reddit:forhire"}

        code, said = run(Server((401, fixture("error_401"))), 1, None)
        assert code == 1 and "key: HTTP 401" in said, said
        assert KEY not in said
