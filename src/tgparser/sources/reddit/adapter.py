"""Reddit, through an Apify actor. One subreddit, r/forhire by default.

Nothing about the selection is Reddit-specific: posts go into the same queue
the Telegram chats feed, so they meet the same stage-1 classifier, the same
strict stage-2 gate and the same dedup. The adapter's whole job is to turn a
scraped row into a Post and to be patient with Apify.
"""

import asyncio
import json
import logging
import os
import re
from datetime import datetime

from ...core.models import Post
from ...core.registry import Sink
from .apify import Apify, ApifyError, ApifyFatal

log = logging.getLogger(__name__)

NAME = "reddit"


def _subreddit_name(raw: str) -> str:
    """'forhire', 'r/forhire', '/r/forhire/' and the full URL all mean one thing."""
    name = raw.strip().strip("/")
    for prefix in ("https://", "http://", "www.reddit.com/", "reddit.com/", "old.reddit.com/"):
        name = name.removeprefix(prefix)
    name = name.strip("/").removeprefix("r/")
    return name.split("/")[0]


# --- settings ----------------------------------------------------------------
SUBREDDIT = _subreddit_name(os.environ.get("REDDIT_SUBREDDIT", "forhire"))
# Seconds between scrapes. r/forhire runs at a few posts an hour, so five
# minutes is already ahead of it and every scrape is an actor run that is
# billed.
INTERVAL = float(os.environ.get("REDDIT_INTERVAL", "300"))
# Posts to ask for per scrape. Comfortably more than one interval's worth, so a
# burst is not missed; the claim ledger throws the repeats away for free.
LIMIT = int(os.environ.get("REDDIT_LIMIT", "50"))

APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "")
APIFY_ACTOR_ID = os.environ.get("APIFY_ACTOR_ID", "trudax~reddit-scraper-lite")
APIFY_TIMEOUT = float(os.environ.get("APIFY_TIMEOUT", "180"))
APIFY_RETRIES = int(os.environ.get("APIFY_RETRIES", "3"))
# Raw JSON handed to the actor instead of the default below. Actors do not
# share an input schema, so switching to another scraper is a matter of this
# variable rather than of this file.
APIFY_INPUT = os.environ.get("APIFY_INPUT", "")

SOURCE = f"{NAME}:{SUBREDDIT}"

# Field names differ between scrapers, and even between versions of one. Trying
# a few costs nothing and saves a rewrite every time an actor is swapped.
_ID_KEYS = ("id", "parsedId", "postId")
_TEXT_KEYS = ("body", "text", "selftext", "content", "description")
# permalink first, deliberately: on a link submission most scrapers put the
# outbound target in `url` and the thread in `permalink`, and the thread is what
# the operator has to open to answer. It is also what `orders.links` stores and
# compares, so getting it wrong makes one order look like two.
_URL_KEYS = ("permalink", "url", "link", "postUrl")
_AUTHOR_KEYS = ("username", "author", "userName", "authorName")
_TIME_KEYS = ("createdAt", "created_utc", "createdUtc", "created", "date", "timestamp")

# The post id inside any reddit permalink: /r/<sub>/comments/<id>/<slug>.
_ID_IN_URL = re.compile(r"/comments/([a-z0-9]+)", re.IGNORECASE)

# Rows that are not submissions. A deny-list rather than an allow-list: actors
# disagree about what to call a post ("post", "submission", "t3", nothing at
# all), and an allow-list that misses the local spelling drops every row while
# reporting a cheerful "0 new of 50 fetched".
_SKIP_KINDS = ("comment", "user", "profile", "community", "subreddit")


