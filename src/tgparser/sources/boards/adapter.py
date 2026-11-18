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
from .feeds import READERS, Answer, BoardError, BoardFatal, Client, Listing

log = logging.getLogger(__name__)

NAME = "boards"

# --- settings ----------------------------------------------------------------
# Seconds between reads of a board, unless the board asks for fewer
# (Board.every). Only how late a listing may arrive: a read is one request.
INTERVAL = float(os.environ.get("BOARDS_INTERVAL", "900"))
# Oldest listing, in seconds, still read as new. Also how far back a board is
# read the first time it is switched on, and the longest outage nothing is
# lost in. Remotive holds its listings back a day and is read every six hours,
# so this has to stay well over a day and a quarter.
MAX_AGE = int(os.environ.get("BOARDS_MAX_AGE", str(3 * 86400)))
# The keys the boards that take one are read with, by board. A key goes in the
# query of every read and never into a log, a message or the journal.
TOKENS = {board.key: os.environ.get(board.token, "").strip()
          for board in BOARDS if board.token}
# Keys from boards.BOARDS, in the order they are listed in /list. Unset, it is
# every board that can be read as configured: those that take a key only once
# their key is set, so this module never has to name one.
WANTED = [word.lower() for word in words(
    "BOARDS", " ".join(board.key for board in BOARDS if not board.token or TOKENS[board.key]))]

_KEY = re.compile(r"^[a-z0-9_]+$")


