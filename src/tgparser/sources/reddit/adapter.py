"""Reddit, straight off its own Atom feeds. r/forhire by default.

Nothing about the selection is Reddit-specific: posts go into the same queue
the Telegram chats feed, so they meet the same stage-1 classifier, the same
strict stage-2 gate and the same dedup. The adapter's whole job is to turn a
feed entry into a Post and to be patient with a throttled listing.
"""

import asyncio
import logging
import os
import re
from datetime import datetime

from ...core import registry
from ...core.models import Post
from ...core.registry import Sink
from .rss import BASE, MAX_LIMIT, Reddit, RedditError, RedditFatal

log = logging.getLogger(__name__)

NAME = "reddit"

# What this identifies itself as to Reddit. Reddit throttles an anonymous-
# looking caller harder than a named one and refuses some User-Agents outright,
# so this is a working default and not a good one: put your own contact in
# REDDIT_USER_AGENT.
DEFAULT_USER_AGENT = "tg-parser/0.1 (+https://github.com/nightloom-dev/tg-parser)"


def _subreddit_name(raw: str) -> str:
    """'forhire', 'r/forhire', '/r/forhire/' and the full URL all mean one thing.

    Case-folded, because both sides of the source key have to agree: the feed
    spells the subreddit the way its owner capitalised it — `category
    term="ProgrammingBuddies"` — and the configuration spells it however it was
    typed. Two spellings would mean `/list` naming a feed `/stats` never files
    anything under. `reddit:forhire` is unchanged by it, so the claim ledger
    carries over untouched.
    """
    name = raw.strip().strip("/").lower()
    for prefix in ("https://", "http://", "www.reddit.com/", "reddit.com/", "old.reddit.com/"):
        name = name.removeprefix(prefix)
    name = name.strip("/").removeprefix("r/")
    return name.split("/")[0]


def _subreddits(raw: str) -> tuple[str, ...]:
    """`forhire+slavelabour`, or the same names separated by commas or spaces.

    Several subreddits cost one request, not one each: Reddit reads `a+b+c` in
    the path as a multireddit and answers with the merged listing. Duplicates
    are dropped — the same name twice would be in the URL twice.
    """
    names = (_subreddit_name(part) for part in re.split(r"[+,\s]+", raw))
    return tuple(dict.fromkeys(name for name in names if name))


# --- settings ----------------------------------------------------------------
SUBREDDITS = _subreddits(os.environ.get("REDDIT_SUBREDDIT", "forhire"))
# Seconds between polls. The feed is free however often it is read, so this is
# no longer a bill — it is only how late an order may reach the operator.
INTERVAL = float(os.environ.get("REDDIT_INTERVAL", "300"))
# Entries per request. Reddit's ceiling is 100, and 100 is 45h of the two
# busiest job subreddits or ~9h of ten of them: a wide margin over the interval
# above, which is what a restart after an outage spends.
LIMIT = int(os.environ.get("REDDIT_LIMIT", "100"))
USER_AGENT = os.environ.get("REDDIT_USER_AGENT", "").strip() or DEFAULT_USER_AGENT

# Field names are ours now — one feed, one shape — but a stored `raw` from an
# older run is replayed through here too, so the alternatives stay.
_ID_KEYS = ("id", "parsedId", "postId")
_TEXT_KEYS = ("body", "text", "selftext", "content", "description")
# permalink first, deliberately: on a link submission the outbound target ends
# up in `url` and the thread in `permalink`, and the thread is what the
# operator has to open to answer. It is also what `orders.links` stores and
# compares, so getting it wrong makes one order look like two.
_URL_KEYS = ("permalink", "url", "link", "postUrl")
_AUTHOR_KEYS = ("username", "author", "userName", "authorName")
_TIME_KEYS = ("createdAt", "created_utc", "createdUtc", "created", "date", "timestamp")

# The post id inside any reddit permalink: /r/<sub>/comments/<id>/<slug>.
_ID_IN_URL = re.compile(r"/comments/([a-z0-9]+)", re.IGNORECASE)
# And the subreddit in front of it.
_SUB_IN_URL = re.compile(r"/r/([a-z0-9_]+)", re.IGNORECASE)

