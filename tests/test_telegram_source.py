"""The Telegram reader: chats, peers and the join quota.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import types
from datetime import UTC, datetime

from src.tgparser.core import registry, store
from src.tgparser.sources.telegram import adapter as reader
from src.tgparser.sources.telegram import store as tg_store
from tests.helpers import patched, tg


def test_join_throttle():
    assert tg_store.joins_today() == 0
    for i in range(3):
        tg_store.add_source(-500 - i, f"joined {i}", None, "live")
    # Public sources are polled, never joined, so they must not consume the quota.
    for i in range(20):
        tg_store.add_source(-900 - i, f"public {i}", f"pub{i}", "poll")
    assert tg_store.joins_today() == 3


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

        async def start(self):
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
