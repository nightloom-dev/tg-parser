"""Job boards: the listings of sites that publish them as a feed or an API.

Nothing about the selection is board-specific: a listing goes into the same
queue the Telegram chats, the subreddits and the hiring threads feed, and meets
the same stage-1 classifier, the same strict stage-2 gate and the same dedup.
Most listings are staff vacancies, some are contracts; telling them apart, and
both from the marketing and sales roles that are no niche, is the gates' job.
The adapter's is to read each board at its own pace, to tell which listings
are new to it, and to turn each one into a Post.

Which boards exist is `boards.BOARDS`; which are read is BOARDS. They are
configuration, not feeds managed from the bot: each takes a reader of its own,
and some a key.
"""

import asyncio
import html
import logging
import os
import re
import time

from ...core import notify, pipeline, registry, store
from ...core.config import words
from ...core.models import Post
from ...core.registry import Sink
from . import store as boards_store
from .boards import BOARDS, Board
from .feeds import READERS, Answer, BoardError, BoardFatal, Client, Listing, scrub

log = logging.getLogger(__name__)

NAME = "boards"

# --- settings ----------------------------------------------------------------
# Seconds between reads of a board, unless the board asks for fewer
# (Board.every). Only how late a listing may arrive: a read is one request.
INTERVAL = float(os.environ.get("BOARDS_INTERVAL", "900"))
# Oldest listing, in seconds, still read as new; also how far back a board is
# read the first time it is switched on. A board that holds its listings back
# (Board.lag: Remotive's day) shows each one that old already, so this has to
# be longer than every board's lag and interval together, which validate()
# holds it to. It is not the longest outage nothing is lost in: a board shows
# its latest N listings, and Hashtag Web3's hundred are a day and a bit — an
# outage longer than that loses what scrolled past, which is alerted.
MAX_AGE = int(os.environ.get("BOARDS_MAX_AGE", str(3 * 86400)))
# The keys the boards that take one are read with, by board. A key goes in the
# query of every read and never into a log, a message or the journal.
TOKENS = {board.key: os.environ.get(board.token, "").strip()
          for board in BOARDS if board.token}
# Keys from boards.BOARDS, in the order they are listed in /list. Unset, it is
# every board, so this module never has to name one. A board that takes a key
# is read once its key is set; until then it is skipped, and /list, /status
# and the log say what to set — a key missing is no reason for the bot not to
# start, the other boards and every other source with it.
WANTED = [word.lower() for word in words("BOARDS", " ".join(board.key for board in BOARDS))]
# How long a board may fail every read before the admins are told: a blip
# mends by itself within an interval or two, a board down for hours does not.
# A refusal (BoardFatal) is told at once.
FAIL_ALERT = 6 * 3600
# The longest a board's Retry-After is honoured for, past the interval.
HOLD_MAX = 86400
# Listings named in an alert about the ones lost; the rest are counted.
LOST_SHOWN = 5

_KEY = re.compile(r"^[a-z0-9_]+$")


def selected() -> list[Board]:
    """The boards BOARDS asks for, in its order, each once."""
    by_key = {board.key: board for board in BOARDS}
    return [by_key[key] for key in dict.fromkeys(WANTED) if key in by_key]


def keyless(board: Board) -> bool:
    """A board that takes a key and has none: not read until it is set."""
    return bool(board.token) and not TOKENS.get(board.key)


def readable() -> list[Board]:
    """The boards BOARDS asks for that can be read as configured."""
    return [board for board in selected() if not keyless(board)]


def interval(board: Board) -> float:
    """How long between two reads of this board."""
    return max(INTERVAL, float(board.every))


def normalize(board: Board, listing: Listing, now: int) -> Post:
    """One listing as a Post.

    The board's own fields go first, in its words, then the description:
    stage 1 reads the first 1500 characters of a post and stage 2 the first
    4000, and a description runs to 40 000 — the role, the company, the place
    and the pay are what both need, and what a description buries.
    """
    company = " ".join(listing.company.split())
    head = [listing.title]
    for label, value in (("Company", company), ("Location", listing.location),
                         ("Salary", listing.salary), ("Employment", listing.kind),
                         ("Tags", ", ".join(listing.tags))):
        if value:
            head.append(f"{label}: {value}")
    text = "\n".join(head)
    if listing.body:
        text += "\n\n" + listing.body
    return Post(
        source=f"{NAME}:{board.key}",
        external_id=listing.id,
        text=text,
        # The link the board's terms ask for: the listing on the board, or its
        # apply URL as it came. It is also the credit, with the board's name.
        url=listing.url,
        author=company or None,
        # The employer is who a listing is by. A block is keyed by it, so one
        # agency spamming every board is one block.
        author_id=company.casefold() or None,
        # A date in the future is the board's clock, not the listing's.
        created_at=min(listing.at, now) if listing.at else now,
        about=(f"A listing on {board.label}, a job board: one opening, posted by the"
               " employer or gathered from its careers page."),
        raw=listing.raw,
        # A board that gives no description gives a title, a company and a
        # place: the work itself is behind the link.
        title_only=not listing.body,
    )


