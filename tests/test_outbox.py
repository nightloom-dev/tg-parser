"""The outbox: every card owed to a user, sent at the pace Telegram allows,
and neither lost nor sent twice.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import dataclasses
import json
import os
import pathlib
import signal
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime
from itertools import pairwise

from aiogram.client.session.base import BaseSession
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import AnswerCallbackQuery, GetMe, GetUpdates, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from src.tgparser import __main__ as entry
from src.tgparser.core import llm, notify, pipeline, store
from src.tgparser.core.config import cfg
from src.tgparser.delivery import outbox
from src.tgparser.delivery import telegram as bot
from tests.helpers import (
    MATCHED,
    ORDER,
    FakeClock,
    LatencyClock,
    card_readers,
    everything,
    flush,
    gibberish,
    patched,
    post,
)
from tests.test_eval import _eval_module

METHOD = SendMessage(chat_id=1, text="x")


def _order(name: str, feed: str = "telegram:-1004040") -> tuple[int, dict]:
    payload = dict(ORDER, **MATCHED, title=f"Заказ {name}", source=feed)
    return store.insert_order(f"outbox {name} {gibberish(len(name) * 7)}", payload, ["l"]), payload


def _clean(*user_ids: int) -> None:
    marks = ",".join("?" * len(user_ids))
    for table, column in (("outbox", "chat_id"), ("deliveries", "chat_id"),
                          ("user_days", "user_id")):
        store.conn().execute(f"DELETE FROM {table} WHERE {column} IN ({marks})", user_ids)
    store.conn().commit()


def _today(source: str = store.GLOBAL) -> dict[str, int]:
    """Today's counters of a feed, or with none the outbox's and the users'."""
    today = store.day()
    if source == store.GLOBAL:
        return store.delivery_stats(today, today) | store.user_stats(today, today)
    return store.stats_between(today, today).get(source, {})


def test_five_hundred_users_get_a_card_each_within_telegram_s_limits():
    """Five hundred readers, one order: every one gets the card once, never
    more than SEND_RATE messages in any second nor two in a chat within one;
    and a second order that comes in meanwhile starts at once, taking turns
    with the first, instead of waiting behind its four hundred."""
    readers = list(range(710_000, 710_500))
    first, first_payload = _order("пятьсот первый")
    second, second_payload = _order("пятьсот второй")
    clock = FakeClock()
    sent: list[tuple[float, int, str]] = []
    second_at = []

    async def telegram(chat_id, text, markup):
        if chat_id not in readers:
            return 1  # owed by a check before this one
        sent.append((clock.now(), chat_id, text))
        if len(sent) == 100:
            second_at.append(clock.now())
            await bot.deliver(second, second_payload, ["l"])
        return len(sent)

    with card_readers(*readers):
        try:
            asyncio.run(bot.deliver(first, first_payload, ["l"]))
            assert store.reach(first) == {"sent": 0, "queued": 500, "lost": 0}, \
                "queued, one row per reader, before anything is sent"
            flush(telegram, clock=clock)

            got = Counter((chat, "пятьсот первый" in text) for _, chat, text in sent)
            assert set(got.values()) == {1} and len(got) == 1000, \
                "every reader got each card exactly once"
            assert store.reach(first) == store.reach(second) == \
                {"sent": 500, "queued": 0, "lost": 0}
            moments = [at for at, _, _ in sent]
            assert all(later - earlier >= 1.0
                       for earlier, later in zip(moments, moments[25:], strict=False)), \
                "never more than 25 in any second"
            by_chat = defaultdict(list)
            for at, chat, _ in sent:
                by_chat[chat].append(at)
            assert all(b - a >= outbox.PER_CHAT for times in by_chat.values()
                       for a, b in pairwise(times)), \
                "never two in one chat within a second"
            assert moments[-1] - moments[0] < 1000 / 25 + 2, "and no slower than that"

            seconds = [at for at, _, text in sent if "пятьсот второй" in text]
            firsts = [at for at, _, text in sent if "пятьсот первый" in text]
            assert seconds[0] - second_at[0] < 1.0, \
                "the second order starts at once, not after the first one's 400 left"
            after = [text for at, _, text in sent if at > second_at[0]][:100]
            assert sum("пятьсот второй" in text for text in after) >= 45, \
                "and the two take turns"
            assert firsts[-1] - firsts[0] < 1000 / 25, "the first one is held up by half, no more"
            today = store.day()
            assert store.user_numbers(readers[0], today, today)["cards"] == 2, \
                "each card counted in its reader's own numbers"
        finally:
            _clean(*readers)


def test_many_orders_for_the_same_readers_go_at_the_rate():
    """A hundred orders queued for the same forty readers, every request
    taking a fifth of a second as Telegram's do: the queue still goes at
    SEND_RATE from the first second. Each order lists its readers in the same
    order, so a page of the orders' first turns would be the same few chats,
    each allowed one message a second — nine a second where twenty-five are
    allowed, as it was. And no limit is broken on the way."""
    readers = range(730_000, 730_040)
    orders, latency = 100, 0.2
    clock = LatencyClock()
    sent: list[tuple[float, int]] = []

    async def telegram(row) -> None:
        at = clock.now()
        await clock.sleep(latency)
        if row["chat_id"] in readers:
            sent.append((at, row["chat_id"]))

    async def run(sender: outbox.Sender) -> None:
        task = asyncio.create_task(sender.run(until_empty=True))
        await clock.drive(task)
        await task

    for n in range(orders):
        store.outbox_add(readers, batch=f"order:busy{n}", body={"text": "x"})
    try:
        asyncio.run(run(outbox.Sender(telegram, rate=25, clock=clock)))
    finally:
        _clean(*readers)
    assert len(sent) == orders * len(readers), "every message, once"
    moments = sorted(at for at, _ in sent)
    rate = (len(moments) - 1) / (moments[-1] - moments[0])
    assert rate > 0.92 * 25, f"{rate:.1f} a second in all, not near the 25 allowed"
    early = sum(at < moments[0] + 20 for at in moments) / 20
    assert early > 0.95 * 25, f"{early:.1f} a second at first, not near the 25 allowed"
    assert all(later - earlier >= 1.0 - 1e-9
               for earlier, later in zip(moments, moments[25:], strict=False)), \
        "never more than 25 in any second"
    by_chat = defaultdict(list)
    for at, chat in sent:
        by_chat[chat].append(at)
    assert all(b - a >= outbox.PER_CHAT - 1e-9 for times in by_chat.values()
               for a, b in pairwise(sorted(times))), "never two in one chat within a second"


