"""Hacker News through Algolia's search API, hn.algolia.com/api/v1.

Public, with no key and no account: it is what HN's own search runs on, and HN
sends anyone who wants its data there. Two questions are asked of it. Which
stories are this month's thread: `search_by_date` over stories, narrowed by an
author tag or a phrase. And which comments have landed in those stories since a
given moment: `search_by_date` over comments, every thread in one request,
since Algolia ORs the tags in brackets — `comment,(story_1,story_2)`.

What it will not do is page. A search answers with 1000 hits at most, however
`page` is set — measured: 1199 matches, `nbPages: 1`, 1000 hits, and `page=250`
empty. It sorts newest first, so what falls off is the oldest end, and the rest
is fetched by moving the upper bound on `created_at_i` down to the oldest hit
and asking again.
"""

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Sequence

import aiohttp

from .threads import Thread

log = logging.getLogger(__name__)

BASE = "https://hn.algolia.com/api/v1"
USER_AGENT = "tg-parser/0.1 (+https://github.com/nightloom-dev/tg-parser)"
# The most one search answers with. A larger hitsPerPage is served as this, and
# `page` does not reach past it either.
MAX_HITS = 1000
# A month of both threads is ~1200 comments with the replies, two requests. The
# ceiling is there so a filter that stopped narrowing cannot loop, not as a
# budget anything is expected to reach.
MAX_REQUESTS = 20
TIMEOUT = 30.0
# Algolia almost never throttles at this rate — ~36 requests an hour against a
# published 10 000 — so a failure is usually a blip, and two quick retries are
# cheaper than an interval lost to one.
RETRIES = 2
RETRY_BASE = 10.0
# The longest wait a retry sits through. A Retry-After beyond it is left to the
# adapter's interval rather than shortened to fit.
RETRY_MAX = 120.0


class HNError(RuntimeError):
    """The request failed. Transient unless it is an HNFatal.

    `kind` names what went wrong in one word — `429`, `5xx`, `timeout`,
    `notjson` — which is what the statistics file the attempt under.
    """

    kind = "error"

    def __init__(self, message: str = "", *, kind: str | None = None,
                 status: int | None = None) -> None:
        super().__init__(message)
        if kind:
            self.kind = kind
        self.status = status
        #: How long the server asked to be left alone, when it said.
        self.retry_after: float | None = None


class HNFatal(HNError):
    """A request the API refuses outright: a path or a parameter it does not
    take. Waiting does not change that, so it goes to the supervisor."""

    kind = "fatal"


def parse(body: str) -> dict:
    """A search response, or a transient error if the body is not one.

    A 200 whose body is a proxy's error page, or JSON with no `hits`, would
    otherwise read as a month with nothing in it — quietly, and for ever.
    """
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise HNError(f"not JSON: body starts {body.strip()[:120]!r}", kind="notjson") from exc
    if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
        raise HNError(f"not a search response: {body.strip()[:120]!r}", kind="notjson")
    return data


def story(hit: dict) -> dict:
    """A story hit, cut down to what the adapter keeps about a thread."""
    return {
        "id": int(hit["objectID"]),
        "title": str(hit.get("title") or ""),
        "author": str(hit.get("author") or ""),
        "created_at": int(hit.get("created_at_i") or 0),
        # Every comment, replies included: what Algolia counts, not what we read.
        "comments": int(hit.get("num_comments") or 0),
    }


