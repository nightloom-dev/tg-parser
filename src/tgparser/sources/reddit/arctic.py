"""Reddit's posts out of Arctic Shift, arctic-shift.photon-reddit.com.

Reddit's own Atom feeds (`/r/<subs>/new.rss`) answer 404 since November 2026,
and its JSON listings answer 403 to a caller with no app. Arctic Shift is an
archive of Reddit that reads every submission as it is written — 14s after,
on average across all of Reddit, measured 2026-11-18 — and serves them by
subreddit and time, the selftext whole. So it is a reader as well as an
archive: a request asks for one subreddit's posts written after a moment,
oldest first, and a reader that was down for a day reads that day page by
page, with nothing to infer from where a listing happens to end.

What it does not do, measured on 2026-11-18:

- Several subreddits at once. `subreddit=a,b` and `subreddit=a+b` answer 200
  with an empty list, so every subreddit is a request of its own.
- Promise anything. "No uptime or performance guarantees": a free service run
  by one person. Its limits move with its load; a heavier query is answered
  422 "Timeout. Maybe slow down a bit" now and then (one in thirty requests of
  a test round then; on 2026-12-14, asked a second apart, 7 of 20 ten-minute
  questions and 15 of 20 six-hour ones), and a caller over its limit gets a
  429 and `X-RateLimit-Reset`, the seconds until it may ask again. Every
  answer carries that header, counting down a minute: on a 422 it says
  nothing, and the next request may well be answered.
- Show a post as it is now. A post is archived the moment it is written and
  read once more 48 hours later (86 of 100 r/forhire posts, 48.0–48.1h; the
  other 14 were never read again), and `_meta.retrieved_2nd_on` says when.
  One that Reddit's spam filter or a subreddit's AutoModerator holds for the
  moderators is archived as `[removed]`, and an approval shows only when it
  is read again.
- Let `removed_by_category` be one of the `fields` it trims an answer to, so a
  post is asked for whole: ~3 KB of it.
"""

import asyncio
import html
import json
import logging
import math
from collections import Counter
from collections.abc import Iterable
from typing import Self

import aiohttp

log = logging.getLogger(__name__)

BASE = "https://arctic-shift.photon-reddit.com"
# Where a post's thread is: the archive gives a permalink without the host.
REDDIT = "https://www.reddit.com"
# Its own ceilings: posts in one answer (a 101 is a 400), and ids in one lookup.
MAX_LIMIT = 100
MAX_IDS = 500
# An answer takes ~1.5s. The ceiling is for one that is not coming at all.
TIMEOUT = 30.0
# Two more tries at a request that failed for a reason that may clear: a 422
# from a busy moment is usually gone in seconds, and a round that loses a
# subreddit to one costs that subreddit an interval.
RETRIES = 2
RETRY_BASE = 5.0
# The pause after a 422, for every request: the archive's own query timed out
# under load, and one asked two seconds later is often answered. Pauses of 5,
# 15 and 45 seconds for all, when most six-hour questions were turned away,
# held a round of 262 subreddits for half an hour (2026-12-14).
BUSY_PAUSE = 2.0
# The longest wait a retry sits through, the archive's own reset included. One
# longer than this is left to the next round rather than shortened to fit, and
# every request until it is over fails at once instead of queueing behind it.
RETRY_MAX = 60.0
# The longest wait the archive can name that is believed: its window is a
# minute, and a reset given in milliseconds, or as infinity, must not park the
# reader for ever with nothing raised and nobody told.
OWE_MAX = 3600.0

# What a body reads when Reddit would not show the post to a reader who is no
# moderator of its subreddit: removed by them or by Reddit, or deleted.
GONE = ("[removed]", "[deleted]")


class ArchiveError(RuntimeError):
    """The request failed. Transient unless it is an ArchiveFatal.

    `kind` is what went wrong in one word — `429`, `busy`, `5xx`, `timeout`,
    `net`, `notjson` — which is what the statistics file the attempt under;
    `status` is the HTTP status when there was one, and `retry_after` how long
    the archive asked to be left alone, when it said.
    """

    kind = "error"

    def __init__(self, message: str = "", *, kind: str | None = None,
                 status: int | None = None, retry_after: float | None = None) -> None:
        super().__init__(message)
        if kind:
            self.kind = kind
        self.status = status
        self.retry_after = retry_after


class ArchiveFatal(ArchiveError):
    """A question the archive refuses as asked: a parameter it does not take,
    a path it does not serve. Asking again changes nothing."""

    kind = "fatal"


