"""Reddit's subreddits by their newest page, through a provider that is paid by
the call (provider.py; Monid's is monid.py).

The reader beside it, adapter.RedditSource, asks an archive for everything
written since a moment. A listing cannot be asked that: it gives the newest
two dozen posts and the page after them. So what is new is told by id and
nothing else — a post is new when no page showed it before — and a read goes
down the listing until it meets a post it knows.

Every call costs the same whether anything is new or not, and takes one
subreddit, so how often each is read is the whole price. The subreddits that
bring orders are read every twenty minutes, the rest every two hours or six,
ranked again each day (TIERS), and a day's spending has a ceiling
(DAILY_BUDGET_USD).

What the bot sees of it — the list, /add and /remove, the counters — is
RedditSource's, which is why this is one.
"""

import asyncio
import html
import logging
import math
import os
import random
import re
import sqlite3
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from typing import NamedTuple

from ...core import pipeline, registry, store
from ...core.models import Post
from ...core.registry import Sink
from . import monid
from . import store as reddit_store
from .adapter import (
    _VALID_NAME,
    DORMANT,
    FINAL,
    MAX_AGE,
    MAX_SUBS,
    NAME,
    RECHECK_AFTER,
    RedditSource,
    _names,
    _subreddit_name,
    _when,
    normalize,
)
from .provider import NotFound, Page, Provider, ProviderError, Stopped

log = logging.getLogger(__name__)

# --- settings ----------------------------------------------------------------
# Subreddits read at the fastest pace whatever they brought so far, and the
# only ones still read once the day's budget is spent.
PRIORITY = tuple(dict.fromkeys(
    _subreddit_name(ref) for ref in re.split(r"[\s,]+", os.environ.get("REDDIT_PRIORITY", ""))
    if ref))
# Dollars a day. At the whole of it only the priority subreddits are read, at
# STOP_AT of it nothing is until the next day.
try:
    BUDGET = float(os.environ.get("DAILY_BUDGET_USD", "").strip() or "2")
except ValueError:
    # Refused by validate(), which names the setting; a ValueError would not.
    BUDGET = math.nan
STOP_AT = 1.2


class Tier(NamedTuple):
    #: How many subreddits, the best first; None for all the rest.
    size: int | None
    #: Seconds between two reads of each.
    every: float


# How often a subreddit is read, by how many useful posts it brought in
# RANK_DAYS. Two hundred and fifty of them come to 3000 calls a day, $0.90:
# what reading every one of them every two hours costs, with the ones that
# matter six times sooner. Half these intervals are twice the price.
TIERS = (Tier(20, 1200.0), Tier(80, 2 * 3600.0), Tier(None, 6 * 3600.0))
RANK_DAYS = 30
# A busy subreddit is read before SPANS pages of new posts have piled up,
# whatever its tier: a read gives up after PAGES, and what is below is lost.
# Never faster than the fastest tier. By its busiest hour of about the last
# BUSY_FOR seconds, not by the last read: after a quiet night the next one would
# be due when half the day's posts are already below the third page.
SPANS = 1.5
BUSY_FOR = 86400.0
PAGES = 3
# Each interval is this much longer or shorter, by chance, so that the calls
# spread over it instead of coming in a burst; a first read, or one that is
# late by half an interval, starts anywhere in it.
JITTER = 0.1

PARALLEL = monid.PARALLEL
# How often a reader with nothing due looks again.
TICK = 5.0
# How often the numbers behind the alerts are looked at.
LOOK_EVERY = 60.0
# A read that failed is made again after this, twice as long each time in a
# row, and never later than the subreddit's own interval.
RETRY_AFTER = 120.0
# This many failures in a row, over all subreddits, are the provider's: after
# them everything waits a minute, twice as long each time, instead of every
# subreddit knocking by itself.
STREAK = 10
HOLD = (60.0, 900.0)
# A stop that may pass by itself: Monid's catalogue lost the endpoint on
# 2026-12-29 and had it back within hours. One read this often asks whether it
# is there again, and Monid refuses such a call before it costs anything.
PASSING = frozenset({"retired", "price"})
RECHECK = 900.0
# "No such subreddit" this many times in a row, and it is not read any more.
# Counted only while no more subreddits were missing than found over PROOF
# seconds: a provider that finds little or nothing has not lost them all. A page
# further down that is not there is asked for as many times before it is
# believed. PROOF is longer than the fastest interval, or on a short list no
# other subreddit would have been read within it.
MISSES = 3
PROOF = 1.5 * TIERS[0].every
# How long a post is remembered by its id after a page last showed it: as long
# as the core remembers it was handed over.
SEEN_FOR = store.CLAIM_KEEP

# --- alerts ------------------------------------------------------------------
LOW_BALANCE = 3.0
BALANCE_EVERY = 1800.0
# The share of requests that failed over ERROR_WINDOW, and how many there have
# to be for a share to mean anything.
ERROR_SHARE = 0.1
ERROR_WINDOW = 900.0
ERROR_LEAST = 10
# No new post anywhere for this long, while the reads that went through should
# have found EXPECTED of them by how often each subreddit is written in: a
# source that shows an old listing, which is what Arctic Shift did from
# 2026-12-17, with every request answered. Two hundred subreddits come to that
# many within the half hour, five quiet ones in hours; at night they are written
# in several times less, hence so many. No subreddit counts for more than
# EXPECTED_EACH: one that had a burst and fell quiet is no sign. And whatever is
# expected, SILENCE_MOST with nothing new is told.
SILENCE = 1800.0
EXPECTED = 20.0
EXPECTED_EACH = 10.0
SILENCE_MOST = 3 * 86400.0
# How long a subreddit may go unread before the admins hear of it: this, or
# three of its intervals, and LATE_FOR more. Moved to a faster tier, or free to
# be read again at midnight, it is late by its interval and read within minutes.
STALE_AFTER = 3600.0
LATE_FOR = 900.0
# How long after one alert of unread subreddits the ones that joined them are
# told of: each tier comes late at an hour of its own.
STALE_AGAIN = 3 * 3600.0
# How long the first reads of a list may take before what they left unread is
# told all the same: one message for the whole list, not one for each.
FIRST_READS = 900.0
# An alert whose reason comes and goes is not repeated sooner than this, and
# one whose reason stays is repeated this often.
QUIET = 3600.0
REMIND = 86400.0