class BoardsSource:
    name = NAME

    def __init__(self) -> None:
        # {board key: (ETag, Last-Modified) of the last answer handed over}.
        # Kept only once its listings are in the queue: a read that dies
        # halfway asks again for everything, not whether anything changed.
        # On the source and not inside run(): supervise() keeps this object
        # across restarts.
        self._validators: dict[str, tuple[str, str]] = {}
        # {board key: what its last read failed with}. Gone with a clean read.
        self._failed: dict[str, str] = {}
        # {board key: not before this, epoch seconds}: a Retry-After longer
        # than the board's interval.
        self._hold: dict[str, float] = {}
        # The listings lost that no admin has been told of yet: Telegram was
        # down. Sent with the next read of any board.
        self._owed = notify.Owed()

    def validate(self) -> None:
        # Against the values this module holds, not the environment as it is
        # now: everything here is read at import.
        keys = [board.key for board in BOARDS]
        for board in BOARDS:
            if not _KEY.match(board.key) or keys.count(board.key) > 1:
                raise SystemExit(
                    f"board key {board.key!r} has to be unique and made of a-z, 0-9 and _:"
                    " it is the feed's name in /stats and a word in BOARDS"
                )
            if board.form not in READERS:
                raise SystemExit(
                    f"board {board.key!r} is read as {board.form!r}, which sources/boards/feeds.py"
                    f" has no reader for; the readers are {' '.join(READERS)}"
                )
        if not WANTED:
            raise SystemExit("BOARDS is empty: the boards source would read nothing")
        if unknown := [key for key in WANTED if key not in keys]:
            raise SystemExit(
                f"BOARDS names {' '.join(unknown)!r}, which is not a board this source knows;"
                f" the known ones are {' '.join(keys)} (sources/boards/boards.py)"
            )
        if not readable():
            raise SystemExit(
                "BOARDS names only boards whose API takes a key, and no key is set: put it in "
                + " or ".join(board.token for board in selected())
                + ", or name another board"
            )
        if INTERVAL <= 0:
            raise SystemExit(f"BOARDS_INTERVAL={INTERVAL:.0f} has to be a positive number of seconds")
        for board in readable():
            # A listing is this old when the board first shows it, and an
            # interval older by the read after: past MAX_AGE, it is never read.
            if (oldest := interval(board) + board.lag) >= MAX_AGE:
                raise SystemExit(
                    f"BOARDS_MAX_AGE={MAX_AGE} has to be longer than {oldest:.0f}s for"
                    f" {board.key}: it is read every {interval(board):.0f}s"
                    + (f" and shows a listing {board.lag}s after it went up" if board.lag else "")
                    + " — past that its listings age out before they are read"
                )

    def titles(self) -> dict[str, str]:
        # Every board, read or not: a card from a board since dropped from
        # BOARDS still names it, and the name is the credit its terms ask for.
        return {f"{NAME}:{board.key}": board.label for board in BOARDS}

    def describe(self) -> list[str]:
        now = time.time()
        lines = []
        for board in selected():
            line = (f'<a href="{html.escape(board.site)}">{html.escape(board.label)}</a>'
                    f" · <code>{NAME}:{board.key}</code> · раз в {registry.span(interval(board))}")
            if keyless(board):
                lines.append(f"{line} · ⚠️ не читается: нет ключа в {html.escape(board.token)}")
                continue
            added, last = boards_store.added(board.key), boards_store.last_new(board.key)
            if added is None:
                line += " · ещё не читали"
            elif last is None:
                line += f" · читаем {registry.span(now - added)}, новых ещё не было"
            else:
                line += f" · новая вакансия {registry.span(now - last)} назад"
            since = last if last is not None else added
            if since is not None and now - since >= board.quiet:
                line += " · ⚠️ давно ничего нового"
            if board.key in self._failed:
                line += f" · ⚠️ {html.escape(self._failed[board.key][:120])}"
            lines.append(line)
        return lines

    def legend(self) -> list[str]:
        return [f"RSS и открытые API досок, опрос раз в {registry.span(INTERVAL)}, реже -"
                " где доска просит. Какие доски читать - BOARDS в .env"]

    def vitals(self) -> list[str]:
        """Under the boards' line in /status: which of them read, and today's numbers."""
        marks = []
        for board in selected():
            if keyless(board):
                mark = f"⚠️ нет ключа {board.token}"
            elif board.key in self._failed:
                mark = "⚠️ не читается"
            elif boards_store.added(board.key) is None:
                mark = "ещё не читали"
            else:
                mark = "✓"
            marks.append(f"{board.key} {mark}")
        today = store.day()
        ops = store.platform_stats(today, today).get(NAME, {})
        errors = " · ".join(
            f"{kind[4:]}×{n}" for kind, n in sorted(ops.items()) if kind.startswith("err:")
        )
        warnings = [f"⚠️ неудачных опросов: {ops.get('poll_fail', 0)}"
                    + (f" ({html.escape(errors)})" if errors else "")
                    ] if ops.get("poll_fail") or errors else []
        if lost := ops.get("lost", 0) + ops.get("gap", 0):
            warnings.append(f"⚠️ потерянных вакансий и разрывов лент: {lost}")
        return [*warnings, "доски: " + html.escape(" · ".join(marks)),
                f"сегодня: опросов {ops.get('poll', 0)} · новых вакансий {ops.get('fresh', 0)}"]

    # --- reading ------------------------------------------------------------

    async def run(self, sink: Sink) -> None:
        for board in selected():
            if keyless(board):
                log.warning("not reading %s: its API takes a key, and %s is not set (free, from"
                            " %s)", board.key, board.token, board.site)
        boards = readable()
        async with Client() as client:
            log.info("reading %s", ", ".join(
                f"{board.label} every {interval(board):.0f}s" for board in boards))
            # One task per board: a board slow to answer, or sitting out its
            # retries, holds up no other. A bug in one is everybody's: the
            # group cancels the rest and the supervisor restarts the source,
            # logged whole.
            try:
                async with asyncio.TaskGroup() as group:
                    for board in boards:
                        group.create_task(self._keep_reading(client, board, sink))
            except ExceptionGroup as failed:
                # /status shows what broke, not that a group of tasks did.
                raise failed.exceptions[0] from failed

    async def _keep_reading(self, client: Client, board: Board, sink: Sink) -> None:
        while True:
            if (wait := self._due(board) - time.time()) > 0:
                await asyncio.sleep(wait)
                continue
            await self._poll(client, board, sink)

    def _due(self, board: Board) -> float:
        """When the board may be read next: an interval after it was last
        asked — written down, so a deploy does not read Remotive a fifth time
        in a day — or later, when it asked to be left alone longer."""
        now = time.time()
        last = boards_store.last_read(board.key)
        # A last read in the future is a clock that was ahead: counted as now.
        due = now if last is None else min(last, now) + interval(board)
        return max(due, self._hold.get(board.key, 0.0))

    def _count_errors(self, client) -> None:
        """File the failed attempts the client kept count of, retries included."""
        errors = getattr(client, "errors", None)
        if not errors:
            return
        for kind, n in errors.items():
            store.bump_platform(NAME, f"err:{kind}", n)
        errors.clear()

    async def _poll(self, client: Client, board: Board, sink: Sink) -> None:
        # What an earlier read lost and could not tell, first.
        await self._owed.tell()
        store.bump_platform(NAME, "poll")
        # Taken before the request: it stamps what the answer shows.
        now = int(time.time())
        # Written before the request too: a request counts against a board's
        # limit whatever comes of it.
        boards_store.read_at(board.key, now)
        token = TOKENS.get(board.key, "")
        try:
            answer: Answer = await client.read(
                board, token=token, validators=self._validators.get(board.key, ("", "")))
        except BoardError as exc:
            await self._failed_read(board, exc, now)
            return
        except Exception as exc:
            # A bug in reading one board — a reader meeting a shape it never
            # saw — is that board's: logged whole, then counted and alerted
            # like any failed read, while the other boards read on.
            log.exception("%s: reading it failed", board.key)
            store.bump_platform(NAME, "err:error")
            await self._failed_read(
                board, BoardError(scrub(f"{type(exc).__name__}: {exc}", token)), now)
            return
        finally:
            self._count_errors(client)

        if answer.listings is not None and answer.dropped and not answer.listings:
            # Not one entry of the answer reads as a listing: the board changed
            # its format, and nothing new from it would ever be read again.
            store.bump_platform(NAME, "err:parse")
            await self._failed_read(board, BoardError(
                f"none of the {answer.dropped} entries in the answer reads as a listing",
                kind="parse"), now)
            return
        self._failed.pop(board.key, None)
        boards_store.cleared(board.key)
        if answer.listings is None:
            # Not changed since the last read: nothing new, and a clean read.
            store.bump_platform(NAME, "unchanged")
            boards_store.ok_at(board.key, now)
            registry.beat(NAME)
            await self._check_quiet(board, now)
            return

        listings = list({listing.id: listing for listing in answer.listings}.values())
        added = boards_store.added(board.key)
        first = added is None
        # The last read that came back clean: a listing dated before it and
        # not in it went up where that read could not see it.
        clean = boards_store.last_ok(board.key) or 0
        seen = boards_store.known(board.key, (listing.id for listing in listings))
        # Not one listing the board showed before is in its answer: it has
        # turned over whole since the last read, and whatever went up and
        # scrolled off in between was never read. A board that changed its
        # ids looks the same, and is as worth telling.
        gap = (not first and bool(listings) and not seen
               and boards_store.remembers(board.key))
        new = [listing for listing in listings if listing.id not in seen]
        handed = fresh = old = 0
        lost: list[Post] = []
        # Oldest first, so the cards arrive in the order the listings went up.
        for listing in sorted(new, key=lambda item: item.at or now):
            post = normalize(board, listing, now)
            stale = bool(listing.at) and now - listing.at > MAX_AGE
            if stale and (first or listing.at < added):
                # Up before the board was first read, and too old now to be
                # news: on its first read, or shown only later — the board
                # dropped a newer one and an older one moved up.
                old += 1
                pipeline.skipped(post, "before_added")
            elif stale and listing.at <= clean:
                # Dated before a clean read that did not show it: the board
                # listed it late, under the date it went up elsewhere. Not a
                # read that came too late, and too old now to be news.
                old += 1
                pipeline.skipped(post, "listed_late")
            elif stale:
                # Went up while the board could not be read, and too old by
                # the time it was: a loss, counted and alerted.
                lost.append(post)
                pipeline.skipped(post, "too_old")
            elif first and not listing.at:
                # Undated and already up when the board was first read: it may
                # be a month old, and nobody can tell.
                old += 1
                pipeline.skipped(post, "before_added")
            else:
                handed += 1
                if await sink(post):
                    fresh += 1
        # Only now: a sink that raises halfway leaves this answer unread, and
        # the next read hands it over again — whatever did get through, the
        # claim ledger drops. Same for the validators and the heartbeat.
        boards_store.remember(board.key, (listing.id for listing in listings), now)
        boards_store.ok_at(board.key, now)
        if first:
            boards_store.begin(board.key, now)
        if handed:
            boards_store.renew(board.key, now)
        boards_store.forget(now - boards_store.FORGET_AFTER)
        self._validators[board.key] = answer.validators
        registry.beat(NAME)
        store.bump_platform(NAME, "fetched", len(listings))
        for kind, n in (("fresh", fresh), ("old", old), ("lost", len(lost)),
                        ("gap", int(gap)), ("unreadable", answer.dropped)):
            if n:
                store.bump_platform(NAME, kind, n)
        if answer.dropped:
            log.warning("%s: %d entries of the answer read as no listing, skipped",
                        board.key, answer.dropped)
        if fresh or old or lost:
            log.info("%s: %d new, %d older than it was first read, %d lost, of %d listed",
                     board.key, fresh, old, len(lost), len(listings))
        if gap or lost:
            await self._tell_lost(board, lost, gap)
        await self._check_quiet(board, now)

    async def _failed_read(self, board: Board, exc: BoardError, now: int) -> None:
        """One board's trouble is that board's: counted, logged, and told to
        the admins once — at once for a refusal, after FAIL_ALERT of failing
        for anything else — and not again until it has read cleanly."""
        store.bump_platform(NAME, "poll_fail")
        self._failed[board.key] = str(exc)
        if exc.retry_after and exc.retry_after > interval(board):
            self._hold[board.key] = now + min(exc.retry_after, HOLD_MAX)
        since = boards_store.failing(board.key, now)
        fatal = isinstance(exc, BoardFatal)
        if fatal:
            log.error("%s refused the read, trying again in %.0fs: %s",
                      board.key, interval(board), exc)
        else:
            log.error("%s: read failed, retrying at the next interval: %s", board.key, exc)
        if (fatal or now - since >= FAIL_ALERT) and boards_store.first_told(board.key):
            await self._tell_failing(board, exc, now - since, fatal)
        await self._check_quiet(board, now)

    async def _tell_failing(self, board: Board, exc: BoardError, lasted: int,
                            fatal: bool) -> None:
        if fatal:
            head = f"⚠️ <b>Доска {html.escape(board.label)} не отдаёт вакансии</b>"
            refused = exc.status in (401, 403) or (exc.status or 0) // 100 == 3
            hint = (f"Проверь ключ в {board.token}." if board.token and refused
                    else "Если лента переехала или закрылась, убери"
                         f" <code>{html.escape(board.key)}</code> из BOARDS.")
        else:
            head = (f"⚠️ <b>Доска {html.escape(board.label)} не читается"
                    f" {html.escape(registry.span(lasted))}</b>")
            hint = (f"Обычно это проходит само. Если нет - проверь, открывается ли"
                    f" {html.escape(board.site)}, и при необходимости убери"
                    f" <code>{html.escape(board.key)}</code> из BOARDS.")
        try:
            told = await notify.alert(f"{head}\n{html.escape(str(exc)[:300])}\n\n{hint}")
        except Exception:
            log.exception("could not alert about board %s", board.key)
            told = False
        if not told:
            # The error is already in the log; an alert that reached no admin
            # must not cost the other boards their reads, and is tried again
            # with the next failed read.
            boards_store.unflag(board.key, "told")

    async def _tell_lost(self, board: Board, lost: list[Post], gap: bool) -> None:
        """Listings the board showed too late to read, or none at all: what
        was lost, as far as it is known."""
        lines = [f"⚠️ <b>{html.escape(board.label)}: часть вакансий не прочитана</b>"]
        if gap:
            log.error("%s turned over whole since the last read: what went up and"
                      " scrolled off in between was never read", board.key)
            lines.append("Лента сменилась целиком с прошлого чтения: то, что вышло и ушло"
                         " из неё между чтениями, не прочитано.")
        if lost:
            log.error("%s: %d listings shown older than BOARDS_MAX_AGE, not read: %s",
                      board.key, len(lost), " ".join(post.url for post in lost[:LOST_SHOWN]))
            lines.append(f"Пришли уже старше BOARDS_MAX_AGE и не прочитаны ({len(lost)}):")
            for post in lost[:LOST_SHOWN]:
                title = post.text.split("\n", 1)[0][:100]
                lines.append(f'• <a href="{html.escape(post.url)}">{html.escape(title)}</a>')
            if len(lost) > LOST_SHOWN:
                lines.append(f"…и ещё {len(lost) - LOST_SHOWN}")
        lines.append("\nТак бывает, когда бот или доска долго не работали.")
        # The board will not show them as new again: an alert that reaches no
        # admin is kept and sent with the next read.
        await self._owed.tell("\n".join(lines))

    async def _check_quiet(self, board: Board, now: int) -> None:
        """Say so when a board stops showing anything new.

        A feed nobody updates answers 200 all the same, with the same listings:
        remote3.co's stood still from August, which looks exactly like a slow
        week. Once per quiet spell — written down, since every deploy is a
        restart — and the spell ends with the next listing new to the board.
        """
        last = boards_store.last_new(board.key)
        since = last if last is not None else boards_store.added(board.key)
        if since is None or now - since < board.quiet or not boards_store.first_quiet(board.key):
            return
        store.bump_platform(NAME, "quiet")
        days = (now - since) // 86400
        log.warning("%s has shown nothing new for %d days — if it stopped, drop it from BOARDS",
                    board.key, days)
        try:
            told = await notify.alert(
                f"⚠️ <b>{html.escape(board.label)}: {days} дн. ни одной новой вакансии</b>\n"
                "Возможно, ленту перестали обновлять или она отдаёт не то."
                + (f"\nПоследняя ошибка: {html.escape(self._failed[board.key][:300])}"
                   if board.key in self._failed else "")
                + f"\n\nЕсли не оживёт, убери <code>{html.escape(board.key)}</code> из BOARDS."
            )
        except Exception:
            log.exception("could not alert about the quiet board %s", board.key)
            told = False
        if not told:
            # Reached no admin: said again with the next read.
            boards_store.unflag(board.key, "alerted")


def build() -> BoardsSource:
    boards_store.install()
    return BoardsSource()
