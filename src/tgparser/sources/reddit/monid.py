"""Reddit's new posts through Monid: AnyAPI's `/reddit.subreddit_posts`.

Arctic Shift, the archive this source read before, has had no new posts since
2026-12-17. Monid sells the same listing Reddit's own `/new` shows, by the
call. Measured 2026-12-22, before a line of this was written:

- A page is 24-25 posts whatever `limit` says on `backchannel`; only
  `crawl4ai` gives the hundred it is asked for, in 15-24 seconds rather than
  2-3, with the text flattened to one line and the addresses of its links
  gone. So it is the last resort and not the first.
- One subreddit a request. `forhire+AskReddit` is "not found" on two routes
  and a 502 on the third.
- r/AskReddit's newest post was 21 seconds old.
- A subreddit that does not exist is no 404: it is a 200, `COMPLETED`, free,
  with `"found": false` in the output. So is the end of a paged list, and a
  subreddit the source failed to find this once.

A run costs what its `cost.value` says, and nothing when it failed. What it is
not to cost more than goes with every request (`MAX_COST`): Monid refuses a
dearer one before it runs, and this never raises the limit by itself.
"""

import asyncio
import json
import logging
import math
import os
import time
import uuid
from collections import Counter
from email.utils import parsedate_to_datetime
from typing import Self

import aiohttp

from .provider import NotFound, Page, ProviderError, Stopped

log = logging.getLogger(__name__)

BASE = "https://api.monid.ai"
ENDPOINT = {"provider": "anyapi", "endpoint": "/reddit.subreddit_posts"}
# The key's scopes: `runs:create` and `runs:get`, and `wallet:read` for the
# balance. In the Authorization header and nowhere else, a log least of all.
KEY = os.environ.get("MONID_API_KEY", "").strip()
# What Monid files the runs under, to be found there with `GET /v1/runs?tag=`.
TAG = "reddit-poll"
# Dollars one call may cost. A route is $0.0003 or $0.00032; a price above
# this is refused before the call, and somebody has to decide it is worth it.
MAX_COST = 0.0004
# What a call costs, for what is planned ahead of the bill.
PRICE = 0.0003
# The routes in the order they are tried, and how many times each: one more
# try at the main one after a failure of the provider, then the next. Never
# `badger` or `scrapecreators`: two to four times the price, and they fail one
# call in six. `albatross` was the first until Monid dropped it on 2026-12-28.
ROUTES = (("backchannel", 2), ("crawl4ai", 1))
# What Monid's 400 says of a route it does not have (any more). It comes
# without an errorCode, so the words are all there is to know it by.
NO_ROUTE = "unknown route"
# Posts on a page of the main route, whatever it is asked for.
PAGE = 25
LIMIT = 100
# Half the calls take under 5 seconds and one in twenty over 9, by Monid's own
# count; this is for one that is not coming at all.
TIMEOUT = 30.0
# Calls at once. Monid names no rate limit, and says so with a 429 and
# Retry-After, which is everybody's to wait out.
PARALLEL = 5
# How many times a request is repeated under the same Idempotency-Key when
# nobody can say whether it ran — a timeout, a dropped connection, Monid's own
# 5xx — or when it certainly did not, a 429 or a 409. The same key gives the
# first run back rather than a second bill.
REPEATS = 2
RETRY_BASE = 2.0
# The longest wait a request sits through. A longer one is the poller's: it
# asks nobody until it is over.
RETRY_MAX = 60.0
# The longest wait that is believed: a header in milliseconds must not park
# the reader for ever.
OWE_MAX = 3600.0
# How long a run accepted with a 202 is asked after before the next route is
# tried, and how often, less and less.
RUN_WAIT = 60.0
RUN_EVERY = (1.0, 8.0)
# How long a route that is gone, or costs more than MAX_COST, is left alone.
DEAR_FOR = 3600.0

_RUNNING = frozenset({"READY", "RUNNING", "STOPPING"})
_ENDED = frozenset({"COMPLETED", "FAILED", "BLOCKED", "STOPPED", "TIMED_OUT"})
# Failures of the provider worth the route's second try before the next route.
# Not Monid's own (`monid`, `timeout`): those were repeated under one key.
_AGAIN = frozenset({"5xx", "408", "failed", "busy"})
# The latest moment a post is believed to be of: past it the number is no date,
# and the database could not hold every one.
_LATEST = 1 << 40
# What a body reads when Reddit does not show the post any more.
_GONE = ("[removed]", "[deleted]")