# Rows that are not submissions. A deny-list rather than an allow-list: an
# allow-list that misses the local spelling drops every row while reporting a
# cheerful "0 new of 100 fetched".
_SKIP_KINDS = ("comment", "user", "profile", "community", "subreddit")


def _first(item: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _absolute(url: str) -> str:
    return f"{BASE}{url}" if url.startswith("/") else url


def _timestamp(item: dict) -> int:
    for key in _TIME_KEYS:
        value = item.get(key)
        if isinstance(value, int | float) and value > 0:
            return int(value)
        if isinstance(value, str) and value.strip():
            try:
                return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
            except ValueError:
                continue
    return 0


def _external_id(item: dict, url: str) -> str:
    """Reddit's own id for the post, without the `t3_` kind prefix.

    Stripping it matters: the feed spells the id with it and a permalink
    without, and the claim ledger would deliver the same post twice.
    """
    raw = _first(item, _ID_KEYS)
    if raw:
        return raw.removeprefix("t3_")
    if match := _ID_IN_URL.search(url):
        return match.group(1)
    return ""


def _subreddit_of(item: dict, url: str) -> str:
    """Which subreddit this entry came from, which is not the configured set.

    One request covers every subreddit at once, so this is what keeps
    `Post.source` the feed a post was actually found in — the statistics that
    decide whether a subreddit is worth reading are per-feed.
    """
    if raw := _first(item, ("subreddit",)):
        return _subreddit_name(raw)
    if match := _SUB_IN_URL.search(url):
        return match.group(1).lower()
    # Neither the entry nor its link says. Guessing keeps the post, but the
    # guess is also a claim key: if the same post arrives later with its
    # category present it is filed under a different source and delivered
    # twice, and that is worth a line in the log rather than silence.
    fallback = SUBREDDITS[0] if SUBREDDITS else ""
    log.warning("reddit: entry names no subreddit, filing it under r/%s: %s",
                fallback, str(item)[:200])
    return fallback


def normalize(item: dict) -> Post | None:
    """One feed entry as a Post, or None if it is not a post worth reading."""
    # A `new.rss` listing is submissions only, but a replayed row need not be.
    kind = str(item.get("dataType") or item.get("type") or "post").lower()
    if any(skip in kind for skip in _SKIP_KINDS):
        return None

    title = _first(item, ("title",))
    body = _first(item, _TEXT_KEYS)
    # On r/forhire the title carries the tag and the headline — "[Hiring] Django
    # dev for a 3-week build" — and plenty of posts say everything there, so it
    # is part of the text the models read, not metadata.
    text = f"{title}\n\n{body}".strip() if title else body
    if not text:
        return None

    url = _absolute(_first(item, _URL_KEYS))
    external_id = _external_id(item, url)
    if not external_id:
        log.warning("reddit: entry with no usable id, skipped: %s", str(item)[:200])
        return None

    author = _first(item, _AUTHOR_KEYS)
    if author and not author.startswith("u/"):
        author = f"u/{author.removeprefix('/u/')}"

    subreddit = _subreddit_of(item, url)
    return Post(
        source=f"{NAME}:{subreddit}",
        external_id=external_id,
        text=text,
        url=url or f"{BASE}/r/{subreddit}/comments/{external_id}/",
        author=author or None,
        created_at=_timestamp(item),
        # A reddit submission stands on its own; there is no preceding chatter
        # for stage 2 to read.
        context=(),
        raw=item,
    )


class RedditSource:
    name = NAME

    def __init__(self) -> None:
        # Checked once, against the first listing that arrives. A subreddit
        # that is misspelled, private or banned is simply absent from a
        # multireddit — the other members keep the counts looking healthy, and
        # nothing else would ever say that one of the feeds is not a feed.
        self._unseen: set[str] | None = set(SUBREDDITS)
        # When the next poll may start, on the loop's own clock. It lives on
        # the source and not inside run() because supervise() keeps this object
        # across restarts, and a restart is precisely when the interval has to
        # survive. Zero means "never polled", so a cold start is immediate.
        self._next_poll = 0.0

    def validate(self) -> None:
        # Checked against the values this module actually holds, not against the
        # environment as it stands now: everything here is read at import, so
        # validating the live environment could pass while the adapter runs on
        # something else.
        if not SUBREDDITS:
            raise SystemExit("REDDIT_SUBREDDIT is empty")
        if not 1 <= LIMIT <= MAX_LIMIT:
            # Checked rather than clamped: a 500 in the environment means
            # somebody expects 500 posts, and they are not coming.
            raise SystemExit(
                f"REDDIT_LIMIT={LIMIT} is outside 1..{MAX_LIMIT}, which is Reddit's"
                " own ceiling on one listing"
            )

    def titles(self) -> dict[str, str]:
        return {f"{NAME}:{sub}": f"r/{sub}" for sub in SUBREDDITS}

    def describe(self) -> list[str]:
        return [
            f"👽 r/{sub} · <code>{NAME}:{sub}</code> · раз в {INTERVAL:.0f}с"
            for sub in SUBREDDITS
        ]

    def legend(self) -> list[str]:
        return ["👽 reddit через RSS — настраивается в .env, не командами"]

    async def run(self, sink: Sink) -> None:
        async with Reddit(SUBREDDITS, user_agent=USER_AGENT, limit=LIMIT) as api:
            log.info("reddit: reading %s every %.0fs", api.url, INTERVAL)
            while True:
                # The interval is counted from the last poll, not from the last
                # start. A fatal is meant to reach the supervisor, and the
                # supervisor brings the source back in RESTART_MIN=5s — with
                # the poll ahead of the sleep, a dead subreddit was asked about
                # every five seconds for ever and INTERVAL never arrived.
                # Fixed here rather than in supervise(): the mailbox swallows
                # its own failures and Telegram is event-driven, so neither has
                # a polling interval for a shared restart delay to respect.
                loop = asyncio.get_running_loop()
                if loop.time() < self._next_poll:
                    await asyncio.sleep(self._next_poll - loop.time())
                self._next_poll = loop.time() + INTERVAL
                await self._poll(api, sink)

    async def _poll(self, api: Reddit, sink: Sink) -> None:
        try:
            items = await api.entries()
        except RedditFatal:
            # The subreddit, the path or the User-Agent is wrong. Let it reach
            # the supervisor: it logs the whole thing and backs off, rather than
            # this loop asking the same rejected question every five minutes.
            raise
        except RedditError as exc:
            # Already retried inside the client, Retry-After and all. One quiet
            # interval and again.
            log.error("reddit: fetch failed, retrying at the next interval: %s", exc)
            return

        # The listing arrived, which is the only thing "reddit is alive" can
        # mean here — a quiet subreddit answers with the same 200 as a busy one.
        registry.beat(NAME)
        fresh, usable = 0, 0
        found: set[str] = set()
        for item in items:
            try:
                post = normalize(item)
            except Exception:
                log.exception("reddit: could not read an entry, skipped")
                continue
            if post is None:
                continue
            usable += 1
            found.add(post.source.split(":", 1)[1])
            if await sink(post):
                fresh += 1
        log.info("reddit: %d new of %d fetched from %s", fresh, len(items), api.url)
        if self._unseen is not None and items:
            missing = self._unseen - found
            if missing:
                log.warning(
                    "reddit: %d entries and not one from r/%s — a misspelled, private"
                    " or banned subreddit looks exactly like a quiet one from here",
                    len(items), ", r/".join(sorted(missing)),
                )
            # Asked once: after this the operator either knows or the subreddit
            # is simply slow, and a warning every five minutes is one nobody reads.
            self._unseen = None
        if items and not usable:
            # Every entry rejected is what a changed feed looks like, and it is
            # otherwise indistinguishable from a quiet subreddit.
            log.warning(
                "reddit: none of the %d entries from %s looked like a post — check the"
                " feed's shape. First entry: %s",
                len(items), api.url, str(items[0])[:300],
            )


def build() -> RedditSource:
    return RedditSource()
