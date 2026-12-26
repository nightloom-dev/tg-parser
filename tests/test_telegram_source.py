"""The Telegram reader: chats, peers and the join quota.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import logging
import types
from datetime import UTC, datetime

from src.tgparser.core import notify, registry, store
from src.tgparser.sources.telegram import adapter as reader
from src.tgparser.sources.telegram import store as tg_store
from tests.helpers import patched, tg


def test_join_throttle():
    assert tg_store.joins_today() == 0
    for i in range(3):
        tg_store.joined(f"joined {i}")
        tg_store.add_source(-500 - i, f"joined {i}", None, "live")
    # Public sources are polled, never joined, so they must not consume the quota.
    for i in range(20):
        tg_store.add_source(-900 - i, f"public {i}", f"pub{i}", "poll")
    assert tg_store.joins_today() == 3
    # A day later they are not today's.
    store.conn().execute("UPDATE tg_joins SET at = at - 86401")
    store.conn().commit()
    assert tg_store.joins_today() == 0


def test_the_day_the_join_ledger_starts_allows_no_more_than_the_quota():
    """The quota counts a ledger of joins that the upgrade creates empty: three
    joins in the morning, a deploy at noon, and three more were allowed in the
    afternoon (I2-008). Which joins the morning made is not on record — the
    list kept only the chats still on it — so a database that had a chat list
    before the ledger starts it with the day's quota used. A new one starts
    empty, and a restart adds nothing."""
    import os
    import tempfile

    from tests.helpers import other_database

    with tempfile.TemporaryDirectory() as tmp:
        with other_database(os.path.join(tmp, "before.db")):
            db = store.conn()
            db.execute("CREATE TABLE sources (tg_id INTEGER PRIMARY KEY, title TEXT NOT NULL,"
                       " username TEXT, mode TEXT NOT NULL DEFAULT 'poll',"
                       " cursor INTEGER NOT NULL DEFAULT 0, added_at INTEGER NOT NULL)")
            db.execute("INSERT INTO sources (tg_id, title, mode, added_at) VALUES (?,?,?,?)",
                       (-1003000000001, "Вступили утром", "live", store.now() - 4 * 3600))
            db.commit()
            reader.build()
            assert tg_store.joins_today() == reader.MAX_JOINS_PER_DAY, \
                "the joins before the ledger are not known, so the day's quota is spent"
            reader.build()
            assert tg_store.joins_today() == reader.MAX_JOINS_PER_DAY, "once, not per start"
        with other_database(os.path.join(tmp, "new.db")):
            reader.build()
            assert tg_store.joins_today() == 0, "a new database has joined nothing"


def test_a_join_counts_whatever_becomes_of_the_chat():
    """The quota of joins a day counted the live chats added in the last day
    that were still on the list: /remove gave a join back, and a join whose
    read then failed — still a join, to Telegram — was never counted. Fourteen
    joins in an afternoon, on an account whose one defence against a spam ban
    is three a day. Joins are a ledger of their own now."""
    import zlib

    from telethon.errors import ChannelPrivateError
    from telethon.tl import functions
    from telethon.tl import types as tl

    joins: list[str] = []

    class Client:
        def is_connected(self):
            return True

        async def get_entity(self, value):
            return tl.Channel(id=zlib.crc32(value.encode()), title=value,
                              photo=tl.ChatPhotoEmpty(), date=None, access_hash=1,
                              username=value)

        async def get_messages(self, entity, limit):
            # Private: read only from inside, and some not even then.
            if entity.username.startswith("unreadable") or entity.username not in joins:
                raise ChannelPrivateError(request=None)
            return []

        async def __call__(self, request):
            if isinstance(request, functions.channels.JoinChannelRequest):
                joins.append(request.channel.username)

    source = reader.TelegramSource()
    source._client = Client()
    names = [f"private_{i}" for i in range(3)]

    def forget_joins():
        store.conn().execute("DELETE FROM tg_joins")
        store.conn().commit()

    try:
        for name in names:
            assert "вступил" in asyncio.run(source.add(name))
        for name in names:
            asyncio.run(source.drop(name))
        assert tg_store.joins_today() == 3, "a chat removed again was joined all the same"
        refused = asyncio.run(source.add("private_more"))
        assert "лимит вступлений" in refused and len(joins) == 3, (refused, joins)

        forget_joins()
        assert "Нет доступа" in asyncio.run(source.add("unreadable_0"))
        assert tg_store.joins_today() == 1, "a join whose read then failed was a join"
    finally:
        for name in [*names, "private_more", "unreadable_0"]:
            if (row := reader._find_local(name)) is not None:
                tg_store.remove_source(row["tg_id"])
        with contextlib.suppress(Exception):
            forget_joins()


def test_an_added_chat_has_its_country_from_its_history():
    """/add reads the chat's last messages for the country they give away, so
    the first order from it already has one, and says when they give none. Not
    one of them goes to the pipeline: the cursor is at the newest."""
    from types import SimpleNamespace

    from telethon.tl import types as tl

    said = {"vk_chat": "реклама в ВК", "quiet_chat": "нужен дизайнер"}

    class Client:
        def is_connected(self):
            return True

        async def get_entity(self, value):
            return tl.Channel(id=list(said).index(value) + 555001, title=value,
                              photo=tl.ChatPhotoEmpty(), date=None, access_hash=1,
                              username=value)

        async def get_messages(self, entity, limit):
            return [SimpleNamespace(id=n, sender_id=n, raw_text=said[entity.username])
                    for n in range(40, 0, -1)][:limit]

    source = reader.TelegramSource()
    source._client = Client()
    keys = []
    try:
        assert "Страна: RU" in asyncio.run(source.add("vk_chat"))
        quiet = asyncio.run(source.add("quiet_chat"))
        assert "не понять" in quiet and "/geo telegram:-1000000555002" in quiet, quiet
        assert "Страна: RU" in asyncio.run(source.add("vk_chat")), "added again, looked at again"
        rows = [reader._find_local(name) for name in said]
        keys = [reader.source_key(row["tg_id"]) for row in rows]
        assert [row["cursor"] for row in rows] == [40, 40]
        assert [store.feed_country(key) for key in keys] == ["RU", None]
    finally:
        for name in said:
            if (row := reader._find_local(name)) is not None:
                tg_store.remove_source(row["tg_id"])
        for key in keys:
            store.set_feed_country(key, None)


def test_ref_parsing():
    assert reader._parse_ref("https://t.me/+AbCdEf") == ("invite", "AbCdEf")
    assert reader._parse_ref("t.me/joinchat/XyZ") == ("invite", "XyZ")
    assert reader._parse_ref("http://telegram.me/py_jobs/") == ("ref", "py_jobs")
    assert reader._parse_ref("@py_jobs") == ("ref", "py_jobs")
    assert reader._parse_ref("-1001234567890") == ("ref", "-1001234567890")


def test_peer_survives_restart():
    """The crash this guards: a bare id needs an access_hash Telethon no longer has."""
    from telethon.tl import types

    tg_store.add_source(-1004339003378, "Канал с хэшем", "hashed", "poll", access_hash=8899)
    tg_store.add_source(-4339003379, "Обычная группа", None, "poll")
    tg_store.add_source(-1004339003380, "Старая строка", "legacy", "poll")

    by_id = {s["tg_id"]: s for s in tg_store.list_sources()}

    peer = reader._peer(by_id[-1004339003378])
    assert isinstance(peer, types.InputPeerChannel)
    assert (peer.channel_id, peer.access_hash) == (4339003378, 8899)

    # Basic groups have no access_hash at all, so a missing one is not a defect.
    assert reader._peer(by_id[-4339003379]) == types.InputPeerChat(4339003379)

    # Written before the column existed: fall back to the username, not the id.
    assert reader._peer(by_id[-1004339003380]) == "legacy"

    # Re-adding it backfills the hash, and the fallback gives way to a real peer.
    tg_store.set_access_hash(-1004339003380, 4242)
    repaired = reader._peer({s["tg_id"]: s for s in tg_store.list_sources()}[-1004339003380])
    assert (repaired.channel_id, repaired.access_hash) == (4339003380, 4242)


def test_drop_needs_no_network():
    """A dead chat can no longer be resolved — that is exactly when /remove matters."""
    tg_store.add_source(-1007777777777, "Приватный клуб", None, "live")
    tg_store.add_source(-1008888888888, "Работа для Python", "py_jobs", "poll")

    for ref in ("-1008888888888", "@py_jobs", "https://t.me/py_jobs", "PY_JOBS"):
        assert reader._find_local(ref)["tg_id"] == -1008888888888, ref
    assert reader._find_local("@nope") is None

    # No client has been built here, so any network call would raise instead of pass.
    assert asyncio.run(tg.drop("-1007777777777")) == "Удалён «Приватный клуб»."
    assert reader._find_local("-1007777777777") is None


def test_add_answers_when_the_reader_is_not_connected():
    """The client is lazy and run() is supervised, so /add can land during a
    restart backoff. Telethon raises ConnectionError there, which is not an
    RPCError — it used to kill the handler and answer nothing."""
    idle = reader.TelegramSource()
    answer = asyncio.run(idle.add("@some_channel"))
    assert "не подключён" in answer, answer
    assert isinstance(answer, registry.Later), "a reconnect clears by itself: /add asks again"
    # /remove still works offline for a chat that is already on the list —
    # that is the case it exists for.
    tg_store.add_source(-1006666666666, "Отключённый чат", None, "live")
    assert asyncio.run(idle.drop("-1006666666666")) == "Удалён «Отключённый чат»."
    assert "не подключён" in asyncio.run(idle.drop("@never_seen"))


def test_a_run_of_messages_with_nothing_to_read_does_not_stall_a_chat():
    """The cursor used to move only on a new message with text. A hundred
    pictures or join notices in a row — one poll's worth — held it where it
    was, every poll read the same hundred, and the chat went unread for good."""
    tg_id = -1004567890123
    tg_store.add_source(tg_id, "Stall chat", "stallchat", "poll", 4242)
    source = next(s for s in tg_store.list_sources() if s["tg_id"] == tg_id)

    class Note:
        def __init__(self, i, text=""):
            self.id, self.raw_text, self.sender = i, text, None
            self.media = object() if i % 2 and not text else None
            self.date = datetime.now(UTC)

    history = [Note(i) for i in range(1, 151)] + [Note(151, "нужен бот, после ста картинок")]

    class Client:
        def iter_messages(self, peer, min_id, reverse, limit):
            async def gen():
                for msg in [m for m in history if m.id > min_id][:limit]:
                    yield msg
            return gen()

    got = []

    async def sink(item):
        got.append(item.external_id)
        return True

    saved = tg._client, tg._sink
    tg._client, tg._sink = Client(), sink
    try:
        for _ in range(3):
            source = next(s for s in tg_store.list_sources() if s["tg_id"] == tg_id)
            asyncio.run(tg._catch_up(source))
    finally:
        tg._client, tg._sink = saved
        tg_store.remove_source(tg_id)
    assert got == ["151"], f"the message after the run was never read: {got}"
    skipped = store.conn().execute(
        "SELECT COUNT(*) n, MAX(updated) - MIN(at) span FROM journal WHERE source = ?",
        (reader.source_key(tg_id),)).fetchone()
    assert skipped["n"] == 75, "each picture journalled, the join notices not"


def test_a_reader_stopped_by_off_disconnects():
    """/off cancels the reader's run. Left connected, the client would go on
    taking the live chats' updates into the sink of a reader that is off; and
    /add, which needs it connected, says so once instead of asking again."""

    class Client:
        def __init__(self):
            self.connected = False

        async def connect(self):
            self.connected = True

        def is_connected(self):
            return self.connected

        async def get_me(self):
            return types.SimpleNamespace(username="reader", id=1)

        async def run_until_disconnected(self):
            while self.connected:
                await asyncio.sleep(0.001)

        async def disconnect(self):
            self.connected = False

    source = reader.TelegramSource()
    client = source._client = Client()

    async def go():
        task = asyncio.create_task(source.run(None))
        for _ in range(200):
            if client.connected:
                break
            await asyncio.sleep(0.001)
        assert client.connected
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    saved = dict(registry.health)
    try:
        with patched(tg_store, "list_sources", list):
            asyncio.run(go())
    finally:
        registry.health.clear()
        registry.health.update(saved)
    assert not client.connected, "a stopped reader leaves no connection behind"

    registry.switch(reader.NAME, on=False, by=7)
    try:
        answer = asyncio.run(source.add("@some_channel"))
    finally:
        registry.switch(reader.NAME, on=True)
    assert "выключен" in answer, answer
    assert not isinstance(answer, registry.Later), "off until /on: nothing to ask again"


class _Note:
    """A message as Telethon hands one over, as far as the reader looks."""

    def __init__(self, i: int, text: str = "нужен бот"):
        self.id, self.raw_text, self.sender, self.media = i, f"{text} {i}", None, None
        self.date = datetime.now(UTC)


def test_a_live_chat_is_read_from_its_cursor_before_its_updates_are_taken():
    """A live chat's cursor used to move with every update. After a stop —
    /off for hours, a restart — the first update moved it past everything
    posted meanwhile, and the sweep, reading from the cursor, never got to
    it. Now the chat is read from its cursor up to now first, a page at a
    time, and an update that comes meanwhile waits: it is in the history."""
    tg_id = -1004567890777
    tg_store.add_source(tg_id, "Live chat", "livechat", "live", 4343)
    tg_store.set_cursor(tg_id, 100)
    history = [_Note(i) for i in range(101, 351)]
    got: list[str] = []

    class Client:
        pages = 0

        def iter_messages(self, peer, min_id, reverse, limit):
            Client.pages += 1

            async def gen():
                if Client.pages == 1:
                    # An update while the backlog is being read.
                    history.append(_Note(351))
                    await tg._on_new(types.SimpleNamespace(chat_id=tg_id, message=history[-1]))
                for msg in [m for m in history if m.id > min_id][:limit]:
                    yield msg
            return gen()

    async def sink(post):
        if post.external_id in got:
            return False
        got.append(post.external_id)
        return True

    saved = tg._client, tg._sink, tg._behind
    tg._client, tg._sink, tg._behind = Client(), sink, {tg_id}
    try:
        with patched(reader, "BACKLOG_PAUSE", 0):
            asyncio.run(tg._backlog())
            assert got == [str(i) for i in range(101, 352)], got
            assert not tg._behind, "and its updates are taken from here on"
            asyncio.run(tg._on_new(types.SimpleNamespace(chat_id=tg_id, message=_Note(352))))
        cursor = next(s["cursor"] for s in tg_store.list_sources() if s["tg_id"] == tg_id)
    finally:
        tg._client, tg._sink, tg._behind = saved
        tg_store.remove_source(tg_id)
    # The update's post is handed over; the cursor is the history reads' to move.
    assert got[-1] == "352" and cursor == 351


def test_a_live_message_its_update_missed_is_read_by_the_sweep():
    """A live chat's cursor was moved by every update, and the sweep — the
    safety net for missed updates — read only above it. A message whose
    handler failed, or whose update never came (Telethon gives up on a gap
    too long and returns nothing for it), was below the cursor once the next
    update landed, and was never read. Updates now hand their posts over and
    leave the cursor to the history reads; the sweep reads on from it, and
    the claim ledger drops what the updates had handed over."""
    import sqlite3

    tg_id = -1003333333333
    tg_store.add_source(tg_id, "Live chat with a gap", "gapchat", "live", 4444)
    tg_store.set_cursor(tg_id, 100)
    history = [_Note(i) for i in (101, 102, 103)]

    class Client:
        def iter_messages(self, peer, min_id, reverse, limit):
            async def gen():
                for msg in [m for m in history if m.id > min_id][:limit]:
                    yield msg
            return gen()

    got: list[str] = []
    fail_once = {"101"}

    async def sink(post):
        if post.external_id in fail_once:
            fail_once.discard(post.external_id)
            raise sqlite3.OperationalError("database is locked")
        if post.external_id in got:
            return False
        got.append(post.external_id)
        return True

    async def updates():
        # 101's handler fails, 102 comes, and 103's update never does.
        for msg in history[:2]:
            # Telethon logs what a handler raises and carries on.
            with contextlib.suppress(sqlite3.OperationalError):
                await source._on_new(types.SimpleNamespace(chat_id=tg_id, message=msg))

    source = reader.TelegramSource()
    source._client, source._sink = Client(), sink
    try:
        asyncio.run(updates())
        assert got == ["102"], got
        asyncio.run(source._catch_up(_rows(tg_id)[tg_id], limit=50))  # what a sweep does
        cursor = _rows(tg_id)[tg_id]["cursor"]
    finally:
        tg_store.remove_source(tg_id)
    assert sorted(got) == ["101", "102", "103"], f"lost below the cursor: {got}"
    assert cursor == 103


def test_a_sweep_reads_a_busy_live_chat_through():
    """With updates no longer moving the cursor, a sweep reads all a live
    chat said since the last one, not only what the updates missed: a page
    that comes back full is followed by the next, or a chat busier than a
    page a sweep fell behind for good."""
    tg_id = -1003333333334
    tg_store.add_source(tg_id, "Busy live chat", "busychat", "live", 4445)
    tg_store.set_cursor(tg_id, 1000)
    history = [_Note(i) for i in range(1001, 1121)]
    everything = tg_store.list_sources

    class Client:
        def iter_messages(self, peer, min_id, reverse, limit):
            async def gen():
                for msg in [m for m in history if m.id > min_id][:limit]:
                    yield msg
            return gen()

    got: list[str] = []

    async def sink(post):
        got.append(post.external_id)
        return True

    sweeps: list[str] = []
    source = reader.TelegramSource()
    source._client, source._sink = Client(), sink
    try:
        with patched(tg_store, "list_sources",
                     lambda: [s for s in everything() if s["tg_id"] == tg_id]), \
                patched(registry, "beat", sweeps.append):
            _drive(source._sweep_loop, lambda: sweeps)
        cursor = _rows(tg_id)[tg_id]["cursor"]
    finally:
        tg_store.remove_source(tg_id)
    assert len(got) == 120 and cursor == 1120, (len(got), cursor)


def test_a_reader_that_crashes_disconnects_too():
    """Left connected after a crash, the client went on handing the live
    chats' updates to the sink while the supervisor waited out its backoff —
    and on after an /off that came meanwhile, with nothing left to cancel."""

    class Client:
        connected = False

        async def connect(self):
            self.connected = True

        def is_connected(self):
            return self.connected

        async def get_me(self):
            raise ConnectionError("the server went away")

        async def disconnect(self):
            self.connected = False

    source = reader.TelegramSource()
    client = source._client = Client()
    try:
        with patched(tg_store, "list_sources", list):
            asyncio.run(source.run(None))
    except ConnectionError:
        pass
    else:
        raise AssertionError("the crash reaches the supervisor")
    assert not client.connected


class _NoWaiting:
    """asyncio as the reader's loops see it, with no time in their sleeps: a
    poll round is a second a chat at the least, and these checks run many."""

    def __getattr__(self, name):
        return getattr(asyncio, name)

    @staticmethod
    async def sleep(_seconds):
        await asyncio.sleep(0)


def _drive(loop, until) -> asyncio.Task:
    """Run one of the reader's loops until `until()` holds or it ends on its
    own, and hand back its task: cancelled, or done with what it raised."""

    async def go():
        task = asyncio.create_task(loop())
        for _ in range(20000):
            if task.done() or until():
                break
            await asyncio.sleep(0)
        if not task.done():
            task.cancel()
        await asyncio.wait((task,))
        return task

    with patched(reader, "asyncio", _NoWaiting()):
        return asyncio.run(go())


def _rows(*ids) -> dict:
    return {s["tg_id"]: s for s in tg_store.list_sources() if s["tg_id"] in ids}


def test_a_chat_that_cannot_be_read_is_counted_and_alerted_once():
    """A chat that kicked or banned the reader failed every poll with a log
    line and nothing else, and the round beat anyway: /status green, no
    alert, its orders stopped for good. Now its failures are counted on its
    row, the admins are told once with its name and why, /status and /list
    say it, and they are told again only when it reads again."""
    from telethon.errors import ChannelPrivateError

    kicked, fine = -1001111111111, -1002222222222
    tg_store.add_source(kicked, "Чат, который нас выгнал", "kicked_us", "poll", 1)
    tg_store.add_source(fine, "Обычный чат", "fine_chat", "poll", 2)
    everything = tg_store.list_sources

    class Client:
        reads = 0
        locked_out = True

        def iter_messages(self, peer, min_id, reverse, limit):
            Client.reads += 1

            async def gen():
                if Client.locked_out and peer.channel_id == 1111111111:
                    raise ChannelPrivateError(request=None)
                return
                yield
            return gen()

    alerts: list[str] = []

    async def alert(text):
        alerts.append(text)
        return True

    async def sink(post):
        return True

    source = reader.TelegramSource()
    source._client, source._sink = Client(), sink
    saved = dict(registry.health)
    try:
        with patched(tg_store, "list_sources",
                     lambda: [s for s in everything() if s["tg_id"] in (kicked, fine)]), \
                patched(notify, "alert", alert):
            # Two chats a round: past the eleventh read, five rounds are done.
            _drive(source._poll_loop, lambda: Client.reads > 10)
            rows = _rows(kicked, fine)
            assert rows[kicked]["fails"] >= 3, dict(rows[kicked])
            assert rows[kicked]["error"] == "ChannelPrivateError", dict(rows[kicked])
            assert rows[fine]["fails"] == 0
            assert len(alerts) == 1, alerts
            assert "Чат, который нас выгнал" in alerts[0] and "ChannelPrivateError" in alerts[0]
            assert "Обычный чат" not in alerts[0], "only the chat that fails"
            assert any("не читается" in line and "Чат, который нас выгнал" in line
                       for line in source.vitals()), source.vitals()
            listed = [line for line in source.describe() if "kicked_us" in line]
            assert listed and all("⛔" in line for line in listed), source.describe()
            today = store.day()
            errors = store.platform_stats(today, today)[reader.NAME]
            assert errors.get("err:ChannelPrivateError", 0) >= 5, errors

            # Five more rounds of the same: nothing more to tell.
            Client.reads = 0
            _drive(source._poll_loop, lambda: Client.reads > 10)
            assert len(alerts) == 1, alerts

            # The account is let back in: the chat reads, and that is said once too.
            Client.locked_out, Client.reads = False, 0
            _drive(source._poll_loop, lambda: Client.reads > 4)
            assert _rows(kicked)[kicked]["fails"] == 0
            assert len(alerts) == 2 and "✅" in alerts[1] and "выгнал" in alerts[1], alerts
            assert not any("⛔" in line for line in source.describe())
            assert not any("не читается" in line for line in source.vitals())
    finally:
        registry.health.clear()
        registry.health.update(saved)
        tg_store.remove_source(kicked)
        tg_store.remove_source(fine)


def test_a_chat_alert_that_reached_no_admin_is_kept_until_one_did():
    """The reader's "chat cannot be read" alert was marked told before it was
    sent and the answer ignored: with Telegram down when a chat crossed the
    line, it was logged and never sent, unlike every other source's (I2-007).
    It is kept until an admin got it, and sent once then; the "reads again"
    one the same way."""
    from telethon.errors import ChannelPrivateError

    kicked = -1001111111119
    tg_store.add_source(kicked, "Чат, где админов не дозваться", None, "poll", 1)
    everything = tg_store.list_sources

    class Client:
        reads = 0
        locked_out = True

        def iter_messages(self, peer, min_id, reverse, limit):
            Client.reads += 1

            async def gen():
                if Client.locked_out:
                    raise ChannelPrivateError(request=None)
                return
                yield
            return gen()

    alerts: list[str] = []
    up = [False]

    async def alert(text):
        alerts.append(text)
        return up[0]

    source = reader.TelegramSource()
    source._client = Client()
    saved = dict(registry.health)
    try:
        # A later round tries it again; with a wait between tries (notify.AGAIN),
        # none here, so the very next round is the later one.
        with patched(tg_store, "list_sources",
                     lambda: [s for s in everything() if s["tg_id"] == kicked]), \
                patched(notify, "alert", alert), patched(notify, "AGAIN", (0,)):
            _drive(source._poll_loop, lambda: Client.reads > 3)
            assert alerts and "где админов не дозваться" in alerts[0], alerts
            tried = len(alerts)
            up[0] = True
            Client.reads = 0
            _drive(source._poll_loop, lambda: Client.reads > 3)
            assert len(alerts) == tried + 1 and alerts[-1] == alerts[0], \
                f"the alert that reached nobody is sent again: {alerts}"
            _drive(source._poll_loop, lambda: Client.reads > 6)
            assert len(alerts) == tried + 1, "and once an admin got it, never again"

            up[0], Client.locked_out, Client.reads = False, False, 0
            _drive(source._poll_loop, lambda: Client.reads > 1)
            assert "✅" in alerts[-1], alerts
            tried = len(alerts)
            up[0] = True
            _drive(source._poll_loop, lambda: Client.reads > 3)
            assert len(alerts) == tried + 1 and "✅" in alerts[-1], "the way back too"
    finally:
        registry.health.clear()
        registry.health.update(saved)
        tg_store.remove_source(kicked)


def test_a_reader_whose_every_read_fails_is_not_called_healthy():
    """Every chat failing in a round is not a clean cycle, so it is no beat;
    the chats that cross the line together are told in one alert, not one
    each. And an account Telegram froze fails every request whatever the
    chat: the reader stops and says so, for the supervisor to report, rather
    than counting it against every chat."""
    from telethon.errors import ChannelPrivateError, FrozenMethodInvalidError

    first, second = -1001111111112, -1002222222223
    tg_store.add_source(first, "Первый закрытый", None, "poll", 1)
    tg_store.add_source(second, "Второй закрытый", None, "poll", 2)
    everything = tg_store.list_sources

    class Client:
        reads = 0
        failure = ChannelPrivateError

        def iter_messages(self, peer, min_id, reverse, limit):
            Client.reads += 1

            async def gen():
                raise Client.failure(request=None)
                yield
            return gen()

    alerts: list[str] = []

    async def alert(text):
        alerts.append(text)
        return True

    source = reader.TelegramSource()
    source._client = Client()
    saved = dict(registry.health)
    registry.health.pop(reader.NAME, None)
    try:
        with patched(tg_store, "list_sources",
                     lambda: [s for s in everything() if s["tg_id"] in (first, second)]), \
                patched(notify, "alert", alert):
            _drive(source._poll_loop, lambda: Client.reads > 8)
            assert not registry.health.get(reader.NAME, {}).get("last_ok"), \
                "a round in which nothing could be read is not a clean cycle"
            assert len(alerts) == 1, alerts
            assert "Первый закрытый" in alerts[0] and "Второй закрытый" in alerts[0]

            Client.failure, Client.reads = FrozenMethodInvalidError, 0
            task = _drive(source._poll_loop, lambda: Client.reads > 8)
            assert task.done() and not task.cancelled(), \
                "a frozen account read on as if each chat had its own trouble"
            down = task.exception()
            assert isinstance(down, reader.AccountDown), repr(down)
            assert "заморожен" in str(down), down
            assert len(alerts) == 1, "not a chat's trouble, so no chat's alert"
    finally:
        registry.health.clear()
        registry.health.update(saved)
        tg_store.remove_source(first)
        tg_store.remove_source(second)


def test_a_reader_whose_session_was_revoked_says_so_and_never_prompts():
    """With a session Telegram no longer accepts — logged out from the phone,
    revoked, the account banned: a 401, which get_me() turns into None —
    client.start() is Telethon's interactive login and asks stdin for a phone
    number. Under systemd that is /dev/null: EOFError, restarted every few
    minutes for ever, and the admins told only "EOFError". Now it is never
    asked: the reader says what happened and what fixes it. A session revoked
    mid-run reaches the update loop first, and is said the same way."""
    import builtins

    from telethon.errors import AuthKeyUnregisteredError

    prompts: list[str] = []

    def stdin_is_dev_null(prompt=""):
        prompts.append(prompt)
        raise EOFError("EOF when reading a line")

    source = reader.TelegramSource()
    client = source.client  # Telethon's own, never connected
    state = {"connected": False, "me": None}

    async def connect():
        state["connected"] = True

    async def disconnect():
        state["connected"] = False

    async def get_me(*_args, **_kwargs):
        return state["me"]

    async def revoked():
        raise AuthKeyUnregisteredError(request=None)

    client.connect, client.disconnect, client.get_me = connect, disconnect, get_me
    client.is_connected = lambda: state["connected"]
    client.run_until_disconnected = revoked

    alerts: list[str] = []

    async def alert(text):
        alerts.append(text)

    async def supervised():
        task = asyncio.create_task(registry.supervise(source, None))
        for _ in range(3000):
            if alerts:
                break
            await asyncio.sleep(0.001)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    quiet = logging.getLogger("src.tgparser.core.registry")
    saved = dict(registry.health), quiet.level
    registry.health.pop(reader.NAME, None)
    quiet.setLevel(logging.CRITICAL)
    try:
        with patched(builtins, "input", stdin_is_dev_null), patched(notify, "alert", alert), \
                patched(registry, "RESTART_MIN", 0.001), patched(tg_store, "list_sources", list):
            asyncio.run(supervised())
            error = registry.health[reader.NAME]["error"]
            assert not prompts, f"a service has nobody to type a phone number: {prompts}"
            assert error.startswith("AccountDown") and "scripts/login.py" in error, error
            assert alerts and "scripts/login.py" in alerts[0], alerts
            assert not state["connected"], "and it lets the connection go"

            # Signed in, and revoked while it reads.
            state["me"] = types.SimpleNamespace(username="reader", id=1)
            try:
                asyncio.run(source.run(None))
            except reader.AccountDown as down:
                assert "AuthKeyUnregisteredError" in str(down) and "scripts/login.py" in str(down)
            else:
                raise AssertionError("a revoked session is the account's end of the run")
            assert not state["connected"]
    finally:
        registry.health.clear()
        registry.health.update(saved[0])
        quiet.setLevel(saved[1])


def test_a_group_that_became_a_supergroup_is_followed_to_its_new_id():
    """A basic group past 200 members becomes a supergroup with a new id.
    The old one still read — its history ends in the migration notice, and
    nothing new ever came — while the new one's messages were for a chat not
    on the list. The notice names the new id: the row moves there."""
    from telethon.tl import types as tl

    old, new_channel = -4339003399, 4339003400
    new = int(f"-100{new_channel}")
    tg_store.add_source(old, "Группа, что выросла", None, "poll")
    tg_store.set_cursor(old, 10)
    moved = types.SimpleNamespace(
        id=12, raw_text="", media=None, date=datetime.now(UTC),
        action=tl.MessageActionChatMigrateTo(channel_id=new_channel),
        action_entities=[tl.Channel(id=new_channel, title="Группа, что выросла",
                                    photo=tl.ChatPhotoEmpty(), date=None,
                                    access_hash=8181, megagroup=True)],
    )
    history = {
        old: [_Note(11), moved],
        new: [types.SimpleNamespace(id=1, raw_text="", media=None, date=datetime.now(UTC),
                                    action=tl.MessageActionChannelMigrateFrom(
                                        title="Группа, что выросла", chat_id=4339003399)),
              _Note(2)],
    }

    class Client:
        def iter_messages(self, peer, min_id, reverse, limit):
            if isinstance(peer, tl.InputPeerChannel):
                assert peer.access_hash == 8181, "the new id is read with its own hash"
                key = int(f"-100{peer.channel_id}")
            else:
                key = -peer.chat_id

            async def gen():
                for msg in [m for m in history[key] if m.id > min_id][:limit]:
                    yield msg
            return gen()

    got: list[tuple[str, str]] = []

    async def sink(post):
        got.append((post.source, post.external_id))
        return True

    source = reader.TelegramSource()
    source._client, source._sink = Client(), sink
    try:
        asyncio.run(source._catch_up(_rows(old)[old]))
        rows = _rows(old, new)
        assert old not in rows, "the old id is read no more"
        assert new in rows, "the supergroup is on the list in its place"
        assert rows[new]["access_hash"] == 8181 and rows[new]["mode"] == "poll"
        assert rows[new]["title"] == "Группа, что выросла"
        asyncio.run(source._catch_up(rows[new]))
        assert got == [(reader.source_key(old), "11"), (reader.source_key(new), "2")], got
    finally:
        tg_store.remove_source(old)
        tg_store.remove_source(new)


def test_a_group_that_became_a_supergroup_before_the_upgrade_is_moved_at_the_start():
    """The migration is followed when a read meets the old group's last word,
    the notice. The code before it read the notice as an empty message and
    moved the cursor past it, so a group that grew into a supergroup before
    the upgrade stayed on the list under its old id, read clean and empty for
    ever (I2-006). The reader asks Telegram at its start, one request for all
    the basic groups listed: one whose notice is behind its cursor moves to
    the supergroup there, read from its newest message — months of it read
    as new would be months of stale cards — and the admins are told what was
    not read. One whose notice is still ahead is left to the read that meets
    it, and a flood wait leaves them all for the next start."""
    from telethon.errors import FloodWaitError
    from telethon.tl import functions
    from telethon.tl import types as tl

    passed, ahead, plain = -4339003401, -4339003402, -4339003403
    channel, new = 4339003500, -1004339003500
    tg_store.add_source(passed, "Выросла давно", None, "live")
    tg_store.set_cursor(passed, 12)
    tg_store.add_source(ahead, "Выросла только что", None, "poll")
    tg_store.set_cursor(ahead, 10)
    tg_store.add_source(plain, "Обычная группа", None, "poll")
    tg_store.set_cursor(plain, 5)
    everything = tg_store.list_sources
    notice = {-passed: 12, -ahead: 12}
    moved_to = {-passed: tl.InputChannel(channel, 7171), -ahead: tl.InputChannel(channel + 1, 7272)}

    class Client:
        asked: list = []
        flood = False

        def __init__(self):
            self.connected = False

        async def connect(self):
            self.connected = True

        def is_connected(self):
            return self.connected

        async def get_me(self):
            return types.SimpleNamespace(username="reader", id=1)

        async def run_until_disconnected(self):
            while self.connected:
                await asyncio.sleep(0)

        async def disconnect(self):
            self.connected = False

        async def __call__(self, request):
            assert isinstance(request, functions.messages.GetChatsRequest), request
            Client.asked.append(sorted(request.id))
            if Client.flood:
                raise FloodWaitError(request=None, capture=3600)
            return types.SimpleNamespace(chats=[
                types.SimpleNamespace(id=chat_id, migrated_to=moved_to.get(chat_id))
                for chat_id in request.id])

        async def get_messages(self, peer, limit):
            if isinstance(peer, tl.InputPeerChannel):
                assert peer.access_hash == 7171, "the supergroup is read with its own hash"
                return [types.SimpleNamespace(id=341)]
            return [types.SimpleNamespace(
                id=notice[peer.chat_id],
                action=tl.MessageActionChatMigrateTo(channel_id=moved_to[peer.chat_id].channel_id))]

        def iter_messages(self, peer, min_id, reverse, limit):
            async def gen():
                return
                yield
            return gen()

    alerts: list[str] = []

    async def alert(text):
        alerts.append(text)
        return True

    got: list = []

    async def sink(post):
        got.append(post)
        return True

    def started(flood: bool) -> None:
        Client.flood, Client.asked = flood, []
        source = reader.TelegramSource()
        client = source._client = Client()

        async def go():
            task = asyncio.create_task(source.run(sink))
            for _ in range(2000):
                if task.done() or (client.connected and Client.asked
                                   and (flood or alerts)):
                    break
                await asyncio.sleep(0)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        with patched(reader, "asyncio", _NoWaiting()):
            asyncio.run(go())

    ours = (passed, ahead, plain, new)
    saved = dict(registry.health)
    try:
        with patched(tg_store, "list_sources",
                     lambda: [s for s in everything() if s["tg_id"] in ours]), \
                patched(notify, "alert", alert):
            started(flood=True)
            assert Client.asked == [sorted([-passed, -ahead, -plain])], Client.asked
            assert passed in _rows(passed), "a flood wait leaves it for the next start"

            started(flood=False)
            assert Client.asked == [sorted([-passed, -ahead, -plain])], "one request for all"
            rows = _rows(*ours)
            assert passed not in rows and new in rows, "moved to the supergroup"
            assert rows[new]["cursor"] == 341 and rows[new]["access_hash"] == 7171
            assert rows[new]["mode"] == "live" and rows[new]["title"] == "Выросла давно"
            assert rows[ahead]["cursor"] == 10, "the read that meets its notice moves it"
            assert rows[plain]["cursor"] == 5
            assert got == [], "nothing of the supergroup's past is read as new"
            assert len(alerts) == 1 and "Выросла давно" in alerts[0] and str(new) in alerts[0]
            assert "340" in alerts[0], f"what was not read: {alerts[0]}"
            assert "—" not in alerts[0]

            started(flood=False)
            assert Client.asked == [sorted([-ahead, -plain])], "and asked no more about it"
            assert len(alerts) == 1
    finally:
        registry.health.clear()
        registry.health.update(saved)
        for tg_id in ours:
            tg_store.remove_source(tg_id)