def _text(raw: object) -> str:
    """The post's own Markdown. Unlike the archive's, it comes with `&`, `<`
    and `>` as they are: unescaped again, a client's literal `&lt;` would be
    changed. Only the zero-width space of Reddit's editor comes off."""
    if not isinstance(raw, str):
        return ""
    return raw.replace("&#x200B;", "").replace("\u200b", "").strip()


def row(item: dict) -> dict:
    """One listed post in the spelling adapter.normalize reads. No flair: the
    main route does not give one, and the title carries [Hiring] anyway."""
    body = _text(item.get("selftext"))
    created = item.get("createdUtc")
    return {
        "id": str(item.get("id") or "").removeprefix("t3_"),
        "title": _text(item.get("title")),
        "body": "" if body in _GONE else body,
        # Not a number, or no date: unknown, like one that is not there.
        "created_utc": int(created) if isinstance(created, int | float)
        and 0 <= created < _LATEST else 0,
        "author": str(item.get("author") or ""),
        "permalink": str(item.get("permalink") or item.get("url") or ""),
        "subreddit": str(item.get("subreddit") or ""),
        "removed": body.strip("[]") if body in _GONE else None,
    }


class Monid:
    """The API. Owns its HTTP session, at most `parallel` runs at once, and
    any wait Monid named; none of the requests starts inside one."""

    def __init__(self, key: str = "", *, parallel: int = PARALLEL) -> None:
        self._key = key or KEY
        # Neither binds to a loop until it is contended, so building them
        # here, outside any loop, is fine.
        self._slots = asyncio.Semaphore(max(1, parallel))
        self._not_before = float("-inf")
        self._session: aiohttp.ClientSession | None = None
        # Routes gone or over MAX_COST, and until when they are not asked.
        self._dear: dict[str, float] = {}
        self.errors: Counter[str] = Counter()
        self.requests = 0
        self.spent = 0.0
        self.notes: list[str] = []

    async def __aenter__(self) -> Self:
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            headers={"Authorization": f"Bearer {self._key}", "Accept": "application/json"},
            # A host that reaches the internet through a proxy says so in the
            # environment, the same as the other clients read it.
            trust_env=True,
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    # --- what the poller asks -------------------------------------------------

    async def fetch_new(self, subs: list[str], cursor: str | None = None) -> Page:
        """A page of one subreddit, by the first route that gives one."""
        if len(subs) != 1:
            raise ValueError("Monid reads one subreddit a request: r/a+b is not found there")
        sub = subs[0]
        if cursor:
            # A cursor is good on the route that gave it and on no other, so
            # it is kept with the route's name in front.
            route, _, token = cursor.partition(":")
            return await self._route(sub, route, dict(ROUTES).get(route, 1), token)
        missing: NotFound | None = None
        failed: ProviderError | None = None
        for route, tries in ROUTES:
            if self._dear.get(route, 0.0) > _now():
                continue
            try:
                return await self._route(sub, route, tries)
            except NotFound as exc:
                # One source that did not find it is no proof: asked of the
                # next one too, which costs nothing when it agrees.
                if missing is not None:
                    raise
                missing = exc
            except Stopped:
                raise
            except ProviderError as exc:
                if exc.kind in ("429", "net", "fatal"):
                    # Monid itself, not the route: the next one is behind the
                    # same door.
                    raise
                failed = exc
        if all(self._dear.get(route, 0.0) > _now() for route, _ in ROUTES):
            raise Stopped(f"every route is gone or costs more than ${MAX_COST} a call now",
                          kind="price")
        if failed is not None:
            raise failed
        raise missing or ProviderError(f"no route left for r/{sub}")

    async def balance(self) -> float:
        """Dollars in the wallet. Free, and not counted as a request."""
        async with self._slots:
            try:
                status, _, body = await self._send("GET", "/v1/wallet/balance")
            except (TimeoutError, aiohttp.ClientError, UnicodeDecodeError) as exc:
                raise ProviderError(self._clean(exc), kind="net") from exc
        value = _dig(body, "balance", "value")
        if status in (401, 403):
            # Of the wallet only: a key made without `wallet:read` reads
            # Reddit all the same.
            raise ProviderError(self._said(status, body), kind="scope", status=status)
        if status != 200 or not isinstance(value, int | float):
            raise ProviderError(self._said(status, body), kind="error", status=status)
        return float(value)

    def owed(self) -> float:
        try:
            return max(0.0, self._not_before - _now())
        except RuntimeError:
            return 0.0

    # --- one route --------------------------------------------------------------

    async def _route(self, sub: str, route: str, tries: int, cursor: str = "") -> Page:
        body: dict[str, object] = {"subreddit": sub, "sort": "new", "limit": LIMIT,
                                   "route": route}
        if cursor:
            body["cursor"] = cursor
        for left in range(max(1, tries) - 1, -1, -1):
            try:
                # A key of its own for each try: the same one would only give
                # the failed run back.
                async with self._slots:
                    run = await self._run(body, str(uuid.uuid4()))
                self._dear.pop(route, None)
                return self._page(run, sub, route)
            except (NotFound, Stopped):
                raise
            except ProviderError as exc:
                log.log(logging.INFO if left else logging.WARNING,
                        "r/%s on %s: %s: %s", sub, route, exc.kind, exc)
                if not left or exc.kind not in _AGAIN:
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    def _page(self, run: dict, sub: str, route: str) -> Page:
        """What the provider answered, out of a finished run: a `COMPLETED`
        one is only a call that got through, not one that worked."""
        status = _dig(run, "providerResponse", "httpStatus")
        output = run.get("output")
        if status is None:
            # Left out, which Monid's schema allows: the output says itself
            # whether it is an answer, and one paid for is not asked for again.
            status = 200
        if status == 404:
            raise NotFound(f"r/{sub}: 404", status=404)
        if not isinstance(status, int) or not 200 <= status < 300:
            said = _dig(run, "providerResponse", "error")
            detail = said.get("error") or said.get("message") if isinstance(said, dict) else said
            kind = self._fail(_kind(status))
            raise ProviderError(f"provider {status}: {self._clean(detail or '')}", kind=kind,
                                status=status if isinstance(status, int) else None)
        if isinstance(output, dict) and output.get("found") is False:
            raise NotFound(f"r/{sub}: not found on {route}")
        posts = _dig(output, "data", "posts")
        if not isinstance(posts, list):
            raise ProviderError(f"no posts in the answer: {self._clean(output)}",
                                kind=self._fail("notjson"))
        token = _dig(output, "data", "nextCursor")
        return Page(rows=[row(item) for item in posts if isinstance(item, dict)],
                    cursor=f"{route}:{token}" if token and isinstance(token, str) else None)

    # --- one run ------------------------------------------------------------------

    async def _run(self, body: dict, key: str) -> dict:
        """One paid run, finished: its body, whatever the provider said in it.

        Everything here goes under one Idempotency-Key, so however many times
        it is repeated it is one run and one bill. When it ends with nobody
        knowing whether that run was billed — a timeout, /off in the middle —
        it is booked at the most it may cost: a day's budget is better reached
        early than overrun.
        """
        billed = False
        # Whether a run may exist whose end nobody has seen, and how many of
        # the requests may have been it.
        open_run = False
        unseen = 0
        try:
            for left in range(REPEATS, -1, -1):
                await self._turn()
                self.requests += 1
                pause = RETRY_BASE * 2 ** (REPEATS - left)
                before, open_run = open_run, True
                try:
                    status, headers, answer = await self._send(
                        "POST", "/v1/run", {**ENDPOINT, "maxCost": MAX_COST, "tag": TAG,
                                            "input": {"body": body}}, key)
                except aiohttp.ClientConnectorError as exc:
                    # Never got there: no run, and no bill.
                    open_run = before
                    self._fail("net")
                    if not left:
                        raise ProviderError(self._clean(exc), kind="net") from exc
                    await asyncio.sleep(pause)
                    continue
                except (TimeoutError, aiohttp.ClientError, UnicodeDecodeError) as exc:
                    kind = self._fail("timeout" if isinstance(exc, TimeoutError) else "net")
                    # Once more under the same key, no longer: two timeouts are
                    # a minute already, and there are other routes.
                    unseen += 1
                    if unseen > 1 or not left:
                        raise ProviderError(self._clean(exc), kind=kind) from exc
                    await asyncio.sleep(pause)
                    continue
                if (run := _a_run(answer)) and run.get("runId"):
                    if run["status"] in _RUNNING:
                        run = await self._finished(str(run["runId"]))
                    billed = True
                    self._bill(run)
                    return self._outcome(run)
                # Refused, so nothing ran — but for a 409, which says the same
                # request is being started, a success with no run in it, and a
                # 5xx: a gateway gives up on a run that goes on and is billed.
                open_run = before or status == 409 or status < 400 or status >= 500
                unseen += status >= 500
                await self._refused(status, headers, answer, left > 0 and unseen < 2,
                                    pause, body)
            raise AssertionError("unreachable")  # pragma: no cover
        finally:
            if open_run and not billed:
                self.spent += MAX_COST

    async def _refused(self, status: int, headers, answer: object, more: bool, pause: float,
                       body: dict) -> None:
        """Monid's own refusal, told from the provider's by having no run in
        it: raised, or waited out for the same request to be repeated, if
        there is `more` to try."""
        said = self._said(status, answer)
        code = answer.get("errorCode") if isinstance(answer, dict) else None
        if status == 429:
            self._fail("429")
            wait = _seconds(headers.get("Retry-After"))
            wait = pause if wait is None else min(wait, OWE_MAX)
            # Everybody's wait: the runs beside this one must not knock
            # inside it either.
            self._owe(wait)
            if not more or wait > RETRY_MAX:
                raise ProviderError(said, kind="429", status=status, retry_after=wait)
            return
        if status == 409:
            # The same request is still being started.
            if not more:
                raise ProviderError(said, kind=self._fail("monid"), status=status)
            await asyncio.sleep(pause)
            return
        if status >= 500 or status == 408 or status in (404, 410) and not code:
            # A 404 without a code is not Monid's word that the endpoint is
            # gone: a gateway between two deploys says it too.
            self._fail("monid")
            if not more:
                raise ProviderError(said, kind="monid", status=status)
            await asyncio.sleep(pause)
            return
        if status == 400 and code == "MAX_COST_EXCEEDED":
            self._fail("price")
            route = str(body.get("route"))
            known = route in self._dear
            self._dear[route] = _now() + DEAR_FOR
            log.error("route %s costs more than $%s a call: not asked for %.0f minutes: %s",
                      route, MAX_COST, DEAR_FOR / 60, said)
            if not known:
                # Said once: the hourly look at whether it still is changes
                # nothing for the admins.
                self.notes.append(
                    f"⚠️ <b>Reddit: маршрут {route} подорожал</b>\n"
                    f"Monid отказал: вызов дороже ${MAX_COST}. Лимит сам не поднимается,"
                    " читаю через остальные маршруты, если их цена прежняя.")
            raise ProviderError(said, kind="price", status=status)
        if status in (401, 403):
            raise Stopped(said, kind="key", status=status)
        if status == 402:
            raise Stopped(said, kind="balance", status=status)
        if status in (404, 410):
            raise Stopped(said, kind="retired", status=status)
        if status < 400:
            # A page in front of the API, say: a moment, like the archive's.
            raise ProviderError(said, kind=self._fail("notjson"), status=status)
        if status == 400 and NO_ROUTE in said.lower():
            # The route and not the question: the next one may do.
            self._fail("noroute")
            route = str(body.get("route"))
            known = route in self._dear
            self._dear[route] = _now() + DEAR_FOR
            log.error("route %s is gone: not asked for %.0f minutes: %s",
                      route, DEAR_FOR / 60, said)
            if not known:
                self.notes.append(
                    f"⚠️ <b>Reddit: маршрута {route} больше нет</b>\n"
                    "Monid его убрал, читаю через остальные. Поправь ROUTES в monid.py.")
            raise ProviderError(said, kind="noroute", status=status)
        # The question itself, asked of every route the same way.
        self._fail("fatal")
        raise ProviderError(said, kind="fatal", status=status)

    async def _finished(self, run_id: str) -> dict:
        """A run accepted with a 202, once it has ended."""
        deadline = _now() + RUN_WAIT
        pause, longest = RUN_EVERY
        while True:
            if _now() + pause > deadline:
                self._fail("slow")
                raise ProviderError(
                    f"run {self._clean(run_id)} is not finished after {RUN_WAIT:.0f}s",
                    kind="slow")
            await asyncio.sleep(pause)
            pause = min(pause * 1.5, longest)
            try:
                status, headers, answer = await self._send("GET", f"/v1/runs/{run_id}")
            except (TimeoutError, aiohttp.ClientError, UnicodeDecodeError) as exc:
                log.info("could not ask after run %s, asking again: %s", self._clean(run_id),
                         self._clean(exc))
                continue
            if run := _a_run(answer):
                if run["status"] in _ENDED:
                    return run
            elif status in (401, 403):
                # A key with `runs:create` and no `runs:get`: every run would
                # be paid for and never read.
                raise Stopped(self._said(status, answer), kind="key", status=status)
            elif status == 429 and (wait := _seconds(headers.get("Retry-After"))) is not None:
                pause = max(pause, wait)

    def _bill(self, run: dict) -> None:
        cost = _dig(run, "cost", "value")
        if isinstance(cost, int | float) and math.isfinite(cost) and cost >= 0:
            self.spent += float(cost)
        elif run.get("status") == "COMPLETED":
            # No price in it: booked at the most it may be.
            self.spent += MAX_COST

    def _outcome(self, run: dict) -> dict:
        """The run, if the provider answered in it at all."""
        status = run["status"]
        if status == "COMPLETED":
            return run
        reason = self._clean(run.get("reason") or status)
        if status == "BLOCKED":
            raise Stopped(reason, kind="blocked")
        kind = "408" if status == "TIMED_OUT" else "failed"
        raise ProviderError(f"run {self._clean(run.get('runId'))}: {reason}",
                            kind=self._fail(kind))

    # --- the wire -------------------------------------------------------------------

    async def _send(self, method: str, path: str, payload: dict | None = None,
                    key: str | None = None) -> tuple[int, object, object]:
        """(status, headers, the parsed body or its text)."""
        if self._session is None:
            raise RuntimeError("use Monid as an async context manager")
        async with self._session.request(
            method, BASE + path, json=payload,
            headers={"Idempotency-Key": key} if key else None,
            # A redirect would carry the key to wherever it points.
            allow_redirects=False,
        ) as resp:
            text = await resp.text()
        try:
            return resp.status, resp.headers, json.loads(text)
        except (ValueError, RecursionError):
            return resp.status, resp.headers, text

    async def _turn(self) -> None:
        """Wait out what Monid named, however often it is named again."""
        while (wait := self.owed()) > 0:
            await asyncio.sleep(wait)

    def _owe(self, seconds: float) -> None:
        self._not_before = max(self._not_before, _now() + seconds)

    def _fail(self, kind: str) -> str:
        self.errors[kind] += 1
        return kind

    def _said(self, status: int, answer: object) -> str:
        detail = answer.get("message") if isinstance(answer, dict) else answer
        return f"HTTP {status}: {self._clean(detail)}"

    def _clean(self, said: object) -> str:
        """An error for the log and the alerts: short, and never with the key."""
        text = str(said) or type(said).__name__
        return (text.replace(self._key, "…") if self._key else text).strip()[:300]


def _now() -> float:
    return asyncio.get_running_loop().time()


def _a_run(answer: object) -> dict | None:
    """The answer, when it is a run. An error of whoever stands in front of
    Monid has a `status` too — 502, "error" — and taken for a run's end it
    would have a run that goes on paid for again."""
    if isinstance(answer, dict) and isinstance(status := answer.get("status"), str) \
            and (status in _RUNNING or status in _ENDED):
        return answer
    return None


def _dig(body: object, *path: str) -> object:
    for name in path:
        body = body.get(name) if isinstance(body, dict) else None
    return body


def _kind(status: object) -> str:
    """The provider's own failure, in the words of the statistics."""
    if status == 408:
        return "408"
    if status == 429:
        # The route's limit, not Monid's: another route may have room.
        return "busy"
    if isinstance(status, int) and 400 <= status < 500:
        return "refused"
    return "5xx"


def _seconds(raw: str | None) -> float | None:
    """A Retry-After: seconds, or the date HTTP allows in their place."""
    try:
        wait = float(raw or "")
    except ValueError:
        try:
            wait = parsedate_to_datetime(raw or "").timestamp() - time.time()
        except (ValueError, OverflowError):
            return None
    return max(0.0, wait) if math.isfinite(wait) else None
