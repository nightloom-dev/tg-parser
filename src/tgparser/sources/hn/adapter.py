"""Hacker News: the monthly hiring threads, off Algolia's search API.

Nothing about the selection is HN-specific: a top-level comment goes into the
same queue the Telegram chats and the subreddits feed, and meets the same
stage-1 classifier, the same strict stage-2 gate and the same dedup. The
adapter's job is to find this month's threads, to read what landed in them
since the last poll, and to turn each top-level comment into a Post.

Which threads exist is `threads.THREADS`; which are read is HN_THREADS. They are
configuration rather than feeds managed from the bot: a monthly thread has no id
until its month starts, so it is found again by its title every month.
"""

import asyncio
import html
import logging
import os
import re
import time
from datetime import UTC, datetime

from ...core import notify, registry, store
from ...core.config import words
from ...core.models import Post
from ...core.registry import Sink
from . import store as hn_store
from .api import Algolia, HNError, HNFatal
from .threads import THREADS, Thread

log = logging.getLogger(__name__)

NAME = "hn"
ITEM = "https://news.ycombinator.com/item?id="

# --- settings ----------------------------------------------------------------
# Seconds between polls. Only how late an order may arrive: the API is free, and
# three requests a poll — two searches and one read — is ~36 an hour against its
# published 10 000. Nothing is worth saving at that price.
INTERVAL = float(os.environ.get("HN_INTERVAL", "300"))
# Oldest comment, in seconds, still read as new. The claim in `seen` is kept a
# week (store.CLAIM_KEEP), and a comment older than that would be claimed,
# billed and delivered all over again. Also the most a restart after an outage
# recovers, and why a source switched on mid-month does not replay the month.
MAX_AGE = int(os.environ.get("HN_MAX_AGE", str(3 * 86400)))
# Keys from threads.THREADS, in the order they are listed in /list. Unset, it is
# every thread in that list, so this module never has to name one.
WANTED = [word.lower() for word in words("HN_THREADS", " ".join(t.key for t in THREADS))]

# How far back a story still counts as one of the threads being read. A month
# and a bit, because the previous month's thread keeps getting the odd comment
# in the first days of the next one.
LOOKBACK = 40 * 86400
# How far behind the last read the next one starts. Algolia indexes a comment
# some time after it is posted — usually seconds — and without the overlap one
# indexed after its neighbours would fall behind the cursor for good. Generous,
# because it is cheap: the busiest twelve hours of a month are the first ones
# of the hiring thread — 212 comments, replies included, in September 2026 —
# still one request, and the repeats are the claim ledger's to drop.
OVERLAP = 12 * 3600
# From which day of the month a thread that has not turned up is worth an
# alert. The first weekday can be the 3rd, and the post lands mid-afternoon UTC.
MISSING_FROM_DAY = 5

_KEY = re.compile(r"^[a-z0-9_]+$")
# What HN leaves in place of a comment that was taken down.
_REMOVED = {"[flagged]", "[dead]", "[deleted]"}

