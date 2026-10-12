"""Reddit's own Atom feed: `/r/<subs>/new.rss`, one listing for every subreddit.

No Reddit app, no OAuth refresh, no scraping service — the listing Reddit
publishes for feed readers is already the newest submissions with their bodies
whole, and `a+b+c` in the path is a multireddit, so three hundred subreddits are
still one listing, read a page of 100 at a time (`after=`). Measured: a page
reaches 44.9h back on the two busiest job subreddits, ~9h on ten of them and
~30 min on 197; Reddit read 300 names in one URL whole, and served 3000
entries of 299 of them without reaching an end (2026-10-11). The adapter turns
as many pages as a poll needs.

What it does have is throttling. Six requests a minute apart from the
production host all answered 200; the same from another address mixed 429s in,
with a `Retry-After`. A third address had an anonymous budget of one request
per window and said so only in `x-ratelimit-reset`, with no `Retry-After`
anywhere. Everything here is about telling that "later" apart from the
refusals no amount of waiting fixes.
"""

import asyncio
import html
import logging
import re
import ssl
import xml.etree.ElementTree as ET
from collections import Counter

import aiohttp

log = logging.getLogger(__name__)

BASE = "https://www.reddit.com"
ATOM = "{http://www.w3.org/2005/Atom}"
# Reddit's own ceiling on one listing: asking for more still returns 100.
MAX_LIMIT = 100

# One listing is ~1.4s from production. The ceiling is for a request that is
# not going to answer at all, not for a slow one.
TIMEOUT = 30.0
# Two attempts after the first, for a caller that wants the client to retry.
# The adapter does not: it asks with retries=0 and turns a failed page into a
# request of its own, REQUEST_GAP after the last — production answers 429 to
# anything much closer than a minute, and a retry inside that window is how a
# 429 becomes the anti-bot 403. Every attempt spends a slot out of that budget,
# so the cheapest retry is the one not made.
RETRIES = 2
# Backoff between attempts at a request that failed for a reason that may clear,
# for a caller that retries. 30s outlasts the 22s window production first saw:
# at 5s all three retries landed inside the window Reddit was still counting,
# which is how one 429 became the anti-bot 403 and then a restart loop.
RETRY_BASE = 30.0
# The longest wait a retry will sit through. A `Retry-After` beyond it is not
# clamped down to fit — entries() gives up and leaves the wait to the adapter's
# interval, because the request that would follow the clamp is the one Reddit
# just said not to make.
RETRY_MAX = 120.0


def _ssl_context() -> ssl.SSLContext:
    """A TLS context aiohttp has not stamped its own ALPN on.

    aiohttp builds its default context in `connector._make_ssl_context` and
    ends it with `set_alpn_protocols(("http/1.1",))` — it advertises exactly
    one protocol and nothing else. Reddit's edge refuses that handshake with
    the anti-bot 403 page before the request is ever read, which is why no
    header made any difference: measured from the production host, same IP and
    same User-Agent, curl (`h2,http/1.1`) and stdlib urllib (no ALPN at all)
    both answered 200 while aiohttp answered 403, and aiohttp wearing urllib's
    exact headers still answered 403. Passing a context built here keeps
    `_make_ssl_context` out of it, so no ALPN is offered and the feed loads.

    Not a browser impersonation and not a workaround for a rate limit: the
    throttle above is still real and the interval still has to respect it.
    """
    return ssl.create_default_context()


class RedditError(RuntimeError):
    """The fetch failed. Transient unless it is a RedditFatal.

    `kind` is what went wrong in one word — `429`, `antibot`, `timeout` — which
    is what the statistics file the attempt under; `status` is the HTTP status
    when there was one.
    """

    kind = "error"

    def __init__(self, message: str = "", *, kind: str | None = None,
                 status: int | None = None) -> None:
        super().__init__(message)
        if kind:
            self.kind = kind
        self.status = status


class RedditFatal(RedditError):
    """A subreddit that is gone or private, a path Reddit will not serve, a
    User-Agent it refuses.

    Retrying cannot fix any of these, so the caller is told to stop rather than
    ask the same rejected question every five minutes.
    """

    kind = "fatal"


# Tags that end a line of prose, and then all the rest. Worth the second regex:
# the body reaches a model, and "budget 2000 USDDM me" is a worse thing to hand
# it than a spare newline.
_BREAK = re.compile(r"<br\s*/?>|</(?:p|div|li|h[1-6]|blockquote|tr|pre)>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]*>")
_AROUND_BREAK = re.compile(r"[ \t]*\n[ \t]*")
_BLANK_RUN = re.compile(r"\n{3,}")


def plain(markup: str) -> str:
    """The post body as text.

    The tags come off before the entities do, and the order is the whole point:
    a client writing "budget &lt;$500, need &gt;2 years" reaches here as
    `&lt;$500, need &gt;` — unescape that first and `<$500, need >` is
    indistinguishable from markup, so the tag pattern eats the budget and the
    experience bar and delivers a shorter post that looks perfectly normal.
    """
    text = _TAG.sub("", _BREAK.sub("\n", markup))
    text = _AROUND_BREAK.sub("\n", html.unescape(text))
    return _BLANK_RUN.sub("\n\n", text).strip()