def _first(item: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _absolute(url: str) -> str:
    return f"https://www.reddit.com{url}" if url.startswith("/") else url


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

    Stripping it matters: two actors describing the same post disagree about
    whether to include it, and the claim ledger would then deliver it twice.
    """
    raw = _first(item, _ID_KEYS)
    if raw:
        return raw.removeprefix("t3_")
    if match := _ID_IN_URL.search(url):
        return match.group(1)
    return ""


def normalize(item: dict) -> Post | None:
    """One scraped row as a Post, or None if it is not a post worth reading."""
    # Most scrapers can return comments and user profiles in the same dataset.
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
        log.warning("reddit: row with no usable id, skipped: %s", str(item)[:200])
        return None

    author = _first(item, _AUTHOR_KEYS)
    if author and not author.startswith("u/"):
        author = f"u/{author.removeprefix('/u/')}"

    return Post(
        source=SOURCE,
        external_id=external_id,
        text=text,
        url=url or f"https://www.reddit.com/r/{SUBREDDIT}/comments/{external_id}/",
        author=author or None,
        created_at=_timestamp(item),
        # A reddit submission stands on its own; there is no preceding chatter
        # for stage 2 to read.
        context=(),
        raw=item,
    )


class RedditSource:
    name = NAME

    def validate(self) -> None:
        # Checked against the value this module actually holds, not against the
        # environment as it stands now: everything here is read at import, so
        # validating the live environment could pass while the adapter runs on
        # an empty token.
        if not APIFY_TOKEN:
            raise SystemExit("missing required env var: APIFY_TOKEN")
        if not APIFY_ACTOR_ID.strip():
            raise SystemExit("APIFY_ACTOR_ID is empty: there is no actor to run")
        if not SUBREDDIT:
            raise SystemExit("REDDIT_SUBREDDIT is empty")
        if APIFY_INPUT:
            try:
                parsed = json.loads(APIFY_INPUT)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"APIFY_INPUT is not valid JSON: {exc}") from exc
            if not isinstance(parsed, dict):
                raise SystemExit("APIFY_INPUT must be a JSON object")

    def titles(self) -> dict[str, str]:
        return {SOURCE: f"r/{SUBREDDIT}"}

    def describe(self) -> list[str]:
        return [f"👽 r/{SUBREDDIT} · <code>{SOURCE}</code> · раз в {INTERVAL:.0f}с"]

    def legend(self) -> list[str]:
        return ["👽 reddit через Apify — настраивается в .env, не командами"]

    def actor_input(self) -> dict:
        if APIFY_INPUT:
            return json.loads(APIFY_INPUT)
        return {
            "startUrls": [{"url": f"https://www.reddit.com/r/{SUBREDDIT}/new/"}],
            "maxItems": LIMIT,
            "maxPostCount": LIMIT,
            "sort": "new",
            # Comments are answers to an order, not orders. Paying a model to
            # read them would be paying twice for the same post.
            "skipComments": True,
            "searchPosts": True,
            "searchComments": False,
            "searchCommunities": False,
            "searchUsers": False,
        }

    async def run(self, sink: Sink) -> None:
        actor_input = self.actor_input()
        async with Apify(
            APIFY_TOKEN, APIFY_ACTOR_ID, run_timeout=APIFY_TIMEOUT, retries=APIFY_RETRIES
        ) as api:
            log.info("reddit: reading r/%s every %.0fs via %s", SUBREDDIT, INTERVAL, APIFY_ACTOR_ID)
            while True:
                await self._scrape(api, sink, actor_input)
                await asyncio.sleep(INTERVAL)

    async def _scrape(self, api: Apify, sink: Sink, actor_input: dict) -> None:
        try:
            items = await api.dataset_items(actor_input)
        except ApifyFatal:
            # The token, the actor or the input is wrong. Let it reach the
            # supervisor: it logs the whole thing and backs off, rather than
            # this loop asking the same rejected question every five minutes.
            raise
        except ApifyError as exc:
            # Already retried inside the client. One quiet interval and again.
            log.error("reddit: scrape failed, retrying at the next interval: %s", exc)
            return

        fresh, usable = 0, 0
        for item in items:
            try:
                post = normalize(item)
            except Exception:
                log.exception("reddit: could not read a row, skipped")
                continue
            if post is None:
                continue
            usable += 1
            if await sink(post):
                fresh += 1
        log.info("reddit: %d new of %d fetched from r/%s", fresh, len(items), SUBREDDIT)
        if items and not usable:
            # Every row rejected is what swapping to an actor with a different
            # output shape looks like, and it is otherwise indistinguishable
            # from a quiet subreddit.
            log.warning(
                "reddit: none of the %d rows from %s looked like a post — check the"
                " actor's output shape. First row: %s",
                len(items), APIFY_ACTOR_ID, str(items[0])[:300],
            )


def build() -> RedditSource:
    return RedditSource()