def test_a_reader_who_blocked_the_bot_is_marked_unreachable_and_skipped():
    gone, stays = 720_001, 720_002
    orders = [_order(f"блок {i}") for i in range(3)]
    tried = Counter()

    async def telegram(chat_id, text, markup):
        tried[chat_id] += 1
        if chat_id == gone:
            raise TelegramForbiddenError(METHOD, "Forbidden: bot was blocked by the user")
        return tried[chat_id]

    before = _today()
    with card_readers(gone, stays):
        try:
            for order_id, payload in orders:
                asyncio.run(bot.deliver(order_id, payload, ["l"]))
            flush(telegram)
            assert tried[gone] == 1, "the first refusal is the last try"
            assert not store.user(gone).reachable and not store.user(gone).gets_cards
            assert tried[stays] == 3, "everybody else gets theirs"
            now = _today()
            assert now.get("user:unreachable", 0) == before.get("user:unreachable", 0) + 1
            assert now.get("delivery:skipped", 0) == before.get("delivery:skipped", 0) + 3, \
                "the three owed to them dropped and counted"
            assert now.get("delivery:lost", 0) == before.get("delivery:lost", 0), \
                "which is no card lost"
            assert bot._destinations(orders[0][1]).count(gone) == 0, "and nothing more queued"
        finally:
            _clean(gone, stays)


def test_a_failure_is_tried_again_and_a_card_that_never_goes_is_counted():
    reader = 720_010
    feed = "telegram:-1004141"
    flaky, _ = _order("сеть моргнула", feed)
    broken, _ = _order("не уходит", feed)
    refused, _ = _order("не разобрать", feed)
    clock = FakeClock()
    tries = defaultdict(list)
    told = []

    async def telegram(chat_id, text, markup):
        title = text.split("</b>")[0]
        tries[title].append(clock.now())
        if "моргнула" in title and len(tries[title]) <= 2:
            raise TelegramNetworkError(METHOD, "connection reset")
        if "не уходит" in title:
            raise TelegramServerError(METHOD, "Bad Gateway")
        if "разобрать" in title:
            raise TelegramBadRequest(METHOD, "Bad Request: can't parse entities")
        return 1

    async def alert(text):
        told.append(text)
        return True

    before = _today()
    with card_readers(reader, reader + 1), patched(bot, "alert", alert):
        try:
            for order_id in (flaky, broken, refused):
                store.outbox_add([reader], batch=f"order:{order_id}", order_id=order_id)
            flush(telegram, clock=clock, lost=bot._lost)
            (flaky_tries,) = [t for title, t in tries.items() if "моргнула" in title]
            assert len(flaky_tries) == 3 and store.delivered(flaky, reader), "tried again, and sent"
            assert flaky_tries[1] - flaky_tries[0] >= outbox.BACKOFF[0] and \
                flaky_tries[2] - flaky_tries[1] >= outbox.BACKOFF[1], "after waiting longer each time"
            (broken_tries,) = [t for title, t in tries.items() if "не уходит" in title]
            assert len(broken_tries) == len(outbox.BACKOFF) + 1, "and then given up on"
            (refused_tries,) = [t for title, t in tries.items() if "разобрать" in title]
            assert len(refused_tries) == 1, "a request Telegram rejects as such is not tried again"

            assert store.reach(broken) == {"sent": 0, "queued": 0, "lost": 1}
            assert _today(feed).get("undelivered") == 2, "counted under the order's feed"
            assert _today().get("delivery:lost", 0) == before.get("delivery:lost", 0) + 2
            assert len(told) == 2 and all("Не доставлено" in t for t in told), \
                "the admins are told, once an order"
            assert "не доставлено сегодня" in bot.outbox_line(), "and /status says so"
            assert "undelivered" in bot.LOST, "/stats lists it among what may be lost"

            # The same card lost for another reader, after a restart: counted,
            # and not told again — the outbox's own lost row remembers it.
            store.outbox_add([reader + 1], batch=f"order:{refused}", order_id=refused)
            flush(telegram, clock=clock, lost=bot._lost)
            assert store.reach(refused)["lost"] == 2 and len(told) == 2, told
        finally:
            _clean(reader, reader + 1)
            store.conn().execute("DELETE FROM stats WHERE source = ?", (feed,))
            store.conn().commit()


def test_a_loss_told_to_nobody_is_told_once_an_admin_can_be_told():
    """A card given up on is told to the admins once, restart or not, and so
    is the database refusing writes: an alert of either that reaches no
    admin, Telegram down or every admin's chat refusing it, would tell the
    loss to nobody. Kept, oldest first, and tried again at notify.AGAIN's
    pace until one got it; and once it got there, never again."""
    reader = 720_030
    lost, _ = _order("не разобрать никому")
    other, _ = _order("не разобрать потом")
    tried, up = [], [False]

    async def telegram(chat_id, text, markup):
        raise TelegramBadRequest(METHOD, "Bad Request: can't parse entities")

    async def alert(text):
        tried.append(text)
        return up[0]

    async def until(n: int) -> None:
        for _ in range(500):
            if len(tried) >= n:
                return
            await asyncio.sleep(0.01)

    async def go() -> None:
        await bot._stuck("OperationalError: database or disk is full")
        assert len(tried) == 2 and tried[1] == tried[0], \
            f"what is owed goes first, and reached nobody again: {tried}"
        up[0] = True
        await until(4)
        assert tried[2] == tried[0] and "запись" in tried[3], \
            f"tried again later, in order, with nothing new to trigger it: {tried}"
        await asyncio.sleep(0.1)
        assert len(tried) == 4, f"and once each, once they got there: {tried}"

    with card_readers(reader), patched(bot, "alert", alert), patched(notify, "AGAIN", (0.01,)), \
            patched(bot, "_owed", notify.Owed(alone=True, send=lambda text: bot.alert(text))):
        try:
            store.outbox_add([reader], batch=f"order:{lost}", order_id=lost)
            flush(telegram, lost=bot._lost)
            assert len(tried) == 1 and f"#{lost}" in tried[0], tried
            asyncio.run(go())
            store.outbox_add([reader], batch=f"order:{other}", order_id=other)
            flush(telegram, lost=bot._lost)
            assert len(tried) == 5 and f"#{other}" in tried[4], \
                f"the next loss is told alone: {tried}"
        finally:
            _clean(reader)