# The line Reddit closes every entry's content with: who posted it, to which
# subreddit, and two links. It is not the client's words, and it is the one
# part that differs when a client posts the same text to several subreddits —
# so with it in the text, the hash that folds a verbatim repost before stage 2
# (pipeline._collapse) never matched, and every copy was billed and sent as a
# card of its own. Only at the very end, so a body that quotes the words keeps
# them.
_SIGNATURE = re.compile(
    r"submitted by\s+/?u/\S+(?:\s+to\s+/?r/\S+)?\s*(?:\[link\]\s*)?(?:\[comments\]\s*)?")


def unsigned(text: str) -> str:
    """The body without Reddit's "submitted by /u/… to r/… [link] [comments]"."""
    at = text.rfind("submitted by")
    return text[:at].rstrip() if at >= 0 and _SIGNATURE.fullmatch(text, at) else text


def _text(entry: ET.Element, path: str) -> str:
    found = entry.find(path)
    return (found.text or "").strip() if found is not None else ""


def _row(entry: ET.Element) -> dict:
    """One Atom entry as a row, in the spelling normalize() already reads."""
    # `rel` is absent on the permalink and set on everything else a media post
    # may carry, and the operator has to be able to answer in the thread.
    link = next(
        (el for el in entry.iterfind(f"{ATOM}link") if el.get("rel", "alternate") == "alternate"),
        None,
    )
    category = entry.find(f"{ATOM}category")
    return {
        # "t3_1abc2de" — normalize() drops the kind prefix.
        "id": _text(entry, f"{ATOM}id"),
        "title": _text(entry, f"{ATOM}title"),
        # The selftext whole, not the truncated preview a listing API returns.
        "body": unsigned(plain(_text(entry, f"{ATOM}content"))),
        # `published` is when the post was written. `updated` moves when it is
        # edited, and an edit is not a new order.
        "created_utc": _text(entry, f"{ATOM}published"),
        # "/u/someclient", which normalize() already understands.
        "author": _text(entry, f"{ATOM}author/{ATOM}name"),
        "permalink": link.get("href", "") if link is not None else "",
        # Which subreddit this one came from. On a multireddit the feed's own
        # category is the whole set, so only the entry's is any use.
        "subreddit": category.get("term", "") if category is not None else "",
    }


def parse(body: str) -> list[dict]:
    """The feed as rows, or a transient error if it is not a feed at all."""
    try:
        feed = ET.fromstring(body)
    except ET.ParseError as exc:
        # Reddit answers 200 with an HTML page when it would rather not serve
        # the listing, so a body that will not parse is triage, not a crash.
        raise RedditError(
            f"not an Atom feed: {exc}; body starts {body.strip()[:120]!r}", kind="notfeed"
        ) from exc
    if feed.tag != f"{ATOM}feed":
        # A block page that happens to be well-formed parses without
        # complaint, and would otherwise be indistinguishable from a subreddit
        # with nothing new in it — for ever, and quietly.
        raise RedditError(f"not an Atom feed: root element {feed.tag!r}", kind="notfeed")
    return [_row(entry) for entry in feed.iterfind(f"{ATOM}entry")]