def _text(raw: object) -> str:
    """Reddit's own text as the archive keeps it: Markdown, with `&`, `<` and
    `>` written as entities, and `&#x200B;` where a writer wanted a blank line."""
    if not isinstance(raw, str):
        return ""
    return html.unescape(raw).replace("\u200b", "").strip()


def row(item: dict) -> dict:
    """One archived post in the spelling the adapter's normalize() reads.

    `removed` says why Reddit hides it — the archive's `removed_by_category`,
    `moderator`, `reddit` (the spam filter), `automod_filtered`, `deleted` — or
    the body's own `[removed]` when the category is missing; None for a post
    anyone can read. A hidden post keeps its body when the archive got it
    before the removal, and that is still not something to answer.
    """
    selftext = item.get("selftext") if isinstance(item.get("selftext"), str) else ""
    marker = selftext.strip()
    removed = item.get("removed_by_category") or (marker.strip("[]") if marker in GONE else None)
    sub = str(item.get("subreddit") or "")
    post_id = str(item.get("id") or "")
    permalink = item.get("permalink") or (
        f"/r/{sub}/comments/{post_id}/" if sub and post_id else "")
    created = item.get("created_utc")
    meta = item.get("_meta") if isinstance(item.get("_meta"), dict) else {}
    return {
        "id": post_id,
        "title": _text(item.get("title")),
        "body": "" if marker in GONE else _text(selftext),
        "created_utc": int(created) if isinstance(created, int | float) else 0,
        "author": str(item.get("author") or ""),
        "permalink": permalink,
        "subreddit": sub,
        "removed": str(removed) if removed else None,
        "flair": str(item.get("link_flair_text") or ""),
        # Whether the archive has read the post a second time: after that,
        # what it says of it is all it will ever say.
        "reread": bool(meta.get("retrieved_2nd_on")),
    }