def test_cards_with_nowhere_to_go_are_told_until_an_admin_got_it():
    """Once a day, the admins hear that cards reach nobody because nobody is
    set up. One that reached no admin is kept and tried again on its own at
    notify.AGAIN's pace, not by every next card that goes nowhere: with Telegram down
    each card waited out the network for every admin, and with an admin who
    never opened the bot each cost a refused request (I1-003)."""
    order_id, payload = _order("никому не дойдёт")
    tried, up = [], [False]

    async def alert(text):
        tried.append(text)
        return up[0]

    async def go() -> None:
        await bot.deliver(order_id, payload, ["l"])
        await bot.deliver(order_id, payload, ["l"])
        assert len(tried) == 1, f"the next card asks Telegram nothing: {tried}"
        up[0] = True
        for _ in range(500):
            if len(tried) >= 2:
                break
            await asyncio.sleep(0.01)
        await bot.deliver(order_id, payload, ["l"])
        await asyncio.sleep(0.05)
        assert len(tried) == 2 and all("/start" in text for text in tried), \
            f"tried again on its own until it got there, and once a day then: {tried}"

    with patched(bot, "alert", alert), patched(bot, "_unsent_told", None), \
            patched(bot, "_owed", notify.Owed(alone=True, send=lambda text: bot.alert(text))), \
            patched(notify, "AGAIN", (0.01,)), \
            patched(cfg, "dry_run", False), patched(store, "active_users", list), \
            patched(store, "active_groups", list):
        asyncio.run(go())


def test_retry_after_holds_every_send():
    readers = [720_020, 720_021, 720_022]
    order_id, payload = _order("подожди")
    clock = FakeClock()
    sent, asked = [], []

    async def telegram(chat_id, text, markup):
        if chat_id not in readers:
            return 1  # owed by a check before this one
        if not asked:
            asked.append(clock.now())
            raise TelegramRetryAfter(METHOD, "Too Many Requests: retry after 7", 7)
        sent.append((clock.now(), chat_id))
        return 1

    with card_readers(*readers):
        try:
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            flush(telegram, clock=clock)
            assert sorted(chat for _, chat in sent) == readers, "every one, the throttled one too"
            assert all(at >= asked[0] + 7 for at, _ in sent), "nothing at all until Telegram said"
        finally:
            _clean(*readers)


def test_a_restart_mid_send_neither_loses_nor_duplicates():
    """The process stops with cards in the air: the ones Telegram took are
    written down and not sent again, the rest are sent by the next start."""
    readers = list(range(720_100, 720_130))
    order_id, payload = _order("перезапуск")
    arrived: list[int] = []
    never = asyncio.Event

    async def stops(sender: outbox.Sender) -> None:
        hang = never()

        async def telegram(chat_id, text, markup):
            if chat_id not in readers:
                return 1  # owed by a check before this one
            if len(arrived) >= 10:
                await hang.wait()  # in the air when the process stops
            arrived.append(chat_id)
            return len(arrived)

        with patched(bot, "_post", telegram):
            task = asyncio.create_task(sender.run())
            for _ in range(10_000):
                await asyncio.sleep(0)
                if len(arrived) == 10 and sender.flying:
                    break
            assert sender.flying, "cards in the air"
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with card_readers(*readers):
        try:
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            asyncio.run(stops(outbox.Sender(bot._send_row, rate=25, clock=FakeClock())))
            assert store.reach(order_id) == {"sent": 10, "queued": 20, "lost": 0}, \
                "what went is written down, what was in the air is still owed"
            took = [chat for chat, _, _ in flush() if chat in readers]
            assert sorted(arrived + took) == readers, \
                "every reader once: none lost, none twice"
            assert store.reach(order_id) == {"sent": 30, "queued": 0, "lost": 0}
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            assert [c for c, _, _ in flush() if c in readers] == [], \
                "a resumed order's card goes to nobody who has it"
        finally:
            _clean(*readers)


def test_a_stop_lets_the_cards_in_the_air_land():
    """Stopped while cards are in the air — a deploy — the sender takes no new
    row and waits for those in the air to come back and be written down, so
    the next start sends them to nobody again; the rest stay owed."""
    readers = list(range(720_140, 720_170))
    order_id, payload = _order("остановка")
    clock = LatencyClock()
    started: list[int] = []
    landed: list[int] = []

    async def go() -> None:
        sender = outbox.Sender(bot._send_row, rate=25, clock=clock)
        task = asyncio.create_task(sender.run())

        async def telegram(chat_id, text, markup):
            if chat_id not in readers:
                return 1  # owed by a check before this one
            started.append(chat_id)
            if len(started) == 10:
                task.cancel()  # the process is told to stop
            await clock.sleep(0.5)  # in the air for half a second
            landed.append(chat_id)
            return len(started)

        with patched(bot, "_post", telegram):
            await clock.drive(task)
        assert task.cancelled()

    with card_readers(*readers):
        try:
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            asyncio.run(go())
            assert len(started) == 10 and sorted(landed) == sorted(started), \
                "nothing new after the stop, and what was in the air came back"
            assert store.reach(order_id) == {"sent": 10, "queued": 20, "lost": 0}, \
                "written down, every one: the next start sends them to nobody again"
            took = [chat for chat, _, _ in flush() if chat in readers]
            assert sorted(started + took) == readers, "every reader once"
        finally:
            _clean(*readers)


class _BotAPI(BaseSession):
    """Telegram's Bot API behind the bot's own session, as a deploy meets it.
    The first getUpdates brings a tap, the rest nothing every 50 ms; a card
    is taken at once and answered a fifth of a second later, the tap's
    answer half a second later — unless the session is closed meanwhile,
    which cuts the request off, as closing aiohttp's does. The fifth card
    taken sends the process SIGTERM, as systemd does."""

    def __init__(self, readers: list[int]) -> None:
        super().__init__()
        self.readers = readers
        self.took: list[int] = []
        self.answered: list[int] = []
        self.replied: list[str] = []
        self.polled: list[float] = []
        self.stopped = self.closed = 0.0
        self.shut = asyncio.Event()
        self.tap = Update(update_id=1, callback_query=CallbackQuery(
            id="tap", chat_instance="1", data="zz:stale",
            from_user=User(id=readers[0], is_bot=False, first_name="Reader")))

    async def close(self) -> None:
        self.closed = self.closed or time.monotonic()
        self.shut.set()

    async def stream_content(self, *args, **kwargs):
        raise NotImplementedError

    async def _cut_off(self, method, seconds: float) -> None:
        """In the air for `seconds`, unless the session is closed first."""
        shut = asyncio.ensure_future(self.shut.wait())
        try:
            done, _ = await asyncio.wait({shut}, timeout=seconds)
        finally:
            shut.cancel()
        if done:
            raise TelegramNetworkError(method, "Server disconnected")

    async def make_request(self, bot_, method, timeout=None):
        if isinstance(method, GetUpdates):
            self.polled.append(time.monotonic())
            if len(self.polled) == 1:
                return [self.tap]
            await asyncio.sleep(0.05)
            return []
        if isinstance(method, GetMe):
            return User(id=bot_.id, is_bot=True, first_name="Бот", username="test_bot")
        if isinstance(method, AnswerCallbackQuery):
            await self._cut_off(method, 0.5)
            self.replied.append(method.callback_query_id)
            return True
        if not isinstance(method, SendMessage) or method.chat_id not in self.readers:
            return True  # owed by a check before this one
        self.took.append(method.chat_id)
        if len(self.took) == 5:
            self.stopped = time.monotonic()
            os.kill(os.getpid(), signal.SIGTERM)
        await self._cut_off(method, 0.2)
        self.answered.append(method.chat_id)
        return Message(message_id=len(self.took), date=datetime.now(),
                       chat=Chat(id=method.chat_id, type="private"))