class Algolia:
    """One HTTP session to hn.algolia.com, used for the life of the source."""

    def __init__(self, *, retries: int = RETRIES) -> None:
        self._retries = max(0, retries)
        self._session: aiohttp.ClientSession | None = None
        # Every failed attempt by kind, retries included. The caller drains it.
        self.errors: Counter[str] = Counter()

    async def __aenter__(self) -> "Algolia":
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            headers={"User-Agent": USER_AGENT},
            # A host that reaches the internet through a proxy says so in
            # HTTPS_PROXY; one that does not has nothing there to read.
            trust_env=True,
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def stories(self, thread: Thread, since: int) -> list[dict]:
        """Stories posted after `since` that are this thread, oldest first."""
        params = {"tags": f"story,author_{thread.author}" if thread.author else "story"}
        if thread.query:
            params["query"] = thread.query
        found = []
        for hit in await self._search(params, since):
            if not thread.matches(str(hit.get("title") or "")):
                continue
            try:
                found.append(story(hit))
            except (KeyError, TypeError, ValueError):
                # A thread nobody can name by id cannot be read either; one bad
                # hit must not cost the search every other thread's stories.
                log.warning("story with no usable id, skipped: %s", str(hit)[:200])
        return sorted(found, key=lambda s: (s["created_at"], s["id"]))

    async def comments(self, story_ids: Sequence[int], since: int) -> list[dict]:
        """Every comment in these stories posted after `since`, replies included."""
        if not story_ids:
            return []
        stories = ",".join(f"story_{sid}" for sid in story_ids)
        return await self._search({"tags": f"comment,({stories})"}, since)

    async def _search(self, params: dict[str, str], since: int) -> list[dict]:
        """Every hit newer than `since`, however many requests the cap takes."""
        found: dict[str, dict] = {}
        upper: int | None = None
        for _ in range(MAX_REQUESTS):
            numeric = f"created_at_i>{since}"
            if upper is not None:
                # Inclusive: several hits can share the oldest second, and the
                # ones already read come back as duplicates, which are dropped.
                numeric += f",created_at_i<={upper}"
            body = await self._get("search_by_date", {
                **params, "numericFilters": numeric, "hitsPerPage": str(MAX_HITS),
            })
            hits = body["hits"]
            for hit in hits:
                found.setdefault(str(hit.get("objectID")), hit)
            # Done when Algolia says this was everything, or — when it does not
            # say — when the answer came back short of the cap. A missing count
            # read as zero would stop at the first thousand, and the cursor
            # would move past the rest for good.
            total = body.get("nbHits")
            if not hits or (len(hits) >= int(total) if isinstance(total, int | float)
                            else len(hits) < MAX_HITS):
                return list(found.values())
            oldest = min(int(hit.get("created_at_i") or 0) for hit in hits)
            if upper is not None and oldest >= upper:
                # A thousand hits in one second: narrowing cannot get past it.
                log.warning("%d hits share %d, the rest of them cannot be reached",
                            len(hits), oldest)
                return list(found.values())
            upper = oldest
        log.warning(
            "stopped after %d requests with hits still unread — lower HN_MAX_AGE",
            MAX_REQUESTS,
        )
        return list(found.values())

    async def _get(self, path: str, params: dict[str, str]) -> dict:
        delay = RETRY_BASE
        last: HNError | None = None
        attempt = 0
        for attempt in range(self._retries + 1):
            try:
                return await self._attempt(path, params)
            except HNError as exc:
                self.errors[exc.kind] += 1
                if isinstance(exc, HNFatal):
                    raise
                last = exc
                wait = exc.retry_after or delay
                if attempt == self._retries or wait > RETRY_MAX:
                    break
                log.warning("%s — retrying in %.0fs (%d/%d)",
                            exc, wait, attempt + 1, self._retries)
                await asyncio.sleep(wait)
                delay = min(delay * 2, RETRY_MAX)
        gave_up = HNError(
            f"giving up after {attempt + 1} attempts: {last}",
            kind=last.kind if last else None, status=last.status if last else None,
        )
        gave_up.retry_after = last.retry_after if last else None
        raise gave_up

    async def _attempt(self, path: str, params: dict[str, str]) -> dict:
        if self._session is None:
            raise RuntimeError("use Algolia as an async context manager")
        try:
            async with self._session.get(f"{BASE}/{path}", params=params) as resp:
                body = await resp.text()
                self.raise_for_status(resp.status, resp.headers, body)
        except (TimeoutError, aiohttp.ClientError, UnicodeDecodeError) as exc:
            raise HNError(
                f"{type(exc).__name__}: {exc}",
                kind="timeout" if isinstance(exc, TimeoutError) else "net",
            ) from exc
        return parse(body)

    @staticmethod
    def raise_for_status(status: int, headers, body: str) -> None:
        if status < 400:
            return
        detail = body.strip()[:300]
        # 429 is the rate limit, 5xx is Algolia having a moment and 408 is the
        # same request again in as many words. Every other 4xx is a request it
        # will never answer, however long it is left.
        if status in (408, 429) or status >= 500:
            kind = "timeout" if status == 408 else "429" if status == 429 else "5xx"
            exc = HNError(f"HTTP {status}: {detail}", kind=kind, status=status)
            try:
                # Clamped at the bottom only: a negative header would turn the
                # backoff into a spin, and the top is not ours to shorten.
                exc.retry_after = max(0.0, float(headers.get("Retry-After") or ""))
            except ValueError:
                pass
            raise exc
        raise HNFatal(f"HTTP {status}: {detail}", status=status)
