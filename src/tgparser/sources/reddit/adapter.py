"""Reddit, straight off its own Atom feeds.

Nothing about the selection is Reddit-specific: posts go into the same queue
the Telegram chats feed, so they meet the same stage-1 classifier, the same
strict stage-2 gate and the same dedup. The adapter's job is to turn a feed
entry into a Post, to be patient with a throttled listing, and to keep the
subreddit list the operator manages from the bot — /add r/x, /remove r/x — in
the database, where a change needs no restart and survives one.
"""

import asyncio
import contextlib
import html
import logging
import os
import re
import time
from datetime import datetime

from ...core import notify, pipeline, registry, store
from ...core.config import tz
from ...core.models import Post
from ...core.registry import Sink
from . import store as reddit_store
from .rss import BASE, MAX_LIMIT, TIMEOUT, Reddit, RedditError, RedditFatal

log = logging.getLogger(__name__)

NAME = "reddit"

# What this identifies itself as to Reddit. Reddit throttles an anonymous-
# looking caller harder than a named one and refuses some User-Agents outright,
# so this is a working default and not a good one: put your own contact in
# REDDIT_USER_AGENT.
DEFAULT_USER_AGENT = "tg-parser/0.1 (+https://github.com/nightloom-dev/tg-parser)"


def _subreddit_name(raw: str) -> str:
    """'forhire', 'r/forhire', '/r/forhire/', 'reddit:forhire' and the full URL
    all mean one thing.

    Case-folded, because both sides of the source key have to agree: the feed
    spells the subreddit the way its owner capitalised it — `category
    term="ProgrammingBuddies"` — and /add spells it however it was typed. Two
    spellings would mean `/list` naming a feed `/stats` never files anything
    under. `reddit:forhire` is unchanged by it, so the claim ledger carries over
    untouched.
    """
    name = raw.strip().strip("/").lower().removeprefix(f"{NAME}:")
    for prefix in ("https://", "http://", "www.reddit.com/", "reddit.com/",
                   "old.reddit.com/", "new.reddit.com/"):
        name = name.removeprefix(prefix)
    name = name.strip("/").removeprefix("r/")
    return name.split("/")[0]


# Reddit's own rule for a name: letters, digits and underscores, never leading
# with an underscore. 3..21 for anything created today; a handful of old ones
# (r/de) are two letters long, and refusing them would be a bug of ours.
_VALID_NAME = re.compile(r"^[a-z0-9][a-z0-9_]{1,20}$")

# --- settings ----------------------------------------------------------------
# The least time between any two requests to Reddit — a page of a poll and an
# /add check alike. Production's anonymous budget answers 429 to anything much
# closer than a minute, and a check that lands inside a poll's window is a 429
# and a refusal the admin did nothing to earn.
REQUEST_GAP = 75.0
# Seconds between polls: how late an order may reach the operator. A poll is at
# least one of the requests Reddit allows about once a minute, and /add checks
# share them, so anything under two of them reads as two — raised, with a word
# in the log, rather than refused: an .env written when a poll was one request
# must not keep the whole bot from starting.
_INTERVAL_SET = float(os.environ.get("REDDIT_INTERVAL", "300"))
INTERVAL = max(_INTERVAL_SET, 2 * REQUEST_GAP)
# Entries per page. Reddit's ceiling is 100. A poll turns as many pages as it
# takes to reach the last one, so a smaller page saves nothing and costs
# requests: anything under MIN_LIMIT reads as MIN_LIMIT, the same way.
MIN_LIMIT = 50
_LIMIT_SET = int(os.environ.get("REDDIT_LIMIT", "100"))
LIMIT = MIN_LIMIT if 1 <= _LIMIT_SET < MIN_LIMIT else _LIMIT_SET
USER_AGENT = os.environ.get("REDDIT_USER_AGENT", "").strip() or DEFAULT_USER_AGENT
# Oldest post, in seconds, that is still read as new. A quiet subreddit's
# listing reaches months back, and a claim in `seen` is kept only a week
# (store.CLAIM_KEEP): past that the same old post would be claimed, billed and
# delivered all over again. Also the most a restart after an outage recovers.
MAX_AGE = int(os.environ.get("REDDIT_MAX_AGE", str(3 * 86400)))
# One multireddit carries every subreddit, and every one of them adds to how
# fast its pages turn over: one page is ~9h of ten job subreddits, and ~30
# minutes of 197 — the job subreddits plus big general ones like r/ChatGPT and
# r/programming (measured 2026-10-01). Measured again at this ceiling on
# 2026-10-11: Reddit read a URL of 300 names, 3.3 KB, whole — r/AskReddit, put
# 300th, filled the first page — and served 299 of them 30 pages deep, 3000
# entries and ~27h, without reaching an end. The URL would be ~6.6 KB if every
# name were 21 characters long.
MAX_SUBS = 300
# How long an /add check waits for its turn before it gives up and says "not
# now": long enough to queue behind a poll's page that is sitting out its gap —
# the rest of that gap, the page itself, and a gap of its own — so that only a
# wait Reddit named turns it away.
PROBE_PATIENCE = 2 * REQUEST_GAP + TIMEOUT
# How long a poll waits for its turn. A wait Reddit named that is longer fails
# the poll, rather than sleep through the hour that STALE_AFTER is about; the
# next poll asks again.
POLL_PATIENCE = INTERVAL
# How deep a poll reads. Reddit itself served 3000 entries of 299 subreddits,
# ~27h, and had more (measured 2026-10-11), so the depth is ours to choose, and
# it is two depths. Down to the mark — after a restart, a run of 429s, an
# outage — a poll reads up to CATCHUP_ENTRIES and stops there, and what lies
# below is lost and alerted like Reddit's floor: a day or so of 300 subreddits,
# 18–30h depending on how busy they are. Past the mark, the hourly sweep reads
# SWEEP_ENTRIES in all, twelve pages, as it always has; the narrow feed reads
# deeper where it matters (JOBS_DEPTH). The page backstop is the same depth in
# requests, at the 25 a page Reddit serves when it ignores `limit`.
CATCHUP_ENTRIES = 3000
SWEEP_ENTRIES = 1200
# Entries read before an end of the listing counts as Reddit's floor, with what
# lay below it lost. Short of that, an end is Reddit having a moment — the page
# after an entry and the pages after the two above it all empty — and the next
# poll reads from the top again rather than write anything off.
FLOOR_AT = 500
# Covered entries in a row, at the end of what a poll has read, for it to stop
# there: back among what the last complete poll read. In a row and more than
# one, because the listing is only nearly sorted: an entry minutes out of place
# is on most pages, and one written hours earlier has been seen at the top of
# one. A few of those must not end a poll above an unread stretch.
OVERLAP = 10
# Fewer will do where the listing itself ends: a few covered entries at its
# very end say the poll got back past the mark, with nothing left below.
TAIL = 3
# How long before the last complete poll began an entry has to be written to
# count as covered by it: a post is not in the listing the instant it is
# written, and the listing is minutes out of order here and there.
SLACK = 300
# Tries at one page before a poll gives up on it. Each is a turn of its own —
# REQUEST_GAP after the request before, and after any wait Reddit named — not
# a retry on the spot, which inside Reddit's window is a 429 that turns into
# the anti-bot wall. A wait Reddit names longer than PAGE_WAIT_MAX is not sat
# through inside the poll; the next poll waits it out.
PAGE_TRIES = 3
PAGE_WAIT_MAX = 120.0
# Earlier entries of a page to turn it at again when the page after its last
# entry comes back empty. Reddit answers an entry that has left the listing
# since — removed, deleted — with an empty page, the same as the end of the
# listing; an entry further up tells the two apart.
SPARE = 2
# Once an hour a poll reads on past the mark, to SWEEP_ENTRIES in all. A post
# that turns up below where polls stop — approved by a moderator hours after it
# was written, or from a subreddit missing from the merged listing for a while
# — is found no other way. Twelve pages an hour (SWEEP_ENTRIES), ~17h of 197
# subreddits and 7–13h of 300; `late` counts what it finds.
SWEEP_EVERY = 3600.0
# How long the mark may stand still before the admins hear of it: well inside
# the day or so a catch-up reads (CATCHUP_ENTRIES), so there is still time to
# do something before posts fall off the end. The alert says until when, from
# the pace the last deep read saw.
STALE_AFTER = max(3600.0, 3 * INTERVAL)
# Seconds an alert may take to go out before the poll stops waiting for it.
ALERT_TIMEOUT = 60.0
# How long a subreddit has to be on the list and absent from everything read
# since the start before the log names it as maybe private or banned. One page
# is under an hour of three hundred subreddits, and a quiet one posts once a day.
MISSING_AFTER = 86400.0
# The narrow feed: the job-board subreddits, forhire, hiring or jobs in the
# name, read once more on their own, JOBS_DEPTH seconds back, once an hour. In
# the week to 2026-10-10 they were 37 of the 197 and gave 154 of the 215 Reddit
# orders at ~16 posts an hour, and they are where a moderator approves a post
# hours after it was written: 29 of the 55 posts the reader missed that week
# were in three of them. The merged listing files such a post under when it
# was written, below where polls stop, and at 300 subreddits the sweep reaches
# 7–13h back; a day of the narrow feed is ~4 pages. A safety net, not a reader:
# no mark of its own and no alert, the claim ledger drops what the merged
# listing read, and a pass that fails costs nothing but its own depth until the
# next. 0 turns it off.
JOBS_DEPTH = int(os.environ.get("REDDIT_JOBS_DEPTH", "86400"))
_JOBS_NAME = re.compile(r"forhire|hiring|jobs")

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