def test_sigterm_stops_the_bot_once_the_cards_in_the_air_landed():
    """What a deploy does to the process: systemd's SIGTERM, here at
    ourselves, ends the jobs instead of the process. The bot stops polling at
    once, so no update is fetched and confirmed whose handler would be cut
    off (R04-002), and a tap fetched before is answered; the outbox's cards in
    the air — real requests through the bot's own session, a fifth of a
    second each — are written down before it returns, and the session is
    closed only then (R04-001)."""
    readers = list(range(720_180, 720_200))
    order_id, payload = _order("сигнал")

    async def forever() -> None:
        await asyncio.Event().wait()

    async def go() -> _BotAPI:
        api = _BotAPI(readers)
        with patched(bot.bot, "session", api):
            sender = outbox.Sender(bot._send_row, rate=25)
            await entry.serve(sender.run(), forever())
        return api

    # The menu and the old subscribers' invitation are not this check's.
    with card_readers(*readers), patched(bot.dp.startup, "handlers", []):
        try:
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            api = asyncio.run(go())
            assert api.took and sorted(api.answered) == sorted(api.took), \
                f"what was in the air landed: took {len(api.took)}, answered {len(api.answered)}"
            assert store.reach(order_id)["sent"] == len(api.took) < len(readers), \
                "and is written down; the rest is still owed"
            assert not [t for t in api.polled if t > api.stopped + 0.02], \
                "no update is fetched after the stop"
            assert api.replied == ["tap"], "and the tap fetched before it is answered"
            assert api.closed, "the session is closed, last"
            assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL, "and the handler is gone"
        finally:
            _clean(*readers)

    async def broken() -> None:
        raise RuntimeError("a job that fails")

    try:
        asyncio.run(entry.until_stopped(broken(), forever()))
    except RuntimeError as exc:
        assert str(exc) == "a job that fails"
    else:
        raise AssertionError("a job that fails still ends the process, and says why")


def test_a_second_bot_on_the_same_database_refuses_to_start():
    """Two bots on one database both send every card and both read every
    post (R03-009, R08-006), and two Telegram clients on one TG_SESSION can
    get it revoked: the first start holds a lock beside the database for as
    long as it runs, and a second refuses to start, saying why, before it
    opens anything. A database in memory — the self-check — is nobody's."""

    class Started(Exception):
        """As far as a start gets here: past the guard, at the database."""

    def connect():
        raise Started

    def start() -> str:
        try:
            asyncio.run(entry.main())
        except Started:
            return "started"
        except SystemExit as exc:
            return str(exc)
        raise AssertionError("main() returned")

    with tempfile.TemporaryDirectory() as tmp, patched(store, "connect", connect):
        path = os.path.join(tmp, "tgparser.db")
        try:
            with patched(cfg, "db_path", path):
                assert start() == "started", "the first starts"
                second = start()
            assert second != "started", "a second bot on the same database does not"
            assert path in second and "TG_SESSION" in second, f"and says why: {second}"
        finally:
            if (lock := getattr(entry, "_lock", None)) is not None:
                lock.close()
                entry._lock = None
        with patched(cfg, "db_path", ":memory:"):
            assert start() == start() == "started"


