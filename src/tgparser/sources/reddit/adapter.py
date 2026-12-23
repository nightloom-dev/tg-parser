"""Reddit, read out of the Arctic Shift archive — and, in build(), who it is
read through: this reader is off unless REDDIT_PROVIDER=arctic, and the one
that is on, poller.py, is built on what is here.

Nothing about the selection is Reddit-specific: posts go into the same queue
the Telegram chats feed, so they meet the same stage-1 classifier, the same
strict stage-2 gate and the same dedup. The adapter's job is to read every
subreddit on the list from where it left off, to tell a post Reddit shows from
one it hides, to look the hidden ones up again once a moderator may have
approved them, and to keep the subreddit list the operator manages from the
bot — /add r/x, /remove r/x — in the database, where a change needs no restart
and survives one.
"""

import asyncio
import html
import logging
import os
import re
import time
from collections import Counter
from datetime import datetime

from ...core import notify, pipeline, registry, store
from ...core.config import tz
from ...core.models import Post
from ...core.registry import Sink
from . import store as reddit_store
from .arctic import MAX_IDS, MAX_LIMIT, REDDIT, Archive, ArchiveError, ArchiveFatal

log = logging.getLogger(__name__)

NAME = "reddit"

# What this identifies itself as to the archive, which asks to be asked
# considerately and can only ask back if it knows who is asking: put your own
# contact in REDDIT_USER_AGENT.
DEFAULT_USER_AGENT = "tg-parser/0.1 (+https://github.com/nightloom-dev/tg-parser)"


def _subreddit_name(raw: str) -> str:
    """'forhire', 'r/forhire', '/r/forhire/', 'reddit:forhire' and the full URL
    all mean one thing.

    Case-folded, because both sides of the source key have to agree: the
    archive spells the subreddit the way its owner capitalised it —
    "ProgrammingBuddies" — and /add spells it however it was typed. Two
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
# Who Reddit is read through. `monid` is poller.py, by the call; `arctic` is the
# reader in this module, free, and off since Arctic Shift stopped taking in new
# posts on 2026-12-17: kept whole, for the day it starts again.
PROVIDER = os.environ.get("REDDIT_PROVIDER", "").strip().lower() or "monid"
# Seconds between the starts of two rounds: how late an order may reach the
# operator, on top of the ~15s the archive takes to read it. A round is a
# request per subreddit at least, so under a minute reads as a minute — raised,
# with a word in the log, rather than refused: an .env written for some other
# reader must not keep the whole bot from starting.
MIN_INTERVAL = 60.0
_INTERVAL_SET = float(os.environ.get("REDDIT_INTERVAL", "300"))
INTERVAL = max(_INTERVAL_SET, MIN_INTERVAL)
USER_AGENT = os.environ.get("REDDIT_USER_AGENT", "").strip() or DEFAULT_USER_AGENT
# Oldest post, in seconds, that is still read as new. A claim in `seen` is kept
# only a week (store.CLAIM_KEEP): past that the same old post would be claimed,
# billed and delivered all over again. Also the most a reader that was down
# recovers: the archive has everything, but a three-day-old order is not news.
MAX_AGE = int(os.environ.get("REDDIT_MAX_AGE", str(3 * 86400)))
# Settings of the Atom-feed reader that nothing reads any more. Named in the log
# at startup, so an .env that still sets them is not taken for one that works.
RETIRED = ("REDDIT_LIMIT", "REDDIT_JOBS_DEPTH")
# Every subreddit is a request of its own each round — the archive answers
# `a,b` and `a+b` with nothing — so the list is a request budget: three hundred
# take ~4 minutes a round at PARALLEL requests of ~1.5s.
MAX_SUBS = 300
# Requests in flight at once, and the least time between two of them starting.
# "If you're a normal user and only make a couple requests per second, you
# have nothing to worry about", says the archive; this stays under two a
# second, and the archive's own 429 and its reset are honoured on top.
PARALLEL = 2
REQUEST_GAP = 0.5
# How far behind a subreddit's cursor every read starts again. The archive
# reads a post ~15s after it is written, a few minutes at worst (151s was the
# worst of a few hundred, 2026-11-18), and not strictly in order; a post it
# reads after its subreddit was read past it is found here, the claim ledger
# drops what is read twice, and `late` counts what this finds.
LOOKBACK = 600
# Once an hour (and at the first round after a start) every subreddit is read
# from SWEEP_DEPTH before its cursor rather than LOOKBACK: a post the archive
# adds well after it was written — filling in its own outage once it reads
# Reddit live again, say — is behind every cursor by then. The claim ledger
# drops the repeats, and `late` counts what it finds. ~One request a
# subreddit an hour. It is the heavy question, the one a loaded archive
# answers 422: a subreddit it is turned away for is read a LOOKBACK back in
# the same round, and owed the long read at every round until one is answered.
SWEEP_EVERY = 3600.0
SWEEP_DEPTH = 6 * 3600
# Pages of one subreddit in one round. A round reads every subreddit, so one
# that is days behind — after an outage — catches up a thousand posts a round
# rather than holding the rest up; it is read on from there next round.
PAGES = 10
# Seconds a cursor may be ahead of the clock before it is taken for one written
# by a clock that was wrong, and the subreddit is read again from its floor.
CLOCK_SLACK = 300
# How long a subreddit may go unread before the admins hear of it: well inside
# REDDIT_MAX_AGE, so there is still time to do something about it.
STALE_AFTER = max(3600.0, 3 * INTERVAL)
# How far behind Reddit the archive may be before /status and the stale alert
# say so: the newest post it has, against the clock.
FRONTIER_LAG = 900.0
# A hidden post is looked up again once the archive has read it a second time —
# 48h after it was written, 48.1h at the latest (2026-11-18) — and a post a
# moderator approved in between, after the spam filter or AutoModerator held
# it, is delivered then, late but not lost. One the archive has not read again
# by then is looked up every RECHECK_EVERY while it is young enough to be read
# as new; one it has read again and still hides is done with, since the archive
# reads it no more. Only while REDDIT_MAX_AGE leaves room for it (RECHECK).
RECHECK_AFTER = 49 * 3600
RECHECK_EVERY = 4 * 3600
RECHECK = RECHECK_AFTER + INTERVAL < MAX_AGE
# Lookups of MAX_IDS hidden posts in one round, at most.
RECHECK_BATCHES = 4
# Why Reddit hides a post, as the archive spells it, where waiting changes
# nothing: the author deleted it, or Reddit's own staff took it down.
FINAL = frozenset({"deleted", "author", "anti_evil_ops", "community_ops",
                   "content_takedown", "copyright_takedown", "legal"})
# How long a subreddit has to be on the list with nothing read from it since
# the start before the log names it as maybe private or banned: the archive
# answers a subreddit that went quiet and one that went away the same way.
MISSING_AFTER = 86400.0
# A subreddit whose newest post is older than this is added with a warning: it
# may be private or banned, which the archive cannot tell from quiet.
DORMANT = 30 * 86400

# Field names: the archive's rows are ours (arctic.row), but a stored `raw` from
# an older reader is replayed through here too, so the alternatives stay.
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
# Reddit's ids: base 36, lower case.
_BASE36 = re.compile(r"^[0-9a-z]{1,16}$")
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
    return f"{REDDIT}{url}" if url.startswith("/") else url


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

    Stripping it matters: the Atom feed spelled the id with it and a permalink
    without, and the claim ledger would deliver the same post twice.
    """
    raw = _first(item, _ID_KEYS)
    if raw:
        return raw.removeprefix("t3_")
    if match := _ID_IN_URL.search(url):
        return match.group(1)
    return ""