class Archive:
    """The archive's API. Owns its HTTP session, and the pace of every request
    made through it: at most `parallel` at once, starts at least `gap` seconds
    apart, and none inside a wait the archive named, whoever asks next.
    """

    def __init__(self, *, user_agent: str, retries: int = RETRIES, parallel: int = 1,
                 gap: float = 0.0) -> None:
        self._user_agent = user_agent
        self._retries = max(0, retries)
        self._gap = max(0.0, gap)
        # Neither binds to a loop until it is contended, so building them here,
        # outside any loop, is fine.
        self._slots = asyncio.Semaphore(max(1, parallel))
        self._pace = asyncio.Lock()
        self._last = float("-inf")
        self._not_before = float("-inf")
        self._session: aiohttp.ClientSession | None = None
        # Every failed attempt by kind, retries included, and every request
        # sent. The caller drains them into the platform's counters.
        self.errors: Counter[str] = Counter()
        self.requests = 0

    async def __aenter__(self) -> Self:
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            headers={"User-Agent": self._user_agent, "Accept": "application/json"},
            # A host that reaches the internet through a proxy says so in the
            # environment, the same as the HN client reads it.
            trust_env=True,
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def posts(self, subreddit: str, after: int, limit: int = MAX_LIMIT) -> list[dict]:
        """One subreddit's posts written after `after` (epoch seconds, not
        included), oldest first, `limit` of them at most."""
        return [row(item) for item in await self._get("/api/posts/search", {
            "subreddit": subreddit, "after": str(int(after)), "sort": "asc",
            "limit": str(min(max(limit, 1), MAX_LIMIT)),
        })]

    async def by_ids(self, ids: Iterable[str]) -> list[dict]:
        """The posts with these ids as the archive has them now: MAX_IDS at most,
        and any it does not have left out."""
        wanted = list(ids)[:MAX_IDS]
        if not wanted:
            return []
        return [row(item) for item in
                await self._get("/api/posts/ids", {"ids": ",".join(wanted)})]

    async def latest(self, subreddit: str) -> dict | None:
        """The newest post of one subreddit, or None for one with none at all."""
        data = await self._get("/api/posts/search", {
            "subreddit": subreddit, "sort": "desc", "limit": "1"})
        return row(data[0]) if data else None

    async def newest(self) -> int | None:
        """When the newest post anywhere in the archive was written: how far
        it has read Reddit. None for an archive with nothing in it."""
        data = await self._get("/api/posts/search", {
            "sort": "desc", "limit": "1", "fields": "created_utc"})
        created = data[0].get("created_utc") if data and isinstance(data[0], dict) else None
        return int(created) if isinstance(created, int | float) else None

    async def _get(self, path: str, params: dict[str, str]) -> list:
        delay = RETRY_BASE
        for attempt in range(self._retries + 1):
            if (owed := self.owed()) > RETRY_MAX:
                # Inside a wait the archive named that is longer than any
                # retry sits through: not asked, and not counted as a failed
                # request, since none was made.
                raise ArchiveError(f"the archive asked to wait {owed:.0f}s more",
                                   kind="wait", retry_after=owed)
            try:
                return await self._attempt(path, params)
            except ArchiveError as exc:
                self.errors[exc.kind] += 1
                if isinstance(exc, ArchiveFatal):
                    raise
                wait = exc.retry_after if exc.retry_after is not None else (
                    BUSY_PAUSE if exc.kind == "busy" else delay)
                # A wait the archive named, or its "slow down a bit", is
                # everybody's: the requests running beside this one must not
                # knock inside it either, so it is sat out in _turn with them.
                shared = exc.retry_after is not None or exc.kind == "busy"
                if shared:
                    self._owe(wait)
                if attempt == self._retries or wait > RETRY_MAX:
                    raise
                log.warning("%s — asking again in %.0fs (%d/%d)",
                            exc, wait, attempt + 1, self._retries)
                if not shared:
                    await asyncio.sleep(wait)
                delay = min(delay * 3, RETRY_MAX)
        raise AssertionError("unreachable")  # pragma: no cover

    def owed(self) -> float:
        """Seconds left of a wait the archive named, 0 when there is none."""
        try:
            now = asyncio.get_running_loop().time()
        except RuntimeError:
            return 0.0
        return max(0.0, self._not_before - now)

    def _owe(self, seconds: float) -> None:
        loop = asyncio.get_running_loop()
        self._not_before = max(self._not_before, loop.time() + min(seconds, OWE_MAX))

    async def _turn(self) -> None:
        """Wait for this request's start: `gap` after the last one began, and
        after any wait the archive named."""
        loop = asyncio.get_running_loop()
        async with self._pace:
            ready = max(self._last + self._gap, self._not_before)
            if ready > loop.time():
                await asyncio.sleep(ready - loop.time())
            self._last = loop.time()

    async def _attempt(self, path: str, params: dict[str, str]) -> list:
        if self._session is None:
            raise RuntimeError("use Archive as an async context manager")
        async with self._slots:
            await self._turn()
            self.requests += 1
            try:
                async with self._session.get(BASE + path, params=params) as resp:
                    body = await resp.text()
                    return _answer(resp.status, resp.headers, body)
            except (TimeoutError, aiohttp.ClientError, UnicodeDecodeError) as exc:
                # A dropped connection, an answer that outlived the ceiling, a
                # body that is not the encoding it claims: all worth another
                # go, none of them the archive refusing anything.
                raise ArchiveError(
                    f"{type(exc).__name__}: {exc}",
                    kind="timeout" if isinstance(exc, TimeoutError) else "net",
                ) from exc


def _answer(status: int, headers, body: str) -> list:
    """The `data` of an answer, or the error it is.

    429 is the archive's limit and comes with the seconds until it resets; 422
    "Timeout. Maybe slow down a bit" is a query it gave up on under load; 408
    and 5xx — Cloudflare's 52x among them — are a bad moment. Every other 4xx
    is the question itself. A 200 that is not `{"data": [...]}` is a moment
    too: a page in front of the API, or an error where the data should be.
    """
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    said = payload.get("error") if isinstance(payload, dict) else None
    detail = str(said) if said else body.strip()[:200]
    if status in (408, 422, 429) or status >= 500:
        kind = {408: "timeout", 422: "busy", 429: "429"}.get(status, "5xx")
        exc = ArchiveError(f"HTTP {status}: {detail}", kind=kind, status=status)
        if status == 429:
            # Sent with every answer, counting down the window; on a 429 it is
            # the wait. Retry-After first, should it ever send one.
            for raw in (headers.get("Retry-After"), headers.get("X-RateLimit-Reset")):
                try:
                    wait = float(raw or "")
                except ValueError:
                    continue
                if not math.isfinite(wait):
                    continue
                # Clamped at the bottom here, so a negative header is no spin;
                # the top is OWE_MAX, where it is kept.
                exc.retry_after = max(0.0, wait)
                break
        raise exc
    if status >= 400:
        raise ArchiveFatal(f"HTTP {status}: {detail}", status=status)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ArchiveError(f"not an answer: {detail!r}", kind="notjson", status=status)
    return payload["data"]