@contextlib.contextmanager
def _environ(**values: str | None):
    saved = {key: os.environ.get(key) for key in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_a_capture_is_not_made_on_the_bot_s_session_while_the_bot_runs():
    """scripts/replay.py dump connects to Telegram on the session the sourced
    .env names, and two clients on one TG_SESSION can get it revoked
    (R06-006): with a bot running on that .env's database it refuses, as
    dump_all.py does, and goes on with a session of its own,
    TG_DUMP_SESSION."""

    class Connected(Exception):
        """As far as a capture gets here: connecting to Telegram."""

    class Client:
        async def start(self):
            raise Connected

    def capture(replay, out) -> str:
        try:
            with patched(replay, "reader", dataclasses.make_dataclass(
                    "Reader", [("client", object)])(Client())):
                asyncio.run(replay.dump("@some_chat", 10, out))
        except Connected:
            return "connected"
        except SystemExit as exc:
            return str(exc)
        raise AssertionError("dump() returned")

    with tempfile.TemporaryDirectory() as tmp:
        live, out = os.path.join(tmp, "tgparser.db"), pathlib.Path(tmp) / "samples.jsonl"
        try:
            entry._only_one(live)  # the bot, running on it
            with _environ(DB_PATH=live, TG_DUMP_SESSION=None), _eval_module("replay") as replay:
                said = capture(replay, out)
            assert said != "connected", "not on the session of the bot running"
            assert "TG_DUMP_SESSION" in said, f"and says what to do instead: {said}"
            with _environ(DB_PATH=live, TG_DUMP_SESSION="another", TG_SESSION=None), \
                    _eval_module("replay") as replay:
                assert capture(replay, out) == "connected", "on a session of its own it goes on"
        finally:
            if entry._lock is not None:
                entry._lock.close()
                entry._lock = None
        with _environ(DB_PATH=live, TG_DUMP_SESSION=None), _eval_module("replay") as replay:
            assert capture(replay, out) == "connected", "with no bot running it goes on"


def test_a_card_telegram_took_is_not_sent_again_while_the_database_refuses_writes():
    """A full disk, a read-only remount or a lock held too long: Telegram
    takes a card, and writing it down fails. The card is not sent again —
    once a second, to every reader, for as long as it lasted (R03-001,
    R08-001) — nothing new goes while the database takes no writes, the
    admins are told once, and when writes come back every card, and the
    message for many users that went with them, is written down and every
    reader has had each once."""
    readers = list(range(720_210, 720_220))
    note = "Новость для всех"
    order_id, payload = _order("диск полон")
    clock = FakeClock()
    took: Counter[tuple[int, str]] = Counter()
    told: list[str] = []
    db = store.conn()

    async def telegram(chat_id, text, markup):
        if chat_id in readers:
            took[chat_id, "note" if text == note else "card"] += 1
            if took.total() == 1:
                # Telegram took the first message; from now on, for a
                # minute, the database takes no writes, as on a full disk.
                db.execute("PRAGMA query_only=1")
        return 1

    async def alert(text):
        told.append(text)
        return True

    def owed() -> int:
        marks = ",".join("?" * len(readers))
        return db.execute(f"SELECT COUNT(*) FROM outbox WHERE chat_id IN ({marks})",
                          readers).fetchone()[0]

    async def go() -> None:
        sender = bot.make_sender(clock=clock)
        task = asyncio.create_task(sender.run())
        start = clock.now()
        try:
            for _ in range(200_000):
                await asyncio.sleep(0)
                if clock.now() > start + 60:
                    break
            during = took.copy()
            db.execute("PRAGMA query_only=0")  # the disk freed
            for _ in range(200_000):
                await asyncio.sleep(0)
                if not owed() and not sender.flying:
                    break
        finally:
            db.execute("PRAGMA query_only=0")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert max(during.values()) == 1, \
            f"a message Telegram took is never sent again: {sorted(during.values())}"
        assert during.total() < len(readers), "and nothing new goes meanwhile"

    with card_readers(*readers), patched(bot, "alert", alert), patched(bot, "_post", telegram):
        try:
            store.outbox_add([readers[0]], batch="note:disk", body={"text": note})
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            asyncio.run(go())
            assert took == Counter({(readers[0], "note"): 1} | {(r, "card"): 1 for r in readers}), \
                f"every reader has each once: {took}"
            assert store.reach(order_id) == {"sent": len(readers), "queued": 0, "lost": 0} \
                and not owed(), "and once writes came back, every one is written down"
            assert len(told) == 1 and "запись" in told[0], f"the admins are told once: {told}"
        finally:
            _clean(*readers)


def test_a_broadcast_whose_last_message_was_held_aside_is_reported_once_written_down():
    """A broadcast's last message, taken by Telegram while the database
    refused to write it down, is written down later by the sender alone. That
    row settled nothing, so the report went only when another row of any
    batch did: with the outbox otherwise empty, whoever sent the broadcast
    heard nothing until the next card (I1-007)."""
    reader = 720_240
    clock = FakeClock()
    db = store.conn()
    reports: list[tuple[int, str]] = []

    async def telegram(chat_id, text, markup):
        if chat_id == reader:
            # Telegram took it; from now on the disk is full.
            db.execute("PRAGMA query_only=1")
        return 1

    async def report(chat_id, thread_id, text, markup=None):
        reports.append((chat_id, text))
        return object()

    async def alert(text):
        return True

    async def go(sender: outbox.Sender) -> None:
        task = asyncio.create_task(sender.run())
        try:
            for _ in range(10_000):
                await asyncio.sleep(0)
                if sender.unwritten:
                    break
            assert sender.unwritten, "held aside"
            db.execute("PRAGMA query_only=0")  # the disk freed
            for _ in range(10_000):
                await asyncio.sleep(0)
                if not sender.unwritten:
                    break
            for _ in range(1_000):
                await asyncio.sleep(0)
        finally:
            db.execute("PRAGMA query_only=0")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with card_readers(reader), patched(bot, "alert", alert), patched(bot, "_post", telegram), \
            patched(bot, "_send", report), patched(bot, "_report_wait", 0.0):
        sent = store.broadcast_draft(7, "Новость, ушедшая на полный диск")
        try:
            assert store.broadcast_send(sent, [reader]) == 1
            asyncio.run(go(bot.make_sender(clock=clock)))
            assert not db.execute("SELECT 1 FROM outbox WHERE chat_id = ?", (reader,)
                                  ).fetchone(), "written down once the disk freed"
            assert store.broadcast(sent)["state"] == "done" and \
                [chat for chat, _ in reports] == [7], \
                f"reported to whoever sent it, with nothing else to send: {reports}"
        finally:
            _clean(reader)
            db.execute("DELETE FROM broadcasts WHERE id = ?", (sent,))
            db.commit()


def test_a_burst_of_refused_writes_is_told_once_and_waited_out_as_one():
    """The disk fills with a dozen cards in the air: each comes back taken by
    Telegram, to a write the database refuses. The admins are told once, not
    once a card (up to twice SEND_RATE alerts in a burst), and the burst is
    one refusal: the write is tried again after the first of WRITE_AGAIN, then
    the next, not after the last (R15-004)."""
    readers = list(range(720_250, 720_262))
    order_id, payload = _order("залп отказов")
    clock = LatencyClock()
    db = store.conn()
    took: Counter[int] = Counter()
    refused_at: list[float] = []
    written_at: dict[int, float] = {}
    told: list[str] = []
    timers: list[asyncio.Future] = []

    async def disk_freed() -> None:
        await clock.sleep(2)
        db.execute("PRAGMA query_only=0")

    async def telegram(chat_id, text, markup):
        if chat_id not in readers:
            return 1  # owed by a check before this one
        await clock.sleep(0.5)  # in the air for half a second, the rest sent meanwhile
        took[chat_id] += 1
        if not refused_at:
            # Telegram took the first; from now on, for two seconds, the
            # database takes no writes, as on a full disk.
            refused_at.append(clock.now())
            db.execute("PRAGMA query_only=1")
            timers.append(asyncio.ensure_future(disk_freed()))
        return 1

    async def stuck(why: str) -> None:
        told.append(why)

    async def settled(row) -> None:
        if row["chat_id"] in readers:
            written_at[row["chat_id"]] = clock.now()

    async def go() -> None:
        sender = outbox.Sender(bot._send_row, rate=25, clock=clock, stuck=stuck, settled=settled)
        task = asyncio.create_task(sender.run(until_empty=True))
        with patched(bot, "_post", telegram):
            await clock.drive(task)
        await task

    with card_readers(*readers):
        try:
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            asyncio.run(go())
            assert took == Counter(dict.fromkeys(readers, 1)), f"every reader has it once: {took}"
            assert store.reach(order_id) == {"sent": len(readers), "queued": 0, "lost": 0}
            assert len(told) == 1, f"the admins are told once, not once a card: {len(told)}"
            assert len(written_at) == len(readers), "every card is written down"
            waited = max(written_at.values()) - refused_at[0]
            assert waited < outbox.WRITE_AGAIN[0] + outbox.WRITE_AGAIN[1] + 0.5, \
                f"written down {waited:.1f}s after the disk filled: the burst stepped the wait on"
        finally:
            db.execute("PRAGMA query_only=0")
            _clean(*readers)


def test_a_stop_while_the_database_refuses_writes_writes_down_what_telegram_took():
    """A deploy right after the disk was freed: the bot is stopped while the
    sender still waits out a refused write, the database taking writes again.
    What Telegram took is written down on the way out, so the next start
    sends it to nobody again: the one way left for a card to go twice
    (R15-004)."""
    readers = [720_270, 720_271]
    order_id, payload = _order("стоп на полном диске")
    db = store.conn()
    took: Counter[int] = Counter()

    async def telegram(chat_id, text, markup):
        if chat_id in readers:
            took[chat_id] += 1
            if took.total() == 1:
                # Telegram took the first; from now on the disk is full.
                db.execute("PRAGMA query_only=1")
        return 1

    async def stuck(why: str) -> None:
        pass

    async def go() -> None:
        sender = outbox.Sender(bot._send_row, rate=25, clock=FakeClock(), stuck=stuck)
        task = asyncio.create_task(sender.run())
        try:
            for _ in range(10_000):
                await asyncio.sleep(0)
                if sender.unwritten:
                    break
            assert sender.unwritten, "held aside"
        finally:
            # The disk freed and the bot stopped, before the sender tried
            # the write again itself.
            db.execute("PRAGMA query_only=0")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with card_readers(*readers), patched(bot, "_post", telegram):
        try:
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            asyncio.run(go())
            assert store.reach(order_id) == {"sent": 1, "queued": 1, "lost": 0}, \
                "what Telegram took is written down on the way out, the rest still owed"
            flush(telegram)  # the next start
            assert took == Counter(dict.fromkeys(readers, 1)), f"every reader has it once: {took}"
        finally:
            db.execute("PRAGMA query_only=0")
            _clean(*readers)


def test_a_write_refused_on_a_failed_card_holds_sending_and_the_wait_starts_over():
    """Telegram fails a card, and the database refuses to write down that it
    is to be tried again: nothing is sent while the first of WRITE_AGAIN
    runs, as for a card Telegram took, or the next card is sent to a database
    that cannot write it down either. Once a write goes the wait starts over,
    so a refusal later on waits the first of WRITE_AGAIN again, not the next
    (R15-004)."""
    readers = list(range(720_280, 720_286))
    order_id, payload = _order("сбой на полном диске")
    clock = LatencyClock()
    db = store.conn()
    calls: list[float] = []
    took: Counter[int] = Counter()
    timers: list[asyncio.Future] = []

    async def disk_freed() -> None:
        await clock.sleep(0.5)
        db.execute("PRAGMA query_only=0")

    async def telegram(chat_id, text, markup):
        if chat_id not in readers:
            return 1  # owed by a check before this one
        calls.append(clock.now())
        if len(calls) in (1, 4):
            # Telegram fails this one, and for half a second the database
            # takes no writes: the try again cannot be written down.
            db.execute("PRAGMA query_only=1")
            timers.append(asyncio.ensure_future(disk_freed()))
            raise TelegramServerError(METHOD, "Bad Gateway")
        took[chat_id] += 1
        return len(calls)

    async def go() -> None:
        sender = outbox.Sender(bot._send_row, rate=25, clock=clock)
        task = asyncio.create_task(sender.run(until_empty=True))
        with patched(bot, "_post", telegram):
            await clock.drive(task)
        await task

    with card_readers(*readers):
        try:
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            asyncio.run(go())
            assert took == Counter(dict.fromkeys(readers, 1)), f"every reader has it once: {took}"
            assert store.reach(order_id) == {"sent": len(readers), "queued": 0, "lost": 0}
            assert calls[1] - calls[0] >= outbox.WRITE_AGAIN[0], \
                "nothing is sent while the refused write is waited out"
            assert outbox.WRITE_AGAIN[0] <= calls[4] - calls[3] < outbox.WRITE_AGAIN[1], \
                f"the wait starts over once a write goes: {calls[4] - calls[3]:.1f}s"
        finally:
            db.execute("PRAGMA query_only=0")
            _clean(*readers)


def test_a_group_s_flood_wait_holds_that_group_alone():
    """A busy group reaches Telegram's limit for its own chat and is told to
    wait: that chat waits, and every DM's messages go on meanwhile. Only a
    wait on a person's chat is taken for the bot's as a whole (R15-004)."""
    group, people = -100_726_300, list(range(726_301, 726_306))
    clock = FakeClock()
    sent: dict[int, list[float]] = defaultdict(list)
    waits: list[float] = []

    async def telegram(row) -> None:
        if row["chat_id"] == group and not waits:
            waits.append(clock.now())
            raise TelegramRetryAfter(METHOD, "Too Many Requests: retry after 30", 30)
        sent[row["chat_id"]].append(clock.now())

    for n in range(3):
        store.outbox_add([group, *people], batch=f"flood:{n}", body={"text": "x"})
    try:
        asyncio.run(outbox.Sender(telegram, rate=25, clock=clock).run(until_empty=True))
    finally:
        _clean(group, *people)
    assert len(sent[group]) == 3 and sent[group][0] >= waits[0] + 30, \
        "the group's chat waits as long as Telegram said"
    assert all(len(sent[p]) == 3 for p in people) and \
        max(at for p in people for at in sent[p]) < waits[0] + 30, \
        "and every DM's messages went meanwhile"


def test_a_telegram_that_hangs_holds_no_more_than_twice_the_rate_in_the_air():
    """Telegram stops answering in time: the sender does not open requests
    without bound while the old ones hang. At most twice SEND_RATE are in the
    air at once, and the rest wait for them to come back (R15-004)."""
    readers = list(range(726_400, 726_480))
    clock = LatencyClock()
    air = most = 0

    async def telegram(row) -> None:
        nonlocal air, most
        air += 1
        most = max(most, air)
        try:
            await clock.sleep(10)  # every answer ten seconds late
        finally:
            air -= 1

    async def run(sender: outbox.Sender) -> None:
        task = asyncio.create_task(sender.run(until_empty=True))
        await clock.drive(task)
        await task

    store.outbox_add(readers, batch="hang", body={"text": "x"})
    try:
        asyncio.run(run(outbox.Sender(telegram, rate=25, clock=clock)))
    finally:
        _clean(*readers)
    assert most == 2 * 25, f"{most} requests in the air at once, where 50 may be"


def test_a_second_sigterm_does_not_cut_the_cards_in_the_air_short():
    """uv passes on to the bot the SIGTERM systemd sends it, so a stop comes
    twice. The first cancels every job once and the second changes nothing:
    taken for another cancel, it cut the outbox's grace short, and the card
    in the air, which Telegram had, was sent again by the next start
    (R15-004)."""
    reader = 720_290
    order_id, payload = _order("два сигнала")
    took: list[int] = []

    async def go() -> None:
        in_air, both = asyncio.Event(), asyncio.Event()

        async def telegram(chat_id, text, markup):
            if chat_id != reader:
                return 1  # owed by a check before this one
            took.append(chat_id)
            in_air.set()
            # Telegram answers once both signals were sent, and the second
            # has had the time to be handled.
            await both.wait()
            await asyncio.sleep(0.05)
            return 1

        with patched(bot, "_post", telegram):
            stopped = asyncio.ensure_future(
                entry.until_stopped(outbox.Sender(bot._send_row, rate=25).run()))
            await in_air.wait()
            os.kill(os.getpid(), signal.SIGTERM)  # systemd's
            await asyncio.sleep(0.05)
            os.kill(os.getpid(), signal.SIGTERM)  # and uv's copy of it
            both.set()
            await stopped

    with card_readers(reader):
        try:
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            asyncio.run(go())
            assert took == [reader]
            assert store.reach(order_id) == {"sent": 1, "queued": 0, "lost": 0}, \
                "the card in the air landed and is written down: the next start sends it to nobody"
            assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
        finally:
            _clean(reader)


def test_a_repost_reaches_nobody_twice():
    """The same order posted again, an hour later and elsewhere: folded into
    the first, and its card, already out, is sent to nobody again."""
    readers = [720_200, 720_201]
    text = "Нужен парсер маркетплейса на Python, выгрузка в Google Sheets раз в час, бюджет 300$."

    async def parse(context, candidate, about="", title_only=False):
        # Words of its own: dedup folds an order that reads like any earlier
        # check's into that one.
        return dict(ORDER, **MATCHED, title="Парсер маркетплейса", is_order=True, reject=None,
                    role="Парсер Ozon", stack=["Scrapy"], description=gibberish(7301, 14),
                    evidence="парсер маркетплейса", client="@seller")

    with card_readers(*readers), patched(llm, "parse", parse), \
            patched(notify, "deliver", bot.deliver), patched(cfg, "dry_run", False):
        try:
            asyncio.run(pipeline._handle(post("telegram:-1004242", "r1", text,
                                              "https://t.me/c/4242/1", "@seller")))
            first = flush()
            asyncio.run(pipeline._handle(post("telegram:-1004343", "r2", text,
                                              "https://t.me/c/4343/1", "@seller")))
            again = flush()
        finally:
            _clean(*readers)
    assert sorted(chat for chat, _, _ in first if chat in readers) == readers
    assert [chat for chat, _, _ in again if chat in readers] == [], "nobody gets the repost"


def test_cards_go_before_anything_sent_to_everyone():
    """M5's broadcast, as it will be queued: at OUTBOX_BULK, after every card
    owed, however long it has waited."""
    readers = [720_300, 720_301, 720_302]
    order_id, payload = _order("раньше рассылки")
    with card_readers(*readers):
        try:
            assert store.outbox_add(readers, batch="broadcast:1", priority=store.OUTBOX_BULK,
                                 body={"text": "<b>Новости</b>"}) == 3
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            took = [(chat, text) for chat, text, _ in flush() if chat in readers]
            kinds = ["card" if "раньше рассылки" in text else text for _, text in took]
            assert kinds == ["card"] * 3 + ["<b>Новости</b>"] * 3, kinds
        finally:
            _clean(*readers)


def test_a_card_owed_to_somebody_who_paused_is_skipped():
    reader = 720_400
    order_id, payload = _order("на паузе")
    before = _today().get("delivery:skipped", 0)
    with card_readers(reader):
        try:
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            store.set_flag(reader, "paused", True)
            assert [c for c, _, _ in flush() if c == reader] == [], "nothing for whoever paused since"
            assert _today().get("delivery:skipped", 0) == before + 1
            assert store.reach(order_id) == {"sent": 0, "queued": 0, "lost": 0}
        finally:
            _clean(reader)


def test_a_card_whose_author_was_blocked_since_is_skipped():
    """An admin presses «Блок» on a card as soon as it lands — a scam —
    while its copies are still queued, a free user's for two hours: none of
    them goes (R02-003). Counted skipped, like any card nobody is to get."""
    readers = [720_410, 720_411]
    author = "telegram:@scam_r02_003"
    payload = dict(ORDER, **MATCHED, title="Заказ от мошенника", source="telegram:-1004040",
                   author={"key": author, "name": "@scam_r02_003"})
    order_id = store.insert_order(f"outbox scam {gibberish(91)}", payload, ["l"])
    before = _today().get("delivery:skipped", 0)
    with card_readers(*readers):
        try:
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            store.block(author, {"name": "@scam_r02_003", "by": 7, "order_id": order_id})
            assert [c for c, _, _ in flush() if c in readers] == [], \
                "nothing of a blocked author's goes, however long it was queued"
            assert _today().get("delivery:skipped", 0) == before + len(readers)
            assert store.reach(order_id) == {"sent": 0, "queued": 0, "lost": 0}
        finally:
            store.block(author, None)
            _clean(*readers)


def test_a_card_owed_to_somebody_who_narrowed_their_settings_is_skipped():
    """Queued while the post matched their settings; by its turn they take
    vacancies only, or no order that names no budget, or nothing from
    Telegram: it is no longer theirs, and is skipped and counted, as for one
    who paused."""
    reader, other, third = 720_410, 720_411, 720_412
    order_id, payload = _order("сузил настройки")
    before = _today().get("delivery:skipped", 0)
    with card_readers(reader, other, third):
        try:
            asyncio.run(bot.deliver(order_id, dict(payload), ["l"]))
            assert store.reach(order_id)["queued"] == 3
            store.save_settings(reader, dataclasses.replace(everything(), sections=["vacancy"]))
            store.save_settings(other, dataclasses.replace(everything(), show_no_budget=False))
            store.save_settings(third, dataclasses.replace(everything(),
                                                           exclude_places=["telegram"]))
            assert [c for c, _, _ in flush() if c in (reader, other, third)] == [], \
                "none gets a card their settings no longer ask for"
            assert _today().get("delivery:skipped", 0) == before + 3
            assert store.reach(order_id) == {"sent": 0, "queued": 0, "lost": 0}
        finally:
            _clean(reader, other, third)


def test_dry_run_queues_and_sends_nothing():
    reader = 720_500
    order_id, payload = _order("всухую")
    with card_readers(reader), patched(cfg, "dry_run", True):
        try:
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            assert store.reach(order_id)["queued"] == 0, "DRY_RUN logs the card instead"
            store.outbox_add([reader], batch=f"order:{order_id}", order_id=order_id)
            assert [c for c, _, _ in flush() if c == reader] == [] and \
                not store.delivered(order_id, reader), \
                "and a card queued before it is logged, not sent"
        finally:
            _clean(reader)


def test_queued_cards_of_a_pruned_order_go_with_it():
    reader = 720_600
    order_id, _ = _order("старый")
    store.outbox_add([reader], batch=f"order:{order_id}", order_id=order_id)
    store.conn().execute("UPDATE orders SET created_at = 1 WHERE id = ?", (order_id,))
    store.conn().commit()
    store.prune_seen()
    assert store.reach(order_id) == {"sent": 0, "queued": 0, "lost": 0}


def test_send_rate_is_checked():
    saved = os.environ.get("SEND_RATE")
    try:
        for bad in ("abc", "0", "31"):
            os.environ["SEND_RATE"] = bad
            try:
                bot.send_rate()
            except SystemExit as exc:
                assert "SEND_RATE" in str(exc)
            else:
                raise AssertionError(f"SEND_RATE={bad} passed")
        os.environ["SEND_RATE"] = ""
        assert bot.send_rate() == 25.0
        os.environ["SEND_RATE"] = "12.5"
        assert bot.send_rate() == 12.5
    finally:
        if saved is None:
            os.environ.pop("SEND_RATE", None)
        else:
            os.environ["SEND_RATE"] = saved


def test_status_shows_the_queue():
    reader = 720_700
    order_id, _ = _order("в очереди")
    try:
        store.outbox_add([reader], batch=f"order:{order_id}", order_id=order_id)
        store.outbox_add([reader, reader + 1], batch="broadcast:0", priority=store.OUTBOX_BULK,
                         body={"text": "Новости"})
        line = bot.outbox_line()
        assert "В очереди на отправку: 3 (карточек 1, рассылки 2)" in line, line
        assert any("В очереди на отправку" in block for block in bot.status_lines())
    finally:
        _clean(reader, reader + 1)
    assert "Очередь на отправку пуста" in bot.outbox_line() or "В очереди" in bot.outbox_line()
    json.dumps(store.outbox_depth())


def test_a_user_who_has_just_set_up_gets_the_last_day_s_posts_for_them():
    """Up to five of the last day's posts that match them, the newest five,
    oldest first, under one line — through the outbox like any card, and
    none they have already. With none, a line that says so."""
    from src.tgparser.core import users
    from src.tgparser.delivery import account, texts

    reader = 720_800
    feed = "telegram:-1004848"
    design = dict(ORDER, **MATCHED, source=feed)
    design["niches"] = {"design": []}
    assert account.after_setup is bot._sample, "wired to the end of the setup"

    def stored(name: str, payload: dict, hours: float = 1) -> int:
        order_id = store.insert_order(f"sample {name} {gibberish(len(name) * 11)}", payload, ["l"])
        store.conn().execute("UPDATE orders SET created_at = ? WHERE id = ?",
                             (store.now() - int(hours * 3600), order_id))
        store.conn().commit()
        return order_id

    stored("вчерашний", dict(design, title="Позавчерашний логотип"), hours=25)
    fits = [stored(f"свежий {i}", dict(design, title=f"Логотип {i}")) for i in range(8)]
    stored("чужая ниша", dict(design, title="Бэкенд", niches={"dev": []}))
    stored("бот", dict(design, title="Логотип от бота",
                       author={"key": "telegram:720899", "name": "@bot"}))
    store.block("telegram:720899", {"name": "@bot", "by": 7, "at": store.now()})
    with card_readers(reader):
        store.save_settings(reader, users.Settings(sections=["order"],
                                                   niches={"design": users.ALL}))
        store.record_delivery(fits[-1], reader, 0, 1)  # already has the newest
        # The message says how many the day had in all: of this feed's alone
        # here, whatever other checks left in the database.
        every = store.orders_since

        def of_this_feed(since: float) -> list:
            return [row for row in every(since)
                    if json.loads(row["payload"]).get("source") == feed]

        try:
            with patched(store, "orders_since", of_this_feed):
                asyncio.run(bot._sample(store.user(reader)))
            took = [text for chat, text, _ in flush() if chat == reader]
            assert took[0] == texts.sample_head(5, 7) and \
                "5 самых свежих карточек" in took[0] and "их было 7" in took[0], \
                "the newest five, and said to be five of seven"
            assert "сутки: 1 карточка." in texts.sample_head(1, 1) and \
                "сутки: 3 карточки." in texts.sample_head(3, 3), "counted in Russian"
            assert texts.POST_BUTTON in took[0] and texts.PITCH_BUTTON in took[0], \
                "and what the two buttons under a card are for, said once"
            titles = [text.split("</b>")[0].removeprefix("<b>") for text in took[1:]]
            assert titles == [f"Логотип {i}" for i in range(2, 7)], \
                "the newest five it does not have, oldest first"
            assert "Позавчерашний логотип" not in titles and "Логотип от бота" not in titles, \
                "nothing older than a day, nothing of a blocked author's"

            with patched(store, "orders_since", of_this_feed):
                asyncio.run(bot._sample(store.user(reader)))
            again = [text for chat, text, _ in flush() if chat == reader]
            titles = [text.split("</b>")[0].removeprefix("<b>") for text in again[1:]]
            assert again[0] == texts.sample_head(2, 2) and \
                titles == ["Логотип 0", "Логотип 1"], titles
            assert not set(titles) & {f"Логотип {i}" for i in range(2, 8)}, \
                "only what they do not have yet"

            with patched(store, "orders_since", lambda at: []):
                asyncio.run(bot._sample(store.user(reader)))
            ((_, none, markup),) = [sent for sent in flush() if sent[0] == reader]
            assert none == texts.sample_none(0) and "Это нормально" in none, \
                "nothing in the last day is said, in one message, as no fault"
            assert "/settings" in none and \
                [b.text for row in markup.inline_keyboard for b in row] == [texts.SETTINGS], \
                "with where to get more, a tap away"
            # What their own filters hid is the first thing to loosen.
            store.save_settings(reader, users.Settings(
                sections=["order"], niches={"design": users.ALL}, min_budget_usd=1000))
            cheap = [{"id": 1, "payload": json.dumps(dict(design, budget_usd=100))}] * 2
            with patched(store, "orders_since", lambda at: cheap):
                asyncio.run(bot._sample(store.user(reader)))
            assert [t for c, t, _ in flush() if c == reader] == [texts.sample_none(2)]
            assert "2 карточки скрыли твои фильтры" in texts.sample_none(2)
            with patched(cfg, "dry_run", True):
                asyncio.run(bot._sample(store.user(reader)))
            assert store.conn().execute("SELECT COUNT(*) FROM outbox WHERE chat_id = ?",
                                        (reader,)).fetchone()[0] == 0, "DRY_RUN queues nothing"
        finally:
            store.block("telegram:720899", None)
            _clean(reader)


def test_a_card_with_a_very_long_post_still_sends():
    """Through the outbox to a Telegram that refuses anything over 4096 of its
    characters, as the real one does: the post's own words are cut to fit."""
    reader = 720_900
    order_id, payload = _order("длинный")
    store.conn().execute("UPDATE orders SET text = ? WHERE id = ?",
                         ("Очень длинный пост. " * 1500 + "🔥" * 500, order_id))
    store.conn().commit()

    async def telegram(chat_id, text, markup):
        if bot._units(text) > 4096:
            raise TelegramBadRequest(METHOD, "Bad Request: message is too long")
        return 1

    with card_readers(reader):
        try:
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
            flush(telegram)
            assert store.delivered(order_id, reader) and store.reach(order_id)["lost"] == 0
        finally:
            _clean(reader)