def selected() -> list[Board]:
    """The boards BOARDS asks for, in its order, each once."""
    by_key = {board.key: board for board in BOARDS}
    return [by_key[key] for key in dict.fromkeys(WANTED) if key in by_key]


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
        # {board key: when it is due next, on the loop's clock}. On the source
        # and not inside run(): supervise() keeps this object across restarts,
        # and the interval has to survive one.
        self._next: dict[str, float] = {}
        # {board key: (ETag, Last-Modified) of the last answer handed over}.
        # Kept only once its listings are in the queue: a read that dies
        # halfway asks again for everything, not whether anything changed.
        self._validators: dict[str, tuple[str, str]] = {}
        # {board key: what its last read failed with}. Gone with a clean read.
        self._failed: dict[str, str] = {}
        # Boards whose refusal the admins have been told about, until it reads.
        self._told: set[str] = set()
        # Boards read cleanly since this process started.
        self._read: set[str] = set()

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
        for board in selected():
            if board.token and not TOKENS.get(board.key):
                raise SystemExit(
                    f"BOARDS names {board.key}, whose API takes a key: put it in {board.token}"
                    f" (free, from {board.site}), or drop {board.key} from BOARDS"
                )
        slowest = max(interval(board) for board in selected())
        if not (INTERVAL > 0 and slowest < MAX_AGE):
            raise SystemExit(
                f"BOARDS_MAX_AGE={MAX_AGE} has to be longer than the time between two reads"
                f" of every board ({slowest:.0f}s at most, BOARDS_INTERVAL={INTERVAL:.0f})"
                " — past that a listing can age out between two reads and is never read"
            )

    def titles(self) -> dict[str, str]:
        return {f"{NAME}:{board.key}": board.label for board in selected()}

    def describe(self) -> list[str]:
        now = time.time()
        lines = []
        for board in selected():
            line = (f'<a href="{html.escape(board.site)}">{html.escape(board.label)}</a>'
                    f" · <code>{NAME}:{board.key}</code> · раз в {registry.span(interval(board))}")
            last = boards_store.last_new(board.key)
            if last is None:
                line += " · ещё не читали"
            else:
                line += f" · новая вакансия {registry.span(now - last)} назад"
                if now - last >= board.quiet:
                    line += " · ⚠️ давно ничего нового"
            if board.key in self._failed:
                line += f" · ⚠️ {html.escape(self._failed[board.key][:120])}"
            lines.append(line)
        return lines

    def legend(self) -> list[str]:
        return [f"RSS и открытые API досок, опрос раз в {registry.span(INTERVAL)}, реже —"
                " где доска просит. Какие доски читать — BOARDS в .env"]

    def vitals(self) -> list[str]:
        """Under the boards' line in /status: which of them read, and today's numbers."""
        marks = []
        for board in selected():
            if board.key in self._failed:
                mark = "⚠️ не читается"
            elif board.key not in self._read:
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
        return [*warnings, "доски: " + html.escape(" · ".join(marks)),
                f"сегодня: опросов {ops.get('poll', 0)} · новых вакансий {ops.get('fresh', 0)}"]

    # --- reading ------------------------------------------------------------

    async def run(self, sink: Sink) -> None:
        boards = selected()
        async with Client() as client:
            log.info("reading %s", ", ".join(
                f"{board.label} every {interval(board):.0f}s" for board in boards))
            while True:
                loop = asyncio.get_running_loop()
                due = min(self._next.get(board.key, 0.0) for board in boards)
                if loop.time() < due:
                    await asyncio.sleep(due - loop.time())
                for board in boards:
                    if loop.time() < self._next.get(board.key, 0.0):
                        continue
                    # Set before the read: a board whose read raises is not
                    # read again the moment the supervisor brings it back.
                    self._next[board.key] = loop.time() + interval(board)
                    await self._poll(client, board, sink)

    def _count_errors(self, client) -> None:
        """File the failed attempts the client kept count of, retries included."""
        errors = getattr(client, "errors", None)
        if not errors:
            return
        for kind, n in errors.items():
            store.bump_platform(NAME, f"err:{kind}", n)
        errors.clear()

    async def _poll(self, client: Client, board: Board, sink: Sink) -> None:
        store.bump_platform(NAME, "poll")
        # Taken before the request: it stamps what the answer shows.
        now = int(time.time())
        try:
            answer: Answer = await client.read(
                board, token=TOKENS.get(board.key, ""),
                validators=self._validators.get(board.key, ("", "")))
        except BoardError as exc:
            # One board's trouble is that board's: the others are read on time.
            store.bump_platform(NAME, "poll_fail")
            self._failed[board.key] = str(exc)
            if isinstance(exc, BoardFatal):
                log.error("%s refused the read, trying again in %.0fs: %s",
                          board.key, interval(board), exc)
                await self._tell_refused(board, exc)
            else:
                log.error("%s: read failed, retrying at the next interval: %s", board.key, exc)
            await self._check_quiet(board, now)
            return
        finally:
            self._count_errors(client)

        self._failed.pop(board.key, None)
        self._told.discard(board.key)
        if answer.listings is None:
            # Not changed since the last read: nothing new, and a clean read.
            store.bump_platform(NAME, "unchanged")
            self._read.add(board.key)
            registry.beat(NAME)
            await self._check_quiet(board, now)
            return

        listings = list({listing.id: listing for listing in answer.listings}.values())
        first = not boards_store.started(board.key)
        seen = boards_store.known(board.key, (listing.id for listing in listings))
        new = [listing for listing in listings if listing.id not in seen]
        fresh = old = 0
        # Oldest first, so the cards arrive in the order the listings went up.
        for listing in sorted(new, key=lambda item: item.at or now):
            post = normalize(board, listing, now)
            if listing.at and now - listing.at > MAX_AGE:
                old += 1
                pipeline.skipped(post, "too_old")
            elif first and not listing.at:
                # Undated and already up when the board was first read: it may
                # be a month old, and nobody can tell.
                old += 1
                pipeline.skipped(post, "before_added")
            elif await sink(post):
                fresh += 1
        # Only now: a sink that raises halfway leaves this answer unread, and
        # the next read hands it over again — whatever did get through, the
        # claim ledger drops. Same for the validators and the heartbeat.
        boards_store.remember(board.key, (listing.id for listing in listings), now)
        if new or first:
            boards_store.renew(board.key, now)
        boards_store.forget(now - boards_store.FORGET_AFTER)
        self._validators[board.key] = answer.validators
        self._read.add(board.key)
        registry.beat(NAME)
        store.bump_platform(NAME, "fetched", len(listings))
        if fresh:
            store.bump_platform(NAME, "fresh", fresh)
        if old:
            store.bump_platform(NAME, "old", old)
        if fresh or old:
            log.info("%s: %d new, %d too old, of %d listed", board.key, fresh, old, len(listings))
        await self._check_quiet(board, now)

    async def _tell_refused(self, board: Board, exc: BoardError) -> None:
        """Once per refusal, until the board reads again: a feed that is gone
        or a key turned down does not mend with the next interval."""
        if board.key in self._told:
            return
        self._told.add(board.key)
        hint = (f"Проверь ключ в {board.token}." if board.token and exc.status in (401, 403)
                else "Если лента переехала или закрылась, убери"
                     f" <code>{html.escape(board.key)}</code> из BOARDS.")
        try:
            await notify.alert(
                f"⚠️ <b>Доска {html.escape(board.label)} не отдаёт вакансии</b>\n"
                f"{html.escape(str(exc)[:300])}\n\n{hint}"
            )
        except Exception:
            # The error is already in the log; an alert that cannot be sent
            # must not cost the other boards their reads.
            log.exception("could not alert about board %s", board.key)

    async def _check_quiet(self, board: Board, now: int) -> None:
        """Say so when a board stops showing anything new.

        A feed nobody updates answers 200 all the same, with the same listings:
        remote3.co's stood still from August, which looks exactly like a slow
        week. Once per quiet spell — written down, since every deploy is a
        restart — and the spell ends with the next listing new to the board.
        """
        last = boards_store.last_new(board.key)
        if last is None or now - last < board.quiet or not boards_store.first_quiet(board.key):
            return
        store.bump_platform(NAME, "quiet")
        days = (now - last) // 86400
        log.warning("%s has shown nothing new for %d days — if it stopped, drop it from BOARDS",
                    board.key, days)
        try:
            await notify.alert(
                f"⚠️ <b>{html.escape(board.label)}: {days} дн. ни одной новой вакансии</b>\n"
                "Возможно, ленту перестали обновлять или она отдаёт не то."
                + (f"\nПоследняя ошибка: {html.escape(self._failed[board.key][:300])}"
                   if board.key in self._failed else "")
                + f"\n\nЕсли не оживёт, убери <code>{html.escape(board.key)}</code> из BOARDS."
            )
        except Exception:
            log.exception("could not alert about the quiet board %s", board.key)


def build() -> BoardsSource:
    boards_store.install()
    return BoardsSource()