# HN writes a comment in a handful of tags: <p> between paragraphs and never
# closed, <a> round every URL, <i>, <pre><code>. A long link's visible text is
# the URL cut short with "...", so the href is the one kept — it is where the
# application form and the address to write to are.
_LINK = re.compile(r"<a\s[^>]*?href=\"([^\"]*)\"[^>]*>.*?</a>", re.IGNORECASE | re.DOTALL)
_BREAK = re.compile(r"<p>|</p>|<br\s*/?>|</?pre>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]*>")
_AROUND_BREAK = re.compile(r"[ \t]*\n[ \t]*")
_BLANK_RUN = re.compile(r"\n{3,}")
# "Ask HN: Who is hiring? (September 2026)" -> "September 2026".
_TITLE_MONTH = re.compile(r"\(([^()]*)\)\s*$")
# Spelled out rather than taken from the locale, which is the server's.
_MONTHS = {name: number for number, name in enumerate((
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december"), start=1)}


def plain(markup: str) -> str:
    """A comment's HTML as text.

    Tags come off before entities, for the reason reddit's `plain` spells out:
    "budget &lt;$500" unescaped first is "budget <$500", and the tag pattern
    would eat the budget.
    """
    text = _LINK.sub(lambda m: m.group(1), markup)
    text = _TAG.sub("", _BREAK.sub("\n\n", text))
    text = _AROUND_BREAK.sub("\n", html.unescape(text))
    return _BLANK_RUN.sub("\n\n", text).strip()


def normalize(hit: dict, thread: Thread, title: str = "") -> Post | None:
    """One comment as a Post, or None if it is not a post worth reading.

    `title` is the story's, and goes in as where it was posted: stage 2 is
    then told it is reading a hiring thread, where "SEEKING WORK" is somebody
    advertising themselves.
    """
    story_id = hit.get("story_id")
    if story_id is None or hit.get("parent_id") != story_id:
        # A reply under somebody's post — "this is the wrong thread", "sent you
        # an email" — is an answer to an order, not one.
        return None
    text = plain(str(hit.get("comment_text") or ""))
    if not text or text in _REMOVED:
        return None
    external_id = str(hit.get("objectID") or "").strip()
    if not external_id:
        log.warning("comment with no id, skipped: %s", str(hit)[:200])
        return None
    return Post(
        source=f"{NAME}:{thread.key}",
        # HN's item ids are global, so this is unique well beyond the feed.
        external_id=external_id,
        text=text,
        url=f"{ITEM}{external_id}",
        # HN has no private messages: the handle is who wrote it, not a way to
        # reach them. The post itself says how — an address, a form.
        author=str(hit.get("author") or "").strip() or None,
        # The handle is the account: HN has nothing else to tell people apart by.
        author_id=str(hit.get("author") or "").strip() or None,
        created_at=int(hit.get("created_at_i") or 0),
        about=title,
        raw=hit,
    )


def _month(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m")


def story_month(story: dict) -> str:
    """The month a thread is for: the one in its title, else the one it was
    posted in. A thread for October posted late on September 30th is October's."""
    if match := _TITLE_MONTH.search(story["title"]):
        name, _, year = match.group(1).strip().partition(" ")
        if name.lower() in _MONTHS and year.isdigit():
            return f"{year}-{_MONTHS[name.lower()]:02d}"
    return _month(story["created_at"])


def selected() -> list[Thread]:
    """The threads HN_THREADS asks for, in its order, each once."""
    by_key = {thread.key: thread for thread in THREADS}
    return [by_key[key] for key in dict.fromkeys(WANTED) if key in by_key]


class HNSource:
    name = NAME

    def __init__(self) -> None:
        # {thread key: its stories within LOOKBACK, oldest first}. None until
        # the first search came back, so "not looked for yet" and "looked for
        # and not there" read differently. On the source and not inside run():
        # supervise() keeps this object across restarts.
        self._stories: dict[str, list[dict]] | None = None
        # On the loop's clock. Zero means never, so a cold start is immediate.
        self._next_poll = 0.0
        # {story id: wall-clock time of the last read that covered it}. Where the
        # next read of that story starts, less OVERLAP.
        self._asked: dict[int, int] = {}
        # {thread key: when the newest top-level post read from it was written}.
        self._latest: dict[str, int] = {}
        # Threads whose last search failed. What was found for them before is
        # still read, but nobody can say they are missing.
        self._failed: set[str] = set()

    def validate(self) -> None:
        # Against the values this module holds, not the environment as it is
        # now: everything here is read at import.
        keys = [thread.key for thread in THREADS]
        for thread in THREADS:
            if not _KEY.match(thread.key) or keys.count(thread.key) > 1:
                raise SystemExit(
                    f"hn thread key {thread.key!r} has to be unique and made of a-z, 0-9"
                    " and _: it is the feed's name in /stats and a word in HN_THREADS"
                )
            if not (thread.author or thread.query):
                raise SystemExit(f"hn thread {thread.key!r} needs an author or a query to search by")
            try:
                re.compile(thread.title)
            except re.error as exc:
                raise SystemExit(f"hn thread {thread.key!r} has a bad title pattern: {exc}") from exc
        if not WANTED:
            raise SystemExit("HN_THREADS is empty: the hn source would read nothing")
        if unknown := [key for key in WANTED if key not in keys]:
            raise SystemExit(
                f"HN_THREADS names {' '.join(unknown)!r}, which is not a thread this source"
                f" knows; the known ones are {' '.join(keys)} (sources/hn/threads.py)"
            )
        if not 0 < INTERVAL < MAX_AGE < store.CLAIM_KEEP:
            raise SystemExit(
                f"HN_MAX_AGE={MAX_AGE} has to be longer than HN_INTERVAL ({INTERVAL:.0f})"
                f" and shorter than the {store.CLAIM_KEEP // 86400}-day claim retention —"
                " past that an old comment is read as new again"
            )

    def titles(self) -> dict[str, str]:
        return {f"{NAME}:{thread.key}": f"HN · {thread.label}" for thread in selected()}

    def current(self, thread: Thread, now: float) -> list[dict]:
        """This month's stories for a thread: one, or two when two people posted it."""
        month = _month(now)
        return [story for story in (self._stories or {}).get(thread.key, [])
                if story_month(story) == month]

    def _missing_now(self, thread: Thread, now: float) -> bool:
        """Late enough in the month that a thread not found is a thread gone.

        Never for a thread whose search just failed: not knowing is not absence.
        """
        return (self._stories is not None and thread.key not in self._failed
                and not self.current(thread, now)
                and datetime.fromtimestamp(now, UTC).day >= MISSING_FROM_DAY)

    def describe(self) -> list[str]:
        now = time.time()
        lines = []
        for thread in selected():
            head = f"{html.escape(thread.label)} · <code>{NAME}:{thread.key}</code>"
            stories = (self._stories or {}).get(thread.key, [])
            if self._stories is None:
                lines.append(f"{head} · ещё не искали")
                continue
            if not stories:
                lines.append(f"{head} · за {LOOKBACK // 86400} дн. тред не найден")
                continue
            story = stories[-1]
            match = _TITLE_MONTH.search(story["title"])
            name = match.group(1) if match else f"item {story['id']}"
            line = (f'{head} · <a href="{ITEM}{story["id"]}">{html.escape(name)}</a>'
                    f" · комментариев {story['comments']}")
            if len(twins := self.current(thread, now)) > 1:
                line += f" · тредов за месяц {len(twins)}"
            if newest := self._latest.get(thread.key):
                line += f" · последний пост {registry.span(now - newest)} назад"
            if self._missing_now(thread, now):
                line += " · ⚠️ за этот месяц треда нет"
            lines.append(line)
        return lines

    def legend(self) -> list[str]:
        return [f"Через hn.algolia.com, опрос раз в {registry.span(INTERVAL)}. Треды"
                " находятся сами каждый месяц; какие читать — HN_THREADS в .env"]

    def vitals(self) -> list[str]:
        """Under hn's line in /status: whether this month's threads are there,
        and today's requests."""
        now = time.time()
        found = []
        for thread in selected():
            if self._stories is None:
                mark = "ещё не искали"
            elif thread.key in self._failed:
                mark = "⚠️ поиск треда не удался"
            elif self.current(thread, now):
                mark = "✓"
            elif self._missing_now(thread, now):
                mark = "⚠️ нет за этот месяц"
            else:
                mark = "ждём тред этого месяца"
            found.append(f"{thread.key} {mark}")
        today = store.day()
        ops = store.platform_stats(today, today).get(NAME, {})
        errors = " · ".join(
            f"{kind[4:]}×{n}" for kind, n in sorted(ops.items()) if kind.startswith("err:")
        )
        # Failures first, a line of their own, and only when there were any.
        warnings = [f"⚠️ неудачных опросов: {ops.get('poll_fail', 0)}"
                    + (f" ({html.escape(errors)})" if errors else "")
                    ] if ops.get("poll_fail") or errors else []
        if ops.get("gap"):
            warnings.append(f"⚠️ пропусков в чтении: {ops['gap']}")
        return [*warnings, "треды: " + html.escape(" · ".join(found)),
                f"сегодня: опросов {ops.get('poll', 0)} · новых постов {ops.get('fresh', 0)}"]

    # --- reading ------------------------------------------------------------

    async def run(self, sink: Sink) -> None:
        async with Algolia() as api:
            log.info("reading %s every %.0fs",
                     ", ".join(thread.label for thread in selected()), INTERVAL)
            while True:
                # Counted from the last poll, not from the last start: a fatal
                # reaches the supervisor, which is back in five seconds, and
                # the interval has to survive that. Same as reddit.
                loop = asyncio.get_running_loop()
                if loop.time() < self._next_poll:
                    await asyncio.sleep(self._next_poll - loop.time())
                self._next_poll = loop.time() + INTERVAL
                await self._poll(api, sink)

    def _since(self, story_id: int, now: int) -> int:
        """Where the next read of one story starts."""
        floor = now - MAX_AGE
        asked = self._asked.get(story_id)
        return floor if asked is None else max(floor, asked - OVERLAP)

    def _count_errors(self, api) -> None:
        """File the failed attempts the client kept count of, retries included."""
        errors = getattr(api, "errors", None)
        if not errors:
            return
        for kind, n in errors.items():
            store.bump_platform(NAME, f"err:{kind}", n)
        errors.clear()

    async def _poll(self, api: Algolia, sink: Sink) -> None:
        store.bump_platform(NAME, "poll")
        # Taken before the request: whatever is posted while it is on its way
        # may or may not be in the answer, so the next read starts from here.
        now = int(time.time())
        try:
            # Every poll, not once in a while: a search is one small request,
            # and a new month's thread — the busiest hours of the month — is
            # then read from the first poll after it is posted.
            await self._find(api, now)
            reading = {story["id"]: (thread, story)
                       for thread in selected() for story in self._stories.get(thread.key, [])}
            # One request covers every thread, so it starts where the one read
            # least recently needs it to. A story nobody has read yet — a new
            # month's thread — takes it back to MAX_AGE once; the rest of that
            # answer is repeats, and the claim ledger drops them.
            since = min((self._since(sid, now) for sid in reading), default=now)
            hits = await api.comments(list(reading), since) if reading else []
        except HNFatal:
            # A request the API will not take is not something the next
            # interval fixes. The supervisor logs it and backs off.
            store.bump_platform(NAME, "poll_fail")
            raise
        except HNError as exc:
            store.bump_platform(NAME, "poll_fail")
            log.error("fetch failed, retrying at the next interval: %s", exc)
            return
        finally:
            self._count_errors(api)

        fresh = 0
        # Oldest first, so the cards arrive in the order the posts were written.
        for hit in sorted(hits, key=lambda h: int(h.get("created_at_i") or 0)):
            thread, story = reading.get(hit.get("story_id"), (None, None))
            if thread is None:
                continue
            try:
                post = normalize(hit, thread, story["title"])
            except Exception:
                log.exception("could not read a comment, skipped")
                continue
            if post is None:
                continue
            if post.created_at:
                self._latest[thread.key] = max(self._latest.get(thread.key, 0), post.created_at)
            if await sink(post):
                fresh += 1
        # Only now: a sink that raises halfway through leaves the rest of this
        # answer unread, and the next read has to start where this one did.
        # Whatever did get through is dropped by the claim ledger. Same for the
        # heartbeat — a cycle is clean once its posts are handed over.
        unread = [self._asked[sid] - OVERLAP for sid in reading
                  if sid in self._asked and self._asked[sid] - OVERLAP < now - MAX_AGE]
        for sid in reading:
            self._asked[sid] = now
        if unread:
            await self._lost(min(unread), now - MAX_AGE)
        registry.beat(NAME)
        store.bump_platform(NAME, "fetched", len(hits))
        if fresh:
            store.bump_platform(NAME, "fresh", fresh)
            log.info("%d new of %d fetched", fresh, len(hits))
        await self._check_missing(now)

    async def _lost(self, since: int, until: int) -> None:
        """A stretch of comments no read will reach: the reader was stopped —
        by /off, or a source down that long — for longer than MAX_AGE, past
        which nothing is read as new. Counted, logged and alerted, once: the
        stretch is gone either way, and nobody must take it for a quiet week."""
        store.bump_platform(NAME, "gap")
        log.error("comments written %s to %s are older than HN_MAX_AGE now and not read",
                  _moment(since), _moment(until))
        try:
            await notify.alert(
                "⚠️ <b>Hacker News: пропущены комментарии</b>\n"
                f"Написанные с {_moment(since)} по {_moment(until)} UTC не прочитаны:"
                f" источник не читался дольше HN_MAX_AGE ({MAX_AGE // 3600} ч),"
                " а старше этого комментарии не считаются новыми."
            )
        except Exception:
            # Counted and logged already; an alert that cannot be sent must
            # not cost the poll that noticed.
            log.exception("could not alert about the comments not read")

    async def _find(self, api: Algolia, now: int) -> None:
        """This month's threads and last month's, for everything HN_THREADS names.

        A search that fails keeps what it found last time and is tried again at
        the next poll, so a thread whose search breaks — a new entry with a query
        Algolia refuses — does not stop the others being read. Only the very
        first search has nothing to fall back on, and fails the poll.
        """
        previous = self._stories or {}
        found: dict[str, list[dict]] = {}
        failed: set[str] = set()
        for thread in selected():
            try:
                found[thread.key] = await api.stories(thread, now - LOOKBACK)
            except HNError as exc:
                if self._stories is None:
                    raise
                failed.add(thread.key)
                found[thread.key] = previous.get(thread.key, [])
                hint = (" — check its entry in sources/hn/threads.py"
                        if isinstance(exc, HNFatal) else "")
                log.warning("search for the %s thread failed, reading what it found"
                            " before%s: %s", thread.key, hint, exc)
        known = {story["id"] for stories in previous.values() for story in stories}
        for key, stories in found.items():
            for story in stories:
                if story["id"] not in known:
                    log.info("thread %s: %s, item %d by %s", key, story["title"],
                             story["id"], story["author"] or "?")
        self._stories, self._failed = found, failed
        # A story that has aged out of LOOKBACK is no longer read, and its
        # place in the cursor goes with it.
        live = {story["id"] for stories in found.values() for story in stories}
        self._asked = {sid: at for sid, at in self._asked.items() if sid in live}

    async def _check_missing(self, now: float) -> None:
        """Say so when a thread stops being posted.

        This is how the freelancer thread went in November 2025: whoishiring
        simply stopped, and a source reading it would have gone quiet looking
        exactly like a slow month.
        """
        month = _month(now)
        for thread in selected():
            # Written down in the database, not in memory: every deploy is a
            # restart, and "once a month" has to survive them.
            if not self._missing_now(thread, now) or not hn_store.first_missing(thread.key, month):
                continue
            store.bump_platform(NAME, "no_thread")
            log.warning(
                "no %s thread for %s — if nobody posts it any more, drop %s from HN_THREADS",
                thread.label, month, thread.key,
            )
            try:
                await notify.alert(
                    f"⚠️ <b>Hacker News: нет треда «{html.escape(thread.label)}» за"
                    f" {datetime.fromtimestamp(now, UTC).strftime('%m.%Y')}</b>\n"
                    f"К {MISSING_FROM_DAY}-му числу он так и не появился — возможно, его"
                    " перестали вести. Пока его нет, заказов оттуда не будет.\n\n"
                    f"Если не вернётся, убери <code>{html.escape(thread.key)}</code>"
                    " из HN_THREADS."
                )
            except Exception:
                # The warning is already in the log; an alert that cannot be
                # sent must not cost the poll that noticed.
                log.exception("could not alert about the missing thread")


def _moment(at: int) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%d.%m %H:%M")


def build() -> HNSource:
    hn_store.install()
    return HNSource()