# The platform's counter of what the calls cost, in millionths of a dollar:
# the counters are whole numbers, and a call is $0.0003.
SPENT = "usd_micro"

_WHY = {
    "balance": "на балансе Monid кончились деньги. Пополни его в кабинете Monid.",
    "key": ("Monid не принимает ключ. Проверь MONID_API_KEY и его права: runs:create"
            " и runs:get. После правки .env перезапусти бота."),
    "blocked": "вызов не пустил лимит рабочего пространства Monid.",
    "price": (f"ни одного маршрута не осталось: вызов дороже ${monid.MAX_COST} или маршрут"
              " убран. Сам я этот лимит не поднимаю."),
    "retired": "Monid убрал эндпоинт, через который читался Reddit.",
}


class ListingSource(RedditSource):
    """Reddit by its subreddits' newest pages. One worker per call allowed at
    once, each taking the subreddit that is due the most, and a watcher that
    tells the admins what goes wrong."""

    def __init__(self, provider: Callable[[], Provider] = monid.Monid) -> None:
        super().__init__()
        self._provider = provider
        self._reader: Provider | None = None
        # Subreddits being read right now.
        self._busy: set[str] = set()
        # {subreddit: its tier}, and the day and list it was worked out for.
        self._ranks: dict[str, int] = {}
        self._ranked_for: tuple | None = None
        # Why nothing is read until somebody does something: the provider's
        # refusal. Until /off and /on, or a restart; one that may pass
        # (PASSING), until a read made at `_recheck` goes through.
        self._halted: Stopped | None = None
        self._recheck = math.inf
        # Failures in a row: of each subreddit, and of all of them together
        # with until when they make everybody wait.
        self._fails: Counter[str] = Counter()
        self._streak = 0
        self._hold = 0.0
        self._holds = 0
        # {subreddit: (when it last answered, whether it was found)}.
        self._answers: dict[str, tuple[float, bool]] = {}
        # When this run began: what went unread before it is not its doing.
        self._began = time.time()
        # What the alerts are worked out from: (when, requests, failures), when
        # a post nobody had seen last came, and since when each subreddit is
        # late. Then the late ones already told of, and when.
        self._calls: deque[tuple[float, int, int]] = deque()
        self._new_at = time.time()
        self._late: dict[str, float] = {}
        self._late_told: set[str] = set()
        self._late_at = -math.inf
        self._money: tuple[float, float] | None = None
        self._money_next = 0.0
        self._money_since = time.time()
        self._pruned = 0.0
        # Alerts by what they are about: (when last told, whether it still
        # holds); and the budget's, by the day and how far it went.
        self._told: dict[str, tuple[float, bool]] = {}
        self._budget_told: tuple[str, int] = ("", 0)

    def validate(self) -> None:
        if not monid.KEY:
            raise SystemExit(
                "SOURCES includes reddit, which is read through Monid: set MONID_API_KEY"
                " (https://app.monid.ai/access/api-keys, scopes runs:create, runs:get and"
                " wallet:read), or REDDIT_PROVIDER=arctic for the old reader")
        if not (math.isfinite(BUDGET) and BUDGET > 0):
            raise SystemExit("DAILY_BUDGET_USD has to be a number of dollars above zero")
        if MAX_AGE >= store.CLAIM_KEEP:
            raise SystemExit(
                f"REDDIT_MAX_AGE={MAX_AGE} has to be shorter than the"
                f" {store.CLAIM_KEEP // 86400}-day claim retention — past that an old"
                " post is read as new again")
        # A subreddit of the last tier is told about after three intervals,
        # and that has to come while what it missed can still be read.
        if MAX_AGE < (least := 4 * TIERS[-1].every):
            raise SystemExit(
                f"REDDIT_MAX_AGE={MAX_AGE} has to be at least {least:.0f}: the quietest"
                f" subreddits are read every {registry.span(TIERS[-1].every)}")
        if bad := [name for name in PRIORITY if not _VALID_NAME.match(name)]:
            log.warning("REDDIT_PRIORITY: no such subreddit names, ignored: %s", ", ".join(bad))

    # --- how often ------------------------------------------------------------

    def _tiers(self, subs: Iterable[str]) -> dict[str, int]:
        """{subreddit: its tier}, worked out once a day and when the list
        changes: the priority ones first, then by the useful posts they brought
        in RANK_DAYS — orders and vacancies, then the doubtful ones, then
        whether anything is written there at all. The ones not read any more
        come last: they hold no place of the fast ones."""
        subs = tuple(subs)
        off = frozenset(sub for sub, row in reddit_store.polls().items() if row["off_at"])
        if self._ranked_for == (store.day(), subs, off):
            return self._ranks
        stats = store.stats_between(store.day(-RANK_DAYS), store.day())

        def rank(sub: str) -> tuple:
            n = stats.get(f"{NAME}:{sub}", {})
            return (sub in off, sub not in PRIORITY, -n.get("orders", 0) - n.get("vacancies", 0),
                    -n.get("maybe", 0), -n.get("seen", 0), sub)

        order = sorted(subs, key=rank)
        ranks: dict[str, int] = {}
        start = 0
        for tier, (size, _) in enumerate(TIERS):
            if tier == 0:
                # Every priority subreddit is in the fastest tier, however
                # many there are.
                size = max(size or 0, sum(sub in PRIORITY and sub not in off for sub in subs))
            end = len(order) if size is None else start + size
            ranks.update(dict.fromkeys(order[start:end], tier))
            start = end
        self._ranks, self._ranked_for = ranks, (store.day(), subs, off)
        log.info("%d subreddits: %s; about $%.2f a day of $%.2f", len(subs), ", ".join(
            f"{n} every {registry.span(every)}" for every, n in self._paces().items()),
            self._projection(), BUDGET)
        return ranks

    @staticmethod
    def _pace(tier: int, span: float | None) -> float:
        """Seconds between two reads of a subreddit whose page covers `span`."""
        every = TIERS[tier].every
        return min(every, max(TIERS[0].every, SPANS * span)) if span else every

    def _every(self, sub: str, span: float | None) -> float:
        ranks = self._tiers(reddit_store.subreddits())
        return self._pace(ranks.get(sub, len(TIERS) - 1), span)

    def _active(self) -> dict[str, float]:
        """{subreddit: seconds between two reads}, of the ones that are read."""
        subs, polls = reddit_store.subreddits(), reddit_store.polls()
        ranks = self._tiers(subs)
        return {sub: self._pace(ranks[sub], polls[sub]["busiest"] if sub in polls else None)
                for sub in subs if sub not in polls or not polls[sub]["off_at"]}

    def _paces(self) -> dict[float, int]:
        """{interval: how many subreddits are read at it}, the fastest first."""
        return dict(sorted(Counter(self._active().values()).items()))

    def _projection(self) -> float:
        """Dollars a day at the present paces: a call a read, and one more for
        every page of new posts that piles up in between."""
        polls = reddit_store.polls()
        total = 0.0
        for sub, every in self._active().items():
            span = polls[sub]["span"] if sub in polls else None
            pages = min(PAGES, 1 + int(every / span)) if span else 1
            total += 86400 / every * pages
        return total * monid.PRICE

    def _due(self, sub: str, now: float, span: float | None, spread: bool = False) -> int:
        """When a subreddit read at `now` is read again. `spread`: anywhere in
        its interval, for the first read and one that came late — two hundred
        subreddits read in one burst would go on being due in one."""
        every = self._every(sub, span)
        return int(now + every * (random.uniform(0.2, 1.0) if spread
                                  else random.uniform(1 - JITTER, 1 + JITTER)))

    # --- money ----------------------------------------------------------------

    @staticmethod
    def _spent() -> float:
        today = store.day()
        return store.platform_stats(today, today).get(NAME, {}).get(SPENT, 0) / 1e6

    def _level(self) -> int:
        """0 while there is budget, 1 for the priority subreddits only, 2 for
        nothing more today."""
        spent = self._spent()
        return 2 if spent >= STOP_AT * BUDGET else 1 if spent >= BUDGET else 0

    @staticmethod
    def _spared(sub: str, ranks: dict[str, int]) -> bool:
        """Whether a subreddit is read past the budget: REDDIT_PRIORITY's, or
        with none of those on the list, the fastest tier."""
        if any(name in ranks for name in PRIORITY):
            return sub in PRIORITY
        return ranks.get(sub) == 0

    def _count(self, api: Provider, tally: Counter | None = None) -> None:
        if api.requests or api.errors:
            self._calls.append((time.time(), api.requests, sum(api.errors.values())))
        if micro := round(api.spent * 1e6):
            store.bump_platform(NAME, SPENT, micro)
        api.spent = 0.0
        super()._count(api, tally)

    # --- what the bot shows -----------------------------------------------------

    def describe(self) -> list[str]:
        now = time.time()
        polls = reddit_store.polls()
        active = self._active()
        lines = []
        for sub, added_at in reddit_store.subreddits().items():
            row = polls.get(sub)
            if row and row["off_at"]:
                lines.append(f"r/{sub} · ⏸ отключён {_day(row['off_at'])}: такого сабреддита"
                             f" не находится · вернуть: /add r/{sub}")
                continue
            if row and row["last_created"]:
                last = f"последний пост {registry.span(now - row['last_created'])} назад"
            elif row and row["polled_at"]:
                last = "постов пока нет"
            else:
                last = "ещё не опрашивался"
            lines.append(f"r/{sub} · {last} · раз в {registry.span(active[sub])}"
                         f" · добавлен {_day(added_at)}")
        return lines

    def legend(self) -> list[str]:
        paces = ", ".join(
            f"{'остальные' if tier.size is None else tier.size} раз в {registry.span(tier.every)}"
            for tier in TIERS)
        lines = [f"Через Monid, каждый опрос платный: {paces}. Кто чаще, решают заказы за"
                 f" {RANK_DAYS} дней, пересчёт раз в сутки. Добавить - /add r/имя,"
                 " убрать - /remove r/имя"]
        subs = reddit_store.subreddits()
        if listed := [sub for sub in PRIORITY if sub in subs]:
            lines.append("Всегда в числе частых (REDDIT_PRIORITY): " + _names(listed))
        if absent := [sub for sub in PRIORITY if sub not in subs]:
            lines.append("В REDDIT_PRIORITY, но не в списке, поэтому не читаются: "
                         + _names(absent))
        return lines

    def vitals(self) -> list[str]:
        """Under reddit's line in /status: what is wrong first, a line each and
        marked at its start; then the paces, how late the posts come, and what
        today cost."""
        now = time.time()
        subs, polls = reddit_store.subreddits(), reddit_store.polls()
        warnings = []
        if self._halted is not None:
            warnings.append(f"🚨 чтение остановлено: {_why(self._halted)}")
        elif (level := self._level()) and subs:
            warnings.append("⚠️ дневной бюджет исчерпан: " + (
                "до завтра ничего не читается" if level > 1 else
                "до завтра читаются только приоритетные"))
        if not subs:
            return [*warnings, f"сабреддитов 0 (лимит {MAX_SUBS}) - добавь: /add r/имя"]
        paces = self._paces()
        head = f"сабреддитов {len(subs)} (лимит {MAX_SUBS})"
        off = sum(1 for sub in subs if sub in polls and polls[sub]["off_at"])
        if waiting := sum(1 for sub in subs if sub not in polls or not (
                polls[sub]["polled_at"] or polls[sub]["off_at"])):
            head += f" · ждут первого чтения: {waiting}"
        if off:
            head += f" · отключено: {off}"
        lines = [head, "опрос: " + ", ".join(
            f"{n} раз в {registry.span(every)}" for every, n in paces.items())] if paces else [head]
        if stale := self._late_long(now):
            warnings.append(f"⚠️ давно не читались: {_names(sorted(stale))}")
        if lags := reddit_store.lags(int(now - 86400)):
            lines.append(f"от поста до бота за сутки: p50 {registry.span(_quantile(lags, 0.5))}"
                         f" · p95 {registry.span(_quantile(lags, 0.95))}"
                         f" · постов {len(lags)}")
        today = store.day()
        ops = store.platform_stats(today, today).get(NAME, {})
        errors = " · ".join(f"{kind[4:]}×{n}" for kind, n in sorted(ops.items())
                            if kind.startswith("err:"))
        if ops.get("gap"):
            warnings.append(f"⚠️ посты терялись, раз за сегодня: {ops['gap']}")
        if ops.get("poll_fail") or errors:
            warnings.append(f"⚠️ неудачных опросов: {ops.get('poll_fail', 0)}"
                            + (f" ({html.escape(errors)})" if errors else ""))
        lines.append(f"сегодня: опросов {ops.get('poll', 0)} · вызовов {ops.get('requests', 0)}"
                     f" · новых постов {ops.get('fresh', 0)}")
        money = (f"потрачено сегодня ${ops.get(SPENT, 0) / 1e6:.2f} из ${BUDGET:.2f}"
                 f" · по плану ${self._projection():.2f} в день")
        if self._money:
            value, at = self._money
            money += f" · баланс Monid ${value:.2f} ({registry.span(now - at)} назад)"
        return [*warnings, *lines, money]

    # --- source management, called from bot commands ------------------------------

    async def add(self, ref: str) -> str:
        sub = _subreddit_name(ref)
        if not _VALID_NAME.match(sub):
            return (f"«{html.escape(ref)}» - не имя сабреддита. "
                    "Латиница, цифры и _, например: /add r/forhire")
        row = reddit_store.polls().get(sub)
        # One given up on as gone is asked for again; it holds its place on
        # the list already.
        back = sub in reddit_store.subreddits() and row is not None and bool(row["off_at"])
        if not back:
            if sub in reddit_store.subreddits():
                return f"r/{sub} уже в списке."
            if full := self._full():
                return full
        now = time.time()
        page = await self._first_page(sub)
        if isinstance(page, str):
            return page
        # Checked again: the check took a request, and another /add may have
        # taken the last slot, or this very name, in the meantime.
        if not back:
            if full := self._full():
                return full
            if not reddit_store.add(sub, int(now)):
                return f"r/{sub} уже в списке."
        # The page just read is its first read: what is on it was there before
        # anybody asked, and nothing written since is waited an interval for.
        self._begin(sub, page, now)
        log.info("subreddit %s: r/%s", "back" if back else "added", sub)
        every = self._every(sub, _span(page.rows, page.cursor))
        reply = (f"{'Снова читается' if back else 'Добавлен'} r/{sub}. Опрос раз в"
                 f" {registry.span(every)}; всё, что написано там до этой минуты,"
                 " пропускается.")
        if every > TIERS[0].every and sub not in PRIORITY:
            reply += (" Чаще будет, когда оттуда пойдут заказы, или сразу, если вписать"
                      " его в REDDIT_PRIORITY.")
        if not page.rows:
            return reply + "\nПостов там пока нет."
        newest = max(page.rows, key=lambda item: item["created_utc"])
        ago = time.time() - newest["created_utc"]
        reply += (f"\nПоследний пост там: «{html.escape(newest['title'][:120])}»,"
                  f" {registry.span(ago)} назад.")
        if ago > DORMANT:
            reply += "\n⚠️ Новых постов там давно нет."
        return reply

    def _full(self) -> str | None:
        if len(reddit_store.subreddits()) < MAX_SUBS:
            return None
        return (f"В списке уже {MAX_SUBS} сабреддитов - это потолок: каждый опрашивается"
                " отдельно, и каждый опрос платный. Сначала убери лишний: /remove r/имя.")

    async def _first_page(self, sub: str) -> Page | str:
        """The subreddit's newest page for /add, or why there is none: a Later
        when asking again may help."""
        name = html.escape(sub)
        if self._reader is not None and (wait := self._reader.owed()) > 0:
            return registry.Later(
                f"Не удалось проверить r/{name}: Monid просил подождать"
                f" {registry.span(wait)}. Не добавлен - попробуй позже.", wait)
        if self._level() > 1:
            return (f"r/{name} не добавлен: дневной бюджет исчерпан (DAILY_BUDGET_USD), а"
                    " проверка платная. Попробуй завтра или подними бюджет.")
        # A client of its own: /off may close the readers' in the middle.
        api = self._provider()
        try:
            async with api:
                return await api.fetch_new([sub])
        except NotFound:
            return (f"r/{name} не добавлен: такого сабреддита не находится. Его нет, или он"
                    " закрыт от посторонних.")
        except Stopped as exc:
            log.error("could not check r/%s: %s: %s", sub, exc.kind, exc)
            return f"r/{name} не добавлен: {_why(exc)}"
        except ProviderError as exc:
            log.warning("could not check r/%s: %s: %s", sub, exc.kind, exc)
            return registry.Later(
                f"Не удалось проверить r/{name}: Monid сейчас не отвечает"
                f" ({html.escape(exc.kind)}). Не добавлен - попробуй через пару минут.",
                exc.retry_after)
        finally:
            self._count(api)

    # --- reading ------------------------------------------------------------------

    async def run(self, sink: Sink) -> None:
        async with self._provider() as api:
            self._reader = api
            self._busy.clear()
            self._halted, self._recheck = None, math.inf
            self._streak, self._hold, self._holds = 0, 0.0, 0
            # Still refused, it is told at once: somebody just tried to mend it.
            self._told.pop("halted", None)
            self._began = self._new_at = time.time()
            self._calls.clear()
            self._answers.clear()
            # Nothing is late to a run that just began, and that is no news of
            # its being read again.
            self._late, self._late_told, self._late_at = {}, set(), -math.inf
            self._money_next, self._money_since = 0.0, self._began
            log.info("reading %d subreddits through Monid", len(reddit_store.subreddits()))
            try:
                async with asyncio.TaskGroup() as group:
                    for _ in range(PARALLEL):
                        group.create_task(self._work(api, sink))
                    group.create_task(self._watch(api))
            except ExceptionGroup as exc:
                # The supervisor shows the admins what it was, and "1
                # sub-exception" is not that.
                raise exc.exceptions[0] from exc
            finally:
                self._reader = None
                # A call cut off by /off is booked too.
                self._count(api)

    async def _work(self, api: Provider, sink: Sink) -> None:
        while True:
            sub = self._next(api)
            if sub is None:
                await asyncio.sleep(TICK)
                continue
            self._busy.add(sub)
            try:
                await self._visit(api, sink, sub)
            finally:
                self._busy.discard(sub)

    def _next(self, api: Provider) -> str | None:
        """The subreddit due the most, the fastest tier first, or None: nothing
        is due, or nothing may be read now."""
        now = time.time()
        if self._halted is not None and now < self._recheck:
            return None
        if now < self._hold or api.owed() > 0:
            return None
        # Read each time, so /add and /remove take effect at once.
        subs = reddit_store.subreddits()
        if not subs or (level := self._level()) > 1:
            return None
        ranks, polls = self._tiers(subs), reddit_store.polls()
        due = []
        for sub in subs.keys() - self._busy:
            row = polls.get(sub)
            if row and row["off_at"] or level and not self._spared(sub, ranks):
                continue
            at = row["next_at"] if row else 0
            # Due further ahead than its interval reaches: written by a clock
            # that was wrong, or before it was moved to a faster tier. The
            # tier's own interval, not the shorter one of a busy subreddit:
            # held to less than `_due` may give it, it would be due for ever.
            if at <= now or at > now + TIERS[ranks[sub]].every * (1 + JITTER) + 1:
                due.append((ranks[sub], at, sub))
        if not due:
            return None
        if self._halted is not None:
            # This one read finds out for all the workers.
            self._recheck = now + RECHECK
        return min(due)[2]

    async def _visit(self, api: Provider, sink: Sink, sub: str) -> None:
        """One read of one subreddit, and what came of it. Only a bug raises."""
        now = time.time()
        tally: Counter[str] = Counter(poll=1)
        try:
            await self._read_new(api, sink, sub, now, tally)
        except Stopped as exc:
            tally["poll_fail"] += 1
            await self._halt(exc)
        except NotFound as exc:
            await self._absent(api, sub, exc, now, tally)
        except ProviderError as exc:
            tally["poll_fail"] += 1
            self._failed(sub, exc, now)
        except Exception as exc:
            # A bug, for the supervisor. The subreddit is put off all the same:
            # left due, it would be the first one read by every restart, and
            # each time paid for.
            log.error("r/%s: its read broke: %s", sub, type(exc).__name__)
            self._fails[sub] += 1
            reddit_store.again(sub, int(now + self._retry_in(sub)))
            raise
        else:
            self._fails.pop(sub, None)
            self._streak = self._holds = 0
            self._answers[sub] = time.time(), True
            registry.beat(NAME)
            if self._halted is not None and self._halted.kind in PASSING:
                await self._resume()
        finally:
            self._count(api, tally)

    async def _read_new(self, api: Provider, sink: Sink, sub: str, now: float,
                        tally: Counter) -> None:
        """Down the listing from the top until a post that was seen before,
        PAGES at most; each post nobody saw goes to the sink.

        Written down only once the read is whole. A page that fails after the
        first would otherwise leave the first one's posts known, the next read
        would stop at them, and nobody would ask for what lies between. Read
        again, they are the claim ledger's to drop.
        """
        row = reddit_store.polls().get(sub)
        added = reddit_store.subreddits().get(sub)
        # Last read before it was added: taken off and put back by a version
        # that knew nothing of these reads. It begins again.
        if (row is None or row["polled_at"] is None
                or row["polled_at"] < (added or 0)):
            page = await api.fetch_new([sub])
            tally["fetched"] += len(page.rows)
            self._begin(sub, page, now)
            return
        # The cursor is later than this reader's own last read when the archive
        # was read in between, and what was read there is not lost.
        read_to = max(row["polled_at"], min(int(now), reddit_store.cursors().get(sub, 0)))
        # And how far this reader can vouch for: the newest post its last read
        # saw, not the time of it. A listing that lags shows later what was
        # written before, and a clock that was ahead says it was read later.
        saw_to = (read_to if read_to > row["polled_at"]
                  else min(read_to, row["last_created"] or read_to))
        too_old = int(now - MAX_AGE)
        seen: dict[str, int | None] = {}
        newest: int | None = None
        span, cursor = None, None
        reached = expired = False
        oldest = 0
        for number in range(PAGES):
            try:
                page = await api.fetch_new([sub], cursor)
            except NotFound:
                if number == 0:
                    raise
                page = Page([], None)
            if reddit_store.subreddits().get(sub) != added:
                # Taken off the list while the page was on its way, and what
                # was known of it with it: everything on it would look new.
                return
            tally["fetched"] += len(page.rows)
            if number and not page.rows:
                # The end of the list, or a source that missed the page this
                # once: the answer is the same. Asked for again with the next
                # read, and when it stays so, what is below is told as lost.
                if self._fails[sub] < MISSES - 1:
                    api.errors["missing"] += 1
                    raise ProviderError(f"page {number + 1} is not there", kind="missing")
                break
            # Pages overlap: a post written meanwhile pushes the last ones of
            # a page onto the next.
            rows = [item for item in page.rows if item["id"] and item["id"] not in seen]
            known = reddit_store.known([item["id"] for item in rows])
            oldest = page.rows[-1]["created_utc"] if page.rows else 0
            for item in reversed(rows):
                created = item["created_utc"]
                newest = max(newest or 0, created)
                if item["id"] in known:
                    seen[item["id"]] = None
                    # A pinned post stands at the top of every page, older than
                    # the last one there: knowing it says nothing.
                    reached = reached or created >= oldest
                    continue
                stale = _stale(created, row["since"] or 0, read_to, too_old)
                expired = expired or stale == "too_old"
                await self._offer(sink, item, sub, stale, seen, tally)
            if number == 0:
                span = _span(page.rows, page.cursor)
            cursor = page.cursor
            if reached or not cursor or not page.rows:
                reached = True
                break
        # What was written since the last read and never seen: below the last
        # page of a read that met nothing it knew, or too old by now.
        lost = None
        if not reached and oldest > saw_to:
            lost = (saw_to, max(oldest, too_old if expired else 0))
        elif expired and too_old > read_to:
            lost = (read_to, too_old)
        busiest = _busiest(span, row, now)
        late = now - row["next_at"] > self._every(sub, busiest) / 2
        if reddit_store.read(sub, at=int(now), posts=list(seen.items()), newest=newest,
                             span=span, busiest=busiest,
                             next_at=self._due(sub, now, busiest, spread=late),
                             lost=lost) and lost:
            store.bump_platform(NAME, "gap")
            log.error("r/%s: posts written %s to %s were not read: more of them than %d pages,"
                      " or older than REDDIT_MAX_AGE", sub, *map(_when, lost), PAGES)

    def _begin(self, sub: str, page: Page, now: float) -> None:
        """The first read of a subreddit: its page written down, and nothing
        of it handed over. One the reader before this one left behind has lost
        what was written since, and that is told."""
        added = reddit_store.subreddits().get(sub)
        if added is None:
            return
        rows = [item for item in page.rows if item["id"]]
        newest = max((item["created_utc"] for item in rows), default=None)
        span = _span(rows, page.cursor)
        read_to = self._behind({sub: added})[sub]
        lost = (read_to, int(now)) if newest and newest > read_to and read_to < now - 1 else None
        for item in rows:
            if item["created_utc"] > read_to and (post := _post(item, sub)):
                pipeline.skipped(post, "before_added")
        written = reddit_store.read(
            sub, at=int(now), next_at=self._due(sub, now, span, spread=True), newest=newest,
            span=span, busiest=span,
            posts=[(item["id"], None) for item in rows if not item["removed"]],
            # The whole of a short listing: nothing can slide into it.
            since=rows[-1]["created_utc"] if rows and page.cursor else 0, lost=lost)
        if written and lost:
            store.bump_platform(NAME, "gap")
            # The alert names ten subreddits of the list; the rest are here.
            log.error("r/%s: posts written %s to %s were not read: the reader before this one"
                      " left them", sub, _when(read_to), _when(now))
        log.info("r/%s: first read, %d posts there already", sub, len(rows))

    async def _offer(self, sink: Sink, item: dict, sub: str, stale: str | None,
                     seen: dict[str, int | None], tally: Counter) -> None:
        """One post no page showed before: to the sink, unless it is no news,
        for the reason in `stale`."""
        post = _post(item, sub)
        if post is None:
            seen[item["id"]] = None
            return
        if post.source != f"{NAME}:{sub}":
            # Asked for one subreddit and given another's post: not filed under
            # a feed it does not belong to.
            tally["foreign"] += 1
            return
        created = post.created_at
        if stale:
            # Before what Reddit hides: a hidden post is forgotten at this age,
            # and still on the page it would be counted hidden again and again.
            seen[item["id"]] = None
            tally["stale"] += 1
            pipeline.skipped(post, stale)
            return
        if why := item["removed"]:
            # Nobody can answer it now. Not written down as seen: one that is
            # shown again later is new then. The time of the second look is the
            # archive reader's, should it be switched back to.
            if reddit_store.hold(post.external_id, sub, created, why,
                                 created + RECHECK_AFTER if created and why not in FINAL
                                 else None):
                tally["removed"] += 1
                pipeline.skipped(post, "removed", why)
            return
        self._new_at = time.time()
        seen[item["id"]] = max(0, int(self._new_at - created)) if created else None
        if await sink(post):
            tally["fresh"] += 1

    # --- what goes wrong ------------------------------------------------------------

    def _retry_in(self, sub: str) -> float:
        """Seconds until a subreddit whose read failed is asked for again."""
        return min(self._every(sub, None), RETRY_AFTER * 2 ** min(self._fails[sub] - 1, 6))

    def _failed(self, sub: str, exc: ProviderError, now: float) -> None:
        """A read that failed: made again sooner than the interval, less and
        less so, and by nobody for a while once they all fail."""
        self._fails[sub] += 1
        wait = self._retry_in(sub)
        reddit_store.again(sub, int(now + wait))
        log.warning("r/%s not read, %s: %s; again in %s", sub, exc.kind, exc,
                    registry.span(wait))
        if exc.kind == "429":
            # The client holds everybody back by itself.
            return
        self._streak += 1
        if self._streak >= STREAK and time.time() >= self._hold:
            # The workers beside this one fail with it, and it is one failure:
            # only the first of them after a wait makes the next one longer.
            least, most = HOLD
            hold = min(most, least * 2 ** min(self._holds, 10))
            self._holds += 1
            self._hold = time.time() + hold
            log.error("%d reads failed in a row: nothing is asked for %s", self._streak,
                      registry.span(hold))

    def _finds_most(self, now: float) -> bool:
        """Whether the provider lately found at least as many subreddits as it
        did not: then one that is missing is the subreddit's own doing."""
        lately = [found for at, found in self._answers.values() if now - at < PROOF]
        return any(lately) and 2 * sum(lately) >= len(lately)

    async def _absent(self, api: Provider, sub: str, exc: NotFound, now: float,
                      tally: Counter) -> None:
        """The provider knows no such subreddit. Three times in a row, while it
        finds others, and it is not read any more."""
        self._answers[sub] = time.time(), False
        if not self._finds_most(now):
            # An answer, and still a failure: nothing else would say so.
            api.errors["missing"] += 1
            tally["poll_fail"] += 1
            self._failed(sub, exc, now)
            return
        log.warning("r/%s is not found", sub)
        if not reddit_store.missed(sub, self._due(sub, now, None), MISSES):
            return
        tally["off"] += 1
        log.error("r/%s not found %d times in a row: not read any more", sub, MISSES)
        await self._owed.tell(
            f"⏸ <b>Reddit: r/{sub} отключён</b>\n"
            f"Его не находится {MISSES} раза подряд: удалён, закрыт или забанен."
            f" Вернуть, если откроется: /add r/{sub}. Убрать совсем: /remove r/{sub}")

    async def _halt(self, exc: Stopped) -> None:
        """Nothing more is read, by any worker, until somebody acts or, when
        the reason may pass, until a recheck goes through."""
        if self._halted is not None:
            if self._halted.kind not in PASSING or exc.kind in PASSING:
                return
            # The recheck met what does need somebody: news of its own.
            self._told.pop("halted", None)
        self._halted = exc
        self._recheck = time.time() + RECHECK if exc.kind in PASSING else math.inf
        log.error("reading stopped, %s: %s", exc.kind, exc)
        await self._flag("halted", True, _stopped(exc))

    async def _resume(self) -> None:
        """A recheck went through: everybody reads again."""
        self._halted, self._recheck = None, math.inf
        log.info("reading goes on: the recheck went through")
        # What went unread meanwhile is the stop's doing, told already.
        self._began = self._new_at = time.time()
        self._late, self._late_told, self._late_at = {}, set(), -math.inf
        await self._flag("halted", False, "", ok=(
            "✅ <b>Reddit снова читается</b>\nMonid опять отвечает, пропущенное дочитываю."))

    async def _watch(self, api: Provider) -> None:
        while True:
            await asyncio.sleep(LOOK_EVERY)
            await self._look(api)

    async def _look(self, api: Provider) -> None:
        """The numbers behind the alerts, once a minute, and every alert still
        owed to the admins."""
        now = time.time()
        while self._calls and now - self._calls[0][0] > ERROR_WINDOW:
            self._calls.popleft()
        while api.notes:
            await self._owed.tell(api.notes.pop(0))
        if self._halted is not None:
            # Said again every day it lasts, and nothing else is news.
            await self._flag("halted", True, _stopped(self._halted))
        else:
            await self._look_at_money(api, now)
            await self._look_at_reads(now)
        # The first reads of a list each find what the reader before left
        # unread: told together, once they are done.
        if now - self._began > FIRST_READS or not self._first_reads_left():
            await self._alert_lost()
        else:
            await self._owed.tell()
        if now - self._pruned > 3600:
            self._pruned = now
            reddit_store.prune(int(now - SEEN_FOR))
            reddit_store.forget(int(now - MAX_AGE))

    async def _look_at_money(self, api: Provider, now: float) -> None:
        if now >= self._money_next:
            self._money_next = now + BALANCE_EVERY
            try:
                self._money = (await api.balance(), now)
            except ProviderError as exc:
                log.warning("could not read Monid's balance: %s: %s", exc.kind, exc)
                if exc.kind == "scope":
                    await self._flag("scope", True, (
                        "⚠️ <b>Reddit: баланс Monid не виден</b>\n"
                        "Ключу не хватает права wallet:read. Чтению это не мешает, но о"
                        f" балансе ниже ${LOW_BALANCE:.0f} я не предупрежу."), again=math.inf)
                else:
                    await self._flag("no balance", now - self._money_since > REMIND, (
                        "⚠️ <b>Reddit: баланс Monid не читается уже сутки</b>\n"
                        f"Причина: {html.escape(str(exc)[:200])}. О балансе ниже"
                        f" ${LOW_BALANCE:.0f} я не предупрежу, посмотри его в кабинете Monid."))
            else:
                self._money_since = now
                await self._flag("no balance", False, "")
                value = self._money[0]
                days = value / max(self._projection(), 0.01)
                await self._flag("balance", value < LOW_BALANCE, (
                    f"⚠️ <b>На балансе Monid ${value:.2f}</b>\n"
                    f"По нынешнему плану Reddit этого хватит примерно на {days:.1f} дн."
                    " Кончится баланс - чтение остановится."), quiet=REMIND)
        level, day = self._level(), store.day()
        if level > (self._budget_told[1] if self._budget_told[0] == day else 0):
            self._budget_told = (day, level)
            log.error("the day's budget: $%.2f of $%.2f spent", self._spent(), BUDGET)
            await self._owed.tell(
                f"⚠️ <b>Reddit: дневной бюджет исчерпан</b>\n"
                f"Потрачено ${self._spent():.2f} из ${BUDGET:.2f} (DAILY_BUDGET_USD). "
                + ("Это больше 120%: до завтра Reddit не читается."
                   if level > 1 else "До завтра читаются только приоритетные сабреддиты; на"
                                     f" ${STOP_AT * BUDGET:.2f} остановятся и они.")
                + " Непрочитанное дочитается завтра, сколько покажет выдача.")
        planned = self._projection()
        await self._flag("plan", planned > BUDGET, (
            f"⚠️ <b>Reddit: план дороже бюджета</b>\n"
            f"При нынешних интервалах выходит ${planned:.2f} в день, а DAILY_BUDGET_USD"
            f" ${BUDGET:.2f}: к вечеру останутся только приоритетные. Подними бюджет или"
            " убери лишние сабреддиты."), again=7 * REMIND, quiet=7 * REMIND)

    async def _look_at_reads(self, now: float) -> None:
        requests = sum(n for _, n, _ in self._calls)
        failed = sum(n for _, _, n in self._calls)
        share = failed / requests if requests else 0.0
        if requests >= ERROR_LEAST:
            # Over again only once it is well under: a share that stays about
            # the limit would be told every hour as begun and as over.
            limit = ERROR_SHARE / 2 if self._told.get("errors", (0, False))[1] else ERROR_SHARE
            await self._flag("errors", share > limit, (
                f"⚠️ <b>Reddit: много ошибок</b>\n"
                f"За {registry.span(ERROR_WINDOW)} не удалось {failed} из {requests} вызовов"
                f" ({share:.0%}). Неудачные повторяются, непрочитанное дочитается."
                "\n\nПодробности: /status"),
                f"✅ <b>Reddit: ошибок снова мало</b> ({share:.0%} за"
                f" {registry.span(ERROR_WINDOW)}).", quiet=6 * QUIET)
        quiet = now - self._new_at
        expected = self._expected()
        await self._flag("silence", quiet > SILENCE and expected >= EXPECTED
                         or quiet > SILENCE_MOST and expected >= 1, (
            f"🚨 <b>Reddit: ни одного нового поста за {registry.span(quiet)}</b>\n"
            "Опросы проходят, но нового нет ни в одном сабреддите, а обычно за это время"
            f" набирается не меньше {expected:.0f}. Похоже, источник отдаёт старую выдачу."
            "\n\nПодробности: /status"),
            "✅ <b>Reddit: новые посты снова идут.</b>")
        await self._look_at_late(now)

    def _expected(self) -> float:
        """How many new posts the reads since the last one should have found, by
        how close together the posts of each subreddit's page are. Only as far
        as each was read: while nothing can be read nothing is expected, and
        the errors are told instead."""
        polls = reddit_store.polls()
        total = 0.0
        for sub in self._active():
            row = polls.get(sub)
            if row and row["span"] and row["last_created"]:
                read_for = max(0.0, (row["polled_at"] or 0) - self._new_at)
                covers = row["span"] + max(0, row["polled_at"] - row["last_created"])
                total += min(EXPECTED_EACH, read_for * monid.PAGE / covers)
        return total

    def _late_long(self, now: float) -> set[str]:
        """The subreddits late for longer than LATE_FOR."""
        late = self._behind_schedule(now)
        self._late = {sub: self._late.get(sub, now) for sub in late}
        return {sub for sub, since in self._late.items() if now - since >= LATE_FOR}

    async def _look_at_late(self, now: float) -> None:
        """One alert when subreddits begin to go unread, one more for the ones
        that joined them every STALE_AGAIN, and every day it lasts."""
        late = self._late_long(now)
        if not late:
            # Late for less than LATE_FOR is not yet over, and not yet begun;
            # and past the budget a subreddit is not late only because nobody
            # is to read it.
            if self._late_told and not self._late and not self._level():
                self._late_told = set()
                await self._owed.tell("✅ <b>Reddit снова читается</b> весь. Если что-то"
                                      " потеряно, об этом будет отдельное сообщение.")
            return
        ago = now - self._late_at
        if ago < (QUIET if not self._late_told else
                  STALE_AGAIN if late - self._late_told else REMIND):
            return
        self._late_told, self._late_at = late, now
        log.error("%d subreddits not read for too long: %s", len(late), ", ".join(sorted(late)))
        await self._owed.tell(
            "⚠️ <b>Reddit не дочитывается</b>\n"
            f"Давно не удаётся прочитать: {_names(sorted(late))} (всего {len(late)})."
            f" Старше REDDIT_MAX_AGE ({registry.span(MAX_AGE)}) посты как новые не"
            " читаются.\n\nПодробности: /status")

    def _behind_schedule(self, now: float) -> set[str]:
        """Subreddits unread for STALE_AFTER and three of their intervals, of
        the ones that may be read: past the budget, only the spared."""
        level = self._level()
        if self._halted is not None or level > 1:
            return set()
        polls, ranks = reddit_store.polls(), self._tiers(reddit_store.subreddits())
        late = set()
        for sub, every in self._active().items():
            row = polls.get(sub)
            # One that is missing while others are found is on its way to being
            # switched off, which is told by itself.
            if (row and row["misses"] and self._finds_most(now)
                    or level and not self._spared(sub, ranks)):
                continue
            # Nothing failed and its turn has not come: moved to a faster tier.
            if row and row["next_at"] > now and not self._fails[sub]:
                continue
            # What went unread while this was not running is not a failure to
            # read; it is caught up, or told as lost.
            read_at = max(self._began, row["polled_at"] or 0 if row else 0)
            if now - read_at > max(STALE_AFTER, 3 * every):
                late.add(sub)
        return late

    def _first_reads_left(self) -> bool:
        polls = reddit_store.polls()
        return any(sub not in polls or polls[sub]["polled_at"] is None and not
                   polls[sub]["off_at"] for sub in reddit_store.subreddits())

    async def _flag(self, key: str, holds: bool, text: str, ok: str = "",
                    again: float = REMIND, quiet: float = QUIET) -> None:
        """An alert for as long as its reason holds: told when it begins, again
        every `again` seconds, and `ok` once it is over. One that comes and
        goes is told once in `quiet` seconds at most."""
        now = time.time()
        told, held = self._told.get(key, (-math.inf, False))
        if holds and now - told >= (again if held else quiet):
            self._told[key] = (now, True)
            log.error("alert: %s", re.sub(r"<[^>]+>", "", text).replace("\n", " "))
            await self._owed.tell(text)
        elif not holds and held:
            self._told[key] = (told, False)
            if ok:
                await self._owed.tell(ok)

    def _lost_text(self) -> str:
        return (f"В эти часы их написали больше, чем помещается в {PAGES} страницы выдачи, или"
                f" сабреддит не читался дольше REDDIT_MAX_AGE ({registry.span(MAX_AGE)}), или"
                " это первое чтение после прежнего источника. Как новые эти посты не придут:")


