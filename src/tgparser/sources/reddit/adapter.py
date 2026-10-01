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
from ...core.models import Post
from ...core.registry import Sink
from . import store as reddit_store
from .rss import BASE, MAX_LIMIT, Reddit, RedditError, RedditFatal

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
# Seconds between polls. The feed is free however often it is read, so this is
# no longer a bill — it is only how late an order may reach the operator.
INTERVAL = float(os.environ.get("REDDIT_INTERVAL", "300"))
# Entries per request. Reddit's ceiling is 100, and 100 is 45h of the two
# busiest job subreddits or ~9h of ten of them: a wide margin over the interval
# above, which is what a restart after an outage spends.
LIMIT = int(os.environ.get("REDDIT_LIMIT", "100"))
USER_AGENT = os.environ.get("REDDIT_USER_AGENT", "").strip() or DEFAULT_USER_AGENT
# Oldest post, in seconds, that is still read as new. A quiet subreddit's
# listing reaches months back, and a claim in `seen` is kept only a week
# (store.CLAIM_KEEP): past that the same old post would be claimed, billed and
# delivered all over again. Also the most a restart after an outage recovers.
MAX_AGE = int(os.environ.get("REDDIT_MAX_AGE", str(3 * 86400)))
# One multireddit carries every subreddit, and every one of them takes a share
# of the same hundred entries: ten already bring the listing down to ~9h.
MAX_SUBS = 75
# The least time between any two requests to Reddit — a poll and an /add check
# alike. The anonymous budget production measured is one request per 22-40s
# window, and a check that lands inside a poll's window is a 429 and a refusal
# the admin did nothing to earn.
REQUEST_GAP = 30.0
# How long an /add check waits for its turn before it gives up and says "not
# now". A poll sitting out Reddit's backoff holds the slot for minutes; /add
# asks again after a pause that holds nothing, so the poll gets its turn.
PROBE_PATIENCE = 60.0
# A full listing that reaches back less than this many intervals is turning
# over faster than it is read: whatever fell off the end between two polls was
# never seen.
SHORT_LISTING = 2
# Once a day is enough to be told that the listing is too short; the fix is a
# setting or a subreddit fewer, and neither happens faster for being repeated.
SHORT_ALERT_EVERY = 86400.0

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
        # Whether the first listing has been checked for subreddits that are
        # not in it. A subreddit that went private or got banned after it was
        # added is simply absent from a multireddit — the other members keep
        # the counts looking healthy, and nothing else would say so.
        self._checked = False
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
        # What the listing looked like last time, for /status and /list. In
        # memory: the next poll after a restart fills it in again.
        self._depth: float | None = None
        self._short = False
        self._latest: dict[str, int] = {}
        self._short_alerted_at: float | None = None
        # Ids skipped as too old in the previous poll. A post that old stays
        # in the listing for days, and counting it once per poll would make
        # `stale` a count of polls rather than of posts.
        self._skipped: set[str] = set()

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
                " own ceiling on one listing"
            )
        if not INTERVAL < MAX_AGE < store.CLAIM_KEEP:
            raise SystemExit(
                f"REDDIT_MAX_AGE={MAX_AGE} has to be longer than REDDIT_INTERVAL"
                f" ({INTERVAL:.0f}) and shorter than the {store.CLAIM_KEEP // 86400}-day"
                " claim retention — past that an old post is read as new again"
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
                last = "в выдаче не встречался"
            lines.append(
                f"👽 r/{sub} · <code>{NAME}:{sub}</code>"
                f" · с {time.strftime('%d.%m', time.localtime(added_at))} · {last}"
            )
        return lines

    def legend(self) -> list[str]:
        return [f"👽 reddit через RSS, опрос раз в {INTERVAL:.0f}с — /add r/имя, /remove r/имя"]

    def vitals(self) -> list[str]:
        """Under reddit's line in /status: the listing and today's requests."""
        subs = reddit_store.subreddits()
        head = f"сабреддитов {len(subs)} из {MAX_SUBS}"
        if not subs:
            head += " — добавь: /add r/имя"
        if self._depth is not None:
            head += (f" · выдача на {registry.span(self._depth)} назад"
                     f"{' ⚠️' if self._short else ''}")
        today = store.day()
        ops = store.platform_stats(today, today).get(NAME, {})
        errors = " · ".join(
            f"{kind[4:]}×{n}" for kind, n in sorted(ops.items()) if kind.startswith("err:")
        )
        parts = [f"опросов {ops.get('poll', 0)}", f"неудачных {ops.get('poll_fail', 0)}"]
        if errors:
            parts.append(f"ошибки: {html.escape(errors)}")
        parts.append(f"новых постов {ops.get('fresh', 0)}")
        return [head, "сегодня: " + " · ".join(parts)]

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
            f"В списке уже {MAX_SUBS} сабреддитов — это потолок: все они делят одну"
            " выдачу из 100 постов, и каждый новый сокращает, как далеко она достаёт."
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
        async with Reddit(user_agent=USER_AGENT, limit=LIMIT) as api:
            subs = reddit_store.subreddits()
            log.info("reading %s every %.0fs",
                     ", ".join(f"r/{s}" for s in subs) or "nothing yet — /add r/<name>",
                     INTERVAL)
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
        # Read at every poll, so /add and /remove take effect at the next one
        # without a restart and without a request of their own.
        subs = reddit_store.subreddits()
        if not subs:
            return
        api.subreddits = tuple(subs)
        store.bump_platform(NAME, "poll")
        try:
            async with self._turn():
                items = await api.entries()
        except RedditFatal:
            # The path or the User-Agent is wrong, or the only subreddit left
            # is gone. Let it reach the supervisor: it logs the whole thing and
            # backs off, rather than this loop asking the same rejected
            # question every five minutes.
            store.bump_platform(NAME, "poll_fail")
            raise
        except RedditError as exc:
            # Already retried inside the client, Retry-After and all. One quiet
            # interval and again — or longer, if Reddit named a longer break.
            self._owe(exc)
            store.bump_platform(NAME, "poll_fail")
            log.error("fetch failed, retrying at the next interval: %s", exc)
            return
        finally:
            self._count_errors(api)

        # The listing arrived, which is the only thing "reddit is alive" can
        # mean here — a quiet subreddit answers with the same 200 as a busy one.
        registry.beat(NAME)
        now = time.time()
        oldest_allowed = now - MAX_AGE
        fresh = usable = undated = 0
        found: set[str] = set()
        dated: list[int] = []
        skipped: set[str] = set()
        fallback = next(iter(subs))
        for item in items:
            try:
                post = normalize(item, fallback)
            except Exception:
                log.exception("could not read an entry, skipped")
                continue
            if post is None:
                continue
            usable += 1
            sub = post.source.split(":", 1)[1]
            found.add(sub)
            if post.created_at:
                dated.append(post.created_at)
                self._latest[sub] = max(self._latest.get(sub, 0), post.created_at)
                # Written before the subreddit was added, or so long ago that
                # its claim may already be gone: either way not a new order.
                if post.created_at < max(subs.get(sub, 0), oldest_allowed):
                    key = f"{post.source}/{post.external_id}"
                    skipped.add(key)
                    if key not in self._skipped and now - post.created_at < store.CLAIM_KEEP:
                        # Once, not every poll it stays in the listing, and only
                        # while a claim could still say it was read after all
                        # (the journal checks). Before the subreddit was added
                        # is by design; merely old is a reader that was down or
                        # behind, and a post nobody read.
                        pipeline.skipped(
                            post, "before_added" if post.created_at < subs.get(sub, 0)
                            else "too_old",
                            f"posted {int((now - post.created_at) // 3600)}h before this poll",
                        )
                    continue
            else:
                # Kept rather than guessed at: a post nobody can date is still
                # more likely an order than not, and the feed always dates them.
                undated += 1
            if await sink(post):
                fresh += 1
        stale = len(skipped - self._skipped)
        self._skipped = skipped

        store.bump_platform(NAME, "fetched", len(items))
        if fresh:
            store.bump_platform(NAME, "fresh", fresh)
        if stale:
            store.bump_platform(NAME, "stale", stale)
        log.info("%d new of %d fetched from %s%s", fresh, len(items), api.url,
                 f", {stale} too old to be new" if stale else "")
        if undated:
            log.warning("%d entries carry no date and were read as new — check the"
                        " feed's shape", undated)
        if not self._checked and items:
            missing = set(subs) - found
            if missing:
                log.warning(
                    "%d entries and not one from r/%s — a private or banned"
                    " subreddit looks exactly like a quiet one from here",
                    len(items), ", r/".join(sorted(missing)),
                )
            # Asked once: after this the operator either knows or the subreddit
            # is simply slow, and a warning every five minutes is one nobody reads.
            self._checked = True
        if items and not usable:
            # Every entry rejected is what a changed feed looks like, and it is
            # otherwise indistinguishable from a quiet subreddit.
            log.warning(
                "none of the %d entries from %s looked like a post — check the"
                " feed's shape. First entry: %s",
                len(items), api.url, str(items[0])[:300],
            )
        if dated:
            await self._measure(now - min(dated), full=len(items) >= LIMIT)

    async def _measure(self, depth: float, full: bool) -> None:
        """How far back the listing reached, and whether that is far enough.

        Only a full listing can be too short: one that came back with fewer
        entries than asked for already holds everything there is.
        """
        self._depth = depth
        self._short = full and depth < SHORT_LISTING * INTERVAL
        if not self._short:
            return
        store.bump_platform(NAME, "short")
        log.warning(
            "the listing reaches back only %s against a %.0fs interval — posts fall"
            " off its end between polls. Lower REDDIT_INTERVAL or /remove the"
            " busiest subreddit", registry.span(depth), INTERVAL,
        )
        now = time.time()
        if self._short_alerted_at is not None and now - self._short_alerted_at < SHORT_ALERT_EVERY:
            return
        self._short_alerted_at = now
        try:
            await notify.alert(
                "⚠️ <b>Reddit: выдача короче интервала</b>\n"
                f"{LIMIT} последних постов покрывают всего {registry.span(depth)}, а опрос"
                f" идёт раз в {INTERVAL:.0f}с — посты между опросами теряются.\n\n"
                "Уменьши REDDIT_INTERVAL или убери самый шумный сабреддит"
                " (/stats reddit покажет, какой)."
            )
        except Exception:
            # The warning above is already in the log; an alert that cannot be
            # sent must not cost the poll that found the problem.
            log.exception("could not alert about the short listing")


def build() -> RedditSource:
    reddit_store.install()
    return RedditSource()