class Reddit:
    """One multireddit listing, read over and over. Owns its HTTP session.

    `subreddits` may be reassigned between reads: the list is the operator's
    and changes from the bot, and one session serves whatever it is now.
    """

    def __init__(
        self,
        subreddits: tuple[str, ...] | list[str] = (),
        *,
        user_agent: str,
        limit: int = MAX_LIMIT,
        retries: int = RETRIES,
        follow_redirects: bool = True,
    ) -> None:
        self.subreddits = tuple(subreddits)
        self._params = {"limit": str(min(max(limit, 1), MAX_LIMIT))}
        self._user_agent = user_agent
        self._retries = max(0, retries)
        # Off for a probe: Reddit answers a subreddit that does not exist by
        # sending the caller to its search page, and following that lands on an
        # HTML 200 which reads as a throttle rather than as "no such thing".
        self._follow = follow_redirects
        self._session: aiohttp.ClientSession | None = None
        # Every failed attempt by kind, retries included — a 429 the backoff
        # sat out is still a 429 the budget was spent on. The caller drains it.
        self.errors: Counter[str] = Counter()

    @property
    def url(self) -> str:
        return f"{BASE}/r/{'+'.join(self.subreddits)}/new.rss"

    async def __aenter__(self) -> "Reddit":
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            headers={"User-Agent": self._user_agent},
            # The session owns this connector, so closing the session in
            # __aexit__ closes it too.
            connector=aiohttp.TCPConnector(ssl=_ssl_context()),
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def entries(self, after: str = "") -> list[dict]:
        """The newest submissions across every subreddit named, with retries.

        `after` is an entry's id, `t3_…`: the page below it. Reddit answers an
        id that is no longer in the listing — removed, deleted — with an empty
        page, the same as the end of it.
        """
        delay = RETRY_BASE
        last: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                return parse(await self._attempt(after))
            except RedditError as exc:
                self.errors[exc.kind] += 1
                if isinstance(exc, RedditFatal):
                    raise
                last = exc
                # Reddit knows how long its own throttle lasts; our backoff is
                # only what to do when it does not say.
                wait = getattr(exc, "retry_after", None) or delay
                if attempt == self._retries or wait > RETRY_MAX:
                    # Out of attempts, or Reddit named a break longer than a
                    # retry can sit through. Asking again inside a window we
                    # were explicitly told about is how a 429 became the
                    # anti-bot 403 in the first place, so the wait is left to
                    # the adapter's interval instead of shortened to fit here.
                    break
                log.warning(
                    "%s — retrying in %.0fs (%d/%d)",
                    exc, wait, attempt + 1, self._retries,
                )
                await asyncio.sleep(wait)
                delay = min(delay * 2, RETRY_MAX)
        # `attempt + 1`, not `self._retries + 1`: a wait Reddit named stops the
        # loop early, and claiming three tries when one was made is a lie the
        # operator reads straight out of the log.
        gave_up = RedditError(
            f"giving up after {attempt + 1} attempts: {last}",
            kind=last.kind if last else None, status=last.status if last else None,
        )
        # A wait Reddit named and no retry could sit through is still owed:
        # whoever asks next — the next poll, an /add check — has to know it.
        if (retry_after := getattr(last, "retry_after", None)) is not None:
            gave_up.retry_after = retry_after  # type: ignore[attr-defined]
        raise gave_up

    async def _attempt(self, after: str = "") -> str:
        if self._session is None:
            raise RuntimeError("use Reddit as an async context manager")
        params = {**self._params, "after": after} if after else self._params
        try:
            async with self._session.get(
                self.url, params=params, allow_redirects=self._follow
            ) as resp:
                body = await resp.text()
                self._raise_for_status(resp, body)
                return body
        except (TimeoutError, aiohttp.ClientError, UnicodeDecodeError) as exc:
            # A dropped connection, a request that outlived the ceiling, or a
            # body that is not the encoding it claims. All are worth another
            # go, and none of them should reach the supervisor as a fatal.
            raise RedditError(
                f"{type(exc).__name__}: {exc}",
                kind="timeout" if isinstance(exc, TimeoutError) else "net",
            ) from exc

    @staticmethod
    def _raise_for_status(resp: aiohttp.ClientResponse, body: str) -> None:
        if 300 <= resp.status < 400:
            # Only seen with redirects off, which only a probe turns off: the
            # listing moved somewhere that is not this subreddit's feed.
            location = resp.headers.get("Location", "")
            moved = RedditFatal(
                f"HTTP {resp.status}: redirected to {location or '?'}",
                kind="redirect", status=resp.status,
            )
            moved.location = location  # type: ignore[attr-defined]
            raise moved
        if resp.status < 400:
            return
        detail = body.strip()[:300]
        # 429 is the throttle and 5xx is Reddit having a moment; 408 says the
        # same request again in as many words. 403 is two different answers
        # wearing one status: the anti-bot wall is Reddit's own HTML page and
        # clears like any throttle, while a subreddit that is gone, private or
        # misspelled refuses in JSON. The body is what tells them apart, and it
        # has to: retrying every 403 would hide a misspelled subreddit for
        # ever. Every other 4xx is the path or the User-Agent, which waiting
        # does not change.
        antibot = resp.status == 403 and body.lstrip().startswith("<")
        if resp.status in (408, 429) or resp.status >= 500 or antibot:
            kind = ("antibot" if antibot else "timeout" if resp.status == 408
                    else "429" if resp.status == 429 else "5xx")
            exc = RedditError(f"HTTP {resp.status}: {detail}", kind=kind, status=resp.status)
            # Retry-After first — it is about this request — and the rate-limit
            # reset behind it, because the anonymous bucket sends only that one.
            # Retry-After may also be an HTTP date, which Reddit does not send;
            # falling through to the reset costs nothing and covers it.
            for raw in (resp.headers.get("Retry-After"), resp.headers.get("x-ratelimit-reset")):
                try:
                    # Clamped at the bottom only: a negative header would turn
                    # the backoff into a spin. The top is not ours to shorten —
                    # clamping a ten-minute ban down to RETRY_MAX and knocking
                    # again is exactly the request Reddit said not to make.
                    # entries() stops on a wait it cannot honour instead.
                    exc.retry_after = max(0.0, float(raw or ""))  # type: ignore[attr-defined]
                except ValueError:
                    continue
                break
            raise exc
        raise RedditFatal(f"HTTP {resp.status}: {detail}", status=resp.status)