def _post(item: dict, sub: str) -> Post | None:
    """normalize(), and one post nobody can read stops no other."""
    try:
        return normalize(item, sub)
    except Exception:
        log.exception("could not read a post of r/%s, skipped", sub)
        return None


def _stale(created: int, since: int, read_to: int, too_old: int) -> str | None:
    """Why a post seen for the first time is no news, in the journal's words,
    or None for one that is."""
    if not created or created >= max(since, too_old):
        return None
    if created < since:
        # Under the first page all along, and slid up when others were deleted.
        return "before_added"
    # Not there when the subreddit was last read, so a moderator let it through
    # days later — or else written since then and never seen: a loss.
    return "listed_late" if created <= read_to else "too_old"


def _span(rows: list[dict], cursor: str | None) -> int | None:
    """Seconds a page of the main route covers, by how close together the posts
    of this one are: another route's page may be four times as long. None for
    the whole of a short listing, which nothing falls off."""
    if len(rows) < 2 or not cursor:
        return None
    # The last by its place, not by its age: a pinned post is older than any.
    covered = max(item["created_utc"] for item in rows) - rows[-1]["created_utc"]
    return max(1, round(covered / (len(rows) - 1) * monid.PAGE))


def _busiest(span: int | None, row: sqlite3.Row, now: float) -> float | None:
    """The span a subreddit is read by: the shortest of late, forgotten bit by
    bit over BUSY_FOR. None shorter than the fastest pace can answer, which
    would only take longer to forget after one burst."""
    if span is None or not row["busiest"]:
        return span
    since = max(0.0, now - (row["polled_at"] or now))
    return max(min(span, row["busiest"] * (1 + since / BUSY_FOR)), TIERS[0].every / SPANS)


def _quantile(ordered: list[int], share: float) -> int:
    return ordered[min(len(ordered) - 1, math.ceil(share * len(ordered)) - 1)]


def _day(at: float) -> str:
    return time.strftime("%d.%m", time.localtime(at))


def _why(exc: Stopped) -> str:
    said = html.escape(str(exc)[:300])
    return _WHY.get(exc.kind, "Monid отказал.") + (f" Ответ: {said}" if said else "")


def _stopped(exc: Stopped) -> str:
    return ("🚨 <b>Reddit не читается: поллер остановлен</b>\n"
            f"Причина: {_why(exc)}\n\n"
            + (f"Деньги не тратятся. Раз в {registry.span(RECHECK)} проверяю сам и включусь,"
               " когда вернётся. Проверить сразу: /off reddit, потом /on reddit."
               if exc.kind in PASSING else
               "Вызовов больше нет, деньги не тратятся. Когда исправишь: /off reddit, потом"
               " /on reddit."))