def _subreddit_of(item: dict, url: str, fallback: str) -> str:
    """Which subreddit this post is in, by its own word.

    What keeps `Post.source` the feed a post was actually found in — the
    statistics that decide whether a subreddit is worth reading are per-feed.
    """
    if raw := _first(item, ("subreddit",)):
        return _subreddit_name(raw)
    if match := _SUB_IN_URL.search(url):
        return match.group(1).lower()
    # Neither the post nor its link says. Guessing keeps the post, but the
    # guess is also a claim key: if the same post arrives later with its
    # subreddit present it is filed under a different source and delivered
    # twice, and that is worth a line in the log rather than silence.
    log.warning("post names no subreddit, filing it under r/%s: %s",
                fallback, str(item)[:200])
    return fallback


def normalize(item: dict, fallback: str = "") -> Post | None:
    """One archived post as a Post, or None if it is not a post worth reading.

    `fallback` is the subreddit to file a post under when neither it nor its
    link names one.
    """
    # A subreddit's posts are submissions only, but a replayed row need not be.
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
        log.warning("post with no usable id, skipped: %s", str(item)[:200])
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
        url=url or f"{REDDIT}/r/{subreddit}/comments/{external_id}/",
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


class RedditSource:
    name = NAME

    def __init__(self) -> None:
        # Whether the subreddits have been checked for any that never show up.
        # A subreddit that went private or got banned after it was added just
        # stops having new posts, and nothing else would say so. Checked once,
        # a day after the start, against everything read by then.
        self._checked = False
        self._since = time.time()
        # When the next round may start, on the loop's own clock. It lives on
        # the source and not inside run() because supervise() keeps this object
        # across restarts, and a restart is precisely when the interval has to
        # survive. Zero means "never polled", so a cold start is immediate.
        self._next_poll = 0.0
        # The newest post read from each subreddit since the start, for /list.
        self._latest: dict[str, int] = {}
        # The newest post in the archive, and when it was asked: how far behind
        # Reddit it is. In memory; the next round asks again.
        self._frontier: int | None = None
        self._frontier_at = 0.0
        # The subreddits the admins were told are unread, and the ones they
        # were told are past REDDIT_MAX_AGE, until each is read again.
        self._stale: set[str] = set()
        self._overdue: set[str] = set()
        # The alerts that reached no admin yet, tried again with each round
        # until one did (notify.Owed); and the `reddit_lost` rows whose
        # alert is among them. A row leaves the store only once everything
        # owed got through: a restart forgets the keeper, never the store,
        # and builds the alert of what is left again.
        self._owed = notify.Owed()
        self._handed: set[int] = set()
        # When a round last read every subreddit SWEEP_DEPTH back; never at
        # the start, so the first round after one does.
        self._swept = 0.0
        # Subreddits whose read SWEEP_DEPTH back did not get through: asked
        # for again at every round until it does, whatever the hour.
        self._deep_owed: set[str] = set()
        # Whether a round has run since the start, for /list.
        self._polled = False
        # The rounds' client while it runs: a wait the archive named it is
        # one /add has to keep to as well.
        self._api: Archive | None = None

    def validate(self) -> None:
        # Checked against the values this module actually holds, not against the
        # environment as it stands now: everything here is read at import, so
        # validating the live environment could pass while the adapter runs on
        # something else.
        if INTERVAL != _INTERVAL_SET:
            log.warning("REDDIT_INTERVAL=%.0f reads as %.0f: a round is a request per"
                        " subreddit at least", _INTERVAL_SET, INTERVAL)
        if MAX_AGE >= store.CLAIM_KEEP:
            raise SystemExit(
                f"REDDIT_MAX_AGE={MAX_AGE} has to be shorter than the"
                f" {store.CLAIM_KEEP // 86400}-day claim retention — past that an old"
                " post is read as new again"
            )
        # The alert that reading stopped has to come while what it missed can
        # still be read, and a round's look back must not be cut short by the
        # age limit: a post found there but too old would be dropped unseen.
        if MAX_AGE < (least := STALE_AFTER + INTERVAL + LOOKBACK):
            raise SystemExit(
                f"REDDIT_MAX_AGE={MAX_AGE} has to be at least {least:.0f}: the alert that"
                f" Reddit is not read comes {registry.span(STALE_AFTER)} after it stops,"
                " and has to come before what was missed is too old to read"
            )
        if not RECHECK:
            log.warning("REDDIT_MAX_AGE=%d leaves no room to look hidden posts up again"
                        " %s after they were written: a post a moderator approves late"
                        " is not read", MAX_AGE, registry.span(RECHECK_AFTER))
        for name in RETIRED:
            if os.environ.get(name, "").strip():
                log.warning("%s is set but read by nothing: Reddit is read out of"
                            " Arctic Shift now", name)

    def titles(self) -> dict[str, str]:
        return {f"{NAME}:{sub}": f"r/{sub}" for sub in reddit_store.subreddits()}

    def describe(self) -> list[str]:
        now = time.time()
        lines = []
        for sub, added_at in reddit_store.subreddits().items():
            if newest := self._latest.get(sub):
                last = f"последний пост {registry.span(now - newest)} назад"
            elif not self._polled:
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
        lines = [(f"Через архив Arctic Shift, опрос раз в {registry.span(INTERVAL)}. "
                  "Добавить - /add r/имя, убрать - /remove r/имя")]
        if RECHECK:
            lines.append(
                "Посты, которые Reddit скрыл - удалённые и ждущие проверки модераторов -"
                f" не читаются, но через {registry.span(RECHECK_AFTER)} перепроверяются:"
                " одобренные позже приходят тогда."
            )
        return lines

    def vitals(self) -> list[str]:
        """Under reddit's line in /status: what is wrong first, a line each and
        marked at its start; then how far the subreddits are read, the hidden
        posts waiting for a second look, and today's requests. The failures
        only when there were any: "неудачных 0" was a third of the line on
        every healthy day."""
        subs = reddit_store.subreddits()
        now = time.time()
        warnings, head = [], f"сабреддитов {len(subs)} (лимит {MAX_SUBS})"
        if not subs:
            head += " - добавь: /add r/имя"
        else:
            # The one number that says whether posts are being missed: every
            # subreddit is read at least this far.
            age = now - self._oldest(subs)
            if age > STALE_AFTER:
                warnings.append(f"⚠️ прочитано всё только до {registry.span(age)} назад")
            else:
                head += f" · прочитано всё до {registry.span(age)} назад"
        if subs and (lag := self._lag()) is not None and lag > FRONTIER_LAG:
            warnings.append(f"⚠️ архив Arctic Shift отстаёт от Reddit на {registry.span(lag)}")
        today = store.day()
        ops = store.platform_stats(today, today).get(NAME, {})
        lines = [head]
        if subs and RECHECK:
            again = f"скрытых постов ждут перепроверки: {reddit_store.waiting()}"
            if ops.get("approved"):
                again += f" · одобрено позже сегодня {ops['approved']}"
            lines.append(again)
        errors = " · ".join(
            f"{kind[4:]}×{n}" for kind, n in sorted(ops.items()) if kind.startswith("err:")
        )
        if ops.get("gap"):
            warnings.append(f"⚠️ сабреддитов с потерянными постами: {ops['gap']}")
        if ops.get("poll_fail") or errors:
            warnings.append(f"⚠️ неудачных опросов: {ops.get('poll_fail', 0)}"
                            + (f" ({html.escape(errors)})" if errors else ""))
        today_line = (f"сегодня: опросов {ops.get('poll', 0)} · запросов {ops.get('requests', 0)}"
                      f" · новых постов {ops.get('fresh', 0)}"
                      f" · скрытых {ops.get('removed', 0)}")
        return [*warnings, *lines, today_line]

    def _lag(self) -> float | None:
        """How far behind Reddit the archive was when last asked."""
        if self._frontier is None:
            return None
        return max(0.0, self._frontier_at - self._frontier)

    @staticmethod
    def _behind(subs: dict[str, int]) -> dict[str, int]:
        """How far each subreddit is read: its cursor, and for one not read yet
        where its first read starts — the Atom reader's mark, or when it was
        added if that is later."""
        cursors, legacy = reddit_store.cursors(), reddit_store.covered()
        return {sub: max(cursors.get(sub, legacy if legacy is not None else added), added)
                for sub, added in subs.items()}

    def _oldest(self, subs: dict[str, int]) -> int:
        """How far every subreddit is read."""
        return min(self._behind(subs).values())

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
            return (f"«{html.escape(ref)}» - не имя сабреддита. "
                    "Латиница, цифры и _, например: /add r/forhire")
        if sub in reddit_store.subreddits():
            return f"r/{sub} уже в списке."
        if full := self._full():
            return full
        refusal, newest = await self._probe(sub)
        if refusal:
            return refusal
        # Checked again: the check took a request, and another /add may have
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
        title = _first(newest, ("title",)) or "без заголовка"
        when = _timestamp(newest)
        ago = f", {registry.span(time.time() - when)} назад" if when else ""
        reply += f"\nПоследний пост там: «{html.escape(title[:120])}»{ago}."
        if when and time.time() - when > DORMANT:
            reply += ("\n⚠️ Новых постов там давно нет. Возможно, сабреддит закрыт или"
                      " забанен - архив этого не различает.")
        return reply

    async def drop(self, ref: str) -> str:
        # Local only: a subreddit that went private or was banned can no longer
        # be read, and that is exactly when removing it matters most.
        sub = _subreddit_name(ref)
        if not reddit_store.remove(sub):
            return f"r/{html.escape(sub)} нет в списке. Что читается - в /list."
        self._latest.pop(sub, None)
        log.info("subreddit removed: r/%s", sub)
        reply = f"Удалён r/{sub}. Его статистика остаётся в /stats."
        if not reddit_store.subreddits():
            reply += " Сабреддитов не осталось - Reddit больше не опрашивается."
        return reply

    def _full(self) -> str | None:
        if len(reddit_store.subreddits()) < MAX_SUBS:
            return None
        return (
            f"В списке уже {MAX_SUBS} сабреддитов - это потолок: каждый - отдельный запрос"
            " к архиву в каждом опросе. Сначала убери лишний: /remove r/имя."
        )

    async def _probe(self, sub: str) -> tuple[str | None, dict | None]:
        """Ask the archive for the subreddit's newest post.

        (refusal, None) when it has none or could not answer, (None, the post)
        when it has. One request, no retries: /add asks again by itself when
        the answer is "not now" (registry.Later). A subreddit the archive has
        never seen a post of is one nobody can read, whatever the reason.
        """
        if self._api is not None and (wait := self._api.owed()) > 0:
            # The archive told the rounds to wait: the check would only be
            # one more request inside its limit.
            return registry.Later(
                f"Не удалось проверить r/{html.escape(sub)}: Arctic Shift просил подождать"
                f" {registry.span(wait)}. Не добавлен - попробуй позже.", wait), None
        api = Archive(user_agent=USER_AGENT, retries=0)
        try:
            async with api:
                newest = await api.latest(sub)
        except ArchiveFatal as exc:
            log.info("check of r/%s refused: %s", sub, exc)
            return (f"r/{html.escape(sub)} не добавлен: Arctic Shift отказал"
                    f" ({html.escape(str(exc)[:200])})."), None
        except ArchiveError as exc:
            log.warning("could not check r/%s: %s", sub, exc)
            return registry.Later(
                f"Не удалось проверить r/{html.escape(sub)}: Arctic Shift сейчас не отвечает"
                f" ({html.escape(exc.kind)}). Не добавлен - попробуй через пару минут.",
                exc.retry_after,
            ), None
        finally:
            self._count(api)
        if newest is None:
            return (f"r/{html.escape(sub)} не добавлен: в архиве Arctic Shift нет ни одного"
                    " его поста - такого сабреддита нет, или его не читал никто, кроме"
                    " участников."), None
        return None, newest

    def _count(self, api: Archive, tally: Counter | None = None) -> None:
        """File the requests the client made and the attempts that failed,
        retries included, and what a round counted."""
        for kind, n in api.errors.items():
            store.bump_platform(NAME, f"err:{kind}", n)
        api.errors.clear()
        if api.requests:
            store.bump_platform(NAME, "requests", api.requests)
            api.requests = 0
        for kind, n in (tally or {}).items():
            if n:
                store.bump_platform(NAME, kind, n)

    # --- reading ------------------------------------------------------------

    async def run(self, sink: Sink) -> None:
        async with Archive(user_agent=USER_AGENT, parallel=PARALLEL, gap=REQUEST_GAP) as api:
            self._api = api
            subs = reddit_store.subreddits()
            log.info("reading %s out of Arctic Shift every %.0fs",
                     ", ".join(f"r/{s}" for s in subs) or "nothing yet — /add r/<name>",
                     INTERVAL)
            loop = asyncio.get_running_loop()
            while True:
                # The interval is counted from the last round, not from the last
                # start: the supervisor brings a source back in seconds, and a
                # round ahead of the sleep would ask the same failing question
                # every few seconds for ever.
                if loop.time() < self._next_poll:
                    await asyncio.sleep(self._next_poll - loop.time())
                self._next_poll = loop.time() + INTERVAL
                await self._poll(api, sink)

    async def _poll(self, api: Archive, sink: Sink) -> None:
        """One round: every subreddit read from its cursor to the present, then
        the hidden posts that are due a second look.

        A subreddit whose read fails keeps its cursor, and the next round reads
        that stretch again; the claim ledger keeps what is read twice from
        being delivered twice. The one loss is a cursor older than
        REDDIT_MAX_AGE: the admins hear of it, with the times.
        """
        # Read at every round, so /add and /remove take effect at the next one
        # without a restart and without a request of their own.
        subs = reddit_store.subreddits()
        if not subs:
            return
        now = time.time()
        self._polled = True
        store.bump_platform(NAME, "poll")
        tally: Counter[str] = Counter()
        failed: dict[str, str] = {}
        sweep = now - self._swept >= SWEEP_EVERY
        done = False
        try:
            await self._round(api, sink, subs, now, sweep, tally, failed)
            done = True
        except Exception:
            # What the round wrote down as lost is told before the error goes
            # up; a round that is cancelled leaves it to the next one.
            await self._alert_lost()
            raise
        finally:
            # Whatever ended the round: what it read before a fatal still
            # counts, and a round that raised is a failed one.
            if failed or not done:
                tally["poll_fail"] += 1
            self._count(api, tally)
        if sweep and "*" not in failed:
            # Done for the hour whoever failed: those are in _deep_owed, and a
            # sweep started over for them made every round a sweep once the
            # archive turned away most of the long reads (2026-12-14).
            self._swept = now
        if failed and "*" not in failed:
            sample = "; ".join(f"r/{sub}: {why}" for sub, why in list(failed.items())[:5])
            log.warning("%d of %d subreddits not read this round, read again at the next:"
                        " %s%s", len(failed), len(subs), sample,
                        " …" if len(failed) > 5 else "")
        owed = len(self._deep_owed)
        log.info("%d new of %d fetched from %d subreddits%s%s%s%s",
                 tally["fresh"], tally["fetched"], 0 if "*" in failed else len(subs) - len(failed),
                 f" {registry.span(SWEEP_DEPTH)} back" if sweep else "",
                 f", {owed} owed a read {registry.span(SWEEP_DEPTH)} back" if owed else "",
                 f", {tally['removed']} hidden by Reddit" if tally["removed"] else "",
                 f", {tally['approved']} approved late" if tally["approved"] else "")
        if tally["late"]:
            log.warning("%d posts the archive had only after their subreddit was read past"
                        " them, read now", tally["late"])
        if tally["foreign"]:
            log.warning("%d posts the archive gave for the wrong subreddit, not read",
                        tally["foreign"])
        if not failed:
            # Every subreddit read through to the present: the only thing
            # "reddit is alive" can mean here, since a quiet subreddit answers
            # with the same empty list as a busy one.
            registry.beat(NAME)
        await self._alert_lost()
        await self._mind(subs, time.time())
        self._check_missing(subs, now)

    async def _round(self, api: Archive, sink: Sink, subs: dict[str, int], now: float,
                     sweep: bool, tally: Counter, failed: dict[str, str]) -> None:
        try:
            frontier = await api.newest()
        except ArchiveFatal:
            # The question every round starts with refused as asked: the API
            # changed. The supervisor logs it whole and backs off.
            raise
        except ArchiveError as exc:
            log.warning("the archive would not say how far it has read Reddit; the"
                        " next round asks again: %s", exc)
            frontier = None
        else:
            if frontier is None:
                log.warning("the archive answered with no newest post: nothing to read"
                            " up to, the next round asks again")
        if frontier is None:
            failed["*"] = "no frontier"
        else:
            self._frontier, self._frontier_at = frontier, now
            if (lag := now - frontier) > FRONTIER_LAG:
                log.warning("the archive's newest post is %s old: it is behind Reddit,"
                            " and no subreddit is read past it", registry.span(lag))
            await self._read_all(api, sink, subs, frontier, now, sweep, tally, failed)
        await self._recheck(api, sink, now, tally)

    async def _read_all(self, api: Archive, sink: Sink, subs: dict[str, int], frontier: int,
                        now: float, sweep: bool, tally: Counter, failed: dict[str, str]) -> None:
        cursors = reddit_store.cursors()
        self._deep_owed &= subs.keys()
        # The Atom reader's mark: what was written since went unread when the
        # feed went away, and a subreddit with no cursor yet starts there.
        legacy = reddit_store.covered()

        async def one(sub: str, added: int) -> None:
            cursor = cursors.get(sub)
            back = cursor is not None and cursor > now + CLOCK_SLACK
            if back:
                # Written by a clock that was ahead: nothing it says can be
                # trusted, so all of what is still new is read once more.
                log.warning("r/%s is read up to %s ahead of the clock; reading it again",
                            sub, registry.span(cursor - now))
                start = added
            elif cursor is not None:
                start = cursor
            elif legacy is not None:
                start = max(legacy, added)
            else:
                start = added
            deep = sweep or sub in self._deep_owed
            if deep:
                self._deep_owed.add(sub)
            try:
                try:
                    moved = await self._read(api, sink, sub, added, start,
                                             SWEEP_DEPTH if deep else LOOKBACK, frontier, now,
                                             tally)
                except ArchiveError as exc:
                    if not deep or exc.kind != "busy":
                        raise
                    # Turned away for the long read: the usual one now, so the
                    # subreddit is not left unread for it, and the long one
                    # stays owed.
                    deep = False
                    moved = await self._read(api, sink, sub, added, start, LOOKBACK, frontier,
                                             now, tally)
            except ArchiveFatal as exc:
                failed[sub] = str(exc)
                log.error("the archive refused r/%s: %s", sub, exc)
                return
            except ArchiveError as exc:
                failed[sub] = f"{exc.kind}: {str(exc)[:120]}"
                return
            if moved is None:
                failed[sub] = "no way past a full page"
                return
            if deep:
                self._deep_owed.discard(sub)
            owed, until = max(start, added), int(now - MAX_AGE)
            if back or owed >= until:
                reddit_store.move(sub, moved, back=back)
                return
            # Read past a stretch nobody will read now: kept with the cursor in
            # one transaction, counted and logged before anything else can
            # happen, and alerted at the end of the round — or of the next.
            reddit_store.move(sub, moved, lost=(owed, until))
            store.bump_platform(NAME, "gap")
            log.error("r/%s: posts written %s to %s are older than REDDIT_MAX_AGE now and"
                      " not read", sub, _when(owed), _when(until))

        # One task per subreddit; the client keeps PARALLEL of them talking to
        # the archive at a time. A bug in one is everybody's: the group cancels
        # the rest and the supervisor restarts the source, logged whole.
        async with asyncio.TaskGroup() as group:
            for sub, added in subs.items():
                group.create_task(one(sub, added))

    async def _read(self, api: Archive, sink: Sink, sub: str, added: int, start: int,
                    depth: int, frontier: int, now: float, tally: Counter) -> int | None:
        """Read one subreddit from `depth` before `start` — LOOKBACK, or
        SWEEP_DEPTH once an hour — oldest first; where its cursor goes now, or
        None for nowhere.

        To the archive's end of it, the cursor is the round's start, or the
        archive's newest post if that is older: what it has not read yet is
        read next round. Cut short at PAGES, it is the newest post read, and
        the next round goes on from there.
        """
        floor = max(added, int(now - MAX_AGE))
        # `after` is exclusive in the archive: a second early, so a post written
        # in the second the subreddit was added is read too.
        after = max(start - depth, floor - 1)
        read: set[str] = set()
        newest: int | None = None
        for _ in range(PAGES):
            rows = await api.posts(sub, after)
            tally["fetched"] += len(rows)
            new = [item for item in rows if item.get("id") not in read]
            for item in new:
                read.add(item.get("id"))
                await self._take(sink, item, sub, floor, start, tally)
            dated = [item["created_utc"] for item in rows if item.get("created_utc")]
            if dated:
                newest = max(newest or 0, *dated)
            if len(rows) < MAX_LIMIT:
                return int(min(now, frontier))
            if not new or not dated or max(dated) - 1 <= after:
                # A full page and nothing past it: more posts in one second than
                # a page holds, or an archive answering the same page whatever
                # it is asked. As far as it got; the next round asks again.
                log.warning("r/%s: a full page with no way past it after %s", sub, after)
                return newest
            # The second of the last post again: the ones that share it and did
            # not fit are on the next page. The ledger drops the repeats.
            after = max(dated) - 1
        return newest

    async def _take(self, sink: Sink, item: dict, sub: str, floor: int, start: int,
                    tally: Counter) -> None:
        try:
            post = normalize(item, sub)
        except Exception:
            log.exception("could not read a post of r/%s, skipped", sub)
            return
        if post is None:
            return
        if post.source != f"{NAME}:{sub}":
            # Asked for one subreddit and given another's post: not read, and
            # not filed under a feed it does not belong to.
            tally["foreign"] += 1
            return
        created = post.created_at
        if created:
            self._latest[sub] = max(self._latest.get(sub, 0), created)
            if created < floor:
                return
        if why := item.get("removed"):
            # Hidden by Reddit: nobody can answer it, and its body is gone.
            # Journalled and counted once, and looked up again later when a
            # moderator may still approve it.
            # Due whether or not RECHECK is on now, so turning it on later
            # finds them; with it off they are never looked up.
            again = created + RECHECK_AFTER if created and why not in FINAL else None
            if reddit_store.hold(post.external_id, sub, created, why, again):
                tally["removed"] += 1
                pipeline.skipped(post, "removed", why)
            return
        if await sink(post):
            tally["fresh"] += 1
            if created and created < start:
                tally["late"] += 1

    async def _recheck(self, api: Archive, sink: Sink, now: float, tally: Counter) -> None:
        """Look the hidden posts that are due up again, and hand over the ones
        Reddit shows now: approved by a moderator after the archive first read
        them. A lookup that fails is made again next round."""
        reddit_store.forget(int(now - MAX_AGE))
        if not RECHECK:
            return
        for _ in range(RECHECK_BATCHES):
            due = reddit_store.due(int(now), MAX_IDS)
            if not due:
                return
            # One id the archive cannot read is a 400 for the whole lookup, and
            # the same batch would be due again every round.
            for held in due:
                if not _BASE36.match(held["id"]):
                    log.warning("hidden post %r of r/%s has no id the archive reads; not"
                                " looked up again", held["id"], held["name"])
                    reddit_store.later(held["id"], None)
            due = [held for held in due if _BASE36.match(held["id"])]
            if not due:
                continue
            try:
                rows = await api.by_ids(held["id"] for held in due)
            except ArchiveFatal as exc:
                # Refused as asked: asking again changes nothing. They stay
                # journalled as hidden; a late approval among them is not read.
                log.error("the archive refused to look %d hidden posts up again; they are"
                          " not looked up any more: %s", len(due), exc)
                for held in due:
                    reddit_store.later(held["id"], None)
                continue
            except ArchiveError as exc:
                log.warning("could not look hidden posts up again; the next round tries: %s",
                            exc)
                return
            found = {item["id"]: item for item in rows}
            # Asked after the lookup: /remove may have come in the meantime.
            subs = reddit_store.subreddits()
            for held in due:
                item, sub, created = found.get(held["id"]), held["name"], held["created"]
                if sub not in subs:
                    reddit_store.later(held["id"], None)
                    continue
                if item is not None and item.get("removed") and item.get("reread"):
                    # Read a second time and hidden still: the archive will not
                    # read it again, so nothing later would show an approval.
                    reddit_store.later(held["id"], None)
                    continue
                if item is None or item.get("removed"):
                    # Not read again yet, or not in the archive at all. Again
                    # while it is young enough to be read as new when it shows.
                    again = int(now + RECHECK_EVERY)
                    reddit_store.later(held["id"],
                                       again if again + INTERVAL < created + MAX_AGE else None)
                    continue
                try:
                    post = normalize(item, sub)
                except Exception:
                    # One post nobody can read must not stop every round here.
                    log.exception("could not read hidden post %s of r/%s again, dropped",
                                  held["id"], sub)
                    post = None
                if (post is not None and post.source == f"{NAME}:{sub}"
                        and post.created_at >= max(subs[sub], now - MAX_AGE)
                        and await sink(post)):
                    tally["approved"] += 1
                # After the sink: a post it never took is looked up again.
                reddit_store.later(held["id"], None)

    async def _mind(self, subs: dict[str, int], now: float) -> None:
        """Tell the admins of each subreddit that goes unread for STALE_AFTER,
        once, while there is still time to read what it missed; once more of one
        still unread when what it missed starts to grow too old to read; and
        when every one of them is read again."""
        behind = {sub: at for sub, at in self._behind(subs).items() if now - at > STALE_AFTER}
        if not behind:
            if self._stale:
                self._stale, self._overdue = set(), set()
                await self._owed.tell("✅ <b>Reddit снова дочитан</b> до этой минуты."
                                      " Если что-то потеряно, об этом было отдельное сообщение.")
            return
        new = sorted(set(behind) - self._stale)
        overdue = sorted(sub for sub, at in behind.items()
                         if at < now - MAX_AGE and sub not in self._overdue)
        # One that is read again drops out, and is named again if it falls
        # behind again.
        self._stale = set(behind)
        self._overdue = (self._overdue & self._stale) | set(overdue)
        if new:
            oldest = min(behind[sub] for sub in new)
            log.error("%d subreddits not read for %s (since %s): %s", len(new),
                      registry.span(now - oldest), _when(oldest), ", ".join(new))
            why = ""
            if (lag := self._lag()) is not None and lag > FRONTIER_LAG:
                why = (f" Архив Arctic Shift сам отстаёт: его последний пост написан"
                       f" {registry.span(lag)} назад.")
            more = len(behind) - len(new)
            await self._owed.tell(
                "⚠️ <b>Reddit не дочитывается</b>\n"
                f"Сабреддитов, прочитанных только до {_when(oldest)}"
                f" ({registry.span(now - oldest)} назад): {len(new)} из {len(subs)} -"
                f" {_names(new)}.{why}"
                + (f" И ещё {more} - из прошлого сообщения." if more else "")
                + f" Пропущенное дочитается, если чтение наладится до {_when(oldest + MAX_AGE)}:"
                f" старше REDDIT_MAX_AGE ({registry.span(MAX_AGE)}) посты как новые не читаются."
                "\n\nПодробности: /status"
            )
        if overdue:
            since = min(behind[sub] for sub in overdue)
            log.error("%d subreddits unread for longer than REDDIT_MAX_AGE, posts are being"
                      " lost: %s", len(overdue), ", ".join(overdue))
            await self._owed.tell(
                "🚨 <b>Reddit: посты теряются</b>\n"
                f"Не читаются дольше REDDIT_MAX_AGE ({registry.span(MAX_AGE)}):"
                f" {_names(overdue)}. Посты, написанные там с {_when(since)}, уже не прочитать"
                " как новые, и с каждой минутой их больше. Точные часы придут отдельным"
                " сообщением, когда чтение наладится."
            )

    async def _alert_lost(self) -> None:
        """What rounds could not read any more, with the times, so it can be read
        by hand. Every time: a loss is never one too many to hear about. Kept in
        the store until an admin got it, so what a round that crashed lost, or
        one whose alert reached nobody — Telegram down — is told by a later
        round, after a restart too. Every round brings what is owed along."""
        rows = [row for row in reddit_store.losses() if row["rowid"] not in self._handed]
        if rows:
            lines = [f"r/{row['name']}: с {_when(row['since'])} по {_when(row['until'])}"
                     for row in rows[:10]]
            if len(rows) > 10:
                lines.append(f"…и ещё {len(rows) - 10}")
            self._handed.update(row["rowid"] for row in rows)
            told = await self._owed.tell(
                f"🚨 <b>Reddit: часть постов потеряна</b>\n{self._lost_text()}\n"
                + "\n".join(lines)
            )
        else:
            told = await self._owed.tell()
        if told and self._handed:
            reddit_store.told(sorted(self._handed))
            self._handed.clear()

    def _lost_text(self) -> str:
        return (f"Эти сабреддиты не читались дольше REDDIT_MAX_AGE ({registry.span(MAX_AGE)}),"
                " и посты, написанные тогда, уже не читаются как новые:")

    def _check_missing(self, subs: dict[str, int], now: float) -> None:
        """Name, once and a day after the start, every subreddit that has been on
        the list all that time and that nothing read came from."""
        if self._checked or now - self._since < MISSING_AFTER:
            return
        self._checked = True
        missing = sorted(sub for sub, added in subs.items()
                         if sub not in self._latest and now - added >= MISSING_AFTER)
        if missing:
            log.warning("not one post from r/%s in a day of reading — a private or banned"
                        " subreddit looks exactly like a quiet one from here",
                        ", r/".join(missing))


def _names(subs: list[str]) -> str:
    names = ", ".join(f"r/{sub}" for sub in subs[:10])
    return names + (f" и ещё {len(subs) - 10}" if len(subs) > 10 else "")


def _when(at: float) -> str:
    return datetime.fromtimestamp(at, tz()).strftime("%d.%m %H:%M")


def build() -> RedditSource:
    reddit_store.install()
    if PROVIDER == "arctic":
        return RedditSource()
    if PROVIDER == "monid":
        # Imported here: it is built on this module.
        from .poller import ListingSource

        return ListingSource()
    raise SystemExit(f"REDDIT_PROVIDER={PROVIDER!r}: there is `monid` and `arctic`")