def _subreddit_of(item: dict, url: str, fallback: str) -> str:
    """Which subreddit this entry came from, which is not the list asked for.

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
    log.warning("entry names no subreddit, filing it under r/%s: %s",
                fallback, str(item)[:200])
    return fallback


def normalize(item: dict, fallback: str = "") -> Post | None:
    """One feed entry as a Post, or None if it is not a post worth reading.

    `fallback` is the subreddit to file an entry under when neither it nor its
    link names one.
    """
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
        log.warning("entry with no usable id, skipped: %s", str(item)[:200])
        return None

    author = _first(item, _AUTHOR_KEYS)
    if author and not author.startswith("u/"):
        author = f"u/{author.removeprefix('/u/')}"

    subreddit = _subreddit_of(item, url, fallback)
    if not subreddit:
        # `reddit:` with nothing after it would be a feed nobody can name,
        # remove or find in /stats.
        return None
    return Post(
        source=f"{NAME}:{subreddit}",
        external_id=external_id,
        text=text,
        url=url or f"{BASE}/r/{subreddit}/comments/{external_id}/",
        author=author or None,
        # Reddit's names are case-insensitive. A deleted account is everybody's
        # "[deleted]", and blocking it would block all of them.
        author_id=author.removeprefix("u/").lower()
        if author and author != "u/[deleted]" else None,
        created_at=_timestamp(item),
        # A reddit submission stands on its own; there is no preceding chatter
        # for stage 2 to read.
        context=(),
        raw=item,
    )


# Why Reddit would not serve a subreddit, from the `reason` in its JSON refusal.
_REFUSALS = {
    "private": "он приватный",
    "banned": "он забанен",
    "quarantined": "он на карантине — без входа в аккаунт не читается",
    "gold_only": "он только для платных аккаунтов",
}
_REASON = re.compile(r'"reason"\s*:\s*"(\w+)"')


def _refusal(sub: str, exc: RedditFatal) -> str:
    """What to tell the admin when Reddit refused the check outright."""
    reason = _REASON.search(str(exc))
    if reason and reason.group(1) in _REFUSALS:
        why = _REFUSALS[reason.group(1)]
    elif exc.kind == "redirect":
        where = getattr(exc, "location", "") or ""
        # A name nobody registered is sent to the search page. Anywhere else —
        # an age gate, a login wall — the subreddit exists and is not readable.
        why = ("такого сабреддита нет" if "/search" in where
               else f"Reddit отдаёт вместо ленты другую страницу ({html.escape(where) or '?'})")
    elif exc.status == 404:
        why = "такого сабреддита нет"
    else:
        why = f"Reddit отказал: HTTP {exc.status or '?'}"
    return f"r/{html.escape(sub)} не добавлен: {why}."


class _Busy(Exception):
    """An /add check that did not get its turn in time. Nothing was sent."""

    def __init__(self, wait: float | None = None) -> None:
        super().__init__(wait)
        #: How much longer Reddit asked to be left alone, when that is the reason.
        self.wait = wait


class RedditSource:
    name = NAME

    def __init__(self) -> None:
        # Whether the subreddits have been checked for any that never show up.
        # A subreddit that went private or got banned after it was added is
        # simply absent from a multireddit — the other members keep the counts
        # looking healthy, and nothing else would say so. Checked once, a day
        # after the start, against everything read by then.
        self._checked = False
        self._since = time.time()
        # When the next poll may start, on the loop's own clock. It lives on
        # the source and not inside run() because supervise() keeps this object
        # across restarts, and a restart is precisely when the interval has to
        # survive. Zero means "never polled", so a cold start is immediate.
        self._next_poll = 0.0
        # One request to Reddit at a time, a poll or an /add check, and never
        # two closer than REQUEST_GAP. The lock only binds to a loop when it is
        # contended, so building it here, outside any loop, is fine.
        self._lock = asyncio.Lock()
        self._last_request = float("-inf")
        # Until when, on the loop's clock, Reddit asked not to be asked again —
        # a Retry-After longer than a retry could sit through. Kept here, not in
        # the client, because the next request may be an /add check's.
        self._not_before = float("-inf")
        # How far back the last poll read, which /list reads only as "has a poll
        # run yet". In memory: the next poll after a restart fills it in again.
        self._depth: float | None = None
        self._latest: dict[str, int] = {}
        # Entries skipped as too old, and when each was last seen. A post that
        # old stays in the listing for days, and counting it once per poll would
        # make `stale` a count of polls rather than of posts; one poll reads a
        # page and the next ten, so the previous poll alone is not memory enough.
        self._skipped: dict[str, float] = {}
        # The mark the admins were told stands still.
        self._stale_mark: int | None = None
        # When the last sweep was, so the next is an hour after it; the first
        # an hour after the start, when the catch-up of the restart is done.
        self._swept_at = time.time()
        # The newest entry the last complete poll saw. A listing whose first page
        # tops out well below it is a stale copy, not news.
        self._top: int | None = None
        # Entries a second across the list, from the last read hours deep: what
        # turns CATCHUP_ENTRIES and SWEEP_ENTRIES into hours for the stale-mark
        # alert and /status. In memory: the first sweep after a restart measures
        # it again, and until then they say it in entries.
        self._pace: float | None = None
        # The narrow feed's next pass is due an hour after this. The first is
        # half an hour after the start, so it and the main sweep take turns
        # rather than queue behind each other for the one request slot.
        self._jobs_at = time.time() - SWEEP_EVERY / 2
        # When its last complete pass was, and how far back that pass read.
        self._jobs_done: float | None = None
        self._jobs_reach: float | None = None

    def validate(self) -> None:
        # Checked against the values this module actually holds, not against the
        # environment as it stands now: everything here is read at import, so
        # validating the live environment could pass while the adapter runs on
        # something else.
        if not 1 <= LIMIT <= MAX_LIMIT:
            # Checked rather than clamped: a 500 in the environment means
            # somebody expects 500 posts, and they are not coming.
            raise SystemExit(
                f"REDDIT_LIMIT={LIMIT} is outside 1..{MAX_LIMIT}, which is Reddit's"
                " own ceiling on one page"
            )
        if LIMIT != _LIMIT_SET:
            log.warning("REDDIT_LIMIT=%d reads as %d: a poll turns as many pages as it"
                        " takes, so a smaller page saves nothing and costs requests",
                        _LIMIT_SET, LIMIT)
        if INTERVAL != _INTERVAL_SET:
            log.warning("REDDIT_INTERVAL=%.0f reads as %.0f: a poll is at least one of the"
                        " requests Reddit allows about once a minute, and /add checks need"
                        " turns of their own", _INTERVAL_SET, INTERVAL)
        if not INTERVAL < MAX_AGE < store.CLAIM_KEEP:
            raise SystemExit(
                f"REDDIT_MAX_AGE={MAX_AGE} has to be longer than REDDIT_INTERVAL"
                f" ({INTERVAL:.0f}) and shorter than the {store.CLAIM_KEEP // 86400}-day"
                " claim retention — past that an old post is read as new again"
            )
        if not 0 <= JOBS_DEPTH <= MAX_AGE:
            # Refused rather than clamped, like the rest: a narrow feed four days
            # deep would read a day of posts that are too old to be new anyway.
            raise SystemExit(
                f"REDDIT_JOBS_DEPTH={JOBS_DEPTH} has to be between 0, which turns the"
                f" narrow feed off, and REDDIT_MAX_AGE ({MAX_AGE})"
            )

    def titles(self) -> dict[str, str]:
        return {f"{NAME}:{sub}": f"r/{sub}" for sub in reddit_store.subreddits()}

    def describe(self) -> list[str]:
        now = time.time()
        lines = []
        for sub, added_at in reddit_store.subreddits().items():
            if newest := self._latest.get(sub):
                last = f"последний пост {registry.span(now - newest)} назад"
            elif self._depth is None:
                last = "ещё не опрашивался"
            else:
                last = "с запуска не встречался"
            # No `reddit:sub` key: it is r/sub with a prefix, and /remove and
            # /stats take r/sub. No 👽 either: the heading says Reddit, and on
            # three hundred lines it was a column of noise.
            lines.append(f"r/{sub} · {last}"
                         f" · добавлен {time.strftime('%d.%m', time.localtime(added_at))}")
        return lines

    def legend(self) -> list[str]:
        lines = [(f"Через RSS, опрос раз в {registry.span(INTERVAL)}. "
                  "Добавить — /add r/имя, убрать — /remove r/имя")]
        if JOBS_DEPTH:
            lines.append(
                "Сабреддиты с forhire, hiring или jobs в названии раз в час читаются ещё"
                f" и отдельной лентой на {registry.span(JOBS_DEPTH)} назад: там модераторы"
                " одобряют посты через часы после публикации."
            )
        return lines

    def vitals(self) -> list[str]:
        """Under reddit's line in /status: what is wrong first, a line each and
        marked at its start; then how far the listing is read and how far back
        the deep reads reach, the narrow feed, and today's requests. The
        failures only when there were any: "неудачных 0" was a third of the
        line on every healthy day."""
        subs = reddit_store.subreddits()
        now = time.time()
        warnings, head = [], f"сабреддитов {len(subs)} (лимит {MAX_SUBS})"
        if not subs:
            head += " — добавь: /add r/имя"
        elif (covered := reddit_store.covered()) is not None:
            # The one number that says whether posts are being missed: everything
            # written before it is read, and a catch-up reads only so far back.
            age = now - covered
            if age > STALE_AFTER:
                warnings.append(f"⚠️ прочитано всё только до {registry.span(age)} назад")
            else:
                head += f" · прочитано всё до {registry.span(age)} назад"
        today = store.day()
        ops = store.platform_stats(today, today).get(NAME, {})
        lines = [head]
        if subs and (sweep := self._reach(SWEEP_ENTRIES)) is not None:
            # In hours, which is what they are asked in: how late a moderator
            # may approve a post for the sweep to find it, and how long an
            # outage the catch-up after it reads through.
            lines.append(f"вглубь: часовой проход ~{registry.span(sweep)},"
                         f" догонка после простоя ~{registry.span(self._reach(CATCHUP_ENTRIES))}"
                         f" · ~{round(self._pace * 3600)} постов в час")
        if subs and JOBS_DEPTH:
            jobs = sum(bool(_JOBS_NAME.search(sub)) for sub in subs)
            narrow = (f"узкая лента: сабреддитов {jobs}, вглубь на {registry.span(JOBS_DEPTH)}"
                      if jobs else "узкая лента: нет сабреддитов с forhire, hiring или jobs"
                      " в названии")
            if self._jobs_done is not None:
                narrow += f" · последний проход {registry.span(now - self._jobs_done)} назад"
                if self._jobs_reach is not None:
                    narrow += f", прочитал на {registry.span(self._jobs_reach)}"
            if ops.get("jobs_late"):
                narrow += f" · нашла сегодня {ops['jobs_late']}"
            if ops.get("jobs_fail"):
                narrow += f" · неудачных проходов {ops['jobs_fail']}"
            lines.append(narrow)
        errors = " · ".join(
            f"{kind[4:]}×{n}" for kind, n in sorted(ops.items()) if kind.startswith("err:")
        )
        if ops.get("gap"):
            warnings.append(f"⚠️ разрывов, посты потеряны: {ops['gap']}")
        if ops.get("poll_fail") or errors:
            warnings.append(f"⚠️ неудачных опросов: {ops.get('poll_fail', 0)}"
                            + (f" ({html.escape(errors)})" if errors else ""))
        today_line = (f"сегодня: опросов {ops.get('poll', 0)} · страниц {ops.get('pages', 0)}"
                      f" · новых постов {ops.get('fresh', 0)}")
        return [*warnings, *lines, today_line]

    def _reach(self, entries: int) -> float | None:
        """Seconds of the merged listing `entries` entries go back at the pace
        the last deep read saw, never past REDDIT_MAX_AGE, which nothing older
        is read within; None before one."""
        if not self._pace:
            return None
        return min(entries / self._pace, float(MAX_AGE))

    def owns(self, ref: str) -> bool:
        """`r/x`, `/r/x`, a reddit URL or a `reddit:x` key from /list.

        Never anything with a space in it: /remove takes a Telegram chat by its
        title too, and "r/forhire jobs mirror" is somebody's chat, not a name.
        """
        r = ref.strip().lower()
        if any(ch.isspace() for ch in r):
            return False
        for prefix in ("https://", "http://"):
            r = r.removeprefix(prefix)
        for host in ("www.reddit.com", "old.reddit.com", "new.reddit.com", "reddit.com"):
            r = r.removeprefix(host)
        return r.startswith(("r/", "/r/", f"{NAME}:"))

    # --- source management, called from bot commands ------------------------

    async def add(self, ref: str) -> str:
        sub = _subreddit_name(ref)
        if not _VALID_NAME.match(sub):
            return (f"«{html.escape(ref)}» — не имя сабреддита. "
                    "Латиница, цифры и _, например: /add r/forhire")
        if sub in reddit_store.subreddits():
            return f"r/{sub} уже в списке."
        if full := self._full():
            return full
        refusal, newest = await self._probe(sub)
        if refusal:
            return refusal
        # Checked again: the probe waited its turn, and another /add may have
        # taken the last slot, or this very name, in the meantime.
        if full := self._full():
            return full
        if not reddit_store.add(sub):
            return f"r/{sub} уже в списке."
        log.info("subreddit added: r/%s", sub)
        reply = (
            f"Добавлен r/{sub}. Посты пойдут со следующего опроса (раз в {INTERVAL:.0f}с);"
            " всё, что написано там до этой минуты, пропускается."
        )
        if newest is None:
            reply += "\nПостов в выдаче пока нет."
        else:
            title = _first(newest, ("title",)) or "без заголовка"
            when = _timestamp(newest)
            ago = f", {registry.span(time.time() - when)} назад" if when else ""
            reply += f"\nПоследний пост там: «{html.escape(title[:120])}»{ago}."
        return reply

    async def drop(self, ref: str) -> str:
        # Local only: a subreddit that went private or was banned can no longer
        # be read, and that is exactly when removing it matters most.
        sub = _subreddit_name(ref)
        if not reddit_store.remove(sub):
            return f"r/{html.escape(sub)} нет в списке. Что читается — в /list."
        self._latest.pop(sub, None)
        log.info("subreddit removed: r/%s", sub)
        reply = f"Удалён r/{sub}. Его статистика остаётся в /stats."
        if not reddit_store.subreddits():
            reply += " Сабреддитов не осталось — Reddit больше не опрашивается."
        return reply

    def _full(self) -> str | None:
        if len(reddit_store.subreddits()) < MAX_SUBS:
            return None
        return (
            f"В списке уже {MAX_SUBS} сабреддитов — это потолок: все они читаются одной"
            " лентой, и каждый новый прибавляет ей страниц на опрос."
            " Сначала убери лишний: /remove r/имя."
        )

    async def _probe(self, sub: str) -> tuple[str | None, dict | None]:
        """Ask Reddit once whether it serves this subreddit's feed.

        (refusal, None) when it will not or could not answer, (None, newest
        entry or None) when it does. One request, no retries and no redirects,
        under the same turn the poll takes: a check is a request like any other
        as far as the throttle is concerned.
        """
        api = Reddit((sub,), user_agent=USER_AGENT, limit=1, retries=0,
                     follow_redirects=False)
        try:
            async with self._turn(patience=PROBE_PATIENCE), api:
                items = await api.entries()
        except _Busy as busy:
            log.info("check of r/%s not made: Reddit is busy or asked to wait", sub)
            if busy.wait:
                why = f"Reddit просил не беспокоить его ещё {registry.span(busy.wait)}"
            else:
                why = "идёт опрос Reddit, и он пережидает его ограничения"
            return registry.Later(f"Не удалось проверить r/{html.escape(sub)}: {why}."
                                  " Не добавлен — попробуй позже.", busy.wait), None
        except RedditFatal as exc:
            log.info("subreddit r/%s refused: %s", sub, exc)
            return _refusal(sub, exc), None
        except RedditError as exc:
            self._owe(exc)
            log.warning("could not check r/%s: %s", sub, exc)
            return registry.Later(
                f"Не удалось проверить r/{html.escape(sub)}: Reddit сейчас не отдаёт"
                f" ленту ({html.escape(exc.kind)}). Не добавлен — попробуй через пару минут.",
                getattr(exc, "retry_after", None),
            ), None
        finally:
            self._count_errors(api)
        return None, (items[0] if items else None)

    # --- reading ------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _turn(self, patience: float | None = None):
        """Hold the one slot there is for talking to Reddit.

        Waits out REQUEST_GAP since the last request and any break Reddit named
        itself. `patience` bounds all of that: past it _Busy is raised and
        nothing is sent — for an /add whose admin is waiting on the answer.
        """
        loop = asyncio.get_running_loop()
        deadline = None if patience is None else loop.time() + patience
        if deadline is not None and self._not_before > deadline:
            # A wait Reddit named that outlasts the patience: no use queueing for
            # the slot behind a poll that is sitting it out, only to say less.
            raise _Busy(self._not_before - loop.time())
        try:
            async with asyncio.timeout_at(deadline):
                await self._lock.acquire()
        except TimeoutError:
            raise _Busy() from None
        try:
            ready = max(self._last_request + REQUEST_GAP, self._not_before)
            if ready > loop.time():
                if deadline is not None and ready > deadline:
                    # Reddit's wait is worth naming; our own spacing is not.
                    named = self._not_before >= ready
                    raise _Busy(ready - loop.time() if named else None)
                await asyncio.sleep(ready - loop.time())
            try:
                yield
            finally:
                self._last_request = loop.time()
        finally:
            self._lock.release()

    def _owe(self, exc: RedditError) -> None:
        """Remember a wait Reddit named that nobody has sat out yet."""
        if (retry_after := getattr(exc, "retry_after", None)) is not None:
            self._not_before = max(self._not_before,
                                   asyncio.get_running_loop().time() + retry_after)

    def _count_errors(self, api) -> None:
        """File the failed attempts the client kept count of, retries included."""
        errors = getattr(api, "errors", None)
        if not errors:
            return
        for kind, n in errors.items():
            store.bump_platform(NAME, f"err:{kind}", n)
        errors.clear()

    async def run(self, sink: Sink) -> None:
        # No retries inside the client: a page that fails is asked again on its
        # own turn (PAGE_TRIES), REQUEST_GAP later, and not 30s later inside it.
        async with Reddit(user_agent=USER_AGENT, limit=LIMIT, retries=0) as api:
            subs = reddit_store.subreddits()
            log.info("reading %s every %.0fs",
                     ", ".join(f"r/{s}" for s in subs) or "nothing yet — /add r/<name>",
                     INTERVAL)
            loop = asyncio.get_running_loop()
            if self._last_request == float("-inf"):
                # A process that has just started may be seconds behind the last
                # request of the one before it — a deploy, a crash — and Reddit
                # counts from that one. The start counts as a request.
                self._last_request = loop.time()
            while True:
                # The interval is counted from the last poll, not from the last
                # start. A fatal is meant to reach the supervisor, and the
                # supervisor brings the source back in RESTART_MIN=5s — with
                # the poll ahead of the sleep, a dead subreddit was asked about
                # every five seconds for ever and INTERVAL never arrived.
                # Fixed here rather than in supervise(): the mailbox swallows
                # its own failures and Telegram is event-driven, so neither has
                # a polling interval for a shared restart delay to respect.
                if loop.time() < self._next_poll:
                    await asyncio.sleep(self._next_poll - loop.time())
                self._next_poll = loop.time() + INTERVAL
                await self._poll(api, sink)
                await self._sweep_jobs(api, sink)

    async def _poll(self, api: Reddit, sink: Sink) -> None:
        """Read the listing down to where the last complete poll began.

        A page is a hundred entries, and between two polls there may have been
        more: a restart, a run of 429s, a busy evening across three hundred
        subreddits. So the poll turns pages — `after` the last entry read —
        until the last OVERLAP entries it read are covered, in a row: not new to
        the claim ledger, and written before the last complete poll began, less
        SLACK. Only then does it move that mark to its own start, or at
        CATCHUP_ENTRIES, which is as deep as it reads. Once an hour it reads on
        past the mark, to SWEEP_ENTRIES in all (SWEEP_EVERY).

        A poll that stops short of the mark for any reason — a page that
        failed, an answer that makes no sense, a listing that ends too soon —
        leaves the mark where it was, and the next one reads the same stretch
        again; the ledger keeps what is read twice from being delivered twice.
        The one loss is a mark deeper than a poll reads: a listing that ends
        FLOOR_AT entries in or deeper, before the mark, or CATCHUP_ENTRIES read
        without reaching it. The admins hear of it, with the times, so what was
        lost can be read by hand.
        """
        # Read at every poll, so /add and /remove take effect at the next one
        # without a restart and without a request of their own.
        subs = reddit_store.subreddits()
        now = time.time()
        if not subs:
            # Nothing to read is everything read: a list emptied for a week and
            # filled again owes nothing for that week.
            reddit_store.cover(int(now))
            return
        api.subreddits = tuple(subs)
        store.bump_platform(NAME, "poll")
        oldest_allowed = now - MAX_AGE
        # The first poll of this version starts where the one before it got to,
        # its last claim, and on a fresh database from now. Written before the
        # first request: a poll that dies half-way has to leave the next one
        # this mark, and not its own claims to mistake for one.
        mark = reddit_store.covered()
        seeded = mark is None
        if mark is None:
            mark = reddit_store.seed(int(now))
        covered = mark
        if ahead := covered > now + SLACK:
            # Ahead of the clock — stepped back since, or claims stamped by a
            # fast one — every claim would read as covered, this very poll's
            # included. Everything Reddit serves is read instead, once.
            log.warning("the mark is %s ahead of the clock; reading the whole listing",
                        registry.span(covered - now))
            covered = int(oldest_allowed)
        # What was written before the mark, less SLACK, is read; a sweep reads
        # on, down to whatever MAX_AGE leaves.
        cutoff = max(covered - SLACK, oldest_allowed)
        sweep = now - self._swept_at >= SWEEP_EVERY
        deep = oldest_allowed if sweep else cutoff
        fresh = usable = undated = stale = expired = late = pages = tries = 0
        # Covered entries in a row: `run` against how deep this poll reads,
        # `mark_run` against the mark alone, which is what a sweep is measured by.
        run = mark_run = top = 0
        items: list[dict] = []
        dated: list[int] = []
        foreign: set[str] = set()
        # Every entry this poll has read, by id, with its place in the listing.
        read: dict[str, int] = {}
        after, spare = "", []
        fallback = next(iter(subs))
        reached = marked = ended = failed = complete = lost = False

        def depth() -> int:
            # Down to the mark, whatever it takes up to CATCHUP_ENTRIES; past it,
            # a sweep reads SWEEP_ENTRIES in all. A catch-up that went deeper
            # than that is its own sweep.
            return SWEEP_ENTRIES if marked else CATCHUP_ENTRIES

        try:
            while pages < depth() // 25 and len(items) < depth():
                if not seeded:
                    # Before every page: a poll can take long enough itself to
                    # be the hour the mark stands still.
                    await self._mind_the_mark(time.time(), mark)
                try:
                    async with self._turn(patience=POLL_PATIENCE):
                        batch = await api.entries(after)
                except _Busy as busy:
                    log.warning("Reddit asked for %s of quiet; the next poll asks again",
                                registry.span(busy.wait or POLL_PATIENCE))
                    failed = True
                    break
                except RedditFatal:
                    # The path or the User-Agent is wrong, or the only subreddit
                    # left is gone. Let it reach the supervisor: it logs the whole
                    # thing and backs off, rather than this loop asking the same
                    # rejected question every five minutes.
                    raise
                except RedditError as exc:
                    self._owe(exc)
                    tries += 1
                    wait = getattr(exc, "retry_after", None) or 0.0
                    if tries < PAGE_TRIES and wait <= PAGE_WAIT_MAX:
                        log.warning("page %d failed, asking again in its turn (%d/%d): %s",
                                    pages + 1, tries, PAGE_TRIES - 1, exc)
                        continue
                    log.error("page %d failed, the next poll reads from the top: %s",
                              pages + 1, exc)
                    failed = True
                    break
                finally:
                    self._count_errors(api)
                if after and any(read.get(entry.get("id") or "", len(read)) <= read[after]
                                 for entry in batch):
                    # Entries from above the one asked after: Reddit did not turn
                    # the page — it answers an id it never had with the first one.
                    # Taken at its word, the poll would end on its own claims;
                    # asked again, it may well turn.
                    tries += 1
                    if tries < PAGE_TRIES:
                        log.warning("the page after %s repeats the listing above it,"
                                    " asking again (%d/%d)", after, tries, PAGE_TRIES - 1)
                        continue
                    log.warning("the page after %s keeps repeating the listing above it;"
                                " the next poll reads from the top", after)
                    failed = True
                    break
                tries = 0
                new = [entry for entry in batch if entry.get("id") not in read]
                if not new:
                    if after and spare:
                        # Empty after an entry: the end of the listing, or the
                        # entry has left it since its page was read — removed,
                        # deleted — which Reddit answers with an empty page too.
                        # One further up tells them apart: past the end it brings
                        # back nothing new.
                        after = spare.pop()
                        continue
                    ended = True
                    break
                pages += 1
                items += new
                page_dated = 0
                for item in new:
                    if item.get("id"):
                        read[item["id"]] = len(read)
                    try:
                        post = normalize(item, fallback)
                    except Exception:
                        log.exception("could not read an entry, skipped")
                        continue
                    if post is None:
                        continue
                    sub = post.source.split(":", 1)[1]
                    if sub not in subs:
                        # Not one of ours: Reddit answered with some other
                        # listing — a redirect to r/popular, say. Not read, and
                        # the page is no evidence of anything (below).
                        foreign.add(sub)
                        continue
                    usable += 1
                    added = subs[sub]
                    created = post.created_at
                    skip = False
                    if created:
                        page_dated += 1
                        dated.append(created)
                        if pages == 1 and created <= now + SLACK:
                            top = max(top, created)
                        self._latest[sub] = max(self._latest.get(sub, 0), created)
                        # Written before the subreddit was added, or so long ago
                        # that its claim may already be gone: not a new order.
                        skip = created < max(added, oldest_allowed)
                    else:
                        # Kept rather than guessed at: a post nobody can date is
                        # still more likely an order than not, and the feed always
                        # dates them.
                        undated += 1
                    if skip:
                        if created >= max(covered, added):
                            # Written since the last complete poll and too old to
                            # read now: a reader down for longer than MAX_AGE, and
                            # a post nobody will ever read.
                            expired += 1
                        key = f"{post.source}/{post.external_id}"
                        if key not in self._skipped:
                            stale += 1
                            if now - created < store.CLAIM_KEEP:
                                # Only while a claim could still say it was read
                                # after all (the journal checks). Before the
                                # subreddit was added is by design; merely old is
                                # a reader that was down or behind.
                                pipeline.skipped(
                                    post, "before_added" if created < added else "too_old",
                                    f"posted {int((now - created) // 3600)}h before this poll",
                                )
                        self._skipped[key] = now
                    taken = not skip and await sink(post)
                    if taken:
                        fresh += 1
                        run = mark_run = 0
                        if created and created < cutoff:
                            # Written before the last complete poll began, read only
                            # now: out of place higher up, or found by a sweep below
                            # where polls stop.
                            late += 1
                    elif created and created <= now + SLACK:
                        # Covered: not new to the ledger — read by an earlier poll,
                        # or not to be read at all — and written before the mark.
                        # Not new, because an entry out of place was written long
                        # ago and is unread all the same; before the mark, because
                        # what a poll that failed half-way claimed lies above it.
                        run = run + 1 if created < deep else 0
                        mark_run = mark_run + 1 if created < cutoff else 0
                    # Read before, and undated or dated ahead of the clock: no
                    # evidence either way, so neither run moves.
                if foreign:
                    log.error("the listing holds r/%s, which is not on the list: Reddit"
                              " answered with something else; the next poll reads from"
                              " the top", ", r/".join(sorted(foreign)))
                    failed = True
                    break
                if not page_dated:
                    log.warning("nothing on page %d could be dated — the feed's shape?;"
                                " the next poll reads from the top", pages)
                    failed = True
                    break
                if pages == 1 and self._top is not None and top < self._top - SLACK:
                    # The newest entry is well older than the newest the last
                    # complete poll saw: a copy of the listing stuck in some cache.
                    # Its claims would end this poll above everything since.
                    log.warning("the listing tops out %s before the newest entry the last"
                                " poll saw: a stale copy; the next poll reads from the top",
                                registry.span(self._top - top))
                    failed = True
                    break
                marked = marked or mark_run >= OVERLAP
                if run >= OVERLAP:
                    reached = True
                    break
                if not (after := new[-1].get("id") or ""):
                    log.warning("the last entry of page %d has no id to turn the page at;"
                                " the next poll reads from the top", pages)
                    failed = True
                    break
                spare = [entry["id"] for entry in new[-1 - SPARE:-1] if entry.get("id")]
            complete, lost = _verdict(reached, marked, ended, failed, len(items), run, pages)
            if ahead:
                # Read to the end against a mark that meant nothing: all of the
                # listing is read now, and what came before it cannot be told.
                complete, lost = complete or (ended and pages > 0), False
            if not complete and not failed:
                log.warning("the listing ended %d entries in, short of the mark and of"
                            " Reddit's floor; the next poll reads from the top", len(items))
        finally:
            # Whatever ended the poll: a fatal on page three still delivered
            # pages one and two, and they count.
            self._skipped = {key: seen for key, seen in self._skipped.items()
                             if now - seen < 86400}
            if not complete:
                store.bump_platform(NAME, "poll_fail")
            if pages:
                store.bump_platform(NAME, "pages", pages)
                store.bump_platform(NAME, "fetched", len(items))
                log.info("%d new of %d fetched in %d page(s) from %d subreddits%s%s",
                         fresh, len(items), pages, len(subs),
                         f", {stale} too old to be new" if stale else "",
                         "" if complete else ", the rest at the next poll")
            for kind, n in (("fresh", fresh), ("stale", stale), ("late", late)):
                if n:
                    store.bump_platform(NAME, kind, n)
            if late:
                log.warning("%d posts written before the last complete poll began turned"
                            " up only now, and are read now", late)
            if dated:
                self._depth = now - min(dated)
            if undated:
                log.warning("%d entries carry no date and were read as new — check the"
                            " feed's shape", undated)
            if items and not usable and not foreign:
                # Every entry rejected is what a changed feed looks like, and it
                # is otherwise indistinguishable from a quiet subreddit.
                log.warning(
                    "none of the %d entries from %s looked like a post — check the"
                    " feed's shape. First entry: %s",
                    len(items), api.url, str(items[0])[:300],
                )

        if complete:
            # The mark first and the alerts after it: an alert that hangs must
            # not cost the poll its result.
            reddit_store.cover(int(now))
            # Read through to the mark, which is the only thing "reddit is
            # alive" can mean here: a quiet subreddit answers with the same 200
            # as a busy one, and a poll that fails on page two is not alive.
            registry.beat(NAME)
            if top:
                self._top = max(self._top or 0, top)
            if len(dated) >= SWEEP_ENTRIES // 2 and (bottom := _bottom(dated)) < now - SLACK:
                # Hours deep and complete, a sweep or a catch-up: enough of the
                # listing that one busy or quiet hour does not set the pace for
                # the day, and none of it a stretch a failed poll stopped in.
                self._pace = len(dated) / (now - bottom)
            if sweep and not failed:
                self._swept_at = now
            recovered = self._stale_mark is not None
            self._stale_mark = None
            if lost or expired:
                store.bump_platform(NAME, "gap")
                await self._alert_gap(cutoff, dated, len(items), pages, expired, lost, ended)
            if recovered:
                await self._tell("✅ <b>Reddit снова дочитан</b> до этой минуты."
                                 " Если что-то потеряно, об этом было отдельное сообщение.")
        self._check_missing(subs, now)

    async def _sweep_jobs(self, api: Reddit, sink: Sink) -> None:
        """Read the narrow feed down to JOBS_DEPTH, once an hour, half an hour
        off the main sweep.

        Everything it finds goes through the same sink, so the claim ledger
        drops what the merged listing read already. What is left was missed by
        it: written before the mark and read only now, counted as `jobs_late`.
        It moves no mark and raises no alert. A pass that fails half-way, or
        ends short of the depth for no reason the listing gives, has lost
        nothing the next one will not read, and the next poll makes it again,
        the way a sweep that failed is made again; a refusal waits the hour.
        """
        now = time.time()
        if not JOBS_DEPTH or now - self._jobs_at < SWEEP_EVERY:
            return
        if now - self._swept_at < SWEEP_EVERY / 4:
            # The merged listing's sweep has just turned its twelve pages: four
            # more on top of them would be twenty minutes without a fresh poll.
            # Kept a quarter of an hour apart, the two do not drift together.
            return
        subs = reddit_store.subreddits()
        jobs = {sub: added for sub, added in subs.items() if _JOBS_NAME.search(sub)}
        if not jobs:
            self._jobs_at = now
            return
        api.subreddits = tuple(jobs)
        store.bump_platform(NAME, "jobs_pass")
        # Written before the last complete poll began: what the merged listing
        # would have read had it been in its place. The rest is merely early.
        cutoff = (reddit_store.covered() or now) - SLACK
        floor = now - JOBS_DEPTH
        oldest_allowed = now - MAX_AGE
        fallback = next(iter(jobs))
        read: dict[str, int] = {}
        dated: list[int] = []
        after, spare = "", []
        found = fresh = pages = deep = 0
        failed = ended = fatal = False
        try:
            while pages < SWEEP_ENTRIES // 25 and len(read) < SWEEP_ENTRIES:
                try:
                    async with self._turn(patience=POLL_PATIENCE):
                        batch = await api.entries(after)
                except _Busy:
                    log.info("the narrow feed waits for Reddit's quiet; the next poll tries again")
                    failed = True
                    break
                except RedditFatal as exc:
                    # A refusal that asking again will not change — the job
                    # subreddits alone gone private, say, which the merged
                    # listing simply leaves out. The merged poll takes a fatal
                    # of its own to the supervisor; a safety net waits an hour.
                    log.error("Reddit refused the narrow feed, the next pass is in an"
                              " hour: %s", exc)
                    failed = fatal = True
                    break
                except RedditError as exc:
                    self._owe(exc)
                    log.warning("the narrow feed's page %d failed, the next poll tries"
                                " again: %s", pages + 1, exc)
                    failed = True
                    break
                finally:
                    self._count_errors(api)
                if after and any(read.get(entry.get("id") or "", len(read)) <= read[after]
                                 for entry in batch):
                    log.warning("the narrow feed's page after %s repeats the one above it;"
                                " the next poll tries again", after)
                    failed = True
                    break
                new = [entry for entry in batch if entry.get("id") not in read]
                if not new:
                    if after and spare:
                        # Empty after an entry that has left the listing since,
                        # or the end of it: the one above tells them apart.
                        after = spare.pop()
                        continue
                    ended = True
                    break
                pages += 1
                page_dated = 0
                for item in new:
                    if item.get("id"):
                        read[item["id"]] = len(read)
                    try:
                        post = normalize(item, fallback)
                    except Exception:
                        log.exception("could not read an entry of the narrow feed, skipped")
                        continue
                    if post is None:
                        continue
                    sub = post.source.split(":", 1)[1]
                    if sub not in jobs:
                        log.warning("the narrow feed holds r/%s, which is not one of its"
                                    " own; the next poll tries again", sub)
                        failed = True
                        break
                    created = post.created_at
                    if created:
                        page_dated += 1
                        dated.append(created)
                        self._latest[sub] = max(self._latest.get(sub, 0), created)
                        # Old enough, in a row: the listing is only nearly sorted.
                        deep = deep + 1 if created < floor else 0
                        if created < max(jobs[sub], oldest_allowed):
                            # Not to be read: the merged listing skips it too,
                            # and counts it, when its polls get that far.
                            continue
                    if await sink(post):
                        if created and created < cutoff:
                            found += 1
                        else:
                            fresh += 1
                if failed:
                    break
                if not page_dated:
                    log.warning("nothing on the narrow feed's page %d could be dated;"
                                " the next poll tries again", pages)
                    failed = True
                    break
                if deep >= OVERLAP:
                    break
                if not (after := new[-1].get("id") or ""):
                    log.warning("the last entry of the narrow feed's page %d has no id to turn"
                                " the page at; the next poll tries again", pages)
                    failed = True
                    break
                spare = [entry["id"] for entry in new[-1 - SPARE:-1] if entry.get("id")]
            # Done down to JOBS_DEPTH, or as deep as a pass reads, or at an end
            # that is the listing's own: past the depth, or FLOOR_AT entries in.
            # Any other end is Reddit having a moment, as it is for the merged
            # listing — an empty listing above all — and the next poll asks again.
            capped = len(read) >= SWEEP_ENTRIES or pages >= SWEEP_ENTRIES // 25
            past = 0 < len(read) and deep >= min(TAIL, len(read))
            if not failed and not (deep >= OVERLAP or capped
                                   or ended and (past or len(read) >= FLOOR_AT)):
                log.warning("the narrow feed ended %d entries in, short of %s back; the next"
                            " poll tries again", len(read), registry.span(JOBS_DEPTH))
                failed = True
        finally:
            if pages:
                store.bump_platform(NAME, "pages", pages)
                store.bump_platform(NAME, "fetched", len(read))
            if fresh:
                store.bump_platform(NAME, "fresh", fresh)
            if found:
                store.bump_platform(NAME, "jobs_late", found)
                log.warning("the narrow feed found %d posts written before the last"
                            " complete poll began, and they are read now", found)
            if failed:
                store.bump_platform(NAME, "jobs_fail")
        if failed:
            if fatal:
                self._jobs_at = now
            return
        self._jobs_at = self._jobs_done = now
        self._jobs_reach = now - bottom if (bottom := _bottom(dated)) else None
        log.info("narrow feed: %d new of %d fetched in %d page(s) from %d subreddits,"
                 " %s back", found + fresh, len(read), pages, len(jobs),
                 registry.span(self._jobs_reach or 0))

    async def _mind_the_mark(self, now: float, mark: int) -> None:
        """Tell the admins once that the mark has stood still for STALE_AFTER:
        there is still time to look before posts fall off the end of the listing."""
        if now - mark <= STALE_AFTER or self._stale_mark == mark:
            return
        self._stale_mark = mark
        log.error("no complete poll for %s (since %s): every one since failed or did"
                  " not run", registry.span(now - mark), _when(mark))
        if (reach := self._reach(CATCHUP_ENTRIES)) is None:
            # No deep read since the start to measure the pace by.
            until = (f" Первый удачный опрос дочитает пропущенное, если оно уложится в"
                     f" {CATCHUP_ENTRIES} постов ленты.")
        else:
            # A catch-up that starts at T reads back to T - reach, and it is
            # back at the mark once it is SLACK and OVERLAP entries below it.
            deadline = mark - SLACK - OVERLAP / self._pace + reach
            what = (f"{CATCHUP_ENTRIES} постов ленты — это ~{registry.span(reach)} при нынешних"
                    f" ~{round(self._pace * 3600)} постах в час" if reach < MAX_AGE
                    else f"догонка читает всё до REDDIT_MAX_AGE, {registry.span(MAX_AGE)} назад")
            if deadline > now:
                until = (f" Первый удачный опрос дочитает пропущенное, если начнётся до"
                         f" {_when(deadline)}: {what}.")
            else:
                until = (f" Часть пропущенного уже не дочитать: опрос, начатый сейчас, дойдёт"
                         f" только до {_when(now - reach)} ({what}).")
        await self._tell(
            "⚠️ <b>Reddit не дочитывается</b>\n"
            f"Последний полный опрос был {registry.span(now - mark)} назад"
            f" ({_when(mark)}), каждый после него обрывался или не начинался.{until}"
            " Что окажется глубже, придёт отдельным алертом с временем."
            "\n\nПодробности: /status"
        )

    async def _alert_gap(self, cutoff: float, dated: list[int], entries: int, pages: int,
                         expired: int, at_floor: bool, ended: bool = True) -> None:
        """What a complete poll could not read, with the times, so it can be read
        by hand. Every time: a loss is never one too many to hear about."""
        lines = []
        if at_floor:
            # Where the read ran out: the listing's end, or CATCHUP_ENTRIES.
            bottom = _bottom(dated)
            if bottom and bottom > cutoff:
                window = f"с {_when(cutoff)} по {_when(bottom)}"
                where = f"между {_when(cutoff)} и {_when(bottom)}"
            else:
                window = where = "до этого опроса — точнее не определить"
            log.error("read %d pages, %d entries, and %s before the last complete poll:"
                      " posts written %s are lost", pages, entries,
                      "the listing ended" if ended else "stopped at CATCHUP_ENTRIES", window)
            what = "всё, что отдаёт Reddit" if ended else "до предела догонки после простоя"
            lines.append(
                f"Опрос пролистал {what} — {pages} стр., {entries} постов, —"
                f" и не дошёл до прошлого полного опроса. Не прочитаны посты, написанные"
                f" {where}."
            )
        if expired:
            log.error("%d posts written since %s are older than REDDIT_MAX_AGE now and"
                      " skipped", expired, _when(cutoff))
            lines.append(
                f"{expired} постов, написанных после {_when(cutoff)}, уже старше"
                f" REDDIT_MAX_AGE ({registry.span(MAX_AGE)}) и пропущены."
            )
        # 🚨 like a source that is down: a loss is never one too many.
        await self._tell("🚨 <b>Reddit: часть постов потеряна</b>\n" + "\n".join(lines))

    async def _tell(self, text: str) -> None:
        try:
            await asyncio.wait_for(notify.alert(text), ALERT_TIMEOUT)
        except Exception:
            # Not sent, or not in time: the text goes to the log whole, so what
            # it said — the times of lost posts — is not lost with it.
            log.exception("could not alert: %s", text)

    def _check_missing(self, subs: dict[str, int], now: float) -> None:
        """Name, once and a day after the start, every subreddit that has been on
        the list all that time and that nothing read came from."""
        if self._checked or now - self._since < MISSING_AFTER:
            return
        self._checked = True
        missing = sorted(sub for sub, added in subs.items()
                         if sub not in self._latest and now - added >= MISSING_AFTER)
        if missing:
            log.warning("not one entry from r/%s in a day of reading — a private or banned"
                        " subreddit looks exactly like a quiet one from here",
                        ", r/".join(missing))


def _verdict(reached: bool, marked: bool, ended: bool, failed: bool, entries: int,
             run: int, pages: int) -> tuple[bool, bool]:
    """(complete, lost) for a poll that read `entries` entries in `pages` pages.

    Complete when back among what was read — OVERLAP covered in a row, or a
    listing that ends with TAIL covered entries past the mark, or one that is
    all of a first page of fewer than OVERLAP entries — or when Reddit has
    nothing deeper to give: the end of the listing, or the backstop, FLOOR_AT
    entries in or deeper. Lost when that last one is how it ended. A sweep
    that got past the mark is complete whatever stopped it after that.
    Anything else leaves the mark where it was.
    """
    tail = ended and entries > 0 and (
        run >= min(TAIL, entries) or (pages == 1 and entries < OVERLAP))
    floor = not (reached or failed) and entries >= FLOOR_AT
    complete = marked or (not failed and (reached or tail or floor))
    return complete, complete and not (reached or tail or marked)


def _bottom(dated: list[int]) -> int | None:
    """Where a read ended: the middle of the last OVERLAP entries it dated, so
    that one entry hours out of place does not move it."""
    last = sorted(dated[-OVERLAP:])
    return last[len(last) // 2] if last else None


def _when(at: float) -> str:
    return datetime.fromtimestamp(at, tz()).strftime("%d.%m %H:%M")


def build() -> RedditSource:
    reddit_store.install()
    return RedditSource()
